(() => {
    "use strict";

    const root = document.querySelector("[data-fueling-board-live]");
    if (!root || !window.NeoLiveUpdates) return;

    const revisionUrl = root.dataset.revisionUrl;
    const panelUrl = root.dataset.panelUrl;
    const intervalMs = Number(root.dataset.refreshIntervalMs || 0);
    const status = root.querySelector("[data-fueling-board-refresh-status]");
    let operationId = root.dataset.operationId || "none";
    let revision = Number(root.dataset.revision || 0);
    let roster = root.dataset.sortMissionsRevision || '';
    let panelDigest = '';
    let selectionChanged = false;

    const fingerprint = (payload) => ({
        operationId: payload.operation_id == null ? "none" : String(payload.operation_id),
        revision: Number(payload.revision || 0),
        roster: payload.sort_missions_revision || '',
    });

    const reconcile = (nextPanel, sameSort) => {
        const currentPanel = root.querySelector("[data-fueling-board-panel]");
        const currentList = currentPanel?.querySelector("[data-board-list]");
        const nextList = nextPanel?.querySelector("[data-board-list]");
        if (!currentList || !nextList) throw new Error("Fueling Board panel is unavailable.");

        const scrollX = window.scrollX;
        const scrollY = window.scrollY;
        const currentHead = currentPanel.querySelector(".neoscorpion-panel-head");
        const nextHead = nextPanel.querySelector(".neoscorpion-panel-head");
        if (currentHead && nextHead && currentHead.innerHTML !== nextHead.innerHTML) {
            currentHead.replaceWith(nextHead);
        }

        const key = card => card.dataset.boardWorkKey || card.dataset.boardAssignmentId;
        const selector = ":scope > [data-board-work-key], :scope > [data-board-assignment-id]";
        const existing = new Map(Array.from(currentList.querySelectorAll(selector))
            .map((card) => [key(card), card]));
        const desired = Array.from(nextList.querySelectorAll(selector));
        const nextIds = new Set(desired.map(key));
        existing.forEach((card, id) => { if (!nextIds.has(id)) card.remove(); });
        currentList.querySelector("[data-board-empty]")?.remove();

        desired.forEach((nextCard, index) => {
            const id = key(nextCard);
            let card = existing.get(id);
            // Refresh work, but never replace a driver's unsaved selection.
            const editing = id === "driver-controls" && card?.querySelector(
                "[data-driver-form][data-driver-dirty='true'], [data-driver-form][data-driver-saving='true']");
            if (id === "driver-controls" && card && !editing && sameSort) {
                const management = nextCard.querySelector(".neoscorpion-driver-management");
                if (management) management.open = card.querySelector(".neoscorpion-driver-management")?.open === true;
                for (const selector of ["[data-driver-form]:not([data-driver-management])", "[data-driver-management]"]) {
                    const receipt = card.querySelector(selector)?.querySelector("[data-driver-save-status]:not([hidden])");
                    if (receipt && ["success", "info"].includes(receipt.dataset.feedbackState)) {
                        nextCard.querySelector(selector)?.querySelector("[data-driver-save-status]")?.replaceWith(receipt.cloneNode(true));
                    }
                }
            }
            if (card && !editing && !card.isEqualNode(nextCard)) {
                card.replaceWith(nextCard);
                card = nextCard;
            } else if (!card) {
                card = nextCard;
            }
            if (currentList.children[index] !== card) {
                currentList.insertBefore(card, currentList.children[index] || null);
            }
        });
        if (!desired.length) {
            const empty = nextList.querySelector("[data-board-empty]");
            if (empty) currentList.appendChild(empty);
        }
        window.requestAnimationFrame(() => window.scrollTo(scrollX, scrollY));
    };

    const poll = async (force = false, cycle = null) => {
        const revisionResponse = await (window.NeoLiveRevision?.revision || fetch)(revisionUrl, {
            manual: force === true,
            signal: cycle?.signal, cache: "no-store", credentials: "same-origin", headers: {Accept: "application/json"},
        }, intervalMs, operationId);
        const latest = await revisionResponse.json().catch(() => ({}));
        if (!revisionResponse.ok || latest.ok !== true) throw new Error("Fueling Board status unavailable.");
        const observed = fingerprint(latest);
        if (!force && !cycle.current()) return;
        if (!force && !selectionChanged && observed.operationId === operationId && observed.revision === revision && observed.roster === roster) return;

        const panelResponse = await (window.NeoLiveRevision?.fetch || fetch)(panelUrl, {
            signal: cycle?.signal, cache: "no-store", credentials: "same-origin", headers: {Accept: "application/json",
                'X-Neo-Panel-Digest': force === true ? '' : panelDigest},
        });
        const payload = await panelResponse.json().catch(() => ({}));
        if (!panelResponse.ok || payload.ok !== true) throw new Error("Fueling Board update unavailable.");
        if (!force && !cycle.current()) return;
        const incoming = fingerprint(payload);
        // A transaction may advance between the lightweight poll and the panel GET.
        // Never render an older same-sort panel over an already observed revision.
        if (incoming.operationId !== observed.operationId || incoming.revision < observed.revision) return;
        if (incoming.operationId === operationId && incoming.revision < revision) return;
        if (payload.unchanged !== true) {
            const template = document.createElement("template");
            template.innerHTML = String(payload.html || "").trim();
            reconcile(template.content.querySelector("[data-fueling-board-panel]"), incoming.operationId === operationId);
        }
        // A deferred driver draft has not applied the entire server panel.
        panelDigest = root.querySelector('[data-driver-dirty="true"], [data-driver-saving="true"]')
            ? '' : (payload.panel_digest || '');
        selectionChanged = false;
        operationId = incoming.operationId;
        revision = incoming.revision;
        roster = incoming.roster;
        root.dataset.operationId = operationId === "none" ? "" : operationId;
        root.dataset.revision = String(revision);
    };

    if (root.hasAttribute?.("data-truck-driver")) {
        document.addEventListener("neoscorpion:driver-selection-saved", () => {
            if (!window.NeoLiveUpdates.displayed(root)) {
                panelDigest = "";
                selectionChanged = true;
                return;
            }
            poll(true).catch(() => {
                if (status) status.textContent = "Live refresh unavailable; refresh to verify your truck selection.";
            });
        });
    }

    if (Number.isFinite(intervalMs) && intervalMs >= 5000) {
        const controller = window.NeoLiveUpdates.create({
            root,
            intervalMs,
            immediate: false,
            continuousWhileVisible: true,
            statusElement: status,
            poll: cycle => poll(false, cycle),
        });
        controller.setServerStatus({auto_refresh_enabled: true});
    }
})();
