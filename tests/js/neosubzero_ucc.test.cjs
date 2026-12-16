/* Focused live-revision and rejected-save regression harness; real UI is covered
   separately by Chromium/WebKit against the Flask application. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture() {
    const listeners = {};
    const classList = {add(){}, remove(){}, toggle(){}, contains(){return false;}};
    const feedback = {hidden:true, textContent:'', classList};
    const currentLink = {hidden:true};
    let replacements = 0, forecastReplacements = 0, poll, serverRevision = 'r2', getCount = 0;
    const board = {replaceWith(){ replacements++; }};
    const upcoming = {replaceWith(){ forecastReplacements++; }};
    const root = {
        dataset:{revision:'r1',revisionUrl:'/neosubzero/ucc/revision',refreshIntervalMs:'1000',refreshStatus:'{}',uccMobileView:'ramp',uccSelectedRamp:'Bravo'}, classList,
        closest(){return null;},
        querySelectorAll(){return [];},
        querySelector(selector){
            return {'[data-ucc-feedback]':feedback,'[data-ucc-current-link]':currentLink,'[data-ucc-live-board]':board,'[data-ucc-upcoming]':upcoming}[selector] || null;
        },
        addEventListener(name, callback){listeners[name] = callback;},
        dispatchEvent(){},
    };
    const next = {cloneNode(){return this;},dataset:{revision:'r2'},querySelectorAll(){return [];},querySelector(selector){return ['[data-ucc-live-board]','[data-ucc-upcoming]'].includes(selector) ? {} : null;}};
    const document = {body:{classList},documentElement:{},querySelector(){return root;},addEventListener(){},activeElement:null};
    const window = {
        addEventListener(){},
        matchMedia(){return {matches:false};},localStorage:{getItem(){return null;}},
        setTimeout,clearTimeout,scrollY:100,scrollTo(){},location:{origin:'http://fixture.test',href:'http://fixture.test/neosubzero/ucc'},
        history:{replaceState(_state,_title,url){window.location.href=String(url);}},
        NeoFormFeedback:{status:(node,message,state)=>Object.assign(node,{textContent:message,state,hidden:!message})},
        NeoLiveUpdates:{watch:(_root,notify)=>notify(true),active:()=>true,displayed:()=>true,create(options){poll=options.poll;return {setIntervalMs(){},setServerStatus(){}};}},
    };
    const calls=[];
    const context = {
        window,document,URL,CSS:{escape: String},AbortController,CustomEvent:class {},
        FormData:class {set(){}},
        DOMParser:class {parseFromString(){return {querySelector(){next.dataset.revision=serverRevision;return next;}};}},
        fetch:async (url,options={}) => {
            calls.push({url:String(url), options});
            if(options.method === 'POST')return {ok:false,json:async()=>({ok:false,error:'Staffing changed. Review current values.'})};
            getCount++;
            if(String(url).includes('/revision'))return {ok:true,json:async()=>({ok:true,revision:serverRevision,changed:true,refresh:{}})};
            return {ok:true,text:async()=>'<isolated UCC markup>'};
        },
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../../app/static/js/neosubzero_ucc.js'),'utf8'),context);
    return {root,feedback,currentLink,calls,listeners,poll:(current=()=>true)=>poll({signal:new AbortController().signal,current}),set revision(value){serverRevision=value;},get replacements(){return replacements;},get forecastReplacements(){return forecastReplacements;},get getCount(){return getCount;}};
}

(async () => {
    const f = fixture();
    assert.equal(f.root.dataset.uccMobileView,'ramp');
    assert.equal(f.root.dataset.uccSelectedRamp,'Bravo');
    f.root.dataset.dirty='true';
    const paused = fixture();
    await paused.poll(() => false);
    assert.equal(paused.getCount, 1, 'A stale revision cannot start a DUCC fragment request');
    let guards = 0;
    await paused.poll(() => ++guards <= 2);
    assert.equal(paused.getCount, 3, 'Interrupted after starting a DUCC fragment request');
    assert.equal(paused.replacements, 0, 'A stale DUCC fragment cannot replace the active crew board');
    await f.poll();
    assert.equal(f.root.dataset.revision,'r1','A deferred draft must not consume the server revision');
    assert.equal(f.replacements,0,'Staffing forms are not replaced during a draft');
    assert.equal(f.forecastReplacements,1,'Relocated forecasts stay live without replacing focused staffing forms');
    assert.equal(f.root.dataset.uccSelectedRamp,'Bravo','Critical live refresh preserves selected ramp during drafts');
    assert.equal(new URL(f.calls[1].url).searchParams.get('fragment'),'1');
    await f.poll();
    assert.equal(f.getCount,3,'Unchanged pending revision only polls, without fetching the fragment again');
    f.revision = 'r3';
    await f.poll();
    assert.equal(f.forecastReplacements,2,'New aircraft or weather revisions still refresh during the draft');
    delete f.root.dataset.dirty;
    await f.poll();
    assert.equal(f.root.dataset.revision,'r3','The latest pending revision reconciles after editing');
    assert.equal(f.replacements,1);
    await f.poll();
    assert.equal(f.replacements,1,'Unchanged data does not rerender forms');
    const form={dataset:{dirty:'true'},action:'http://fixture.test/neosubzero/ucc',closest(){return f.root;},querySelectorAll(){return [];},contains(){return false;}};
    let prevented=false;
    await f.listeners.submit({target:form,defaultPrevented:false,preventDefault(){prevented=true;},submitter:null});
    assert.ok(prevented,'UCC mutations stay on the current page');
    assert.equal(f.root.dataset.saving,undefined,'Rejected saves always release the saving latch');
    assert.equal(form.dataset.dirty,'true','Rejected saves preserve the draft');
    assert.match(f.feedback.textContent,/Staffing changed/);
    assert.equal(f.currentLink.hidden,false,'Conflict recovery is visible');
    assert.equal(f.calls.filter(c=>c.options.method==='POST').length,1,'No silent conflict retries');
    f.root.dataset.dirty='true';
    const requests=f.calls.length;
    f.listeners.click({target:{closest(selector){return selector==='[data-ucc-ramp-select]'?{dataset:{uccRampSelect:'Echo'}}:null;}}});
    assert.equal(f.root.dataset.uccSelectedRamp,'Echo');
    assert.equal(f.calls.length,requests,'Changing the ramp does not submit or fetch operational data');
    f.listeners.click({target:{closest(selector){return selector==='[data-ucc-view]'?{dataset:{uccView:'staffing'}}:null;}}});
    assert.equal(f.root.dataset.uccMobileView,'staffing');
    assert.equal(f.root.dataset.dirty,'true','Changing the lens preserves an unsaved staffing draft');
    console.log('UCC live revision, draft preservation, visible conflict, and no-retry checks passed.');
})().catch(error=>{console.error(error);process.exitCode=1;});
