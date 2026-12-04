(() => {
    'use strict';
    const root = document.querySelector('[data-fuel-dispatch-live]');
    if (!root) return;
    root.addEventListener('click', event => {
        const clear = event.target.closest('[data-tail-note-clear]');
        if (!clear) return;
        const form = clear.closest('form');
        form.elements.notes.value = '';
        form.requestSubmit();
    });
    root.addEventListener('submit', async event => {
        const form = event.target.closest('[data-tail-note-form]');
        if (!form) return;
        event.preventDefault();
        if (form.dataset.saving === 'true') return;
        const input = form.elements.notes;
        const draft = input.value;
        const status = form.querySelector('[data-tail-note-status]');
        const feedback = window.NeoFormFeedback;
        form.dataset.saving = 'true';
        form.querySelectorAll('button').forEach(button => { button.disabled = true; });
        status.classList.add('form-feedback');
        feedback.status(status, 'SAVING…');
        try {
            const response = await fetch(form.action, {method: 'POST', body: new FormData(form),
                credentials: 'same-origin', headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}});
            const payload = await response.json().catch(() => ({}));
            if (!response.ok || payload.ok !== true) throw new Error(payload.error || 'Unable to save Tail Notes.');
            root.querySelectorAll('[data-tail-note-indicator]').forEach(indicator => {
                if (indicator.dataset.tailNoteTail === payload.note.tail) indicator.hidden = !payload.note.notes.trim();
            });
            root.querySelectorAll('[data-tail-note-form]').forEach(other => {
                if (other.elements.tail_number.value !== payload.note.tail) return;
                const field = other.elements.notes;
                // Other mission cards for this aircraft share the note, but keep any independent draft.
                if (other !== form && field.value !== field.defaultValue) return;
                if (other !== form || field.value === draft) field.value = payload.note.notes;
                field.defaultValue = payload.note.notes;
                other.elements.expected_version.value = String(payload.note.version);
                const label = other.closest('[data-tail-notes]').querySelector('[data-tail-note-editor]');
                label.hidden = false;
                label.textContent = `${payload.note.editor} · ${payload.note.updated_at}`;
                const preview = other.closest('details[data-console-section="tail-notes"]')?.querySelector('[data-tail-note-preview]');
                if (preview) { preview.textContent = payload.note.notes; preview.hidden = !payload.note.notes; }
            });
            feedback.status(status, input.value === input.defaultValue ? 'SAVED' : 'SAVED · new draft unsaved', 'success');
        } catch (error) {
            feedback.status(status, error.message || 'Unable to save Tail Notes.', 'error');
        } finally {
            form.dataset.saving = 'false';
            form.querySelectorAll('button').forEach(button => { button.disabled = false; });
            input.dispatchEvent(new Event('change', {bubbles: true}));
        }
    });
})();
