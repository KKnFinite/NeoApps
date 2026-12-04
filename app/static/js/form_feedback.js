(() => {
  'use strict';
  let nextError = 0;
  const attached = new WeakMap();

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
    if (attached.has(form)) return attached.get(form);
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
    const feedback = {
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
    attached.set(form, feedback);
    return feedback;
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

  const contextualPosts = new WeakMap();
  document.addEventListener('submit', async event => {
    const form = event.target;
    const key = form.dataset?.contextualPost;
    if (event.defaultPrevented || !key) return;
    const button = event.submitter;
    if ((button?.getAttribute('formmethod') || (form.getAttribute('method') || 'get')).toLowerCase() !== 'post') return;
    const url = new URL(button?.getAttribute('formaction') || form.getAttribute('action') || location.href, location.href);
    if (url.origin !== location.origin) return;
    const lock = window.NeoInteraction?.begin(form, button);
    if (!lock) return;
    event.preventDefault();
    document.querySelectorAll(`[data-feedback-receipt="${CSS.escape(key)}"]`).forEach(receipt => receipt.remove());
    let context = contextualPosts.get(form);
    if (!context) {
      const output = document.createElement('p');
      output.className = 'form-feedback';
      form.append(output);
      context = {output, fields: attach(form)};
      contextualPosts.set(form, context);
    }
    const {output, fields} = context;
    fields.clearAll();
    status(output, 'Saving…');
    const waitingControls = Array.from(form.elements).filter(control =>
      !control.disabled && ['INPUT', 'SELECT', 'TEXTAREA'].includes(control.tagName) &&
      !['hidden', 'submit', 'button', 'image', 'reset'].includes(control.type));
    const unlock = () => waitingControls.forEach(control => { control.disabled = false; });
    try {
      const body = new FormData(form, button || undefined);
      waitingControls.forEach(control => { control.disabled = true; });
      const response = await fetch(url, {method: 'POST', body, redirect: 'manual',
        headers: {'X-NeoApps-Contextual-Form': key}});
      const result = await response.json();
      unlock();
      if (response.ok && result.redirect) {
        const destination = new URL(result.redirect, location.href);
        if (destination.origin !== location.origin) throw new Error();
        const page = location.pathname + location.search;
        const samePage = destination.pathname + destination.search === page;
        if (samePage) {
          try {
            sessionStorage.setItem('neoapps.same-page-scroll.v1',
              JSON.stringify({page, y: scrollY, savedAt: Date.now()}));
          } catch (_) { /* Scroll preservation is optional. */ }
        }
        lock.reset();
        if (samePage && (destination.hash || location.hash)) {
          // A hash-only navigation would leave the old page and its draft in place.
          history.replaceState(history.state, '', destination);
          location.reload();
        } else {
          location.assign(destination);
        }
        return;
      }
      const control = form.elements.namedItem(result.field || '');
      if (control?.willValidate && control.value === body.get(control.name)) {
        fields.mark(control, result.error);
        focus(control);
        status(output, '');
      } else {
        status(output, result.error || 'The save could not be confirmed. Check the current values before trying again.', 'error');
      }
    } catch (_) {
      status(output, 'The save could not be confirmed. Your entries are still here. Check the current values before trying again.', 'error');
    } finally {
      unlock();
      lock.reset();
    }
  });
})();
