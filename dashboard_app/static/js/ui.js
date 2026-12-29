/* ============================================================
   Small interface helpers for every page. Identical in web/ and
   dashboard_app/static/. Load before the page's other scripts.
   ============================================================ */

const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)");

// Write text only when it changed, so nothing is laid out needlessly.
function setText(target, text) {
    const el = typeof target === "string" ? document.getElementById(target) : target;
    text = String(text);
    if (el && el.textContent !== text) el.textContent = text;
}

// Roll a number to its new value. format(number) -> text.
function rollNumber(el, to, format) {
    if (!el) return;
    const from = el._number;
    el._number = to;
    cancelAnimationFrame(el._roll);
    if (from == null || to == null || format(from) === format(to) || document.hidden || REDUCED_MOTION.matches) {
        setText(el, to == null ? "\u2014" : format(to));
        return;
    }
    const start = performance.now();
    const tick = (now) => {
        const t = Math.min(1, (now - start) / 450), k = 1 - Math.pow(1 - t, 3);
        el._number = from + (to - from) * k;      // a newer value carries on from here
        setText(el, format(el._number));
        if (t < 1) el._roll = requestAnimationFrame(tick);
    };
    el._roll = requestAnimationFrame(tick);
}

// iOS-style alert. Resolves to true when confirmed.
function askConfirm(title, text, action) {
    const box = document.createElement("dialog");
    if (!box.showModal) return Promise.resolve(window.confirm(title));
    box.className = "sheet";
    box.setAttribute("aria-label", title);
    const h = document.createElement("h2"), p = document.createElement("p"), form = document.createElement("form");
    h.textContent = title;
    p.textContent = text || "";
    form.method = "dialog";
    for (const [label, value] of [["Cancel", ""], [action || "OK", "yes"]]) {
        const b = document.createElement("button");
        b.textContent = label;
        b.value = value;
        form.append(b);
    }
    box.append(h, p, form);
    document.body.append(box);
    box.addEventListener("click", (e) => { if (e.target === box) box.close(""); });
    box.showModal();
    return new Promise((resolve) => box.addEventListener("close", () => {
        box.remove();
        resolve(box.returnValue === "yes");
    }));
}

// Slide the highlight of a segmented control under its active button.
function slideThumb(group, active) {
    let thumb = group.querySelector(":scope > .thumb");
    if (!active) { if (thumb) thumb.style.opacity = 0; return; }
    const isNew = !thumb;
    if (isNew) {
        thumb = document.createElement("i");
        thumb.className = "thumb";
        thumb.style.transition = "none";
        group.prepend(thumb);
    }
    thumb.style.opacity = 1;
    thumb.style.width = active.offsetWidth + "px";
    thumb.style.transform = "translateX(" + active.offsetLeft + "px)";
    if (isNew) requestAnimationFrame(() => requestAnimationFrame(() => { thumb.style.transition = ""; }));
}

// Fill a table body, reusing its cells. A row is a list of { text, cls, tag }.
function fillTable(body, rows) {
    if (body.rows.length !== rows.length || body.rows[0].cells.length !== rows[0].length) {
        body.textContent = "";
        rows.forEach((row) => {
            const tr = body.insertRow();
            row.forEach((c) => {
                const td = tr.insertCell();
                if (c.cls) td.className = c.cls;
                if (c.tag) td.append(document.createElement("span"));
            });
        });
    }
    rows.forEach((row, i) => row.forEach((c, k) => {
        const td = body.rows[i].cells[k];
        if (c.tag) {
            const cls = "status-tag " + c.tag;
            if (td.firstChild.className !== cls) td.firstChild.className = cls;
        }
        setText(c.tag ? td.firstChild : td, c.text);
        if (c.title != null && td.title !== c.title) td.title = c.title;
    }));
}
