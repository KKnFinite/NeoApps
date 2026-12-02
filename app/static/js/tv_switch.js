(() => {
    "use strict";
    const toolbar = document.querySelector("[data-tv-switch]");
    if (!toolbar) return;

    const fullscreen = toolbar.querySelector("[data-tv-fullscreen]");
    const target = document.documentElement;
    const sync = () => {
        fullscreen.hidden = !document.fullscreenEnabled || Boolean(document.fullscreenElement);
    };
    sync();
    document.addEventListener("fullscreenchange", sync);
    window.addEventListener("pageshow", sync);
    fullscreen.addEventListener("click", async () => {
        try {
            await target.requestFullscreen();
            fullscreen.textContent = "Fullscreen";
        } catch (_) {
            fullscreen.textContent = "Retry fullscreen";
        }
    });
    toolbar.addEventListener("click", event => {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
            event.altKey || event.shiftKey || !event.target.closest("[data-tv-destination]")) return;
        // Follow the real link and let the target's normal route authorize the
        // new document. Pause the outgoing screen before navigation starts.
        window.dispatchEvent(new Event("neo-tv:leaving"));
    });
})();
