/* ============================================================
   History page: one large chart, a period (hour ... all) that you step
   through, and drag/pinch to zoom.

   This file is identical in web/ and dashboard_app/static/. Data comes from
   the deployment-specific common.js: fetchReadings, fetchHistoryBuckets and
   fetchHistoryBounds. The HistoryTime and HistoryEnergy parts are pure and
   covered by tests/test_history_page.py.
   ============================================================ */

/* ---------------- Time periods (local calendar) ---------------- */
const HistoryTime = (() => {
    const HOUR = 3600, DAY = 86400;
    const PERIODS = ["hour", "day", "week", "month", "year"];
    const sec = (d) => d.getTime() / 1000;

    // Calendar start of the unit containing `ts` (weeks start on Monday).
    function floor(ts, unit) {
        const d = new Date(ts * 1000);
        if (unit === "10min") { d.setMinutes(Math.floor(d.getMinutes() / 10) * 10, 0, 0); return sec(d); }
        if (unit === "hour") { d.setMinutes(0, 0, 0); return sec(d); }
        d.setHours(0, 0, 0, 0);
        if (unit === "week") d.setDate(d.getDate() - (d.getDay() + 6) % 7);
        if (unit === "month") d.setDate(1);
        if (unit === "year") d.setMonth(0, 1);
        return sec(d);
    }

    // Move a calendar start by n units. Uses the calendar, not a fixed number
    // of seconds, so months and daylight-saving days have the right length.
    function add(ts, unit, n) {
        if (unit === "10min") return ts + 600 * n;
        if (unit === "hour") return ts + HOUR * n;
        const d = new Date(ts * 1000);
        if (unit === "day") d.setDate(d.getDate() + n);
        if (unit === "week") d.setDate(d.getDate() + 7 * n);
        if (unit === "month") d.setMonth(d.getMonth() + n);
        if (unit === "year") d.setFullYear(d.getFullYear() + n);
        return sec(d);
    }

    // The window of a period. anchor null = the current one; the current hour
    // is the last 60 minutes, everything else is a calendar period.
    function range(period, anchor, now, bounds) {
        if (period === "all") {
            const start = bounds ? bounds.min : now - DAY;
            return { start, end: Math.max(now, start + HOUR) };
        }
        if (period === "hour" && anchor == null) return { start: now - HOUR, end: now };
        const start = floor(anchor == null ? now : anchor, period);
        const r = { start, end: add(start, period, 1) };
        if (period === "year") {            // skip the empty part of the year
            if (bounds && bounds.min > r.start && bounds.min < r.end) r.start = floor(bounds.min, "day");
            if (now > r.start && now < r.end) r.end = now;
        }
        return r;
    }

    // Tick positions on round local times, at most about `max` of them.
    function ticks(start, end, max) {
        const span = end - start;
        const minutes = [1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 720];
        const step = minutes.find((m) => span / (m * 60) <= max);
        const out = [];
        if (step) {
            for (let day = floor(start, "day"); day < end; day = add(day, "day", 1)) {
                const next = add(day, "day", 1);
                for (let t = day; t < next && t <= end; t += step * 60) {
                    if (t >= start) out.push(t);
                }
            }
            if (floor(end, "day") === end) out.push(end);
            return { unit: "time", values: out };
        }
        const days = [1, 2, 3, 7, 14].find((n) => span / (n * DAY) <= max);
        if (days) {
            const from = floor(start, days === 7 || days === 14 ? "week" : "day");
            for (let t = from; t <= end; t = add(t, "day", days)) if (t >= start) out.push(t);
            return { unit: "day", values: out };
        }
        const months = [1, 2, 3, 6, 12].find((n) => span / (n * 30.4 * DAY) <= max) || 24;
        for (let t = floor(start, "year"); t <= end; t = add(t, "month", months)) if (t >= start) out.push(t);
        return { unit: "month", values: out };
    }

    return { HOUR, DAY, PERIODS, floor, add, range, ticks };
})();

/* ---------------- Energy maths ---------------- */
const HistoryEnergy = (() => {
    // Longest interval to integrate across: anything longer is missing data
    // and must never be turned into energy.
    function maxGap(rows) {
        if (rows.length < 2) return 0;
        const gaps = [];
        for (let i = 1; i < rows.length; i++) gaps.push(rows[i].ts_unix - rows[i - 1].ts_unix);
        gaps.sort((a, b) => a - b);
        const median = Math.max(1, gaps[Math.floor(gaps.length / 2)]);
        // Raw rows come every few seconds; tolerate short hiccups there.
        return rows[0].samples == null ? Math.max(300, median * 1.5) : median * 1.5;
    }

    // Calls fn(t0, t1, p0, p1) for every trustworthy interval of a power column.
    function intervals(rows, col, fn) {
        const limit = maxGap(rows);
        for (let i = 1; i < rows.length; i++) {
            const a = rows[i - 1], b = rows[i], dt = b.ts_unix - a.ts_unix;
            if (a[col] == null || b[col] == null || !(dt > 0) || dt > limit) continue;
            fn(a.ts_unix, b.ts_unix, a[col], b[col]);
        }
    }

    // kWh of a column. sign 1 / -1 keeps only that direction (battery).
    function total(rows, col, sign) {
        let ws = 0, any = false;
        intervals(rows, col, (t0, t1, p0, p1) => {
            const e = (p0 + p1) / 2 * (t1 - t0);
            any = true;
            if (!sign) ws += e;
            else if (e * sign > 0) ws += e * sign;
        });
        return any ? ws / 3.6e6 : null;
    }

    function binUnit(span) {
        if (span <= 3 * 3600) return "10min";
        if (span <= 2.1 * 86400) return "hour";
        if (span <= 93 * 86400) return "day";
        return "month";
    }

    // kWh per calendar bin. An interval crossing a boundary is split by time.
    function bins(rows, start, end, unit, series) {
        const starts = [];
        for (let t = HistoryTime.floor(start, unit); t < end; t = HistoryTime.add(t, unit, 1)) starts.push(t);
        const values = series.map(() => starts.map(() => null));
        series.forEach(({ col, sign }, s) => {
            let k = 0;
            intervals(rows, col, (t0, t1, p0, p1) => {
                const mean = (p0 + p1) / 2;
                const power = !sign ? mean : Math.max(0, mean * sign);
                while (k + 1 < starts.length && starts[k + 1] <= t0) k++;
                for (let j = k; j < starts.length && starts[j] < t1; j++) {
                    const binEnd = j + 1 < starts.length ? starts[j + 1] : Infinity;
                    const dt = Math.min(t1, binEnd) - Math.max(t0, starts[j]);
                    if (dt > 0) values[s][j] = (values[s][j] || 0) + power * dt / 3.6e6;
                }
            });
        });
        return { starts, values };
    }

    return { maxGap, total, bins, binUnit };
})();

