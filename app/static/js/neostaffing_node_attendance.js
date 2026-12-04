/* One signed row per save. Failed/stale writes are never replayed. */
(() => {
  'use strict';
  const form = document.querySelector('[data-attendance-autosave]');
  if (!form) return;
  const controls = Array.from(form.querySelectorAll('select[name^="status_"]'));
  const {status} = window.NeoFormFeedback;
  form.addEventListener('submit', event => event.preventDefault());
  form.addEventListener('change', async event => {
    const select = event.target;
    if (!controls.includes(select) || select.disabled) return;
    const notice = select.nextElementSibling;
    const id = select.name.slice('status_'.length);
    const original = form.querySelector(`[name="original_${id}"]`);
    const data = new FormData();
    data.set('sort_date_operation_id', form.querySelector('[name="sort_date_operation_id"]').value);
    data.set(select.name, select.value);
    data.set(original.name, original.value);
    for (const control of controls) control.disabled = true;
    status(notice, 'Saving…');
    try {
      const token = document.querySelector('meta[name="csrf-token"]')?.content;
      const response = await fetch(form.action || window.location.href, {method:'POST', body:data,
        headers:{Accept:'application/json', ...(token ? {'X-CSRFToken':token} : {})}});
      const payload = await response.json();
      if (!response.ok || !payload.ok || !payload.rows?.[id]) throw new Error(payload.error || 'Attendance was not saved. Reload before trying again.');
      select.value = payload.rows[id].status;
      original.value = payload.rows[id].original;
      for (const counter of document.querySelectorAll('[data-attendance-count]')) {
        if (!payload.counts) break;
        const value = payload.counts[counter.dataset.attendanceCount] || 0;
        counter.textContent = value;
        const item = counter.closest('[data-attendance-summary-item]');
        if (item) item.hidden = !value;
      }
      status(notice, 'Saved.', 'success');
    } catch (error) {
      status(notice, `Not saved. ${error.message || 'Reload to verify current attendance.'}`, 'error');
    } finally {
      for (const control of controls) control.disabled = false;
    }
  });
})();
