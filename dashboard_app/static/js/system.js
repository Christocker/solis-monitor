/* ============================================================
   System & Diagnostics page.
   ============================================================ */

const set = setText;

function fmtTime(unixSeconds) {
    if (!unixSeconds) return NORMAL_DASH;
    return new Date(unixSeconds * 1000).toLocaleString();
}

async function loadConfig() {
    try {
        const cfg = await fetchJSON("/api/config");
        set("sys-host", cfg.host);
        set("sys-port", cfg.port);
        set("sys-slave", cfg.slave_id);
        set("sys-timeout", cfg.timeout + " s");
        set("sys-poll", cfg.poll_interval + " s");
    } catch (e) { /* ignore */ }
}

function fieldValue(field) {
    if (!field || field.state !== "available" || field.value == null) {
        return NORMAL_DASH;
    }
    return String(field.value);
}

const STATE_TEXT = {
    available: "OK",
    error: "Error",
    unavailable: "N/A",
    unverified: "Unverified",
};

function renderDiagTable(rows) {
    const tbody = document.getElementById("diag-rows");
    if (!tbody) return;
    if (!rows || rows.length === 0) {
        tbody.textContent = "";
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 9;
        td.className = "table-loading";
        td.textContent = "No data";
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
    }

    fillTable(tbody, rows.map((row) => [
        { text: row.parameter, title: row.error || "" },
        { text: row.register, cls: "extra" },
        { text: row.raw_hex || NORMAL_DASH, cls: "extra" },
        { text: Array.isArray(row.raw_dec) ? row.raw_dec.join(", ") : NORMAL_DASH, cls: "extra" },
        { text: row.decoded != null ? row.decoded : NORMAL_DASH },
        { text: row.unit || "", cls: "unit" },
        { text: row.scale, cls: "extra" },
        { text: row.confidence || NORMAL_DASH, cls: "extra" },
        { text: STATE_TEXT[row.state] || row.state || NORMAL_DASH, tag: row.state || "unavailable" },
    ]));
}

let _busy = false;
async function loadStatus() {
    if (_busy) return;
    _busy = true;
    try {
        const d = await fetchJSON("/api/status");
        const sys = d.system;
        set("sys-model", fieldValue(sys.inverter_model));
        set("sys-serial", fieldValue(sys.serial_number));
        set("sys-protocol", fieldValue(sys.protocol_version));
        set("sys-product", fieldValue(sys.product_model));
        set("sys-connection", d.demo ? "Demo mode"
            : (sys.online ? "Connected" : "Disconnected"));
        updateLastUpdate(d);
    } catch (e) {
        set("sys-connection", "Dashboard unreachable");
    }

    // Diagnostics are independent: a failure here must not mark the system
    // offline or wipe the identity/status values above.
    try {
        const diag = await fetchJSON("/api/diagnostics");
        const stats = diag.stats;
        set("sys-last-read", fmtTime(stats.last_success_time));
        set("sys-read-errors", stats.read_errors);
        set("sys-conn-errors", stats.connection_errors);
        set("sys-total-reads", stats.total_reads);
        set("sys-last-error", stats.last_error_message
            ? stats.last_error_message + " (" + fmtTime(stats.last_error_time) + ")"
            : "None");
        renderDiagTable(diag.rows);
    } catch (e) { /* keep the last table */ }

    _busy = false;
}

loadConfig();
loadStatus();
setInterval(() => { if (!document.hidden) loadStatus(); }, 2000);