/* ---------------- What can be shown ---------------- */
// Battery power: positive = discharging into the house, negative = charging.
const METRICS = {
    power: { series: [
        { col: "pv_power", label: "Solar", color: "solar", unit: "W", fill: true },
        { col: "load_power", label: "House use", color: "load", unit: "W" },
        { col: "battery_power", label: "Battery", color: "battery", unit: "W", battery: true },
    ] },
    energy: { bars: true, series: [
        { col: "pv_power", label: "Solar", color: "solar", unit: "kWh" },
        { col: "load_power", label: "House use", color: "load", unit: "kWh" },
        { col: "battery_power", sign: -1, label: "Battery charged", color: "battery", unit: "kWh", off: true },
        { col: "battery_power", sign: 1, label: "Battery used", color: "teal", unit: "kWh", off: true },
    ] },
    soc: { min: 0, max: 100, series: [
        { col: "battery_soc", label: "Battery level", color: "battery", unit: "%", fill: true },
        { col: "battery_soh", label: "Battery health", color: "teal", unit: "%", off: true },
    ] },
    panels: { series: [
        { col: "pv1_voltage", label: "PV1 voltage", color: "solar", unit: "V" },
        { col: "pv2_voltage", label: "PV2 voltage", color: "load", unit: "V" },
        { col: "pv1_current", label: "PV1 current", color: "solar", unit: "A", dash: true, off: true },
        { col: "pv2_current", label: "PV2 current", color: "load", unit: "A", dash: true, off: true },
    ] },
    battery: { series: [
        { col: "battery_voltage", label: "Voltage", color: "battery", unit: "V" },
        { col: "battery_current", label: "Current", color: "teal", unit: "A", dash: true },
    ] },
    grid: { series: [
        { col: "grid_voltage", label: "Voltage", color: "grid", unit: "V" },
        { col: "grid_frequency", label: "Frequency", color: "teal", unit: "Hz", dash: true, off: true },
    ] },
    loads: { series: [
        { col: "house_load", label: "House port", color: "load", unit: "W" },
        { col: "backup_load", label: "Backup port", color: "teal", unit: "W" },
    ] },
};

const DETAIL_ROWS = [
    ["Solar power", "pv_power", "W"], ["House use", "load_power", "W"],
    ["House port", "house_load", "W"], ["Backup port", "backup_load", "W"],
    ["Battery power", "battery_power", "W"], ["Battery level", "battery_soc", "%"],
    ["Battery health", "battery_soh", "%"], ["Battery voltage", "battery_voltage", "V"],
    ["Battery current", "battery_current", "A"],
    ["PV1 voltage", "pv1_voltage", "V"], ["PV1 current", "pv1_current", "A"],
    ["PV2 voltage", "pv2_voltage", "V"], ["PV2 current", "pv2_current", "A"],
    ["Grid voltage", "grid_voltage", "V"], ["Grid frequency", "grid_frequency", "Hz"],
];

/* ---------------- State ---------------- */
const MIN_ZOOM_S = 300;
const state = {
    period: "day",
    anchor: null,        // a time inside the chosen period; null = current
    zoom: null,          // { start, end } inside/around the period
    metric: "power",
    hidden: {},          // series switched on/off by hand: "metric:label" -> bool
};
let bounds = null;       // { min, max } of the whole recording
let rows = [];           // rows on screen
let shown = null;        // the window those rows were loaded for
let chart = null;
let bins = null;         // energy bars on screen
let hoverX = null;       // time (or bar index) under the cursor
let selection = null;    // { from, to } in px while dragging a zoom area
let loadToken = 0;
let lastLoadAt = 0;

const $ = (id) => document.getElementById(id);
const nowS = () => Date.now() / 1000;
const baseRange = () => HistoryTime.range(state.period, state.anchor, nowS(), bounds);
const currentRange = () => state.zoom || baseRange();
const isCurrent = (r) => r.end >= nowS() - 60;

/* ---------------- Formatting ---------------- */
const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
function fmtDate(ts, opts) {
    const d = new Date(ts * 1000);
    const o = Object.assign({ month: "short", day: "numeric" }, opts);
    if (d.getFullYear() !== new Date().getFullYear()) o.year = "numeric";
    return d.toLocaleDateString([], o);
}
const fmtFull = (ts) => new Date(ts * 1000).toLocaleDateString([],
    { weekday: "short", month: "short", day: "numeric", year: "numeric" });

