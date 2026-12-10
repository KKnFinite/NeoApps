(() => {
    "use strict";
    const page = document.querySelector("[data-lineup-page]");
    if (!page) return;

    const contacts = page.querySelector(".neorain-load-planner-contacts");
    const narrow = matchMedia("(max-width: 900px)");
    if (narrow.matches && !contacts.hasAttribute("data-lineup-contacts-open")) contacts.open = false;
    narrow.addEventListener("change", event => {
        if (!event.matches) contacts.open = true;
    });

    const feedback = window.NeoFormFeedback;
    const states = new Map();
    const controls = form => Array.from(form.elements).filter(el => el.matches("[data-lineup-field]"));
    const show = (control, message = "", kind = "") => {
        const output = control.closest("td").querySelector("[data-lineup-feedback]");
        feedback.status(output, message, kind);
        if (kind === "error") {
            control.setAttribute("aria-invalid", "true");
            control.setAttribute("aria-describedby", output.id);
        } else {
            control.removeAttribute("aria-invalid");
            control.removeAttribute("aria-describedby");
        }
    };

    async function drain(form, state) {
        if (state.busy || state.conflict) return;
        state.busy = true;
        while (state.pending.size) {
            const edits = state.pending;
            state.pending = new Map();
            const fields = controls(form);
            const changed = fields.filter(field =>
                edits.has(field) && edits.get(field) !== field.dataset.savedValue
            );
            for (const field of edits.keys()) show(field);
            if (!changed.length) continue;

            const body = new FormData(form);
            // Submit committed edits together with the last saved companion
            // value. A different field may still contain an uncommitted draft.
            for (const field of fields) body.set(field.name, edits.get(field) ?? field.dataset.savedValue);
            for (const field of changed) show(field, "Saving…");
            try {
                const response = await fetch(location.href, {
                    method: "POST", body, headers: {Accept: "application/json"}, redirect: "error",
                });
                const result = await response.json();
                if (!response.ok || !result.ok) {
                    throw Object.assign(new Error(result.error || "Unable to save this edit."), {
                        field: result.field, conflict: response.status === 409,
                        validation: response.status === 400,
                    });
                }
                form.elements.expected_version.value = result.version;
                for (const field of fields) {
                    const value = result.values[field.name];
                    field.dataset.savedValue = value;
                    if (edits.has(field) && !state.pending.has(field) && field.value === edits.get(field)) {
                        field.value = value;
                    }
                }
                for (const field of changed) show(field);
            } catch (error) {
                for (const field of changed) show(field);
                const field = fields.find(control => control.name === error.field) || changed[0];
                // Keep drafts. An unknown response or a stale version must
                // never replay queued edits against a different saved version.
                if (error.validation) {
                    state.pending = new Map([...edits, ...state.pending]);
                } else {
                    state.conflict = true;
                }
                show(field, error.validation ? error.message : error.conflict
                    ? error.message + " Your edits are kept here."
                    : "The save could not be confirmed. Your edits are kept here. Reopen the Lineup to check saved values.",
                "error");
                break;
            }
        }
        state.busy = false;
    }

    page.addEventListener("change", event => {
        const control = event.target.closest("[data-lineup-field]");
        if (!control?.form) return;
        const form = control.form;
        if (!states.has(form)) states.set(form, {pending: new Map(), busy: false, conflict: false});
        const state = states.get(form);
        state.pending.set(control, control.value);
        void drain(form, state);
    });
    page.addEventListener("keydown", event => {
        if (event.key === "Enter" && event.target.matches("input[data-lineup-field]")) {
            event.preventDefault();
            event.target.blur();
        }
    });
    page.addEventListener("submit", event => {
        if (event.target.matches("[data-lineup-save]")) event.preventDefault();
    });
})();
