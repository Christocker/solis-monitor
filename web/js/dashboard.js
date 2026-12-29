/* ============================================================
   Dashboard page (web) — polls Supabase and updates the UI.
   Same layout/logic as the local version, data from the cloud.
   ============================================================ */

let lastGood = null;
let lastValues = {};

function flash(el) {
    if (!el) return;
    // Throttle: 2 s polling makes 2-dp values jitter, so don't strobe.
    const now = Date.now();
    if (el._lastFlash && now - el._lastFlash < 1200) return;
    el._lastFlash = now;
    el.classList.remove("value-flash");
    void el.offsetWidth;
    el.classList.add("value-flash");
    setTimeout(() => el.classList.remove("value-flash"), 600);
}

function setValue(id, text) {
    const el = document.getElementById(id);
    if (!el) return;
    if (el.textContent !== text && lastValues[id] !== undefined) flash(el);
    lastValues[id] = text;
    el.textContent = text;
}

function updateStatusBanner(snapshot) {
    const pill = document.querySelector("#status-banner .status-pill");
    const gridPill = document.getElementById("grid-status-pill");
    const online = snapshot.system && snapshot.system.online;

    if (online) {
        pill.className = "status-pill pill-ok";
        pill.innerHTML = '<span class="dot dot-ok"></span> SYSTEM ONLINE';
    } else {
        pill.className = "status-pill pill-error";
        pill.innerHTML = '<span class="dot dot-error"></span> SYSTEM OFFLINE';
    }

    const connected = snapshot.grid && snapshot.grid.connected;
    if (connected === true) {
        gridPill.className = "status-pill pill-ok";
        gridPill.innerHTML = '<span class="dot dot-ok"></span> GRID CONNECTED';
    } else if (connected === false) {
        gridPill.className = "status-pill pill-warn";
        gridPill.innerHTML = '<span class="dot dot-warn"></span> GRID DISCONNECTED';
    } else {
        gridPill.className = "status-pill pill-muted";
        gridPill.innerHTML = '<span class="dot dot-waiting"></span> GRID --';
    }
}

function updateSolar(s) {
    setValue("solar-power", renderField(s.power, 0));
    setValue("pv1-voltage", renderField(s.pv1_voltage, 1));
    setValue("pv1-current", renderField(s.pv1_current, 2));
    setValue("pv2-voltage", renderField(s.pv2_voltage, 1));
    setValue("pv2-current", renderField(s.pv2_current, 2));
}

function updateBattery(b) {
    setValue("batt-soc", renderField(b.soc, 0));
    setValue("batt-soh", renderField(b.soh, 0));
    setValue("batt-voltage", renderField(b.voltage, 1));
    setValue("batt-voltage-meta", renderField(b.voltage, 1));
    setValue("batt-current", renderField(b.current, 2));
    setValue("batt-power", renderField(b.power, 0));
    const capOk = b.capacity_kwh && b.capacity_kwh.state === "available"
        && b.capacity_kwh.value != null;
    setValue("batt-capacity", capOk ? Number(b.capacity_kwh.value).toFixed(2) : NORMAL_DASH);
    const socOk = b.soc && b.soc.state === "available" && b.soc.value != null;
    const soc = socOk ? Number(b.soc.value) : 0;
    const fill = document.getElementById("soc-ring-fill");
    if (fill) {
        const r = Number(fill.getAttribute("r")) || 41;
        const circ = 2 * Math.PI * r;
        fill.style.strokeDasharray = circ.toFixed(2);
        fill.style.strokeDashoffset = (circ * (1 - Math.max(0, Math.min(100, soc)) / 100)).toFixed(2);
        fill.style.stroke = !socOk ? "var(--text-tertiary)"
            : (soc >= 50 ? "var(--battery)"
               : (soc >= 20 ? "var(--warning)" : "var(--danger)"));
    }
    const dot = document.getElementById("soc-dot");
    if (dot) {
        dot.className = "dot " + (!socOk ? "dot-waiting"
            : soc >= 50 ? "dot-ok" : (soc >= 20 ? "dot-warn" : "dot-error"));
    }
}

/* ---- Battery runtime estimate ---- */
// Time remaining is derived from the state of charge, the pack capacity and a
// chosen consumption; it is an estimate, not a promise.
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

// usable kWh (at the battery terminals) / AC load. An AC load draws more from
// the pack than it delivers, so divide by the inverter efficiency.
function batteryRuntime(soc, capKwh, loadW, reserveSoc, eff) {
    if (soc == null || capKwh == null || !(capKwh > 0)) return null;
    if (!(loadW > 0)) return null;
    return capKwh * Math.max(0, soc - reserveSoc) / 100 * eff / (loadW / 1000);
}

