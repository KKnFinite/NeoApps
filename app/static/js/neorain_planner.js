(() => {
    const root = document.querySelector(".rain-planner");
    const status = root.querySelector("[data-neorain-refresh-status]");
    root.addEventListener("submit", async event => {
        const form = event.target.closest("[data-planner-ack]");
        if (!form) return;
        event.preventDefault();
        const button = form.querySelector("button");
        const feedback = form.querySelector("[data-planner-ack-feedback]");
        const show = window.NeoFormFeedback.status;
        if (button.disabled) return;
        button.disabled = true;
        form.dataset.neorainPlannerAckSaving = "true";
        show(feedback, "Saving…");
        const submittedRevision = form.elements.fuel_revision.value;
        try {
            const response = await fetch(form.action, {method:"POST", body:new FormData(form),
                credentials:"same-origin", headers:{Accept:"application/json"}});
            if (response.redirected || [401,403].includes(response.status)) {
                root.querySelector("[data-neorain-live-content]").replaceChildren();
                throw new Error("Assignment access changed. Reopen Load Planner.");
            }
            const result = await response.json().catch(() => ({}));
            if (!response.ok || !result.ok) throw new Error(result.error || "Acknowledgment was not confirmed. Check your assignment and fuel before retrying.");
            if (!form.isConnected || !result.ok || form.elements.fuel_revision.value !== submittedRevision) return;
            form.elements.fuel_revision.value = result.fuel_revision;
            form.elements.acknowledged.value = String(!result.acknowledged);
            button.setAttribute("aria-pressed", String(result.acknowledged));
            button.textContent = result.acknowledged ? "ACK ✓" : "ACK";
            for (const cell of form.closest("tr").cells) {
                if (["Neo Fuel", "Center Fuel", "Fuel ACK"].includes(cell.dataset.label))
                    cell.classList.toggle("rain-fuel-pending", !result.acknowledged);
            }
            root.dispatchEvent(new Event("neorain:revision"));
            show(feedback, result.acknowledged ? "Fuel review acknowledged." : "Fuel acknowledgment cleared.", "success");
            status.hidden = true;
        } catch (error) {
            show(form.isConnected ? feedback : status, error.message, "error");
        } finally {
            delete form.dataset.neorainPlannerAckSaving;
            button.disabled = false;
        }
    });
})();
