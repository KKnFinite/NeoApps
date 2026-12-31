(() => {
    "use strict";

    // A single pending revision survives dirty editing, without another poller.
    const createRefreshGate = ({isDirty, refresh, insideSort = () => true}) => {
        let pending = null;
        let busy = false;
        return {
            async changed(revision, manual = false) {
                pending = {revision, manual};
                return this.resume();
            },
            async resume() {
                if (pending === null || busy || isDirty() || (!pending.manual && !insideSort())) return;
                const request = pending;
                busy = true;
                try {
                    if (await refresh(request.revision, request.manual) !== false && pending === request) pending = null;
                } finally { busy = false; }
                if (pending !== null && pending !== request) return this.resume();
            },
            reset() { pending = null; },
        };
    };
    const acceptSaveResponse = (response, payload, render) => {
        if (response.status === 409) {
            render(payload, "DATA CHANGED · REVIEW CURRENT VALUES");
            return;
        }
        if (!response.ok || !payload.ok) throw new Error(payload.error || "Save failed.");
        render(payload, "Saved");
    };
    const entryChanges = (fields, baseline, apuIntent, running) => fields.filter(c=>(c.value!==baseline(c) || c.dataset?.freshReading)
        && (!['apu_override_allowance','apu_override_enabled'].includes(c.name) || apuIntent || running!=='yes'));
    const newerDrafts = (fields, baseline, snapshot, submitted, conflict) => fields.filter(c=>
        c.value!==snapshot.get(c.name) || (conflict && c.value!==baseline(c))
        || (!submitted.has(c.name) && (c.value!==baseline(c) || c.dataset?.freshReading))).map(c=>[c.name,c.value]);
    const fuelReading = value => {
        const text = value.trim().replace(/^(\d+)\.$/, "$1");
        return text === "" || /^(?:\d+(?:\.\d{1,2})?|\.\d{1,2})$/.test(text) ? text : null;
    };
    const directReceipt = (response, payload) => {
        if (!response.ok || !payload.ok) throw new Error(payload.error || 'Completion failed. Draft retained.');
        if (!payload.direct_entry_receipt?.id || !payload.direct_entry_receipt.completed_at)
            throw new Error('Completion not confirmed. Draft retained; retry this same entry to recover its receipt.');
        return payload;
    };
    if (typeof module !== "undefined" && module.exports) {
        module.exports = {createRefreshGate, acceptSaveResponse, entryChanges, newerDrafts, fuelReading, directReceipt};
    }
    if (typeof document === "undefined") return;

    const baselines = new WeakMap();
    const draftReviews = new WeakMap();
    const fieldFeedback = new WeakMap();
    const feedbackFor = form => {
        if (!fieldFeedback.has(form)) fieldFeedback.set(form, window.NeoFormFeedback.attach(form));
        return fieldFeedback.get(form);
    };
    const dialog = document.querySelector("[data-fuel-data-dialog]");
    const content = dialog?.querySelector("[data-fuel-data-content]");
    let panelUrl = null;
    let panelRevision = null;
    let generation = 0;
    const controls = (scope) => Array.from(scope.querySelectorAll(
        "input[name], select[name], textarea[name]"
    )).filter(control => !control.closest('.scorpion-optional-verification')
        && !["csrf_token", "expected", "assignment_id", "apu_override_present", "direct_entry_token"].includes(control.name));
    const hasDirty = (scope) => Boolean(scope && (
        scope.matches?.('[data-fuel-data-busy="true"]') || scope.querySelector('[data-fuel-data-busy="true"]')
        || scope.querySelector("[data-fuel-draft-review]:not([hidden])")
        || controls(scope).some(control => baselines.has(control) && (control.value !== baselines.get(control) || control.dataset.freshReading))
    ));
    const initialize = (scope) => {
        scope.querySelectorAll("[data-fuel-data-card]").forEach(card => {
            window.NeoScorpionFuelPlanning?.initialize(card);
        });
        controls(scope).forEach(control => baselines.set(control, control.value));
    };
    const status = (scope, message, state = "") => {
        if (!scope) return;
        const outputs = scope.querySelectorAll("[data-fuel-data-status], [data-fuel-action-feedback], [data-direct-entry-feedback]");
        outputs.forEach(output => {
            output.classList.add("form-feedback");
            window.NeoFormFeedback.status(output, message, state);
        });
        const output = outputs[0];
        if (!output && scope === content) content.textContent = message;
    };
    const headers = () => ({
        "Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
        "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "",
    });
    const renderPanel = (payload, message = "", state = "") => {
        content.innerHTML = payload.html || "";
        if (!payload.html) content.textContent = `${message ? message + " · " : ""}Assignment is no longer active.`;
        panelRevision = `${payload.operation_id}:${payload.revision}`;
        initialize(content);
        if (payload.html) status(content, message, state);
    };
    const dispatchRoot = document.querySelector("[data-fuel-dispatch-live]");
    let reads;
    if (dialog) window.NeoLiveUpdates?.watch(dispatchRoot, active => {
        reads?.abort();
        reads = active ? new AbortController() : null;
    });
    const refreshGate = createRefreshGate({
        isDirty: () => !dialog?.open || hasDirty(content),
        insideSort: () => Boolean(reads && window.NeoLiveUpdates.active(dispatchRoot)),
        async refresh(revision, manual) {
            if (revision === panelRevision) return;
            const requestGeneration = generation;
            const signal = manual ? undefined : reads?.signal;
            const response = await fetch(panelUrl, {signal, cache: "no-store", credentials: "same-origin", headers: headers()})
                .catch(error => { if (!signal?.aborted) throw error; });
            if (signal?.aborted) return false;
            const payload = await response.json().catch(() => ({ok: false, error: "Unable to load Fueler Data. Reload and try again."}));
            if (requestGeneration !== generation || !dialog.open) return;
            if (!manual && (signal?.aborted || !window.NeoLiveUpdates.active(dispatchRoot))) return false;
            // Typing may have started while the request was in flight.
            if (hasDirty(content)) return false;
            if (response.status === 404) {
                renderPanel({html: "", revision});
                return;
            }
            if (!response.ok) throw new Error(payload.error || "Refresh failed.");
            renderPanel(payload);
        },
    });
    window.NeoScorpionFuelData = {
        isOpen: () => Boolean(dialog?.open),
        hasDirty,
        initialize,
        revisionChanged: (revision, operationId, manual = false) => refreshGate.changed(`${operationId}:${revision}`, manual).catch(error => status(content, error.message, "error")),
    };
    initialize(document);

    // One in-flight entry save per physical card. Typing stays enabled; only
    // changed fields are sent with the server's field-level optimistic baseline.
    const autoStates = new WeakMap();
    const autoState = card => {
        if (!autoStates.has(card)) autoStates.set(card,{timer:null,busy:false,again:false,apu:false,action:null});
        return autoStates.get(card);
    };

    const entryForms = "[data-fuel-planning-form], [data-apu-editor-form]";
    const entryControls = card => controls(card).filter(input => input.closest(entryForms));
    const currentState = card => JSON.parse(card.dataset.editBaseline);
    const sameVisit = (previous, current) =>
        ["operation_id", "mission_id", "cycle", "tail", "assigned_fueler_user_id", "assigned_truck_id"]
            .every(key => previous[key] === current[key])
        && ((previous.work_ref === current.work_ref && previous.physical_sequence === current.physical_sequence)
            || (previous.work_ref === null && previous.physical_sequence === null && current.physical_sequence === 1));
    const draftFieldsUnchanged = (values, baseline, current) =>
        values.every(([name]) => baseline[name] === current[name]);
    const fieldLabel = input => input.getAttribute("aria-label") || input.labels?.[0]?.textContent.trim()
        || input.name.replaceAll("_", " ");
    const captureDraft = card => ({
        origin: currentState(card),
        values: entryControls(card).filter(input => input.value !== baselines.get(input) || input.dataset.freshReading)
            .map(input => [input.name, input.value]),
        apu: autoState(card).apu,
    });
    const restoreDraft = (card, values, apu) => {
        autoState(card).apu ||= apu;
        const restored = [];
        for (const input of entryControls(card)) {
            if (!values.has(input.name)) continue;
            input.value = values.get(input.name);
            restored.push(input);
        }
        restored.forEach(input => input.dispatchEvent(new Event("input", {bubbles: true})));
    };
    const showDraft = (card, draft, hasCurrent) => {
        const panel = card.querySelector("[data-fuel-draft-review]");
        const form = card.querySelector(entryForms);
        const inputs = new Map(entryControls(card).map(input => [input.name, input]));
        const canApply = Boolean(hasCurrent && form && sameVisit(draft.origin, currentState(card))
            && draft.values.every(([name]) => inputs.has(name)));
        const disabled = draftReviews.get(card)?.disabled
            || Array.from(form?.elements || []).filter(input => !input.disabled);
        disabled.forEach(input => { input.disabled = true; });
        draftReviews.set(card, {...draft, hasCurrent, canApply, disabled});
        panel.querySelector("[data-fuel-draft-message]").textContent = canApply
            ? "Compare your draft with the saved values before applying it."
            : "This draft belongs to an earlier assignment state. Keep a copy of any verified readings before discarding it.";
        const items = draft.values.map(([name, value]) => {
            const item = document.createElement("li");
            const input = inputs.get(name);
            item.textContent = (input ? fieldLabel(input) : name.replaceAll("_", " "))
                + " · Draft: " + (value || "blank")
                + (canApply ? " · Saved: " + (input.value || "blank") : "");
            return item;
        });
        panel.querySelector("[data-fuel-draft-values]").replaceChildren(...items);
        if (!canApply) panel.querySelector("[data-fuel-draft-apply]")?.remove();
        panel.hidden = false;
    };
    const reconcileConflict = (card, payload, draft) => {
        const holder = document.createElement("div");
        holder.innerHTML = payload.html || "";
        const incoming = holder.querySelector("[data-fuel-data-card]");
        const latest = incoming && currentState(incoming);
        const hasCurrent = Boolean(incoming && incoming.dataset.fuelAssignmentId === card.dataset.fuelAssignmentId
            && latest.operation_id === draft.origin.operation_id && latest.mission_id === draft.origin.mission_id);
        if (hasCurrent) {
            initialize(holder);
            if (content?.contains(card)) {
                generation += 1;
                panelRevision = payload.operation_id + ":" + payload.revision;
            }
            card.replaceWith(incoming);
            card = incoming;
        }
        if (draft.values.length) {
            showDraft(card, draft, hasCurrent);
            card.querySelector("[data-fuel-draft-review]").focus();
        }
        status(card, hasCurrent
            ? "Fuel data changed. Review the latest visit before trying the action again."
            : "This visit is unavailable. Review any retained draft, then reload Fueler Assignments.", "error");
        return card;
    };
    const deferredEntries = new Set();
    let entriesVisible = true;
    const scheduleEntrySave = (form, delay=650) => {
        const card=form?.closest('[data-fuel-data-card]');
        if (!card?.isConnected || draftReviews.has(card) || !form.matches('[data-fuel-autosave]')) return;
        const state=autoState(card);
        clearTimeout(state.timer);
        state.timer=null;
        deferredEntries.delete(form);
        if(state.busy || card.dataset.fuelDataBusy==='true') { state.again=true; return; }
        if (!hasDirty(form)) {
            if (card.querySelector("[data-fuel-data-status]")?.dataset.feedbackState !== "success") status(card, "");
            return;
        }
        status(card,'Pending autosave…');
        if (!entriesVisible) { deferredEntries.add(form); return; }
        state.timer=setTimeout(()=>{
            state.timer=null;
            if (entriesVisible) saveEntryAutomatically(form);
            else deferredEntries.add(form);
        },delay);
    };
    window.NeoLiveUpdates?.watch(dispatchRoot || document.querySelector("[data-fuel-assignments-live]"), visible => {
        entriesVisible = visible;
        if (!visible) {
            for (const form of document.querySelectorAll("[data-fuel-autosave]")) {
                const state = autoStates.get(form.closest("[data-fuel-data-card]"));
                if (state?.timer == null) continue;
                clearTimeout(state.timer);
                state.timer = null;
                deferredEntries.add(form);
            }
        } else {
            for (const form of deferredEntries) scheduleEntrySave(form);
            deferredEntries.clear();
        }
    }, {physical:false, local:true});
    const saveEntryAutomatically = async form => {
        const card=form.closest('[data-fuel-data-card]');
        if(!card?.isConnected || draftReviews.has(card)) return;
        const state=autoState(card);
        if(state.busy || card.dataset.fuelDataBusy==='true') { state.again=true; return; }
        feedbackFor(form).clearAll();
        const invalid = Array.from(form.elements).find(control => control.willValidate && !control.validity.valid);
        if (invalid) {
            feedbackFor(form).mark(invalid, invalid.validationMessage);
            status(card, "Autosave pending · complete the indicated APU source / input.", "error");
            return;
        }
        const fields=controls(form), snapshot=new Map(fields.map(c=>[c.name,c.value]));
        const body=new FormData(); body.set('expected',card.dataset.editBaseline);
        body.set('assignment_id',form.elements.assignment_id.value);
        const apuIntent=state.apu;
        for (const input of entryChanges(fields, c => baselines.get(c), apuIntent, form.elements.apu_running?.value)) {
            const isReading = input.matches("[data-fuel-reading], [data-apu-override-value]");
            const value = isReading ? fuelReading(input.value) : input.value;
            if (value === null) {
                feedbackFor(form).mark(input, "Use a nonnegative K-LB value with up to two decimal places (e.g. 6.25).");
                status(card, fieldLabel(input) + " · Correct the highlighted field. Draft retained.", "error");
                return;
            }
            if (isReading && document.activeElement === input && (value === "" || input.value.trim().endsWith("."))) {
                // A pause while replacing a reading must not commit a transient blank.
                status(card, "Finish editing " + fieldLabel(input) + " before autosave.");
                return;
            }
            body.set(input.name, value);
        }
        if(body.has('apu_override_enabled') || body.has('apu_override_allowance')) body.set('apu_override_present','1');
        if(Array.from(body.keys()).length===2) { status(card,hasDirty(form)?'Manual APU draft · press APPLY to use it.':'No changes to save.'); return; }
        state.busy=true;state.again=false;state.apu=false;
        card.dataset.fuelDataBusy='true';status(card,'Saving…');
        const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),30000);
        let currentCard=card, accepted=false, conflict=false;
        try {
            const response=await fetch(form.getAttribute('action'),{method:'POST',body,signal:abort.signal,
                cache:'no-store',credentials:'same-origin',headers:headers()});
            const payload=await response.json();
            const holder = document.createElement("div");
            holder.innerHTML = payload.html || "";
            const incoming = holder.querySelector("[data-fuel-data-card]");
            if (response.status !== 409 && (!response.ok || payload.ok !== true)) {
                const rejected = fields.find(input => input.name === payload.field && input.value === snapshot.get(input.name));
                if (rejected) feedbackFor(form).mark(rejected, payload.error);
                throw new Error(payload.error || "Autosave failed.");
            }
            if (response.status === 409 || !incoming || !sameVisit(currentState(card), currentState(incoming))) {
                conflict = true;
                const draft = captureDraft(card);
                draft.apu ||= apuIntent;
                currentCard = reconcileConflict(card, payload, draft);
                return;
            }
            const drafts = newerDrafts(fields, input => baselines.get(input), snapshot, body, false);
            const saved = payload.saved_edit_state || currentState(card);
            if (!draftFieldsUnchanged(drafts, saved, currentState(incoming))) {
                conflict = true;
                currentCard = reconcileConflict(card, payload, {origin: saved, values: drafts, apu: state.apu});
                return;
            }
            const active=document.activeElement, focus=card.contains(active)?{name:active.name,start:active.selectionStart,end:active.selectionEnd}:null;
            const scroll={x:window.scrollX,y:window.scrollY};
            const disclosures=Array.from(card.querySelectorAll('details')).map(d=>d.open);
            initialize(holder);
            card.replaceWith(incoming);currentCard=incoming;
            restoreDraft(incoming, new Map(drafts), state.apu);
            Array.from(incoming.querySelectorAll('details')).forEach((d,i)=>d.open=disclosures[i] || false);
            const next=focus && controls(incoming).find(c=>c.name===focus.name);
            if(next) {next.focus({preventScroll:true});if(focus.start!==null && next.setSelectionRange) next.setSelectionRange(focus.start,focus.end);}
            window.scrollTo(scroll.x,scroll.y);
            accepted = true;
            status(incoming, drafts.length ? "Newer draft remains unsaved." : "");
            document.dispatchEvent(new CustomEvent('neoscorpion:fuel-data-saved',{detail:payload}));
        } catch(error) {
            status(card,`Autosave failed · ${error.name==='AbortError'?'result unknown; check current readings before retrying':error.message}. Draft retained; edit to retry.`, "error");
        } finally {
            clearTimeout(timer);state.busy=false;card.dataset.fuelDataBusy='false';
            const nextState = autoState(currentCard);
            nextState.apu ||= state.apu || (!accepted && !conflict && apuIntent);
            if (!accepted) { clearTimeout(nextState.timer); nextState.timer = null; }
            const action = state.action;
            state.action = null;
            // Never retry a rejected/uncertain save or overwrite a concurrent
            // operator automatically. A new intentional edit can try again.
            if(accepted && (state.again || hasDirty(currentCard.querySelector('[data-fuel-autosave]'))))
                scheduleEntrySave(currentCard.querySelector('[data-fuel-autosave]'));
            if (action && !conflict && currentCard.isConnected) currentCard.querySelector(action)?.requestSubmit();
        }
    };
    ['input','change'].forEach(name=>document.addEventListener(name,event=>{
        const form=event.target.closest?.('[data-fuel-autosave]');
        if (form && event.target.matches("[data-inherited]")) event.target.dataset.freshReading = "1";
        if (form) fieldFeedback.get(form)?.clear(event.target);
        if(form && !event.target.matches('[data-apu-override-value]')) scheduleEntrySave(form);
    }));

    document.addEventListener("focusout", event => {
        if (!event.target.matches("[data-fuel-reading], [data-apu-override-value]")) return;
        const form = event.target.closest("[data-fuel-autosave]");
        const value = event.target.value.trim();
        if (form && event.target.value !== baselines.get(event.target) && (value === "" || value.endsWith(".")))
            scheduleEntrySave(form, 0);
    });

    document.addEventListener("click", async (event) => {
        const reviewAction = event.target.closest("[data-fuel-draft-apply], [data-fuel-draft-discard]");
        if (reviewAction) {
            const card = reviewAction.closest("[data-fuel-data-card]");
            const draft = draftReviews.get(card);
            const apply = reviewAction.matches("[data-fuel-draft-apply]");
            if (!draft || (apply && !draft.canApply)) return;
            draftReviews.delete(card);
            draft.disabled.forEach(input => { input.disabled = false; });
            reviewAction.closest("[data-fuel-draft-review]").hidden = true;
            if (apply) {
                restoreDraft(card, new Map(draft.values), draft.apu);
                const form = card.querySelector("[data-fuel-autosave]");
                scheduleEntrySave(form, 0);
                status(card, form ? "Reviewed draft ready to save." : "Reviewed draft restored. Save Fuel Entry to record it.");
            } else {
                if (!draft.hasCurrent) {
                    for (const input of entryControls(card)) input.value = baselines.get(input);
                }
                status(card, draft.hasCurrent ? "Draft discarded. Saved values shown." : "Draft discarded. Reload Fueler Assignments.");
                card.dispatchEvent(new Event("change", {bubbles: true}));
            }
            return;
        }
        const apu=event.target.closest('[data-apu-use-manual], [data-apu-use-recommended]');
        const auto=apu?.closest('[data-fuel-autosave]');
        if(auto) { autoState(auto.closest('[data-fuel-data-card]')).apu=true;scheduleEntrySave(auto,0); }
        const open = event.target.closest("[data-fuel-data-open]");
        if (open) {
            panelUrl = open.dataset.fuelDataOpen;
            panelRevision = null;
            generation += 1;
            refreshGate.reset();
            content.textContent = "Loading Fueler Data…";
            dialog.showModal();
            window.NeoScorpionFuelData.revisionChanged(-1, undefined, true);
            return;
        }
        if (event.target.closest("[data-fuel-data-close]")) {
            if (content.querySelector("[data-fuel-draft-review]:not([hidden])"))
                status(content, "Review or discard the retained draft before closing.");
            else dialog.close();
        }
        const cancel = event.target.closest("[data-apu-editor-cancel]");
        if (cancel) {
            const form = cancel.closest("form");
            controls(form).forEach(control => { control.value = baselines.get(control); });
            form.querySelector("details").open = false;
        }
        // APU buttons update hidden fields as part of the existing planner.
        if (event.target.closest("[data-fuel-data-card]")) refreshGate.resume().catch(() => {});
    });
    dialog?.addEventListener("cancel", event => {
        if (!content.querySelector("[data-fuel-draft-review]:not([hidden])")) return;
        event.preventDefault();
        status(content, "Review or discard the retained draft before closing.");
    });
    dialog?.addEventListener("close", () => {
        generation += 1;
        refreshGate.reset();
        content.innerHTML = "";
        document.dispatchEvent(new CustomEvent("neoscorpion:fuel-data-closed"));
    });
    ["input", "change"].forEach(name => document.addEventListener(name, () => {
        refreshGate.resume().catch(error => status(content, error.message, "error"));
    }));

    document.addEventListener("submit", async (event) => {
        const form = event.target;
        const card = form.closest("[data-fuel-data-card]");
        if (!card) return;
        if(form.closest('.scorpion-optional-verification')) {
            // This existing native action has its own operation/truck/gallons
            // contract and redirects after committing. It is not a fuel entry.
            if(hasDirty(card)) {event.preventDefault();status(card,'Finish autosaving fuel entry first, or SKIP this optional check.');}
            return;
        }
        if (form.matches("[data-source-verification-form]")) return; // Explicit Dispatcher verification, not a Fueler data save.
        event.preventDefault();
        if (form.matches('[data-direct-entry-form]')) {
            if (card.dataset.fuelDataBusy === 'true') return;
            if (!form.reportValidity()) return;
            // Keep the complete signed request for idempotent, intentional retry.
            // Neither a 409 nor a network failure replaces the entered draft.
            const body=new FormData(form), enabled=Array.from(form.elements).filter(c=>!c.disabled);
            const requestGeneration=generation,requestPanel=panelUrl;
            const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),30000);
            card.dataset.fuelDataBusy='true';enabled.forEach(c=>c.disabled=true);
            status(card,'Saving direct-entry completion…');
            try {
                const response=await fetch(form.action,{method:'POST',body,signal:abort.signal,
                    cache:'no-store',credentials:'same-origin',headers:headers()});
                const payload=directReceipt(response,await response.json().catch(()=>({ok:false,
                    error:'Unable to read completion response. Draft retained; retry the unchanged entry to recover its receipt.'})));
                if(dialog?.open && content.contains(card) && generation===requestGeneration && panelUrl===requestPanel) {
                    generation+=1;
                    renderPanel(payload,'COMPLETE · Dispatcher direct entry recorded', "success");
                    refreshGate.reset();
                }
                document.dispatchEvent(new CustomEvent('neoscorpion:fuel-data-saved',{detail:payload}));
            } catch(error) {
                status(card,error.name==='AbortError'
                    ? 'Response timed out. Draft retained; retry this unchanged entry to check its completion receipt.'
                    : (error.message || 'Completion failed. Draft retained.'), "error");
            } finally {
                clearTimeout(timer);card.dataset.fuelDataBusy='false';enabled.forEach(c=>c.disabled=false);
            }
            return;
        }
        if(form.matches('[data-fuel-autosave]')) { scheduleEntrySave(form,0);return; }
        if (card.dataset.fuelDataBusy === "true") {
            const state=autoState(card);
            const action = form.matches(".neoscorpion-fueler-off-form") ? ".neoscorpion-fueler-off-form"
                : form.matches("[data-truck-on-form]") ? "[data-truck-on-form]" : null;
            if (state.busy && action) {
                state.action = action;
                status(card, "Saving current entry · physical action queued.");
            } else {
                status(card, "Wait for the current save before continuing.");
            }
            return;
        }
        if (form.matches("[data-lease-selection]") && hasDirty(card)) {
            status(card, "Finish the current entry before switching modes.", "error");
            return;
        }
        if (form.matches("[data-new-visit-form], [data-fueler-submit-form]") && hasDirty(card)) {
            status(card, form.matches("[data-fueler-submit-form]") ? "Wait for autosave, or resolve its error / APPLY the manual APU draft before COMPLETE ASSIGNMENT." : "Finish autosaving the existing fuel entry before starting another visit.", "error");
            return;
        }
        const physicalAction = form.matches(".neoscorpion-fueler-off-form, [data-truck-on-form]");
        const reviewed = draftReviews.get(card);
        if (reviewed && (!physicalAction || !reviewed.hasCurrent)) {
            status(card, "Review the retained draft and current visit before continuing.");
            return;
        }
        const draft = reviewed || captureDraft(card);
        const restoreUnsaved = incoming => {
            if (!physicalAction || !draft.values.length || !incoming) return;
            const latest = currentState(incoming);
            if (!reviewed && sameVisit(draft.origin, latest)
                && draftFieldsUnchanged(draft.values, draft.origin, latest)) {
                restoreDraft(incoming, new Map(draft.values), draft.apu);
            } else {
                showDraft(incoming, draft, true);
            }
        };
        const apuEditor = card.querySelector("[data-apu-editor-form]");
        if (form.matches("[data-fuel-planning-form]") && apuEditor && hasDirty(apuEditor)) {
            status(card, "Save or cancel the APU edit first.");
            return;
        }
        if (form.matches("[data-apu-editor-form]")) {
            if (hasDirty(card.querySelector("[data-fuel-planning-form]"))) {
                status(card, "Save Fuel Entry before editing APU.");
                return;
            }
            form.elements.apu_override_enabled.value = event.submitter?.matches("[data-apu-reset]") ? "0" : "1";
            if (form.elements.apu_override_enabled.value === "0") form.elements.apu_override_allowance.value = "";
        }
        if (form.matches("[data-fueler-submit-form]") && hasDirty(card.querySelector("[data-fuel-planning-form]"))) {
            status(card, "Save Fuel Entry before COMPLETE ASSIGNMENT.");
            return;
        }
        const body = new FormData();
        body.set("expected", card.dataset.editBaseline);
        if (form.matches("[data-lease-selection]")) body.set("manual_lease", form.elements.manual_lease.value);
        if (form.matches(".neoscorpion-fueler-off-form") && draft.values.length) body.set("completion_deferred", "1");
        controls(form).forEach(control => {
            if ((control.value !== baselines.get(control) || control.dataset.freshReading)) body.set(control.name, control.value);
        });
        if (form.matches("[data-truck-on-form]")) {
            ["expected_cycle", "expected_tail", "expected_truck_id", "expected_work_ref"].forEach(name => {
                body.set(name, form.elements[name].value);
            });
            if (form.elements.resume_off_at) body.set('resume_off_at',form.elements.resume_off_at.value);
        }
        if (form.matches('[data-new-visit-form]') && form.elements.separate_visit_confirmed?.checked) body.set('separate_visit_confirmed','1');
        if (body.has("apu_override_enabled") || body.has("apu_override_allowance")) body.set("apu_override_present", "1");
        card.dataset.fuelDataBusy = "true";
        const enabled = Array.from(card.querySelectorAll("input, select, textarea, button")).filter(control => !control.disabled);
        enabled.forEach(control => { control.disabled = true; });
        status(card, "Saving…");
        try {
            const response = await fetch(form.getAttribute("action"), {
                method: "POST", body, cache: "no-store", credentials: "same-origin", headers: headers(),
            });
            const payload = await response.json().catch(() => ({ok: false, error: "Unable to load Fueler Data. Reload and try again."}));
            if (response.status === 409) {
                enabled.forEach(control => { control.disabled = false; });
                reconcileConflict(card, payload, draft);
                clearTimeout(autoState(card).timer);
                autoState(card).timer = null;
                deferredEntries.delete(form);
                autoState(card).again = false;
                return;
            }
            if (response.ok && physicalAction && !payload.html && draft.values.length) {
                enabled.forEach(control => { control.disabled = false; });
                showDraft(card, draft, false);
                status(card, "Physical action recorded. Copy your retained draft before reloading.", "success");
                return;
            }
            if (response.ok && form.matches("[data-fueler-submit-form]") && !payload.submission_receipt) {
                throw new Error("Submission not confirmed. Review this visit and try again; do not assume it was submitted.");
            }
            acceptSaveResponse(response, payload, (state, message) => {
                if (response.ok && form.matches("[data-fueler-submit-form]")) message = state.next_visit_activated
                    ? "PREVIOUS TRUCK SUBMITTED · NEXT TRUCK ACTIVATED · FRESH ON REQUIRED"
                    : "SUBMITTED · READY FOR DISPATCHER COMPLETE";
                if (response.ok && physicalAction) message = `${form.matches(".neoscorpion-fueler-off-form") ? "TRUCK OFF" : "TRUCK ON"} recorded${draft.values.length ? " · Unsaved Fuel Entry kept" : ""}`;
                if (dialog?.open && content.contains(card)) {
                    generation += 1; // Discard any older GET still in flight.
                    renderPanel(state, message, "success");
                    if (response.ok) restoreUnsaved(content.querySelector("[data-fuel-data-card]"));
                    refreshGate.reset();
                } else if (card.isConnected) {
                    const holder = document.createElement("div");
                    holder.innerHTML = state.html || "";
                    initialize(holder);
                    status(holder, message, "success");
                    if (!state.html) holder.textContent = "Assignment is no longer active.";
                    const incoming = holder.querySelector("[data-fuel-data-card]");
                    card.replaceWith(...holder.childNodes);
                    if (response.ok) restoreUnsaved(incoming);
                }
                document.dispatchEvent(new CustomEvent("neoscorpion:fuel-data-saved", {detail: state}));
            });
        } catch (error) { status(card, error.message || "Save failed.", "error"); }
        finally {
            card.dataset.fuelDataBusy = "false";
            const heldControls = draftReviews.get(card)?.disabled || [];
            enabled.filter(control => !heldControls.includes(control)).forEach(control => { control.disabled = false; });
            if(autoState(card).again && card.isConnected) scheduleEntrySave(card.querySelector('[data-fuel-autosave]'));
        }
    });
})();