function updateRuntime(snapshot) {
    const b = snapshot.battery || {};
    const rt = snapshot.runtime || {};
    const num = (f) => (f && f.state === "available" && f.value != null)
        ? Number(f.value) : null;
    const soc = num(b.soc);
    const cap = num(b.capacity_kwh);
    const load = num(snapshot.load && snapshot.load.power);
    const battP = num(b.power);
    const reserve = rt.reserve_soc != null ? Number(rt.reserve_soc) : 10;
    const eff = rt.efficiency != null ? Number(rt.efficiency) : 0.93;

    const input = document.getElementById("runtime-load");
    if (input && !runtimeTouched && load != null) input.value = Math.round(load);
    const raw = input ? input.value.trim() : "";
    const loadW = (raw !== "" && isFinite(Number(raw))) ? Number(raw) : load;

    setValue("batt-runtime", formatRuntime(batteryRuntime(soc, cap, loadW, reserve, eff)));

    // Mirror the estimate in the energy-flow diagram, always at the live load.
    const timeEl = document.getElementById("flow-batt-time");
    if (timeEl) {
        const charging = battP != null && battP < -20 && soc != null && soc < 100;
        const autoHours = charging
            ? cap * (100 - soc) / 100 / (Math.abs(battP) / 1000)
            : batteryRuntime(soc, cap, load, reserve, eff);
        if (autoHours == null) {
            timeEl.textContent = NORMAL_DASH;
            timeEl.classList.add("is-empty");
        } else {
            timeEl.textContent = formatRuntime(autoHours) + (charging ? " to full" : " left");
            timeEl.classList.remove("is-empty");
        }
    }

    const note = document.getElementById("batt-runtime-note");
    if (!note) return;
    if (cap == null) {
        note.textContent = "Set BATTERY_CAPACITY_KWH in config.js";
    } else if (battP != null && battP < -20 && soc != null && soc < 100) {
        const toFull = cap * (100 - soc) / 100 / (Math.abs(battP) / 1000);
        note.textContent = "Charging \u2014 full in " + formatRuntime(toFull);
    } else if (!(loadW > 0)) {
        note.textContent = "Enter a load to estimate";
    } else if (soc != null && soc <= reserve) {
        note.textContent = "At reserve (" + reserve + "%)";
    } else {
        note.textContent = "down to " + reserve + "% reserve (est.)";
    }
}

function updateGrid(g) {
    const p = (g.power && g.power.state === "available" && g.power.value != null)
        ? Number(g.power.value) : null;
    setValue("grid-power", p === null ? NORMAL_DASH : Math.abs(p).toFixed(0));
    setValue("grid-voltage", renderField(g.voltage, 1));
    setValue("grid-frequency", renderField(g.frequency, 2));
    const connEl = document.getElementById("grid-connection");
    if (connEl) {
        if (g.connected === true) connEl.textContent = "Connected";
        else if (g.connected === false) connEl.textContent = "Disconnected";
        else connEl.textContent = NORMAL_DASH;
    }
    const label = document.getElementById("grid-status-text");
    if (label) {
        if (g.connected === false) label.textContent = "Grid Disconnected";
        else if (p === null) label.textContent = "Grid Connected";
        else if (p > 0) label.textContent = "Import from grid (est.)";
        else if (p < 0) label.textContent = "Export to grid (est.)";
        else label.textContent = "Balanced (est.)";
    }
}

function updateLoad(l, snapshot) {
    setValue("load-power", renderField(l.power, 0));
    setValue("house-load", renderField(l.house_load, 0));
    setValue("backup-load", renderField(l.backup_power, 0));
    const source = document.getElementById("load-source");
    if (source) source.textContent = "Total Load (House + Backup)";
}

function updateEnergy(e) {
    setValue("stat-today-solar", renderField(e.today_solar, 1));
    setValue("stat-today-consumption", renderField(e.today_consumption, 1));
    setValue("stat-today-batt-charge", renderField(e.today_battery_charge, 1));
    setValue("stat-today-batt-discharge", renderField(e.today_battery_discharge, 1));
    setValue("stat-grid-import", renderField(e.grid_import, 1));
    setValue("stat-grid-export", renderField(e.grid_export, 1));
}

function updateLifetime(e) {
    setValue("stat-life-solar", renderField(e.lifetime_solar, 1));
    setValue("stat-life-consumption", renderField(e.lifetime_consumption, 1));
    setValue("stat-life-batt-charge", renderField(e.lifetime_battery_charge, 1));
    setValue("stat-life-batt-discharge", renderField(e.lifetime_battery_discharge, 1));
    renderCo2(e.co2_avoided);
    if (e.first_record) {
        const d = new Date(e.first_record * 1000).toLocaleDateString();
        set("stat-life-since", d);
        const note = document.getElementById("life-since");
        if (note) {
            note.textContent = "since " + d +
                (e.source === "estimate" ? " \u00b7 estimate" : "");
            if (e.source === "laptop") {
                const updated = e.updated_at
                    ? new Date(e.updated_at).toLocaleString() : "";
                note.title = "Exact totals from the laptop" +
                    (updated ? " \u00b7 updated " + updated : "");
            } else if (e.source === "estimate") {
                note.title = "Estimated from cloud history buckets";
            } else {
                note.title = "";
            }
        }
    } else {
        set("stat-life-since", NORMAL_DASH);
        const note = document.getElementById("life-since");
        if (note) { note.textContent = ""; note.title = ""; }
    }
}

