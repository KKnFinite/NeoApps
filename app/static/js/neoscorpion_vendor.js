/* Refresh live data and truck-specific controls from the canonical revision. */
(() => {'use strict';
 document.addEventListener('change',event=>{const select=event.target.closest('[data-vendor-driver-assignment] select[name=user_id]');if(select)select.form.elements.expected_driver_truck_id.value=select.selectedOptions[0]?.dataset.currentTruck||'';});
 document.addEventListener('click',event=>{const button=event.target.closest('[data-fuel-verification-skip]');if(button)button.closest('details').open=false;});
 const root=document.querySelector('[data-vendor-refresh]');if(!root)return;
 const access = document.querySelector('[data-vendor-access]');
 let revision = JSON.stringify(JSON.parse(root.dataset.revision));
 let pendingPage = null;
 let denied = false;
 const missionsSelector = '[data-vendor-sort-missions]';
 function hasDraft(scope) {
    return !!scope && (scope.querySelector('[data-vendor-rejected-draft]') ||
        Array.from(scope.querySelectorAll('form input:not([type=hidden]), form select')).some(control => {
            if (!(control instanceof HTMLSelectElement)) return control.value !== control.defaultValue;
            const initial = Array.from(control.options).find(option => option.defaultSelected) || control.options[0];
            return control.value !== (initial?.value ?? '');
        }));
 }

 function showDenied(message) {
    denied = true;
    controller.setEnabled(false);
    pendingPage = null;
    access.setAttribute('role', 'alert');
    access.textContent = message;
 }

 function updateTruckRegions() {
    if (!pendingPage || document.activeElement?.closest('form')) return;
    const live = access.querySelector('[data-vendor-live]');
    live.replaceChildren(...pendingPage.querySelector('[data-vendor-live]').childNodes);
    const controls = access.querySelector('[data-vendor-truck-controls]');
    const nextControls = pendingPage.querySelector('[data-vendor-truck-controls]');
    if (controls && nextControls && controls.dataset.vendorTruckControls !== nextControls.dataset.vendorTruckControls) {
        if (hasDraft(controls)) return;
        controls.replaceChildren(...nextControls.childNodes);
        controls.dataset.vendorTruckControls = nextControls.dataset.vendorTruckControls;
    }
    pendingPage = null;
 }

 async function refresh(cycle) {
    if (denied || !cycle.current()) return;
    const options = {credentials: 'same-origin', cache: 'no-store', signal: cycle.signal};
    try {
        const response = await fetch(root.dataset.revisionUrl, options);
        if (!cycle.current()) return;
        if (response.status === 204) return; // Server closed the Sort gate.
        if (response.redirected || response.status === 401) {
            showDenied('Your session ended. Sign in again.');
            window.location.replace(root.dataset.loginUrl);
            return;
        }
        if (response.status === 403) {
            const error = await response.json().catch(() => ({}));
            if (!cycle.current()) return;
            showDenied(error.error || 'Operational access revoked.');
            if (root.dataset.previewExit || root.dataset.workspaceUrl) {
                window.location.replace(root.dataset.previewExit || root.dataset.workspaceUrl);
            }
            return;
        }
        if (!response.ok) return;
        const state = await response.json();
        if (!cycle.current()) return;
        const next = JSON.stringify(state);
        if (revision === next) {
            updateTruckRegions();
            return;
        }
        pendingPage = null;
        if (!state.sort_missions_revision && document.activeElement?.closest('form')) return;

        const waiting = root.dataset.waiting === 'true';
        if (waiting) {
            const previous = JSON.parse(revision);
            const controlsChanged = ['operation_id', 'status', 'supervisor', 'claim', 'trucks'].some(
                key => JSON.stringify(previous[key]) !== JSON.stringify(state[key]));
            if (controlsChanged) {
                if (!hasDraft(access)) window.location.reload();
                return;
            }
        }
        const page = await fetch(root.dataset.refreshPage || location.href, options);
        if (!cycle.current()) return;
        if (page.redirected || page.status === 403) {
            showDenied('Operational access changed. Return to Fuel Truck Driver for your status.');
            if (page.redirected) window.location.replace(root.dataset.loginUrl);
            else if (root.dataset.previewExit || root.dataset.workspaceUrl) window.location.replace(root.dataset.previewExit || root.dataset.workspaceUrl);
            return;
        }
        if (!page.ok) return;
        const doc = new DOMParser().parseFromString(await page.text(), 'text/html');
        if (!cycle.current()) return;
        if (!doc.querySelector(waiting ? '[data-waiting="true"]' : '[data-vendor-live]')) {
            if (root.dataset.workspaceUrl) {
                showDenied('Operational access changed. Return to Fuel Truck Driver for your status.');
                window.location.replace(root.dataset.workspaceUrl);
            }
            return;
        }
        const missions = access.querySelector(missionsSelector);
        const nextMissions = doc.querySelector(missionsSelector);
        if (missions && nextMissions) missions.replaceWith(nextMissions);
        else if (missions) missions.remove();
        else if (nextMissions && 'supervisor_revision' in state) access.prepend(nextMissions);
        else if (nextMissions) access.append(nextMissions);

        revision = next;
        if (waiting) return;
        pendingPage = doc;
        updateTruckRegions();
    } catch (_) {
        // Keep the current form during a transient network failure.
    }
 }

 if (!window.NeoLiveUpdates) return;
 const controller = window.NeoLiveUpdates.create({
    root: access, intervalMs: 10000, continuousWhileVisible: true, poll: refresh,
 });
 controller.setServerStatus({auto_refresh_enabled: true});
})();
