/* ============================================================
   Dashboard display: turns a snapshot (see /api/status, or
   buildSnapshot() on the hosted site) into the page. Identical in web/ and
   dashboard_app/static/; fetching lives in each site's dashboard.js.
   ============================================================ */

/* ---------------- Energy flow logic (pure, tested) ---------------- */
const EnergyFlow = (() => {
    const ACTIVE_W = 20;      // smaller flows are measurement noise

    // Where the house's power comes from, as fractions that add up to 1.
    function shares(p) {
        const load = Math.max(0, p.load || 0);
        const battery = Math.max(0, p.battery || 0), grid = Math.max(0, p.grid || 0);
        const solar = Math.min(Math.max(0, p.solar || 0), Math.max(0, load - battery - grid));
        const sum = solar + battery + grid;
        if (!(load > 0) || !(sum > 0)) return { solar: 0, battery: 0, grid: 0 };
        return { solar: solar / sum, battery: battery / sum, grid: grid / sum };
    }

    // One plain sentence about what is happening now.
    function summary(p) {
        const from = [];
        if (p.solar > ACTIVE_W) from.push("solar");
        if (p.battery > ACTIVE_W) from.push("the battery");
        if (p.grid > ACTIVE_W) from.push("the grid");
        const doing = [];
        if (p.load > ACTIVE_W) doing.push("powering the house");
        if (p.battery < -ACTIVE_W) doing.push("charging the battery");
        if (p.grid < -ACTIVE_W) doing.push("feeding the grid");
        if (!from.length || !doing.length) {
            return p.solar == null && p.load == null ? "Waiting for data" : "Almost nothing is flowing right now";
        }
        const list = (a) => a.length < 2 ? a[0] : a.slice(0, -1).join(", ") + " and " + a[a.length - 1];
        const text = list(from) + (from.length > 1 ? " are " : " is ") + list(doing);
        return text[0].toUpperCase() + text.slice(1);
    }

    // Stream speed: gentle at low power, about four times faster at 5 kW.
    const speed = (watts) => Math.min(2.4, 0.6 + Math.abs(watts) / 2800);

    return { shares, summary, speed };
})();

/* ---------------- Helpers ---------------- */
const num = (f) => f && f.state === "available" && f.value != null && isFinite(Number(f.value))
    ? Number(f.value) : null;
const watts = (v) => Math.round(v).toLocaleString();
const watts0 = (v) => watts(v) === "-0" ? "0" : watts(v);
const roll = (id, v, format) => rollNumber(document.getElementById(id), v, format || watts0);
const set = setText;

function setPill(id, kind, text) {
    const el = document.getElementById(id);
    if (!el) return;
    if (!el.firstElementChild) {
        const dot = document.createElement("span");
        dot.className = "dot";
        el.replaceChildren(dot, document.createElement("span"));
    }
    if (el.className !== "status-pill pill-" + kind) el.className = "status-pill pill-" + kind;
    setText(el.lastElementChild, text);
}

/* ---------------- Status ---------------- */
function updateStatusBanner(snapshot) {
    if (snapshot.demo) setPill("system-pill", "warn", "Demo data");
    else if (snapshot.system && snapshot.system.online) setPill("system-pill", "ok", "Online");
    else setPill("system-pill", "error", "Offline");
    const connected = snapshot.grid && snapshot.grid.connected;
    if (connected === true) setPill("grid-status-pill", "ok", "Grid connected");
    else if (connected === false) setPill("grid-status-pill", "muted", "Off-grid");
    else setPill("grid-status-pill", "muted", "Grid unknown");
    const badge = document.getElementById("demo-badge");
    if (badge) badge.hidden = !snapshot.demo;
}

function updateAlerts(list) {
    const el = document.getElementById("alert-strip");
    if (!el) return;
    const alerts = list || [];
    const key = JSON.stringify(alerts);
    if (el.dataset.key === key) return;
    el.dataset.key = key;
    el.hidden = !alerts.length;
    el.replaceChildren(...alerts.map((a) => {
        const chip = document.createElement("span");
        chip.className = "alert-chip " + (a.severity === "critical" ? "critical" : "warning");
        chip.textContent = a.message || a.key || "Alert";
        return chip;
    }));
}