function renderCo2(co2) {
    const valEl = document.getElementById("stat-co2");
    if (!valEl) return;
    const unitEl = document.getElementById("stat-co2-unit");
    const subEl = document.getElementById("stat-co2-sub");
    if (co2 && co2.state === "available" && co2.value != null) {
        let v = Number(co2.value), unit = co2.unit || "kg";
        if (v >= 1000) { v = v / 1000; unit = "t"; }
        valEl.textContent = v.toFixed(unit === "t" ? 2 : 1);
        if (unitEl) unitEl.textContent = unit;
        if (subEl) subEl.textContent = (co2.trees != null)
            ? "\u2248 " + Number(co2.trees).toFixed(co2.trees >= 10 ? 0 : 1) + " trees/yr"
            : "";
    } else {
        valEl.textContent = NORMAL_DASH;
        if (unitEl) unitEl.textContent = "kg";
        if (subEl) subEl.textContent = "";
    }
}


function updateAlerts(list) {
    const el = document.getElementById("alert-strip");
    if (!el) return;
    if (!list || list.length === 0) { el.hidden = true; el.innerHTML = ""; return; }
    el.hidden = false;
    el.innerHTML = list.map((a) =>
        '<span class="alert-chip ' + (a.severity || "warning") + '">' +
        (a.message || a.key || "alert") + '</span>').join("");
}

