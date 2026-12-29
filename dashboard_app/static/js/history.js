/* ============================================================
   History page: one large chart that works like a trading chart. Drag to
   move through time, scroll or pinch to zoom, drag a scale to stretch it.

   This file is identical in web/ and dashboard_app/static/. Data comes from
   the deployment-specific common.js: fetchReadings, fetchHistoryBuckets and
   fetchHistoryBounds. The HistoryTime and HistoryEnergy parts are pure and
   covered by tests/test_history_page.py.
   ============================================================ */

/* ---------------- Time periods (local calendar) ---------------- */
const HistoryTime = (() => {
    const HOUR = 3600, DAY = 86400, MIN_SPAN = 300;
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
    // `finest` ("day" or "month") rules out anything finer, for energy bars.
    function ticks(start, end, max, finest) {
        const span = end - start;
        const minutes = [1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360, 720];
        const step = finest ? null : minutes.find((m) => span / (m * 60) <= max);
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
        const days = finest === "month" ? null : [1, 2, 3, 7, 14].find((n) => span / (n * DAY) <= max);
        if (days) {
            // Count from a fixed Monday, so labels stay put while dragging.
            let from = floor(start, "day");
            const d = new Date(from * 1000);
            const dayNo = Math.round(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 864e5) - 4;
            from = add(from, "day", -(((dayNo % days) + days) % days));
            for (let t = from; t <= end; t = add(t, "day", days)) if (t >= start) out.push(t);
            return { unit: "day", values: out };
        }
        const months = [1, 2, 3, 6, 12].find((n) => span / (n * 30.4 * DAY) <= max) || 24;
        for (let t = floor(start, "year"); t <= end; t = add(t, "month", months)) if (t >= start) out.push(t);
        return { unit: "month", values: out };
    }

    // Keep a freely moved window sensible: not too short or long, and with at
    // least `keep` seconds of the recording (min..max) still in view.
    function clamp(start, end, min, max, keep) {
        const span = Math.min(Math.max(end - start, MIN_SPAN), Math.max(DAY, (max - min) * 1.3));
        let s = (start + end) / 2 - span / 2;
        s = Math.min(s, max - keep);
        s = Math.max(s, min + keep - span);
        return { start: s, end: s + span };
    }

    // Zoom by a factor while the time `at` stays under the cursor.
    function zoom(r, factor, at, min, max) {
        const longest = Math.max(DAY, (max - min) * 1.3);
        const span = Math.min(Math.max((r.end - r.start) * factor, MIN_SPAN), longest);
        const left = (at - r.start) / (r.end - r.start);
        return { start: at - span * left, end: at + span * (1 - left) };
    }

    return { HOUR, DAY, MIN_SPAN, PERIODS, floor, add, range, ticks, clamp, zoom };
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
const state = {
    period: "day",
    anchor: null,        // a time inside the chosen period; null = current
    view: null,          // { start, end } once moved by hand; null = the period
    metric: "power",
    hidden: {},          // series switched on/off by hand: "metric:label" -> bool
};
let bounds = null;       // { min, max } of the whole recording
let detail = null;       // { from, to, at, rows } sharp data for the window
let context = null;      // the same, wider and coarser, ready for dragging
let rows = [];           // recorded rows inside the window (for the totals)
let chart = null;
let bins = null;         // energy bars
let hoverX = null;       // time under the cursor
let hoverY = null;       // px, mouse only
let yManual = {};        // axis id -> { min, max } once stretched by hand
let moving = false;      // a drag, pinch or glide is going on
let loadToken = 0;
let contextToken = 0;

const $ = (id) => document.getElementById(id);
const nowS = () => Date.now() / 1000;
const baseRange = () => HistoryTime.range(state.period, state.anchor, nowS(), bounds);
const currentRange = () => state.view || baseRange();
const isCurrent = (r) => r.end >= nowS() - 60;
const firstTs = () => bounds ? bounds.min : nowS() - 366 * HistoryTime.DAY;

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
    if (m < 48 * 60) return Math.floor(m / 60) + " h" + (m % 60 ? " " + (m % 60) + " min" : "");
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
    if (state.view) {
        const oneDay = HistoryTime.floor(r.start, "day") === HistoryTime.floor(r.end - 1, "day");
        const days = (r.end - r.start) / HistoryTime.DAY;
        return [spanText(r.start, r.end), oneDay ? fmtFull(r.start)
            : days < 2 ? fmtDuration(r.end - r.start) : Math.round(days) + " days"];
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
// Jump to a period: loads and redraws everything.
function changed() {
    state.view = null;
    yManual = {};
    hoverX = hoverY = null;
    clearTimeout(settleTimer);
    updateControls();
    writeUrl();
    load();
}

function setPeriod(period) {
    // Keep looking at the same moment when switching, e.g. Day -> Week.
    const r = currentRange();
    const wasCurrent = state.view ? isCurrent(r) : state.anchor == null;
    if (state.period !== "all" || state.view) {
        const last = Math.min(r.end, bounds ? bounds.max : nowS()) - 1;
        state.anchor = wasCurrent ? null
            : Math.max(firstTs(), state.view ? Math.min((r.start + r.end) / 2, last) : Math.max(r.start, last));
    }
    state.period = period;
    if (period === "all") state.anchor = null;
    changed();
}

function goToDate(ts) {
    state.anchor = HistoryTime.floor(ts, state.period) >= HistoryTime.floor(nowS(), state.period) ? null : ts;
    changed();
}

// Back to the newest data, keeping the current zoom.
function goToNow() {
    if (!state.view) { state.anchor = null; changed(); return; }
    const span = state.view.end - state.view.start, end = nowS() + span * 0.05;
    moveTo({ start: end - span, end });
}

// Move or zoom freely. Redraws at once from loaded data; new data follows
// as soon as the movement pauses.
let settleTimer = null, frame = 0;
function moveTo(next) {
    const now = nowS(), old = currentRange(), min = firstTs();
    const inView = Math.max(0, Math.min(old.end, now) - Math.max(old.start, min));
    const span = next.end - next.start;
    const keep = Math.min(0.2, inView / (old.end - old.start)) * span;
    const v = HistoryTime.clamp(next.start, next.end, min, now, keep);
    v.at = now;
    state.view = v;
    state.anchor = now >= v.start && now <= v.end ? null
        : Math.min(Math.max((v.start + v.end) / 2, min), now);
    if (!frame) frame = requestAnimationFrame(() => { frame = 0; updateControls(); drawView(); });
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => { writeUrl(); load(true); }, 180);
}

function zoomAt(factor, at) {
    const r = currentRange(), now = nowS();
    moveTo(HistoryTime.zoom(r, factor, at == null ? Math.min((r.start + r.end) / 2, now) : at, firstTs(), now));
}

function pan(seconds) {
    const r = currentRange();
    moveTo({ start: r.start + seconds, end: r.end + seconds });
}

function resetView() {
    if (state.view) changed();
    else if (Object.keys(yManual).length) { yManual = {}; render(); }
}

/* ---------------- Loading ---------------- */
// The window widened to whole bars, so edge bars show their full energy.
function detailRange(r) {
    const unit = HistoryEnergy.binUnit(r.end - r.start);
    const last = HistoryTime.floor(r.end, unit);
    const from = HistoryTime.floor(r.start, unit);
    const to = last === r.end ? last : HistoryTime.add(last, unit, 1);
    return { from: bounds ? Math.max(from, bounds.min) : from, to: Math.min(to, nowS()) };
}

// Recorded data never changes, so only a block that reached "now" gets old.
const covers = (block, from, to, longest) => !!block && block.from <= from + 1 && block.to >= to - 30
    && block.to - block.from <= longest && (block.to < block.at - 60 || nowS() - block.at < 30);

async function fetchBlock(from, to, buckets) {
    let data = [];
    if (to > from) {
        if (to - from <= 1800) data = await fetchReadings(from, to, 1000);
        // Old raw rows may have been trimmed; the per-minute history stays.
        if (!data.length) data = await fetchHistoryBuckets(from, to, buckets);
    }
    for (const row of data) {
        row.load_power = row.house_load == null && row.backup_load == null
            ? null : (row.house_load || 0) + (row.backup_load || 0);
    }
    return { from, to, at: nowS(), rows: data };
}

// quiet: keep the chart as it is while loading (dragging, live updates).
async function load(quiet) {
    const token = ++loadToken;
    const need = detailRange(currentRange());
    const card = $("history-chart-card");
    const timer = quiet ? null : setTimeout(() => card.classList.add("is-loading"), 150);
    try {
        if (!covers(detail, need.from, need.to, (need.to - need.from) * 2)) {
            const block = await fetchBlock(need.from, need.to, need.to - need.from > 2 * HistoryTime.DAY ? 960 : 480);
            if (token !== loadToken) return;              // a newer request took over
            detail = block;
        }
        const r = currentRange();
        rows = detail.rows.filter((row) => row.ts_unix >= r.start && row.ts_unix <= r.end);
        setMessage(rows.length ? null : "empty");
        status(rows.length && isCurrent(r) ? "Updated " + fmtTime(detail.at) : "");
        render();
        loadContext(r);
    } catch (err) {
        if (token !== loadToken) return;
        console.error("history load failed", err);
        status("Could not load");
        const r = currentRange();
        // Keep whatever is on screen; explain only an empty chart.
        if (quiet && segments().some((g) => g.some((x) => x.ts_unix >= r.start && x.ts_unix <= r.end))) return;
        rows = [];
        setMessage("error");
        render();
    } finally {
        clearTimeout(timer);
        if (token === loadToken) card.classList.remove("is-loading");
    }
}

// Load the surroundings in the background, so dragging has something to show.
async function loadContext(r) {
    // Without supabase/rollup.sql a wide window costs many slow requests.
    if (typeof _fastRpcSupported !== "undefined" && _fastRpcSupported === false) return;
    const span = r.end - r.start, min = firstTs(), now = nowS();
    const want = (pad) => [Math.max(min, r.start - span * pad), Math.min(now, r.end + span * pad)];
    const [a, b] = want(1);
    if (covers(detail, a, b, Infinity) || covers(context, a, b, span * 10)) return;
    const token = ++contextToken;
    try {
        const block = await fetchBlock(...want(2), 960);
        if (token !== contextToken) return;
        context = block;
        drawView(true);
    } catch (err) { console.warn("history surroundings not loaded", err); }
}

// Loaded rows in time order: context, then detail, then context.
function segments() {
    const c = context ? context.rows : [];
    if (!detail) return [c];
    return [c.filter((r) => r.ts_unix < detail.from), detail.rows, c.filter((r) => r.ts_unix > detail.to)];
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
        line: v("--hairline"), strong: v("--text-secondary"), surface: v("--surface"),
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
    if (unit === "day" || (d.getHours() === 0 && d.getMinutes() === 0)) return d.toLocaleDateString([], { month: "short", day: "numeric" });
    return d.toLocaleTimeString([], d.getMinutes() ? { hour: "numeric", minute: "2-digit" } : { hour: "numeric" });
}

// Points for one line; a null point breaks the line where data is missing.
function points(col) {
    const out = [];
    let prev = null, prevGap = 0;
    for (const part of segments()) {
        const gap = Math.max(HistoryEnergy.maxGap(part) * 2, 60);
        part.forEach((r, i) => {
            const limit = i ? gap : Math.max(gap, prevGap);
            if (prev != null && r.ts_unix - prev > limit) out.push({ x: (prev + r.ts_unix) / 2, y: null });
            out.push({ x: r.ts_unix, y: r[col] == null ? null : r[col] });
            prev = r.ts_unix;
        });
        if (part.length) prevGap = gap;
    }
    return out;
}

// Energy bars for everything loaded; sharp data wins where it covers a bar.
function buildBins(unit, series) {
    const blocks = [context, detail].filter((b) => b && b.to > b.from);
    if (!blocks.length) return { unit, starts: [], values: series.map(() => []) };
    const from = Math.min(...blocks.map((b) => b.from)), to = Math.max(...blocks.map((b) => b.to));
    const out = { unit, ...HistoryEnergy.bins(context ? context.rows : [], from, to, unit, series) };
    if (detail) {
        const sharp = HistoryEnergy.bins(detail.rows, from, to, unit, series);
        out.starts.forEach((t, i) => {
            const whole = detail.from <= Math.max(t, firstTs()) + 1
                && detail.to >= Math.min(HistoryTime.add(t, unit, 1), nowS()) - 60;
            if (whole || !context) out.values.forEach((v, s) => { v[i] = sharp.values[s][i]; });
        });
    }
    return out;
}

// Index of the energy bar at a time, or -1.
function barAt(ts) {
    let i = bins.starts.length - 1;
    while (i >= 0 && bins.starts[i] > ts) i--;
    return i >= 0 && ts < HistoryTime.add(bins.starts[i], bins.unit, 1) ? i : -1;
}

function tag(ctx, text, x, y, a) {
    ctx.font = "600 11px Inter, system-ui, sans-serif";
    const w = ctx.measureText(text).width + 12;
    x = Math.max(0, Math.min(x, a.right - w));
    ctx.fillStyle = COLORS.strong;
    ctx.beginPath(); ctx.roundRect(x, y - 10, w, 20, 4); ctx.fill();
    ctx.fillStyle = COLORS.surface;
    ctx.textAlign = "left"; ctx.textBaseline = "middle";
    ctx.fillText(text, x + 6, y + 0.5);
}

// Crosshair with the time and value written on the scales.
const overlayPlugin = {
    id: "historyOverlay",
    afterDraw(c) {
        if (hoverX == null) return;
        const { ctx, chartArea: a } = c;
        const x = c.scales.x.getPixelForValue(hoverX);
        if (x < a.left - 1 || x > a.right + 1) return;
        ctx.save();
        ctx.strokeStyle = COLORS.strong;
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(x, a.top); ctx.lineTo(x, a.bottom);
        if (hoverY != null) { ctx.moveTo(a.left, hoverY); ctx.lineTo(a.right, hoverY); }
        ctx.stroke();
        ctx.setLineDash([]);
        if (!bins) {
            const row = rowAt(hoverX);
            c.data.datasets.forEach((ds, i) => {
                const v = row && row[ds.col];
                if (v == null || !c.isDatasetVisible(i)) return;
                const y = c.scales[ds.yAxisID].getPixelForValue(v);
                if (y < a.top || y > a.bottom) return;
                ctx.fillStyle = ds.borderColor;
                ctx.beginPath(); ctx.arc(x, y, 4, 0, Math.PI * 2); ctx.fill();
            });
        }
        if (hoverY != null) {
            const unit = c.options.scales.y.title.text;
            tag(ctx, fmtNumber(c.scales.y.getValueForPixel(hoverY), unit), 0, hoverY, a);
            const span = c.scales.x.max - c.scales.x.min;
            const text = span > 1.1 * HistoryTime.DAY ? fmtDate(hoverX) + ", " + fmtTime(hoverX) : fmtTime(hoverX);
            ctx.font = "600 11px Inter, system-ui, sans-serif";
            tag(ctx, text, x - ctx.measureText(text).width / 2 - 6, a.bottom + 13, a);
        }
        ctx.restore();
    },
};

// Put the current window (and any hand-stretched scale) on the chart options.
function applyView(options, datasets) {
    const r = currentRange();
    options.scales.x.min = r.start;
    options.scales.x.max = r.end;
    for (const id of ["y", "y2"]) {
        const axis = options.scales[id], hand = yManual[id], metric = METRICS[state.metric];
        if (!axis) continue;
        axis.min = hand ? hand.min : metric.min;
        axis.max = hand ? hand.max : metric.max;
    }
    if (bins) {
        const width = chart && chart.chartArea ? chart.chartArea.right - chart.chartArea.left
            : $("history-chart").parentElement.clientWidth - 60;
        const seconds = { "10min": 600, hour: 3600, day: HistoryTime.DAY, month: 30 * HistoryTime.DAY }[bins.unit];
        const count = datasets.filter((d) => !d.hidden).length || 1;
        const px = Math.max(1, Math.min(40, width * seconds / (r.end - r.start) * 0.75 / count));
        datasets.forEach((d) => { d.barThickness = px; });
    }
}

// Cheap redraw while moving. newData: also rebuild lines and bars.
function drawView(newData) {
    if (!chart) return;
    const r = currentRange();
    if (newData || (bins && bins.unit !== HistoryEnergy.binUnit(r.end - r.start))) { render(); return; }
    applyView(chart.options, chart.data.datasets);
    chart.update("none");
    if (moving || state.view) {
        const some = segments().some((g) => g.some((x) => x.ts_unix >= r.start && x.ts_unix <= r.end));
        if (some) setMessage(null);
    }
    renderReadout();
}

function render() {
    const metric = METRICS[state.metric];
    const canvas = $("history-chart");
    const r = currentRange();
    const units = [...new Set(metric.series.filter((s) => !isHidden(s)).map((s) => s.unit))];
    const axis = (s) => units.indexOf(s.unit) === 1 ? "y2" : "y";
    const maxTicks = canvas.parentElement.clientWidth < 560 ? 5 : 9;

    bins = metric.bars ? buildBins(HistoryEnergy.binUnit(r.end - r.start), metric.series) : null;
    // Day and month labels sit under the middle of their bar.
    const finest = bins && (bins.unit === "day" || bins.unit === "month") ? bins.unit : null;
    const middle = (t) => finest ? (t + HistoryTime.add(t, finest, 1)) / 2 : t;
    let tickUnit = "time";

    const datasets = metric.series.map((s, i) => bins ? {
        col: s.col, hidden: isHidden(s), yAxisID: "y", borderRadius: 4,
        data: bins.starts.map((t, k) => ({ x: (t + HistoryTime.add(t, bins.unit, 1)) / 2, y: bins.values[i][k] })),
        backgroundColor: COLORS[s.color], borderColor: COLORS[s.color],
    } : {
        col: s.col, data: points(s.col), hidden: isHidden(s), yAxisID: axis(s),
        borderColor: COLORS[s.color], backgroundColor: COLORS[s.color] + "2b",
        fill: s.fill ? "origin" : false, borderDash: s.dash ? [6, 4] : [],
        borderWidth: 2, pointRadius: rows.length === 1 ? 3 : 0, pointHoverRadius: 0, tension: 0.2, spanGaps: false,
    });
    const x = {
        type: "linear", offset: false,
        grid: { display: !bins, offset: false, color: COLORS.line }, border: { color: COLORS.line },
        afterBuildTicks: (a) => {
            const t = HistoryTime.ticks(a.min, a.max, maxTicks, finest);
            tickUnit = t.unit;
            a.ticks = t.values.map((v) => ({ value: middle(v) })).filter((v) => v.value <= a.max);
        },
        ticks: { color: COLORS.text, maxRotation: 0, autoSkip: true, autoSkipPadding: 8,
                 callback: (v) => tickLabel(finest ? HistoryTime.floor(v, finest) : v, tickUnit) },
    };
    const yAxis = (unit, second) => ({
        display: !!unit, position: second ? "right" : "left",
        beginAtZero: ["W", "kWh", "A"].includes(unit),
        title: { display: !!unit, text: unit || "", color: COLORS.text },
        grid: { color: COLORS.line, drawOnChartArea: !second }, border: { display: false },
        // A steady width: the chart must not shift sideways while dragging.
        afterFit: (a) => { a.width = Math.max(a.width, 58); },
        ticks: { color: COLORS.text, maxTicksLimit: 8, includeBounds: false },
    });
    const options = {
        responsive: true, maintainAspectRatio: false, animation: false,
        normalized: true, events: [], parsing: false,
        plugins: { legend: { display: false }, tooltip: { enabled: false } },
        scales: { x, y: yAxis(units[0]), ...(units[1] ? { y2: yAxis(units[1], true) } : {}) },
    };
    const type = bins ? "bar" : "line";
    applyView(options, datasets);
    if (chart && chart.config.type === type) {
        chart.data = { datasets };
        chart.options = options;
        chart.update("none");
    } else {
        if (chart) chart.destroy();
        chart = new Chart(canvas, { type, data: { datasets }, options, plugins: [overlayPlugin] });
    }
    canvas.setAttribute("aria-label", document.querySelector(".metric-btn.active").textContent.trim() + ", " + describe()[0]);

    const opens = bins && { day: "day", month: "month" }[bins.unit];
    $("history-hint-mouse").textContent = "Drag to move, scroll to zoom, drag a scale to stretch it, double-click to reset."
        + (opens ? " Click a bar to open that " + opens + "." : "");

    if ($("history-legend").dataset.key !== legendKey()) renderLegend();
    renderReadout();
    renderSummary();
    renderDetails();
}

/* ---------------- Legend + values under the cursor ---------------- */
const legendKey = () => JSON.stringify([state.metric, METRICS[state.metric].series.map(isHidden), COLORS]);
function renderLegend() {
    const el = $("history-legend");
    el.dataset.key = legendKey();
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
            yManual = {};
            render();
            $("history-legend").children[index].focus();
        });
        el.appendChild(btn);
    });
}