function fmtNumber(v, unit) {
    if (v == null || !isFinite(v)) return NORMAL_DASH;
    const digits = unit === "W" || unit === "%" ? 0
        : unit === "kWh" ? (Math.abs(v) >= 100 ? 0 : Math.abs(v) >= 10 ? 1 : 2)
        : unit === "Hz" ? 2 : 1;
    const text = v.toLocaleString([], { minimumFractionDigits: digits, maximumFractionDigits: digits });
    return text === "-0" ? "0" : text;
}
const fmtValue = (v, unit) => v == null ? NORMAL_DASH : fmtNumber(v, unit) + " " + unit;

function fmtDuration(seconds) {
    if (seconds == null) return NORMAL_DASH;
    const m = Math.round(seconds / 60);
    if (m < 60) return m + " min";
    if (m < 48 * 60) return Math.floor(m / 60) + " h " + (m % 60) + " min";
    return Math.round(m / 60).toLocaleString() + " h";
}

function spanText(a, b) {
    const sameDay = HistoryTime.floor(a, "day") === HistoryTime.floor(b - 1, "day");
    if (sameDay) return fmtTime(a) + " \u2013 " + fmtTime(b);
    if (b - a < 3 * HistoryTime.DAY) return fmtDate(a) + ", " + fmtTime(a) + " \u2013 " + fmtDate(b) + ", " + fmtTime(b);
    return fmtDate(a) + " \u2013 " + fmtDate(b - 1);
}

// Title and small second line for the visible window.
function describe() {
    const r = currentRange(), now = nowS();
    if (state.zoom) {
        const oneDay = HistoryTime.floor(r.start, "day") === HistoryTime.floor(r.end - 1, "day");
        return [spanText(r.start, r.end), (oneDay ? fmtFull(r.start) + " \u00b7 " : "") + "zoomed in"];
    }
    const current = state.period !== "all" && now >= r.start && now <= r.end;
    switch (state.period) {
        case "hour":
            return [state.anchor == null ? "Last hour" : spanText(r.start, r.end), fmtFull(r.start)];
        case "day": {
            const yesterday = HistoryTime.add(HistoryTime.floor(now, "day"), "day", -1) === r.start;
            return [current ? "Today" : yesterday ? "Yesterday" : fmtDate(r.start, { weekday: "short" }),
                    current || yesterday ? fmtFull(r.start) : String(new Date(r.start * 1000).getFullYear())];
        }
        case "week": return [current ? "This week" : spanText(r.start, r.end), current ? spanText(r.start, r.end) : "Monday to Sunday"];
        case "month": return [new Date(r.start * 1000).toLocaleDateString([], { month: "long", year: "numeric" }), current ? "This month so far" : ""];
        case "year": return [String(new Date(r.start * 1000).getFullYear()), spanText(r.start, r.end)];
        default: return ["All recordings", bounds ? "Since " + fmtFull(bounds.min) : ""];
    }
}

/* ---------------- Changing the window ---------------- */
function changed() {
    hoverX = null;
    updateControls();
    writeUrl();
    load();
}

function setPeriod(period) {
    // Keep looking at the same moment when switching, e.g. Day -> Week.
    const r = currentRange();
    const wasCurrent = state.zoom ? isCurrent(r) : state.anchor == null;
    if (state.period !== "all" || state.zoom) {
        // From a longer period to a shorter one, start at its end-most data.
        const last = Math.min(r.end, bounds ? bounds.max : nowS()) - 1;
        state.anchor = wasCurrent ? null : Math.max(r.start, last);
    }
    state.period = period;
    state.zoom = null;
    if (period === "all") state.anchor = null;
    changed();
}

function goToDate(ts) {
    state.anchor = HistoryTime.floor(ts, state.period) >= HistoryTime.floor(nowS(), state.period) ? null : ts;
    state.zoom = null;
    changed();
}

function goToNow() {
    state.anchor = null;
    state.zoom = null;
    changed();
}

function limits() {
    return { min: bounds ? bounds.min : -Infinity, max: nowS() };
}

function step(dir) {
    if (!canStep(dir)) return;
    if (state.zoom) {
        const span = state.zoom.end - state.zoom.start;
        setZoom(state.zoom.start + dir * span, state.zoom.end + dir * span);
        return;
    }
    // Stepping back from the rolling "last hour" goes to the previous full hour.
    const from = HistoryTime.floor(state.anchor == null ? nowS() : state.anchor, state.period);
    goToDate(HistoryTime.add(from, state.period, dir));
}

function canStep(dir) {
    if (state.period === "all" && !state.zoom) return false;
    const r = currentRange(), lim = limits();
    if (dir < 0) return r.start > lim.min + 1;
    return state.zoom ? r.end < lim.max - 1 : state.anchor != null;
}

function setZoom(start, end) {
    const lim = limits(), base = baseRange();
    let span = Math.max(MIN_ZOOM_S, end - start);
    let s = (start + end) / 2 - span / 2, e = s + span;
    if (e > lim.max) { e = lim.max; s = e - span; }
    if (s < lim.min) { s = lim.min; e = Math.min(lim.max, s + span); }
    // Zoomed out to the whole period (or beyond): simply show the period.
    state.zoom = s <= base.start + 1 && e >= Math.min(base.end, lim.max) - 1 ? null : { start: s, end: e };
    changed();
}

