(() => {
  'use strict';
  let nextError = 0;

  function status(node, text, state = '') {
    if (!node) return;
    node.dataset.feedbackState = state;
    node.setAttribute('role', state === 'error' ? 'alert' : 'status');
    node.textContent = text;
    node.hidden = !text;
  }

  function focus(control) {
    for (let parent = control.parentElement; parent; parent = parent.parentElement) {
      if (parent instanceof HTMLDetailsElement) parent.open = true;
    }
    control.focus();
  }

  function attach(form) {
    const errors = new Map();
    const controls = form.elements || form.querySelectorAll('input, select, textarea');
    for (const control of controls) {
      if (control.getAttribute('aria-invalid') !== 'true') continue;
      const error = control.nextElementSibling;
      if (error?.matches('.form-feedback-field')) errors.set(control, error);
    }
    function clear(control) {
      const error = errors.get(control);
      if (!error) return;
      error.remove();
      control.removeAttribute('aria-invalid');
      const ids = (control.getAttribute('aria-describedby') || '').split(' ').filter(id => id && id !== error.id);
      if (ids.length) control.setAttribute('aria-describedby', ids.join(' '));
      else control.removeAttribute('aria-describedby');
      errors.delete(control);
    }
    return {
      clear,
      clearAll() {
        for (const control of errors.keys()) clear(control);
      },
      mark(control, message) {
        clear(control);
        const error = document.createElement('span');
        error.className = 'form-feedback form-feedback-field';
        error.id = `form-field-error-${++nextError}`;
        status(error, message, 'error');
        control.setAttribute('aria-invalid', 'true');
        control.setAttribute('aria-describedby', [control.getAttribute('aria-describedby'), error.id].filter(Boolean).join(' '));
        control.after(error);
        errors.set(control, error);
      },
    };
  }

  // These forms use normal POST navigation. Keep native validation rules and
  // render their messages at the controls without submitting invalid drafts.
  const nativeForms = new WeakSet();
  function bindNative(form) {
    if (nativeForms.has(form)) return;
    nativeForms.add(form);
    const fields = attach(form);
    form.noValidate = true;
    form.addEventListener('input', event => fields.clear(event.target));
    form.addEventListener('change', event => fields.clear(event.target));
    for (const control of form.elements) {
      if (form.contains(control)) continue;
      control.addEventListener('input', () => fields.clear(control));
      control.addEventListener('change', () => fields.clear(control));
    }
    form.addEventListener('submit', event => {
      if (event.submitter?.formNoValidate) return;
      fields.clearAll();
      const invalid = Array.from(form.elements).find(control => control.willValidate && !control.validity.valid);
      if (!invalid) return;
      event.preventDefault();
      fields.mark(invalid, invalid.validationMessage);
      focus(invalid);
    });
    const rejected = Array.from(form.elements).find(control => control.getAttribute('aria-invalid') === 'true');
    if (rejected) {
      for (let parent = rejected; parent; parent = parent.parentElement) {
        if (getComputedStyle(parent).display === 'none') return;
      }
      focus(rejected);
    }
  }

  window.NeoFormFeedback = {attach, focus, status, bindNative};
  document.querySelectorAll('form[data-field-validation]').forEach(bindNative);
})();
