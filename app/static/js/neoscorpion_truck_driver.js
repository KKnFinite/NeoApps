(() => {
    "use strict";
    const root=document.querySelector("[data-truck-driver]");
    if (!root) return;
    const feedback = window.NeoFormFeedback;
    const fieldsByForm = new WeakMap();
    const fieldsFor = form => {
        if (!fieldsByForm.has(form)) fieldsByForm.set(form, feedback.attach(form));
        return fieldsByForm.get(form);
    };
    root.addEventListener("invalid", event => {
        const field = event.target;
        const form = field.form;
        if (!form?.matches("[data-driver-form]")) return;
        event.preventDefault();
        form.dataset.driverDirty = "true";
        fieldsFor(form).mark(field, field.validationMessage);
        if (field === Array.from(form.elements).find(control => control.willValidate && !control.validity.valid)) {
            feedback.focus(field);
        }
    }, true);
    root.addEventListener("click",event => {
        const reset=event.target.closest("[data-driver-reset]");
        if (!reset) return;
        const form=reset.closest("[data-driver-form]");
        form.reset(); form.dataset.driverDirty="false";
        fieldsFor(form).clearAll();
        feedback.status(form.querySelector("[data-driver-save-status]"), "");
        document.dispatchEvent(new Event("neoscorpion:driver-selection-saved"));
    });
    root.addEventListener("input",event => {
        const form=event.target.closest("[data-driver-form]");
        if (form) {
            form.dataset.driverDirty="true";
            fieldsFor(form).clear(event.target);
        }
    });
    root.addEventListener("change",event => {
        const form=event.target.closest("[data-driver-form]");
        if (!form) return;
        form.dataset.driverDirty="true";
        fieldsFor(form).clear(event.target);
        const truck=form.querySelector("[data-driver-truck]");
        const person=form.querySelector("[data-driver-person]");
        form.elements.expected_driver_id.value=truck.selectedOptions[0]?.dataset.driverId || "";
        if (form.hasAttribute("data-driver-management")) {
            if (event.target===truck) person.value=form.elements.expected_driver_id.value;
            form.elements.expected_driver_truck_id.value=person.selectedOptions[0]?.dataset.currentTruckId || "";
        }
    });
    root.addEventListener("submit",async event => {
        const form=event.target.closest("[data-driver-form]");
        if (!form) return;
        event.preventDefault();
        if (form.dataset.driverSaving==="true") return;
        form.dataset.driverDirty="true";
        form.dataset.driverSaving="true";
        fieldsFor(form).clearAll();
        const status=form.querySelector("[data-driver-save-status]");
        const button=form.querySelector("button[type=submit]");
        button.disabled=true; feedback.status(status, "Saving…");
        try {
            const response=await fetch(form.action,{method:"POST",body:new FormData(form),credentials:"same-origin",
                headers:{Accept:"application/json"},cache:"no-store"});
            const payload=await response.json();
            if (!response.ok || payload.ok!==true) {
                const field = payload.field && form.elements.namedItem(payload.field);
                const message = payload.error || "Driver selection failed.";
                if (field instanceof HTMLElement) {
                    fieldsFor(form).mark(field, message);
                    feedback.focus(field);
                    feedback.status(status, "");
                } else feedback.status(status, message, "error");
                return;
            }
            form.dataset.driverDirty="false";
            feedback.status(status, payload.changed ? "Driver selection saved." : "Driver selection is already current.",
                payload.changed ? "success" : "info");
            document.dispatchEvent(new Event("neoscorpion:driver-selection-saved"));
        } catch (_) { feedback.status(status, "The save could not be confirmed. Check the current driver before retrying.", "error"); }
        finally { form.dataset.driverSaving="false"; button.disabled=false; }
    });
})();
