(() => {
    "use strict";

    if (window.NeoLiveUpdates) {
        return;
    }

    const DEFAULT_FAILURE_THRESHOLD = 3;
    const MINIMUM_REFRESH_INTERVAL_MS = 5000;
    const INACTIVITY_TIMEOUT_MS = 10 * 60 * 1000;
    function readPhysicalWindows() {
        try {
            const periods = JSON.parse(document.querySelector('meta[name="physical-sort-windows"]')?.content || "[]");
            return periods.filter(pair => Array.isArray(pair) && pair.length === 2)
                .map(pair => pair.map(value => typeof value === "string" && /^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(value)
                    ? Date.parse(value) : value))
                .filter(pair => pair.every(Number.isSafeInteger) && pair[1] > pair[0]).sort((a,b) => a[0] - b[0]);
        } catch (_) {
            return [];
        }
    }
    const physicalWindows = readPhysicalWindows();
    const insidePhysicalSort = (at = Date.now()) => physicalWindows.some(([start, end]) => start <= at && at < end);
    const nextPhysicalOpening = (at = Date.now()) => physicalWindows.find(([start]) => start > at)?.[0];
    // One source of document and view eligibility. Keyboard focus is deliberately
    // irrelevant, including for visible TV windows on a second display.
    const watchers = new Set();
    let away = false, frozen = false, retired = false;
    let offline = window.navigator?.onLine === false;
    const displayed = root => {
        if (away || frozen || retired || document.hidden || document.prerendering) return false;
        if (!root || root === document) return true;
        if (root.isConnected === false || root.closest?.('[hidden], [aria-hidden="true"], [data-live-inactive="true"]')) return false;
        if (root.checkVisibility && root.checkVisibility({visibilityProperty: true})) return true;
        // A display:contents wrapper has no box but can own a visible view.
        for (let el = root; el && window.getComputedStyle; el = el.parentElement) {
            const style = window.getComputedStyle(el);
            if (style.display === "none" || style.visibility === "hidden") return false;
        }
        return true;
    };
    const active = root => displayed(root) && !offline && insidePhysicalSort();
    const syncViews = () => {
        for (const sync of watchers) sync();
    };
    document.addEventListener("visibilitychange", syncViews);
    document.addEventListener("prerenderingchange", syncViews);
    document.addEventListener("freeze", () => { frozen = true; syncViews(); });
    document.addEventListener("resume", () => { frozen = false; syncViews(); });
    window.addEventListener?.("pagehide", () => { away = true; syncViews(); });
    window.addEventListener?.("pageshow", () => { away = frozen = false; syncViews(); });
    window.addEventListener?.("offline", () => { offline = true; syncViews(); });
    window.addEventListener?.("online", () => { offline = false; syncViews(); });
    window.addEventListener?.("neo-tv:leaving", () => { retired = true; syncViews(); });
    window.addEventListener?.("neo-tv:hosting", () => { retired = true; syncViews(); });

    // No interval or discovery request. Only a visible subscriber can hold a
    // one-shot alarm for a configured opening/closing instant.
    function watch(root, changed, options = {}) {
        let previous, timer, observer;
        const sync = () => {
            window.clearTimeout(timer);
            const now = Date.now();
            const start = options.from ?? -Infinity;
            const end = options.until ?? Infinity;
            const visible = displayed(root) && (options.local || !offline);
            let live = visible && now >= start && now < end;
            let boundary = end;
            if (options.physical !== false) {
                const period = physicalWindows.find(([a, b]) => b > Math.max(now, start) && a < end);
                live = Boolean(live && period && now >= period[0]);
                boundary = period ? (live ? Math.min(end, period[1]) : Math.max(start, period[0])) : Infinity;
            }
            if (visible && Number.isFinite(boundary) && boundary > now && start < end) {
                timer = window.setTimeout(sync, Math.min(boundary - now, 2147483647));
            }
            if (live !== previous) {
                previous = live;
                changed(live);
            }
        };
        watchers.add(sync);
        if (root && root !== document && window.MutationObserver) {
            observer = new window.MutationObserver(sync);
            for (let el = root; el; el = el.parentElement) {
                observer.observe(el, {attributeFilter: ["hidden", "aria-hidden", "data-live-inactive", "style", "class"],
                    childList: el !== root});
            }
            window.addEventListener("resize", sync);
        }
        sync();
        const stop = () => {
            window.clearTimeout(timer);
            watchers.delete(sync);
            observer?.disconnect();
            window.removeEventListener?.("resize", sync);
        };
        stop.sync = sync;
        return stop;
    }
    const USER_ACTIVITY_EVENTS = Object.freeze([
        ["pointerdown", true],
        ["mousedown", true],
        ["touchstart", true],
        ["keydown", true],
        ["scroll", true],
        ["input", true],
        ["change", true],
    ]);

    class LiveUpdateController {
        constructor(options) {
            this.poll = options.poll;
            this.intervalMs = Math.max(MINIMUM_REFRESH_INTERVAL_MS, Number(options.intervalMs));
            if (!Number.isFinite(this.intervalMs)) {
                throw new Error("A valid live-screen refresh interval is required.");
            }
            this.statusElement = options.statusElement || null;
            this.statusOnlyOnFailure = options.statusOnlyOnFailure === true;
            this.staggerOnThrottle = options.staggerOnThrottle === true;
            this.failureThreshold = Number(options.failureThreshold) || DEFAULT_FAILURE_THRESHOLD;
            this.immediate = options.immediate !== false;
            this.continuousWhileVisible = options.continuousWhileVisible === true;
            this.enabled = false;
            this.running = false;
            this.lastRefreshStartedAt = 0;
            this.timer = null;
            this.inactivityTimer = null;
            this.inactivityPaused = false;
            this.monitorMode = false;
            this.failures = 0;
            this.retryAt = 0;
            this.serverStatus = options.serverStatus || {};
            this.destroyed = false;
            this.statusLabelElement = null;
            this.monitorButton = null;
            this.monitorStateElement = null;
            this.root = options.root;
            this.read = null;
            this.pendingWake = false;
            this.eligible = false;
            this.opening = null;
            const controller = this;
            this.unwatch = watch(this.root, live => this.onVisibilityChange(live), {
                get from() { return controller.opening ?? controller.serverStatus.sort_start_ms; },
                get until() {
                    return controller.enabled || controller.opening
                        ? controller.serverStatus.physical_sort_end_ms ?? controller.serverStatus.sort_end_ms
                        : 0;
                },
            });
            this.onUserActivity = this.onUserActivity.bind(this);
            this.onInactivityTimeout = this.onInactivityTimeout.bind(this);
            if (!this.continuousWhileVisible) {
                USER_ACTIVITY_EVENTS.forEach(([eventName, capture]) => {
                    document.addEventListener(eventName, this.onUserActivity, {
                        capture,
                        passive: ["pointerdown", "mousedown", "touchstart", "scroll"].includes(eventName),
                    });
                });
                this.buildMonitorControl();
            }
        }

        setServerStatus(status) {
            this.serverStatus = status || {};
            const {reason, resume_at_ms, poll_windows} = this.serverStatus;
            let opening = reason === "before_ops_window" ? resume_at_ms : null;
            if (reason === "outside_sort_window" && Array.isArray(poll_windows)) {
                // Sektor Ops may start earlier than the selected physical Sort.
                opening = poll_windows.find(([start, end]) => start > Date.now() && start < end)?.[0];
            }
            const allowed = !Array.isArray(poll_windows) || poll_windows.length > 0;
            this.setEnabled(this.serverStatus.auto_refresh_enabled !== false,
                allowed && Number.isFinite(opening) ? opening : null);
        }

        setIntervalMs(value) {
            const intervalMs = Math.max(MINIMUM_REFRESH_INTERVAL_MS, Number(value));
            if (!Number.isFinite(intervalMs) || intervalMs === this.intervalMs) return;
            this.intervalMs = intervalMs;
            if (!this.running) this.schedule();
        }

        setEnabled(enabled, opening = null) {
            if (this.destroyed) return;
            const wasEnabled = this.enabled;
            this.opening = !enabled ? opening : null;
            this.enabled = Boolean(enabled);
            this.configuring = true;
            this.unwatch.sync();
            this.configuring = false;
            this.updateMonitorControl();
            if (this.opening && this.eligible) {
                this.opening = null;
                this.setEnabled(true);
                if (!this.immediate) this.refreshNow({force: true});
                return;
            }
            if (!this.enabled) {
                this.pause();
                this.inactivityPaused = false;
                this.renderStatus(
                    this.serverStatus.reason || "outside_ops_window",
                    this.serverStatus.live_status_label
                        || this.serverStatus.message
                        || "Live updates off - outside Ops window"
                );
                return;
            }
            if (this.inactivityPaused) {
                this.renderInactiveStatus();
                return;
            }
            if (!this.eligible) return;
            this.renderStatus("active", "Live updates on");
            if (!wasEnabled) {
                this.armInactivityTimer();
                if (this.immediate) this.refreshNow({force: true});
                else this.schedule();
            }
        }

        insideServerWindow() {
            const end = this.serverStatus.physical_sort_end_ms ?? this.serverStatus.sort_end_ms;
            return (!Number.isFinite(end) || Date.now() < end)
                && (!Number.isFinite(this.serverStatus.sort_start_ms) || Date.now() >= this.serverStatus.sort_start_ms);
        }

        pause() {
            this.pendingWake = false;
            this.clearTimer();
            this.clearInactivityTimer();
            this.read?.abort();
        }

        restart() {
            if (!this.enabled || this.destroyed || !active(this.root)) return;
            if (!this.running) return this.refreshNow({force: true});
            this.pendingWake = true;
            this.read.abort();
        }

        refreshNow(options = {}) {
            if (this.destroyed) return Promise.resolve(false);
            this.configuring = true;
            this.unwatch.sync();
            this.configuring = false;
            if (this.enabled && !this.insideServerWindow()) {
                this.clearTimer();
                this.renderStatus("outside_sort_window", "Live updates off - outside Sort hours");
                return Promise.resolve(false);
            }
            if (
                !this.enabled
                || this.running
                || this.destroyed
                || !this.eligible
                || this.inactivityPaused
            ) {
                return Promise.resolve(false);
            }
            if (this.retryAt > Date.now()) { this.schedule(); return Promise.resolve(false); }
            const elapsed = Date.now() - this.lastRefreshStartedAt;
            if (!options.force && this.lastRefreshStartedAt && elapsed < MINIMUM_REFRESH_INTERVAL_MS) {
                this.clearTimer();
                this.timer = window.setTimeout(
                    () => this.refreshNow(),
                    MINIMUM_REFRESH_INTERVAL_MS - elapsed
                );
                return Promise.resolve(false);
            }
            this.clearTimer();
            this.running = true;
            const read = this.read = new AbortController();
            const cycle = {
                signal: read.signal,
                current: () => this.read === read && !read.signal.aborted && this.enabled
                    && !this.destroyed && active(this.root) && this.insideServerWindow(),
            };
            this.lastRefreshStartedAt = Date.now();
            if (options.force) window.NeoLiveRevision?.resume();
            return Promise.resolve()
                .then(() => cycle.current() && this.poll(cycle))
                .then(() => {
                    if (!cycle.current()) return false;
                    this.failures = 0;
                    if (this.enabled && !this.inactivityPaused) {
                        this.renderStatus("active", "Live updates on");
                    }
                    return true;
                })
                .catch((error) => {
                    if (!cycle.current()) return false;
                    if (error?.sessionChanged || [401, 403].includes(error?.status)) {
                        this.setEnabled(false);
                        this.renderStatus("session_changed", error.message);
                        return false;
                    }
                    if (Number.isFinite(error?.retryAt)) {
                        this.retryAt = error.retryAt;
                        if (this.staggerOnThrottle) {
                            // Repeatedly starting at the same phase can starve a second display.
                            this.retryAt += Math.floor(Math.random() * 1000);
                        }
                        this.renderStatus("reconnecting", "Live updates cooling down - retrying automatically");
                    }
                    this.failures += 1;
                    if (!error?.sessionChanged && !this.inactivityPaused && this.failures >= this.failureThreshold) {
                        this.renderStatus(
                            "reconnecting",
                            "Live updates paused - reconnecting..."
                        );
                    }
                    return false;
                })
                .finally(() => {
                    if (!read.signal.aborted && window.NeoLiveRevision?.denied?.(read.signal)) {
                        this.setEnabled(false);
                        this.renderStatus("session_changed", "Access changed. Reopen this screen.");
                    }
                    this.read = null;
                    this.running = false;
                    if (this.pendingWake) {
                        this.pendingWake = false;
                        this.refreshNow({force: true});
                    } else this.schedule();
                });
        }

        schedule() {
            this.clearTimer();
            if (
                !this.enabled
                || this.destroyed
                || !this.eligible
                || this.inactivityPaused
            ) {
                return;
            }
            if (!this.insideServerWindow()) {
                this.renderStatus("outside_sort_window", "Live updates off - outside Sort hours");
                return;
            }
            const cooldown = Math.max(0, this.retryAt - Date.now());
            if (!active(this.root)) return;
            const delay = this.staggerOnThrottle ? this.intervalMs + cooldown : Math.max(this.intervalMs, cooldown);
            this.timer = window.setTimeout(() => this.refreshNow(), Math.min(2147483647, delay));
        }

        clearTimer() {
            if (this.timer !== null) {
                window.clearTimeout(this.timer);
                this.timer = null;
            }
        }

        clearInactivityTimer() {
            if (this.inactivityTimer !== null) {
                window.clearTimeout(this.inactivityTimer);
                this.inactivityTimer = null;
            }
        }

        armInactivityTimer() {
            this.clearInactivityTimer();
            if (
                !this.enabled
                || this.destroyed
                || !this.eligible
                || this.inactivityPaused
                || this.monitorMode
                || this.continuousWhileVisible
            ) {
                return;
            }
            this.inactivityTimer = window.setTimeout(
                this.onInactivityTimeout,
                INACTIVITY_TIMEOUT_MS
            );
        }

        onInactivityTimeout() {
            this.inactivityTimer = null;
            if (
                !this.enabled
                || this.destroyed
                || !this.eligible
                || this.monitorMode
                || this.continuousWhileVisible
            ) {
                return;
            }
            this.inactivityPaused = true;
            this.clearTimer();
            this.renderInactiveStatus();
        }

        onUserActivity(event) {
            if (
                this.continuousWhileVisible
                || event?.isTrusted === false
                || !this.enabled
                || !this.eligible
            ) {
                return;
            }
            if (this.inactivityPaused) {
                this.inactivityPaused = false;
                this.renderStatus("active", "Live updates on");
                this.armInactivityTimer();
                this.refreshNow({force: true});
                return;
            }
            this.armInactivityTimer();
        }

        setMonitorMode(enabled) {
            if (this.continuousWhileVisible) {
                return;
            }
            this.monitorMode = Boolean(enabled);
            this.updateMonitorControl();
            if (this.monitorMode) {
                this.clearInactivityTimer();
                if (this.inactivityPaused) {
                    this.inactivityPaused = false;
                    this.renderStatus("active", "Live updates on");
                    this.refreshNow({force: true});
                }
                return;
            }
            this.armInactivityTimer();
        }

        onVisibilityChange(live) {
            this.eligible = live;
            if (!live) {
                this.pause();
                return;
            }
            if (this.configuring || this.destroyed) return;
            window.NeoLiveRevision?.resume(true);
            if (this.opening) {
                this.opening = null;
                this.setEnabled(true);
                if (!this.immediate) this.refreshNow({force: true});
            } else if (this.enabled) {
                this.inactivityPaused = false;
                this.renderStatus("active", "Live updates on");
                this.armInactivityTimer();
                if (this.running) this.pendingWake = true;
                else this.refreshNow({force: true});
            }
        }

        buildMonitorControl() {
            if (!this.statusElement?.parentNode) {
                return;
            }

            let controls = this.statusElement.parentElement?.matches("[data-live-update-controls]")
                ? this.statusElement.parentElement
                : null;
            if (!controls) {
                controls = document.createElement("div");
                controls.className = "live-update-controls";
                controls.dataset.liveUpdateControls = "true";
                this.statusElement.parentNode.insertBefore(controls, this.statusElement);
                controls.appendChild(this.statusElement);
            }

            this.statusLabelElement = this.statusElement.querySelector(
                "[data-live-update-label]"
            );
            if (!this.statusLabelElement) {
                this.statusLabelElement = document.createElement("span");
                this.statusLabelElement.dataset.liveUpdateLabel = "true";
                this.statusLabelElement.textContent = this.statusElement.textContent.trim();
                this.statusElement.textContent = "";
                this.statusElement.appendChild(this.statusLabelElement);
            }

            this.monitorButton = document.createElement("button");
            this.monitorButton.type = "button";
            this.monitorButton.className = "live-update-monitor-toggle";
            this.monitorButton.dataset.liveMonitorMode = "true";
            this.monitorButton.setAttribute("aria-pressed", "false");
            this.monitorButton.title = (
                "Keep this foreground page live until it closes. Hidden tabs and server windows still pause updates."
            );

            const monitorLabel = document.createElement("span");
            monitorLabel.textContent = "KEEP LIVE / MONITOR MODE";
            this.monitorStateElement = document.createElement("strong");
            this.monitorStateElement.className = "live-update-monitor-state";
            this.monitorStateElement.textContent = "OFF";
            this.monitorButton.append(monitorLabel, this.monitorStateElement);
            this.monitorButton.addEventListener("click", () => {
                this.setMonitorMode(!this.monitorMode);
            });
            controls.appendChild(this.monitorButton);
            this.updateMonitorControl();
        }

        updateMonitorControl() {
            if (!this.monitorButton) {
                return;
            }
            this.monitorButton.disabled = !this.enabled;
            this.monitorButton.setAttribute("aria-pressed", String(this.monitorMode));
            this.monitorButton.dataset.monitorModeActive = String(this.monitorMode);
            if (this.monitorStateElement) {
                this.monitorStateElement.textContent = this.monitorMode ? "ON" : "OFF";
            }
        }

        renderInactiveStatus() {
            this.renderStatus("inactive", "LIVE UPDATES PAUSED \u2014 INACTIVE");
        }

        renderStatus(state, label) {
            if (!this.statusElement) {
                return;
            }
            this.statusElement.dataset.liveUpdateState = state;
            if (this.statusOnlyOnFailure) {
                this.statusElement.hidden = state !== "reconnecting" && state !== "session_changed";
            }
            if (this.statusLabelElement) {
                this.statusLabelElement.textContent = label;
            } else {
                this.statusElement.textContent = label;
            }
        }

        destroy() {
            this.destroyed = true;
            this.clearTimer();
            this.clearInactivityTimer();
            this.pause();
            this.unwatch();
            if (!this.continuousWhileVisible) {
                USER_ACTIVITY_EVENTS.forEach(([eventName, capture]) => {
                    document.removeEventListener(eventName, this.onUserActivity, capture);
                });
            }
        }
    }

    const rowHasLocalWork = (row) => {
        const activeElement = document.activeElement;
        return row.dataset.liveDirty === "true"
            || row.contains(activeElement)
            || Boolean(row.querySelector("details[open], dialog[open], [aria-expanded='true']"));
    };

    const formKey = (form) => [
        String(form.method || "get").toLowerCase(),
        form.getAttribute("action") || "",
    ].join(":");

    const matchingForm = (replacement, currentForm) => (
        Array.from(replacement.querySelectorAll("form"))
            .find((form) => formKey(form) === formKey(currentForm))
    );

    const copyControlState = (sourceForm, targetForm) => {
        const sourceControls = Array.from(
            sourceForm.querySelectorAll("input, select, textarea")
        );
        const targetControls = Array.from(
            targetForm.querySelectorAll("input, select, textarea")
        );
        sourceControls.forEach((source, sourceIndex) => {
            const sameName = sourceControls
                .slice(0, sourceIndex + 1)
                .filter((field) => field.name === source.name).length - 1;
            const target = targetControls
                .filter((field) => field.name === source.name)[sameName];
            if (!target) {
                return;
            }
            if (source instanceof HTMLInputElement && ["checkbox", "radio"].includes(source.type)) {
                target.checked = source.checked;
            } else {
                target.value = source.value;
            }
            if (source.dataset.liveDirty === "true") {
                target.dataset.liveDirty = "true";
            }
            if (source === document.activeElement) {
                target.dataset.liveRestoreFocus = "true";
                if (typeof source.selectionStart === "number") {
                    target.dataset.liveSelectionStart = String(source.selectionStart);
                    target.dataset.liveSelectionEnd = String(source.selectionEnd);
                }
            }
        });
    };

    const preserveLocalControls = (current, replacement) => {
        const activeElement = document.activeElement;
        const protectedForms = Array.from(current.querySelectorAll("form")).filter(
            (form) => (form.contains(activeElement) && form.dataset.liveSaveConfirmed !== "true")
                || Boolean(form.querySelector("[data-live-dirty='true']"))
        );
        for (const sourceForm of protectedForms) {
            const targetForm = matchingForm(replacement, sourceForm);
            if (!targetForm) {
                return { preserved: true, canReplace: false };
            }
            copyControlState(sourceForm, targetForm);
        }

        const currentDetails = Array.from(current.querySelectorAll("details"));
        const replacementDetails = Array.from(replacement.querySelectorAll("details"));
        currentDetails.forEach((details, index) => {
            if (replacementDetails[index]) {
                replacementDetails[index].open = details.open;
            }
        });

        if (protectedForms.length) {
            replacement.dataset.liveDirty = "true";
        }
        return {
            preserved: protectedForms.length > 0,
            canReplace: !current.querySelector("dialog[open], [data-live-confirmation-active='true']"),
        };
    };

    const parseRows = (container, html) => {
        const parser = new DOMParser();
        const isTableSection = ["TBODY", "THEAD", "TFOOT"].includes(container.tagName);
        const documentHtml = isTableSection
            ? `<table><tbody>${html || ""}</tbody></table>`
            : `<div data-live-row-source>${html || ""}</div>`;
        const parsed = parser.parseFromString(documentHtml, "text/html");
        const source = isTableSection
            ? parsed.querySelector("tbody")
            : parsed.querySelector("[data-live-row-source]");
        return Array.from(source?.children || []);
    };

    const preserveViewFlags = (current, replacement) => {
        replacement.hidden = current.hidden;
        if (current.classList.contains("is-selected")) {
            replacement.classList.add("is-selected");
        }
        if (current.getAttribute("aria-selected") === "true") {
            replacement.setAttribute("aria-selected", "true");
        }
    };

    const markRemoteConflict = (row, incomingVersion, removed = false) => {
        row.classList.add("is-live-conflict");
        row.dataset.liveRemoteChanged = "true";
        row.dataset.liveRemoteRemoved = removed ? "true" : "false";
        if (incomingVersion) {
            row.dataset.liveServerVersion = incomingVersion;
        }
    };

    const reconcileRows = (container, html, prepareRow) => {
        if (!container) {
            return { added: 0, updated: 0, removed: 0, protected: 0 };
        }
        const scrollHost = container.closest(".table-wrap") || container;
        const scrollTop = scrollHost.scrollTop;
        const scrollLeft = scrollHost.scrollLeft;
        const incomingChildren = parseRows(container, html);
        const incomingRows = incomingChildren.filter((row) => row.matches("[data-live-row]"));
        const incomingById = new Map(
            incomingRows.map((row) => [row.dataset.liveId, row])
        );
        const currentRows = Array.from(container.querySelectorAll(":scope > [data-live-row]"));
        const currentById = new Map(
            currentRows.map((row) => [row.dataset.liveId, row])
        );
        if (prepareRow) {
            for (const row of incomingRows) {
                const previous = currentById.get(row.dataset.liveId);
                if (!previous || previous.dataset.liveVersion !== row.dataset.liveVersion) {
                    prepareRow(row);
                }
            }
        }
        const result = { added: 0, updated: 0, removed: 0, protected: 0 };

        currentRows.forEach((current) => {
            const incoming = incomingById.get(current.dataset.liveId);
            if (!incoming) {
                if (rowHasLocalWork(current)) {
                    markRemoteConflict(current, "", true);
                    result.protected += 1;
                } else {
                    current.remove();
                    result.removed += 1;
                }
                return;
            }

            if (current.dataset.liveVersion === incoming.dataset.liveVersion) {
                return;
            }
            const localState = preserveLocalControls(current, incoming);
            if (!localState.canReplace) {
                markRemoteConflict(current, incoming.dataset.liveVersion);
                result.protected += 1;
                return;
            }

            preserveViewFlags(current, incoming);
            if (localState.preserved) {
                markRemoteConflict(incoming, incoming.dataset.liveVersion);
                result.protected += 1;
            }
            incoming.classList.add("is-live-updated");
            current.replaceWith(incoming);
            const focusTarget = incoming.querySelector("[data-live-restore-focus='true']");
            if (focusTarget) {
                focusTarget.removeAttribute("data-live-restore-focus");
                focusTarget.focus({ preventScroll: true });
                if (
                    typeof focusTarget.setSelectionRange === "function"
                    && focusTarget.dataset.liveSelectionStart
                ) {
                    focusTarget.setSelectionRange(
                        Number(focusTarget.dataset.liveSelectionStart),
                        Number(focusTarget.dataset.liveSelectionEnd)
                    );
                }
                focusTarget.removeAttribute("data-live-selection-start");
                focusTarget.removeAttribute("data-live-selection-end");
            }
            currentById.set(incoming.dataset.liveId, incoming);
            result.updated += 1;
        });

        container.querySelectorAll(":scope > [data-live-empty-row]").forEach((row) => row.remove());
        incomingRows.forEach((incoming) => {
            if (container.querySelector(`[data-live-id="${CSS.escape(incoming.dataset.liveId)}"]`)) {
                return;
            }
            incoming.classList.add("is-live-updated");
            container.appendChild(incoming);
            result.added += 1;
        });
        if (!container.querySelector(":scope > [data-live-row]")) {
            incomingChildren
                .filter((row) => row.matches("[data-live-empty-row]"))
                .forEach((row) => container.appendChild(row));
        }

        scrollHost.scrollTop = scrollTop;
        scrollHost.scrollLeft = scrollLeft;
        return result;
    };

    const markDirtyInput = (event) => {
        const input = event.target instanceof Element
            ? event.target.closest("input, select, textarea")
            : null;
        const row = input?.closest("[data-live-row]");
        if (row) {
            if (input.form) {
                actionFields.get(input.form)?.clear(input);
                delete input.form.dataset.liveSaveConfirmed;
                if (input.form.dataset.liveSubmitting === "true") input.form.dataset.liveEditedDuringSave = "true";
            }
            input.dataset.liveDirty = "true";
            row.dataset.liveDirty = "true";
        }
    };

    const clearConflict = (row) => {
        row?.classList.remove("is-live-conflict");
        row?.removeAttribute("data-live-remote-changed");
        row?.removeAttribute("data-live-remote-removed");
        row?.querySelector("[data-live-conflict-panel]")?.remove();
    };

    const showConflict = (form, payload, refresh) => {
        const row = form.closest("[data-live-row]");
        const existing = row?.querySelector("[data-live-conflict-panel]");
        existing?.remove();
        const panel = document.createElement("div");
        panel.className = "live-conflict-panel";
        panel.dataset.liveConflictPanel = "true";

        const message = document.createElement("p");
        message.textContent = payload.message || "This item changed while you were working.";
        panel.appendChild(message);

        const actions = document.createElement("div");
        actions.className = "live-conflict-actions";
        const latest = document.createElement("button");
        latest.type = "button";
        latest.textContent = "USE LATEST";
        latest.addEventListener("click", () => {
            if (row) {
                row.dataset.liveDirty = "false";
                row.querySelectorAll("[data-live-dirty]").forEach((field) => {
                    field.dataset.liveDirty = "false";
                });
            }
            clearConflict(row);
            refresh();
        });
        actions.appendChild(latest);

        if (payload.can_overwrite !== false) {
            const overwrite = document.createElement("button");
            overwrite.type = "button";
            overwrite.textContent = "OVERWRITE WITH MINE";
            overwrite.addEventListener("click", () => {
                let field = form.querySelector("input[name='force_overwrite']");
                if (!field) {
                    field = document.createElement("input");
                    field.type = "hidden";
                    field.name = "force_overwrite";
                    form.appendChild(field);
                }
                field.value = "1";
                submitLiveForm(form, refresh);
            });
            actions.appendChild(overwrite);
        }
        panel.appendChild(actions);
        form.appendChild(panel);
    };

    const actionFields = new WeakMap();
    const showActionError = (form, message, field) => {
        const row = form.closest("[data-live-row]");
        const feedback = window.NeoFormFeedback;
        const control = field && form.elements.namedItem(field);
        row?.querySelector("[data-live-conflict-panel]")?.remove();
        if (feedback && control instanceof HTMLElement && control.type !== "hidden" && control.getClientRects().length) {
            if (!actionFields.has(form)) actionFields.set(form, feedback.attach(form));
            actionFields.get(form).mark(control, message);
            feedback.focus(control);
            return;
        }
        const panel = document.createElement("div");
        panel.className = "live-conflict-panel is-error form-feedback";
        panel.dataset.liveConflictPanel = "true";
        const detail = message || "Save could not be confirmed. Check the current mission before retrying.";
        if (feedback) feedback.status(panel, detail, "error");
        else panel.textContent = detail;
        form.appendChild(panel);
    };

    const showActionSuccess = (form, container, id, section, message) => {
        const feedback = window.NeoFormFeedback;
        if (!feedback || !message) return;
        const row = id && container?.querySelector(`[data-live-id="${CSS.escape(id)}"]`);
        const actions = row?.matches("tr") ? row.lastElementChild : row || (form.isConnected ? form : null);
        const output = actions ? document.createElement("output") : section?.querySelector("[data-planning-action-status]");
        if (actions) {
            actions.querySelector("[data-planning-action-receipt]")?.remove();
            output.className = "form-feedback";
            output.dataset.planningActionReceipt = "";
            actions.appendChild(output);
        }
        feedback.status(output, message, "success");
    };

    const submitLiveForm = async (form, refresh) => {
        if (form.dataset.liveSubmitting === "true") {
            return;
        }
        form.dataset.liveSubmitting = "true";
        actionFields.get(form)?.clearAll();
        const originalRow = form.closest("[data-live-row]");
        const receiptContainer = originalRow?.parentElement;
        const receiptSection = receiptContainer?.closest("section");
        originalRow?.querySelector("[data-planning-action-receipt]")?.remove();
        window.NeoFormFeedback?.status(receiptSection?.querySelector("[data-planning-action-status]"), "");
        delete form.dataset.liveEditedDuringSave;
        delete form.dataset.liveSaveConfirmed;
        const interaction = window.NeoInteraction?.begin(form);
        try {
            const response = await fetch(form.action, {
                method: String(form.method || "POST").toUpperCase(),
                body: new FormData(form),
                cache: "no-store",
                credentials: "same-origin",
                headers: {
                    "Accept": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                },
            });
            const payload = await response.json().catch(() => null);
            if (!response.redirected && response.status === 409 && payload?.ok === false &&
                payload.conflict && typeof payload.conflict === "object" && !Array.isArray(payload.conflict)) {
                interaction?.failed();
                showConflict(form, payload.conflict, refresh);
                return;
            }
            if (response.redirected || !response.ok || payload?.ok !== true) {
                interaction?.failed();
                const reason = !response.redirected && payload?.ok === false && (payload.error || payload.message);
                showActionError(form, reason ||
                    "Save could not be confirmed. Check your session and the latest mission before retrying.", reason && payload.field);
                return;
            }
            const row = form.closest("[data-live-row]");
            if (!form.dataset.liveEditedDuringSave) {
                form.dataset.liveSaveConfirmed = "true";
                form.querySelectorAll("[data-live-dirty='true']").forEach(field => delete field.dataset.liveDirty);
                if (row) row.dataset.liveDirty = String(Boolean(row.querySelector("[data-live-dirty='true']")));
            }
            clearConflict(row);
            interaction?.confirmed();
            let confirmed = payload.message || "Saved.";
            try {
                await refresh();
            } catch (_refreshError) {
                confirmed += " Refresh the page to see the latest mission.";
            }
            showActionSuccess(form, receiptContainer, originalRow?.dataset.liveId, receiptSection, confirmed);
        } catch (_error) {
            interaction?.failed();
            showActionError(form);
        } finally {
            form.dataset.liveSubmitting = "false";
        }
    };

    const bindConflictSafeForms = (root, refresh) => {
        root.addEventListener("input", markDirtyInput);
        root.addEventListener("change", markDirtyInput);
        root.addEventListener("submit", (event) => {
            const form = event.target instanceof HTMLFormElement ? event.target : null;
            if (!form?.matches("[data-live-action]")) {
                return;
            }
            event.preventDefault();
            submitLiveForm(form, refresh);
        });
    };

    window.NeoLiveUpdates = Object.freeze({
        watch, active, displayed,
        insidePhysicalSort,
        nextPhysicalOpening,
        create: (options) => new LiveUpdateController(options),
        inactivityTimeoutMs: INACTIVITY_TIMEOUT_MS,
        reconcileRows,
        bindConflictSafeForms,
        bindAlertTrays: (...args) => window.NeoSharedAlerts.bindAlertTrays(...args),
        reconcileAlertTrays: (...args) => window.NeoSharedAlerts.reconcileAlertTrays(...args),
    });
})();