/* ---------------- Cards ---------------- */
function updateSolar(s) {
    roll("solar-power", num(s.power));
    set("pv1-voltage", renderField(s.pv1_voltage, 1));
    set("pv1-current", renderField(s.pv1_current, 1));
    set("pv2-voltage", renderField(s.pv2_voltage, 1));
    set("pv2-current", renderField(s.pv2_current, 1));
}

function updateBattery(b) {
    const soc = num(b.soc), power = num(b.power);
    roll("batt-soc", soc, (v) => v.toFixed(0));
    set("batt-soh", renderField(b.soh, 0));
    set("batt-voltage", renderField(b.voltage, 1));
    set("batt-current", renderField(b.current, 1));
    set("batt-capacity", renderField(b.capacity_kwh, 1));
    set("batt-power", power == null ? NORMAL_DASH : watts0(Math.abs(power)));
    set("batt-state", power == null ? "Power unknown" : power < -20 ? "Charging"
        : power > 20 ? "Supplying the house" : "Resting");
    const fill = document.getElementById("soc-ring-fill");
    if (fill) {
        fill.style.strokeDashoffset = 100 - Math.max(0, Math.min(100, soc || 0));
        fill.style.opacity = soc ? 1 : 0;
        fill.style.stroke = soc >= 50 ? "" : soc >= 20 ? "var(--warning)" : "var(--danger)";
    }
}

/* Time remaining comes from the state of charge, the pack capacity and a
   chosen consumption; it is an estimate, not a promise. */
let runtimeTouched = false;   // stop auto-filling the input once the user edits

function formatRuntime(hours) {
    if (hours == null || !isFinite(hours) || hours <= 0) return NORMAL_DASH;
    const totalMin = Math.round(hours * 60);
    if (totalMin < 1) return "<1m";
    if (totalMin < 60) return totalMin + "m";
    const h = Math.floor(totalMin / 60), m = totalMin % 60;
    if (h >= 48) return Math.round(h / 24) + "d";
    return m ? h + "h " + m + "m" : h + "h";
}

// Usable kWh (at the battery terminals) / AC load. An AC load draws more from
// the pack than it delivers, so divide by the inverter efficiency.
function batteryRuntime(soc, capKwh, loadW, reserveSoc, eff) {
    if (soc == null || capKwh == null || !(capKwh > 0) || !(loadW > 0)) return null;
    return capKwh * Math.max(0, soc - reserveSoc) / 100 * eff / (loadW / 1000);
}

function updateRuntime(snapshot) {
    const b = snapshot.battery || {}, rt = snapshot.runtime || {};
    const soc = num(b.soc), cap = num(b.capacity_kwh), power = num(b.power);
    const load = num(snapshot.load && snapshot.load.power);
    const reserve = rt.reserve_soc != null ? Number(rt.reserve_soc) : 10;
    const eff = rt.efficiency != null ? Number(rt.efficiency) : 0.93;

    const input = document.getElementById("runtime-load");
    if (input && !runtimeTouched && load != null && document.activeElement !== input) {
        const text = String(Math.round(load));
        if (input.value !== text) input.value = text;
    }
    const raw = input ? input.value.trim() : "";
    const loadW = raw !== "" && isFinite(Number(raw)) ? Number(raw) : load;
    set("batt-runtime", formatRuntime(batteryRuntime(soc, cap, loadW, reserve, eff)));

    // The diagram always uses the live load.
    const toFull = power != null && power < -20 && soc != null && soc < 100 && cap != null
        ? cap * (100 - soc) / 100 / (Math.abs(power) / 1000) : null;
    const left = toFull == null ? batteryRuntime(soc, cap, load, reserve, eff) : null;
    set("flow-batt-time", toFull != null ? formatRuntime(toFull) + " to full"
        : left != null ? "About " + formatRuntime(left) + " left" : "");

    set("batt-runtime-note", cap == null
        ? (typeof BATTERY_CAPACITY_KWH === "undefined" ? "Estimating pack capacity\u2026" : "Set BATTERY_CAPACITY_KWH in config.js")
        : !(loadW > 0) ? "Enter a load to estimate"
        : soc != null && soc <= reserve ? "At the " + reserve + "% reserve"
        : "of backup, down to " + reserve + "%");
}