function set(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

function updateFlow(snapshot) {
    const s = snapshot.solar, b = snapshot.battery,
          g = snapshot.grid, l = snapshot.load;

    const pvPower = s.power && s.power.state === "available" ? Number(s.power.value) : null;
    const battPower = b.power && b.power.state === "available" ? Number(b.power.value) : null;
    const gridPower = g.power && g.power.state === "available" ? Number(g.power.value) : null;
    const loadPower = l.power && l.power.state === "available" ? Number(l.power.value) : null;
    const battCurrent = b.current && b.current.state === "available" ? Number(b.current.value) : null;
    const gridConnected = snapshot.grid && snapshot.grid.connected;

    setValue("flow-solar-w", pvPower === null ? "--" : pvPower.toFixed(0) + " W");
    setValue("flow-load-w", loadPower === null ? "--" : loadPower.toFixed(0) + " W");
    // Battery: positive = discharging (power out), negative = charging (power into battery).
    setValue("flow-batt-w", battPower === null ? "--"
        : (Math.round(Math.abs(battPower)) === 0 ? "0 W"
           : (battPower > 0 ? "out " : "in ") + Math.abs(battPower).toFixed(0) + " W"));
    const battSoc = b.soc && b.soc.state === "available" ? Number(b.soc.value) : null;
    setValue("flow-batt-soc", battSoc === null ? "--" : battSoc.toFixed(0) + "%");

    if (gridConnected === false) setValue("flow-grid-w", "DISCONNECTED");
    else if (gridPower === null) setValue("flow-grid-w", "--");
    else setValue("flow-grid-w", (gridPower >= 0 ? "imp " : "exp ") + Math.abs(gridPower).toFixed(0) + " W");

    // ---- Connectors ----
    // Each link has a fixed axis; energy flows toward its destination:
    //   solar   : vertical, flows DOWN into the hub
    //   grid    : vertical, import flows UP into the hub, export DOWN to grid
    //   battery : horizontal (node sits left of the hub)
    //   load    : horizontal (node sits right of the hub)
    setLink("flow-solar-inv", "down", pvPower, "pv");
    setLink("flow-inv-load", "right", loadPower, "load");

    // Battery: positive power = discharging (battery -> hub, flows right),
    // negative = charging (hub -> battery — the flow points AT the battery).
    const battDir = battPower !== null ? Math.sign(battPower)
                  : (battCurrent !== null ? Math.sign(battCurrent) : 0);
    if (battPower === null && battCurrent === null) {
        setLink("flow-batt-inv", "right", null, "batt");
    } else if (battDir < 0) {
        setLink("flow-batt-inv", "left", 1, "batt");     // charging -> INTO battery
    } else if (battDir > 0) {
        setLink("flow-batt-inv", "right", 1, "batt");    // discharging -> into hub
    } else {
        setLink("flow-batt-inv", "right", 0, "batt");    // idle -> plain line
    }

    // Grid.
    if (gridConnected === false) {
        setLink("flow-inv-grid", "up", null, "grid", "offline");
    } else if (gridPower !== null && gridPower > 0) {
        setLink("flow-inv-grid", "up", 1, "grid");       // import -> into hub
    } else if (gridPower !== null && gridPower < 0) {
        setLink("flow-inv-grid", "down", 1, "grid");     // export -> to grid
    } else if (gridConnected === true) {
        setLink("flow-inv-grid", "up", 0, "grid");       // connected, idle -> line
    } else {
        setLink("flow-inv-grid", "up", null, "grid");
    }
}

// Draw one connector.
//   direction : fixed axis + flow direction ("up" | "down" | "left" | "right")
//   power     : null = unknown (faint line), 0 = idle (plain line),
//               > 0 = flowing (animated dashes + comet + arrowhead)
//   mode      : "offline" = faint dashed line (grid disconnected)
function setLink(id, direction, power, colorClass, mode) {
    const el = document.getElementById(id);
    if (!el) return;
    const link = el.querySelector(".flow-arrow");
    if (!link) return;
    link.className = "flow-arrow " + direction;
    if (mode === "offline") {
        link.classList.add("offline");
    } else if (power === null) {
        link.classList.add("line");          // unknown: keep the topology visible
    } else if (power > 0) {
        link.classList.add("active", colorClass);
    } else {
        link.classList.add("line");
    }
}

// system_info is written once and never changes, so fetch it only once.
let _sysInfo;
async function getSystemInfo() {
    if (_sysInfo === undefined) {
        try { _sysInfo = await fetchSystemInfo(); }
        catch (e) { /* retry on the next poll */ }
    }
    return _sysInfo === undefined ? null : _sysInfo;
}

let _syncStatus = null;
let _syncFetched = 0;
async function getSyncStatus() {
    if (Date.now() - _syncFetched < 60000) return _syncStatus;
    const s = await fetchSyncStatus();
    if (s) _syncStatus = s;
    _syncFetched = Date.now();
    return _syncStatus;
}

/* ---- Grid-control relay (public site, through the Supabase queue) ---- */
// The site cannot reach the inverter or Home Assistant, so the button writes
// an intent to relay_control; the local monitor applies it and publishes
// relay_status back, which this card displays. Rule edits use relay_config.
const RELAY_STATUS_URL = SUPABASE_URL + "/rest/v1/relay_status?id=eq.1&select=*";
const RELAY_CONTROL_URL = SUPABASE_URL + "/rest/v1/relay_control?id=eq.1";
const RELAY_CONFIG_URL = SUPABASE_URL + "/rest/v1/relay_config?id=eq.1";

let relayStatus = null;
let relayBusy = false;
let relayPending = null;
let relayFetched = 0;
let relaySettingsBusy = false;
let relaySettingsPending = null;
let relayQueued = null;
let relayMsgTimer = null;

async function fetchRelayStatus(force) {
    if (!force && Date.now() - relayFetched < 3000) return relayStatus;
    try {
        const res = await supabaseFetch(
            RELAY_STATUS_URL, { headers: supabaseHeaders() }, 8000);
        if (!res.ok) throw new Error("HTTP " + res.status);
        const rows = await res.json();
        relayStatus = (rows && rows[0]) || null;
        relayFetched = Date.now();
    } catch (e) {
        // keep the last known state; the card shows how old it is
    }
    return relayStatus;
}

function relayClock(iso) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (isNaN(d)) return "--";
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function relayRuleForm() {
    return document.getElementById("sonoff-rule-form");
}

function relayRuleDirty() {
    const form = relayRuleForm();
    return !!(form && form.dataset.dirty === "true");
}

function markRelayRuleDirty() {
    const form = relayRuleForm();
    if (form) form.dataset.dirty = "true";
}

function clearRelayRuleDirty() {
    const form = relayRuleForm();
    if (form) delete form.dataset.dirty;
}

function showRelayMsg(text, isError, isOk) {
    const el = document.getElementById("sonoff-save-msg");
    if (!el) return;
    el.textContent = text || "";
    el.dataset.error = isError ? "true" : "false";
    el.dataset.ok = isOk ? "true" : "false";
    clearTimeout(relayMsgTimer);
    if (isOk) {
        relayMsgTimer = setTimeout(() => {
            if (el.textContent === text) el.textContent = "";
        }, 4000);
    }
}

function relayRuleValues() {
    const onEl = document.getElementById("sonoff-on-soc");
    const offEl = document.getElementById("sonoff-off-soc");
    if (!onEl || !offEl || onEl.value === "" || offEl.value === "") {
        return { error: "Enter both SOC values." };
    }
    const on = Number(onEl.value);
    const off = Number(offEl.value);
    if (!Number.isFinite(on) || !Number.isFinite(off)) {
        return { error: "SOC values must be numbers." };
    }
    if (on < 0 || on > 100 || off < 0 || off > 100) {
        return { error: "SOC values must be between 0 and 100." };
    }
    if (on >= off) {
        return { error: "OFF must be greater than ON." };
    }
    return { on: on, off: off };
}

function updateRelayUI() {
    const card = document.getElementById("sonoff-card");
    if (!card) return;
    const s = relayStatus;
    if (!s || (!s.state && !s.updated_at)) { card.hidden = true; return; }
    card.hidden = false;

    // Keep showing a queued edit until the monitor publishes the same values
    // (or the queue is old enough that we stop pretending it is pending).
    if (relayQueued) {
        const q = relayQueued;
        const matched =
            (q.on == null || (s.on_soc != null && Number(s.on_soc) === Number(q.on)))
            && (q.off == null || (s.off_soc != null && Number(s.off_soc) === Number(q.off)))
            && (q.enabled == null || !!s.auto === !!q.enabled);
        if (matched) {
            relayQueued = null;
            clearRelayRuleDirty();
        } else if (Date.now() > q.until) {
            relayQueued = null;
        }
    }
    const queued = relayQueued;

    const btn = document.getElementById("sonoff-btn");
    const label = document.getElementById("sonoff-label");
    const known = s.state === "on" || s.state === "off";
    const on = s.state === "on";

    if (btn) {
        btn.disabled = !known || relayBusy;
        btn.dataset.unknown = known ? "false" : "true";
        btn.setAttribute("aria-pressed", on ? "true" : "false");
        btn.setAttribute("aria-label", on ? "Turn grid control off" : "Turn grid control on");
    }
    if (label) label.textContent = known ? (on ? "ON" : "OFF") : NORMAL_DASH;

    const soc = document.getElementById("sonoff-soc");
    if (soc) soc.textContent = s.soc == null ? NORMAL_DASH : Math.round(Number(s.soc)) + "%";

    const onInput = document.getElementById("sonoff-on-soc");
    const offInput = document.getElementById("sonoff-off-soc");
    const form = relayRuleForm();
    const dirty = relayRuleDirty();
    const active = document.activeElement;
    const shownOn = queued && queued.on != null ? queued.on : s.on_soc;
    const shownOff = queued && queued.off != null ? queued.off : s.off_soc;
    if (onInput && !dirty && !relaySettingsBusy && active !== onInput && shownOn != null) {
        onInput.value = String(shownOn);
    }
    if (offInput && !dirty && !relaySettingsBusy && active !== offInput && shownOff != null) {
        offInput.value = String(shownOff);
    }
    if (form) form.hidden = shownOn == null || shownOff == null;

    const auto = document.getElementById("sonoff-auto-input");
    if (auto) {
        const shownAuto = queued && queued.enabled != null ? queued.enabled : s.auto;
        auto.disabled = relaySettingsBusy || shownAuto == null;
        if (!relaySettingsBusy && active !== auto) auto.checked = !!shownAuto;
    }
    const saveBtn = document.getElementById("sonoff-save");
    if (saveBtn) saveBtn.disabled = relaySettingsBusy;

    const ageSec = s.updated_at ? (Date.now() - Date.parse(s.updated_at)) / 1000 : null;
    const last = document.getElementById("sonoff-last");
    if (last) {
        if (relayPending) {
            last.textContent = "Sending " + relayPending.toUpperCase() + "\u2026";
        } else if (relaySettingsPending) {
            last.textContent = "Saving rule\u2026";
        } else if (queued) {
            last.textContent = "Change queued \u00b7 waiting for laptop";
            last.title = "Saved in Supabase; the local monitor will apply it when it is online.";
        } else if (!s.auto) {
            last.textContent = "Rule off \u00b7 manual control";
            last.title = "SOC automation is disabled; the relay stays where you set it.";
        } else if (ageSec != null && ageSec > 120) {
            last.textContent = "Monitor offline \u00b7 " + relayClock(s.updated_at);
            last.title = "";
        } else if (s.last_action && s.last_action.at) {
            const a = s.last_action;
            last.textContent = (a.action === "on" ? "On" : "Off") + " \u00b7 " +
                relayClock(new Date(a.at * 1000).toISOString()) +
                (a.soc != null ? " \u00b7 " + Math.round(a.soc) + "%" : "");
            last.title = a.reason || "";
        } else {
            last.textContent = s.auto ? "Waiting for thresholds" : "Auto off";
            last.title = "";
        }
    }
}

async function relayPatchConfig(payload) {
    const res = await supabaseFetch(RELAY_CONFIG_URL, {
        method: "PATCH",
        headers: { ...supabaseHeaders(), Prefer: "return=minimal" },
        body: JSON.stringify(payload),
    }, 8000);
    if (res.ok) return;
    let text = "";
    try { text = await res.text(); } catch (e) { /* ignore */ }
    if (res.status === 404) {
        throw new Error("Rule settings need supabase/relay.sql");
    }
    if (text.includes("relay_config_rule_valid") || text.includes("check constraint")) {
        throw new Error("OFF must be greater than ON");
    }
    throw new Error("HTTP " + res.status);
}

async function waitForRelaySettings(want, timeoutMs = 12000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 1500));
        const s = await fetchRelayStatus(true);
        if (!s) continue;
        const onOk = want.on == null
            || (s.on_soc != null && Number(s.on_soc) === Number(want.on));
        const offOk = want.off == null
            || (s.off_soc != null && Number(s.off_soc) === Number(want.off));
        const enabledOk = want.enabled == null || !!s.auto === !!want.enabled;
        if (onOk && offOk && enabledOk) return true;
    }
    return false;
}

