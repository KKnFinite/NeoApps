(() => {
    'use strict';
    const roster = document.querySelector('[data-attendance-roster]');
    if (!roster) return;

    const search = roster.querySelector('[data-attendance-search]');
    const clear = roster.querySelector('[data-attendance-clear]');
    const matches = roster.querySelector('[data-attendance-matches]');
    const empty = roster.querySelector('[data-attendance-empty]');
    const allHere = roster.querySelector('[data-attendance-all]');
    const bulkResult = roster.querySelector('[data-attendance-bulk-result]');
    const scope = new URLSearchParams(Array.from(roster.querySelectorAll(':scope > input[type="hidden"]'),
        input => [input.name, input.value]));
    const counts = document.querySelectorAll('[data-attendance-count]');
    const scopeCounts = document.querySelectorAll('[data-attendance-scope-here]');
    const assigned = document.querySelector('[data-attendance-assigned]');
    const areaButtons = document.querySelectorAll('[data-attendance-area]');
    const rows = new Map();
    let selectedArea = '';
    let bulkBusy = false;
    let scopeCountRevision = '';

    for (const element of roster.querySelectorAll('[data-attendance-person]')) {
        const id = element.dataset.attendancePerson;
        const status = element.querySelector('select');
        const note = element.querySelector('input[name^="note_"]');
        const original = element.querySelector('input[name^="original_"]');
        rows.set(id, {
            id, element, status, note, original, area: element.dataset.attendanceWorkArea,
            editable: Boolean(status && !status.disabled),
            saved: {status: element.dataset.attendanceStatus, note: note?.value || '', original: original.value},
            searchText: `${element.dataset.attendanceName} ${element.dataset.attendanceEmployeeId}`.toLowerCase(),
            output: element.querySelector('[data-attendance-state]'),
            retry: element.querySelector('[data-attendance-retry]'),
            timer: null, request: null, blocked: false,
        });
    }

    const inArea = (row, area) => !area || row.area === area;

    function filterRows() {
        const tokens = search.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
        let count = 0;
        for (const row of rows.values()) {
            const visible = inArea(row, selectedArea) && tokens.every(token => row.searchText.includes(token));
            row.element.hidden = !visible;
            if (visible) count++;
        }
        clear.hidden = !search.value;
        matches.textContent = `${count} ${count === 1 ? 'match' : 'matches'}`;
        empty.hidden = count !== 0;
        empty.cells[0].textContent = tokens.length
            ? 'No employees match this search in the selected scope.'
            : 'No assigned employees match this attendance scope.';
    }

    function updateCounts() {
        const totals = new Map();
        let total = 0;
        for (const row of rows.values()) {
            if (!inArea(row, selectedArea)) continue;
            const status = row.saved.status;
            totals.set(status, (totals.get(status) || 0) + 1);
            total++;
        }
        if (assigned) assigned.textContent = total;
        for (const count of counts) count.textContent = totals.get(count.dataset.attendanceCount) || 0;
    }

    function updateScopeCounts(snapshot) {
        if (!snapshot || snapshot.revision <= scopeCountRevision) return;
        scopeCountRevision = snapshot.revision;
        for (const count of scopeCounts) {
            count.textContent = snapshot.counts[count.dataset.attendanceScopeHere] ?? '—';
        }
    }

    function state(row, kind, message) {
        row.output.dataset.state = kind;
        window.NeoFormFeedback.status(row.output, message, kind === 'error' ? 'error' : '');
        row.retry.hidden = kind !== 'error';
    }

    const draft = row => ({status: row.status?.value ?? row.saved.status, note: row.note?.value.trim() || ''});
    const differs = (a, b) => a.status !== b.status || a.note !== b.note;

    function reconcile(row, authoritative, compared) {
        const current = draft(row);
        if (row.status && current.status === compared.status && current.status !== authoritative.status) {
            row.status.value = authoritative.status;
        }
        if (row.note && current.note === compared.note && current.note !== authoritative.note) {
            row.note.value = authoritative.note;
        }
        row.saved = {...authoritative, note: row.note ? authoritative.note || '' : ''};
        row.element.dataset.attendanceStatus = authoritative.status;
        row.original.value = authoritative.original;
    }

    async function post(body) {
        const response = await fetch(roster.dataset.saveUrl, {
            method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json'}, body,
        });
        const result = await response.json().catch(() => null);
        if (!response.ok || !Array.isArray(result?.rows)) {
            throw Object.assign(new Error(result?.error || 'Unable to save attendance. Check your connection or sign-in.'),
                {current: response.status === 409 ? result?.row : null, scopeHere: result?.scope_here});
        }
        return result;
    }

    function saveRow(row) {
        if (bulkBusy || row.request || row.blocked || row.timer) return;
        const sent = draft(row);
        if (!differs(sent, row.saved)) {
            if (row.output.dataset.state === 'saving') state(row, 'saved', '');
            return;
        }
        state(row, 'saving', 'Saving…');
        const body = new URLSearchParams(scope);
        body.set(`status_${row.id}`, sent.status);
        if (row.note) body.set(`note_${row.id}`, sent.note);
        body.set(`original_${row.id}`, row.saved.original);
        roster.dataset.attendanceMutation = String(Number(roster.dataset.attendanceMutation || 0) + 1);
        row.request = post(body).then(({rows: [authoritative], scope_here: scopeHere}) => {
            reconcile(row, authoritative, sent);
            updateCounts();
            updateScopeCounts(scopeHere);
            state(row, 'saved', '');
        }).catch(error => {
            row.blocked = true;
            if (error.current) {
                reconcile(row, error.current, row.saved);
                updateCounts();
                updateScopeCounts(error.scopeHere);
                const currentStatus = Array.from(row.status.options).find(option => option.value === error.current.status);
                state(row, 'error', `Error: Changed by another supervisor. Current: ${currentStatus?.text || error.current.status}${row.note && error.current.note ? ` · ${error.current.note}` : ''}. Retry to apply your edit.`);
            } else {
                state(row, 'error', `Error: ${error.message}`);
            }
        }).finally(() => {
            roster.dataset.attendanceMutation = String(Number(roster.dataset.attendanceMutation || 0) + 1);
            row.request = null;
            if (differs(draft(row), row.saved)) saveRow(row);
        });
    }

    function queue(row, delay = 0) {
        window.NeoPageActions.cancel(row.timer);
        row.timer = null;
        if (row.blocked) return;
        if (differs(draft(row), row.saved)) state(row, 'saving', 'Saving…');
        if (delay) {
            row.timer = window.NeoPageActions.later(() => {
                row.timer = null;
                saveRow(row);
            }, delay);
        } else {
            saveRow(row);
        }
    }

    for (const row of rows.values()) {
        if (!row.editable) continue;
        row.status.addEventListener('change', () => queue(row));
        row.note?.addEventListener('input', () => queue(row, 500));
        row.note?.addEventListener('blur', () => queue(row));
        row.retry.addEventListener('click', () => {
            row.blocked = false;
            state(row, 'saving', 'Saving…');
            queue(row);
        });
    }

    search.addEventListener('input', filterRows);
    for (const button of areaButtons) {
        button.addEventListener('click', () => {
            selectedArea = button.dataset.attendanceArea;
            for (const item of areaButtons) item.setAttribute('aria-pressed', String(item === button));
            filterRows();
            updateCounts();
        });
    }
    clear.addEventListener('click', () => {
        search.value = '';
        filterRows();
        search.focus();
    });
    // The server already rendered the unfiltered roster and count.
    if (search.value) filterRows();

    roster.addEventListener('attendance:refresh', event => {
        for (const authoritative of event.detail) {
            const row = rows.get(String(authoritative.person_id));
            if (row && !row.request && !row.blocked && !differs(draft(row), row.saved)) {
                reconcile(row, authoritative, row.saved);
            }
        }
        updateCounts();
    });

    allHere?.addEventListener('click', async () => {
        if (bulkBusy) return;
        const bulkArea = selectedArea;
        bulkBusy = true;
        allHere.disabled = true;
        bulkResult.hidden = false;
        bulkResult.textContent = 'Saving…';
        try {
            await Promise.all(Array.from(rows.values(), row => row.request));
            // Search only controls visibility. The area at click time scopes both the candidates and POST.
            const candidates = Array.from(rows.values()).filter(row => inArea(row, bulkArea) && row.editable && !row.saved.status);
            if (!candidates.length) {
                bulkResult.textContent = 'No unmarked employees in this scope.';
                return;
            }
            const body = new URLSearchParams(scope);
            if (bulkArea) body.set('work_area_ids', bulkArea);
            body.set('bulk_status', 'here');
            for (const row of candidates) {
                body.set(`status_${row.id}`, '');
                body.set(`original_${row.id}`, row.saved.original);
            }
            const result = await post(body);
            for (const authoritative of result.rows) {
                const row = rows.get(String(authoritative.person_id));
                reconcile(row, authoritative, row.saved);
            }
            updateCounts();
            updateScopeCounts(result.scope_here);
            bulkResult.textContent = `${result.saved} marked Here.`;
        } catch (error) {
            bulkResult.textContent = `Error: ${error.message}`;
        } finally {
            allHere.disabled = false;
            bulkBusy = false;
            for (const row of rows.values()) if (row.editable) saveRow(row);
        }
    });
})();