function zoomBy(factor, centre) {
    const r = currentRange();
    const end = Math.min(r.end, nowS());          // ignore the empty future
    const span = end - r.start;
    if (factor > 1 && !state.zoom) {              // zoom out = next longer period
        const i = HistoryTime.PERIODS.indexOf(state.period);
        if (i >= 0) setPeriod(HistoryTime.PERIODS[i + 1] || "all");
        return;
    }
    const c = centre == null ? (r.start + end) / 2 : centre;
    const next = span * factor;
    const left = (c - r.start) / span;            // keep the point under the cursor still
    setZoom(c - next * left, c + next * (1 - left));
}

/* ---------------- Loading ---------------- */
async function load(quiet) {
    const token = ++loadToken;
    const r = currentRange();
    const from = bounds ? Math.max(r.start, bounds.min) : r.start;
    const to = Math.min(r.end, nowS());
    const span = to - from;
    lastLoadAt = Date.now();
    const card = $("history-chart-card");
    const timer = quiet ? null : setTimeout(() => card.classList.add("is-loading"), 150);
    try {
        let data = [];
        if (span > 0) {
            if (span <= 900) data = await fetchReadings(from, to, 1000);
            // Old raw rows may have been trimmed; the per-minute history stays.
            if (!data.length) data = await fetchHistoryBuckets(from, to, span > 2 * HistoryTime.DAY ? 960 : 480);
        }
        if (token !== loadToken) return;              // a newer request took over
        for (const row of data) {
            row.load_power = row.house_load == null && row.backup_load == null
                ? null : (row.house_load || 0) + (row.backup_load || 0);
        }
        rows = data;
        shown = r;
        setMessage(rows.length ? null : "empty");
        status(rows.length ? (isCurrent(r) ? "Updated " + fmtTime(nowS()) : "") : "");
        render();
    } catch (err) {
        if (token !== loadToken) return;
        console.error("history load failed", err);
        status("Could not load");
        if (quiet && rows.length) return;             // keep the chart on screen
        rows = [];
        shown = r;
        setMessage("error");
        render();
    } finally {
        clearTimeout(timer);
        if (token === loadToken) card.classList.remove("is-loading");
    }
}

function status(text) {
    const el = $("history-status");
    if (el) el.textContent = text;
}

function setMessage(kind) {
    const box = $("history-message");
    box.hidden = !kind;
    if (!kind) return;
    $("history-message-text").textContent = kind === "empty"
        ? "Nothing was recorded in this period." : "Could not load the history.";
    const btn = $("history-message-btn");
    btn.textContent = kind === "empty" ? "Go to latest" : "Try again";
    btn.onclick = kind === "empty" ? goToNow : () => load();
}

/* ---------------- Chart ---------------- */
function themeColors() {
    const cs = getComputedStyle(document.documentElement);
    const v = (name) => cs.getPropertyValue(name).trim();
    return {
        solar: v("--solar"), load: v("--load"), battery: v("--battery"),
        grid: v("--grid"), teal: v("--teal"), text: v("--text-tertiary"),
        line: v("--hairline"), strong: v("--text-secondary"), tint: v("--tint"),
    };
}
let COLORS = themeColors();

const isHidden = (s) => {
    const key = state.metric + ":" + s.label;
    return key in state.hidden ? state.hidden[key] : !!s.off;
};

function tickLabel(ts, unit) {
    const d = new Date(ts * 1000);
    if (unit === "month") {
        return d.toLocaleDateString([], d.getMonth() === 0 ? { year: "numeric" } : { month: "short" });
    }
    if (unit === "day" || (d.getHours() === 0 && d.getMinutes() === 0)) return fmtDate(ts, { year: undefined });
    return d.toLocaleTimeString([], d.getMinutes() ? { hour: "numeric", minute: "2-digit" } : { hour: "numeric" });
}

// Points for one line; a null point breaks the line where data is missing.
function points(col) {
    const gap = Math.max(HistoryEnergy.maxGap(rows) * 2, 60);
    const out = [];
    let prev = null;
    for (const r of rows) {
        if (prev != null && r.ts_unix - prev > gap) out.push({ x: (prev + r.ts_unix) / 2, y: null });
        out.push({ x: r.ts_unix, y: r[col] == null ? null : r[col] });
        prev = r.ts_unix;
    }
    return out;
}

// Crosshair, and the shaded area while dragging a zoom.
const overlayPlugin = {
    id: "historyOverlay",
    afterDatasetsDraw(c) {
        const { ctx, chartArea: a } = c;
        ctx.save();
        if (selection) {
            const x0 = Math.max(a.left, Math.min(selection.from, selection.to));
            const x1 = Math.min(a.right, Math.max(selection.from, selection.to));
            ctx.globalAlpha = 0.18;
            ctx.fillStyle = COLORS.tint;
            ctx.fillRect(x0, a.top, x1 - x0, a.bottom - a.top);
        } else if (hoverX != null && !METRICS[state.metric].bars) {
            const x = c.scales.x.getPixelForValue(hoverX);
            ctx.strokeStyle = COLORS.strong;
            ctx.setLineDash([4, 4]);
            ctx.beginPath(); ctx.moveTo(x, a.top); ctx.lineTo(x, a.bottom); ctx.stroke();
            ctx.setLineDash([]);
            const row = rowAt(hoverX);
            c.data.datasets.forEach((ds, i) => {
                const v = row && row[ds.col];
                if (v == null || !c.isDatasetVisible(i)) return;
                ctx.fillStyle = ds.borderColor;
                ctx.beginPath();
                ctx.arc(x, c.scales[ds.yAxisID].getPixelForValue(v), 4, 0, Math.PI * 2);
                ctx.fill();
            });
        }
        ctx.restore();
    },
};

