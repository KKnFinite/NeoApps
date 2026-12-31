(() => {
    "use strict";

    const root = document.querySelector("[data-subzero-ucc]");
    if (!root) return;
    root.dataset.uccInlineReady = 'true';

    let forms = Array.from(root.querySelectorAll("[data-ucc-assignment-form]"));
    const dialog = root.querySelector("[data-ucc-move-dialog]");
    let pendingForm = null;

    const weather = root.querySelector(".neosubzero-weather");
    // Live fragments replace the forecast, but keep the working board header.
    const weatherToggle = weather?.querySelector("[data-ucc-weather-toggle]");
    weatherToggle?.addEventListener("click", () => {
        weatherToggle.setAttribute("aria-expanded", String(weatherToggle.getAttribute("aria-expanded") !== "true"));
    });

    // Presentation only: the same server-rendered physical ramp is used at
    // every width. Nothing here predicts movement or changes operational data.
    let mobileView = root.dataset.uccMobileView === "ramp" ? "ramp" : "staffing";
    let mobileRamp = root.dataset.uccSelectedRamp || "Alpha";
    const applyMobileView = ({persist = false} = {}) => {
        const ramps = Array.from(root.querySelectorAll("[data-ucc-ramp]"));
        if (ramps.length && !ramps.some((ramp) => ramp.dataset.uccRamp === mobileRamp)) {
            mobileRamp = ramps[0].dataset.uccRamp;
        }
        root.dataset.uccMobileView = mobileView;
        root.dataset.uccSelectedRamp = mobileRamp;
        ramps.forEach((ramp) => ramp.classList.toggle("is-mobile-selected", ramp.dataset.uccRamp === mobileRamp));
        root.querySelectorAll("[data-ucc-view]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.uccView === mobileView)));
        root.querySelectorAll("[data-ucc-ramp-select]").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.uccRampSelect === mobileRamp)));
        const back = root.querySelector("[data-ucc-back-coordinator]");
        if (back) {
            const url = new URL(back.href, window.location.origin);
            url.searchParams.set("ramp", mobileRamp);
            back.href = url.href;
        }
        if (persist) {
            // Only view selectors enter the URL; no personnel, payload or draft.
            const url = new URL(window.location.href);
            url.searchParams.set("view", mobileView);
            url.searchParams.set("ramp", mobileRamp);
            window.history.replaceState(null, "", url);
        }
    };
    applyMobileView();

    const frostExplanationToggle = weather?.querySelector("[data-frost-explanation-toggle]");
    const applyFrostExplanations = (enabled) => {
        if (!weather || !frostExplanationToggle) return;
        weather.dataset.frostExplanations = enabled ? "on" : "off";
        frostExplanationToggle.setAttribute("aria-pressed", enabled ? "true" : "false");
        frostExplanationToggle.textContent = `WHY ${enabled ? "ON" : "OFF"}`;
        weather.querySelectorAll(".is-frost-reason").forEach((element) => {
            element.hidden = !enabled;
        });
    };
    let frostExplanationsEnabled = weather?.dataset.frostExplanations !== "off";
    applyFrostExplanations(frostExplanationsEnabled);
    frostExplanationToggle?.addEventListener("click", async () => {
        const previous = frostExplanationsEnabled;
        const requested = !previous;
        frostExplanationToggle.disabled = true;
        applyFrostExplanations(requested);
        try {
            const response = await fetch(weather.dataset.frostExplanationPreferenceUrl, {
                method: "POST",
                credentials: "same-origin",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({enabled: requested}),
            });
            const payload = await response.json();
            if (!response.ok || payload.ok !== true) throw new Error(payload.error || "Save failed");
            frostExplanationsEnabled = payload.enabled === true;
            applyFrostExplanations(frostExplanationsEnabled);
        } catch (_error) {
            frostExplanationsEnabled = previous;
            applyFrostExplanations(previous);
            frostExplanationToggle.title = "Frost explanation preference could not be saved.";
        } finally {
            frostExplanationToggle.disabled = false;
        }
    });

    // TV mode is deliberately device-local: it changes only this display's
    // presentation and must never affect another operator's UCC workspace.
    const tvEnter = root.querySelector("[data-ucc-tv-enter]");
    const tvExit = root.querySelector("[data-ucc-tv-exit]");
    const tvStorageKey = "neoapps.neosubzero.ucc.tv-mode";
    const tvDesktop = window.matchMedia("(min-width:901px)");
    const cursorIdleMs = 3000;
    // TV projects its wallboard next to the hidden working board.
    const liveRoot = root.closest(".ucc-board-viewport") || root;
    let tvMode = false;
    let leaving = false;
    let cursorTimer = null;
    let syncRefreshMode = () => {};

    const readTvMode = () => {
        try {
            return window.localStorage.getItem(tvStorageKey) === "1";
        } catch (_error) {
            return false;
        }
    };
    const persistTvMode = (enabled) => {
        try {
            if (enabled) window.localStorage.setItem(tvStorageKey, "1");
            else window.localStorage.removeItem(tvStorageKey);
        } catch (_error) {
            // TV mode still works for this page when device storage is unavailable.
        }
    };
    const clearCursorTimer = () => {
        if (cursorTimer) window.clearTimeout(cursorTimer);
        cursorTimer = null;
    };
    const showCursor = () => document.body.classList.remove("neosubzero-ucc-tv-cursor-hidden");
    const scheduleCursorHide = () => {
        clearCursorTimer();
        showCursor();
        if (!tvMode || !window.NeoLiveUpdates?.active(liveRoot)) return;
        cursorTimer = window.setTimeout(() => {
            if (tvMode && window.NeoLiveUpdates.active(liveRoot)) document.body.classList.add("neosubzero-ucc-tv-cursor-hidden");
        }, cursorIdleMs);
    };
    const applyTvMode = (enabled, {persist = true} = {}) => {
        const modeChanged = tvMode !== enabled;
        tvMode = enabled;
        root.classList.toggle("is-tv-mode", enabled);
        document.body.classList.toggle("neosubzero-ucc-tv-mode", enabled);
        tvEnter?.toggleAttribute("hidden", enabled);
        tvExit?.toggleAttribute("hidden", !enabled);
        if (persist) persistTvMode(enabled);
        if (enabled) scheduleCursorHide();
        else {
            clearCursorTimer();
            showCursor();
        }
        if (modeChanged) syncRefreshMode();
    };
    const requestTvFullscreen = () => {
        const fullscreenTarget = document.documentElement;
        if (typeof fullscreenTarget.requestFullscreen !== "function") return;
        fullscreenTarget.requestFullscreen().catch(() => {
            // Browser fullscreen is optional; retain the app-level wall-board.
        });
    };
    tvEnter?.addEventListener("click", () => {
        if (!tvDesktop.matches) return;
        applyTvMode(true);
        requestTvFullscreen();
    });
    tvExit?.addEventListener("click", () => {
        if (root.hasAttribute("data-tv-on-load")) {
            const url = new URL(window.location.href);
            url.searchParams.delete("tv");
            window.history.replaceState(window.history.state, "", url);
            root.removeAttribute("data-tv-on-load");
        }
        applyTvMode(false);
        if (document.fullscreenElement && typeof document.exitFullscreen === "function") {
            document.exitFullscreen().catch(() => {});
        }
    });
    document.addEventListener("fullscreenchange", () => {
        // Esc/browser exit from the user-initiated native fullscreen restores
        // the ordinary UCC chrome as well.
        if (tvMode && !leaving && !document.fullscreenElement) tvExit?.click();
    });
    ["pointermove", "pointerdown", "touchstart", "keydown"].forEach((eventName) => {
        document.addEventListener(eventName, () => {
            if (tvMode) scheduleCursorHide();
        }, {passive: eventName !== "keydown"});
    });
    const directTv = tvDesktop.matches && root.hasAttribute("data-tv-on-load");
    if (tvDesktop.matches && (directTv || readTvMode())) applyTvMode(true, {persist: false});
    tvDesktop.addEventListener?.("change", () => {
        if (!tvDesktop.matches && tvMode) applyTvMode(false, {persist: false});
    });

    const field = (form, name) => form.querySelector(`[name="${name}"]`);
    const normalDesktop = () => tvDesktop.matches && !tvMode;
    const viewport = liveRoot;
    const boardScroll = () => document.body.classList.contains("operational-board-view") ? viewport : null;
    function copyAttendance(target, source) {
        if (!target) return;
        const status = source?.dataset.uccAttendance;
        if (status) target.dataset.uccAttendance = status;
        else delete target.dataset.uccAttendance;
    }

    function updateSelectedText(form, select) {
        const selected = select.selectedOptions[0];
        const text = form.querySelector('[data-ucc-selected-text]');
        if (text) {
            text.textContent = selected?.textContent || '';
            if (select.name === "truck_number") {
                text.classList.toggle("ucc-truck-unavailable", Boolean(selected?.disabled));
            } else {
                copyAttendance(text, selected);
            }
        }
    }

    let crewEditor = null;
    let crewTrigger = null;
    let crewSaving = false;
    let savedCrewForm = null;
    let crewFocusId = "";
    const crewTeam = key => root.querySelector(`.ucc-team[data-ucc-editor="${CSS.escape(key)}"]`);
    const positionCrew = () => {
        if (!crewEditor) return;
        const anchor = crewTrigger.getBoundingClientRect();
        const {width, height} = crewEditor.getBoundingClientRect();
        const gap = 8;
        const left = crewTrigger.closest(".is-mirrored") ? anchor.right - width : anchor.left;
        const below = anchor.bottom + gap;
        const above = anchor.top - height - gap;
        crewEditor.style.left = `${Math.max(gap, Math.min(left, document.documentElement.clientWidth - width - gap))}px`;
        crewEditor.style.top = `${Math.max(gap, Math.min(below + height <= innerHeight - gap ? below : above, innerHeight - height - gap))}px`;
    };
    function closeCrew({restoreFocus = true, force = false} = {}) {
        if (!crewEditor || (crewSaving && !force)) return;
        const trigger = crewTrigger;
        crewEditor.closest(".ucc-team").style.removeProperty("min-height");
        crewEditor.hidePopover();
        crewEditor.removeAttribute("popover");
        crewEditor.removeAttribute("role");
        crewEditor.removeAttribute("aria-labelledby");
        trigger.setAttribute("aria-expanded", "false");
        crewEditor = crewTrigger = null;
        if (restoreFocus && trigger.isConnected) trigger.focus({preventScroll: true});
    }
    function openCrew(team, role) {
        if (!normalDesktop() || !team) return;
        const editor = team.querySelector(".ucc-team-controls");
        const triggers = [...team.querySelectorAll("[data-ucc-crew-line][data-ucc-assigned] [data-ucc-crew-edit], [data-ucc-crew-edit=marshaller]")];
        const trigger = role === "unit" ? team.querySelector("[data-plan-move]") :
            triggers.find(button => button.dataset.uccCrewEdit === role) || triggers[0];
        if (!editor || !trigger || crewEditor === editor) return;
        closeCrew({restoreFocus: false, force: true});
        crewEditor = editor;
        crewTrigger = trigger;
        editor.setAttribute("popover", "manual");
        editor.setAttribute("role", "dialog");
        editor.setAttribute("aria-labelledby", `${editor.id}-title`);
        crewTrigger.setAttribute("aria-expanded", "true");
        // Start inside the viewport so native popover autofocus cannot scroll
        // to the editor's former in-flow position before it is anchored.
        editor.style.left = editor.style.top = "8px";
        const {scrollX, scrollY} = window;
        const scrollingBoard = boardScroll();
        const boardTop = scrollingBoard?.scrollTop;
        if (planMode()) team.style.minHeight = getComputedStyle(team).height;
        editor.showPopover();
        if (scrollingBoard) scrollingBoard.scrollTop = boardTop;
        if (window.scrollX !== scrollX || window.scrollY !== scrollY) {
            window.scrollTo({left: scrollX, top: scrollY, behavior: "instant"});
        }
        positionCrew();
        const selectedRole = crewTrigger.dataset.uccCrewEdit || (team.classList.contains("ucc-marshaller") ? "marshaller" : "unit");
        (editor.querySelector(crewFocusId ? `#${CSS.escape(crewFocusId)}` : `[data-ucc-crew-form="${selectedRole}"] select:enabled`)
            || editor.querySelector("[data-ucc-crew-close]")).focus({preventScroll: true});
    }
    const setMoveChoices = (button, enabled) => {
        button.setAttribute("aria-pressed", String(enabled));
        button.closest(".ucc-team").querySelectorAll("option[data-ucc-assigned-elsewhere]").forEach(option => {
            option.hidden = !enabled;
        });
    };
    if (typeof root.showPopover === "function") {
        root.dataset.uccCrewEditor = "true";
        window.addEventListener("scroll", positionCrew, {passive: true});
        viewport?.addEventListener("scroll", positionCrew, {passive: true});
        window.addEventListener("resize", positionCrew);
        tvDesktop.addEventListener("change", () => closeCrew({restoreFocus: false, force: true}));
        tvEnter?.addEventListener("click", () => closeCrew({restoreFocus: false, force: true}));
        document.addEventListener("neo:board-enter", () => closeCrew({restoreFocus: false, force: true}));
        root.addEventListener("keydown", event => {
            if (event.key === "Escape" && crewEditor && !dialog?.open) {
                event.preventDefault();
                closeCrew();
            }
        });
        root.addEventListener("toggle", event => {
            if (event.target.matches(".ucc-team-controls details")) positionCrew();
        }, true);
    }

    let lastStaffingFeedback;
    const staffingOutput = slot => root.querySelector(`[data-ucc-editor="${CSS.escape(slot)}"] [data-ucc-management-save]`);
    function paintStaffingFeedback() {
        if (!lastStaffingFeedback) return;
        const {slot, state, message} = lastStaffingFeedback;
        const output = staffingOutput(slot);
        if (!output) return;
        output.dataset.state = state;
        output.classList.add("form-feedback");
        window.NeoFormFeedback.status(output, message || {saving: "Saving…", saved: "Saved", error: "Not saved"}[state] || "",
            state === "saved" ? "success" : state === "error" ? "error" : "");
    }
    function setStaffingFeedback(form, state, message = "") {
        const slot = form.closest(".ucc-team")?.dataset?.uccEditor;
        if (!slot) return false;
        if (lastStaffingFeedback && lastStaffingFeedback.slot !== slot) {
            const previous = staffingOutput(lastStaffingFeedback.slot);
            if (previous) previous.textContent = "";
        }
        lastStaffingFeedback = {slot, state, message};
        paintStaffingFeedback();
        positionCrew();
        return true;
    }

    const sourceFormFor = (personId, destinationForm) => {
        const scope = destinationForm.dataset.assignmentScope || "regular";
        const visible = forms.find((form) => form !== destinationForm && form.dataset.currentPersonId === personId
            && (form.dataset.assignmentScope || "regular") === scope);
        if (visible) return visible;
        // An empty Remote ramp is not drawn, but its canonical staffing may
        // still exist. Never mistake an undisplayed assignment for a free person.
        const index = JSON.parse(root.querySelector('[data-ucc-assignment-index]')?.textContent || '{}')[scope] || {};
        return index[personId] ? {dataset:index[personId]} : null;
    };

    const setSourceFields = (form, sourceForm) => {
        field(form, "source_assignment_id").value = sourceForm?.dataset.assignmentId || "";
        field(form, "source_expected_version").value = sourceForm?.dataset.assignmentVersion || "";
    };

    const resetMove = (form, {restoreSelection = false} = {}) => {
        if (!form) return;
        if (restoreSelection) {
            const select = field(form, "person_id");
            select.value = form.dataset.currentPersonId || "";
            if (normalDesktop()) updateSelectedText(form, select);
            form.dataset.dirty = "false";
        }
        field(form, "source_assignment_id").value = "";
        field(form, "source_expected_version").value = "";
        field(form, "move_resolution").value = "";
        delete form.dataset.moveConfirmed;
    };

    const updateDirtyState = () => {
        const dirty = Array.from(root.querySelectorAll("[data-ucc-live-board] form")).some((form) => form.dataset.dirty === "true");
        if (dirty) root.dataset.dirty = "true";
        else delete root.dataset.dirty;
    };

    const openOccupiedDialog = (form, sourceForm) => {
        pendingForm = form;
        setSourceFields(form, sourceForm);
        const occupant = dialog?.querySelector("[data-ucc-move-person]");
        if (occupant) occupant.textContent = form.dataset.currentPersonName || "This employee";
        const swap = dialog?.querySelector('[data-ucc-move-choice="swap"]');
        if (swap) {
            swap.disabled = !sourceForm;
            swap.title = sourceForm ? "Exchange both employees' slots" : "Swap requires an existing source slot";
        }
        if (typeof dialog?.showModal === "function") dialog.showModal();
    };

    const prepareMove = (form) => {
        const personId = field(form, "person_id")?.value || "";
        const currentPersonId = form.dataset.currentPersonId || "";
        if (!personId || personId === currentPersonId) {
            setSourceFields(form, null);
            return {personId, sourceForm: null, occupied: false};
        }
        const sourceForm = sourceFormFor(personId, form);
        setSourceFields(form, sourceForm);
        return {personId, sourceForm, occupied: Boolean(currentPersonId)};
    };

    function bindDropTarget(target, getForm, compact = false) {
        target.addEventListener("dragover", (event) => {
            if (!event.dataTransfer?.types.includes("text/plain")) return;
            event.preventDefault();
            target.classList.add("is-drop-target");
        });
        target.addEventListener("dragleave", () => target.classList.remove("is-drop-target"));
        target.addEventListener("drop", (event) => {
            event.preventDefault();
            target.classList.remove("is-drop-target");
            if (crewSaving) return;
            const form = getForm();
            const personId = String(event.dataTransfer?.getData("text/plain") || "");
            const select = field(form, "person_id");
            if (!personId || !Array.from(select.options).some(option => option.value === personId)) return;
            if (compact) openCrew(form.closest(".ucc-team"), form.dataset.uccCrewForm);
            select.value = personId;
            if (normalDesktop()) updateSelectedText(form, select);
            form.dataset.dirty = "true";
            updateDirtyState();
            const move = prepareMove(form);
            if (move.occupied && move.personId !== form.dataset.currentPersonId) {
                openOccupiedDialog(form, move.sourceForm);
                return;
            }
            form.dataset.moveConfirmed = "true";
            form.requestSubmit();
        });
    }

    // The planner drives the original versioned forms. No separate assignment state.
    const picker = root.querySelector(".ucc-picker");
    const findCrew = root.querySelector("[data-plan-search]");
    const undoButton = root.querySelector("[data-plan-undo]");
    const aircraftButton = root.querySelector("[data-plan-air]");
    // A pre-release tab can receive new grid fragments before a full page navigation.
    if (findCrew) root.dataset.uccPlanner = "true";
    let undo = null;
    const clean = value => value.toLowerCase().replace(/[.\s-]+/g, "");
    const planMode = () => normalDesktop() && Boolean(findCrew) && !boardScroll();
    const busy = () => crewSaving || root.dataset.saving === "true";
    const selected = form => form.querySelector("select").selectedOptions[0];
    const slotName = form => form.querySelector("select").getAttribute("aria-label");

    function highlightCrew() {
        if (!findCrew) return;
        const q = clean(findCrew.value);
        let matches = 0;
        const items = undoButton ? "[data-ucc-auto-save], [data-left-name]" : ".ucc-team-readonly > *, [data-left-name]";
        for (const item of root.querySelectorAll(items)) {
            const value = item.dataset.leftName || item.dataset.currentPersonName ||
                (item.matches("form") ? selected(item)?.value && selected(item).text : item.textContent);
            const hit = Boolean(q && value && clean(value).includes(q));
            item.classList.toggle("ucc-hit", hit);
            if (hit) matches++;
        }
        root.querySelector("[data-plan-matches]").textContent = q ? String(matches) : "";
    }
    function syncPlan() {
        if (!findCrew) return;
        let count = 0, total = 0;
        for (const ramp of root.querySelectorAll('[data-ucc-ramp]:not([data-ucc-ramp="Remote"])')) {
            const units = [...ramp.querySelectorAll(".ucc-team[data-filled]")];
            const n = units.filter(team => team.dataset.filled === "3").length;
            count += n;
            total += units.length;
            const meter = ramp.querySelector(".ucc-count");
            meter.replaceChildren(...units.map(team => {
                const bar = document.createElement("i");
                bar.dataset.filled = team.dataset.filled;
                return bar;
            }), " " + n + " / " + units.length);
        }
        root.querySelector("[data-plan-count]").textContent = count + " / " + total + " positions filled · A–E";
        if (undoButton) undoButton.disabled = !undo || !root.querySelector("[data-undo-form]") || root.dataset.dirty === "true";
        highlightCrew();
    }
    findCrew?.addEventListener("input", highlightCrew);
    aircraftButton?.addEventListener("click", () => {
        const show = root.classList.toggle("ucc-show-aircraft");
        aircraftButton.setAttribute("aria-expanded", String(show));
        if (!show) showAircraft("");
    });

    function choose(anchor, title, placeholder, options) {
        const input = picker.querySelector("input");
        const list = picker.querySelector(".ucc-options");
        picker.querySelector("strong").textContent = title;
        input.placeholder = placeholder;
        input.value = "";
        const draw = () => {
            const query = clean(input.value);
            const rows = options.filter(o => clean(o.text).includes(query));
            list.replaceChildren(...rows.map(o => {
                const button = document.createElement("button");
                button.type = "button";
                button.textContent = o.text;
                button.disabled = !!o.disabled;
                if (o.attendance) button.dataset.uccAttendance = o.attendance;
                button.onclick = () => {
                    picker.close();
                    if (anchor.isConnected && !busy()) o.apply();
                };
                return button;
            }));
            if (!rows.length) list.textContent = "No matches";
        };
        input.oninput = draw;
        draw();
        const rect = anchor.getBoundingClientRect();
        picker.showModal();
        const below = innerHeight - rect.bottom - 8;
        const above = rect.top - 8;
        picker.style.maxHeight = Math.max(120, Math.max(above, below)) + "px";
        picker.style.left = Math.max(4, Math.min(rect.left, document.documentElement.clientWidth - picker.offsetWidth - 4)) + "px";
        picker.style.top = (below >= picker.offsetHeight || below >= above
            ? rect.bottom + 4 : Math.max(4, rect.top - picker.offsetHeight - 4)) + "px";
        input.focus({preventScroll:true});
    }
    if (picker) {
        picker.querySelector("header button").onclick = () => picker.close();
        picker.addEventListener("keydown", event => {
            const options = [...picker.querySelectorAll(".ucc-options button:enabled")];
            if (event.key === "Enter" && event.target.matches("input")) {
                event.preventDefault();
                options[0]?.click();
            } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
                event.preventDefault();
                const i = options.indexOf(event.target) + (event.key === "ArrowDown" ? 1 : -1);
                (options[i] || picker.querySelector("input")).focus();
            }
        });
        const dismiss = () => { if (picker.open) picker.close(); };
        picker.addEventListener("click", event => { if (event.target === picker) dismiss(); });
        window.addEventListener("resize", dismiss);
        tvDesktop.addEventListener("change", dismiss);
        tvEnter?.addEventListener("click", dismiss);
        document.addEventListener("neo:board-enter", dismiss);
    }
    function applyChoice(select, value) {
        if (!select.isConnected || select.disabled || select.value === value) return;
        select.value = value;
        select.dispatchEvent(new Event("change", {bubbles: true}));
    }
    function openPicker(event) {
        const select = event.target.closest("[data-ucc-auto-save] select");
        if (!planMode() || !picker || !select || select.closest(":popover-open") || busy()) return;
        event.preventDefault();
        const truck = select.name === "truck_number";
        const choices = [...select.options].filter(o => o.value && !o.disabled).map(o => {
            const other = truck
                ? [...root.querySelectorAll("[data-ucc-truck-form]")].find(f => f !== select.form && selected(f)?.value === o.value)
                : sourceFormFor(o.value, select.form);
            const person = root.querySelector('[data-left-id="' + CSS.escape(o.value) + '"]');
            const name = truck ? o.text : other?.dataset.currentPersonName ||
                person?.closest("li").dataset.leftName || (o.selected && select.form.dataset.currentPersonName) || o.text;
            return {text:name + (other?.querySelector ? " · " + slotName(other) : o.selected ? " · Current" : ""),
                disabled:o.selected || (truck && !!other), attendance:o.dataset.uccAttendance || person?.dataset.uccAttendance,
                apply:() => applyChoice(select, o.value)};
        });
        choices.sort((a,b) => Number(a.disabled) - Number(b.disabled));
        if (select.value) choices.push({text:"Clear assignment", apply:() => applyChoice(select, "")});
        choose(select, slotName(select.form), truck ? "Search truck number" : "Search employee", choices);
    }
    root.addEventListener("mousedown", event => { if (event.button === 0) openPicker(event); });
    root.addEventListener("keydown", event => {
        if ([" ", "Enter", "ArrowDown", "ArrowUp"].includes(event.key)) openPicker(event);
    });
    root.addEventListener("click", event => {
        const left = event.target.closest("button[data-left-id]");
        if (!left || !planMode() || busy()) return;
        const id = left.dataset.leftId;
        const choices = forms.filter(f => f.dataset.assignmentScope === "regular" && !selected(f)?.value &&
            !f.dataset.currentPersonId && [...f.querySelector("select").options].some(o => o.value === id && !o.disabled));
        choose(left, left.closest("li").dataset.leftName, "Search open roles", choices.map(f => ({
            text:slotName(f), apply:() => applyChoice(f.querySelector("select"), id)
        })));
    });
    undoButton?.addEventListener("click", () => {
        if (undo && !busy() && root.dataset.dirty !== "true") root.querySelector("[data-undo-form]")?.requestSubmit();
    });
    function rememberChange(form, body, payload) {
        if (payload.undo) undo = {url:root.querySelector("[data-undo-form]").action, fields:{undo:payload.undo}};
        else if (payload.inverse_version && !form.hasAttribute("data-undo-form")) {
            const [ramp, position] = (body.get("source_slot") || (body.get("ramp")+"|"+body.get("position_number"))).split("|");
            undo = {url:form.action, fields:{ramp:body.get("destination_ramp"), position_number:body.get("destination_position"),
                destination_ramp:ramp, destination_position:position, resolution:"swap", expected_version:payload.inverse_version}};
        } else undo = null;
        if (undoButton) undoButton.disabled = !undo;
    }

    const bindBoard = () => {
    forms = Array.from(root.querySelectorAll("[data-ucc-assignment-form]"));
    root.querySelectorAll("[data-ucc-live-board] form").forEach((form) => {
        if (form.dataset.uccChangeBound) return;
        form.dataset.uccChangeBound = "true";
        const changed = () => {
            form.dataset.dirty = Array.from(form.querySelectorAll('input:not([type="hidden"]), select')).some((input) => input.value !== (input.tagName === "SELECT" ? Array.from(input.options).find((option) => option.defaultSelected)?.value || input.options[0]?.value || "" : input.defaultValue)) ? "true" : "false";
            updateDirtyState();
        };
        form.addEventListener("input", changed);
        form.addEventListener("change", changed);
    });
    forms.forEach((form) => {
        if (form.dataset.uccAssignmentBound) return;
        form.dataset.uccAssignmentBound = "true";
        form.addEventListener("change", () => {
            resetMove(form);
            updateDirtyState();
        });
        form.addEventListener("submit", (event) => {
            if (form.dataset.moveConfirmed === "true") {
                return;
            }
            const move = prepareMove(form);
            if (move.occupied && move.personId) {
                event.preventDefault();
                openOccupiedDialog(form, move.sourceForm);
                return;
            }
        });
        bindDropTarget(form, () => form);
    });
    root.querySelectorAll("[data-ucc-crew-role]").forEach(target => {
        if (target.dataset.uccDropBound) return;
        target.dataset.uccDropBound = "true";
        bindDropTarget(target, () => {
            const team = target.closest(".ucc-team");
            return team.querySelector(`[data-ucc-crew-form="${target.dataset.uccCrewRole}"]`);
        }, true);
    });
    root.querySelectorAll('[data-ucc-auto-save]').forEach((form) => {
        if (form.dataset.autoSaveBound) return;
        form.dataset.autoSaveBound = 'true';
        form.addEventListener('change', () => {
            const select = form.querySelector('select');
            updateSelectedText(form, select);
            form.requestSubmit();
        });
    });

    root.querySelectorAll("[data-ucc-drag-assignee]").forEach((handle) => {
        if (handle.dataset.uccDragBound) return;
        handle.dataset.uccDragBound = "true";
        handle.addEventListener("dragstart", (event) => {
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", handle.dataset.personId || "");
            root.classList.add("is-dragging-assignee");
        });
        handle.addEventListener("dragend", () => {
            root.classList.remove("is-dragging-assignee");
            root.querySelectorAll(".is-drop-target").forEach(target => target.classList.remove("is-drop-target"));
        });
    });
    };
    bindBoard();
    syncPlan();

    dialog?.querySelectorAll("[data-ucc-move-choice]").forEach((button) => {
        button.addEventListener("click", () => {
            const choice = button.dataset.uccMoveChoice;
            const form = pendingForm;
            pendingForm = null;
            if (choice === "cancel") {
                resetMove(form, {restoreSelection: true});
                updateDirtyState();
                dialog.close();
                return;
            }
            field(form, "move_resolution").value = choice;
            form.dataset.moveConfirmed = "true";
            dialog.close();
            form.requestSubmit();
        });
    });

    dialog?.addEventListener("cancel", (event) => {
        event.preventDefault();
        const form = pendingForm;
        pendingForm = null;
        resetMove(form, {restoreSelection: true});
        updateDirtyState();
        dialog.close();
    });

    let selectedMission = "";
    const showAircraft = (missionId) => {
        selectedMission = missionId || "";
        root.querySelectorAll("[data-ucc-info-mission]").forEach((panel) => { panel.hidden = panel.dataset.uccInfoMission !== selectedMission; });
        const empty = root.querySelector("[data-ucc-info-empty]");
        if (empty) empty.hidden = Boolean(root.querySelector(`[data-ucc-info-mission="${CSS.escape(selectedMission)}"]`));
        const info = root.querySelector("[data-ucc-info]");
        if (info) info.hidden = !root.querySelector(`[data-ucc-info-mission="${CSS.escape(selectedMission)}"]`);
        root.querySelectorAll("[data-ucc-aircraft], [data-ucc-projected-aircraft]").forEach(button => {
            const id = button.dataset.uccAircraft || button.dataset.uccProjectedAircraft;
            button.setAttribute("aria-pressed", String(id === selectedMission));
        });
    };
    root.addEventListener("keydown", event => {
        const plane = event.target.closest('[data-ucc-projected-aircraft]');
        if (!plane || !['Enter', ' '].includes(event.key)) return;
        event.preventDefault();
        plane.click();
    });
    root.addEventListener("click", (event) => {
        const unit = event.target.closest("[data-plan-move]");
        if (unit && !busy()) {
            const team = unit.closest(".ucc-team");
            team.querySelector("details").open = true;
            openCrew(team, "unit");
            return;
        }
        const edit = event.target.closest("[data-ucc-crew-edit]");
        if (edit) {
            if (!crewSaving) openCrew(edit.closest(".ucc-team"), edit.dataset.uccCrewEdit);
            return;
        }
        if (event.target.closest("[data-ucc-crew-close]")) {
            closeCrew();
            return;
        }
        const move = event.target.closest("[data-ucc-enable-moves]");
        if (move) {
            setMoveChoices(move, move.getAttribute("aria-pressed") !== "true");
            return;
        }
        const view = event.target.closest("[data-ucc-view]");
        const ramp = event.target.closest("[data-ucc-ramp-select]");
        if (view || ramp) {
            if (view) mobileView = view.dataset.uccView;
            if (ramp) {
                mobileRamp = ramp.dataset.uccRampSelect;
                showAircraft("");
            }
            applyMobileView({persist: true});
            return;
        }
        const plane = event.target.closest("[data-ucc-aircraft], [data-ucc-projected-aircraft]");
        if (plane) {
            showAircraft(plane.dataset.uccAircraft || plane.dataset.uccProjectedAircraft);
            if (plane.dataset.uccProjectedAircraft || normalDesktop()) root.querySelector('[data-ucc-info]:not([hidden])')?.scrollIntoView({block: "nearest"});
        }
        if (event.target.closest("[data-ucc-info-close]")) showAircraft("");
    });

    const feedback = root.querySelector("[data-ucc-feedback]");
    const currentLink = root.querySelector("[data-ucc-current-link]");
    const notify = (message, error = false, inline = false, state = "") => {
        feedback.classList.add("form-feedback");
        window.NeoFormFeedback.status(feedback, message, error ? "error" : state);
        feedback.classList.toggle("is-error", error);
        feedback.classList.toggle("is-inline", inline);
        currentLink.hidden = !error;
    };
    const feedbackByForm = new WeakMap();
    root.addEventListener("input", ({target}) => {
        if (target.form) feedbackByForm.get(target.form)?.clear(target);
    });
    root.addEventListener("change", ({target}) => {
        if (target.form) feedbackByForm.get(target.form)?.clear(target);
    });
    const editing = () => root.dataset.dirty === "true" || root.dataset.saving === "true" || Boolean(root.querySelector("input:focus:not([data-plan-search]), select:focus, textarea:focus")) || dialog?.open || picker?.open;
    let loading = null;
    let mutationEpoch = 0;
    let deferredRevision = null;
    let staffingGrids = new Map();
    function restoreStaffingGrids(next) {
        const received = new Map();
        const metadata = next.querySelector('[data-ucc-grid-csrf]')?.dataset;
        for (const marker of next.querySelectorAll('template[data-ucc-grid]')) {
            const digest = marker.dataset.uccGrid;
            const sibling = marker.nextElementSibling;
            const fresh = sibling?.matches('.ucc-staffing-grid');
            const previous = staffingGrids.get(digest);
            if (metadata?.uccUnitVersion === undefined || (!fresh && !previous)) {
                staffingGrids.clear();
                throw new Error("Incomplete staffing refresh. The next refresh will request full grids.");
            }
            let grid;
            if (fresh) {
                // Capture server markup before crew choices, drafts or TV modify it.
                received.set(digest, document.importNode(sibling, true));
                grid = sibling;
                marker.remove();
            } else {
                grid = previous.cloneNode(true);
                for (const field of grid.querySelectorAll('input[name="csrf_token"]')) field.value = metadata.uccGridCsrf;
                marker.replaceWith(grid);
                received.set(digest, previous);
            }
            // Whole-unit moves share one board-wide concurrency version.
            for (const field of grid.querySelectorAll('[data-ucc-unit-form] [name="expected_version"]')) {
                field.value = metadata.uccUnitVersion;
            }
        }
        staffingGrids = received;
    }
    function expandStaffingOptions(next) {
        const pool = next.querySelector('template[data-ucc-staffing-options]');
        if (!pool) return;
        const assignments = JSON.parse(next.querySelector('[data-ucc-assignment-index]').textContent);
        for (const select of next.querySelectorAll('[data-ucc-crew-form] select[name="person_id"]')) {
            const form = select.form || select.closest('form');
            const occupied = assignments[form.dataset.assignmentScope];
            const options = pool.content.querySelector('select').cloneNode(true);
            for (const option of options.options) {
                if (option.value === form.dataset.currentPersonId) {
                    option.defaultSelected = true;
                    option.dataset.uccAttendance = form.querySelector('[data-ucc-selected-text]').dataset.uccAttendance;
                } else if (Object.hasOwn(occupied, option.value)) {
                    option.hidden = true;
                    option.dataset.uccAssignedElsewhere = '';
                }
            }
            while (options.firstChild) select.appendChild(options.firstChild);
            // Removing an option from a single-select can select its next sibling.
            // Restore the authoritative value after all options have moved.
            select.value = form.dataset.currentPersonId || '';
        }
        pool.remove();
    }

    const fetchLive = async (url, read, headers, cycle) => {
        const abort = new AbortController();
        const cancel = () => abort.abort();
        cycle?.signal.addEventListener("abort", cancel, {once:true});
        const timeout = window.setTimeout(cancel, 10000);
        try {
            const response = await (window.NeoLiveRevision?.fetch || fetch)(url, {
                cache: "no-store", credentials: "same-origin", signal: abort.signal, headers,
            });
            if (response.redirected || [401,403].includes(response.status)) {
                throw Object.assign(new Error("Sign-in changed. Reopen DUCC to reconnect."), {sessionChanged: true});
            }
            if (!response.ok) throw new Error("Unable to refresh DUCC.");
            return await read(response);
        } finally {
            cycle?.signal.removeEventListener("abort", cancel);
            window.clearTimeout(timeout);
        }
    };
    const fetchBoard = async cycle => {
        const requestEpoch = mutationEpoch;
        try {
            const url = new URL(window.location.href);
            url.searchParams.set("fragment", "1");
            url.searchParams.set("crew_options", "shared");
            url.searchParams.set("staffing_grids", "1");
            const headers = staffingGrids.size ? {"X-DUCC-Staffing-Grids": [...staffingGrids.keys()].join(",")} : undefined;
            const html = await fetchLive(url, response => response.text(), headers, cycle);
            if (cycle && !cycle.current()) return false;
            const documentNext = new DOMParser().parseFromString(html, "text/html");
            const next = documentNext.querySelector("[data-subzero-ucc]");
            if (!next) throw new Error("UCC session expired. Open current UCC to sign in.");
            if (requestEpoch !== mutationEpoch || root.dataset.saving === "true") return false;
            restoreStaffingGrids(next);
            expandStaffingOptions(next);
            const deferred = editing();
            // Keep the complete committed source for TV, even if TV is entered
            // later and the management view still contains an unsaved draft.
            if (deferred) root.dispatchEvent(new CustomEvent("ucc:tv-source", {detail: next.cloneNode(true)}));
            const operationId = root.querySelector('[name="operation_id"]')?.value;
            const nextOperationId = next.querySelector('[name="operation_id"]')?.value;
            if (deferred && operationId !== nextOperationId) {
                deferredRevision = next.dataset.revision;
                notify("The current sort changed. Your draft has not been applied; open current UCC before continuing.", true);
                return false;
            }
            if (operationId !== nextOperationId) { lastStaffingFeedback = null; undo = null; }
            const expanded = Array.from(root.querySelectorAll("[data-ucc-editor][open]")).map((el) => el.dataset.uccEditor);
            const scrollingBoard = boardScroll();
            const scroll = scrollingBoard?.scrollTop ?? window.scrollY;
            const sortLabel = root.querySelector('.neosubzero-ucc-head-actions > strong');
            if (sortLabel) sortLabel.textContent = next.querySelector('.neosubzero-ucc-head-actions > strong').textContent;
            if (deferred) {
                next.querySelectorAll(".ucc-team[data-ucc-editor]").forEach(team => {
                    const current = crewTeam(team.dataset.uccEditor);
                    if (!current) return;
                    if (team.dataset.filled && !picker?.open) {
                        current.dataset.filled = team.dataset.filled;
                        const label = current.querySelector(".ucc-position span");
                        if (label) label.replaceWith(team.querySelector(".ucc-position span"));
                    }
                    team.querySelectorAll("[data-ucc-crew-line]").forEach(line => {
                        const role = line.dataset.uccCrewLine;
                        const form = current.querySelector(`[data-ucc-crew-form="${role}"]`);
                        if (!form) return;
                        const nextForm = team.querySelector(`[data-ucc-crew-form="${role}"]`);
                        const currentLine = current.querySelector(`[data-ucc-crew-line="${role}"]`);
                        if (form.dataset.dirty === "true" || form.contains(document.activeElement) || picker?.open || pendingForm === form) {
                            // Refresh the saved employee's color without replacing the operator's draft.
                            const personId = form.dataset.currentPersonId;
                            if (personId && personId === nextForm.dataset.currentPersonId) {
                                const source = line.querySelector("span");
                                copyAttendance(currentLine.querySelector("span"), source);
                                const select = form.querySelector("select");
                                const assignedOption = [...select.options].find(option => option.value === personId);
                                copyAttendance(assignedOption, source);
                                if (select.value === personId) copyAttendance(form.querySelector("[data-ucc-selected-text]"), source);
                            }
                            return;
                        }
                        currentLine.toggleAttribute("data-ucc-assigned", line.hasAttribute("data-ucc-assigned"));
                        currentLine.querySelector("span").replaceWith(line.querySelector("span"));
                        form.replaceWith(nextForm);
                    });
                    if (savedCrewForm?.closest(".ucc-team") === current && savedCrewForm.dataset.uccCrewForm === "unit") {
                        savedCrewForm.replaceWith(team.querySelector('[data-ucc-crew-form="unit"]'));
                    }
                    const move = current.querySelector('[data-ucc-enable-moves][aria-pressed="true"]');
                    if (move) setMoveChoices(move, true);
                });
                root.querySelectorAll("[data-ucc-ramp]").forEach((ramp) => {
                    const newRamp = next.querySelector(`[data-ucc-ramp="${CSS.escape(ramp.dataset.uccRamp)}"]`);
                    ramp.dataset.uccRelevant = newRamp?.dataset.uccRelevant || 'false';
                    const replacement = newRamp?.querySelector(".ucc-ramp-diagram");
                    const diagram = ramp.querySelector(".ucc-ramp-diagram");
                    if (diagram && replacement) diagram.replaceWith(replacement);
                    else if (diagram) diagram.replaceChildren();
                    ramp.querySelectorAll(".ucc-queue-exception").forEach((element) => element.remove());
                    newRamp?.querySelectorAll(".ucc-queue-exception").forEach((element) => ramp.append(element));
                    const count = ramp.querySelector("header > span.ucc-desktop-label");
                    if (count) count.textContent = newRamp?.querySelector("header > span.ucc-desktop-label")?.textContent || "No current aircraft";
                });
                next.querySelectorAll("[data-ucc-ramp]").forEach((ramp) => {
                    if (!root.querySelector(`[data-ucc-ramp="${CSS.escape(ramp.dataset.uccRamp)}"]`)) root.querySelector(".ucc-ramp-board").append(ramp);
                });
                // Forecasts and unresolved locations must stay live even while
                // a staffing draft prevents replacement of the full board.
                const upcoming = root.querySelector('[data-ucc-upcoming]');
                const upcomingNext = next.querySelector('[data-ucc-upcoming]');
                if (upcoming && upcomingNext) upcoming.replaceWith(upcomingNext);
                const locations = root.querySelector('[data-ucc-location-exceptions]');
                const locationsNext = next.querySelector('[data-ucc-location-exceptions]');
                if (locations && locationsNext) locations.replaceWith(locationsNext);
                else if (locations) locations.remove();
                else if (locationsNext) root.querySelector('.ucc-ramp-board').before(locationsNext);
                root.querySelector("[data-ucc-info]")?.replaceWith(next.querySelector("[data-ucc-info]"));
            } else {
                const team = crewEditor?.closest(".ucc-team");
                const crewRole = crewTrigger?.hasAttribute("data-plan-move") ? "unit" : crewTrigger?.dataset.uccCrewEdit;
                const crewKey = operationId === nextOperationId ? team?.dataset.uccEditor : null;
                const movesEnabled = Boolean(team?.querySelector('[data-ucc-enable-moves][aria-pressed="true"]'));
                closeCrew({restoreFocus: false, force: true});
                root.querySelector("[data-ucc-live-board]").replaceWith(next.querySelector("[data-ucc-live-board]"));
                expanded.forEach((key) => root.querySelector(`[data-ucc-editor="${CSS.escape(key)}"]`)?.setAttribute("open", ""));
                bindBoard();
                if (crewKey) {
                    const current = crewTeam(crewKey);
                    const move = current?.querySelector("[data-ucc-enable-moves]");
                    if (movesEnabled && move) setMoveChoices(move, true);
                    openCrew(current, crewRole);
                }
            }
            if (deferred) bindBoard();
            syncPlan();
            paintStaffingFeedback();
            const newWeather = next.querySelector(".neosubzero-weather");
            if (weather && newWeather) {
                const hourlyScroll = weather.querySelector(".neosubzero-weather-current-sort")?.scrollLeft || 0;
                Array.from(weather.children).filter((el) => !el.matches("header, .neosubzero-weather-ambient")).forEach((el) => el.remove());
                Array.from(newWeather.children).filter((el) => !el.matches("header, .neosubzero-weather-ambient")).forEach((el) => weather.append(el));
                const hourly = weather.querySelector(".neosubzero-weather-current-sort");
                if (hourly) hourly.scrollLeft = hourlyScroll;
                weather.querySelectorAll(".is-frost-reason").forEach((element) => { element.hidden = !frostExplanationsEnabled; });
                document.dispatchEvent(new Event("weather:updated"));
            }
            applyMobileView();
            showAircraft(selectedMission);
            deferredRevision = deferred ? next.dataset.revision : null;
            if (!deferred) {
                root.dataset.revision = next.dataset.revision;
                root.dispatchEvent(new CustomEvent("ucc:tv-source"));
            }
            if (scrollingBoard) scrollingBoard.scrollTop = scroll;
            else if (!tvMode) window.scrollTo({top: scroll, behavior: "instant"});
            return !deferred;
        } finally { loading = null; }
    };
    const refreshBoard = (afterSave = false, cycle = null) => {
        if (afterSave && !window.NeoLiveUpdates.displayed(liveRoot)) return Promise.resolve(false);
        if (loading) return afterSave ? loading.catch(() => {}).then(() => refreshBoard(true)) : Promise.resolve(false);
        if (root.dataset.saving === "true") return Promise.resolve(false);
        loading = fetchBoard(cycle);
        return loading;
    };
    root.addEventListener("submit", async (event) => {
        const form = event.target;
        if (event.defaultPrevented || !form.closest("[data-ucc-live-board]")) return;
        event.preventDefault();
        if (busy() || ("undoForm" in form.dataset && !undo)) return;
        crewSaving = Boolean(crewEditor?.contains(form));
        crewFocusId = crewSaving ? document.activeElement?.id || form.querySelector("select")?.id || "" : "";
        mutationEpoch += 1;
        root.dataset.saving = "true";
        const buttons = Array.from(form.querySelectorAll('button[type="submit"]'));
        const select = "uccAutoSave" in form.dataset ? form.querySelector("select") : null;
        feedbackByForm.get(form)?.clearAll();
        select?.removeAttribute("aria-invalid");
        select?.removeAttribute("title");
        const body = new FormData(form);
        const restoring = "undoForm" in form.dataset;
        if (planMode()) body.set("crew_planning", "1");
        if (restoring) for (const [key, value] of Object.entries(undo.fields)) body.set(key, value);
        const controls = Array.from(root.querySelectorAll('[data-ucc-live-board] :is(select,[data-ucc-crew-edit],[data-ucc-crew-close]):enabled'));
        if (crewSaving) controls.push(...document.querySelectorAll('[data-ucc-tv-enter]:enabled,[data-operational-board-toggle]:enabled'));
        controls.forEach(control => { control.disabled = true; });
        if (event.submitter?.name) body.set(event.submitter.name, event.submitter.value);
        buttons.forEach((button) => { button.disabled = true; });
        notify("Saving UCC…", false, setStaffingFeedback(form, "saving"));
        const abort = new AbortController();
        const timeout = window.setTimeout(() => abort.abort(), 20000);
        let accepted = false;
        try {
            const response = await fetch(restoring ? undo.url : form.action, {method: "POST", body, credentials: "same-origin", headers: {"X-UCC-Request": "1"}, signal: abort.signal});
            const payload = await response.json().catch(() => null);
            if (!payload) throw new Error("No save confirmation was received. Check current UCC and your sign-in before retrying; your draft is preserved.");
            if (!response.ok || payload.ok !== true) throw new Error(payload.error || "Change not accepted. Review current UCC before retrying.");
            accepted = true;
            rememberChange(form, body, payload);
            form.dataset.dirty = "false";
            form.querySelectorAll("input, select").forEach((input) => {
                if (input.tagName === "SELECT") Array.from(input.options).forEach((option) => { option.defaultSelected = option.selected; });
                else input.defaultValue = input.value;
            });
            updateDirtyState();
            const automatic = !event.submitter; // Selector changes, drag/drop and move resolution submit programmatically.
            const draftNotice = root.dataset.dirty === "true"
                ? "Other drafts remain unsaved. Live display will reconcile after editing." : "";
            const inline = setStaffingFeedback(form, automatic ? "idle" : "saved") && !draftNotice;
            const message = automatic ? draftNotice : [payload.message, draftNotice].filter(Boolean).join(" ");
            notify(message, false, inline, automatic ? "" : "success");
        } catch (error) {
            const message = error.name === "AbortError" ? "Request timed out; its outcome is unknown. Check current UCC before retrying. Your draft is preserved."
                : error.message || "Unable to save. Your draft is preserved; check current UCC before retrying.";
            if (select) {
                if (!feedbackByForm.has(form)) feedbackByForm.set(form, window.NeoFormFeedback.attach(form));
                feedbackByForm.get(form).mark(select, message);
            }
            setStaffingFeedback(form, "error", crewSaving ? message : "");
            notify(message, true);
        } finally {
            window.clearTimeout(timeout);
            delete root.dataset.saving;
            const restoreControls = () => [...buttons, ...controls].forEach(control => { control.disabled = false; });
            const reconcileFirst = accepted && normalDesktop();
            if (!reconcileFirst) restoreControls();
            if (accepted) {
                if (form.contains(document.activeElement)) document.activeElement.blur();
                if (crewSaving) {
                    savedCrewForm = form;
                    if (select?.value === "") closeCrew({restoreFocus: false, force: true});
                }
                try { await refreshBoard(true); } catch (error) { notify("Saved, but " + error.message, true); }
            }
            if (reconcileFirst) restoreControls();
            if (!accepted && crewFocusId && crewEditor) {
                crewEditor.querySelector(`#${CSS.escape(crewFocusId)}`)?.focus({preventScroll: true});
            }
            crewSaving = false;
            savedCrewForm = null;
            crewFocusId = "";
            positionCrew();
        }
    });

    if (!window.NeoLiveUpdates || !root.dataset.revisionUrl) return;

    const tvDefaultIntervalMs = Number(root.dataset.tvDefaultIntervalMs) || 30000;
    let workingStatus = JSON.parse(root.dataset.refreshStatus || "{}");
    let tvStatus = {live_screen_refresh_interval_ms: tvDefaultIntervalMs};
    const currentStatus = () => tvMode ? tvStatus : workingStatus;
    const controller = window.NeoLiveUpdates.create({
        root: liveRoot,
        intervalMs: currentStatus().live_screen_refresh_interval_ms || tvDefaultIntervalMs,
        statusElement: root.querySelector("[data-ucc-tv-refresh-status]"),
        statusOnlyOnFailure: true,
        continuousWhileVisible: true,
        staggerOnThrottle: true,
        immediate: !directTv,
        poll: async cycle => {
            const pollingTv = tvMode;
            const url = new URL(root.dataset.revisionUrl, window.location.origin);
            if (pollingTv) url.searchParams.set("view", "tv");
            const displayedRevision = editing() && deferredRevision ? deferredRevision : root.dataset.revision;
            url.searchParams.set("revision", pollingTv ? displayedRevision : root.dataset.revision);
            const payload = await fetchLive(url, response => response.json(), undefined, cycle);
            if (!cycle.current() || pollingTv !== tvMode) return;
            if (payload.ok !== true || typeof payload.revision !== "string") throw new Error("DUCC refresh failed");
            if (payload.refresh) {
                if (pollingTv) tvStatus = payload.refresh;
                else workingStatus = payload.refresh;
                if (pollingTv === tvMode) applyInterval();
            }
            // A deferred fragment remains pending for the management view.
            if (payload.revision !== displayedRevision && cycle.current()) await refreshBoard(false, cycle);
            if (cycle.current() && pollingTv === tvMode) controller.setServerStatus(currentStatus());
        },
    });
    const applyInterval = () => {
        controller.setIntervalMs(currentStatus().live_screen_refresh_interval_ms || tvDefaultIntervalMs);
    };
    const applyRefreshStatus = () => {
        applyInterval();
        controller.setServerStatus(currentStatus());
    };
    syncRefreshMode = () => {
        if (leaving) return;
        applyRefreshStatus();
        controller.restart();
    };
    applyRefreshStatus();
    window.addEventListener("neo-tv:leaving", () => { leaving = true; });
    window.NeoLiveUpdates.watch(liveRoot, active => {
        if (!active) {
            clearCursorTimer();
            return;
        }
        leaving = false;
        if (tvMode) scheduleCursorHide();
    });
})();
