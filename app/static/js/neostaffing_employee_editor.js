(() => {
  'use strict';
  const dialog = document.querySelector('[data-employee-editor]');
  if (!dialog) return;
  const content = dialog.querySelector('[data-employee-editor-content]');
  const confirmation = document.querySelector('[data-employee-delete-confirm]');
  const transferDialog = document.querySelector('[data-employee-transfer-dialog]');
  const transferForm = transferDialog?.querySelector('[data-employee-transfer-form]');
  let transferOwner = null;
  let confirmedForm = null;
  const stateKey = 'neostaffing.employee-editor.return';
  let busy = false, opener = null;
  const error = message => {
    const node = content.querySelector('[data-employee-error]');
    window.NeoFormFeedback.status(node, message, 'error');
  };
  const close = () => { if (!busy) { dialog.close(); opener?.focus({preventScroll:true}); } };
  const remember = () => {
    const scroll = document.querySelector('[data-roster-scroll]');
    const first = [...document.querySelectorAll('[data-final-door-target]')].find(el => !el.hidden);
    sessionStorage.setItem(stateKey, JSON.stringify({url:location.pathname + location.search,
      y:window.scrollY, x:scroll?.scrollLeft || 0, page:Number(first?.dataset.rosterColumn || 0),
      search:document.querySelector('[data-roster-search]')?.value || ''}));
  };
  const reload = (target = null) => {
    remember(); dialog.close();
    // Keep the originating filters; a person_id deep link must not reopen a
    // successfully saved/deleted employee when the roster refreshes.
    const url = new URL(target || location.href, location.href);
    if (!target) url.searchParams.delete('person_id');
    const saved = JSON.parse(sessionStorage.getItem(stateKey)); saved.url = url.pathname + url.search;
    if (target) Object.assign(saved, {y:0, x:0, page:0, search:''});
    sessionStorage.setItem(stateKey, JSON.stringify(saved));
    location.replace(saved.url);
  };
  const post = async (url, form, extra = {}) => {
    const body = new FormData(form);
    Object.entries(extra).forEach(([key,value]) => body.set(key,value));
    const isTransfer = extra.confirm_transfer === 'yes';
    const controller = extra.confirm_delete === 'yes' || isTransfer ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(),30000) : null;
    const unknown = isTransfer ? 'Transfer could not be confirmed. Reopen the employee and check the current Work Area before retrying; your entries remain here.' :
      'Deletion could not be confirmed. Check the roster or Employee Recovery before retrying; your entries remain here.';
    try {
      let response;
      try {
        response = await fetch(url, {method:'POST', body,signal:controller?.signal,
          headers:{'X-CSRFToken':document.querySelector('meta[name="csrf-token"]')?.content || ''}});
      } catch (cause) { if (controller) throw new Error(unknown); throw cause; }
      const payload = await response.json().catch(() => ({error:controller ? unknown : 'Unable to save. Please try again.'}));
      if (!response.ok || payload.ok !== true) {
        const failure = new Error(payload.error || (controller ? unknown : 'Unable to save. Please try again.'));
        failure.fieldErrors = payload.field_errors;
        throw failure;
      }
      return payload;
    } finally { if (timer !== null) clearTimeout(timer); }
  };
  const open = async (id, origin = 'people', previewTransfer = null) => {
    if (busy) return;
    opener = document.activeElement;
    const url = new URL(dialog.dataset.editorUrl, location.href);
    if (id) url.searchParams.set('person_id', id);
    else url.searchParams.set('origin', origin);
    try {
      const response = await fetch(url);
      if (!response.ok) throw new Error('Unable to open employee. Refresh and try again.');
      content.innerHTML = await response.text();
      if (!dialog.open) dialog.showModal();
      const form = content.querySelector('form');
      const start = form.querySelector('[data-employee-start]');
      const final = form.querySelector('[data-employee-final]');
      let manualFinal = !!final?.value && final.value !== start?.value;
      final?.addEventListener('change', () => { manualFinal = !!final.value; });
      const syncStart = () => {
        if (!start) return;
        const type = start.selectedOptions[0]?.dataset.areaType;
        if (type === 'Door' && !manualFinal) final.value = start.value;
        const initial = form.querySelector('[data-employee-initial-area]');
        if (initial) initial.value = start.value;
      };
      start?.addEventListener('change', syncStart); syncStart();
      const phone = form.elements.phone_number;
      phone.addEventListener('input', () => {
        const digits = phone.value.replace(/\D/g,'').slice(0,10);
        phone.value = digits.length > 6 ? `${digits.slice(0,3)}-${digits.slice(3,6)}-${digits.slice(6)}` :
          digits.length > 3 ? `${digits.slice(0,3)}-${digits.slice(3)}` : digits;
      });
      const date = form.elements.seniority_date;
      const validation = window.NeoStaffingPersonValidation.attach(form);
      const classification = form.elements.classification;
      const syncSeniority = () => { date.required = !date.dataset.optionalSeniority.split(' ').includes(classification.value); date.setAttribute('aria-required', String(date.required)); };
      classification.addEventListener('change', syncSeniority); syncSeniority();
      const conversion = form.querySelector('[data-employee-classification-change]');
      const transferButton = form.querySelector('[data-employee-transfer]');
      if (conversion) {
        const confirm = form.elements.confirm_classification_change;
        const flow = form.querySelector('.employee-shift-fields');
        const area = form.elements.editor_work_area_id;
        const source = form.elements.editor_assignment_source;
        const originalArea = () => source?.selectedOptions?.[0]?.dataset.unitId || source?.dataset.unitId || '';
        const management = () => classification.selectedOptions[0]?.parentElement.label === 'Management';
        let lastManagement = management();
        const syncFlow = () => {
          if (!flow) return;
          flow.hidden = flow.disabled = Boolean(management() || (area?.value && area.value !== originalArea()));
        };
        const syncArea = chosen => {
          if (!area) return;
          for (const option of area.options) {
            const allowed = !option.value || option.dataset.classifications.split(' ').includes(classification.value);
            option.hidden = option.disabled = !allowed;
          }
          area.value = [...area.options].some(option => option.value === chosen && !option.disabled) ? chosen : '';
          area.required = area.hasAttribute('data-scoped-placement') &&
            classification.value !== classification.dataset.currentClassification;
        };
        const syncConversion = () => {
          const changing = classification.value !== classification.dataset.currentClassification;
          conversion.hidden = !changing;
          confirm.disabled = !changing;
          confirm.required = changing;
          confirm.checked = false;
          if (transferButton) transferButton.hidden = changing;
          syncArea(management() === lastManagement ? area?.value : '');
          lastManagement = management();
          syncFlow();
        };
        source?.addEventListener('change', () => {
          syncArea(management() === (source.selectedOptions?.[0]?.value.startsWith('management:')) ? originalArea() : '');
          syncFlow();
        });
        area?.addEventListener('change', syncFlow);
        classification.addEventListener('change', syncConversion);
        syncConversion();
      }
      const savedFields = JSON.stringify([...new FormData(form)].filter(([key]) => key !== 'csrf_token'));
      const mutate = async (url, extra = {}) => {
        if (busy) return;
        busy = true; form.setAttribute('aria-busy','true');
        form.querySelectorAll('button').forEach(button => { button.disabled = true; });
        try {
          const result = await post(url, form, extra);
          reload(result.redirect_url);
        }
        catch (cause) {
          if (extra.confirm_delete || cause.fieldErrors === undefined && !form.elements.creation_flow) error(cause.message);
          else validation.show(cause.fieldErrors === undefined
            ? 'The save could not be confirmed. Check the roster before retrying. Your entries are still here.'
            : cause.message, cause.fieldErrors);
        }
        finally { busy = false; form.removeAttribute('aria-busy'); form.querySelectorAll('button').forEach(button => { button.disabled = false; }); }
      };
      form.addEventListener('submit', event => {
        event.preventDefault();
        if (!busy && validation.validate()) { syncStart(); void mutate(form.action); }
      });
      content.querySelector('[data-employee-close]').addEventListener('click', close);
      form.querySelector('[data-employee-delete]')?.addEventListener('click', () => {
        if (busy || !confirmation) return;
        confirmedForm = form;
        confirmation.querySelector('[data-delete-employee-name]').textContent = form.dataset.deleteName;
        confirmation.querySelector('[data-delete-employee-id]').textContent = form.dataset.deleteId;
        confirmation.showModal();
      });
      form.employeeDelete = () => mutate(form.dataset.deleteUrl,
        {confirm_delete:'yes',confirmed_employee_id:form.dataset.deleteId});
      transferButton?.addEventListener('click', event => {
        if (busy || !transferForm) return;
        if (savedFields !== JSON.stringify([...new FormData(form)].filter(([key]) => key !== 'csrf_token'))) {
          error('Save your employee or Shift Flow edits before transferring. Your entries are still here.'); return;
        }
        transferOwner = form;
        transferForm.action = event.currentTarget.dataset.transferUrl;
        transferForm.querySelector('[data-transfer-fields]').replaceChildren(content.querySelector('[data-employee-transfer-fields]').content.cloneNode(true));
        transferForm.querySelector('[data-transfer-error]').hidden = true;
        const destination = transferForm.elements.destination_work_area_id;
        const source = transferForm.elements.source_assignment_id;
        if (previewTransfer) {
          const {sourceId, destinationId} = previewTransfer;
          previewTransfer = null;
          if (!(source.value === sourceId || [...(source.options || [])].some(option => option.value === sourceId)) ||
              ![...destination.options].some(option => option.value === destinationId)) {
            error('The selected placement changed. Review the current Work Area before transferring.'); return;
          }
          source.value = sourceId;
          destination.value = destinationId;
        }
        const currentPath = transferForm.querySelector('[data-transfer-current-path]');
        if (currentPath) {
          const syncSource = () => { currentPath.textContent = source.selectedOptions[0]?.textContent || ''; };
          source.addEventListener('change',syncSource); syncSource();
        }
        const syncDestination = () => { transferForm.querySelector('[data-transfer-shift-note]').hidden = destination.selectedOptions[0]?.dataset.shift !== 'yes'; };
        destination.addEventListener('change', syncDestination); syncDestination();
        transferDialog.showModal();
      });
      if (previewTransfer) {
        if (transferButton) transferButton.click();
        else error('This employee no longer has a Work Area that can be transferred.');
      }
    } catch (cause) { content.textContent = cause.message; if (!dialog.open) dialog.showModal(); }
  };
  dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
  confirmation?.querySelector('[data-employee-delete-cancel]').addEventListener('click', () => {
    confirmation.close(); confirmedForm = null;
    content.querySelector('[data-employee-delete]')?.focus({preventScroll:true});
  });
  confirmation?.querySelector('[data-employee-delete-confirmed]').addEventListener('click', () => {
    if (busy || !confirmedForm || !content.contains(confirmedForm)) return;
    const form = confirmedForm; confirmedForm = null; confirmation.close();
    void form.employeeDelete();
  });
  confirmation?.addEventListener('cancel', () => { confirmedForm = null; });
  transferForm?.querySelector('[data-transfer-cancel]').addEventListener('click', () => {
    if (!busy) { transferDialog.close(); transferOwner?.querySelector('[data-employee-transfer]')?.focus(); transferOwner = null; }
  });
  transferDialog?.addEventListener('cancel', event => { if (busy) event.preventDefault(); else transferOwner = null; });
  transferForm?.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || !transferOwner || !content.contains(transferOwner)) return;
    busy = true;
    transferForm.setAttribute('aria-busy','true');
    transferForm.querySelectorAll('button').forEach(button => { button.disabled = true; });
    const feedback = transferForm.querySelector('[data-transfer-error]'); feedback.hidden = true;
    try { await post(transferForm.action,transferForm,{confirm_transfer:'yes'}); transferDialog.close(); reload(); }
    catch (cause) { feedback.textContent = cause.message; feedback.hidden = false; }
    finally { busy = false; transferForm.removeAttribute('aria-busy'); transferForm.querySelectorAll('button').forEach(button => { button.disabled = false; }); }
  });
  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const add = event.target.closest('[data-employee-add]');
    if (add) { event.preventDefault(); void open(null, add.dataset.employeeAdd); return; }
    const anchor = event.target.closest('a[href]');
    if (!anchor || !anchor.closest('.neostaffing-people-console,[data-shift-roster]')) return;
    const url = new URL(anchor.href, location.href);
    const id = url.searchParams.get('person_id');
    if (id && !url.searchParams.has('inspect') && ['/neostaffing/people','/neostaffing/shift-flow'].includes(url.pathname)) {
      event.preventDefault(); void open(id);
    }
  });
  document.addEventListener('neostaffing:edit-employee', event => { void open(event.detail.personId); });
  document.addEventListener('neostaffing:preview-transfer', event => {
    void open(event.detail.personId, 'people', event.detail);
  });
  try {
    const saved = JSON.parse(sessionStorage.getItem(stateKey) || 'null');
    if (saved?.url === location.pathname + location.search) {
      sessionStorage.removeItem(stateKey);
      const search = document.querySelector('[data-roster-search]');
      const next = document.querySelector('[data-roster-next]');
      for (let n = 0; next && n < 12; n++) {
        const first = [...document.querySelectorAll('[data-final-door-target]')].find(el => !el.hidden);
        if (Number(first?.dataset.rosterColumn || 0) >= saved.page || next.disabled) break;
        next.click();
      }
      if (search) { search.value = saved.search; search.dispatchEvent(new Event('input')); }
      requestAnimationFrame(() => { const scroll = document.querySelector('[data-roster-scroll]'); if (scroll) scroll.scrollLeft = saved.x; window.scrollTo(0,saved.y); });
    }
  } catch (_) { /* A stale return snapshot must not block editing. */ }
  if (dialog.dataset.initialPerson) void open(dialog.dataset.initialPerson);
})();
