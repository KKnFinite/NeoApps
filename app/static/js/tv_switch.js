(() => {
    "use strict";
    const toolbar = document.querySelector("[data-tv-switch]");
    if (!toolbar) return;
    const embedded = window.frameElement?.classList.contains("neo-tv-frame");
    const host = embedded ? parent : window;
    const owner = host.document;
    const button = toolbar.querySelector("[data-tv-fullscreen]");
    const sync = () => {
        button.hidden = !owner.fullscreenEnabled || Boolean(owner.fullscreenElement);
    };
    const requestFullscreen = () => {
        if (owner.fullscreenEnabled && !owner.fullscreenElement) {
            owner.documentElement.requestFullscreen().then(sync).catch(() => {
                button.textContent = "Retry fullscreen";
            });
        }
    };
    sync();
    document.addEventListener("fullscreenchange", sync);
    window.addEventListener("pageshow", sync);
    button.addEventListener("click", requestFullscreen);

    let frame;
    function display(url, label) {
        if (new URL(url).origin !== location.origin) return;
        if (!frame) {
            window.dispatchEvent(new Event("neo-tv:leaving"));
            document.head.append(document.querySelector("[data-tv-styles]"));
            window.dispatchEvent(new Event("neo-tv:hosting"));
            document.body.className = "";
        }
        history.pushState({neoTvDisplay: true}, "", url);
        // Destroy the previous browsing context before starting the authorized GET.
        frame = document.createElement("iframe");
        frame.className = "neo-tv-frame";
        frame.title = label;
        frame.src = url;
        document.body.replaceChildren(frame);
        document.title = label;
    }
    if (!embedded) {
        window.addEventListener("popstate", event => {
            if (frame || event.state?.neoTvDisplay) location.reload();
        });
        document.addEventListener("neo-tv:switch", event => {
            if (event.target === frame) display(event.detail.href, event.detail.label);
        });
        document.addEventListener("fullscreenchange", () => {
            if (frame && !document.fullscreenElement) {
                const control = frame.contentDocument?.querySelector(".ucc-tv-exit, .rd-tv [data-tv]");
                control?.click();
                if (!control) {
                    const url = new URL(location.href);
                    url.searchParams.delete("tv");
                    location.replace(url);
                }
            }
        });
    } else {
        document.addEventListener("click", event => {
            if (!event.target.closest("[data-ucc-tv-exit], .rd-tv [data-tv]")) return;
            const url = new URL(location.href);
            url.searchParams.delete("tv");
            host.location.replace(url);
        }, true);
    }
    toolbar.addEventListener("click", event => {
        const link = event.target.closest("[data-tv-destination]");
        if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
            event.altKey || event.shiftKey || (!embedded && window !== top)) return;
        event.preventDefault();
        requestFullscreen();
        if (embedded) {
            window.frameElement.dispatchEvent(new host.CustomEvent("neo-tv:switch", {
                bubbles: true, detail: {href: link.href, label: link.textContent}
            }));
        } else {
            display(link.href, link.textContent);
        }
    });
})();
