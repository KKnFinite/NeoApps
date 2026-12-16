(() => {
    const { visit, visitUrl, visitApp, visitUser } = document.currentScript.dataset;
    const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
    if (!document.hidden && visit && csrf && window.top === window.self) {
        try {
            localStorage.setItem(`neoapps.navigation.visit:${visitUser}:${visitApp}`, visit);
        } catch (_error) { /* Optional client preference. */ }
        fetch(visitUrl, { method: "POST", credentials: "same-origin",
            body: new URLSearchParams({ visit, csrf_token: csrf }), keepalive: true })
            .catch(() => {}); // Navigation preferences never interrupt operational screens.
    }
})();