async function relaySaveSettings(ev) {
    ev.preventDefault();
    if (relaySettingsBusy) return;
    const vals = relayRuleValues();
    if (vals.error) { showRelayMsg(vals.error, true, false); return; }

    relaySettingsBusy = true;
    relaySettingsPending = { on: vals.on, off: vals.off };
    updateRelayUI();
    showRelayMsg("Saving\u2026", false, false);
    try {
        await relayPatchConfig({
            on_soc: vals.on,
            off_soc: vals.off,
            requested_by: "web",
        });
        const ok = await waitForRelaySettings({ on: vals.on, off: vals.off });
        if (ok) {
            clearRelayRuleDirty();
            relayQueued = null;
            showRelayMsg("Saved", false, true);
        } else {
            relayQueued = { on: vals.on, off: vals.off, until: Date.now() + 120000 };
            showRelayMsg("Change queued \u2014 laptop offline or slow", false, false);
        }
    } catch (err) {
        showRelayMsg(err.message, true, false);
    } finally {
        relaySettingsBusy = false;
        relaySettingsPending = null;
        updateRelayUI();
        await fetchRelayStatus(true);
        updateRelayUI();
    }
}

async function relaySetEnabled(enabled) {
    if (relaySettingsBusy) return;
    relaySettingsBusy = true;
    relaySettingsPending = { enabled: enabled };
    updateRelayUI();
    showRelayMsg(enabled ? "Enabling rule\u2026" : "Disabling rule\u2026", false, false);
    try {
        await relayPatchConfig({ enabled: enabled, requested_by: "web" });
        const ok = await waitForRelaySettings({ enabled: enabled });
        if (ok) {
            relayQueued = null;
            showRelayMsg(enabled ? "Rule enabled" : "Rule disabled \u00b7 manual control",
                         false, !enabled);
        } else {
            relayQueued = { enabled: enabled, until: Date.now() + 120000 };
            showRelayMsg("Change queued \u2014 laptop offline or slow", false, false);
        }
    } catch (err) {
        showRelayMsg(err.message, true, false);
        const auto = document.getElementById("sonoff-auto-input");
        if (auto) auto.checked = !enabled;
    } finally {
        relaySettingsBusy = false;
        relaySettingsPending = null;
        updateRelayUI();
        await fetchRelayStatus(true);
        updateRelayUI();
    }
}

