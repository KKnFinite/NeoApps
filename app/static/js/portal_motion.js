(() => {
    const button = document.querySelector(".portal-topbar .portal-motion");
    const launcher = document.querySelector(".portal-launcher");
    if (!button || !launcher) return;
    let paused = false;
    function sync() {
        launcher.toggleAttribute("data-still", paused || document.hidden);
        button.setAttribute("aria-pressed", String(paused));
        button.title = paused ? "Resume animation" : "Pause animation";
    }
    button.addEventListener("click", () => { paused = !paused; sync(); });
    document.addEventListener("visibilitychange", sync);
    sync();
    button.hidden = false;
})();
