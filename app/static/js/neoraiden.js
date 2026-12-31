(() => {
    "use strict";
    const root = document.querySelector("[data-raiden]");
    if (!root) return;
    const get = name => root.querySelector("[data-" + name + "]");
    let intervalMs = Number(root.dataset.intervalMs);
    let due = Date.now() + intervalMs;
    let revision = root.dataset.revision;
    let stopped = false;
    let retriesAfter = 0;
    let timer;
    let initialized = false;
    let controller = null;
    let deadline;
    const live = window.NeoLiveUpdates;
    function stamp() {
        const now = new Date();
        get("success").dateTime = now.toISOString();
        get("success").textContent = now.toLocaleTimeString();
    }
    function warn(message) {
        get("stale").textContent = message;
        get("stale").hidden = !message;
    }
    let windows = JSON.parse(root.dataset.windows || "[]");
    const insideSort = () => windows.some(([start, end]) => start <= Date.now() && Date.now() < end);
    async function refresh() {
        if (!intervalMs || !insideSort()) return;
        if (controller || stopped || !live.active(root) || Date.now() < retriesAfter) return;
        clearTimeout(timer);
        get("refresh-status").textContent = "Updating…";
        const request = controller = new AbortController();
        const current = () => controller === request && live.active(root) && insideSort();
        const timeout = deadline = setTimeout(() => request.abort(), 15000);
        try {
            const response = await fetch(root.dataset.state, {
                credentials: "same-origin", cache: "no-store", signal: request.signal,
                headers: { "X-Raiden-Automatic": "1", "X-Raiden-Cadence": String(intervalMs / 1000),
                    ...(revision && { "If-None-Match": '"' + revision + '"' }) }
            });
            if (!current()) return;
            const periods = response.headers.get("X-Raiden-Windows");
            if (periods) windows = JSON.parse(periods);
            const interval = response.headers.get("X-Raiden-Interval-Ms");
            if (interval !== null) intervalMs = Number(interval);
            if (response.status === 204) return;
            if (response.redirected || [401,403,404].includes(response.status)) {
                get("board").replaceChildren();
                root.dispatchEvent(new Event("raiden:updated"));
                warn("This Sort is no longer available. Reopen NeoRaiden to check access.");
                stopped = true;
                return;
            }
            if (!insideSort()) return;
            if (response.status === 429) {
                const raw = response.headers.get("Retry-After");
                const delay = raw && /^\d+$/.test(raw) ? Number(raw) * 1000 : Date.parse(raw) - Date.now();
                const slot = Number(response.headers.get("X-Raiden-Next-Ms"));
                // Independent workers and intermediaries may not share slot hints.
                const spread = Math.random() * (slot > 0 ? 500 : Math.max(5000, intervalMs));
                retriesAfter = Date.now() + Math.max(intervalMs, Number.isFinite(delay) ? delay : 0,
                    Number.isFinite(slot) ? slot : 0) + Math.ceil(spread);
                warn("Refresh rate limited. Waiting to retry.");
                return;
            }
            if (response.status !== 304) {
                if (!response.ok) throw Error();
                const data = await response.json();
                if (!current()) return;
                if (typeof data.html !== "string") throw Error();
                root.dispatchEvent(new CustomEvent("raiden:updated", {detail:data.html}));
            }
            revision = (response.headers.get("ETag") || "").replaceAll('"',"");
            const next = Number(response.headers.get("X-Raiden-Next-Ms"));
            // A quick return must also respect the server floor when no later slot was assigned.
            retriesAfter = Date.now() + Math.max(5000, Number.isFinite(next) ? next : 0);
            stamp();
            warn("");
        } catch (_) {
            if (current()) warn("Refresh unavailable. Showing the last successful update.");
        } finally {
            clearTimeout(timeout);
            if (controller === request) {
                controller = null;
                due = Math.max(retriesAfter, Date.now() + intervalMs);
                tick();
            }
        }
    }
    function tick() {
        clearTimeout(timer);
        if (controller || !live.active(root)) return;
        const now = Date.now();
        const active = insideSort();
        get("refresh-status").textContent = stopped || !intervalMs ? "Live updates off" : active ? "" : "Outside Sort hours";
        if (stopped || !intervalMs) return;
        if (active && now >= due && now >= retriesAfter) {
            refresh();
            return;
        }
        // Wake for a due update, a physical window boundary, or a manual retry.
        const wakes = windows.flat().filter(time => time > now);
        if (active) wakes.push(Math.max(due, retriesAfter));
        if (wakes.length) timer = setTimeout(tick, Math.min(Math.min(...wakes) - now, 2147483647));
    }
    get("sort-choice").addEventListener("change", event => location.assign(event.target.value));
    stamp();
    if (!live || !intervalMs) {
        get("refresh-status").textContent = "Live updates off";
        return;
    }
    // Raiden has an independent server slot / Retry-After contract. Never
    // advance a server deadline on resume or let an old response reset it.
    live.watch(root, eligible => {
        clearTimeout(timer);
        clearTimeout(deadline);
        controller?.abort();
        controller = null;
        if (!eligible) {
            if (!live.insidePhysicalSort()) get("refresh-status").textContent = "Outside Sort hours";
        } else {
            if (initialized) due = Math.max(Date.now(), retriesAfter);
            tick();
        }
        initialized = true;
    });
})();