async function relayToggle() {
    if (relayBusy) return;
    if (!relayStatus) return;

    const want = relayStatus.state === "on" ? "off" : "on";
    // Energising the grid charger is worth one confirming tap; turning it off
    // is the safe direction and stays a single tap.
    if (want === "on" && !confirm("Turn the grid charger ON?")) return;

    relayBusy = true;
    relayPending = want;
    updateRelayUI();

    try {
        const res = await supabaseFetch(RELAY_CONTROL_URL, {
            method: "PATCH",
            headers: { ...supabaseHeaders(), Prefer: "return=minimal" },
            body: JSON.stringify({
                desired_state: want,
                requested_at: new Date().toISOString(),
                requested_by: "web",
            }),
        }, 8000);
        if (!res.ok) {
            const text = await res.text();
            throw new Error(text.includes("throttled")
                ? "One command every 3 s \u2014 try again"
                : "HTTP " + res.status);
        }
        // The monitor polls every ~5 s; wait for it to reflect the change.
        for (let i = 0; i < 10; i++) {
            await new Promise((r) => setTimeout(r, 1500));
            const s = await fetchRelayStatus(true);
            if (s && s.state === want) break;
        }
    } catch (err) {
        const last = document.getElementById("sonoff-last");
        if (last) last.textContent = "Failed \u2014 " + err.message;
    } finally {
        relayBusy = false;
        relayPending = null;
        relayFetched = 0;
        await fetchRelayStatus(true);
        updateRelayUI();
    }
}

const relayBtn = document.getElementById("sonoff-btn");
if (relayBtn) relayBtn.addEventListener("click", relayToggle);

const relayForm = document.getElementById("sonoff-rule-form");
if (relayForm) {
    relayForm.addEventListener("submit", relaySaveSettings);
    ["sonoff-on-soc", "sonoff-off-soc"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.addEventListener("input", () => {
            markRelayRuleDirty();
            showRelayMsg("", false, false);
        });
    });
}

const relayAutoInput = document.getElementById("sonoff-auto-input");
if (relayAutoInput) {
    relayAutoInput.addEventListener("change", () => relaySetEnabled(relayAutoInput.checked));
}

