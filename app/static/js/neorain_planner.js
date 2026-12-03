(() => {
    const root = document.querySelector(".rain-planner");
    const status = root.querySelector("[data-neorain-refresh-status]");
    root.addEventListener("submit", async event => {
        const form = event.target.closest("[data-planner-ack]");
        if (!form) return;
        event.preventDefault();
        const button = form.querySelector("button");
        if (button.disabled) return;
        button.disabled = true;
        const submittedRevision = form.elements.fuel_revision.value;
        try {
            const response = await fetch(form.action, {method:"POST", body:new FormData(form),
                credentials:"same-origin", headers:{Accept:"application/json"}});
            if (response.redirected || [401,403].includes(response.status)) {
                root.querySelector("[data-neorain-live-content]").replaceChildren();
                throw new Error("Assignment access changed. Reopen Load Planner.");
            }
            if (!response.ok) throw new Error("Acknowledgment was not confirmed. Refresh to check your assignment and fuel.");
            const result = await response.json();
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
            status.hidden = true;
        } catch (error) {
            status.textContent = error.message;
            status.hidden = false;
        } finally {
            button.disabled = false;
        }
    });
})();