function render() {
    const metric = METRICS[state.metric];
    const canvas = $("history-chart");
    const r = shown || currentRange();
    const units = [...new Set(metric.series.filter((s) => !isHidden(s)).map((s) => s.unit))];
    const axis = (s) => units.indexOf(s.unit) === 1 ? "y2" : "y";
    const narrow = canvas.parentElement.clientWidth < 560;

    let datasets, x;
    if (metric.bars) {
        const unit = HistoryEnergy.binUnit(r.end - r.start);
        bins = Object.assign({ unit }, HistoryEnergy.bins(rows, r.start, r.end, unit, metric.series));
        datasets = metric.series.map((s, i) => ({
            col: s.col, data: bins.values[i], hidden: isHidden(s), yAxisID: "y",
            backgroundColor: COLORS[s.color], borderColor: COLORS[s.color],
            borderRadius: 4, maxBarThickness: 40, categoryPercentage: 0.75,
        }));
        x = {
            type: "category", grid: { display: false }, border: { color: COLORS.line },
            ticks: { color: COLORS.text, maxRotation: 0, autoSkip: true, autoSkipPadding: 14,
                     callback: (i) => tickLabel(bins.starts[i], unit === "10min" || unit === "hour" ? "time" : unit) },
        };
    } else {
        bins = null;
        datasets = metric.series.map((s) => ({
            col: s.col, data: points(s.col), hidden: isHidden(s), yAxisID: axis(s),
            borderColor: COLORS[s.color], backgroundColor: COLORS[s.color] + "2b",
            fill: s.fill ? "origin" : false, borderDash: s.dash ? [6, 4] : [],
            borderWidth: 2, pointRadius: rows.length === 1 ? 3 : 0, pointHoverRadius: 0, tension: 0.2, spanGaps: false,
        }));
        const t = HistoryTime.ticks(r.start, r.end, narrow ? 5 : 9);
        x = {
            type: "linear", min: r.start, max: r.end,
            grid: { color: COLORS.line }, border: { color: COLORS.line },
            afterBuildTicks: (a) => { a.ticks = t.values.map((value) => ({ value })); },
            ticks: { color: COLORS.text, maxRotation: 0, autoSkip: true, autoSkipPadding: 8,
                     callback: (v) => tickLabel(v, t.unit) },
        };
    }

    const yAxis = (unit, second) => ({
        display: !!unit, position: second ? "right" : "left",
        min: metric.min, max: metric.max,
        beginAtZero: ["W", "kWh", "A"].includes(unit),
        title: { display: !!unit, text: unit || "", color: COLORS.text },
        grid: { color: COLORS.line, drawOnChartArea: !second }, border: { display: false },
        ticks: { color: COLORS.text, maxTicksLimit: 8 },
    });
    const config = {
        type: metric.bars ? "bar" : "line",
        data: { labels: metric.bars ? bins.starts : undefined, datasets },
        options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            normalized: true, events: [], parsing: metric.bars ? undefined : false,
            plugins: { legend: { display: false }, tooltip: { enabled: false } },
            scales: { x, y: yAxis(units[0]), ...(units[1] ? { y2: yAxis(units[1], true) } : {}) },
        },
        plugins: [overlayPlugin],
    };
    if (chart) chart.destroy();
    chart = new Chart(canvas, config);
    canvas.setAttribute("aria-label", document.querySelector(".metric-btn.active").textContent.trim() + ", " + describe()[0]);

    const opens = bins && { day: "day", month: "month" }[bins.unit];
    $("history-hint-mouse").textContent = opens
        ? "Click a bar to open that " + opens + ". Drag across the chart to zoom in."
        : "Drag across the chart to zoom in.";

    renderLegend();
    renderReadout();
    renderSummary();
    renderDetails();
}

/* ---------------- Legend + values under the cursor ---------------- */
function renderLegend() {
    const el = $("history-legend");
    el.textContent = "";
    METRICS[state.metric].series.forEach((s) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "legend-chip";
        btn.setAttribute("aria-pressed", String(!isHidden(s)));
        btn.title = isHidden(s) ? "Show " + s.label : "Hide " + s.label;
        const dot = document.createElement("span");
        dot.className = "legend-swatch" + (s.dash ? " dashed" : "");
        dot.style.color = COLORS[s.color];
        const name = document.createElement("span");
        name.textContent = s.label;
        const value = document.createElement("strong");
        btn.append(dot, name, value);
        btn.addEventListener("click", () => {
            const series = METRICS[state.metric].series;
            const visible = series.filter((x) => !isHidden(x));
            if (visible.length === 1 && visible[0] === s) return;   // never an empty chart
            state.hidden[state.metric + ":" + s.label] = !isHidden(s);
            try { localStorage.setItem("history:hidden", JSON.stringify(state.hidden)); } catch (e) { /* optional */ }
            const index = series.indexOf(s);
            render();
            $("history-legend").children[index].focus();
        });
        el.appendChild(btn);
    });
}

// The recorded row nearest to a time, or null inside a gap.
function rowAt(ts) {
    if (!rows.length) return null;
    let lo = 0, hi = rows.length - 1;
    while (hi - lo > 1) {
        const mid = (lo + hi) >> 1;
        if (rows[mid].ts_unix <= ts) lo = mid; else hi = mid;
    }
    const row = Math.abs(rows[lo].ts_unix - ts) <= Math.abs(rows[hi].ts_unix - ts) ? rows[lo] : rows[hi];
    return Math.abs(row.ts_unix - ts) <= Math.max(60, HistoryEnergy.maxGap(rows) * 2) ? row : null;
}

