(() => {
    "use strict";
    const root = document.querySelector("[data-raiden]");
    if (!root) return;
    const one = selector => root.querySelector(selector);
    const all = selector => Array.from(root.querySelectorAll(selector));
    const board = one("[data-board]");
    const pref = key => {
        try { return localStorage.getItem("neoapps.raiden." + key); } catch (_) { return null; }
    };
    const remember = (key, value) => {
        try { localStorage.setItem("neoapps.raiden." + key, value); } catch (_) { /* Device storage is optional. */ }
    };
    const marker = document.createComment("NeoRaiden workspace");
    const tvButton = one("[data-tv]");
    const fullscreenTarget = document.documentElement;
    let tv = false, nativeFullscreen = false, entering = false, leaving = false;
    let normalTheme = pref("theme") || "dark";
    let search = "", mobileView = "arrivals", remembered = null, priorScroll = 0, resizeFrame = 0;
    let touching = false, touchScrollUntil = 0;
    // On iOS the page can keep moving after touchend. Extend the guard
    // during momentum without scheduling any background work.
    const markTouchScroll = () => { touchScrollUntil = performance.now() + 250; };
    window.addEventListener("scroll", () => {
        if (touching || performance.now() < touchScrollUntil) markTouchScroll();
    }, {passive:true});
    for (const type of ["touchstart", "touchend", "touchcancel"]) {
        document.addEventListener(type, event => {
            touching = event.touches.length > 0;
            markTouchScroll();
        }, {passive:true});
    }
    function applyTheme(theme) {
        root.dataset.theme = theme;
        const button = one("[data-theme-toggle]");
        button.textContent = theme === "dark" ? "Light" : "Dark";
        button.setAttribute("aria-label", button.textContent + " theme");
        button.setAttribute("aria-pressed", String(theme === "light"));
    }
    function showMobileView(direction) {
        const groups = one(".rd-mission-groups");
        if (!groups) return;
        mobileView = direction;
        groups.dataset.mobileView = direction;
        for (const button of all("[data-show-missions]"))
            button.setAttribute("aria-pressed", String(button.dataset.showMissions === direction));
    }
    function updateContext() {
        const sort = one("[data-sort-context]")?.dataset.sortContext;
        const context = one("[data-tv-context]");
        context.textContent = context.dataset.gateway + (sort ? " · " + sort : "");
        one("[data-current-sort]").textContent = "Current Sort" + (sort && one("[data-current-sort]").selected ? " · " + sort : "");
        one("[data-search]").hidden = !sort;
    }
    function normalView(followMatch = false) {
        const input = one("[data-search]");
        if (input && input.value !== search) input.value = search;
        const term = search.trim().toLocaleLowerCase();
        const rows = all("[data-mission]");
        for (const row of rows) {
            row.hidden = !!term && !row.textContent.toLocaleLowerCase().includes(term);
        }
        const visible = new Set(rows.filter(row => !row.hidden).map(row => row.dataset.mission));
        for (const row of all("[data-paired-mission]")) row.hidden = !visible.has(row.dataset.pairedMission);
        const matches = [];
        for (const group of all("[data-mission-group]")) {
            const hasMatch = !!group.querySelector("[data-mission]:not([hidden])");
            group.querySelector("[data-empty]").hidden = hasMatch;
            if (hasMatch) matches.push(group.dataset.missionGroup);
        }
        showMobileView(followMatch && matches.length === 1 ? matches[0] : mobileView);
    }
    function capture() {
        return {
            searchFocus: document.activeElement === one("[data-search]"),
            caret: one("[data-search]")?.selectionStart,
        };
    }
    function restore(state) {
        normalView();
        if (!state) return;
        const input = one("[data-search]");
        if (state.searchFocus && input) {
            input.focus({preventScroll:true});
            input.setSelectionRange(state.caret, state.caret);
        }
    }
    function syncRows(body, incoming) {
        // Each table is a separate projection of canonical mission IDs.
        const key = row => row.dataset.mission ?? row.dataset.pairedMission;
        const rows = new Map(Array.from(body.rows, row => [key(row), row]));
        const keys = new Set(Array.from(incoming.rows, key));
        for (const [id, row] of rows) if (!keys.has(id)) row.remove();
        let cursor = body.firstElementChild;
        for (const next of incoming.rows) {
            const row = rows.get(key(next));
            if (!row) {
                body.insertBefore(next.cloneNode(true), cursor);
                continue;
            }
            if (row !== cursor) {
                if (body.moveBefore) body.moveBefore(row, cursor);
                else body.insertBefore(row, cursor);
            }
            syncNode(row, next);
            cursor = row.nextElementSibling;
        }
    }
    function syncNode(node, next) {
        if (node.isEqualNode(next)) return;
        if (node.nodeType !== Node.ELEMENT_NODE) {
            node.nodeValue = next.nodeValue;
            return;
        }
        for (const name of node.getAttributeNames()) {
            if (!next.hasAttribute(name)) node.removeAttribute(name);
        }
        for (const {name, value} of next.attributes) {
            if (node.getAttribute(name) !== value) node.setAttribute(name, value);
        }
        if (node.matches(".rd-missions > tbody")) {
            syncRows(node, next);
            return;
        }
        syncChildren(node, next);
    }
    function syncChildren(node, next) {
        // Non-mission cells and summaries are read-only server-rendered markup.
        for (const [index, child] of next.childNodes.entries()) {
            const current = node.childNodes[index];
            if (!current) node.append(child.cloneNode(true));
            else if (current.nodeName === child.nodeName) syncNode(current, child);
            else current.replaceWith(child.cloneNode(true));
        }
        while (node.childNodes.length > next.childNodes.length) node.lastChild.remove();
    }
    function updateMobileBoard(html) {
        const template = document.createElement("template");
        template.innerHTML = html;
        const incoming = template.content;
        const groups = incoming.querySelector(".rd-mission-groups");
        if (groups) groups.dataset.mobileView = mobileView;
        const anchors = [];
        const top = window.visualViewport?.offsetTop || 0;
        // A short list can reach its scroll limit with the tabs still visible.
        // Preserve nearby rows when the list occupies most of the viewport,
        // but don't follow a flight across the board while reading the summary.
        const height = window.visualViewport?.height || window.innerHeight;
        const tabsBottom = one(".rd-mobile-views")?.getBoundingClientRect().bottom;
        const inList = tabsBottom <= top + height / 3;
        if (inList && !touching && performance.now() >= touchScrollUntil && window.scrollY > 0) {
            const bottom = top + height;
            for (const row of board.querySelectorAll(".rd-mission")) {
                const rect = row.getBoundingClientRect();
                if (rect.height && rect.bottom > top && rect.top < bottom) anchors.push([row, rect.top]);
            }
        }
        syncChildren(board, incoming);
        normalView();
        // A reorder or a changed summary can move the viewport's first flight.
        // Skip removed flights and never reposition an active touch gesture.
        const anchor = anchors.find(([row]) => row.isConnected && row.getClientRects().length);
        if (anchor) {
            const [row, previousTop] = anchor;
            const rect = row.getBoundingClientRect();
            const delta = rect.top - previousTop;
            if (tabsBottom > top && Math.abs(delta) > rect.height + 1) return;
            if (Math.abs(delta) > 1) window.scrollBy(0, delta);
        }
    }
    function notice(message) {
        const status = one("[data-tv-notice]");
        status.textContent = message;
        status.hidden = !message;
    }
    function exitTV(message = "") {
        tv = false;
        if (document.fullscreenElement === fullscreenTarget) {
            document.exitFullscreen().catch(() => {});
        }
        nativeFullscreen = false;
        if (root.hasAttribute("data-tv-on-load")) {
            const url = new URL(location.href);
            url.searchParams.delete("tv");
            history.replaceState(history.state, "", url);
            root.removeAttribute("data-tv-on-load");
        }
        document.body.classList.remove("rd-projecting");
        root.classList.remove("rd-tv");
        marker.replaceWith(root);
        tvButton.textContent = "TV Mode";
        tvButton.setAttribute("aria-pressed", "false");
        applyTheme(normalTheme);
        restore(remembered);
        window.scrollTo(0, priorScroll);
        tvButton.focus({preventScroll:true});
        notice(message);
    }
    function fitTV() {
        if (!tv || entering || leaving) return;
        for (const group of all("[data-mission-group]")) {
            const rows = group.querySelectorAll("[data-mission]");
            for (const row of rows) row.hidden = false;
            group.querySelector("[data-empty]").hidden = rows.length > 0;
        }
        const tables = all(".rd-missions:not(.rd-paired)");
        const overflows = () => root.scrollHeight > root.clientHeight + 1 ||
            root.scrollWidth > root.clientWidth + 1 ||
            tables.some(table => table.getBoundingClientRect().width > table.parentElement.clientWidth + 1);
        if (tables.length) {
            // Keep the existing font fit. Extra spacing can affect capacity,
            // but must not cause the mission text to shrink.
            root.classList.add("rd-measuring-tv");
            try {
                const rowCount = Math.max(...tables.map(table => table.rows.length));
                const available = root.clientHeight - tables[0].getBoundingClientRect().top - 4;
                const preferred = Math.min(24, window.innerHeight * .016);
                const size = Math.min(preferred, available / (rowCount * 1.25));
                let font = Math.max(10, Math.floor(size * 4) / 4);
                root.style.setProperty("--rd-row-font", font + "px");
                while (font > 10 && overflows()) {
                    font -= .25;
                    root.style.setProperty("--rd-row-font", font + "px");
                }
            } finally {
                root.classList.remove("rd-measuring-tv");
            }
        }
        if (overflows()) {
            exitTV("TV Mode cannot fit every flight legibly at this display size. All flights are available in the workspace.");
        }
    }
    function scheduleFit() {
        cancelAnimationFrame(resizeFrame);
        if (tv && window.NeoLiveUpdates.displayed(root)) resizeFrame = requestAnimationFrame(fitTV);
    }
    window.NeoLiveUpdates.watch(root, scheduleFit, {physical:false, local:true});
    async function changeMode() {
        if (entering) return;
        if (tv) { exitTV(); return; }
        entering = true;
        try {
            await fullscreenTarget.requestFullscreen();
            nativeFullscreen = document.fullscreenElement === fullscreenTarget;
        } catch (_) {
            nativeFullscreen = false;
        }
        if (!nativeFullscreen) {
            entering = false;
            notice("TV Mode requires browser fullscreen. Allow fullscreen and try again.");
            return;
        }
        showTV();
        tvButton.focus({preventScroll:true});
    }
    function showTV() {
        remembered = capture();
        priorScroll = window.scrollY;
        root.before(marker);
        document.body.append(root);
        tv = true;
        root.classList.add("rd-tv");
        document.body.classList.add("rd-projecting");
        tvButton.textContent = "Exit TV Mode";
        tvButton.setAttribute("aria-pressed", "true");
        applyTheme(pref("tv.theme") || root.dataset.theme);
        notice("");
        entering = false;
        fitTV();
    }
    root.addEventListener("click", event => {
        const button = event.target.closest("button");
        if (!button) return;
        if (button.hasAttribute("data-tv")) changeMode();
        if (button.hasAttribute("data-show-missions")) showMobileView(button.dataset.showMissions);
        if (button.hasAttribute("data-theme-toggle")) {
            applyTheme(root.dataset.theme === "dark" ? "light" : "dark");
            if (!tv) normalTheme = root.dataset.theme;
            remember(tv ? "tv.theme" : "theme",root.dataset.theme);
        }
    });
    root.addEventListener("input", event => {
        if (event.target.matches("[data-search]")) { search = event.target.value; normalView(!!search.trim()); }
    });
    document.addEventListener("keydown", event => { if (tv && !leaving && event.key === "Escape") exitTV(); });
    document.addEventListener("fullscreenchange", () => {
        if (!tv || leaving) return;
        if (document.fullscreenElement === fullscreenTarget) nativeFullscreen = true;
        else if (nativeFullscreen) exitTV();
    });
    window.addEventListener("neo-tv:leaving", () => { leaving = true; });
    window.addEventListener("pageshow", event => {
        touching = false;
        if (event.persisted && leaving && root.isConnected) {
            leaving = false;
            nativeFullscreen = document.fullscreenElement === fullscreenTarget;
            scheduleFit();
        }
    });
    const observer = new ResizeObserver(scheduleFit);
    observer.observe(root);
    observer.observe(one("[data-stale]"));
    root.addEventListener("raiden:updated", event => {
        const mobileBoard = !tv && one(".rd-mobile-views")?.getClientRects().length;
        if (typeof event.detail === "string") {
            if (mobileBoard) updateMobileBoard(event.detail);
            else board.innerHTML = event.detail;
        }
        updateContext();
        document.dispatchEvent(new Event("weather:updated"));
        if (tv) fitTV();
        else if (!mobileBoard) normalView();
    });
    applyTheme(normalTheme);
    updateContext();
    normalView();
    if (root.hasAttribute("data-tv-on-load")) showTV();
})();
