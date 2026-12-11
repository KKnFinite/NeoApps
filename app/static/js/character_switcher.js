(() => {
    "use strict";

    const selector = "details:is([data-header-disclosure], [data-character-switcher], [data-my-alerts-tray], [data-scope-picker])";
    const menus = [...document.querySelectorAll(selector)];
    const visible = menu => menu.getClientRects().length > 0;
    const summary = menu => menu.querySelector(":scope > summary");
    const choices = menu => [...menu.querySelectorAll(":scope > .neo-header-panel :is(a[href], button:not([disabled])), :scope > .character-switcher-panel a[href]")];

    function fitPanel(menu) {
        const panel = menu.querySelector(":scope > :is(.character-switcher-panel, .neo-header-panel, .motherbrain-alert-panel)");
        if (!menu.open || !panel?.getClientRects().length) return;
        const [shift, height] = panel.classList.contains("character-switcher-panel")
            ? ["--character-switcher-shift", "--character-switcher-height"]
            : ["--neo-header-shift", "--neo-header-max-height"];
        panel.style.removeProperty(shift);
        const {left, width, top} = panel.getBoundingClientRect();
        const edge = 8;
        const viewport = document.documentElement;
        const target = Math.max(edge, Math.min(left, viewport.clientWidth - width - edge));
        panel.style.setProperty(shift, `${target - left}px`);
        panel.style.setProperty(height, `${Math.max(0, viewport.clientHeight - top - edge)}px`);
    }

    for (const menu of menus) {
        menu.addEventListener("toggle", () => {
            if (!menu.open || !visible(menu)) return;
            for (const peer of menus) {
                if (peer !== menu) peer.open = false;
            }
            fitPanel(menu);
        });
        menu.addEventListener("focusout", event => {
            if (event.relatedTarget && !menu.contains(event.relatedTarget)) menu.open = false;
        });
        menu.addEventListener("keydown", event => {
            const keys = ["ArrowDown", "ArrowUp", "Home", "End"];
            if (!keys.includes(event.key) || (!menu.open && keys.indexOf(event.key) > 1)) return;
            const items = choices(menu);
            if (!items.length) return;
            event.preventDefault();
            menu.open = true;
            fitPanel(menu);
            const current = items.indexOf(document.activeElement);
            const index = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 :
                event.key === "ArrowDown" ? (current + 1) % items.length :
                current <= 0 ? items.length - 1 : current - 1;
            items[index].focus();
        });
    }

    document.addEventListener("click", event => {
        for (const menu of menus) {
            if (!menu.contains(event.target)) menu.open = false;
        }
    });
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented) return;
        const menu = menus.find(item => item.open && visible(item));
        if (!menu) return;
        event.preventDefault();
        menu.open = false;
        summary(menu)?.focus();
    });
    window.addEventListener("resize", () => menus.forEach(fitPanel));

    // A normal link still works without storage. Only the signed visit is added,
    // and the destination rechecks current app, node and Sort authority.
    for (const link of document.querySelectorAll("[data-app-destination]")) {
        const destination = new URL(link.href);
        const user = link.closest("[data-navigation-user]").dataset.navigationUser;
        const withVisit = () => {
            try {
                const visit = localStorage.getItem(`neoapps.navigation.visit:${user}:${link.dataset.appDestination}`);
                if (visit) destination.searchParams.set("visit", visit);
                else destination.searchParams.delete("visit");
                link.href = destination.href;
            } catch (_error) { /* Optional client preference. */ }
        };
        withVisit();
        link.addEventListener("pointerdown", withVisit);
        link.addEventListener("click", withVisit);
    }
})();
