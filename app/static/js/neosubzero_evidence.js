(() => {
    'use strict';
    const root=document.querySelector('[data-evidence-root]');
    if (!root) return;
    const output=root.querySelector('[data-evidence-feedback]');
    const feedback=window.NeoFormFeedback;
    const outputs=new WeakMap();
    const notify=(message,state='',form=null)=>{
        const details=form?.closest('details:not([open])');
        const outside=state==='success' && details;
        let target=output;
        if (form) {
            target=outputs.get(form);
            if (!target) {
                target=document.createElement('p');
                target.dataset.evidenceFormFeedback='';
                outputs.set(form,target);
            }
            if (outside && target.previousElementSibling!==details) details.after(target);
            else if (!outside && target.parentElement!==form) form.append(target);
        }
        target.classList.add('form-feedback');
        feedback.status(target,message,state);
    };
    let busy=false;
    const key=form=>['subzero.evidence',root.dataset.userId,root.dataset.operationId,form.action,...['record_id','action'].map(n=>form.elements[n]?.value || '')].join(':');
    const forms=[...root.querySelectorAll('[data-evidence-form]')];
    root.querySelector('[data-evidence-reload]')?.addEventListener('click',()=>{
        if (busy) return;
        if (root.querySelector('form[data-dirty="true"]') && !window.confirm('Discard unsaved entries on this screen and reload current server values?')) return;
        try {forms.forEach(form=>sessionStorage.removeItem(key(form)));} catch (_) {notify('Browser storage could not be cleared. Open current values in a new tab.','error');return;}
        location.reload();
    });
    const save=form=>{
        try {sessionStorage.setItem(key(form),JSON.stringify([...new FormData(form)].filter(([name])=>name!=='csrf_token')));} catch (_) { /* Keep the visible draft. */ }
    };
    forms.forEach(form=>{
        const fields=feedback.attach(form);
        form.addEventListener('invalid',event=>{
            event.preventDefault();
            fields.mark(event.target,event.target.validationMessage);
            const first=Array.from(form.elements).find(field=>field.willValidate && !field.validity.valid);
            if (first===event.target) feedback.focus(first);
        },true);
        try {
            const stored=JSON.parse(sessionStorage.getItem(key(form)) || 'null');
            const draft=stored?.filter(([name])=>name!=='csrf_token');
            if (draft && draft.length!==stored.length) sessionStorage.setItem(key(form),JSON.stringify(draft));
            if (draft) {
                draft.forEach(([name,value])=>{
                    const input=form.elements[name];
                    if (!input || name==='csrf_token') return;
                    if (input.tagName==='SELECT' && value && ![...input.options].some(option=>option.value===value)) {
                        const option=document.createElement('option');option.value=value;option.textContent='PREVIOUS SELECTION ('+value+') — REVIEW';input.append(option);
                    }
                    if (input.type==='checkbox') input.checked=input.value===value; else input.value=value;
                });
                form.dataset.dirty='true';root.dataset.dirty='true';
                for (let parent=form.parentElement;parent;parent=parent.parentElement)
                    if (parent instanceof HTMLDetailsElement) parent.open=true;
                notify('Unsaved entries restored with their original version. If rejected, open current values to resolve the conflict.','',form);
            }
        } catch (_) { /* The canonical form stays available. */ }
        const remember = ({target}) => {fields.clear(target);form.dataset.dirty='true';root.dataset.dirty='true';save(form);};
        form.addEventListener('input',remember);
        form.addEventListener('change',remember);
        form.addEventListener('submit',async event=>{
            event.preventDefault();if(busy)return;
            busy=true;save(form);
            const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),25000);
            const buttons=[...form.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);
            fields.clearAll();
            notify('SAVING…','',form);
            try {
                const body=new FormData(form);
                if(event.submitter?.name)body.set(event.submitter.name,event.submitter.value);
                const response=await fetch(form.action,{method:'POST',body,signal:abort.signal,headers:{'X-Requested-With':'XMLHttpRequest','Accept':'application/json'}});
                const result=await response.json();
                if(!response.ok || !result.ok) {
                    const field = form.elements.namedItem(result.field || '');
                    if (field?.willValidate && field.value === body.get(field.name)) {
                        fields.mark(field,result.error);
                        feedback.focus(field);
                        notify('','',form);
                        return;
                    }
                    throw new Error(result.error || 'Save rejected. Your entries were kept.');
                }
                try{
                    sessionStorage.removeItem(key(form));
                    sessionStorage.setItem('subzero.evidence.result',JSON.stringify({form:key(form), message:result.message || 'Saved.'}));
                }catch(_){}
                delete form.dataset.dirty;location.reload();
            } catch(error) {
                notify(error.name==='AbortError' ? 'Save could not be confirmed. Your entries were kept; check current values before retrying. No automatic retry was sent.' : error.message || 'Save failed. Your entries were kept.','error',form);
            } finally {clearTimeout(timer);busy=false;buttons.forEach(b=>b.disabled=false);}
        });
    });
    try {
        const receipt=sessionStorage.getItem('subzero.evidence.result');
        if (receipt) {
            sessionStorage.removeItem('subzero.evidence.result');
            const result=JSON.parse(receipt);
            notify(result.message,'success',forms.find(form=>key(form)===result.form));
        }
    } catch (_) { /* Receipt from an earlier asset version. */ }
})();