function binText(i) {
    const a = bins.starts[i], b = HistoryTime.add(a, bins.unit, 1);
    if (bins.unit === "month") return new Date(a * 1000).toLocaleDateString([], { month: "long", year: "numeric" });
    if (bins.unit === "day") return fmtDate(a, { weekday: "short" });
    return fmtDate(a, { weekday: "short" }) + ", " + spanText(a, b);
}

function renderReadout() {
    const metric = METRICS[state.metric];
    const chips = $("history-legend").children;
    let caption, value;
    if (metric.bars) {
        caption = hoverX == null ? "Total for this period" : binText(hoverX);
        value = (s, i) => hoverX == null ? HistoryEnergy.total(rows, s.col, s.sign) : bins.values[i][hoverX];
    } else if (hoverX == null) {
        caption = "Average for this period";
        value = (s) => stats(s.col).avg;
    } else {
        const row = rowAt(hoverX), ts = row ? row.ts_unix : hoverX;
        const day = shown.end - shown.start > HistoryTime.DAY * 1.1 ? fmtDate(ts, { weekday: "short" }) + ", " : "";
        caption = day + fmtTime(ts) + (row ? "" : " \u00b7 not recorded");
        value = (s) => row ? row[s.col] : null;
    }
    $("history-readout").textContent = rows.length ? caption : "";
    metric.series.forEach((s, i) => {
        const v = value(s, i);
        let text = fmtValue(v, s.unit);
        if (s.battery && v != null && Math.round(v) !== 0) {
            text = fmtValue(Math.abs(v), s.unit) + (v < 0 ? " charging" : " supplying");
        }
        chips[i].querySelector("strong").textContent = text;
    });
}

/* ---------------- Summary + details ---------------- */
function stats(col) {
    let sum = 0, weight = 0, min = null, max = null;
    for (const r of rows) {
        const v = r[col];
        if (v == null) continue;
        const w = r.samples != null ? r.samples : 1;
        sum += v * w; weight += w;
        const high = col === "pv_power" && r.pv_power_max != null ? r.pv_power_max : v;
        if (min == null || v < min) min = v;
        if (max == null || high > max) max = high;
    }
    return { avg: weight ? sum / weight : null, min, max };
}

function gridSeconds() {
    if (!rows.length) return null;
    if (rows[0].grid_seconds != null) return rows.reduce((a, r) => a + (r.grid_seconds || 0), 0);
    const limit = HistoryEnergy.maxGap(rows);
    let total = 0;
    for (let i = 1; i < rows.length; i++) {
        const dt = rows[i].ts_unix - rows[i - 1].ts_unix;
        if (dt > 0 && dt <= limit && rows[i - 1].grid_voltage >= 50 && rows[i].grid_voltage >= 50) total += dt;
    }
    return total;
}

function renderSummary() {
    const kwh = (col, sign) => fmtValue(HistoryEnergy.total(rows, col, sign), "kWh");
    const soc = stats("battery_soc");
    $("sum-solar").textContent = kwh("pv_power");
    $("sum-used").textContent = kwh("load_power");
    // Charging and discharging inside one averaged point cancel out, so these
    // two read somewhat low once points are more than a few minutes wide.
    const about = rows.length > 1 && HistoryEnergy.maxGap(rows) > 900 ? "~" : "";
    $("sum-charged").textContent = about + kwh("battery_power", -1);
    $("sum-discharged").textContent = about + kwh("battery_power", 1);
    $("sum-soc").textContent = soc.min == null ? NORMAL_DASH
        : fmtNumber(soc.min, "%") + " \u2013 " + fmtNumber(soc.max, "%") + " %";
    $("sum-grid").textContent = fmtDuration(gridSeconds());
}

function renderDetails() {
    const body = $("history-details-body");
    body.textContent = "";
    for (const [label, col, unit] of DETAIL_ROWS) {
        const s = stats(col);
        const tr = document.createElement("tr");
        const th = document.createElement("th");
        th.scope = "row";
        th.textContent = label;
        tr.appendChild(th);
        for (const v of [s.min, s.avg, s.max]) {
            const td = document.createElement("td");
            td.textContent = fmtValue(v, unit);
            tr.appendChild(td);
        }
        body.appendChild(tr);
    }
}

/* ---------------- Controls ---------------- */
function dateInputValue(ts) {
    const d = new Date(ts * 1000), p = (n) => String(n).padStart(2, "0");
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
}

function updateControls() {
    const [title, sub] = describe();
    $("history-title").textContent = title;
    $("history-subtitle").textContent = sub || "\u00a0";
    $("history-prev").disabled = !canStep(-1);
    $("history-next").disabled = !canStep(1);
    $("history-now").disabled = state.anchor == null && !state.zoom;
    $("history-reset").hidden = !state.zoom;
    $("history-zoom-out").disabled = state.period === "all" && !state.zoom;
    const r = currentRange();
    $("history-zoom-in").disabled = Math.min(r.end, nowS()) - r.start <= MIN_ZOOM_S + 1;
    document.querySelectorAll(".period-btn").forEach((b) => {
        const on = b.dataset.period === state.period;
        b.classList.toggle("active", on);
        b.setAttribute("aria-pressed", String(on));
    });
    document.querySelectorAll(".metric-btn").forEach((b) => {
        const on = b.dataset.metric === state.metric;
        b.classList.toggle("active", on);
        b.setAttribute("aria-pressed", String(on));
        // Phones scroll the tabs sideways: keep the chosen one in view.
        if (on) b.parentElement.scrollLeft = b.offsetLeft - b.parentElement.offsetLeft - 60;
    });
    const input = $("history-date");
    input.value = dateInputValue(Math.min(r.start, nowS()));
    input.max = dateInputValue(nowS());
    if (bounds) input.min = dateInputValue(bounds.min);
}

