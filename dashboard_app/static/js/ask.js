/* Ask page. Text is only ever added with textContent. */
(function () {
    const KEY = "solis:ask";
    const log = document.getElementById("ask-log"), ideas = document.getElementById("ask-ideas");
    const form = document.getElementById("ask-form"), input = document.getElementById("ask-input");
    const send = document.getElementById("ask-send"), clear = document.getElementById("ask-clear");
    let turns = [], busy = false;
    try { turns = JSON.parse(sessionStorage.getItem(KEY)) || []; } catch (e) { turns = []; }

    const save = () => { try { sessionStorage.setItem(KEY, JSON.stringify(turns.slice(-20))); } catch (e) { /* private mode */ } };
    const refresh = () => {
        ideas.hidden = log.childElementCount > 0;
        clear.hidden = busy || !log.childElementCount;
        send.disabled = busy || !input.value.trim();
    };

    function bubble(kind, text, facts) {
        const el = document.createElement("div");
        el.className = "ask-msg " + kind;
        el.textContent = text;
        if (facts && facts.length) {
            const dl = document.createElement("dl");
            dl.className = "ask-facts";
            facts.forEach((f) => {
                const row = document.createElement("div");
                const dt = document.createElement("dt"), dd = document.createElement("dd");
                dt.textContent = f.label;
                dd.textContent = f.value;
                row.append(dt, dd);
                dl.append(row);
            });
            el.append(dl);
        }
        log.append(el);
        return el;
    }

    async function ask(text) {
        text = text.trim();
        if (busy || !text) return;
        busy = true;
        input.value = "";
        bubble("me", text);
        const wait = bubble("ai", "");
        wait.innerHTML = '<div class="ask-dots" role="status" aria-label="Working it out"><i></i><i></i><i></i></div>';
        refresh();
        form.scrollIntoView({ block: "end", behavior: "smooth" });
        const next = turns.concat({ role: "user", content: text });
        try {
            const messages = next.slice(-7).map((t) => ({ role: t.role, content: t.content }));
            const data = await postJSON("/api/ask", { messages }, 100000);
            wait.remove();
            bubble("ai", data.answer, data.facts);
            turns = next.concat({ role: "assistant", content: data.answer, facts: data.facts });
            save();
        } catch (e) {
            wait.remove();
            if (e.status === 401) { location.reload(); return; }
            bubble("ai error", e.data && e.data.error ? e.data.error
                : e.name === "AbortError" ? "That took too long. Try again." : "Couldn't reach the monitor. Try again.");
            if (!input.value) input.value = text;      // easy to resend
        } finally {
            busy = false;
            refresh();
            form.scrollIntoView({ block: "end", behavior: "smooth" });
        }
    }

    form.addEventListener("submit", (e) => { e.preventDefault(); ask(input.value); });
    input.addEventListener("input", refresh);
    ideas.addEventListener("click", (e) => { if (e.target.closest("button")) ask(e.target.textContent); });
    clear.addEventListener("click", () => { turns = []; save(); log.textContent = ""; refresh(); input.focus(); });
    turns.forEach((t) => bubble(t.role === "user" ? "me" : "ai", t.content, t.facts));
    refresh();
})();
