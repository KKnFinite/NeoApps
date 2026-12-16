/* Apply authorized server-rendered Rain content without navigating the document. */
(() => {
    "use strict";
    const mission = "[data-neorain-mission-id], [data-neorain-delay-mission-id]";
    const dirty = [
        "rain-override-dirty", "neorain-dirty", "neorain-saving", "neorain-no-return-saving",
        "neorain-late-inclusion-saving", "neorain-service-dirty", "neorain-service-saving",
        "neorain-delay-dirty", "neorain-delay-saving",
        "neorain-planner-ack-saving",
    ].map(name => `[data-${name}="true"]`).join(",");
    const missionId = el => el?.dataset.neorainMissionId || el?.dataset.neorainDelayMissionId;
    function editing(root) {
        const protectedIds = new Set();
        for (const el of root.querySelectorAll(dirty)) {
            const id = missionId(el.closest(mission));
            if (id) protectedIds.add(id);
        }
        return protectedIds;
    }
    function key(el) {
        if (el.nodeType !== 1) return "";
        if (el.id) return "#" + el.id;
        if (el.matches("[data-rain-reset-tools]")) return "reset-tools";
        if (el.matches(".neorain-board-content")) return "board-content";
        if (el.hasAttribute("data-rainrock-flight")) return "report:" + el.dataset.rainrockFlight;
        if (missionId(el)) return "flight:" + missionId(el);
        if (el.matches("input,textarea,select")) return el.tagName + ":" + el.name;
        if (el.matches(".neorain-delay-existing-row")) {
            return el.querySelector("[name=note_id], [name=delay_id]")?.value || "";
        }
        return "";
    }
    function localAttribute(el, name) {
        if (name === "open" && el.tagName === "DETAILS") return true;
        if (name === "aria-expanded") return true;
        return name === "hidden" && el.matches("[data-neorain-delay-panel], [data-neorain-mobile-inline-detail], [data-neorain-board-support]");
    }
    function sync(node, next, hold) {
        if (node.nodeType !== 1) {
            if (node.nodeValue !== next.nodeValue) node.nodeValue = next.nodeValue;
            return;
        }
        if (hold(node) || node.matches("[data-rain-reset-tools], [data-neorain-late-inclusion-message], [data-planner-ack-feedback]")) return;
        const expanded = node.classList.contains("is-expanded");
        for (const name of new Set([...node.getAttributeNames(), ...next.getAttributeNames()])) {
            if (localAttribute(node, name)) continue;
            const value = next.getAttribute(name);
            if (node.getAttribute(name) === value) continue;
            if (value === null) node.removeAttribute(name);
            else node.setAttribute(name, value);
        }
        if (expanded) node.classList.add("is-expanded");
        if (node.firstChild || next.firstChild) children(node, next, hold);
        if (node.matches("input,textarea,select") && node.value !== next.value) node.value = next.value;
        if (node.matches("input[type=checkbox]")) node.checked = next.checked;
    }
    // Keys are local to each list. A reordered departure never inherits another flight's editor.
    function children(parent, incoming, hold) {
        const keyed = new Map(Array.from(parent.childNodes, el => [key(el), el]));
        let cursor = parent.firstChild;
        for (const next of Array.from(incoming.childNodes)) {
            const id = key(next);
            let node = id ? keyed.get(id) : (cursor && !key(cursor) ? cursor : null);
            if (id) keyed.delete(id);
            if (node?.nodeName !== next.nodeName) node = null;
            if (!node) {
                parent.insertBefore(next.cloneNode(true), cursor);
                continue;
            }
            if (node !== cursor) {
                if (node.contains(document.activeElement)) {
                    // Move its preceding siblings instead. Detaching a focused HHMM
                    // editor would fire blur/autosave on browsers without moveBefore.
                    const after = node.nextSibling;
                    while (cursor !== node) {
                        const prior = cursor;
                        cursor = prior.nextSibling;
                        parent.insertBefore(prior, after);
                    }
                } else parent.insertBefore(node, cursor);
            }
            sync(node, next, hold);
            cursor = node.nextSibling;
        }
        while (cursor) {
            const rest = cursor.nextSibling;
            if (!hold(cursor) && !(cursor.nodeType === 1 && Array.from(cursor.querySelectorAll(mission)).some(hold))) cursor.remove();
            cursor = rest;
        }
    }
    const parse = html => {
        const template = document.createElement("template");
        template.innerHTML = html;
        return template.content;
    };
    function formHasDraft(form) {
        return Array.from(form.elements).some(control => {
            if (control.disabled || control.type === "hidden") return false;
            if (control.type === "checkbox" || control.type === "radio") {
                return control.checked !== control.defaultChecked;
            }
            if (control.tagName === "SELECT") {
                const initial = Array.from(control.options).find(option => option.defaultSelected) || control.options[0];
                return initial && control.value !== initial.value;
            }
            return control.defaultValue !== undefined && control.value !== control.defaultValue;
        });
    }
    function bindDirectionSwitch(root) {
        const directions = root.querySelector("[data-neorain-flight-directions]");
        const notice = root.querySelector("[data-neorain-direction-notice]");
        if (!directions || !notice) return;
        const scrollKey = "neorain:direction-scroll:" + root.dataset.neorainBoardPage;
        if (!location.hash) {
            try {
                const lastScroll = Number(sessionStorage.getItem(scrollKey));
                if (lastScroll > 0) requestAnimationFrame(() => window.scrollTo(0, lastScroll));
                sessionStorage.removeItem(scrollKey);
            } catch (_) {}
        }
        directions.addEventListener("click", event => {
            if (!event.target.closest("[data-neorain-direction]")) return;
            const forms = root.querySelectorAll(".neorain-mission-tools form, [data-neorain-crew-collapse] form");
            if (root.querySelector(dirty) || Array.from(forms).some(formHasDraft)) {
                event.preventDefault();
                notice.textContent = "Finish or clear the current edits before switching directions.";
                notice.hidden = false;
                return;
            }
            try { sessionStorage.setItem(scrollKey, String(window.scrollY)); } catch (_) {}
        });
        root.addEventListener("input", () => { notice.hidden = true; });
    }
    function bindBoardForms(root) {
        const fieldsByForm = new WeakMap();
        if (location.hash === "#rain-tail-tools") root.querySelector("#rain-tail-tools")?.setAttribute("open", "");
        root.addEventListener("input", event => fieldsByForm.get(event.target.form)?.clear(event.target));
        root.addEventListener("submit", async event => {
            const form = event.target;
            const output = form.querySelector("[data-rain-form-feedback]");
            const feedback = window.NeoFormFeedback;
            if (!output || !feedback) return;
            event.preventDefault();
            if (form.dataset.rainFormSaving) return;
            const fields = fieldsByForm.get(form) || feedback.attach(form);
            fieldsByForm.set(form, fields);
            fields.clearAll();
            form.closest("[data-neorain-crew-collapse]")?.setAttribute("data-neorain-crew-dirty", "true");
            form.closest(".neorain-mission-tools")?.setAttribute("data-tools-edited", "");
            form.dataset.rainFormSaving = "true";
            const draft = new FormData(form);
            const submit = event.submitter;
            if (submit?.name) draft.append(submit.name, submit.value);
            if (submit) submit.disabled = true;
            feedback.status(output, "Saving…");
            try {
                const response = await fetch(form.getAttribute("action"), {method: "POST", body: draft,
                    credentials: "same-origin", headers: {Accept: "application/json"}});
                const result = await response.json();
                if (response.ok && result.ok) {
                    history.replaceState(history.state, "", result.location);
                    location.reload();
                    return;
                }
                const control = result.field && form.querySelector('[name="' + CSS.escape(result.field) + '"]');
                if (control) {
                    fields.mark(control, result.error);
                    feedback.focus(control);
                    feedback.status(output, "");
                } else {
                    feedback.status(output, result.error || "Unable to save.", "error");
                }
            } catch (_) {
                feedback.status(output, "The save could not be confirmed. Check the current values before retrying.", "error");
            } finally {
                delete form.dataset.rainFormSaving;
                if (submit) submit.disabled = false;
            }
        });
    }
    function applyArrivalValues(row, data) {
        row.dataset.rainArrivalTone = data.variance_color || "";
        row.classList.toggle("neorain-inbound-row--blocked-in", Boolean(data.block_in));
        row.querySelectorAll("[data-arrival-eta]").forEach(el => { el.hidden = Boolean(data.block_in); });
        for (const el of row.querySelectorAll("[data-rain-arrival-value]")) {
            const field = el.dataset.rainArrivalValue;
            const value = data[field];
            const populated = value != null && !["", "-", "—", "–"].includes(value);
            el.toggleAttribute("data-rain-arrival-populated", populated);
            if (el.hasAttribute("data-neorain-display")) {
                el.textContent = populated ? value : (el.dataset.rainArrivalEmpty || "");
            }
            if (field === "ground_time") {
                el.classList.toggle("neorain-ground-time-warning", Boolean(data.ground_time_warning));
            } else if (field === "connecting_flight") {
                el.title = data.connecting_outbound || "";
            }
        }
    }

    function applyOperationalRow(row, data) {
        if (row.matches("[data-neorain-inbound-row]")) applyArrivalValues(row, data);
        for (const el of row.querySelectorAll("[data-rain-arrival-status]")) {
            el.dataset.rainArrivalStatus = data.arrival_status_color || "";
            el.textContent = data[el.dataset.neorainDisplay] || "-";
            if (el.dataset.neorainDisplay === "mobile_status") el.title = data.status || "";
        }
        for (const el of row.querySelectorAll("[data-rain-variance]")) {
            el.dataset.rainVariance = data.variance_color || "";
        }
        if (!data.fuel_status_color) return;
        for (const el of row.querySelectorAll("[data-neorain-scorpion-fuel]")) {
            const final = Boolean(data.scorpion_fuel_final);
            el.dataset.rainFuelColor = final ? "" : data.fuel_status_color;
            el.dataset.rainFuelRedAt = final ? "" : (data.fuel_status_red_at_ms ?? "");
            let label = data.scorpion_fuel_display || "—";
            if (!final && el.hasAttribute("data-rain-fuel-compact")) {
                label = label.toLowerCase().replace(/\b\w/g, letter => letter.toUpperCase()).replace("Fob", "FOB");
            }
            el.dataset.scorpionStatus = data.scorpion_fuel_status || "";
            el.dataset.scorpionFinal = String(final);
            el.title = data.scorpion_fuel_detail || "";
            el.classList.toggle("rain-fuel-pending", Boolean(data.fuel_review_pending));
            el.textContent = label;
        }
    }
    function applyFuelUrgency(root) {
        const now = Date.now();
        for (const el of root.querySelectorAll('[data-rain-fuel-red-at]:not([data-rain-fuel-red-at=""])')) {
            if (now >= Number(el.dataset.rainFuelRedAt)) el.dataset.rainFuelColor = "red";
        }
    }
    function start(root, initial) {
        bindDirectionSwitch(root);
        bindBoardForms(root);
        const board = root.dataset.neorainBoardPage;
        root.addEventListener("neorain:late-summary", ({detail}) => {
            if (!detail?.flightData) return;
            for (const el of root.querySelectorAll("[data-neorain-flight-value]")) {
                const [direction, wave, metric] = el.dataset.neorainFlightValue.split(".");
                if (direction !== board) continue;
                const value = detail.flightData[wave]?.[metric];
                el.textContent = value ?? "";
                if (wave === "combined" && metric === "with_removed") {
                    el.classList.toggle("neorain-flight-removed-total", value != null);
                }
            }
        });
        const field = board + "Revision";
        const content = root.querySelector("[data-neorain-live-content]");
        const status = root.querySelector("[data-neorain-refresh-status]");
        let refresh = initial;
        let pendingHtml;
        let editGeneration = 0;
        let active = true;
        const edited = () => { editGeneration++; };
        for (const type of ["input", "change", "submit", "click", "neorain:revision", "neorain:inbound-revision"]) {
            root.addEventListener(type, edited, true);
        }
        const withinSort = () => refresh.sort_start_ms <= Date.now() && Date.now() < refresh.sort_end_ms;
        const controller = window.NeoLiveUpdates.create({
            intervalMs: refresh.live_screen_refresh_interval_ms,
            continuousWhileVisible: true,
            root,
            poll: async cycle => {
                if (!active || !withinSort()) { controller.setEnabled(false); return; }
                const url = new URL(root.dataset.revisionUrl, location.origin);
                url.searchParams.set("revision", root.dataset[field]);
                url.searchParams.set("content", "1");
                const before = editGeneration;
                const held = editing(root);
                try {
                    const response = await (window.NeoLiveRevision?.fetch || fetch)(url, {signal: cycle?.signal, cache:"no-store", credentials:"same-origin"});
                    if (cycle && !cycle.current()) return;
                    if (board === "planner" && (response.redirected || [401,403,409].includes(response.status))) {
                        content.replaceChildren();
                        pendingHtml = null;
                        controller.setEnabled(false);
                        status.textContent = "Your access or Sort changed. Reopen Load Planner.";
                        status.hidden = false;
                        return;
                    }
                    if (!response.ok || response.redirected) throw new Error("Refresh unavailable.");
                    const payload = await response.json();
                    if (cycle && !cycle.current()) return;
                    if (!active || !withinSort()) { controller.setEnabled(false); return; }
                    refresh = payload.refresh || {};
                    controller.setServerStatus({...refresh, auto_refresh_enabled: withinSort()});
                    if (!withinSort() || !refresh.auto_refresh_enabled || before !== editGeneration) return;
                    if (payload.changed && !payload.html) throw new Error("Board content unavailable.");
                    if (payload.changed) pendingHtml = payload.html;
                    if (pendingHtml) {
                        const fragment = parse(pendingHtml);
                        for (const id of editing(root)) held.add(id);
                        let deferred = false;
                        const hold = el => {
                            if (el.nodeType !== 1) return false;
                            const busy = held.has(missionId(el)) || el.matches("[data-neorain-crew-dirty=true]") ||
                                (el.matches(".neorain-mission-tools, [data-neorain-crew-collapse]") &&
                                 (el.contains(document.activeElement) || el.matches("[data-tools-edited]")));
                            if (busy) deferred = true;
                            return busy;
                        };
                        children(content, fragment, hold);
                        if (deferred) root.dataset.neorainRefreshDeferred = "true";
                        else delete root.dataset.neorainRefreshDeferred;
                        if (!deferred) pendingHtml = null;
                        root.dataset[field] = payload.revision;
                    }
                    if (board !== "inbound") applyFuelUrgency(root);
                    status.hidden = true;
                } catch (error) {
                    if (cycle && !cycle.current()) return;
                    status.textContent = "Live update unavailable. Showing the last received board.";
                    status.hidden = false;
                    throw error;
                }
            },
        });
        root.addEventListener("input", event => {
            event.target.closest(".neorain-mission-tools")?.setAttribute("data-tools-edited", "");
        });
        const resume = () => {
            const beforeOpening = Number.isFinite(refresh.sort_end_ms) && Date.now() < refresh.sort_start_ms;
            controller.setServerStatus({
                ...refresh, auto_refresh_enabled: withinSort(),
                ...(beforeOpening ? {reason: "before_ops_window", resume_at_ms: refresh.sort_start_ms} : {}),
            });
        };
        window.addEventListener("pagehide", () => {
            active = false;
            if (board === "planner") {
                content.replaceChildren();
                pendingHtml = null;
                root.dataset[field] = "";
                status.textContent = "Reopen Load Planner to check current assignments.";
                status.hidden = false;
            }
        });
        window.addEventListener("pageshow", event => {
            if (event.persisted) active = true;
        });
        resume();
    }
    window.NeoRainBoard = {start, applyOperationalRow, updateReport: (root, html) => children(root, parse(html), () => false)};
})();