function setupControls() {
    document.querySelectorAll(".period-btn").forEach((b) =>
        b.addEventListener("click", () => setPeriod(b.dataset.period)));
    document.querySelectorAll(".metric-btn").forEach((b) =>
        b.addEventListener("click", () => {
            state.metric = b.dataset.metric;
            hoverX = null;
            updateControls();
            writeUrl();
            render();
        }));
    $("history-prev").addEventListener("click", () => step(-1));
    $("history-next").addEventListener("click", () => step(1));
    $("history-now").addEventListener("click", goToNow);
    $("history-reset").addEventListener("click", () => { state.zoom = null; changed(); });
    $("history-zoom-in").addEventListener("click", () => zoomBy(0.5));
    $("history-zoom-out").addEventListener("click", () => zoomBy(2));

    const input = $("history-date");
    input.addEventListener("change", () => {
        const [y, m, d] = input.value.split("-").map(Number);
        if (!y || !m || !d) return;
        const ts = new Date(y, m - 1, d, 12).getTime() / 1000;
        if (ts > nowS() + HistoryTime.DAY || (bounds && ts < bounds.min - HistoryTime.DAY)) return;
        // "All" has no date to go to, so picking one means that day.
        if (state.period === "all") state.period = "day";
        goToDate(ts);
    });
    input.addEventListener("click", () => {
        try { input.showPicker(); } catch (e) { /* the browser opens it itself */ }
    });

    $("history-share").addEventListener("click", async (e) => {
        const btn = e.currentTarget, old = btn.textContent;
        try {
            await navigator.clipboard.writeText(location.href);
            btn.textContent = "Link copied";
            setTimeout(() => { btn.textContent = old; }, 1500);
        } catch (err) { window.prompt("Copy this link:", location.href); }
    });
    $("history-csv").addEventListener("click", exportCSV);

    document.addEventListener("keydown", (e) => {
        if (e.ctrlKey || e.metaKey || e.altKey || e.target.closest("input, select, textarea")) return;
        const act = { ArrowLeft: () => step(-1), ArrowRight: () => step(1),
                      "+": () => zoomBy(0.5), "=": () => zoomBy(0.5), "-": () => zoomBy(2),
                      Escape: () => { if (state.zoom) { state.zoom = null; changed(); } } }[e.key];
        if (act) { e.preventDefault(); act(); }
    });
}

