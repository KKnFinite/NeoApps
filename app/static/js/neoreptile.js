(() => {
"use strict";
const $ = id => document.getElementById(id);
const root = $("reptile"), body = $("rp-body"), controls = $("rp-controls"), feedback = $("rp-feedback");
let state = JSON.parse($("rp-state").textContent), version = root.dataset.version;
const page = state.page;
let selected = "", focusCrew = "", query = "", filter = "", direction = "unload";
let editing = false, saving = false, blocked = false, epoch = 0;
const expanded = new Set();
const parts = {topside:"Topside",front_p:"FP",rear_p:"RP",other:"XTRA",belly_31:"31",belly_34:"34",ab:"AB"};
const rolling = k => ["front_p","rear_p","ab","belly_31","belly_34"].includes(k);
const volume = k => k === "belly_31" ? "v31" : ["ab","belly_34"].includes(k) ? "v34" : "";
const eligible = (r,k) => r.sections.includes(k) && (!volume(k) || +r.fields[volume(k)]>0);
const done = (r,k) => r.inbound ? r.complete : r.out || (k!=="topside" && (r.complete || r.fields.done?.includes(k)));
const keyOf = (r,k) => r.id+":"+k;
const owns = (r,id) => !!id && Object.values(r.slots).includes(id);
const full = c => (c.first+" "+c.last).trim();
function label(id) {
    const c=state.crew[id];
    if(!c)return id||"";
    return c.nick || (state.prefs.format ? c.first[0]+". "+c.last : (c.first[0]+(c.last[0]||"")).toUpperCase());
}
function roster() {
    const order = state.order;
    const rank = k => order.includes(k) ? order.indexOf(k) : Infinity;
    return Object.keys(state.crew).sort((a,b)=>rank(a)-rank(b) ||
        state.crew[a].last.localeCompare(state.crew[b].last) || full(state.crew[a]).localeCompare(full(state.crew[b])));
}
function queue(id) {
    const keys = [];
    for(const r of [...state.rows].sort(byTime)){
        if(r.inbound || r.cancel)continue;
        for(const k of r.sections)if(rolling(k)&&r.slots[k]===id&&!done(r,k))keys.push(keyOf(r,k));
    }
    const priority=(state.orders[id]||[]).filter(x=>keys.includes(x));
    return priority.concat(keys.filter(x=>!priority.includes(x)));
}
const byTime=(a,b)=>(a.at??Infinity)-(b.at??Infinity);
function el(tag,cls,...children) {
    const e=document.createElement(tag);
    if(cls)e.className=cls;
    e.append(...children);
    return e;
}
function button(title,fn,cls="") {
    const b=el("button",cls,title);
    b.type="button";b.onclick=fn;
    return b;
}
function name(e,s) {
    e.title=s;e.setAttribute("aria-label",s);return e;
}
function choices(title,options,value,onchange) {
    const s=name(el("select"),title);
    for(const [v,n] of options)s.add(new Option(n,v));
    s.value=value;s.onchange=()=>onchange(s.value);return s;
}
function personSelect(title,current,fn,assign=false){
    const ids=roster().filter(k=>!assign||state.crew[k].active||k===current);
    const opts=[["",assign?"":"Highlight supervisor"]];
    if(assign)opts.push(["VOID","VOID"]);
    for(const k of ids){
        const text=label(k);
        opts.push([k,assign&&!ids.some(x=>x!==k&&label(x)===text)?text:full(state.crew[k])]);
    }
    const s=choices(title,opts,current,fn);
    let term="",last=0;
    s.onkeydown=e=>{
        if(e.key.length!==1||e.altKey||e.ctrlKey||e.metaKey)return;
        e.preventDefault();
        const now=Date.now();
        term=(now-last>1200?"":term)+e.key.toLowerCase();last=now;
        for(const option of s.options){
            const c=state.crew[option.value];
            option.hidden=!!c&&![c.first,c.last,full(c),label(option.value),c.first[0]+c.last[0]].some(x=>x.toLowerCase().includes(term));
        }
    };
    s.onblur=()=>{term=""; for(const o of s.options)o.hidden=false;};
    return s;
}
function input(title,value,save,type="text"){
    const e=name(el("input"),title);
    e.value=value??"";e.autocomplete="off";
    e.onfocus=()=>e.select();
    if(type!=="text"){e.inputMode="numeric";e.maxLength=type==="time"?5:4;}
    e.oninput=()=>{
        editing=true;
        if(type==="time"&&/^(?:[01]\d|2[0-3])[0-5]\d$/.test(e.value)){
            e.value=e.value.slice(0,2)+":"+e.value.slice(2);
            const fields=[...body.querySelectorAll("input:enabled,select:enabled")];
            const next=fields[fields.indexOf(e)+1];
            e.onchange=null;
            save(e.value,next?.getAttribute("aria-label"));
        }
    };
    e.onchange=()=>{if(e.value!==String(value??""))save(e.value);else editing=false;};
    e.onblur=()=>{if(e.value===String(value??""))editing=false;};
    return e;
}
function error(message){
    feedback.replaceChildren(message," ",button("Reload",()=>location.reload()));
}
function accept(result){
    state=result.data;version=result.version;editing=false;feedback.replaceChildren();render();
}
async function send(change,next){
    if(saving||blocked)return;
    saving=true;epoch++;
    root.inert=true;
    feedback.textContent="Saving…";
    try{
        const res=await fetch(root.dataset.url,{method:"POST",headers:{
            "Content-Type":"application/json","X-CSRF-Token":document.querySelector('meta[name="csrf-token"]').content
        },body:JSON.stringify({version,change})});
        if(res.redirected||res.status===403){root.replaceChildren("Access changed. Reopen NeoReptile.");blocked=true;return;}
        const result=await res.json();
        if(!res.ok){blocked=res.status===409;error(result.error||"Edit was not saved.");return;}
        accept(result);
    }catch{blocked=true;error("Save not confirmed. Review before retrying.");}
    finally{saving=false;root.inert=false;}
    if(next)body.querySelector('[aria-label="'+CSS.escape(next)+'"]')?.focus();
}
function preference(key,value){return send({field:"preference",key,value});}
function bar(...kids){return el("div","rp-bar",...kids);}
function search(title,fn){
    const e=name(el("input","rp-search"),title);
    e.type="search";e.placeholder=title;e.value=query;
    e.oninput=()=>{query=e.value;fn();};return e;
}
function interval(r,id){
    if(r.cancel)return;
    if(r.inbound&&r.start&&!r.complete)return [r.start,r.start+state.duration];
    if(!r.inbound&&r.slots.topside===id&&r.report&&r.end&&!r.out){
        const minutes=t=>+t.slice(0,2)*60 + +t.slice(-2);
        const delta=(minutes(r.adjusted||r.eta)-minutes(r.report)+1440)%1440;
        return [r.end-delta,r.end];
    }
}
function conflicts(r,id){
    if(!state.crew[id])return [];
    const a=interval(r,id), warnings=[];
    if(!a)return warnings;
    for(const other of state.rows){
        if(other===r||!owns(other,id))continue;
        const b=interval(other,id);
        if(!b)continue;
        const gap=Math.max(a[0],b[0])-Math.min(a[1],b[1]);
        if(gap<state.travel)warnings.push([gap<0?"late":"warn",other.flight+" · "+(gap<0?-gap+"m overlap":(state.travel-gap)+"m short")]);
    }
    return warnings;
}
function crewBuilder(){
    const keys=roster();
    if(!keys.includes(selected))selected=keys[0]||"";
    const form=el("form","rp-bar");
    for(const t of ["First name","Last name"]){
        const e=name(el("input"),t);e.placeholder=t;e.required=true;e.maxLength=50;form.append(e);
    }
    form.append(el("button","on","+ Add crew"));
    form.oninput=()=>{editing=true;};
    form.onsubmit=e=>{e.preventDefault();send({field:"add",value:[...form.querySelectorAll("input")].map(x=>x.value)});};
    const list=el("div"), detail=el("div","rp-panel");
    const left=el("div","rp-panel",bar(el("h2","","Crew Builder"),keys.filter(k=>state.crew[k].active).length+" active",
        button("A–Z",()=>send({field:"order",value:keys.slice().sort((a,b)=>state.crew[a].last.localeCompare(state.crew[b].last))})),
        button(state.prefs.format?"First initial + last":"Initials",()=>preference("format",!state.prefs.format))),
        form,bar(search("Find supervisor",draw)),list);
    function move(k,to){
        const order=keys.slice();order.splice(order.indexOf(k),1);order.splice(to,0,k);
        send({field:"order",value:order});
    }
    function draw(){
        list.replaceChildren(el("div","rp-person rp-head",...["Supervisor","Nickname","Active","In / Out / Σ","Order"].map(x=>el("span","",x))));
        keys.forEach((key,i)=>{
            const c=state.crew[key], assignments=state.rows.filter(r=>owns(r,key)&&!r.cancel);
            if(![full(c),label(key)].join(" ").toLowerCase().includes(query.toLowerCase()))return;
            const n=assignments.filter(r=>r.inbound).length;
            const who=button(c.last+", "+c.first,()=>{selected=key;draw();if(root.clientWidth<850)detail.scrollIntoView({block:"nearest"});},"who");
            who.append(el("small","",label(key)+(c.temporary?" · This Sort":"")));
            const nick=input("Nickname for "+full(c),c.nick,v=>send({field:"nick",key,value:v}));
            nick.maxLength=24;
            const toggle=button(c.active?"ON":"OFF",()=>send({field:"active",key,value:!c.active}),c.active?"enabled":"");
            const row=el("div","rp-person"+(selected===key?" chosen":""),who,nick,toggle,
                el("span","",n+" / "+(assignments.length-n)+" / "+assignments.length),
                bar(...[-1,1].map(d=>{const b=button(d<0?"↑":"↓",()=>move(key,i+d));b.disabled=!keys[i+d];return b;})));
            row.draggable=true;row.ondragstart=e=>e.dataTransfer.setData("text/plain",key);
            row.ondragover=e=>e.preventDefault();row.ondrop=e=>{e.preventDefault();const k=e.dataTransfer.getData("text/plain");if(keys.includes(k))move(k,i);};
            list.append(row);
        });
        const assigned=state.rows.filter(r=>owns(r,selected)).sort((a,b)=>(a.start||a.at||Infinity)-(b.start||b.at||Infinity));
        detail.replaceChildren(bar(el("h2","",selected?full(state.crew[selected]):"No eligible supervisors")),
            el("div","rp-head",assigned.length+" missions"));
        for(const r of assigned){
            const jobs=r.sections.filter(k=>r.slots[k]===selected).map(k=>parts[k]);
            detail.append(el("div","rp-job",el("time","",r.block_in||r.adjusted||r.eta||r.scheduled||"—"),
                el("div","",r.flight,el("small",r.inbound?"green":"blue",r.inbound?"ARRIVAL":"DEPARTURE")),
                el("div","",jobs.join(" + "),el("small","",r.status),...conflicts(r,selected).map(([cls,msg])=>el("small",cls,msg)))));
        }
    }
    draw();body.replaceChildren(el("div","rp-deck",left,detail));
}
function render(){controls.replaceChildren();if(page==='crews')crewBuilder()}
render();
})();