function updateGrid(g) {
    const p = num(g.power), off = g.connected === false;
    const big = document.getElementById("grid-power");
    if (off) { if (big) { big._number = null; cancelAnimationFrame(big._roll); setText(big, "Off"); } }
    else roll("grid-power", p == null ? null : Math.abs(p));
    const unit = document.getElementById("grid-unit");
    if (unit) unit.hidden = off;
    set("grid-voltage", renderField(g.voltage, 1));
    set("grid-frequency", renderField(g.frequency, 2));
    set("grid-status-text", off ? "Running without the grid" : p == null ? "Power unknown"
        : p > 0 ? "Importing (estimate)" : p < 0 ? "Exporting (estimate)" : "Balanced (estimate)");
}

function updateLoad(l) {
    roll("load-power", num(l.power));
    set("house-load", renderField(l.house_load, 0));
    set("backup-load", renderField(l.backup_power, 0));
}

/* ---------------- Energy flow diagram ---------------- */
// Draw ring segments: list of [name, fraction], starting at the top.
function setRing(node, parts) {
    let start = 0;
    for (const [name, fraction] of parts) {
        const seg = node.querySelector('.seg[data-seg="' + name + '"]');
        const length = Math.max(0, Math.min(1, fraction)) * 100;
        seg.style.strokeDasharray = length + " 100";
        seg.style.strokeDashoffset = -start;
        seg.style.opacity = length > 0.5 ? 1 : 0;
        start += length;
    }
}

// power > 0 flows in the line's own direction (right or down), < 0 the other
// way. null = unknown, 0 = idle: both show the plain line.
function setLink(id, power, offline) {
    const el = document.getElementById(id);
    if (!el) return;
    const active = !offline && power != null && Math.round(Math.abs(power)) > 0;
    el.classList.toggle("offline", !!offline);
    el.classList.toggle("active", active);
    if (!active) return;
    el.classList.toggle("rev", power < 0);
    const rate = EnergyFlow.speed(power);
    if (Math.abs((el._rate || 0) - rate) < 0.08) return;
    const [stream] = el.querySelector("i").getAnimations();
    if (stream) { stream.updatePlaybackRate(rate); el._rate = rate; }   // no jump
}

