(() => {
  'use strict';
  const unknown = 'The save could not be confirmed. Check the roster before retrying. Your entries are still here.';
  const pickers = {
    initial_assignment_unit_ids: '[data-assignment-search]',
    initial_work_area_unit_id: '[data-employee-area-search], [data-employee-start]',
  };
  let nextError = 0;

  function checkSeniority(input) {
    const text = input.value.trim();
    if (!text) return '';
    const us = /^([0-9]{2})\/([0-9]{2})\/([0-9]{2}|[0-9]{4})$/.exec(text);
    const iso = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/.exec(text);
    const message = 'Enter a valid seniority date in MM/DD/YYYY format (two or four year digits).';
    if (!us && !iso) return message;
    const month = Number(us ? us[1] : iso[2]), day = Number(us ? us[2] : iso[3]);
    const short = Boolean(us && us[3].length === 2);
    let year = Number(us ? us[3] : iso[1]);
    if (short) {
      const current = new Date().getUTCFullYear();
      year += Math.floor((current - year) / 100) * 100;
    }
    const date = new Date(0);
    date.setUTCFullYear(year, month - 1, day);
    if (year < 1 || date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) {
      return message;
    }
    if (short) input.value = `${us[1]}/${us[2]}/${String(year).padStart(4, '0')}`;
    return '';
  }

  function attach(form) {
    const summary = form.querySelector('[data-person-save-error], [data-employee-error]');
    const date = form.elements.seniority_date;
    const errors = new Map();
    function clear(input) {
      const error = errors.get(input);
      if (!error) return;
      error.remove();
      input.removeAttribute('aria-invalid');
      const descriptions = (input.getAttribute('aria-describedby') || '').split(' ').filter(id => id && id !== error.id);
      if (descriptions.length) input.setAttribute('aria-describedby', descriptions.join(' '));
      else input.removeAttribute('aria-describedby');
      errors.delete(input);
    }
    function mark(input, message) {
      clear(input);
      const error = document.createElement('span');
      error.id = `staffing-person-error-${++nextError}`;
      error.className = 'neostaffing-person-field-error';
      error.textContent = message;
      error.setAttribute('role', 'alert');
      input.setAttribute('aria-invalid', 'true');
      input.setAttribute('aria-describedby', [input.getAttribute('aria-describedby'), error.id].filter(Boolean).join(' '));
      input.after(error);
      errors.set(input, error);
    }
    function focus(input) {
      for (let parent = input.parentElement; parent; parent = parent.parentElement) {
        if (parent instanceof HTMLDetailsElement) parent.open = true;
      }
      input.focus();
    }
    function show(message, fieldErrors = {}) {
      const targets = new Map();
      for (const [field, reason] of Object.entries(fieldErrors)) {
        const input = (pickers[field] && form.querySelector(pickers[field])) || form.elements.namedItem(field);
        if (input instanceof HTMLElement && input.type !== 'hidden' && !input.disabled) {
          mark(input, reason);
          targets.set(input, reason);
        }
      }
      const first = Array.from(form.elements).find(input => targets.has(input));
      if (first) focus(first);
      else {
        summary.textContent = message;
        summary.hidden = false;
        focus(summary);
      }
    }
    function clearEdited(event) {
      const input = event.target;
      clear(input);
      if (pickers[input.name]) clear(form.querySelector(pickers[input.name]));
      if (input.name === 'classification' && date && !date.value.trim()) clear(date);
      summary.hidden = true;
    }
    form.noValidate = true;
    summary.tabIndex = -1;
    form.addEventListener('input', clearEdited);
    form.addEventListener('change', clearEdited);
    date?.addEventListener('input', event => {
      if (event.inputType !== 'insertText' || !/^[0-9]$/.test(event.data || '') ||
          date.selectionStart !== date.value.length || date.selectionEnd !== date.value.length) return;
      // Preserve the keyboard shortcut of typing digits without separators.
      // Pasted or otherwise malformed dates are left intact for validation.
      if (/^[0-9]{3}$/.test(date.value) || /^[0-9]{2}\/[0-9]{3}$/.test(date.value)) {
        date.value = date.value.slice(0, -1) + '/' + date.value.slice(-1);
      }
    });
    date?.addEventListener('blur', () => checkSeniority(date));
    return {
      show,
      validate() {
        for (const input of errors.keys()) clear(input);
        summary.hidden = true;
        const dateError = date ? checkSeniority(date) : '';
        for (const input of form.elements) {
          const message = input === date
            ? dateError || (date.required && !date.value.trim() ? 'Seniority date is required.' : '')
            : input.willValidate && input.validationMessage;
          if (!message) continue;
          mark(input, message);
          focus(input);
          return false;
        }
        return true;
      },
    };
  }

  window.NeoStaffingPersonValidation = {attach};
  document.querySelectorAll('[data-inline-person-create]').forEach(form => {
    const validation = attach(form);
    let busy = false;
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (busy || !validation.validate()) return;
      busy = true;
      const body = new FormData(form);
      body.set('inline_create', '1');
      form.inert = true;
      form.setAttribute('aria-busy', 'true');
      let result;
      try {
        const response = await fetch(form.action, {method: 'POST', body, redirect: 'error'});
        const payload = await response.json();
        if (response.ok && payload.ok === true && payload.redirect_url) {
          window.location.assign(payload.redirect_url);
          return;
        }
        result = payload;
      } catch {
        result = {error: unknown};
      }
      busy = false;
      form.inert = false;
      form.removeAttribute('aria-busy');
      validation.show(result.error || unknown, result.field_errors);
    });
  });
})();
