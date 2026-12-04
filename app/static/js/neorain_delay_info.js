/* Shared Delay Info entry: MotherBrain authorization remains server-side. */
(() => {
    'use strict';
    const init = () => {
        const root = document.querySelector('[data-neorain-inbound-live], [data-neorain-outbound-live]');
        if (!root || root.dataset.neorainDelayEntryReady) return;
        root.dataset.neorainDelayEntryReady = 'true';
        const selector = '.neorain-delay-line-form, .neorain-delay-delete-form';
        const lineSelector = '.neorain-delay-line-form';
        const fields = ['minutes', 'code', 'notes'];
        const feedback = window.NeoFormFeedback;
        const editors = new WeakMap();
        const fieldFeedback = form => {
            if (!editors.has(form)) editors.set(form, feedback.attach(form));
            return editors.get(form);
        };
        const busy = new Set();
        const value = (form, name) => form.elements.namedItem(name)?.value || '';
        const editorCopies = missionId => {
            if (!/^\d+$/.test(missionId)) return [];
            return Array.from(root.querySelectorAll(
                `#delay-info-${missionId} [data-neorain-delay-editor], #mobile-flight-${missionId} [data-neorain-delay-editor]`));
        };
        const matchingForms = (form, scopes) => scopes.flatMap(scope =>
            Array.from(scope.querySelectorAll(lineSelector)).filter(candidate =>
                value(candidate, 'delay_id') === value(form, 'delay_id') &&
                value(candidate, 'expected_version') === value(form, 'expected_version')));
        const message = (scope, text, state) => {
            let output = scope.querySelector(':scope > [data-neorain-delay-feedback]');
            if (!text) {
                output?.remove();
                return;
            }
            if (!output) {
                output = document.createElement('output');
                output.className = 'form-feedback neorain-delay-feedback';
                output.dataset.neorainDelayFeedback = '';
                scope.append(output);
            }
            feedback.status(output, text, state);
        };
        root.addEventListener('input', event => {
            const form = event.target.closest(selector);
            if (!form) return;
            form.dataset.neorainDelayDirty = 'true';
            // Keep a single draft across the desktop and mobile forms for the
            // same record version. A stale form must still surface a conflict.
            const name = event.target.name;
            if (!fields.includes(name)) return;
            fieldFeedback(form).clear(event.target);
            for (const copy of matchingForms(form, editorCopies(value(form, 'mission_id')))) {
                if (copy === form) continue;
                copy.elements.namedItem(name).value = event.target.value;
                fieldFeedback(copy).clear(copy.elements.namedItem(name));
                copy.dataset.neorainDelayDirty = 'true';
            }
        });
        root.addEventListener('submit', async event => {
            const form = event.target.closest(selector);
            if (!form || !root.contains(form)) return;
            event.preventDefault();
            const missionId = value(form, 'mission_id');
            if (busy.has(missionId) || !form.reportValidity()) return;
            const scope = form.parentElement.closest('[data-neorain-delay-editor]');
            if (!scope) return;
            const scopes = editorCopies(missionId);
            if (!scopes.includes(scope)) scopes.push(scope);
            const copies = matchingForms(form, scopes);
            const data = new FormData(form);
            const action = value(form, 'action');
            const entry = form.closest('.neorain-delay-existing-row');
            const containers = new Set([entry || form, ...copies.map(copy => copy.closest('.neorain-delay-existing-row') || copy)]);
            const controls = Array.from(containers).flatMap(container =>
                Array.from(container.querySelectorAll('input:not([type="hidden"]), textarea, button')));
            const disabled = controls.map(control => control.disabled);
            fieldFeedback(form).clearAll();
            for (const target of scopes) message(target, '');
            busy.add(missionId);
            form.dataset.neorainDelaySaving = 'true';
            form.dataset.neorainDelayDirty = 'true';
            controls.forEach(control => { control.disabled = true; });
            message(form, 'SAVING…', 'pending');
            const controller = new AbortController();
            const timeout = window.setTimeout(() => controller.abort(), 20000);
            let invalidControl;
            try {
                // The hidden input named "action" shadows HTMLFormElement.action.
                const response = await fetch(form.getAttribute('action'), {
                    method: 'POST', body: data, credentials: 'same-origin',
                    headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'},
                    signal: controller.signal,
                });
                const result = await response.json().catch(() => null);
                if (!response.ok || !result?.ok) {
                    const error = new Error(result?.error || 'Save was not confirmed. Check your session and current delays before retrying. Your entry is kept.');
                    error.field = result?.field;
                    throw error;
                }
                // Reconcile only the affected entry, never another unsaved delay.
                for (const target of scopes) {
                    const old = Array.from(target.querySelectorAll('.neorain-delay-existing-row'))
                        .find(row => row.querySelector('[name="delay_id"]')?.value === String(result.delay_id));
                    const oldForm = old?.querySelector(lineSelector);
                    if (oldForm?.dataset.neorainDelayDirty === 'true' && old !== entry && !copies.includes(oldForm)) continue;
                    if (action === 'delete') {
                        old?.remove();
                    } else {
                        const template = document.createElement('template');
                        template.innerHTML = target.closest('[data-neorain-mobile-delay]') ? result.mobile_html : result.html;
                        if (old) old.replaceWith(template.content);
                        else target.querySelector('.neorain-delay-existing-list').append(template.content);
                    }
                }
                for (const panel of root.querySelectorAll(`#delay-info-${missionId}, #mobile-flight-detail-${missionId}`)) {
                    const mobile = panel.matches('[data-neorain-mobile-inline-detail]');
                    const id = (mobile ? 'mobile-saved-delay-' : 'saved-delay-') + missionId;
                    let summary = root.querySelector('#' + id);
                    if (!summary && action !== 'delete') {
                        summary = document.createElement(mobile ? 'div' : 'tr');
                        summary.id = id;
                        summary.className = 'rain-saved-delays';
                        if (!mobile) summary.insertCell().colSpan = panel.cells[0].colSpan;
                        panel.before(summary);
                    }
                    if (!summary) continue;
                    const container = mobile ? summary : summary.cells[0];
                    const prior = Array.from(container.children).find(el => el.dataset.delayEntry === String(result.delay_id));
                    if (action === 'delete') prior?.remove();
                    else if (prior) prior.outerHTML = result.saved_text_html;
                    else container.insertAdjacentHTML('beforeend', result.saved_text_html);
                    if (!container.childElementCount) summary.remove();
                }
                if (action === 'add') {
                    for (const copy of new Set([form, ...copies])) {
                        for (const name of fields) copy.elements.namedItem(name).value = '';
                        copy.removeAttribute('data-neorain-delay-dirty');
                    }
                }
                form.removeAttribute('data-neorain-delay-dirty');
                for (const toggle of root.querySelectorAll(`[aria-controls="delay-info-${missionId}"]`)) {
                    toggle.textContent = `Delay ${result.count}`;
                }
                const mobile = root.querySelector(`#mobile-flight-${missionId} [data-neorain-mobile-delay] > summary`);
                if (mobile) mobile.textContent = `DELAY INFO (${result.count})`;
                message(form, '');
                for (const target of scopes) message(target, 'DELAY INFO SAVED.', 'success');
            } catch (error) {
                // No automatic retry: a lost response can follow a committed ADD.
                const detail = error.name === 'AbortError'
                    ? 'Save timed out. Your entry is kept. Check current delays in a new tab before retrying.'
                    : (error.message || 'Unable to save. Your entry is kept.');
                if (fields.includes(error.field)) invalidControl = form.elements.namedItem(error.field);
                if (invalidControl) {
                    message(form, '');
                    fieldFeedback(form).mark(invalidControl, detail);
                } else {
                    message(form, detail, 'error');
                }
            } finally {
                window.clearTimeout(timeout);
                busy.delete(missionId);
                form.removeAttribute('data-neorain-delay-saving');
                controls.forEach((control, index) => { control.disabled = disabled[index]; });
                if (invalidControl) feedback.focus(invalidControl);
            }
        });
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, {once:true});
    else init();
})();