function updateFlow(snapshot) {
    if (!document.getElementById("flow")) return;
    const offGrid = snapshot.grid.connected === false;
    let battery = num(snapshot.battery.power);
    const p = { solar: num(snapshot.solar.power), battery, load: num(snapshot.load.power),
                grid: offGrid ? 0 : num(snapshot.grid.power) };
    set("flow-hint", EnergyFlow.summary(p));

    // Battery: positive = supplying, negative = charging.
    roll("flow-solar-w", p.solar, (v) => watts0(v) + " W");
    roll("flow-load-w", p.load, (v) => watts0(v) + " W");
    const gridValue = document.getElementById("flow-grid-w");
    if (offGrid) { gridValue._number = null; cancelAnimationFrame(gridValue._roll); setText(gridValue, "Off"); }
    else roll("flow-grid-w", p.grid == null ? null : Math.abs(p.grid), (v) => watts0(v) + " W");

    const soc = num(snapshot.battery.soc);
    set("flow-batt-soc", soc == null ? NORMAL_DASH : soc.toFixed(0));
    roll("flow-batt-w", battery == null ? null : Math.abs(battery), (v) => watts0(v) + " W");
    set("flow-batt-note", battery == null ? "" : battery < -20 ? "Charging" : battery > 20 ? "Supplying" : "Idle");
    set("flow-solar-note", p.solar == null ? "" : p.solar > 20 ? "Producing" : "Not producing");
    set("flow-grid-note", offGrid ? "Disconnected" : p.grid > 0 ? "Importing" : p.grid < 0 ? "Exporting"
        : snapshot.grid.connected ? "Connected" : "");
    const s = EnergyFlow.shares(p);
    const names = { solar: "solar", battery: "battery", grid: "grid" };
    set("flow-load-note", Object.keys(names).filter((k) => s[k] >= 0.005)
        .map((k) => Math.round(s[k] * 100) + "% " + names[k]).join(" \u00b7 "));

    setRing(document.getElementById("flow-solar"), [["solar", p.solar > 20 ? 1 : 0]]);
    setRing(document.getElementById("flow-battery"), [["battery", (soc || 0) / 100]]);
    setRing(document.getElementById("flow-load"), Object.entries(s));
    setRing(document.getElementById("flow-grid"), [["grid", Math.abs(p.grid || 0) > 20 ? 1 : 0]]);
    document.getElementById("flow-solar").classList.toggle("idle", !(p.solar > 20));
    document.getElementById("flow-grid").classList.toggle("idle", offGrid);

    if (battery == null) battery = num(snapshot.battery.current) == null ? null : num(snapshot.battery.current) * 50;
    setLink("flow-solar-inv", p.solar);
    setLink("flow-batt-inv", battery);
    setLink("flow-inv-load", p.load);
    setLink("flow-inv-grid", p.grid == null ? null : -p.grid, offGrid);   // import flows up
}

/* ---------------- Energy totals ---------------- */
const kwh = (f) => {
    const v = num(f);
    return v == null ? NORMAL_DASH : v.toLocaleString([], v >= 1000
        ? { maximumFractionDigits: 0 } : { minimumFractionDigits: 1, maximumFractionDigits: 1 });
};

function updateEnergy(e) {
    set("stat-today-solar", kwh(e.today_solar));
    set("stat-today-consumption", kwh(e.today_consumption));
    set("stat-today-batt-charge", kwh(e.today_battery_charge));
    set("stat-today-batt-discharge", kwh(e.today_battery_discharge));
    set("stat-grid-import", kwh(e.grid_import));
    set("stat-grid-export", kwh(e.grid_export));
}

function updateLifetime(e) {
    set("stat-life-solar", kwh(e.lifetime_solar));
    set("stat-life-consumption", kwh(e.lifetime_consumption));
    set("stat-life-batt-charge", kwh(e.lifetime_battery_charge));
    set("stat-life-batt-discharge", kwh(e.lifetime_battery_discharge));
    renderCo2(e.co2_avoided);
    const since = document.getElementById("life-since");
    if (!since) return;
    set(since, e.first_record ? "Since " + new Date(e.first_record * 1000).toLocaleDateString([],
        { month: "short", day: "numeric", year: "numeric" }) + (e.source === "estimate" ? " \u00b7 estimate" : "") : "");
    since.title = e.source === "laptop" ? "Exact totals from the laptop"
        + (e.updated_at ? ", updated " + new Date(e.updated_at).toLocaleString() : "")
        : e.source === "estimate" ? "Estimated from cloud history" : "";
}

function renderCo2(co2) {
    let v = num(co2), unit = (co2 && co2.unit) || "kg";
    if (v >= 1000) { v /= 1000; unit = "t"; }
    set("stat-co2", v == null ? NORMAL_DASH : v.toFixed(unit === "t" ? 2 : 1));
    set("stat-co2-unit", unit);
    set("stat-co2-sub", v != null && co2.trees != null
        ? "Like " + Math.round(co2.trees) + " trees for a year" : "");
}

// Everything that comes straight from one snapshot.
function paintSnapshot(snapshot) {
    updateSolar(snapshot.solar);
    updateBattery(snapshot.battery);
    updateRuntime(snapshot);
    updateGrid(snapshot.grid);
    updateLoad(snapshot.load);
    updateFlow(snapshot);
    updateLastUpdate(snapshot);
}
