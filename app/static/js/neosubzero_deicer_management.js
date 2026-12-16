(() => {
    const root = document.querySelector('[data-deicer-management]');
    const refresh = JSON.parse(root.dataset.refresh);
    const roster = root.querySelector('[data-attendance-roster]');
    const panel = root.querySelector('[data-deicer-panel]');
    const search = root.querySelector('[data-callout-search]');
    const clear = root.querySelector('[data-callout-clear]');
    const normalizeName = value => value.trim().toLowerCase().replace(/\s+/g, ' ');
    const filterCallouts = () => {
        if (!search) return;
        const query = normalizeName(search.value);
        clear.hidden = !search.value;
        panel.querySelectorAll('[data-callout-list]').forEach(list => {
            let matches = 0;
            list.querySelectorAll('[data-callout-name]').forEach(row => {
                row.hidden = !normalizeName(row.dataset.calloutName).includes(query);
                if (!row.hidden) matches++;
            });
            list.querySelector('[data-callout-no-results]').hidden = !query || matches > 0
                || !list.querySelector('[data-callout-name]');
        });
    };
    search?.addEventListener('input', filterCallouts);
    clear?.addEventListener('click', () => {
        search.value = '';
        filterCallouts();
        search.focus();
    });
    filterCallouts();

    let revision = '';
    if (!window.NeoLiveUpdates || refresh.live_screen_refresh_interval_ms < 1000) return;

    const controller = window.NeoLiveUpdates.create({
        root,
        intervalMs: refresh.live_screen_refresh_interval_ms,
        continuousWhileVisible: true,
        poll: async cycle => {
            const mutation = roster?.dataset.attendanceMutation;
            const url = new URL(root.dataset.stateUrl, window.location.href);
            if (revision) url.searchParams.set('revision', revision);
            const response = await (window.NeoLiveRevision?.fetch || fetch)(url, {
                signal: cycle.signal, cache: 'no-store', credentials: 'same-origin',
            });
            if (!response.ok) throw new Error('Unable to refresh Deicer Management.');
            const data = await response.json();
            if (!cycle.current()) return;
            if (String(data.operation_id ?? '') !== root.dataset.operationId) {
                root.querySelector('[data-deicer-sort-change]').hidden = false;
                panel.inert = true;
                controller.setEnabled(false);
                return;
            }
            controller.setServerStatus(data.refresh);
            if (roster && mutation === roster.dataset.attendanceMutation) {
                roster.dispatchEvent(new CustomEvent('attendance:refresh', {detail: data.rows}));
            } else if (!roster && typeof data.html === 'string'
                       && !panel.contains(document.activeElement)) {
                panel.innerHTML = data.html;
                filterCallouts();
                revision = data.revision;
            }
        },
    });
    controller.setServerStatus(refresh);
})();
