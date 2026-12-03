(() => {
  'use strict';
  const queues = new Map();
  const clockDigits = value => /^[0-9]{2}:[0-9]{2}$/.test(value) ? value.replace(':', '') : value;
  const validClock = value => /^[0-9]{4}$/.test(value) && +value.slice(0, 2) < 24 && +value.slice(2) < 60;
  const roots = id => [...document.querySelectorAll('[data-rain-override-mission]')].filter(el => el.dataset.rainOverrideMission === id);
  const note = (root, text, error = false) => {
    root.querySelector('[data-rain-override-message]').textContent = text;
    root.classList.toggle('is-error', error);
  };
  const submit = (root, value, action = 'edit', confirmed = false) => {
    const id = root.dataset.rainOverrideMission, field = root.dataset.rainOverrideField;
    const sequence = root._rainSequence = (root._rainSequence || 0) + 1;
    root._rainPendingClear = action === 'clear' ? sequence : null;
    root.dataset.rainOverrideDirty = 'true';
    note(root, 'SAVING');
    const work = async () => {
      if (sequence !== root._rainSequence) return;
      try {
        const response = await fetch('/neorain/override', {
          method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({mission_id: +id, field, value, action, confirmed,
            expected_version: root.dataset.rainOverrideVersion})
        });
        const payload = await response.json();
        if (!response.ok || !payload.ok) throw new Error(payload.error || 'Save failed. Reload before retrying.');
        // ETD's single box includes the existing planned fallback after reset.
        // Keep the API's canonical value/writeback contract unchanged.
        const displayValue = payload.cleared ? '' : (field === 'etd' ? (payload.row?.etd || payload.value || '') : payload.value);
        for (const other of roots(id)) {
          other.dataset.rainOverrideVersion = payload.version;
          if (other.dataset.rainOverrideField !== field) continue;
          const readout = other.querySelector('[data-rain-override-readout]');
          if (readout) readout.textContent = displayValue || '\u2014';
          const checkbox = other.querySelector('[data-rain-override-checkbox]');
          if (checkbox) { checkbox.checked = payload.value === true; checkbox.dataset.saved = String(checkbox.checked); }
          other.dataset.rainOverrideAuthority = payload.source;
          other.dataset.rainOverrideDetail = payload.sync_detail || '';
          if (other !== root && other.dataset.rainOverrideDirty !== 'true') {
            const input = other.querySelector('[data-rain-override-time]');
            if (input) input.value = String(displayValue || '');
          }
        }
        document.querySelectorAll('[data-neorain-mission-id]').forEach(row => {
          if (row.dataset.neorainMissionId !== id) return;
          row.dataset.missionVersion = payload.version;
          if (row.matches('[data-neorain-inbound-row]')) {
            const {sta, eta, block_in: actual} = payload.row;
            row.classList.toggle('neorain-inbound-row--blocked-in', Boolean(actual));
            row.querySelectorAll('[data-arrival-eta]').forEach(el => { el.hidden = Boolean(actual); });
            row.querySelectorAll('[data-neorain-display="sta"]').forEach(el => { el.textContent = sta || ''; });
            row.querySelectorAll('[data-neorain-display="eta"]').forEach(el => { el.textContent = eta || ''; });
            row.querySelectorAll('[data-neorain-display="connecting_flight"]').forEach(el => {
              el.textContent = payload.row.connecting_flight || '';
              el.title = payload.row.connecting_outbound || '';
            });
            row.querySelectorAll('[data-neorain-display="ground_time"]').forEach(el => {
              el.textContent = payload.row.ground_time || '';
              el.classList.toggle('neorain-ground-time-warning', Boolean(payload.row.ground_time_warning));
            });
            const block = row.querySelector('[data-neorain-display="block_in"]');
            if (block) block.textContent = actual || '\u2014';
          } else if (row.matches('[data-neorain-outbound-row]')) {
            for (const field of ['etd', 'ramp_load_complete', 'crew_load_complete', 'official_block_out', 'status', 'no_return']) {
              row.querySelectorAll(`[data-neorain-display="${field}"]`).forEach(el => {
                el.textContent = payload.row[field] || '';
              });
            }
            row.dataset.neorainNoReturn = String(Boolean(payload.row.no_return));
            row.classList.toggle('neorain-outbound-row--no-return', Boolean(payload.row.no_return));
          }
          row.querySelectorAll('[data-neorain-display="mobile_status"]').forEach(el => {
            el.textContent = payload.row.mobile_status || payload.row.status || '';
            el.title = payload.row.status || '';
          });
          row.querySelectorAll('[data-neorain-display="mobile_no_return"]').forEach(el => {
            el.textContent = payload.row.no_return ? '✓' : '';
            el.setAttribute('aria-label', payload.row.no_return ? 'No Return confirmed' : '');
          });
          row.querySelectorAll('[data-neorain-display="arrival_variance"], [data-neorain-display="departure_variance"]')
            .forEach(el => { el.textContent = payload.row.arrival_variance || payload.row.departure_variance || '-'; });
          window.NeoRainBoard?.applyOperationalRow(row, payload.row);
        });
        if (payload.flight_data) {
          root.closest("[data-neorain-board-page]")?.dispatchEvent(
            new CustomEvent("neorain:late-summary", {detail: {flightData: payload.flight_data}}));
        }
        if (sequence === root._rainSequence) {
          const input = root.querySelector('[data-rain-override-time]');
          if (input) input.value = String(displayValue || '');
          delete root.dataset.rainOverrideDirty;
          root._rainPendingClear = null;
          note(root, payload.sync_detail || (action === 'reset' ? 'Reset saved.' : (action === 'clear' ? 'Cleared.' : 'Saved.')));
        }
      } catch (error) {
        if (sequence !== root._rainSequence) return;
        root._rainPendingClear = null;
        note(root, error.message, true);
        const checkbox = root.querySelector('[data-rain-override-checkbox]');
        if (checkbox) { checkbox.checked = checkbox.dataset.saved === 'true'; delete root.dataset.rainOverrideDirty; }
        // Invalid/stale time remains an explicit unsaved draft, never falsely saved.
      }
    };
    const next = (queues.get(id) || Promise.resolve()).then(work, work);
    queues.set(id, next);
  };
  // One reset action for the selected field; no controls repeated in each row.
  let selected = null;
  let resetting = null;

  const choose = root => {
    const tools = document.querySelector('[data-rain-reset-tools]');
    selected = root;
    if (!tools) return;
    const button = tools.querySelector('[data-rain-reset-selected]');
    button.disabled = !root;
    const label = root ? root.getAttribute('aria-label') : '';
    tools.querySelector('[data-rain-reset-selection]').textContent = label;
    const target = tools.dataset?.rainResetTarget || 'Google';
    button.title = root ? 'Reset ' + label + ' to ' + target : 'Select a time or checkbox to reset it to ' + target;
  };
  document.addEventListener('focusin', event => {
    if (event.target.matches('[data-rain-override-time], [data-rain-override-checkbox]') && !event.target.disabled) {
      choose(event.target.closest('[data-rain-override-mission]'));
      // Replace a saved clock with four numeric keystrokes, while partial drafts
      // retain their selection/caret and can still be edited in place.
      if (event.target.matches('[data-rain-override-time]') && event.target.value.includes(':') && validClock(clockDigits(event.target.value))) {
        event.target.select();
        event.target._rainReplaceClock = true;
      }
    } else if (!event.target.closest('[data-rain-reset-tools]')) choose(null);
  });
  document.addEventListener('click', event => {
    if (!event.target.closest('[data-rain-reset-selected]') || !selected || !selected.isConnected) return;
    resetting = null;
    submit(selected, null, 'reset');
  });
  document.addEventListener('pointerdown', event => {
    // Clicking Reset is one reset action, not a clear followed by reset.
    resetting = event.target.closest('[data-rain-reset-selected]') ? selected : null;
  });
  const clearOnBlur = input => {
    const root = input.closest('[data-rain-override-mission]');
    if (input.value !== '' || root.dataset.rainOverrideDirty !== 'true' ||
        root._rainPendingClear === root._rainSequence) return;
    submit(root, null, 'clear');
  };
  document.addEventListener('focusout', event => {
    if (!event.target.matches('[data-rain-override-time]') || event.target.disabled || event.target.readOnly) return;
    if (resetting === event.target.closest('[data-rain-override-mission]')) return;
    clearOnBlur(event.target);
  });
  document.addEventListener('pointercancel', () => {
    if (resetting?.isConnected) {
      const input = resetting.querySelector('[data-rain-override-time]');
      if (input) clearOnBlur(input);
    }
    resetting = null;
  });
  document.addEventListener('pointerup', event => {
    if (!resetting || event.target.closest('[data-rain-reset-selected]')) return;
    // A canceled Reset gesture still saves the intentional deletion on blur.
    const input = resetting.querySelector('[data-rain-override-time]');
    if (input && document.activeElement !== input) clearOnBlur(input);
    resetting = null;
  });
  document.addEventListener('keydown', event => {
    // WebKit can restore the tap caret after focus. Select before its first
    // numeric insertion/maxlength check, while navigation/deletion keeps caret editing.
    if (!event.target.matches('[data-rain-override-time]') || !event.target._rainReplaceClock) return;
    if (/^[0-9]$/.test(event.key)) event.target.select();
    if (!['Shift', 'Control', 'Alt', 'Meta'].includes(event.key)) delete event.target._rainReplaceClock;
  });
  document.addEventListener('input', event => {
    if (!event.target.matches('[data-rain-override-time]')) return;
    delete event.target._rainReplaceClock;
    const root = event.target.closest('[data-rain-override-mission]');
    root.dataset.rainOverrideDirty = 'true';
    // Every keystroke supersedes older responses, including blank/partial drafts.
    root._rainSequence = (root._rainSequence || 0) + 1;
    const raw = event.target.value;
    const digits = clockDigits(raw);
    if (validClock(digits)) submit(root, digits);
    else note(root, raw.length >= 4 ? 'Invalid time.' : 'Enter four digits.', raw.length >= 4);
  });
  document.addEventListener('change', event => {
    if (!event.target.matches('[data-rain-override-checkbox]')) return;
    const root = event.target.closest('[data-rain-override-mission]'), input = event.target;
    let confirmed = false;
    if (root.dataset.rainOverrideField === 'no_return' && !input.checked && input.dataset.saved === 'true') {
      confirmed = window.confirm('Correct No Return? Recorded Block-Out and completed milestones will not be erased.');
      if (!confirmed) { input.checked = true; return; }
    }
    submit(root, input.checked, 'edit', confirmed);
  });
})();