let pollBusy = false;
let anyError = false;
async function poll() {
    if (pollBusy) return;                    // don't stack requests
    pollBusy = true;
    try {
        const [row, sysInfo] = await Promise.all([
            fetchLatestReading(), getSystemInfo(),
        ]);
        const snapshot = buildSnapshot(row, sysInfo);
        lastGood = snapshot;
        if (!snapshot) throw new Error("no data yet");
        anyError = false;
        updateStatusBanner(snapshot);
        updateSolar(snapshot.solar);
        updateBattery(snapshot.battery);
        updateRuntime(snapshot);
        updateGrid(snapshot.grid);
        updateLoad(snapshot.load, snapshot);
        updateFlow(snapshot);
        updateGlobalStatus(snapshot);
        updateLastUpdate(snapshot);

        // Relay state comes from the command queue (cached for 3 s inside).
        fetchRelayStatus().then(updateRelayUI).catch(() => {});

        // Distinguish "laptop/cloud sync dead" from "inverter offline".
        const sync = await getSyncStatus();
        updateAlerts(sync && sync.active_alerts);
        if (!snapshot.system.online && sync && sync.last_sync_unix) {
            const syncAge = Date.now() / 1000 - sync.last_sync_unix;
            const pill = document.querySelector("#status-banner .status-pill");
            if (pill) {
                if (syncAge > 180) {
                    pill.className = "status-pill pill-error";
                    pill.innerHTML = '<span class="dot dot-error"></span> LAPTOP OFFLINE \u2014 LAST UPLOAD ' + ageText(syncAge).toUpperCase();
                } else {
                    pill.className = "status-pill pill-warn";
                    pill.innerHTML = '<span class="dot dot-warn"></span> INVERTER OFFLINE';
                }
            }
        }
    } catch (err) {
        anyError = true;
        updateGlobalStatus(null);
        // First load offline: fall back to the last reading cached locally.
        if (!lastGood) {
            try {
                const cached = JSON.parse(localStorage.getItem("solis:last") || "null");
                const snap = cached ? buildSnapshot(cached, _sysInfo || null) : null;
                if (snap) {
                    lastGood = snap;
                    updateSolar(snap.solar);
                    updateBattery(snap.battery);
                    updateRuntime(snap);
                    updateGrid(snap.grid);
                    updateLoad(snap.load, snap);
                    updateFlow(snap);
                    updateLastUpdate(snap);
                    const p = document.querySelector("#status-banner .status-pill");
                    if (p) {
                        p.className = "status-pill pill-warn";
                        p.innerHTML = '<span class="dot dot-warn"></span> OFFLINE \u2014 LAST KNOWN DATA';
                    }
                    return;
                }
            } catch (e) { /* ignore */ }
        }
        const pill = document.querySelector("#status-banner .status-pill");
        if (pill) {
            pill.className = "status-pill pill-error";
            pill.innerHTML = '<span class="dot dot-error"></span> NO DATA FROM CLOUD';
        }
        const gridPill = document.getElementById("grid-status-pill");
        if (gridPill) {
            gridPill.className = "status-pill pill-muted";
            gridPill.innerHTML = '<span class="dot dot-waiting"></span> GRID --';
        }
        const gst = document.getElementById("grid-status-text");
        if (gst) gst.textContent = "Grid --";
        const gconn = document.getElementById("grid-connection");
        if (gconn) gconn.textContent = NORMAL_DASH;
    } finally {
        pollBusy = false;
    }
}

// Today's energy totals are integrated from recorded history (not the live
// snapshot) and refresh every 60s rather than on every poll.
function startOfTodayUnix() {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    return Math.floor(d.getTime() / 1000);
}

let energyBusy = false;
async function refreshEnergy() {
    if (energyBusy) return;
    energyBusy = true;
    try {
        const now = Math.floor(Date.now() / 1000);
        const rows = await fetchHistoryBuckets(startOfTodayUnix(), now, 480);
        updateEnergy(computeEnergy(rows));
    } catch (err) {
        console.error("energy refresh failed", err);
    } finally {
        energyBusy = false;
    }
}

// ---- Lifetime totals + CO2 avoided ----
// CO2 factors match the backend defaults (dashboard_app/config.py).
const CO2_KG_PER_KWH = 0.7;
const CO2_KG_PER_TREE_YEAR = 21.0;
const LIFETIME_CACHE_KEY = "lifetimeEnergy:v3";
const LIFETIME_TTL_MS = 0;
const LIFETIME_ESTIMATE_TTL_MS = 0;

function co2Field(solarKwh) {
    if (solarKwh == null || !isFinite(Number(solarKwh))) {
        return { value: null, state: "unavailable", unit: "kg", trees: null };
    }
    const co2 = Number(solarKwh) * CO2_KG_PER_KWH;
    return {
        value: Math.round(co2 * 10) / 10,
        state: "available",
        unit: "kg",
        trees: Math.round(co2 / CO2_KG_PER_TREE_YEAR * 10) / 10,
    };
}

function lifetimeField(value, unit) {
    const n = value == null ? null : Number(value);
    if (n == null || !isFinite(n)) {
        return { value: null, state: "unavailable", unit: unit || "kWh" };
    }
    return { value: n, state: "available", unit: unit || "kWh" };
}

// Exact totals published by the laptop (supabase/lifetime.sql).
function lifetimeFromStats(row) {
    const solar = row && row.solar_kwh != null ? Number(row.solar_kwh) : null;
    return {
        lifetime_solar: lifetimeField(solar, "kWh"),
        lifetime_consumption: lifetimeField(row && row.consumption_kwh, "kWh"),
        lifetime_battery_charge: lifetimeField(row && row.battery_charge_kwh, "kWh"),
        lifetime_battery_discharge: lifetimeField(row && row.battery_discharge_kwh, "kWh"),
        co2_avoided: co2Field(solar),
        first_record: row && row.first_record != null ? Number(row.first_record) : null,
        source: "laptop",
        updated_at: row && row.updated_at ? row.updated_at : null,
    };
}

