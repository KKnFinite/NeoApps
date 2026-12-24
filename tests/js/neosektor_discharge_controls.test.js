const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const tick = () => new Promise(resolve => setImmediate(resolve));

function harness(canEdit=true) {
    const listeners={}, orderListeners={}, elements=[];
    const key=s=>s.replace(/^\[data-|\]$/g,'').split('=')[0].replace(/-([a-z])/g,(_,c)=>c.toUpperCase());
    const match=(e,s)=>key(s) in e.dataset && (!s.includes('=') || e.dataset[key(s)]===s.split('"')[1]);
    const node=dataset=>{
        const e={dataset,checked:false,value:'4',disabled:!canEdit,attrs:{},
            matches:s=>match(e,s), closest:s=>match(e,s)?e:null,
            setAttribute(k,v){this.attrs[k]=v;}, focus(){},setPointerCapture(){}};
        elements.push(e); return e;
    };
    const cut=node({dischargeCut:''});
    const stop=node({dischargeStop:''});
    const dialog=node({dischargeStopConfirm:''});
    dialog.open=false;
    dialog.showModal=()=>{dialog.open=true;};
    dialog.addEventListener=(name,fn)=>{dialog[name+'Handler']=fn;};
    dialog.close=(value=dialog.returnValue)=>{dialog.open=false;dialog.returnValue=value;dialog.closeHandler();};
    const fill=node({dischargeFillWest:''});
    const back=node({dischargeBack:'east'});
    const west=node({dischargeBack:'west'});
    back.control={hidden:false};
    back.closest=s=>s==='[data-back-pickup-control]'?back.control:null;
    const slider=node({dischargeStatus:'Bay 1',side:'east'});
    const statusLabel={textContent:'Overflowing'};
    slider.closest=s=>s==='[data-tunnel-bay]'?{querySelector:()=>statusLabel}:null;
    const orderHost={children:[],addEventListener:(name,fn)=>{orderListeners[name]=fn;},
        querySelector:s=>orderHost.children.find(e=>match(e,s)),
        querySelectorAll:s=>orderHost.children.filter(e=>match(e,s)),
        append(e){this.insertBefore(e,null);},
        insertBefore(e,target){this.children=this.children.filter(n=>n!==e);const i=this.children.indexOf(target);this.children.splice(i<0?this.children.length:i,0,e);}};
    for(const n of [5,4,3,2,1]) {
        const e=node({priorityBay:'Bay '+n}); orderHost.children.push(e);
        Object.defineProperty(e,'nextSibling',{get:()=>orderHost.children[orderHost.children.indexOf(e)+1] || null});
    }
    let state={routing:{fill_west_first:false,fill_west_version:0,stop_sign:false,stop_sign_version:0,stop_sign_scope:'1:2026-11-19:night',back_pickups:{east:false,west:false},cut_discharge:false,bay_priority_order:orderHost.children.map(e=>e.dataset.priorityBay)},
        sides:{east:{bays:[{bay_name:'Bay 1',status:'Overflowing',}]},west:{bays:[]}}};
    const root={querySelector:s=>s==='[data-discharge-order]'?orderHost:elements.find(e=>match(e,s)),
        addEventListener:(name,fn)=>{listeners[name]=fn;}};
    const calls=[],pending=[],errors=[];
    const context={window:{},document:{elementFromPoint:()=>orderHost.children[4]}};
    vm.runInNewContext(fs.readFileSync('app/static/js/neosektor_discharge_controls.js','utf8'),context);
    const api=context.window.NeoSektorDischargeControls.create(root,{state,canEdit,
        onError:e=>errors.push(e),send:command=>new Promise((resolve,reject)=>{calls.push(command);pending.push({resolve,reject});})});
    const apply=next=>{state=next;api.apply(next);};
    const finish=async(next,fail=false)=>{apply(next);const p=pending.shift();fail?p.reject(new Error('conflict')):p.resolve();await tick();};
    return {api,cut,stop,dialog,fill,back,west,slider,statusLabel,orderHost,calls,errors,listeners,orderListeners,apply,finish,get state(){return state;}};
}

test('cut pending state survives a poll; acknowledgement reconciles with no global disabling', async()=>{
    const h=harness();h.cut.checked=true;h.listeners.change({target:h.cut});
    assert.equal(h.calls.length,1);assert.equal(h.cut.disabled,true);
    assert.equal(h.back.disabled,false);assert.equal(h.slider.disabled,false);
    h.apply(structuredClone(h.state));assert.equal(h.cut.checked,true);
    await h.finish({...h.state,routing:{...h.state.routing,cut_discharge:true}});
    assert.equal(h.cut.checked,true);assert.equal(h.cut.disabled,false);
    h.cut.checked=false;h.listeners.change({target:h.cut});
    assert.equal(h.calls[1].expected_cut,true);
    await h.finish(h.state,true); // Adapter supplied current canonical conflict state.
    assert.equal(h.cut.checked,true);assert.equal(h.calls.length,2);assert.deepEqual(h.errors,['conflict']);
});