// The recorded row nearest to a time, or null inside a gap.
function rowAt(ts) {
    let best = null, bestGap = Infinity;
    for (const part of segments()) {
        if (!part.length) continue;
        let lo = 0, hi = part.length - 1;
        while (hi - lo > 1) {
            const mid = (lo + hi) >> 1;
            if (part[mid].ts_unix <= ts) lo = mid; else hi = mid;
        }
        const limit = Math.max(60, HistoryEnergy.maxGap(part) * 2);
        for (const row of [part[lo], part[hi]]) {
            const away = Math.abs(row.ts_unix - ts);
            if (away <= limit && away < bestGap) { best = row; bestGap = away; }
        }
    }
    return best;
}

function binText(i) {
    const a = bins.starts[i], b = HistoryTime.add(a, bins.unit, 1);
    if (bins.unit === "month") return new Date(a * 1000).toLocaleDateString([], { month: "long", year: "numeric" });
    if (bins.unit === "day") return fmtDate(a, { weekday: "short" });
    return fmtDate(a, { weekday: "short" }) + ", " + spanText(a, b);
}

// True once the loaded sharp data covers the window.
function settled() {
    const need = detailRange(currentRange());
    return covers(detail, need.from, need.to, (need.to - need.from) * 2);
}

function renderReadout() {
    const metric = METRICS[state.metric];
    const chips = $("history-legend").children;
    let caption, value;
    const bar = bins && hoverX != null ? barAt(hoverX) : -1;
    if (hoverX == null && (moving || !settled())) return;    // totals follow when it stops
    if (bins) {
        caption = bar < 0 ? "Total for this view" : binText(bar);
        value = (s, i) => bar < 0 ? HistoryEnergy.total(rows, s.col, s.sign) : bins.values[i][bar];
    } else if (hoverX == null) {
        caption = "Average for this view";
        value = (s) => stats(s.col).avg;
    } else {
        const row = rowAt(hoverX), ts = row ? row.ts_unix : hoverX, r = currentRange();
        const day = r.end - r.start > HistoryTime.DAY * 1.1 ? fmtDate(ts, { weekday: "short" }) + ", " : "";
        caption = day + fmtTime(ts) + (row ? "" : " \u00b7 not recorded");
        value = (s) => row ? row[s.col] : null;
    }
    $("history-readout").textContent = rows.length || hoverX != null ? caption : "";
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
    const r = currentRange();
    $("history-now").hidden = isCurrent(r);
    document.querySelectorAll(".period-btn").forEach((b) => {
        const on = !state.view && b.dataset.period === state.period;
        b.classList.toggle("active", on);
        b.setAttribute("aria-pressed", String(on));
    });
    document.querySelectorAll(".metric-btn").forEach((b) => {
        const on = b.dataset.metric === state.metric;
        b.classList.toggle("active", on);
        b.setAttribute("aria-pressed", String(on));
        if (on) slideThumb(b.parentElement, b);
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
            hoverX = hoverY = null;
            yManual = {};
            updateControls();
            writeUrl();
            render();
        }));
    $("history-now").addEventListener("click", goToNow);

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
        const quarter = (currentRange().end - currentRange().start) / 4;
        const act = { ArrowLeft: () => pan(-quarter), ArrowRight: () => pan(quarter),
                      "+": () => zoomAt(0.7), "=": () => zoomAt(0.7), "-": () => zoomAt(1 / 0.7),
                      Escape: resetView }[e.key];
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
    a.download = "solis-" + state.period + "-" + dateInputValue(currentRange().start) + ".csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