function hasLifetimeValues(lifetime) {
    if (!lifetime) return false;
    return ["lifetime_solar", "lifetime_consumption",
            "lifetime_battery_charge", "lifetime_battery_discharge"]
        .some((key) => lifetime[key] && lifetime[key].state === "available"
                       && lifetime[key].value != null);
}

// Fallback: integrate cloud history buckets. Used only when the laptop's
// exact lifetime_stats row is unavailable (table not created yet / offline).
function lifetimeFromBuckets(rows) {
    const e = computeEnergy(rows);
    const solar = e.today_solar && e.today_solar.state === "available"
        ? Number(e.today_solar.value) : null;
    return {
        lifetime_solar: e.today_solar,
        lifetime_consumption: e.today_consumption,
        lifetime_battery_charge: e.today_battery_charge,
        lifetime_battery_discharge: e.today_battery_discharge,
        co2_avoided: co2Field(solar),
        first_record: rows.length ? rows[0].ts_unix : null,
        source: "estimate",
        updated_at: null,
    };
}

function updateLifetimeLoading() {
    const ids = ["stat-life-solar", "stat-life-consumption",
                 "stat-life-batt-charge", "stat-life-batt-discharge",
                 "stat-life-since", "stat-co2"];
    for (const id of ids) {
        const el = document.getElementById(id);
        if (el && (el.textContent === "--" || el.textContent === "")) el.textContent = "\u2026";
    }
}

let lifetimeBusy = false;
let lifetimeRetry = null;
async function refreshLifetime() {
    if (lifetimeBusy) return;

    // Show the last known values immediately, then refresh in the background.
    let cached = null;
    try {
        const raw = localStorage.getItem(LIFETIME_CACHE_KEY);
        if (raw) {
            const o = JSON.parse(raw);
            if (o && o.lifetime) {
                cached = o.lifetime;
                updateLifetime(cached);
                const ttl = cached.source === "laptop"
                    ? LIFETIME_TTL_MS : LIFETIME_ESTIMATE_TTL_MS;
                if (o.t && Date.now() - o.t < ttl) return;
            }
        }
    } catch (e) { /* ignore */ }

    lifetimeBusy = true;
    if (!cached) updateLifetimeLoading();
    try {
        let lifetime = null;
        const stats = await fetchLifetimeStats();
        if (stats) lifetime = lifetimeFromStats(stats);
        if (!hasLifetimeValues(lifetime)) {
            const rows = await fetchHistoryBuckets(null, null, 900);
            lifetime = lifetimeFromBuckets(rows);
        }
        if (!hasLifetimeValues(lifetime)) {
            throw new Error("no lifetime data");
        }
        try {
            localStorage.setItem(LIFETIME_CACHE_KEY, JSON.stringify({
                t: Date.now(), lifetime,
            }));
        } catch (e) { /* ignore */ }
        updateLifetime(lifetime);
    } catch (err) {
        console.error("lifetime refresh failed", err);
        if (!cached) updateLifetime(lifetimeFromBuckets([]));
        if (lifetimeRetry) clearTimeout(lifetimeRetry);
        lifetimeRetry = setTimeout(refreshLifetime, 60000);
    } finally {
        lifetimeBusy = false;
    }
}

// --- Polling with exponential backoff and visibility gating ---
// New data arrives every ~10 s; polling faster only fills the Supabase logs.
const POLL_MS = 10000;
const HIDDEN_POLL_MS = 60000;
let pollDelay = POLL_MS;
let pollTimer = null;

async function pollCycle() {
    await poll();
    pollDelay = anyError ? Math.min(pollDelay * 2, 30000) : POLL_MS;
    schedulePoll();
}
function schedulePoll() {
    clearTimeout(pollTimer);
    const base = document.hidden ? Math.max(pollDelay, HIDDEN_POLL_MS) : pollDelay;
    pollTimer = setTimeout(pollCycle, base);
}
document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { clearTimeout(pollTimer); pollCycle(); }
});
// Keep the "Updated Xs ago" label ticking between polls.
setInterval(() => { if (lastGood) updateLastUpdate(lastGood); }, 1000);

// Re-estimate immediately when the assumed consumption is edited.
const runtimeInput = document.getElementById("runtime-load");
if (runtimeInput) {
    runtimeInput.addEventListener("input", () => {
        runtimeTouched = true;
        if (lastGood) updateRuntime(lastGood);
    });
}

fetchRelayStatus(true).then(updateRelayUI).catch(() => {});
pollCycle();
refreshEnergy();
setInterval(refreshEnergy, 60000);
refreshLifetime();
setInterval(refreshLifetime, 5 * 60 * 1000);