function exportCSV() {
    if (!rows.length) return;
    const cols = ["pv1_voltage", "pv1_current", "pv2_voltage", "pv2_current", "pv_power",
                  "grid_voltage", "grid_frequency", "battery_voltage", "battery_current",
                  "battery_power", "battery_soc", "battery_soh", "house_load", "backup_load",
                  "load_power", "samples"];
    const lines = ["ts_unix,time," + cols.join(",")];
    for (const r of rows) {
        const d = new Date(r.ts_unix * 1000), p = (n) => String(n).padStart(2, "0");
        const time = dateInputValue(r.ts_unix) + " " + [d.getHours(), d.getMinutes(), d.getSeconds()].map(p).join(":");
        lines.push([r.ts_unix, time, ...cols.map((c) => r[c] == null ? "" : r[c])].join(","));
    }
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8" }));
    a.download = "solis-" + state.period + "-" + dateInputValue(shown.start) + ".csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

/* ---------------- Mouse and touch on the chart ----------------
   Mouse: hover reads values, drag selects an area to zoom, double-click resets.
   Touch: slide reads values, pinch zooms; vertical swipes still scroll.
   Energy bars: click one to open that day or month.
---------------------------------------------------------------- */
function setupChartInput() {
    const area = $("history-chart-area");
    const pointers = new Map();
    let down = null, pinch = null, touchTimer = null;

    const px = (e) => e.clientX - $("history-chart").getBoundingClientRect().left;
    const timeAt = (x) => {
        const a = chart.chartArea;
        const f = Math.max(0, Math.min(1, (x - a.left) / (a.right - a.left)));
        return shown.start + f * (shown.end - shown.start);
    };
    const barAt = (x) => {
        const a = chart.chartArea, n = bins.starts.length;
        return Math.max(0, Math.min(n - 1, Math.floor((x - a.left) / (a.right - a.left) * n)));
    };
    const setHover = (x) => {
        hoverX = x == null || !rows.length ? null : bins ? barAt(x) : timeAt(x);
        renderReadout();
        chart.draw();
    };

    area.addEventListener("pointerdown", (e) => {
        if (!chart || !shown || e.button > 0) return;
        pointers.set(e.pointerId, px(e));
        if (e.pointerType === "touch" && pointers.size === 2) {
            const [a, b] = [...pointers.values()];
            pinch = { dist: Math.max(20, Math.abs(a - b)), centre: timeAt((a + b) / 2), factor: 1 };
            down = null;
            return;
        }
        down = { x: px(e), touch: e.pointerType === "touch" };
        if (down.touch) setHover(down.x);
        else area.setPointerCapture(e.pointerId);
    });

    area.addEventListener("pointermove", (e) => {
        if (!chart || !shown) return;
        const x = px(e);
        if (pointers.has(e.pointerId)) pointers.set(e.pointerId, x);
        if (pinch) {
            const [a, b] = [...pointers.values()];
            pinch.factor = pinch.dist / Math.max(20, Math.abs(a - b));
            return;
        }
        if (down && !down.touch && Math.abs(x - down.x) > 6) {
            selection = { from: down.x, to: x };
            hoverX = null;
            const t = [timeAt(down.x), timeAt(x)].sort((a, b) => a - b);
            chart.draw();
            $("history-readout").textContent = "Zoom to " + spanText(t[0], t[1]);
            return;
        }
        if (!down || down.touch) setHover(x);
    });

    const finish = (e) => {
        pointers.delete(e.pointerId);
        if (e.pointerType === "touch") {      // keep the values readable, then let go
            clearTimeout(touchTimer);
            touchTimer = setTimeout(() => { if (!pointers.size && chart) setHover(null); }, 8000);
        }
        if (pinch) {
            if (pointers.size < 2) {
                const p = pinch;
                pinch = null;
                if (Math.abs(p.factor - 1) > 0.1) zoomBy(p.factor, Math.min(p.centre, nowS()));
            }
            return;
        }
        const start = down, sel = selection;
        down = null;
        selection = null;
        if (!start || !chart || e.type === "pointercancel") { if (chart) chart.draw(); return; }
        if (sel) {
            const t = [timeAt(sel.from), timeAt(sel.to)].sort((a, b) => a - b);
            if (t[0] < nowS()) setZoom(t[0], t[1]);
            else setHover(null);
        } else if (bins && !start.touch) {
            openBar(barAt(start.x));
        }
    };
    area.addEventListener("pointerup", finish);
    area.addEventListener("pointercancel", finish);
    area.addEventListener("pointerleave", (e) => {
        if (e.pointerType !== "touch" && !down && chart) setHover(null);
    });
    area.addEventListener("dblclick", () => {
        if (state.zoom && !bins) { state.zoom = null; changed(); }
    });
    // Ctrl + wheel (and trackpad pinch) zooms; a plain wheel scrolls the page.
    let wheelTimer = null, wheelFactor = 1;
    area.addEventListener("wheel", (e) => {
        if (!e.ctrlKey || !chart || !shown) return;
        e.preventDefault();
        wheelFactor *= Math.exp(Math.max(-60, Math.min(60, e.deltaY)) * 0.01);
        const centre = Math.min(timeAt(px(e)), nowS());
        clearTimeout(wheelTimer);
        wheelTimer = setTimeout(() => { const f = wheelFactor; wheelFactor = 1; zoomBy(f, centre); }, 120);
    }, { passive: false });
}

function openBar(i) {
    const target = { day: "day", month: "month" }[bins.unit];
    if (!target || bins.values.every((v) => v[i] == null)) return;
    state.period = target;
    goToDate(bins.starts[i] + 1);
}

/* ---------------- Link to a view ---------------- */
function writeUrl() {
    const p = new URLSearchParams({ period: state.period, show: state.metric });
    if (state.anchor != null) p.set("at", Math.round(state.anchor));
    if (state.zoom) { p.set("s", Math.round(state.zoom.start)); p.set("e", Math.round(state.zoom.end)); }
    try { history.replaceState(null, "", location.pathname + "?" + p); } catch (e) { /* optional */ }
}

function readUrl() {
    const p = new URLSearchParams(location.search);
    const num = (k) => p.get(k) && isFinite(Number(p.get(k))) ? Number(p.get(k)) : null;
    // Links shared from the previous version of this page used "view" and "t".
    const old = { seconds: "hour", minutes: "hour", hours: "week", days: "month", months: "year", all: "all" };
    const period = p.get("period") || old[p.get("view")];
    if (period === "all" || HistoryTime.PERIODS.includes(period)) state.period = period;
    if (Object.hasOwn(METRICS, p.get("show") || "")) state.metric = p.get("show");
    const at = num("at") != null ? num("at") : num("t");
    if (at != null && at > 0 && at < nowS() && state.period !== "all") state.anchor = at;
    const s = num("s"), e = num("e");
    if (s != null && e != null && s > 0 && e - s >= 60 && s < nowS()) {
        state.zoom = { start: s, end: Math.min(e, nowS()) };
        if (state.period !== "all" && state.anchor == null && !isCurrent(state.zoom)) state.anchor = (s + e) / 2;
    }
}

/* ---------------- Start ---------------- */
document.addEventListener("DOMContentLoaded", async () => {
    try { state.hidden = JSON.parse(localStorage.getItem("history:hidden")) || {}; } catch (e) { /* optional */ }
    readUrl();
    setupControls();
    setupChartInput();
    updateControls();
    const gotBounds = fetchHistoryBounds().then((b) => { bounds = b; }).catch(() => {});
    // Wait for the recording's limits, but never hold the first chart up long.
    await Promise.race([gotBounds, new Promise((r) => setTimeout(r, 2500))]);
    updateControls();
    load();
    gotBounds.then(updateControls);

    // Follow new data while the window includes now.
    setInterval(() => {
        const r = currentRange();
        if (document.hidden || hoverX != null || selection || !isCurrent(r)) return;
        const every = r.end - r.start > 2 * HistoryTime.DAY ? 300 : 30;
        if (Date.now() - lastLoadAt < every * 1000 - 1000) return;
        updateControls();
        load(true);
    }, 10000);

    let width = 0;
    window.addEventListener("resize", () => {
        const w = $("history-chart-area").clientWidth;
        if (chart && (w < 560) !== (width < 560)) render();
        width = w;
    });
    window.addEventListener("themechange", () => { COLORS = themeColors(); if (chart) render(); });
});