test('priority keyboard reorder sends expected saved order and preserves pending layout',async()=>{
    const h=harness(), original=[...h.state.routing.bay_priority_order];
    h.orderListeners.keydown({target:h.orderHost.children[0],key:'ArrowRight',preventDefault(){}});
    const desired=['Bay 4','Bay 5','Bay 3','Bay 2','Bay 1'];
    assert.deepEqual([...h.calls[0].order],desired);assert.deepEqual([...h.calls[0].expected_order],original);
    h.apply(structuredClone(h.state));assert.deepEqual(h.orderHost.children.map(e=>e.dataset.priorityBay),desired);
    await h.finish({...h.state,routing:{...h.state.routing,bay_priority_order:desired}});
    assert.equal(h.orderHost.children[0].attrs['aria-label'].startsWith('Bay 4, position 1.'),true);
});

test('touch drag uses same priority transaction',async()=>{
    const h=harness();
    h.orderListeners.pointerdown({target:h.orderHost.children[0],pointerType:'touch',pointerId:7});
    h.orderListeners.pointermove({pointerType:'touch',clientX:300,clientY:50});
    h.orderListeners.pointerup({pointerType:'touch'});
    assert.deepEqual([...h.calls[0].order],['Bay 4','Bay 3','Bay 2','Bay 1','Bay 5']);
    await h.finish({...h.state,routing:{...h.state.routing,bay_priority_order:[...h.calls[0].order]}});
    assert.equal(h.calls.length,1);
});

test('native desktop drag survives mouse pointer cancellation and saves once',async()=>{
    const h=harness();
    h.orderListeners.dragstart({target:h.orderHost.children[0],dataTransfer:{setData(){}},preventDefault(){}});
    h.orderListeners.pointercancel({pointerType:'mouse'});
    h.orderListeners.pointerup({pointerType:'mouse'});
    h.orderListeners.drop({target:h.orderHost.children[2],preventDefault(){}});
    h.orderListeners.dragend();
    assert.deepEqual([...h.calls[0].order],['Bay 4','Bay 3','Bay 5','Bay 2','Bay 1']);
    await h.finish({...h.state,routing:{...h.state.routing,bay_priority_order:[...h.calls[0].order]}});
    assert.equal(h.calls.length,1);
});

test('bay release saves latest desired status without disabling side Back Pickup',async()=>{
    const h=harness();
    for(const value of ['3','1','4']) { h.slider.value=value; h.listeners.change({target:h.slider}); }
    assert.equal(h.calls.length,1);assert.equal(h.slider.disabled,false);
    const full={...h.state,sides:{...h.state.sides,east:{bays:[{bay_name:'Bay 1',status:'Full'}]}}};
    await h.finish(full);
    assert.equal(h.calls.length,2);assert.equal(h.calls[1].bay_statuses['Bay 1'],'Overflowing');
    assert.equal(h.slider.value,'4');
    assert.equal(h.statusLabel.textContent,'Overflowing');
    await h.finish({...full,sides:{...full.sides,east:{bays:[{bay_name:'Bay 1',status:'Overflowing'}]}}});
    assert.equal(h.back.checked,false);assert.equal(h.back.disabled,false);
    h.apply(full);assert.equal(h.back.disabled,false);
});

test('view-only controls cannot submit or reorder',()=>{
    const h=harness(false);
    h.cut.checked=true;h.listeners.change({target:h.cut});
    h.orderListeners.keydown({target:h.orderHost.children[0],key:'ArrowRight',preventDefault(){}});
    assert.equal(h.calls.length,0);assert.equal(h.cut.disabled,true);assert.equal(h.back.disabled,true);
});

test('independent EAST and WEST commands retain both pending selections through refresh',async()=>{
    const h=harness();
    for(const input of [h.back,h.west]) { input.checked=true; h.listeners.change({target:input}); }
    assert.deepEqual(h.calls.map(c=>c.side),['east','west']);
    assert.ok(h.calls.every(c=>c.expected_enabled===false));
    await h.finish({...h.state,routing:{...h.state.routing,back_pickups:{east:true,west:false}}});
    assert.equal(h.back.checked,true);
    assert.equal(h.west.checked,true);
    await h.finish({...h.state,routing:{...h.state.routing,back_pickups:{east:true,west:true}}});
    h.apply({...h.state,routing:{...h.state.routing,cut_discharge:true}});
    assert.equal(h.back.checked,true);
    assert.equal(h.west.checked,true);
});

