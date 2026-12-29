/* ============================================================
   Dashboard page — polls /api/status and updates the UI.
   ============================================================ */

let lastGood = null;

/* ---- Grid-control relay (SONOFF MINIR4 via Home Assistant) ---- */
let sonoffBusy = false;
let sonoffMsgTimer = null;

function sonoffClock(ts) {
    if (!ts) return "--";
    return new Date(ts * 1000).toLocaleTimeString([], {
        hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
}

function sonoffRuleForm() {
    return document.getElementById("sonoff-rule-form");
}

function sonoffRuleDirty() {
    const form = sonoffRuleForm();
    return !!(form && form.dataset.dirty === "true");
}

function markSonoffRuleDirty() {
    const form = sonoffRuleForm();
    if (form) form.dataset.dirty = "true";
}

function clearSonoffRuleDirty() {
    const form = sonoffRuleForm();
    if (form) delete form.dataset.dirty;
}

function sonoffMsg(text, isError, isOk) {
    const el = document.getElementById("sonoff-save-msg");
    if (!el) return;
    el.textContent = text || "";
    el.dataset.error = isError ? "true" : "false";
    el.dataset.ok = isOk ? "true" : "false";
    clearTimeout(sonoffMsgTimer);
    if (isOk) {
        sonoffMsgTimer = setTimeout(() => {
            if (el.textContent === text) el.textContent = "";
        }, 4000);
    }
}

function sonoffRuleValues() {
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

function updateSonoff(s) {
    const card = document.getElementById("sonoff-card");
    if (!card) return;
    if (!s || !s.configured) { card.hidden = true; return; }
    card.hidden = false;

    const btn = document.getElementById("sonoff-btn");
    const label = document.getElementById("sonoff-label");
    const known = s.state === "on" || s.state === "off";
    const on = s.state === "on";

    if (btn) {
        if (!sonoffBusy) btn.disabled = !known;
        btn.dataset.unknown = known ? "false" : "true";
        btn.setAttribute("aria-pressed", on ? "true" : "false");
        btn.setAttribute("aria-label", on ? "Turn grid control off" : "Turn grid control on");
    }
    if (label) label.textContent = known ? (on ? "On" : "Off") : NORMAL_DASH;

    const soc = document.getElementById("sonoff-soc");
    if (soc) {
        soc.textContent = s.soc == null ? NORMAL_DASH : Math.round(Number(s.soc)) + "%";
    }

    const onInput = document.getElementById("sonoff-on-soc");
    const offInput = document.getElementById("sonoff-off-soc");
    const form = sonoffRuleForm();
    const dirty = sonoffRuleDirty();
    const active = document.activeElement;
    if (onInput && !dirty && active !== onInput && s.on_soc != null) {
        onInput.value = String(s.on_soc);
    }
    if (offInput && !dirty && active !== offInput && s.off_soc != null) {
        offInput.value = String(s.off_soc);
    }
    if (form) form.hidden = s.on_soc == null || s.off_soc == null;

    const auto = document.getElementById("sonoff-auto-input");
    if (auto && !sonoffBusy && active !== auto) auto.checked = !!s.auto;

    const last = document.getElementById("sonoff-last");
    if (last) {
        if (!s.auto) {
            last.textContent = "Rule off \u00b7 manual control";
            last.title = "SOC automation is disabled; the relay stays where you set it.";
        } else if (s.reachable === false) {
            last.textContent = "Home Assistant unreachable";
            last.title = s.error || "";
        } else if (s.last_action && s.last_action.at) {
            const a = s.last_action;
            last.textContent = (a.action === "on" ? "On" : "Off") +
                " \u00b7 " + sonoffClock(a.at) +
                (a.soc != null ? " \u00b7 " + Math.round(a.soc) + "%" : "");
            last.title = a.reason || "";
        } else {
            last.textContent = "Waiting for thresholds";
            last.title = "";
        }
    }
}

async function sonoffManual() {
    if (sonoffBusy) return;
    sonoffBusy = true;
    const btn = document.getElementById("sonoff-btn");
    const last = document.getElementById("sonoff-last");
    if (btn) btn.disabled = true;
    try {
        updateSonoff(await postJSON("/api/sonoff/toggle", {}, 15000));
    } catch (err) {
        if (err.status === 401) { window.location.href = "/login"; return; }
        if (last) last.textContent = "Switch failed \u2014 " + err.message;
    } finally {
        sonoffBusy = false;
        if (btn) btn.disabled = false;
    }
}

async function sonoffSaveRule(ev) {
    ev.preventDefault();
    if (sonoffBusy) return;
    const vals = sonoffRuleValues();
    if (vals.error) { sonoffMsg(vals.error, true, false); return; }
    sonoffBusy = true;
    const saveBtn = document.getElementById("sonoff-save");
    if (saveBtn) saveBtn.disabled = true;
    sonoffMsg("Saving\u2026", false, false);
    try {
        const s = await postJSON("/api/sonoff/settings",
            { on_soc: vals.on, off_soc: vals.off }, 15000);
        clearSonoffRuleDirty();
        updateSonoff(s);
        sonoffMsg("Saved", false, true);
    } catch (err) {
        if (err.status === 401) { window.location.href = "/login"; return; }
        sonoffMsg(err.message, true, false);
    } finally {
        sonoffBusy = false;
        if (saveBtn) saveBtn.disabled = false;
    }
}

async function sonoffAuto(enabled) {
    if (sonoffBusy) return;
    sonoffBusy = true;
    sonoffMsg(enabled ? "Enabling rule\u2026" : "Disabling rule\u2026", false, false);
    try {
        updateSonoff(await postJSON("/api/sonoff/settings", { enabled: enabled }, 15000));
        sonoffMsg(enabled ? "Rule enabled" : "Rule disabled \u00b7 manual control",
                  false, !enabled);
    } catch (err) {
        if (err.status === 401) { window.location.href = "/login"; return; }
        sonoffMsg(err.message, true, false);
        const auto = document.getElementById("sonoff-auto-input");
        if (auto) auto.checked = !enabled;
    } finally {
        sonoffBusy = false;
    }
}

const sonoffBtn = document.getElementById("sonoff-btn");
if (sonoffBtn) sonoffBtn.addEventListener("click", sonoffManual);
const sonoffAutoInput = document.getElementById("sonoff-auto-input");
if (sonoffAutoInput) {
    sonoffAutoInput.addEventListener("change", () => sonoffAuto(sonoffAutoInput.checked));
}
const sonoffRuleFormEl = document.getElementById("sonoff-rule-form");
if (sonoffRuleFormEl) {
    sonoffRuleFormEl.addEventListener("submit", sonoffSaveRule);
    ["sonoff-on-soc", "sonoff-off-soc"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.addEventListener("input", () => {
            markSonoffRuleDirty();
            sonoffMsg("", false, false);
        });
    });
}

let pollBusy = false;
let anyError = false;
async function poll() {
    if (pollBusy) return;                    // don't stack requests
    pollBusy = true;
    try {
        const snapshot = await fetchJSON("/api/status");
        lastGood = snapshot;
        anyError = false;
        updateStatusBanner(snapshot);
        paintSnapshot(snapshot);
        updateEnergy(snapshot.energy);
        updateLifetime(snapshot.energy);
        updateAlerts(snapshot.alerts);
        updateSonoff(snapshot.sonoff);
    } catch (err) {
        if (err.status === 401) {          // session expired / not signed in
            window.location.href = "/login";
            return;
        }
        // Network/server error — show offline and clear the grid state too,
        // so a stale "GRID CONNECTED" is never shown next to CONNECTION LOST.
        anyError = true;
        setPill("system-pill", "error", "Connection lost");
        setPill("grid-status-pill", "muted", "Grid unknown");
    } finally {
        pollBusy = false;
    }
}

// --- Polling with exponential backoff and visibility gating ---
let pollDelay = 2000;
let pollTimer = null;

async function pollCycle() {
    await poll();
    pollDelay = anyError ? Math.min(pollDelay * 2, 30000) : 2000;
    schedulePoll();
}

function schedulePoll() {
    clearTimeout(pollTimer);
    const base = document.hidden ? Math.max(pollDelay, 15000) : pollDelay;
    pollTimer = setTimeout(pollCycle, base);
}

document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { clearTimeout(pollTimer); pollCycle(); }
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

// Coming back to this page: show the last reading at once, then poll.
const SNAPSHOT_KEY = "solis:snapshot";
addEventListener("pagehide", () => {
    try { if (lastGood) sessionStorage.setItem(SNAPSHOT_KEY, JSON.stringify(lastGood)); } catch (e) { /* optional */ }
});
try {
    const saved = JSON.parse(sessionStorage.getItem(SNAPSHOT_KEY) || "null");
    if (saved) {
        lastGood = saved;
        paintSnapshot(saved);
        updateEnergy(saved.energy);
        updateLifetime(saved.energy);
        updateSonoff(saved.sonoff);
    }
} catch (e) { /* nothing saved yet */ }

pollCycle();
