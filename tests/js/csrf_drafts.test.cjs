'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const source=name=>fs.readFileSync('app/static/js/'+name,'utf8');
const storage=()=>{const rows=new Map();return {rows,setItem:(key,value)=>rows.set(key,value),getItem:key=>rows.get(key)??null,removeItem:key=>rows.delete(key)};};
test('SubZero Operations drafts retain notes/revision but exclude CSRF',()=>{
    const script=source('neosubzero_operations.js');
    const start=script.indexOf('    const saveDraft =');const end=script.indexOf('    const sync =',start);
    const fields=[{name:'csrf_token',value:'private-token',type:'hidden'},{name:'expected_revision',value:'original-revision',type:'hidden'},
        {name:'notes',value:'Operator draft',type:'text'}];
    assert.ok(start>=0 && end>start);
    const discard={hidden:true};
    const form={dataset:{dirty:'true',unlocked:'true'},elements:fields,querySelector:s=>s.includes('participant-correction')?{}:null};
    const content={querySelectorAll:()=>form.dataset.dirty==='true'?[form]:[],querySelector:()=>discard},sessionStorage=storage();
    const save=vm.runInNewContext(script.slice(start,end)+'saveDraft;',{draftContents:()=>[content],formKey:()=>'/pass',draftKey:()=>'/draft',sessionStorage});
    save();
    assert.equal(discard.hidden,false);
    assert.equal(JSON.parse(sessionStorage.getItem('/draft'))[0].confirmParticipant,true);
    assert.equal(sessionStorage.rows.size,1);
    for(const value of sessionStorage.rows.values()){
        assert.ok(!value.includes('private-token'));assert.ok(!value.includes('csrf_token'));
        assert.ok(value.includes('original-revision'));assert.ok(value.includes('Operator draft'));
    }
    form.dataset.dirty='false';
    save();
    assert.equal(sessionStorage.rows.size,0);
    assert.equal(discard.hidden,true);
});
test('SubZero restored drafts cannot overwrite current CSRF or replace original revision',()=>{
    const script=source('neosubzero_operations.js');const start=script.indexOf('    const initialize =');const end=script.indexOf('    const placePlanned =',start);
    const sessionStorage=storage();sessionStorage.setItem('/draft',JSON.stringify([{key:'/pass',fields:[
        {name:'csrf_token',value:'stale-private-token'},{name:'expected_revision',value:'original-revision'},{name:'notes',value:'Saved draft'}]}]));
    const fields={csrf_token:{value:'fresh-private-token'},expected_revision:{value:'current-revision'},notes:{value:'Initial notes'}};
    assert.ok(start>=0 && end>start);
    let warning;
    const autosaveSelector='[data-ops-outbound-autosave]';
    const form={dataset:{},elements:fields,matches:selector=>selector===autosaveSelector,closest:()=>null,querySelector:()=>null};
    const accordion={open:false};
    const pane={querySelectorAll:()=>[form],querySelector:()=>null,closest:()=>accordion};
    vm.runInNewContext(script.slice(start,end)+'initialize(true);',{draftContents:()=>[pane],isPretreat:false,autosaveSelector,
        sync(){},rememberAutosave(){},draftKey:()=>'/draft',formKey:()=>'/pass',sessionStorage,inlineMessage(el,msg){warning=msg;}});
    assert.equal(form.dataset.dirty,'true');
    assert.match(warning,/Original version retained/);
    assert.equal(accordion.open,true);
    assert.equal(fields.csrf_token.value,'fresh-private-token');assert.equal(fields.expected_revision.value,'original-revision');
    assert.equal(fields.notes.value,'Saved draft');assert.ok(!sessionStorage.getItem('/draft').includes('csrf_token'));
});
test('SubZero evidence cleans old CSRF without discarding unsaved evidence',()=>{
    const events={},sessionStorage=storage(),fields={csrf_token:{value:'fresh-token'},record_id:{value:'7'},action:{value:'correct'},
        notes:{value:'Current'},expected_revision:{value:'current-revision'}};
    const form={action:'/save',elements:fields,dataset:{},closest:()=>null,append(){},addEventListener(type,fn){events[type]=fn;}};
    const key='subzero.evidence:1:2:/save:7:correct';
    sessionStorage.setItem(key,JSON.stringify([['csrf_token','old-token'],['notes','Old unsaved note'],['expected_revision','original-revision']]));
    const output={dataset:{},classList:{add(){},toggle(){}}};
    const NeoFormFeedback={attach:()=>({clear:target=>assert.equal(target,fields.notes)}),status:(target,msg)=>{target.textContent=msg;}};
    const root={dataset:{userId:'1',operationId:'2'},querySelector:selector=>selector.includes('feedback')?output:null,querySelectorAll:()=>[form]};
    class FormData {constructor(form){this.values=Object.entries(form.elements).map(([name,field])=>[name,field.value]);}[Symbol.iterator](){return this.values[Symbol.iterator]();}}
    vm.runInNewContext(source('neosubzero_evidence.js'),{document:{querySelector:()=>root,createElement:()=>output},sessionStorage,FormData,window:{NeoFormFeedback,confirm:()=>false},location:{reload(){}}});
    assert.match(output.textContent,/Unsaved entries restored/);
    assert.equal(form.dataset.dirty,'true');
    assert.equal(fields.csrf_token.value,'fresh-token');assert.equal(fields.notes.value,'Old unsaved note');
    assert.equal(fields.expected_revision.value,'original-revision');assert.ok(!sessionStorage.getItem(key).includes('csrf_token'));
    events.input({target:fields.notes});assert.ok(!sessionStorage.getItem(key).includes('csrf_token'));assert.ok(sessionStorage.getItem(key).includes('Old unsaved note'));
});
test('Staffing creation uses the live form token without storing personal drafts',()=>{
    const script=source('neostaffing_person_validation.js');
    assert.match(script,/new FormData\(form\)/);
    assert.doesNotMatch(script,/sessionStorage|localStorage/);
    assert.doesNotMatch(source('staffing_people.js'),/neostaffing\.people\.single-add/);
});
