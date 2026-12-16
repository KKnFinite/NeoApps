/* Declarative application actions; never evaluate markup as JavaScript. */
(() => {
    "use strict";
    document.addEventListener("change", (event) => {
        const select = event.target instanceof HTMLSelectElement ? event.target : null;
        if (select?.matches("[data-submit-on-change]") && select.form) {
            select.form.requestSubmit();
        }
    });
    document.addEventListener("click", (event) => {
        event.target.closest?.("[data-remove-vacation-entry]")?.closest("article")?.remove();
    });
    // Run before node-specific submission listeners. Cancellation must prevent
    // both native navigation and a later JavaScript mutation handler.
    document.addEventListener("submit", (event) => {
        if (event.defaultPrevented) return;
        const form = event.target instanceof HTMLFormElement ? event.target : null;
        if (!form) return;
        const message = event.submitter?.dataset.confirmMessage || form.dataset.confirmMessage;
        if (message && !window.confirm(message)) {
            event.preventDefault();
            event.stopImmediatePropagation();
            return;
        }
        if (event.submitter?.hasAttribute("data-confirm-capacity-override")) {
            let field = form.querySelector('input[name="capacity_override"]');
            if (!field) {
                field = document.createElement("input");
                field.type = "hidden";
                field.name = "capacity_override";
                form.append(field);
            }
            field.value = "1";
        }
    }, true);
})();

// Pending operator actions have no physical deadline. A deliberate save is
// independent of operational reads, and a sent request is never replayed.
(() => {
    "use strict";
    const pending = new Set(), pause = new Set();
    let shown = !document.hidden, away = false;
    const visible = () => shown && !document.hidden;
    function cancel(item) {
        if (pending.delete(item)) window.clearTimeout(item.timer);
    }
    function arm(item) {
        if (!visible() || !pending.has(item)) return;
        item.timer = window.setTimeout(() => {
            if (!visible() || !pending.delete(item)) return;
            item.run();
        }, Math.max(0, item.due - Date.now()));
    }
    function later(run, delay) {
        const item = {run, due: Date.now() + delay};
        pending.add(item);
        arm(item);
        return item;
    }
    const sync = live => {
        if (live === shown) return;
        shown = live;
        if (live) pending.forEach(arm);
        else {
            pending.forEach(item => window.clearTimeout(item.timer));
            pause.forEach(fn => fn());
        }
    };
    if (window.NeoLiveUpdates?.watch) {
        const bind = () => window.NeoLiveUpdates.watch(document.querySelector("main.content"), sync,
            {physical: false, local: true});
        if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind, {once:true});
        else bind();
    } else {
        // Static pages have no Sort metadata, live scripts or recurring work.
        const update = () => sync(!away && !document.hidden);
        document.addEventListener("visibilitychange", update);
        for (const [owner, event, hidden] of [[window, "pagehide", true], [window, "pageshow", false],
                [document, "freeze", true], [document, "resume", false]]) {
            owner.addEventListener(event, () => { away = hidden; update(); });
        }
    }
    window.NeoPageActions = Object.freeze({later, cancel, visible, onPause: fn => pause.add(fn)});
})();
