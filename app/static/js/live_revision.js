/* Ephemeral, same-session revision hints only. Never transports HTML or actions. */
(() => {
    "use strict";
    const scope = document.querySelector('meta[name="live-poll-scope"]')?.content;
    const entries = new Map();
    const fields = ['ok', 'current_operation', 'operation_id', 'revision', 'version', 'tail_revision', 'tail_notes_revision', 'can_edit', 'remaining_fueling_assignments', 'sort_missions_revision', 'fueler_on_break'];
    const primitive = value => value === null || typeof value === 'boolean'
        || (typeof value === 'number' && Number.isFinite(value))
        || (typeof value === 'string' && value.length <= 160);
    let channel = null;
    let freshResume = true;
    let resumedAt = 0;
    try { if (scope && window.BroadcastChannel) channel = new BroadcastChannel(`neo-revision-v2:${scope}`); } catch (_) { /* independent polling */ }
    const entryFor = key => {
        if (!entries.has(key)) {
            if (entries.size >= 16) entries.delete(entries.keys().next().value);
            entries.set(key, {at: 0, until: 0, value: null});
        }
        return entries.get(key);
    };
    const send = message => { try { channel?.postMessage(message); } catch (_) { /* local fallback */ } };
    const receive = ({data}) => {
        if (document.hidden) return;
        if (!data || typeof data.key !== 'string' || data.key.length > 1000) return;
        const entry = entryFor(data.key);
        if (data.type === 'request') {
            // A newly opened tab missed the original 429. Reply to the
            // existing hint request with the route deadline, across Sort keys.
            if (typeof data.route === 'string' && data.route.startsWith('cooldown:') && data.route.length <= 1000) {
                const until = entries.get(data.route)?.until;
                if (until > Date.now()) send({type: 'cooldown', key: data.route, until});
            }
            if (entry.value && Date.now() - entry.at < 60000) send({type: 'revision', key: data.key, at: entry.at, value: entry.value});
        } else if (data.type === 'cooldown' && Number.isFinite(data.until)) {
            entry.until = Math.max(entry.until, data.until);
        } else if (data.type === 'revision' && Number.isFinite(data.at)
                && data.at >= entry.at && data.at <= Date.now() + 1000 && Date.now() - data.at < 60000
                && data.value && Object.keys(data.value).every(key => fields.includes(key) && primitive(data.value[key]))
                && (!data.key.includes('/fuel-dispatch/revision') || typeof data.value.can_edit === 'boolean')
                && (!entry.value || entry.value.operation_id !== data.value.operation_id
                    || Number(data.value.revision) >= Number(entry.value.revision)
                    // Opaque routing versions are ordered by verified request
                    // start time above, never by numeric/string version order.
                    || (data.value.revision === undefined && entry.value.revision === undefined
                        && typeof data.value.version === 'string' && typeof entry.value.version === 'string'))) {
            entry.at = data.at;
            entry.value = data.value;
        }
    };
    if (channel) channel.onmessage = receive;
    const denied = new WeakSet();
    const linked = signal => {
        const controller = new AbortController();
        if (signal?.aborted) controller.abort();
        else signal?.addEventListener("abort", () => controller.abort(), {once: true});
        return controller;
    };
    const delay = (ms, signal) => new Promise((resolve, reject) => {
        const stop = () => {
            window.clearTimeout(timer);
            reject(new DOMException("Automatic request paused", "AbortError"));
        };
        const timer = window.setTimeout(() => {
            signal?.removeEventListener("abort", stop);
            resolve();
        }, ms);
        if (signal?.aborted) stop();
        else signal?.addEventListener("abort", stop, {once: true});
    });
    const throttled = until => Object.assign(new Error('Live refresh cooling down; retrying automatically.'), {retryAt: until, status: 429});
    // Match the server's separate EBM/WBM screen keys. Revisions never change a limit.
    const stateKey = target => target.pathname === '/neosektor/ballmat/state'
        ? target.pathname + (target.searchParams.get('side')?.trim().toLowerCase() === 'west' ? ':west' : ':east')
        : target.pathname;
    const cooldownKey = target => `cooldown:${target.origin}${stateKey(target)}`;
    const verifyScope = response => {
        if (response.redirected) {
            response.body?.cancel().catch(() => {});
            throw Object.assign(new Error('Sign-in changed. Preserve your drafts and reopen this screen.'), {sessionChanged: true});
        }
        const current = response.headers.get('X-Neo-Live-Scope');
        if (scope && current && current !== scope) throw Object.assign(
            new Error('Sign-in context changed. Preserve your drafts and reopen this screen.'), {sessionChanged: true});
        return current;
    };
    const retryAfter = response => {
        const raw = response.headers.get('Retry-After');
        const seconds = raw === null || raw.trim() === '' ? NaN : Number(raw);
        const date = Number.isFinite(seconds) ? Date.now() + Math.max(0, seconds) * 1000 : Date.parse(raw);
        return Number.isFinite(date) ? Math.max(Date.now() + 1000, date) : Date.now() + 5000;
    };
    const fetchLive = async (url, options = {}, owner = options.signal) => {
        if (String(options.method || 'GET').toUpperCase() !== 'GET') return fetch(url, options);
        const key = cooldownKey(new URL(url, window.location.href));
        const entry = entryFor(key);
        if (entry.until > Date.now()) throw throttled(entry.until);
        if (options.signal?.aborted) throw new DOMException("Automatic request paused", "AbortError");
        const started = Date.now();
        const response = await fetch(url, options);
        if (response.ok && !response.redirected) entry.acceptedAt = started;
        if (owner && (response.redirected || [401, 403].includes(response.status))) denied.add(owner);
        if (options.signal?.aborted) throw new DOMException("Obsolete read", "AbortError");
        if (response.status === 429) {
            entry.until = retryAfter(response);
            send({type: 'cooldown', key, until: entry.until});
            response.body?.cancel().catch(() => {});
            throw throttled(entry.until);
        }
        return response;
    };
    const fetchRevision = async (url, options = {}, intervalMs = 5000, operationId = "none") => {
        const {manual = false, ...requestOptions} = options;
        const assertOpen = () => {
            if (options.signal?.aborted || (!manual && (document.hidden || (window.NeoLiveUpdates &&
                    !(window.NeoLiveUpdates.active || window.NeoLiveUpdates.insidePhysicalSort)())))) {
                throw new DOMException("Outside physical Sort hours", "AbortError");
            }
        };
        assertOpen();
        const target = new URL(url, window.location.href);
        // A wake invalidates the old fingerprint. Keep the fresh request, but
        // wait out the screen's admission floor after our own successful GET.
        if (!manual && target.origin === window.location.origin &&
                ['/neoscorpion/fuel-dispatch/revision', '/neoscorpion/fuel-assignments/revision'].includes(target.pathname)) {
            const previous = entries.get(cooldownKey(target))?.acceptedAt;
            const elapsed = Date.now() - previous;
            if (previous <= resumedAt && elapsed >= 0 && elapsed < 5000) {
                await delay(5100 - elapsed, options.signal);
                assertOpen();
            }
        }
        if (!channel || target.origin !== window.location.origin) {
            const abort = linked(options?.signal);
            const timer = window.setTimeout(() => abort.abort(), 10000);
            try {
                const response = await fetchLive(url, {...requestOptions, signal: abort.signal}, options.signal);
                if (target.origin === window.location.origin) verifyScope(response);
                await response.clone().json().catch(() => null);
                return response;
            } finally { window.clearTimeout(timer); }
        }
        const key = `${target.href}#operation=${encodeURIComponent(operationId)}`;
        const entry = entryFor(key);
        const maxAge = Math.min(freshResume ? 4900 : 60000, Math.max(0, Number(intervalMs) - 100));
        freshResume = false;
        send({type: 'request', key, route: cooldownKey(target)});
        const read = async () => {
            assertOpen();  // A cross-tab lock can be acquired after the closing boundary.
            const started = Date.now();
            const until = Math.max(entry.until, entryFor(cooldownKey(target)).until);
            if (until > Date.now()) throw throttled(until);
            if (entry.value && entry.at >= resumedAt && Date.now() >= entry.at && Date.now() - entry.at < maxAge) {
                return new Response(JSON.stringify(entry.value), {headers: {'Content-Type': 'application/json'}});
            }
            const abort = linked(options?.signal);
            const timer = window.setTimeout(() => abort.abort(), 10000);
            try {
                const response = await fetchLive(url, {...requestOptions, signal: abort.signal}, options.signal);
                const currentScope = verifyScope(response);
                // A login redirect/403/error is never a shared successful fingerprint.
                if (response.ok && !response.redirected && currentScope === scope) {
                    const value = await response.clone().json().catch(() => null);
                    assertOpen();
                    if (value && (Object.prototype.hasOwnProperty.call(value, 'revision')
                            || (target.pathname === '/neosektor/driver-routing/version'
                                && typeof value.version === 'string')) && value.ok !== false) {
                        const safe = Object.fromEntries(fields.filter(k => Object.prototype.hasOwnProperty.call(value, k)).map(k => [k, value[k]]));
                        if (Object.values(safe).every(primitive)) {
                            entry.value = safe;
                            entry.at = started;
                            send({type: 'revision', key, at: entry.at, value: entry.value});
                        }
                    }
                } else { entry.value = null; }
                return response;
            } finally { window.clearTimeout(timer); }
        };
        if (navigator.locks?.request) {
            const abort = linked(options?.signal);
            const timer = window.setTimeout(() => abort.abort(), 2000);
            let entered = false;
            try {
                return await navigator.locks.request(`neo-revision:${scope}:${key}`, {signal: abort.signal}, async () => {
                    entered = true;
                    window.clearTimeout(timer);
                    // Broadcast delivery is queued separately from Web Lock release.
                    await delay(25, options.signal);
                    return read();
                });
            } catch (error) {
                if (entered) throw error;
                return read(); // Never wait indefinitely for an unresponsive tab.
            } finally { window.clearTimeout(timer); }
        }
        // No lock API: correctness takes precedence over request deduplication.
        return read();
    };
    // Each display needs its own authorized state response. Coordinate the
    // request start times only; the storage slot contains no operational data.
    const pacedState = async (url, options, eligible) => {
        const requireVisibleSort = () => {
            if (options?.signal?.aborted || document.hidden || !eligible()) throw new DOMException('Automatic state read is paused', 'AbortError');
        };
        requireVisibleSort();
        const target = new URL(url, window.location.href);
        if (scope && target.origin === window.location.origin && navigator.locks?.request) {
            const key = 'neo-state-slot:' + stateKey(target);
            const abort = linked(options?.signal);
            const timeout = window.setTimeout(() => abort.abort(), 30000);
            try {
                await navigator.locks.request(key, {signal: abort.signal}, async () => {
                    let previous;
                    try { previous = JSON.parse(window.localStorage.getItem(key)); } catch (_) { return; }
                    const elapsed = Date.now() - previous?.at;
                    // Preserve Driver Routing's existing jitter margin. Other screens
                    // only defer a read that falls inside the five-second limit.
                    const floor = target.pathname === '/neosektor/driver-routing/state' ? 5100 : 5000;
                    if (previous?.scope === scope && elapsed >= 0 && elapsed < floor) {
                        await delay(5100 - elapsed, options?.signal);
                    }
                    requireVisibleSort();
                    try { window.localStorage.setItem(key, JSON.stringify({scope, at: Date.now()})); }
                    catch (_) { /* Server cadence still applies when storage is disabled. */ }
                });
            } finally { window.clearTimeout(timeout); }
        }
        requireVisibleSort();
        return fetchLive(url, options);
    };
    window.addEventListener('pagehide', () => { channel?.close(); channel = null; entries.clear(); });
    window.addEventListener("pageshow", event => {
        if (!event.persisted || !scope || channel || !window.BroadcastChannel) return;
        try {
            channel = new BroadcastChannel("neo-revision-v2:" + scope);
            channel.onmessage = receive;
        } catch (_) { /* Independent authorized fetches remain available. */ }
    });
    window.NeoLiveRevision = Object.freeze({fetch: fetchLive, revision: fetchRevision, pacedState,
        denied: signal => denied.has(signal),
        resume: (wake = false) => { freshResume = true; if (wake) resumedAt = Date.now(); }});
})();
