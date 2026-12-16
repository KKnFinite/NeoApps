(function (global) {
    'use strict';
    function create(root, config) {
        const form = root.querySelector('[data-lineup-autosave-url]');
        const selects = Array.from(root.querySelectorAll('[data-lineup-destination-select]'));
        const order = global.NeoErmacLiveIntegrity.createOrder();
        let appliedRevision = root.dataset.lineupRevision || '', observedRevision = appliedRevision;
        let times = config.pullTimes || {};
        let choices = config.choices || [];
        let commonVersion = config.commonVersion || '';
        const empty = {pure: '--', mix: '--'};
        const work = new WeakMap();
        const message = (select, text, state = '') => {
            const slot = select.closest('[data-lineup-assignment-slot]');
            const el = slot?.querySelector('[data-lineup-slot-feedback]');
            global.NeoFormFeedback.status(el, text, state);
            if (state === 'error') select.setAttribute('aria-invalid', 'true');
            else select.removeAttribute('aria-invalid');
        };
        const paintTimes = (select) => select.closest('[data-lineup-assignment-slot]')
            ?.querySelectorAll('[data-pull-time-key]').forEach(el => {
                el.textContent = (times[select.value] || empty)[el.dataset.pullTimeKey] || '--';
            });
        const originalInput = select => form.elements.namedItem(`original_${select.name}`);
        const protectedSelect = select => select.dataset.lineupSaving === 'true'
            || select.dataset.localDirty === 'true' || document.activeElement === select;
        const reconcile = state => {
            let complete = true;
            times = state.pull_times || times;
            choices = state.destination_choices || choices;
            for (const select of selects) {
                const slot = state.slots?.[select.name];
                if (!slot) continue;
                if (protectedSelect(select)) { complete = false; continue; }
                const placeholder = select.options[0].textContent;
                const labels = new Map(choices.map(choice => [choice.value, choice.label]));
                const values = ['', ...labels.keys()];
                // Preserve a persisted value even if its master was retired.
                if (slot.destination && !labels.has(slot.destination)) values.push(slot.destination);
                const current = Array.from(select.options, option => option.value);
                const label = v => labels.get(v) || (v.startsWith('legacy:') ? 'SELECT FLIGHT — ' + v.slice(7) : v ? 'UNAVAILABLE FLIGHT #' + v : placeholder);
                if (JSON.stringify(current) !== JSON.stringify(values)
                    || Array.from(select.options, option => option.textContent).some((text, i) => text !== label(values[i] || ''))) {
                    select.replaceChildren(...values.map(v => new Option(label(v), v)));
                }
                select.value = slot.destination;
                select.dataset.lastSavedValue = slot.destination;
                originalInput(select).value = slot.original;
                paintTimes(select);
            }
            const emptyNote = root.querySelector('[data-lineup-empty-choices]');
            if (emptyNote) emptyNote.hidden = Boolean(choices.length);
            return complete;
        };
        const drain = async select => {
            const state = work.get(select);
            if (state.saving || state.desired === null) return;
            const destination = state.desired;
            state.desired = null;
            state.saving = true;
            select.dataset.lineupSaving = 'true';
            const ticket = order.beginSave();
            appliedRevision = ''; // A successful slot ACK is not a board snapshot.
            const body = new FormData();
            body.set('field', select.name); body.set('destination', destination);
            body.set('original', originalInput(select).value);
            message(select, 'SAVING');
            let success = false;
            try {
                const response = await fetch(form.dataset.lineupAutosaveUrl, {
                    method: 'POST', body, credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'},
                });
                const payload = await response.json();
                if (!response.ok || !payload.ok) throw new Error(payload.error || 'Flight save failed.');
                // One in-flight request per slot. Other slots remain independent.
                originalInput(select).value = payload.original;
                select.dataset.lastSavedValue = payload.destination;
                times[payload.destination] = payload.pull_times || empty;
                commonVersion = ''; // Local ACK updates only one entry in the common snapshot.
                if (state.desired === null && select.value === destination) {
                    select.value = payload.destination;
                    delete select.dataset.localDirty;
                    paintTimes(select);
                }
                success = true;
                message(select, '');
            } catch (error) {
                // Retain the unsaved choice; never replay a conflict or roll it
                // back with an older response. The normal error remains visible.
                state.desired = null;
                message(select, error.message, 'error');
            } finally {
                state.saving = false;
                delete select.dataset.lineupSaving;
                order.endSave(ticket);
            }
            if (success && state.desired !== null) await drain(select);
        };
        for (const select of selects) {
            work.set(select, {saving: false, desired: null});
            select.dataset.lastSavedValue = select.value;
            select.addEventListener('change', () => {
                if (select.disabled) return;
                select.dataset.localDirty = 'true';
                work.get(select).desired = select.value;
                paintTimes(select);
                void drain(select);
            });
        }
        form.querySelector('select[aria-invalid="true"]')?.focus();
        const poll = async cycle => {
            const ticket = order.beginPoll();
            const url = new URL(root.dataset.stateUrl, global.location.origin);
            if (config.refresh.snapshot_operation_id) url.searchParams.set("snapshot_operation", config.refresh.snapshot_operation_id);
            url.searchParams.set('revision', appliedRevision);
            if (commonVersion) url.searchParams.set('common', commonVersion);
            const response = await (window.NeoLiveRevision?.fetch || fetch)(url, {signal: cycle?.signal, cache: 'no-store', credentials: 'same-origin'});
            const payload = await response.json();
            if (cycle && !cycle.current()) return;
            if (!response.ok || !payload.ok) throw new Error('Building Lineup refresh failed.');
            if (order.latestPoll(ticket)) controller.setServerStatus(payload.refresh);
            if (!order.accepts(ticket)) return;
            observedRevision = payload.revision || observedRevision;
            if (payload.changed && payload.state) {
                if (reconcile(payload.state)) appliedRevision = observedRevision;
                commonVersion = payload.common_version || '';
            }
        };
        const controller = global.NeoLiveUpdates.create({root,intervalMs: config.refresh.live_screen_refresh_interval_ms, poll, continuousWhileVisible: true});
        controller.setServerStatus(config.refresh);
        return {poll, reconcile, get appliedRevision() { return appliedRevision; }, get observedRevision() { return observedRevision; }};
    }
    if (typeof module !== 'undefined' && module.exports) module.exports = {create};
    else global.NeoErmacLineupLive = {create};
})(typeof window === 'undefined' ? globalThis : window);