/* ---------------- Mouse and touch on the chart ----------------
   Mouse: drag moves through time, the wheel zooms at the cursor, dragging the
   time or value scale stretches it, double-click resets, hover reads values.
   Touch: drag moves (and glides on), pinch zooms, tap or hold reads values;
   vertical swipes still scroll the page.
   Energy bars: click one to open that day or month.
---------------------------------------------------------------- */
function setupChartInput() {
    const area = $("history-chart-area");
    const pointers = new Map();
    let drag = null, pinch = null, holdTimer = null, readTimer = null, glide = 0;

    const at = (e) => {
        const b = $("history-chart").getBoundingClientRect();
        return { x: e.clientX - b.left, y: e.clientY - b.top };
    };
    const width = () => chart.chartArea.right - chart.chartArea.left;
    const timeAt = (x) => {
        const r = currentRange();
        return r.start + (x - chart.chartArea.left) / width() * (r.end - r.start);
    };
    // Which part is under the pointer: the plot, the time scale or a value scale.
    const zone = (p) => {
        const a = chart.chartArea;
        if (p.y > a.bottom) return "x";
        if (p.x < a.left) return "y";
        if (p.x > a.right && chart.scales.y2) return "y2";
        return "plot";
    };
    const read = (p, mouse) => {
        const a = chart.chartArea;
        const inside = p && p.x >= a.left && p.x <= a.right && p.y <= a.bottom + 1;
        hoverX = inside ? timeAt(p.x) : null;
        hoverY = inside && mouse && p.y >= a.top ? p.y : null;
        renderReadout();
        chart.draw();
    };
    const stopGlide = () => { cancelAnimationFrame(glide); glide = 0; moving = pointers.size > 0; };

    const startDrag = (p, e) => {
        const scale = (id) => chart.scales[id] && { min: chart.scales[id].min, max: chart.scales[id].max };
        drag = { from: p, last: p, time: e.timeStamp, speed: 0, zone: zone(p), touch: e.pointerType === "touch",
                 range: currentRange(), y: { y: scale("y"), y2: scale("y2") }, moved: false, reading: false };
    };

    area.addEventListener("pointerdown", (e) => {
        if (!chart || e.button > 0 || e.target.closest("button")) return;
        stopGlide();
        const p = at(e);
        pointers.set(e.pointerId, p);
        clearTimeout(holdTimer);
        if (pointers.size === 2) {
            const [a, b] = [...pointers.values()], r = currentRange();
            pinch = { dist: Math.max(20, Math.abs(a.x - b.x)), time: timeAt((a.x + b.x) / 2), span: r.end - r.start };
            drag = null;
            moving = true;
            hoverX = hoverY = null;
            return;
        }
        startDrag(p, e);
        try { area.setPointerCapture(e.pointerId); } catch (err) { /* optional */ }
        if (drag.touch) {
            const mine = drag;
            holdTimer = setTimeout(() => { if (drag === mine && !mine.moved) { mine.reading = true; read(p); } }, 350);
        }
    });

    area.addEventListener("pointermove", (e) => {
        if (!chart) return;
        const p = at(e);
        if (pointers.has(e.pointerId)) pointers.set(e.pointerId, p);
        if (pinch) {
            if (pointers.size < 2) return;
            const [a, b] = [...pointers.values()], now = nowS();
            const longest = Math.max(HistoryTime.DAY, (now - firstTs()) * 1.3);
            const span = Math.min(longest, Math.max(HistoryTime.MIN_SPAN, pinch.span * pinch.dist / Math.max(20, Math.abs(a.x - b.x))));
            const start = pinch.time - ((a.x + b.x) / 2 - chart.chartArea.left) / width() * span;
            moveTo({ start, end: start + span });
            return;
        }
        if (!drag) {
            const z = zone(p);
            area.style.cursor = z === "x" ? "ew-resize" : z === "plot" ? "" : "ns-resize";
            read(p, e.pointerType !== "touch");
            return;
        }
        if (drag.reading) { read(p); return; }
        const dx = p.x - drag.from.x, dy = p.y - drag.from.y;
        if (!drag.moved) {
            if (Math.hypot(dx, dy) < (drag.touch ? 8 : 4)) return;
            drag.moved = moving = true;
            clearTimeout(holdTimer);
            hoverX = hoverY = null;
            area.classList.add("dragging");
        }
        const dt = e.timeStamp - drag.time;
        if (dt > 0) drag.speed = 0.6 * (p.x - drag.last.x) / dt + 0.4 * drag.speed;
        drag.last = p;
        drag.time = e.timeStamp;

        const r = drag.range, span = r.end - r.start;
        if (drag.zone === "plot") {
            const shift = -dx / width() * span;
            const height = chart.chartArea.bottom - chart.chartArea.top;
            for (const id of Object.keys(yManual)) {       // a stretched scale also moves up and down
                const from = drag.y[id], up = dy / height * (from.max - from.min);
                yManual[id] = { min: from.min + up, max: from.max + up };
            }
            if (dx || state.view) moveTo({ start: r.start + shift, end: r.end + shift });
            else drawView();
        } else if (drag.zone === "x") {                    // stretch time, right edge stays
            const edge = Math.min(r.end, Math.max(nowS(), r.start + span * 0.1));
            moveTo(HistoryTime.zoom(r, Math.exp(-dx * 0.005), edge, firstTs(), nowS()));
        } else {                                           // stretch values
            const from = drag.y[drag.zone], f = Math.exp(Math.max(-600, Math.min(600, dy)) * 0.005);
            const mid = from.min <= 0 && from.max >= 0 && METRICS[state.metric].max == null
                ? 0 : (from.min + from.max) / 2;
            yManual[drag.zone] = { min: mid + (from.min - mid) * f, max: mid + (from.max - mid) * f };
            drawView();
        }
    });

    const finish = (e) => {
        if (!pointers.delete(e.pointerId)) return;
        clearTimeout(holdTimer);
        if (pinch) {
            if (pointers.size < 2) pinch = null;
            if (pointers.size === 1) {                     // the other finger carries on as a drag
                startDrag([...pointers.values()][0], e);
                drag.moved = true;
            } else moving = false;
            return;
        }
        const d = drag;
        drag = null;
        moving = false;
        area.classList.remove("dragging");
        if (!d || !chart || e.type === "pointercancel") return;
        if (d.touch) {
            clearTimeout(readTimer);
            readTimer = setTimeout(() => { if (!pointers.size && chart) read(null); }, 8000);
        }
        if (!d.moved) {
            const bar = bins && d.zone === "plot" ? barAt(timeAt(d.from.x)) : -1;
            if (d.touch) { if (!d.reading) read(d.from); }
            else if (bar >= 0) openBar(bar);
            return;
        }
        // A flick keeps gliding on touch screens.
        if (d.touch && d.zone === "plot" && e.timeStamp - d.time < 60 && Math.abs(d.speed) > 0.25) {
            let speed = d.speed, last = performance.now();
            moving = true;
            const tick = (now) => {
                const dt = Math.min(50, now - last), r = currentRange();
                last = now;
                pan(-speed * dt / width() * (r.end - r.start));
                speed *= Math.exp(-dt / 325);
                if (Math.abs(speed) > 0.02) glide = requestAnimationFrame(tick);
                else { glide = 0; moving = false; }
            };
            glide = requestAnimationFrame(tick);
        }
    };
    area.addEventListener("pointerup", finish);
    area.addEventListener("pointercancel", finish);
    area.addEventListener("pointerleave", (e) => {
        if (e.pointerType !== "touch" && !drag && chart) read(null);
    });
    area.addEventListener("contextmenu", (e) => { if (drag && drag.touch) e.preventDefault(); });
    area.addEventListener("dblclick", (e) => {
        if (!chart || e.target.closest("button")) return;
        const z = zone(at(e));
        if (z === "y" || z === "y2") { delete yManual[z]; drawView(); }
        else resetView();
    });
    // Wheel zooms at the cursor; sideways scrolling (or Shift) moves.
    area.addEventListener("wheel", (e) => {
        if (!chart) return;
        e.preventDefault();
        stopGlide();
        const unit = [1, 16, 100][e.deltaMode] || 1;
        const dx = (e.deltaX || (e.shiftKey ? e.deltaY : 0)) * unit, dy = e.shiftKey ? 0 : e.deltaY * unit;
        if (Math.abs(dx) > Math.abs(dy)) {
            const r = currentRange();
            pan(dx / width() * (r.end - r.start));
        } else if (dy) {
            const p = at(e), a = chart.chartArea;
            const time = timeAt(Math.max(a.left, Math.min(a.right, p.x)));
            // With the newest data on screen, zooming in must not run into the future.
            zoomAt(Math.exp(Math.max(-150, Math.min(150, dy)) * (e.ctrlKey ? 0.01 : 0.0018)), Math.min(time, nowS()));
            if (hoverX != null) read(p, true);
        }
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
    if (state.view) { p.set("s", Math.round(state.view.start)); p.set("e", Math.round(state.view.end)); }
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
        state.view = { start: s, end: e, at: nowS() };
        if (state.period !== "all" && state.anchor == null && !isCurrent(state.view)) state.anchor = (s + e) / 2;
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
        const r = currentRange(), now = nowS();
        if (document.hidden || hoverX != null || moving || !isCurrent(r)) return;
        const every = r.end - r.start > 2 * HistoryTime.DAY ? 300 : 30;
        if (detail && now - detail.at < every - 1) return;
        if (state.view) {                                  // slide along with the clock
            const by = now - state.view.at;
            state.view = { start: r.start + by, end: r.end + by, at: now };
        }
        detail = null;
        updateControls();
        load(true);
    }, 10000);

    let width = 0;
    window.addEventListener("resize", () => {
        const w = $("history-chart-area").clientWidth;
        if (chart && (w < 560) !== (width < 560)) render();
        slideThumb(document.querySelector(".metric-tabs"), document.querySelector(".metric-btn.active"));
        width = w;
    });
    window.addEventListener("themechange", () => { COLORS = themeColors(); if (chart) render(); });
});
