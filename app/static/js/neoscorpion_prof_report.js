(() => {
    "use strict";
    document.querySelector("[data-prof-copy]")?.addEventListener("click", async () => {
        const status = document.querySelector("[data-prof-copy-status]");
        try {
            await navigator.clipboard.writeText(document.querySelector("[data-prof-copy-text]").value);
            window.NeoFormFeedback.status(status, "Copied", "success");
        } catch (_) {
            window.NeoFormFeedback.status(status, "Copy unavailable. Use CSV download.", "error");
        }
    });
})();
