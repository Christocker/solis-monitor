/* ============================================================
   Dashboard page (web) — polls Supabase and updates the UI.
   Same layout/logic as the local version, data from the cloud.
   ============================================================ */

let lastGood = null;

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
        return { error: "Off must be higher than On." };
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
    if (label) label.textContent = known ? (on ? "On" : "Off") : NORMAL_DASH;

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
        throw new Error("Off must be higher than On");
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
    // Turning the grid switch on is worth one confirming tap; turning it off
    // is the safe direction and stays a single tap.
    if (want === "on" && !await askConfirm("Turn on the grid switch?", "The battery will charge from the grid.", "Turn on")) return;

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
        paintSnapshot(snapshot);

        // Relay state comes from the command queue (cached for 3 s inside).
        fetchRelayStatus().then(updateRelayUI).catch(() => {});

        // Distinguish "laptop/cloud sync dead" from "inverter offline".
        const sync = await getSyncStatus();
        updateAlerts(sync && sync.active_alerts);
        if (!snapshot.system.online && sync && sync.last_sync_unix) {
            const syncAge = Date.now() / 1000 - sync.last_sync_unix;
            if (syncAge > 180) setPill("system-pill", "error", "Laptop offline, last upload " + ageText(syncAge));
            else setPill("system-pill", "warn", "Inverter offline");
        }
    } catch (err) {
        anyError = true;
        setPill("system-pill", lastGood ? "warn" : "error", lastGood ? "Offline, last known data" : "No data from the cloud");
        setPill("grid-status-pill", "muted", "Grid unknown");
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
    if (!document.hidden) { clearTimeout(pollTimer); pollCycle(); refreshTotals(); }
});
// Keep the "Updated Xs ago" label ticking between polls.
setInterval(() => { if (lastGood && !document.hidden) updateLastUpdate(lastGood); }, 1000);

// Re-estimate immediately when the assumed consumption is edited.
const runtimeInput = document.getElementById("runtime-load");
if (runtimeInput) {
    runtimeInput.addEventListener("input", () => {
        runtimeTouched = true;
        if (lastGood) updateRuntime(lastGood);
    });
}

// Show the last reading at once; the first poll replaces it.
try {
    const saved = buildSnapshot(JSON.parse(localStorage.getItem("solis:last") || "null"), null);
    if (saved) { lastGood = saved; paintSnapshot(saved); }
} catch (e) { /* nothing saved yet */ }

fetchRelayStatus(true).then(updateRelayUI).catch(() => {});
pollCycle();

// Totals: today's every minute, all-time every 5 minutes. Not in a background
// tab; returning to the page updates whatever is due.
let energyAt = 0, lifetimeAt = 0;
function refreshTotals() {
    if (document.hidden) return;
    const now = Date.now();
    if (now - energyAt >= 59000) { energyAt = now; refreshEnergy(); }
    if (now - lifetimeAt >= 299000) { lifetimeAt = now; refreshLifetime(); }
}
refreshTotals();
setInterval(refreshTotals, 10000);
