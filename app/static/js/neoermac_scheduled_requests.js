/* Serialize only the three explicitly scoped automatic transports, before CSRF
   installs its fetch wrapper. Manual actions and their token renewal pass through. */
(() => {
    const {operation, physicalEnd, heartbeat, renew} = document.currentScript.dataset;
    const originalFetch = window.fetch.bind(window);
    let end = Number(physicalEnd);
    let previous = Promise.resolve();
    const closed = () => !(Date.now() < end);
    const absolute = input => new URL(input instanceof Request ? input.url : input, location.href);
    function scoped(input) {
        const url = absolute(input);
        return url.origin === location.origin && url.searchParams.get("snapshot_operation") === operation;
    }
    window.NeoErmacScheduled = Object.freeze({
        closed,
        isHeartbeat(input) { return scoped(input) && absolute(input).pathname === heartbeat; },
        renewalUrl(input) {
            const url = absolute(input);
            url.searchParams.set("snapshot_operation", operation);
            return url;
        }
    });
    window.fetch = (input, options) => {
        if (!scoped(input)) return originalFetch(input, options);
        const path = absolute(input).pathname;
        const method = String(options?.method || (input instanceof Request ? input.method : "GET")).toUpperCase();
        const state = method === "GET" && path.startsWith("/neoermac/") && path.endsWith("/state");
        if (!state && !(method === "POST" && path === heartbeat) && !(method === "GET" && path === renew)) {
            return originalFetch(input, options);
        }
        const run = previous.then(async () => {
            if (window.NeoLiveUpdates?.active && !window.NeoLiveUpdates.active()) {
                throw new DOMException("Automatic request paused", "AbortError");
            }
            if (closed()) {
                const body = state ? {
                    ok: true, changed: false, refresh: {auto_refresh_enabled: false,
                        reason: "outside_sort_window", live_status_label: "Live updates off - outside physical Sort hours"}
                } : {status: "outside_sort_window", continue_heartbeat: false};
                return new Response(JSON.stringify(body), {headers: {"Content-Type": "application/json",
                    "X-Neo-Ermac-Physical-End": "0"}});
            }
            const response = await originalFetch(input, options);
            const boundary = response.headers.get("X-Neo-Ermac-Physical-End");
            if (boundary !== null) end = Math.min(end, Number(boundary));
            return response;
        });
        previous = run.catch(() => {});
        return run;
    };
})();