test('side Back Pickup ignores bay status, protects pending choice and sends guarded Conductor command',async()=>{
    const h=harness();
    for(const status of ['Empty','Light','Moderate','Full','Overflowing']) {
        h.apply({...h.state,sides:{east:{bays:[{bay_name:'Bay 1',status}]},west:{bays:[]}}});
        assert.equal(h.back.disabled,false);
    }
    for(const enabled of [true,false]) {
        h.back.checked=enabled; h.listeners.change({target:h.back});
        assert.equal(h.calls.at(-1).action,'back_pickup');
        assert.equal(h.calls.at(-1).side,'east');
        assert.equal(h.calls.at(-1).enabled,enabled);
        assert.equal(h.calls.at(-1).expected_enabled,!enabled);
        assert.equal(h.back.disabled,true);
        h.apply(structuredClone(h.state));
        assert.equal(h.back.checked,enabled);
        await h.finish({...h.state,routing:{...h.state.routing,back_pickups:{east:enabled,west:false}}});
        assert.equal(h.back.checked,enabled);
        assert.equal(h.back.disabled,false);
    }
    h.back.checked=true;h.listeners.change({target:h.back});
    await h.finish(h.state,true);
    assert.equal(h.back.checked,false);
    assert.equal(h.calls.length,3); // Conflict is reconciled, never replayed.
});


test('STOP prompts only on user activation and never writes on dismissal or stale confirmation',()=>{
    const h=harness();
    assert.equal(h.dialog.open,false);
    h.apply({...h.state,routing:{...h.state.routing,stop_sign:true,stop_sign_version:1}});
    assert.equal(h.stop.checked,true);assert.equal(h.dialog.open,false);
    h.apply({...h.state,routing:{...h.state.routing,stop_sign:false,stop_sign_version:2}});
    for(const update of [null,{stop_sign_version:4},{stop_sign_scope:'next-sort'}]){
        h.stop.checked=true;h.listeners.change({target:h.stop});
        assert.equal(h.dialog.open,true);assert.equal(h.stop.checked,false);
        if(update) h.apply({...h.state,routing:{...h.state.routing,...update}});
        h.dialog.close(update?'on':'cancel');
        assert.equal(h.calls.length,0);assert.equal(h.stop.checked,false);
    }
    h.stop.checked=true;h.listeners.change({target:h.stop});h.dialog.close();
    assert.equal(h.calls.length,0);
});

test('STOP uses existing scoped versioned transport, protects pending selection and reconciles conflicts',async()=>{
    const h=harness();h.stop.checked=true;h.listeners.change({target:h.stop});
    assert.equal(h.calls.length,0);h.dialog.close('on');
    assert.equal(h.calls.length,1);assert.equal(h.calls[0].action,'stop_sign');
    assert.equal(h.calls[0].expected_version,0);assert.equal(h.calls[0].expected_scope,h.state.routing.stop_sign_scope);
    assert.equal(h.stop.disabled,true);assert.equal(h.back.disabled,false);assert.equal(h.cut.disabled,false);
    h.apply(structuredClone(h.state));assert.equal(h.stop.checked,true);
    await h.finish({...h.state,routing:{...h.state.routing,stop_sign:true,stop_sign_version:1}});
    assert.equal(h.stop.checked,true);assert.equal(h.stop.disabled,false);
    h.stop.checked=false;h.listeners.change({target:h.stop});
    assert.equal(h.dialog.open,false);assert.equal(h.calls[1].enabled,false);
    assert.equal(h.calls[1].expected_version,1);
    await h.finish({...h.state,routing:{...h.state.routing,stop_sign:true,stop_sign_version:3}},true);
    assert.equal(h.stop.checked,true);assert.equal(h.stop.disabled,false);
    assert.deepEqual(h.errors,['conflict']);assert.equal(h.calls.length,2);
    assert.equal(h.back.checked,false);assert.equal(h.west.checked,false);
    const readonly=harness(false);readonly.stop.checked=true;readonly.listeners.change({target:readonly.stop});
    assert.equal(readonly.dialog.open,false);
    assert.equal(readonly.calls.length,0);assert.equal(readonly.stop.disabled,true);
});

test('Fill West saves once per click and restores shared state on conflict',async()=>{
    const h=harness();
    h.fill.checked=true;
    h.listeners.change({target:h.fill});
    h.listeners.change({target:h.fill});
    assert.equal(h.calls.length,1);
    assert.deepEqual({...h.calls[0]}, {action:'fill_west_first',enabled:true,
        expected_version:0,expected_scope:h.state.routing.stop_sign_scope});
    h.apply(h.state);
    assert.equal(h.fill.checked,true);
    assert.equal(h.fill.disabled,true);
    await h.finish({...h.state,routing:{...h.state.routing,fill_west_first:true,fill_west_version:1}});
    assert.equal(h.fill.disabled,false);
    h.fill.checked=false;
    h.listeners.change({target:h.fill});
    assert.equal(h.calls[1].expected_version,1);
    await h.finish({...h.state,routing:{...h.state.routing,fill_west_version:3}},true);
    assert.equal(h.fill.checked,true);
    assert.equal(h.stop.checked,false);
    assert.deepEqual(h.errors,['conflict']);
    assert.equal(h.calls.length,2);
    const readonly=harness(false);
    readonly.listeners.change({target:readonly.fill});
    assert.equal(readonly.calls.length,0);
    assert.equal(readonly.fill.disabled,true);
});
