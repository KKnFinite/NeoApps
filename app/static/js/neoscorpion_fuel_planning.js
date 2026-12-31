(() => {
    "use strict";

    const planThreeTank = (required, remaining, wingMax, wingThreshold) => {
        const centerRemaining = Number(remaining.ctr || 0);
        let left;
        if (centerRemaining > 0) {
            left = required >= wingThreshold + centerRemaining
                ? wingMax
                : (required - centerRemaining) / 2;
        } else {
            left = required >= wingThreshold ? wingMax : required / 2;
        }
        const center = required <= wingThreshold
            ? centerRemaining
            : required - left - left;
        return {left, ctr: center, right: left};
    };

    const basePlan = (aircraftType, required, remaining = {}, actual = {}) => {
        if (!Number.isFinite(required)) return null;
        if (aircraftType === "B757") {
            return planThreeTank(required, remaining, 14.6, 29.2);
        }
        if (aircraftType === "B767ER") {
            return planThreeTank(required, remaining, 40.2, 80.4);
        }
        if (aircraftType === "A300") {
            const centerRemaining = Number(remaining.ctr || 0);
            const outboard = required >= 16.4 ? 8.2 : (required - 4.1) / 2;
            let inboard;
            if (centerRemaining > 0 && required < 78.6) {
                inboard = ((required - outboard - outboard) / 2)
                    - (centerRemaining / 2);
            } else {
                inboard = required >= 78.6
                    ? 31.1
                    : (required - outboard - outboard) / 2;
            }
            const center = required >= 109.7
                ? 31.1
                : required - outboard - inboard - inboard - outboard;
            const trim = required <= 109.7
                ? 0
                : required - outboard - inboard - center - inboard - outboard;
            return {
                l_out: outboard,
                l_in: inboard,
                ctr: center,
                r_in: inboard,
                r_out: outboard,
                tt: trim,
            };
        }
        if (aircraftType === "B747-400") {
            const leftOutboard = required >= 117.168 ? 29.292 : required / 4;
            const leftInboard = required >= 244.41
                ? 84.058
                : Number(actual.main_l_in || 0);
            const mainTotal = (leftOutboard + leftInboard) * 2;
            const reserve = required >= 163.51
                ? 8.857
                : (required - mainTotal) / 2;
            return {
                main_l_out: leftOutboard,
                main_l_in: leftInboard,
                main_r_in: leftInboard,
                main_r_out: leftOutboard,
                reserve_2_l: reserve,
                reserve_3_r: reserve,
                center_wing: required - mainTotal - reserve - reserve,
            };
        }
        if (aircraftType === "B747-8") {
            const leftOutboard = required >= 183.688
                ? 35.644
                : Number(actual.main_l_out || 0);
            const leftInboard = required >= 285.206
                ? 96.681
                : Number(actual.main_l_in || 0);
            const reserve = required >= 94.712
                ? 10.278
                : (required - 53.6) / 4;
            return {
                main_l_out: leftOutboard,
                main_l_in: leftInboard,
                main_r_in: leftInboard,
                main_r_out: leftOutboard,
                reserve_1_l: reserve,
                reserve_4_r: reserve,
                center_wing: required
                    - ((leftOutboard + leftInboard) * 2)
                    - (reserve * 2),
            };
        }
        return null;
    };

    const layouts = {
        B757: {pairs: [["left", "right"]], balance: "ctr"},
        B767ER: {pairs: [["left", "right"]], balance: "ctr"},
        A300: {
            pairs: [["l_out", "r_out"], ["l_in", "r_in"]],
            balance: "tt",
        },
        "B747-400": {
            pairs: [
                ["main_l_out", "main_r_out"],
                ["main_l_in", "main_r_in"],
                ["reserve_2_l", "reserve_3_r"],
            ],
            balance: "center_wing",
        },
        "B747-8": {
            pairs: [
                ["main_l_out", "main_r_out"],
                ["main_l_in", "main_r_in"],
                ["reserve_1_l", "reserve_4_r"],
            ],
            balance: "center_wing",
        },
    };
    const pounds = value => Math.round(value * 1000);
    const finalNeo = (actual, allowance) => Math.floor((pounds(actual) - pounds(allowance)) / 100) / 10;
    const displayFuel = (value) => {
        if (!Number.isFinite(value)) return "INCOMPLETE";
        const lbs = Math.round(value * 10000) / 10;
        return lbs % 100 ? String(lbs / 1000) : (lbs / 1000).toFixed(1);
    };

    // Mirror _rebalance_remaining_floors in pounds, including a possible half-pound split.
    const rebalance = (type, planned, remaining, limit) => {
        const pairs = layouts[type].pairs;
        const sides = [pairs.map(p => p[0]), pairs.map(p => p[1])];
        const wings = sides.flat();
        const neutral = Object.keys(planned).filter(k => !wings.includes(k));
        let result = Object.fromEntries(Object.entries(planned).map(([k,v]) => [k,pounds(v)]));
        const floor = k => Math.max(0,pounds(remaining?.[k] || 0));
        const sum = (p,side) => side.reduce((total,k) => total + p[k],0);
        const imbalance = p => Math.abs(sum(p,sides[0]) - sum(p,sides[1]));
        const allowed = limit ?? imbalance(result);
        const reduce = (p,group,amount,first) => {
            const space = k => p[k] - floor(k);
            const keys = [...group].sort((a,b) => (b===first)-(a===first) || space(b)-space(a));
            for (const key of keys) {
                const take = Math.min(amount, Math.max(0,space(key)));
                p[key] -= take;
                amount -= take;
            }
            return amount === 0;
        };
        for (const k of neutral) {
            const half = (floor(k)-result[k])/2;
            if (half<=0) continue;
            const candidate = {...result,[k]:floor(k)};
            if (sides.every(side => reduce(candidate,side,half))) result=candidate;
        }
        const excess = k => floor(k)-result[k];
        for (const k of wings.sort((a,b) => excess(b)-excess(a) || (a>b ? -1 : 1))) {
            if (excess(k)<=0) continue;
            const candidate = {...result,[k]:floor(k)};
            const mirror = pairs.find(p=>p.includes(k)).find(other=>other!==k);
            const opposite = sides[0].includes(k) ? sides[1] : sides[0];
            if (reduce(candidate,opposite,excess(k),mirror)) result=candidate;
        }
        if (Object.keys(result).some(k => result[k] < floor(k)) || imbalance(result) > allowed) {
            return null;
        }
        return Object.fromEntries(Object.entries(result).map(([k,v]) => [k,v/1000]));
    };

    const roundBaseDistribution = (aircraftType, planned, required) => {
        if (!planned || !Number.isFinite(required)) return planned;
        const layout = layouts[aircraftType];
        if (!layout) return planned;
        const rounded = {...planned};
        layout.pairs.forEach(([left, right]) => {
            const pair = Math.round((planned[left] + planned[right]) * 4000);
            const totalTenths = Math.sign(pair) * Math.round(Math.abs(pair) / 400);
            rounded[left] = Math.ceil(totalTenths / 2) / 10;
            rounded[right] = Math.floor(totalTenths / 2) / 10;
        });
        rounded[layout.balance] = (pounds(required) - Object.entries(rounded)
            .filter(([tank]) => tank !== layout.balance)
            .reduce((sum, [, value]) => sum + pounds(value), 0)) / 1000;
        return rounded;
    };

    const planFuelByTank = ({
        aircraftType,
        required,
        remaining,
        actual,
        apuRunning,
        apuAllowance,
        apuSource,
        lateralLimitLbs = null,
        applyFloors = true,
    }) => {
        if (apuRunning === null) return null;
        let planned = roundBaseDistribution(
            aircraftType,
            basePlan(aircraftType, required, remaining, actual),
            required
        );
        if (!planned) return null;
        // Match the server: accept the complete base before adding APU once.
        if (applyFloors) {
            planned = rebalance(aircraftType, planned, remaining, lateralLimitLbs);
            if (!planned) return null;
        }
        if (apuRunning) {
            if (!Number.isFinite(apuAllowance) || !(apuSource in planned)) {
                return null;
            }
            // A neutral-tank split may leave a half pound on each side.
            planned[apuSource] = (Math.round(planned[apuSource] * 2000) + 2 * pounds(apuAllowance)) / 2000;
        }
        return planned;
    };

    const calculateApuAllowance = ({
        plannedDepartureUtc,
        windowMinutes,
        confirmedAtMs,
        rate,
        uplift = false,
    }) => {
        const departureMs = Date.parse(plannedDepartureUtc);
        if (!Number.isFinite(departureMs) || !Number.isFinite(rate) || rate < 0) {
            return null;
        }
        const effectiveDepartureMs = departureMs + (windowMinutes * 60000);
        if (!Number.isFinite(effectiveDepartureMs) || !Number.isFinite(confirmedAtMs)) return null;
        const millis = BigInt(Math.max(0, effectiveDepartureMs - confirmedAtMs));
        const scaledRate = BigInt(Math.round(rate * 10000));
        // Rate is K-lb/hour to four decimals. Round once, in integer units.
        const step = uplift ? 100n : 50n;
        const unit = 36000000n * step;
        return Number(((millis * scaledRate + unit - 1n) / unit) * step) / 1000;
    };

    const remainingReadingsComplete = (tankCodes, remaining) => (
        tankCodes.length > 0
        && tankCodes.every((tankCode) => Number.isFinite(remaining[tankCode]))
    );

    const api = {
        basePlan, finalNeo, displayFuel,
        calculateApuAllowance,
        planFuelByTank,
        roundBaseDistribution,
        remainingReadingsComplete,
    };
    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
    if (typeof window !== "undefined") {
        window.NeoScorpionFuelPlanning = api;
    }
    if (typeof document === "undefined") return;

    const sanitizeKlb = (value) => {
        const raw = String(value ?? "");
        if (/[-+eE,\s]/.test(raw)) return "";
        const match = raw.match(/(?:\d+(?:\.\d{0,2})?|\.\d{0,2})/);
        return match ? match[0] : "";
    };
    const initializeReadings = (scope) => scope.querySelectorAll([
        'input[name="required_fuel"]', 'input[name="inbound_fuel"]',
        'input[name="apu_override_allowance"]',
        'input[name^="remaining_"]', 'input[name^="actual_"]',
        'input[name^="correct_actual_"]',
    ].join(",")).forEach((input) => {
        if (input.hasAttribute("data-k-lb-input")) return;
        input.setAttribute("data-k-lb-input", "");
        input.inputMode = "decimal";
        // Fueler autosave validates the complete draft before sending it.
        if (!input.closest("[data-fuel-autosave]")) {
            input.addEventListener("input", () => { input.value = sanitizeKlb(input.value); });
        }
    });

    const numberOrNull = (value) => {
        if (String(value ?? "").trim() === "") return null;
        const parsed = Number(value);
        return Number.isFinite(parsed) ? parsed : null;
    };
    const displayApuAllowance = (value) => {
        const text = displayFuel(value);
        return text === "INCOMPLETE" ? "APU INCOMPLETE" : `APU ${text}`;
    };

    const initialize = (scope = document) => {
    initializeReadings(scope);
    scope.querySelectorAll("[data-fuel-planning-form]").forEach((form) => {
        if (form.dataset.planningReady) return;
        form.dataset.planningReady = "true";
        const card = form.closest("[data-fuel-data-card]");
        const apuRunningInput = form.querySelector("[data-apu-running]");
        const apuSourceInput = form.querySelector("[data-apu-source]");
        const apuSourceWrap = form.querySelector("[data-apu-source-wrap]");
        const apuOverrideEnabled = form.querySelector("[data-apu-override-enabled]");
        const apuOverrideWrap = form.querySelector("[data-apu-override-wrap]");
        const apuOverrideValueWrap = form.querySelector("[data-apu-override-value-wrap]");
        const apuOverrideValue = form.querySelector("[data-apu-override-value]");
        const apuUseRecommended = form.querySelector("[data-apu-use-recommended]");
        const apuUseManual = form.querySelector("[data-apu-use-manual]");
        const apuChoiceOutput = form.querySelector("[data-apu-choice-output]");
        const plannedEntryCue = form.querySelector("[data-planned-entry-cue]");
        if (!card || !apuRunningInput || !apuSourceInput) return;

        const initialApuRunning = form.dataset.initialApuRunning;
        const persistedAllowanceLbs = numberOrNull(
            form.dataset.persistedApuAllowanceLbs
        );
        const persistedAutomaticAllowanceLbs = numberOrNull(
            form.dataset.persistedAutomaticApuAllowanceLbs
        );
        const requiredLbs = numberOrNull(form.dataset.requiredLbs);
        const required = requiredLbs === null ? null : requiredLbs / 1000;
        const rate = Number(form.dataset.effectiveApuRate);
        const windowMinutes = Number(form.dataset.windowMinutes || 0);

        const update = () => {
            const selectedApu = apuRunningInput.value;
            const apuRunning = selectedApu === "yes"
                ? true
                : selectedApu === "no"
                ? false
                : null;
            const sourceRequired = apuRunning === true;
            apuSourceWrap.hidden = !sourceRequired;
            apuSourceInput.disabled = !sourceRequired;
            apuSourceInput.required = sourceRequired;
            if (!sourceRequired) apuSourceInput.value = "";
            if (apuOverrideWrap) apuOverrideWrap.hidden = !sourceRequired;
            const overrideEnabled = apuOverrideEnabled?.value === "1";
            if (apuOverrideValueWrap) {
                apuOverrideValueWrap.hidden = !sourceRequired;
            }
            if (!sourceRequired && apuOverrideEnabled) {
                apuOverrideEnabled.value = "0";
                if (apuOverrideValue) apuOverrideValue.value = "";
            }

            let automaticAllowance = null;
            if (apuRunning === false) {
                automaticAllowance = 0;
            } else if (apuRunning === true) {
                automaticAllowance = (
                    initialApuRunning === "yes" && (
                        persistedAutomaticAllowanceLbs !== null
                        || persistedAllowanceLbs !== null
                    )
                )
                    ? (persistedAutomaticAllowanceLbs ?? persistedAllowanceLbs) / 1000
                    : calculateApuAllowance({
                        plannedDepartureUtc: form.dataset.plannedDepartureUtc,
                        windowMinutes,
                        confirmedAtMs: Date.now(),
                        rate,
                        uplift: form.dataset.uplift === "1",
                    });
            }
            const overrideAllowance = (
                apuRunning === true && overrideEnabled
                    ? numberOrNull(apuOverrideValue?.value)
                    : null
            );
            const allowance = overrideAllowance ?? automaticAllowance;

            const remaining = {};
            const actual = {};
            const tankCodes = [];
            form.querySelectorAll("[data-fuel-reading]").forEach((input) => {
                const value = numberOrNull(input.value);
                const target = input.dataset.fuelReading === "remaining"
                    ? remaining
                    : actual;
                target[input.dataset.tankCode] = (
                    input.dataset.fuelReading === "actual" && value === null
                        ? 0
                        : value
                );
                if (input.dataset.fuelReading === "remaining") {
                    tankCodes.push(input.dataset.tankCode);
                }
            });
            const remainingComplete = remainingReadingsComplete(tankCodes, remaining);
            const planned = remainingComplete
                ? planFuelByTank({
                    aircraftType: form.dataset.aircraftType,
                    required,
                    remaining,
                    actual,
                    apuRunning,
                    apuAllowance: allowance,
                    apuSource: apuSourceInput.value,
                    lateralLimitLbs: numberOrNull(form.dataset.lateralLimit),
                    applyFloors: form.dataset.defuel !== "1",
                })
                : null;
            if (plannedEntryCue) plannedEntryCue.hidden = remainingComplete;

            const automaticOutput = form.querySelector("[data-apu-automatic-output]");
            if (automaticOutput) automaticOutput.textContent = displayFuel(automaticAllowance);
            const overrideOutput = card.querySelector("[data-apu-override-output]");
            if (overrideOutput) overrideOutput.textContent = (
                overrideAllowance === null ? "-" : displayFuel(overrideAllowance)
            );
            const allowanceOutput = card.querySelector("[data-apu-allowance-output]");
            if (allowanceOutput) allowanceOutput.textContent = (
                apuRunning === true && allowance !== null
                    ? `USING ${displayApuAllowance(allowance).replace("APU ", "")} ${overrideEnabled ? "MANUAL" : "RECOMMENDED"}`
                    : displayApuAllowance(allowance)
            );
            if (apuChoiceOutput) {
                apuChoiceOutput.textContent = (
                    apuRunning === true && allowance !== null
                        ? `USING ${displayApuAllowance(allowance).replace("APU ", "")} ${overrideEnabled ? "MANUAL" : "RECOMMENDED"}`
                        : ""
                );
            }
            const calculatedReference = card.querySelector("[data-apu-calculated-reference]");
            if (calculatedReference) {
                calculatedReference.textContent = `Calculated: ${displayApuAllowance(automaticAllowance).replace("APU ", "")}`;
            }
            const targetOutput = card.querySelector("[data-fuel-load-output]");
            if (targetOutput) targetOutput.textContent = displayFuel(
                required !== null && allowance !== null ? required + allowance : null
            );
            const selectedSourceOption = apuSourceInput.selectedOptions?.[0];
            const sourceOutput = card.querySelector("[data-apu-source-output]");
            if (sourceOutput) sourceOutput.textContent = (
                sourceRequired && apuSourceInput.value
                    ? selectedSourceOption?.textContent || "-"
                    : "-"
            );
            form.querySelectorAll("[data-planned-tank]").forEach((cell) => {
                const value = planned?.[cell.dataset.plannedTank];
                cell.textContent = Number.isFinite(value)
                    ? displayFuel(value)
                    : "-";
            });
            // Shared live readouts use complete measured input, never the
            // planning algorithm's zero placeholder for missing Actuals.
            const sumReadings = kind => {
                const fields=Array.from(form.querySelectorAll(`[data-fuel-reading="${kind}"]`));
                const values=fields.map(c=>numberOrNull(c.value));
                return values.length && values.every(v=>v!==null && v>=0)
                    ? values.reduce((a,b)=>a+pounds(b),0)/1000 : null;
            };
            const actualTotal=sumReadings('actual'),remainingTotal=sumReadings('remaining');
            [['[data-actual-total]',actualTotal],['[data-remaining-total]',remainingTotal],
                ['[data-planned-total]',planned && tankCodes.every(c=>Number.isFinite(planned[c]))
                    ? tankCodes.reduce((n,c)=>n+planned[c],0) : null],
                ['[data-neo-fuel-output]',actualTotal!==null && allowance!==null ? finalNeo(actualTotal,allowance) : null]]
                .forEach(([selector,value])=>{const output=card.querySelector(selector);if(output)output.textContent=value===null?'INCOMPLETE':displayFuel(value);});
            const directButton=form.querySelector('[data-direct-entry-complete]');
            if(directButton) {
                const ready=actualTotal!==null && (!sourceRequired || (apuSourceInput.value && allowance!==null));
                directButton.disabled=!ready;
                const feedback=form.querySelector('[data-direct-entry-feedback]');
                if(feedback)feedback.textContent=ready?'Ready to record Dispatcher completion. No truck inventory movement.':'Enter measured Actual for every tank; confirm APU source if APU YES is selected.';
            }
        };

        apuUseRecommended?.addEventListener("click", () => {
            if (apuOverrideEnabled) apuOverrideEnabled.value = "0";
            if (apuOverrideValue) apuOverrideValue.value = "";
            update();
        });
        apuUseManual?.addEventListener("click", () => {
            const manualAllowance = numberOrNull(apuOverrideValue?.value);
            if (manualAllowance === null || manualAllowance < 0) {
                apuOverrideValue?.focus();
                return;
            }
            if (apuOverrideEnabled) apuOverrideEnabled.value = "1";
            update();
        });
        form.addEventListener("input", update);
        form.addEventListener("change", update);
        update();
    });
    };
    api.initialize = initialize;
    // Dispatch loads this library for its shared modal only. Leave its existing
    // inline field handling to the Dispatch controller.
    if (!document.querySelector("[data-fuel-dispatch-live]")) initialize();
})();
