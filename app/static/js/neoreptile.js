(() => {
"use strict";
const $ = id => document.getElementById(id);
const root = $("reptile"), body = $("rp-body"), controls = $("rp-controls"), feedback = $("rp-feedback");
let state = JSON.parse($("rp-state").textContent), version = root.dataset.version;
const page = state.page;
let selected = "", focusCrew = "", query = "", direction = "unload";
let editing = false, saving = false, blocked = false, epoch = 0;
const expanded = new Set();
const parts = {topside:"Topside",front_p:"FP",rear_p:"RP",other:"XTRA",belly_31:"31",belly_34:"34",ab:"AB"};
const rolling = k => ["front_p","rear_p","ab","belly_31","belly_34"].includes(k);
const volume = k => k === "belly_31" ? "v31" : ["ab","belly_34"].includes(k) ? "v34" : "";
function eligible(r,k){
    if(!r.sections.includes(k))return false;
    const field=volume(k);
    if(!field)return true;
    const value=drafts.get(keyFor({mission:r.id,field}))?.change.value??r.fields[field];
    return /^[0-9]{1,4}$/.test(value)&&+value>0;
}
const done = (r,k) => r.inbound ? r.complete : r.out || (k!=="topside" && (r.complete || r.fields.done?.includes(k)));
const keyOf = (r,k) => r.id+":"+k;
const owns = (r,id) => !!id && Object.values(r.slots).includes(id);
const full = c => (c.first+" "+c.last).trim();
function label(id) {
    const c=state.crew[id];
    if(!c)return id||"";
    return c.nick || (state.prefs.format ? c.first[0]+". "+c.last : (c.first[0]+(c.last[0]||"")).toUpperCase());
}
// Build one search index per accepted board, independent of the number of slots.
let indexed, ordered, searchNames, displayNames;
function roster() {
    if(indexed===state)return ordered;
    indexed=state;
    const rank=new Map(state.order.map((id,i)=>[id,i]));
    const alpha=(a,b)=>state.crew[a].last.localeCompare(state.crew[b].last)||full(state.crew[a]).localeCompare(full(state.crew[b]));
    ordered=Object.keys(state.crew).sort((a,b)=>(rank.get(a)??Infinity)-(rank.get(b)??Infinity)||alpha(a,b));
    searchNames=new Map();
    displayNames=new Map();
    const counts=new Map();
    for(const id of ordered){
        const c=state.crew[id], text=label(id).toLowerCase();
        counts.set(text,(counts.get(text)||0)+1);
        searchNames.set(id,[full(c),text,c.first[0]+(c.last[0]||"")].join(" ").toLowerCase());
    }
    for(const id of ordered){
        const text=label(id);
        displayNames.set(id,counts.get(text.toLowerCase())>1?full(state.crew[id]):text);
    }
    return ordered;
}
function queue(id,board=state) {
    const keys = [];
    for(const r of [...board.rows].sort(byTime)){
        if(r.inbound || r.cancel)continue;
        for(const k of r.sections)if(rolling(k)&&r.slots[k]===id&&!done(r,k))keys.push(keyOf(r,k));
    }
    const priority=(board.orders[id]||[]).filter(x=>keys.includes(x));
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
// Keep the picker in the top layer, outside the scrolling table's clipping area.
let picker;
function placePicker(panel,anchor,reveal){
    const view=window.visualViewport;
    const gap=4, left=view.offsetLeft+gap, top=view.offsetTop+gap;
    const dock=document.querySelector(".neo-mobile-bottom, [data-mobile-bottom-nav]");
    const bottom=Math.min(view.offsetTop+view.height,
        dock?.getBoundingClientRect().top||Infinity)-gap;
    let rect=anchor.getBoundingClientRect();
    const table=anchor.closest(".rp-scroll");
    const visibleTop=Math.max(top,table?.querySelector("thead").getBoundingClientRect().bottom||0);
    const visibleBottom=Math.min(bottom,table?.getBoundingClientRect().bottom||Infinity);
    // The phone keyboard can shrink the visual viewport without resizing the board.
    if(reveal&&(rect.top<visibleTop||rect.bottom>visibleBottom)){
        anchor.scrollIntoView({block:"center",inline:"nearest",behavior:"instant"});
        rect=anchor.getBoundingClientRect();
    }
    if(rect.bottom<=visibleTop||rect.top>=visibleBottom){picker.close(false);return;}
    const below=bottom-rect.bottom-gap, above=rect.top-top-gap;
    const up=below<280&&above>below;
    panel.style.maxHeight=Math.max(0,up?above:below)+"px";
    panel.style.maxWidth=Math.max(0,view.width-2*gap)+"px";
    panel.style.left=Math.max(left,Math.min(rect.left,view.offsetLeft+view.width-panel.offsetWidth-gap))+"px";
    panel.style.top=(up?rect.top-gap:rect.bottom+gap)+"px";
    panel.classList.toggle("rp-up",up);
}
function personSelect(title,current,fn,assign=false,confirmInherited=false){
    roster();
    const text=assign?(displayNames.get(current)||current):(state.crew[current]?full(state.crew[current]):title);
    const trigger=name(button(text,()=>open(""),"rp-picker"),title);
    trigger.value=current;
    if(!assign)trigger.id="rp-highlight";
    trigger.setAttribute("aria-haspopup","dialog");
    trigger.setAttribute("aria-expanded","false");
    if(state.crew[current])trigger.title+=" · "+full(state.crew[current]);
    trigger.onkeydown=e=>{
        if(e.key==="ArrowDown"||(e.key.length===1&&e.key!==" "&&!e.altKey&&!e.ctrlKey&&!e.metaKey)){
            e.preventDefault();open(e.key==="ArrowDown"?"":e.key);
        }
    };
    function open(initial){
        if(picker?.anchor===trigger){picker.close();return;}
        picker?.close();
        const filter=name(el("input"),"Filter crew options");
        filter.type="search";filter.placeholder="Name, initials or nickname";filter.value=initial;
        filter.autocomplete="off";
        const list=el("div","rp-options");
        list.id="rp-options";list.setAttribute("role","listbox");
        filter.setAttribute("role","combobox");filter.setAttribute("aria-controls",list.id);
        filter.setAttribute("aria-expanded","true");filter.setAttribute("aria-autocomplete","list");
        const panel=name(el("dialog","rp-panel rp-choose",bar(el("strong","",title),
            name(button("×",()=>close()),"Close")),filter,list),title+" options");
        panel.popover="manual";
        const events=new AbortController(), signal=events.signal;
        let active;
        function close(restore=true){
            events.abort();
            panel.remove();
            const anchor=picker.anchor;
            picker=null;
            anchor.setAttribute("aria-expanded","false");
            if(restore)anchor.focus({preventScroll:true});
            fitBoard();
        }
        function option(id,text){
            const b=button(text,()=>{
                close();
                if(id!==current||confirmInherited)fn(id);
            },id===current?"enabled":"");
            b.value=id;b.tabIndex=-1;b.id="rp-option-"+list.childElementCount;
            b.setAttribute("role","option");b.setAttribute("aria-selected",id===current);
            return b;
        }
        function highlight(b){
            active?.classList.remove("rp-active");
            active=b;
            if(!b){filter.removeAttribute("aria-activedescendant");return;}
            b.classList.add("rp-active");filter.setAttribute("aria-activedescendant",b.id);
            b.scrollIntoView({block:"nearest"});
        }
        function draw(){
            const term=filter.value.trim().toLowerCase();
            list.replaceChildren();
            if(!term)list.append(option("",assign?"Clear assignment":"Clear highlight"));
            if(assign&&"void".startsWith(term))list.append(option("VOID","VOID"));
            for(const id of roster()){
                const c=state.crew[id];
                if((assign&&!c.active)||!searchNames.get(id).includes(term))continue;
                list.append(option(id,full(c)+" · "+label(id)+(c.temporary?" · This Sort":"")));
            }
            if(!list.childElementCount)list.append(el("small","","No matching supervisors"));
            list.scrollTop=0;
            highlight(term?list.querySelector("button"):null);
        }
        filter.oninput=draw;
        panel.onkeydown=e=>{
            if(e.isComposing)return;
            if(e.key==="Escape"){e.preventDefault();close();}
            else if(e.key==="Tab")close();
            else if(e.target===filter){
                if(e.key==="Enter"){e.preventDefault();active?.click();}
                if(e.key==="ArrowDown"||e.key==="ArrowUp"){
                    e.preventDefault();
                    const down=e.key==="ArrowDown";
                    highlight((down?active?.nextElementSibling:active?.previousElementSibling)||
                        list.querySelector(down?"button:first-child":"button:last-child"));
                }
            }
        };
        function position(e){
            placePicker(panel,picker.anchor,e?.type!=="scroll");
        }
        // A pending volume save can replace the table while a crew search is open.
        function refresh(){
            const anchor=$(trigger.id);
            if(!anchor||anchor.disabled||anchor.value!==current){close(false);return;}
            picker.anchor=anchor;
            anchor.setAttribute("aria-expanded","true");
            draw();position();
        }
        picker={anchor:trigger,close,refresh};
        root.append(panel);panel.showPopover();refresh();
        if(signal.aborted)return;
        filter.focus({preventScroll:true});
        document.addEventListener("pointerdown",e=>{
            if(!panel.contains(e.target)&&!picker.anchor.contains(e.target))close(false);
        },{capture:true,signal});
        window.addEventListener("scroll",e=>{if(!panel.contains(e.target))position(e);},{capture:true,signal});
        window.addEventListener("resize",position,{signal});
        visualViewport.addEventListener("scroll",position,{signal});
        visualViewport.addEventListener("resize",position,{signal});
    }
    return trigger;
}
const drafts=new Map();
const keyFor=c=>[c.mission,c.field,c.key].join(":");
let timer, flight, lastEdit=0;
function current(c,board=state){
    if(c.field==="nick")return board.crew[c.key]?board.crew[c.key].nick||"":undefined;
    if(c.field==="default")return board.reports.find(r=>String(r.master)===c.key)?.default;
    if(!c.mission)return board[c.field];
    const r=board.rows.find(row=>row.id===c.mission);
    return r ? String(r[c.field]??r.fields[c.field]??"") : undefined;
}
function available(d){
    const c=d.change;
    if(!c.mission)return state.editor&&current(c)!==undefined;
    const row=state.rows.find(r=>r.id===c.mission);
    return row && row.tail===d.tail && !row.cancel && !row.out &&
        (page==="mine" ? row.slots.topside===state.me : state.editor&&!row.complete);
}
function setBusy(value){
    saving=value;
    if(value)root.setAttribute("aria-busy","true");
    else root.removeAttribute("aria-busy");
}
function arm(){
    clearTimeout(timer);
    const ready=[...drafts.values()].filter(d=>d.ready&&!d.problem);
    if(saving||blocked||!ready.length)return;
    const due=Math.min(lastEdit+5000,...ready.map(d=>d.since+30000));
    timer=setTimeout(flush,Math.max(0,due-performance.now()));
}
function draftInput(title,value,change,type){
    const key=keyFor(change);
    const e=name(el("input"),title);
    e.dataset.edit=key;
    e.autocomplete="off";
    e.value=drafts.get(key)?.change.value??value??"";
    e.onfocus=()=>e.select();
    if(type!=="text"){e.inputMode="numeric";e.maxLength=type==="time"?5:4;}
    function stage(ready){
        const prior=drafts.get(key);
        const base=String(current(change)??"");
        lastEdit=performance.now();
        if(e.value===base&&!flight?.has(key))drafts.delete(key);
        else drafts.set(key,{
            change:{...change,value:e.value},title,ready,
            since:prior?.since??lastEdit,base:prior?.base??base,
            tail:prior?.tail??state.rows.find(r=>r.id===change.mission)?.tail,
            problem:prior?.conflict?prior.problem:"",conflict:prior?.conflict
        });
        showIssues();arm();
    }
    e.oninput=()=>{
        if(type==="time"&&/^(?:[01]\d|2[0-3])[0-5]\d$/.test(e.value)){
            e.value=e.value.slice(0,2)+":"+e.value.slice(2);
            const fields=[...body.querySelectorAll("input:enabled,select:enabled")];
            stage(true);
            fields[fields.indexOf(e)+1]?.focus();
        }else stage((type==="number" && /^\d{1,4}$/.test(e.value)) ||
            (type==="time" && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(e.value)));
    };
    e.onblur=()=>{if(e.isConnected&&drafts.has(key)&&!drafts.get(key).ready)stage(true);};
    return e;
}
function showIssues(){
    const tray=$("rp-draft");
    tray.replaceChildren();
    for(const e of body.querySelectorAll("[data-edit]")){
        const d=drafts.get(e.dataset.edit);
        if(d?.problem)e.setAttribute("aria-invalid","true");
        else e.removeAttribute("aria-invalid");
    }
    for(const [key,d] of drafts){
        if(!d.problem)continue;
        const item=bar(d.title+" · "+d.problem+" · Your entry: "+(d.change.value||"blank"));
        if(available(d))item.append(button(d.conflict?"Use my entry":"Retry",()=>{
            d.base=String(current(d.change)??"");d.problem="";d.conflict=false;d.ready=true;
            showIssues();flush();
        }));
        item.append(button("Use saved",()=>{drafts.delete(key);render();showIssues();arm();}));
        tray.append(item);
    }
    root.dataset.pending=String(drafts.size);
}
function error(message){feedback.textContent=message;}
function deny(){
    blocked=true;clearTimeout(timer);drafts.clear();
    picker?.close(false);
    root.replaceChildren("Access changed. Reopen NeoReptile.");
    live.setEnabled(false);
}
function accept(result,sent){
    if(result.data.operation!==state.operation||result.data.gateway!==state.gateway){
        blocked=true;live.setEnabled(false);error("Sort changed. Unsaved entries remain here.");return;
    }
    const active=document.activeElement;
    const focus=active?.dataset.edit;
    const range=focus?[active.selectionStart,active.selectionEnd]:null;
    const searchFocus=active?.classList.contains("rp-search");
    state=result.data;version=result.version;
    for(const [key,d] of drafts){
        const acknowledged=sent?.get(key);
        if(acknowledged===d){drafts.delete(key);continue;}
        if(acknowledged)d.base=acknowledged.change.value;
        const saved=String(current(d.change)??"");
        if(!available(d)){
            d.problem="No longer editable";d.conflict=true;
        }else if(saved===d.change.value)drafts.delete(key);
        else if(saved!==d.base){
            d.problem="Current value: "+(saved||"blank");d.conflict=true;
        }
    }
    render();picker?.refresh();showIssues();
    const target=focus?body.querySelector('[data-edit="'+CSS.escape(focus)+'"]'):
        searchFocus?root.querySelector(".rp-search"):null;
    if(target){
        target.focus({preventScroll:true});
        if(range)target.setSelectionRange(...range);
    }
}
async function post(payload){
    const res=await fetch(root.dataset.url,{method:"POST",headers:{
        "Content-Type":"application/json","X-CSRF-Token":document.querySelector('meta[name="csrf-token"]').content
    },body:JSON.stringify({version,...payload})});
    if(res.redirected||[401,403].includes(res.status)){deny();return null;}
    return {res,result:await res.json()};
}
let flushing;
function flush(){
    if(!saving&&!blocked)flushing=flushDrafts();
}
async function flushDrafts(){
    const limit=["sim","mine"].includes(page)?256:1;
    flight=new Map([...drafts].filter(([,d])=>d.ready&&!d.problem).slice(0,limit));
    if(!flight.size){flight=null;return;}
    setBusy(true);epoch++;clearTimeout(timer);
    try{
        for(let attempt=0;attempt<2;attempt++){
            const changes=[...flight.values()].map(d=>d.change);
            const response=await post(limit===1?{change:changes[0]}:{changes});
            if(!response)return;
            const {res,result}=response;
            if(res.ok){accept(result,flight);return;}
            if(res.status===409&&result.data){
                accept(result);
                if(blocked)return;
                for(const [key,d] of flight)if(drafts.get(key)!==d||d.problem)flight.delete(key);
                if(!flight.size)return;
                if(!attempt)continue;
            }
            const rejected=[...flight.values()][result.index];
            for(const [key,d] of flight){
                if(drafts.get(key)===d&&(!rejected||d===rejected))d.problem=result.error||"Save not confirmed";
            }
            return;
        }
    }catch{
        for(const [key,d] of flight)if(drafts.get(key)===d)d.problem="Save not confirmed";
    }finally{
        setBusy(false);flight=null;
        if(!blocked){showIssues();arm();}
    }
}
// Commands are deliberate, versioned actions. Never replay a stale command.
async function send(change,volumeKey){
    if(blocked)return;
    if(saving){error("Another update is pending. Try the action again.");return;}
    const draft=drafts.get(volumeKey);
    if(draft?.problem){error("Resolve the volume before assigning a crew.");return;}
    // A deliberate crew choice commits its pending volume in the same versioned write.
    if(draft)flight=new Map([[volumeKey,draft]]);
    setBusy(true);epoch++;clearTimeout(timer);feedback.replaceChildren();
    try{
        const response=await post(draft?{changes:[draft.change,change]}:{change});
        if(!response)return;
        const {res,result}=response;
        if(res.ok&&change.field==="add"){
            const form=body.querySelector("form");
            if(form&&[...form.querySelectorAll("input")].every((e,i)=>e.value===change.value[i])){
                form.reset();editing=false;
            }
        }
        if(result.data)accept(result,res.ok?flight:null);
        if(!res.ok)error(result.error||"Action not confirmed.");
    }catch{error("Action not confirmed. Check the saved state.");}
    finally{flight=null;setBusy(false);arm();}
}
window.addEventListener("beforeunload",event=>{
    if(drafts.size||saving||editing){event.preventDefault();event.returnValue="";}
});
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
    form.oninput=()=>{editing=[...form.querySelectorAll("input")].some(e=>e.value);};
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
            if(!searchNames.get(key).includes(query.trim().toLowerCase()))return;
            const n=assignments.filter(r=>r.inbound).length;
            const who=button(c.last+", "+c.first,()=>{selected=key;draw();if(root.clientWidth<850)detail.scrollIntoView({block:"nearest"});},"who");
            who.append(el("small","",label(key)+(c.temporary?" · This Sort":"")));
            const nick=draftInput("Nickname for "+full(c),c.nick,{field:"nick",key},"text");
            nick.maxLength=24;
            const toggle=button(c.active?"ON":"OFF",()=>send({field:"active",key,value:!c.active}),c.active?"enabled":"");
            const row=el("div","rp-person"+(selected===key?" chosen":""),who,nick,toggle,
                el("span","",n+" / "+(assignments.length-n)+" / "+assignments.length),
                bar(...[-1,1].map(d=>{const b=button(d<0?"↑":"↓",()=>move(key,i+d));b.disabled=!keys[i+d];return b;})));
            row.draggable=true;row.ondragstart=e=>e.dataTransfer.setData("text/plain",key);
            row.ondragover=e=>e.preventDefault();row.ondrop=e=>{e.preventDefault();const k=e.dataTransfer.getData("text/plain");if(keys.includes(k))move(k,i);};
            list.append(row);
        });
        const when=r=>interval(r,selected)?.[0]??r.start??r.at??Infinity;
        const assigned=state.rows.filter(r=>owns(r,selected)).sort((a,b)=>when(a)-when(b));
        detail.replaceChildren(bar(el("h2","",selected?full(state.crew[selected]):"No eligible supervisors")),
            el("div","rp-head",assigned.length+" missions"));
        for(const r of assigned){
            const jobs=r.sections.filter(k=>r.slots[k]===selected).map(k=>parts[k]);
            detail.append(el("div","rp-job",el("time","",r.block_in||(r.slots.topside===selected&&r.report)||r.adjusted||r.eta||r.scheduled||"—"),
                el("div","",r.flight,el("small",r.inbound?"green":"blue",r.inbound?"ARRIVAL":"DEPARTURE")),
                el("div","",jobs.join(" + "),el("small","",r.status),...conflicts(r,selected).map(([cls,msg])=>el("small",cls,msg)))));
        }
    }
    draw();body.replaceChildren(el("div","rp-deck",left,detail));
}
// Each direction projects the same controls into the row or its expanded details.
// Keep the original percent key for existing Belly 34/AB entries.
const bellies=[
    ["Belly 31","v31 Vol 36","percent31 % 34","belly_31 Crew 50"],
    ["Belly 34/AB","v34 Vol 36","percent % 34","aft Crew 50"]
];
const unload=[
    ["Arrival","flight Flight 84","tail Tail 64","station Orig 43","pos Pos 39"],
    ["Timing","scheduled STA 47","eta ETA 47","block_in IN 51","variance +/− 35","status Status 84"],
    ["Topside","voids Voids 40","empties MTs 34"],
    ["P sections","front FV 31","rear RV 31","pmt MTs 40"],
    ["APU","apu INOP 36"],["Crew","topside TOP 49","front_p FP 48","rear_p RP 48","walk Walk 51"],
    ...bellies,
    ["Tail","next Dest 44"],["GSE","gpu GPU 35","hc H/C 34"],["Omni","omni Unit 40"]
];
const load=[
    ["Departure","flight Flight 84","tail Tail 64","station Dest 44","pos Pos 40","eta ETD 48",
        "win Win 36","adjusted Adj 48","status Status 99","apu APU 35"],
    ["Topside","topside Sup 51","report Report 55","target Target 51","wind Wind 48","rlc R-LC 53"],
    ["P sections","front_p FP 56","rear_p RP 56"],["Xtra","other CR 46"],
    ...bellies.map(([group,vol,,crew])=>[group,vol,crew]),
    ["Load planning","planner Planner 117","channel CH 37"]
];
const titles={block_in:"Block-In",report:"Report",rlc:"Actual R-LC",target:"R-LC target",wind:"Adjusted target",
    percent31:"Belly 31 percent",percent:"Belly 34/AB percent",
    apu:"APU INOP",v31:"31 volume",v34:"34/AB volume",front_p:"Front P",rear_p:"Rear P",
    other:"Extra crew",belly_31:"31 crew",aft:"34/AB crew",pmt:"P section empties",topside:"Topside"};
function assign(r,k,title){
    const id=r.slots[k]||"";
    const settled=r.sections.filter(x=>rolling(x)&&eligible(r,x)).every(x=>done(r,x)||r.slots[x]==="VOID");
    if(k==="other"&&!id&&(r.complete||settled||r.out))return name(el("span","off"),r.flight+" Extra crew not needed");
    if(!eligible(r,k))return el("span");
    const finished=done(r,k);
    const box=el("div","rp-slot"+(id==="VOID"||finished?" off":""));
    const choose=async value=>{
        const change={mission:r.id,field:"slot",section:k,value};
        const field=volume(k);
        if(!field)return send(change);
        // Blur may already have started the volume save while the picker was open.
        if(saving)await flushing;
        const row=state.rows.find(x=>x.id===r.id);
        if(!row||row.tail!==r.tail||(row.slots[k]||"")!==id||!eligible(row,k)||
           row.cancel||row.complete||done(row,k)){
            error("Assignment changed. Review the mission and choose again.");return;
        }
        return send(change,keyFor({mission:r.id,field}));
    };
    const s=personSelect(title,id,choose,true,
        k==="topside"&&r.inherited_topside);
    s.id="rp-slot-"+keyOf(r,k)+"-"+r.tail;
    s.disabled=!state.editor||!!finished||r.complete||r.cancel;
    box.append(s);
    if(id&&id===focusCrew)s.classList.add("hit");
    if(id&&state.crew[id]){
        const risks=r.inbound||k==="topside"?conflicts(r,id):[];
        if(risks.length){
            s.title+=" · "+risks.map(x=>x[1]).join(", ");
            s.classList.add(risks.some(x=>x[0]==="late")?"rp-clash":"rp-short");
        }
        if(!r.inbound&&rolling(k)&&!r.cancel){
            if(id===focusCrew&&!finished&&state.editor){
                const keys=queue(id), from=keys.indexOf(keyOf(r,k));
                const rank=choices(title+" priority",keys.map((_,i)=>[i+1,i+1]),from+1,n=>{
                    keys.splice(+n-1,0,...keys.splice(from,1));
                    send({field:"order",key:id,value:keys});
                });
                rank.className="rp-rank";box.append(rank);
            }
            if(state.editor){
                const b=name(button(finished?"✓":"○",()=>send({mission:r.id,field:"done",section:k,value:true})), "Complete "+title);
                b.disabled=!!finished;box.append(b);
            }
        }
    }
    return box;
}
function cell(r,key,title){
    const k=key==="aft"?(r.model==="757"?"belly_34":"ab"):key;
    const labelText=r.flight+" "+(titles[key]||title);
    const target={field:k,mission:r.id};
    const change=value=>send({...target,value});
    if(k==="flight"){
        const open=expanded.has(r.id);
        const b=button((open?"− ":"+ ")+r.flight,()=>{if(open)expanded.delete(r.id);else expanded.add(r.id);drawRows();},"rp-flight");
        b.setAttribute("aria-expanded",open);return b;
    }
    const frozen=page==="sim"&&(r.cancel||r.complete||r.out);
    const retained=value=>el("span","rp-retained",String(value??""));
    if(k in parts){
        if(!frozen){
            const slot=assign(r,k,labelText);
            if(volume(k))slot.dataset.belly=keyFor({mission:r.id,field:volume(k)});
            return slot;
        }
        const id=r.slots[k];
        return retained(id?label(id):"");
    }
    let e;
    if(["front","rear","pmt"].includes(k)&&!r.sections.includes("front_p"))return el("span");
    if(k==="percent31"&&!r.sections.includes("belly_31"))return el("span");
    const percent=k==="percent31"||k==="percent";
    if(frozen){
        if(["apu","gpu","hc"].includes(k))return retained(r.equipment[k]?"✓":"");
        if(["v31","v34"].includes(k)&&!r.sections.some(x=>volume(x)===k))return retained("");
        if(percent||["block_in","rlc","walk","report","v31","v34","voids","empties","front","rear","pmt","omni"].includes(k))
            return retained(r[k]??r.fields[k]);
    }
    if(["apu","gpu","hc"].includes(k)){
        e=name(el("input"),labelText);e.type="checkbox";e.checked=!!r.equipment[k];
        e.disabled=!r.tail;e.onchange=()=>change(e.checked);
    }else if(k==="omni"){
        e=choices(labelText,["","T1","T2","T3"].map(v=>[v,v]),r.fields[k]||"",change);
    }else if(["v31","v34"].includes(k)){
        const match=r.sections.find(x=>volume(x)===k);
        if(!match)return el("span");
        e=draftInput(labelText,r.fields[k],target,"number");e.disabled=!!done(r,match);
        const syncCrew=()=>{
            e.classList.toggle("off",e.value!==""&&+e.value===0);
            const slot=body.querySelector('[data-belly="'+e.dataset.edit+'"]');
            if(slot&&eligible(r,match)!==slot.classList.contains("rp-slot")){
                slot.replaceWith(cell(r,k==="v31"?"belly_31":"aft"));
            }
        };
        e.addEventListener("input",syncCrew);
        e.classList.toggle("off",e.value!==""&&+e.value===0);
    }else if(["block_in","rlc","walk","report","default"].includes(k)){
        e=draftInput(labelText,r[k]??r.fields[k],target,"time");e.disabled=!!r.out;
        if(k==="report"&&r.report&&!drafts.has(e.dataset.edit)){
            const display=el("span","rp-report",r.report);
            if(state.editor){
                const pencil=name(button("✎",()=>{
                    display.replaceWith(e);
                    e.focus();
                    e.select();
                }),"Edit "+labelText);
                e.addEventListener("blur",()=>{
                    if(e.isConnected&&!drafts.has(e.dataset.edit))e.replaceWith(display);
                });
                display.append(pencil);
            }
            return display;
        }
    }else if(percent||["voids","empties","front","rear","pmt"].includes(k)){
        e=draftInput(labelText,r.fields[k],target,k==="pmt"?"text":"number");
        if(k==="pmt")e.maxLength=8;
        if(percent)e.maxLength=3;
    }else{
        let v=r[k]??"";
        if(k==="win")v=v?(v>0?"+":"")+v:"";
        if(k==="variance"&&v>0)v="+"+v;
        const css=k==="variance"?(r[k]>0?"late":"green"):k==="status"?
            (r.cancel?"late":r.complete||r.block_in?"green":"blue"):"";
        return el("span",css,String(v));
    }
    e.disabled=e.disabled||r.cancel||(!state.editor&&page!=="mine");
    return e;
}
function dynamic(rows){
    const pending=rows.filter(r=>!r.cancel&&!r.complete&&!r.out).sort(byTime);
    return pending.concat(rows.filter(r=>!r.cancel&&(r.complete||r.out)).sort(byTime),rows.filter(r=>r.cancel).sort(byTime));
}
let drawRows, breakpoint;
function layout(){return [1050,730,480,0].find(x=>root.clientWidth>=x);}
function sim(){
    breakpoint=layout();
    const inbound=direction==="unload",dyn=state.prefs[direction];
    const rows=state.rows.filter(r=>r.inbound===inbound);
    const order=items=>dyn?dynamic(items):items;
    const second=rows.filter(r=>+r.wave===2).sort(byTime)[0];
    const wave=r=>+r.wave||(second&&byTime(r,second)>=0?2:1);
    const sections=inbound?[1,2].map(n=>order(rows.filter(r=>wave(r)===n))):[order(rows)];
    const tabs=["unload","load"].map(d=>button(d==="load"?"Load":"Unload",()=>{
        direction=d;query="";render();
    },direction===d?"on":""));
    const toolbar=bar(search("Search flights or crews",()=>drawRows()),
        personSelect("Highlight supervisor",focusCrew,id=>{focusCrew=id;render();}),
        el("div","rp-order",...["Fixed","Dynamic"].map((title,i)=>{
            const on=!!dyn===!!i;
            const b=button(title,()=>{if(!on)preference(direction,!!i);},on?"enabled":"");
            b.setAttribute("aria-pressed",on);
            return b;
        })),
        button(state.prefs.format?"J. Last":"Initials",()=>preference("format",!state.prefs.format)),
        button("Expand All",()=>{rows.forEach(r=>expanded.add(r.id));drawRows();}),
        button("Collapse All",()=>{expanded.clear();drawRows();}));
    if(!inbound&&state.editor){
        toolbar.append(button("Carry Topside "+(state.carry?"ON":"OFF"),()=>send({field:"carry",value:!state.carry}),state.carry?"enabled":""));
        if(focusCrew&&queue(focusCrew).length)toolbar.append(button("Reset Order",()=>send({field:"order",key:focusCrew,value:[]})));
    }
    const count=fn=>rows.filter(fn).length;
    const stats=bar(el("div","rp-order",...tabs),...[
        ["Scheduled",rows.length],[inbound?"Arrived":"Load complete",count(r=>!r.cancel&&(inbound?r.block_in:r.complete))],
        [inbound?"Unloaded":"Departed",count(r=>!r.cancel&&(inbound?r.complete:r.out))],
        ["Remaining",count(r=>!r.complete&&!r.cancel&&!r.out)],["Cancelled",count(r=>r.cancel)]
    ].map(([t,n])=>el("span","",t+" ",el("b","green",String(n)))));
    stats.append(el("strong","",state.label));
    stats.classList.add("rp-stats");controls.replaceChildren(stats,toolbar);
    const windows=rows.some(r=>r.win);
    const compact=["flight","station","pos","status","topside",...(inbound?["block_in","scheduled"]:["eta","rlc"])];
    if(breakpoint>=480)compact.push("tail","eta","adjusted","walk");
    if(breakpoint>=730)compact.push("front_p","rear_p","walk","report","wind","target","apu","variance");
    const cols=[],hidden=[],groups=el("tr"),headers=el("tr");
    for(const [group,...fields] of (inbound?unload:load)){
        let n=0;
        for(const field of fields){
            const [key,title,size]=field.split(" ");
            if(!windows&&["win","adjusted","wind"].includes(key))continue;
            if(breakpoint<1050&&!compact.includes(key)){hidden.push([key,group+" · "+title]);continue;}
            cols.push([key,title,+size]);headers.append(name(el("th","",title),titles[key]||title));n++;
        }
        if(n){const th=el("th","",group);th.colSpan=n;groups.append(th);headers.lastChild.className="edge";cols.at(-1).push("edge");}
    }
    const total=cols.reduce((n,c)=>n+c[2],0);
    const entryStart=cols.findIndex(([key])=>key===(inbound?"status":"topside"))+(inbound?1:0);
    const entryEnd=cols.findIndex(([key])=>key===(inbound?"next":"planner"));
    const widths=el("colgroup");
    for(const c of cols){const col=el("col");col.style.width=c[2]*100/total+"%";widths.append(col);}
    const tbody=el("tbody");
    const table=el("table","rp-table",widths,el("thead","",groups,headers),tbody);
    const scroll=el("div","rp-scroll",table);
    const top=body.firstChild?.scrollTop||0;
    body.replaceChildren(scroll);
    drawRows=()=>{
        const y=scroll.scrollTop;
        tbody.replaceChildren();
        for(const [index,missions] of sections.entries()){
            if(inbound){
                const heading=el("th","rp-wave",index?"2nd Wave":"1st Wave");
                heading.colSpan=cols.length;
                tbody.append(el("tr","",heading));
            }
            for(const r of missions){
                if(query){
                    const terms=[r.flight,r.station,r.tail,r.pos,r.planner,r.status];
                    for(const id of Object.values(r.slots)){
                        const c=state.crew[id];
                        if(c)terms.push(full(c),label(id),c.first[0]+(c.last[0]||""));
                    }
                    if(!terms.join(" ").toLowerCase().includes(query.trim().toLowerCase()))continue;
                }
                const tr=el("tr",r.cancel?"cancel":r.complete||r.out?"finished":"");
                tr.dataset.flight=r.flight;
                const hasDetails=!inbound||hidden.length||Object.values(r.slots).some(id=>conflicts(r,id).length);
                for(const [column,[k,t,,edge]] of cols.entries()){
                    const field=k==="flight"&&!hasDetails?el("span","rp-flight",r.flight):cell(r,k,t);
                    const td=el("td",edge,field);
                    if(column>=entryStart&&(entryEnd<0||column<entryEnd))td.classList.add("rp-entry");
                    tr.append(td);
                }
                tbody.append(tr);
                if(hasDetails&&expanded.has(r.id)){
                    const detail=el("div","rp-detail");
                    for(const [k,t] of hidden)detail.append(el("label","",el("small","",t),cell(r,k,t)));
                    if(!inbound)for(const [k,v] of [["Shift doors",r.doors.join(", ")],["Pure pull",r.pure],["Mix pull",r.mix]]){
                        detail.append(el("div","",el("small","",k),v??""));
                    }
                    for(const id of new Set(Object.values(r.slots))){
                        for(const [cls,msg] of conflicts(r,id))detail.append(el("div",cls,label(id)+" · "+msg));
                    }
                    const td=el("td","",detail);td.colSpan=cols.length;tbody.append(el("tr","",td));
                }
            }
        }
        if(!tbody.querySelector("[data-flight]")){
            const td=el("td","","No matching missions");td.colSpan=cols.length;tbody.append(el("tr","",td));
        }
        scroll.scrollTop=y;
    };
    drawRows();scroll.scrollTop=top;
}
function settings(){
    const general=el("div","rp-panel",bar(el("h2","","Conflict warnings")));
    for(const [key,title] of [["duration","Expected unload duration"],["travel","Travel between assignments"]]){
        const box=draftInput(title,state[key],{field:key},"number");
        general.append(el("label","rp-setting",title,box,"min"));
    }
    const times=el("div","rp-panel",bar(el("h2","","Crew Report Times")),
        el("div","rp-head","Departure · Topside default"));
    for(const r of state.reports){
        const box=draftInput(r.flight+" "+r.sort+" default report",r.default,
            {field:"default",key:String(r.master)},"time");
        times.append(el("label","rp-setting",r.flight+" · "+r.station+" · "+r.sort,box,""));
    }
    if(!state.reports.length)times.append(bar("No active master departures."));
    body.replaceChildren(el("div","rp-deck",general,times));
}
let changedOrder=false;
function personal(){
    const me=state.me, jobs=queue(me);
    const cancelled=el("details","rp-panel rp-cancelled");
    cancelled.open=!!body.querySelector(".rp-cancelled[open]");
    const closed=el("details","rp-panel rp-closed");
    closed.open=!!body.querySelector(".rp-closed[open]");
    const active=[[],[]], past=[], voided=[];
    for(const r of [...state.rows].sort(byTime)){
        const keys=r.sections.filter(k=>r.slots[k]===me);
        if(!keys.length)continue;
        const live=keys.filter(k=>!done(r,k));
        const first=jobs.findIndex(x=>live.some(k=>keyOf(r,k)===x));
        const card=el("article","rp-card");
        card.dataset.flight=r.flight;
        const stateText=r.cancel?"Cancelled":r.status;
        card.append(bar(el("strong","",r.flight),el("b","blue",r.station||"—"),
            el("b","",r.pos||"—"),el("div","",r.tail||"—"),r.model&&r.model!=="unknown"?el("small","",r.model):"",
            el("span",r.cancel?"late":"green",stateText)));
        const times=r.inbound?[["STA",r.scheduled],["ETA",r.eta],["IN",r.block_in],["Walk",r.fields.walk],["Next",r.next]]:
            [["Report",keys.includes("topside")?r.report:""],["ETD",r.eta],["Adj",r.adjusted],["Target",r.wind||r.target],["R-LC",r.rlc],["Out",r.out]];
        const info=el("div","rp-times");
        for(const [text,time] of times)if(time)info.append(el("div","",el("small","",text),time));
        for(const [k,title] of Object.entries({apu:"APU INOP",gpu:"GPU",hc:"H/C"})){
            if(r.equipment[k])info.append(el("b","warn",title));
        }
        card.append(info);
        for(const k of keys){
            const complete=done(r,k);
            const line=bar(el("b",complete?"":"green",parts[k]),volume(k)?String(r.fields[volume(k)]??""):"");
            const index=jobs.indexOf(keyOf(r,k));
            if(index>=0)line.append(el("small","green",index===0?"CURRENT":index===1?"NEXT":"UPCOMING "+(index+1)));
            if(!r.cancel&&!r.out){
                if(k==="topside"){
                    const title=r.inbound?"Walk":"R-LC";
                    line.append(el("label","rp-time",title,cell(r,r.inbound?"walk":"rlc",title)));
                }else if(!r.inbound&&rolling(k)&&!r.complete&&(!complete||r.undoable.includes(k))){
                    line.append(button(complete?"Undo":"Complete",()=>send({mission:r.id,field:"done",section:k,value:!complete}),complete?"":"enabled"));
                }
            }
            if(complete)line.append(el("small","","Complete"));
            card.append(line);
        }
        for(const [cls,msg] of conflicts(r,me))card.append(el("small",cls,msg));
        const extra=el("details","rp-extra",el("summary","","Mission details"));
        const items=r.inbound?[["+/−",r.variance],["Wave",r.wave],["Top voids",r.fields.voids],["Top MTs",r.fields.empties],["FV",r.fields.front],
            ["RV",r.fields.rear],["P MTs",r.fields.pmt],["Omni",r.fields.omni]]:
            [["STD",r.scheduled],["Base target",r.target],["Window target",r.wind],["Planner",r.planner],["Channel",r.channel],["Shift doors",r.doors.join(", ")],["Pure",r.pure],["Mix",r.mix],["Window",r.win]];

        for(const k of r.sections){
            const pieces=volume(k)&&r.fields[volume(k)]!==undefined?String(r.fields[volume(k)]):"";
            const crew=label(r.slots[k]);
            const value=[pieces,crew].filter(Boolean).join(" · ");
            if(value)extra.append(el("div",r.slots[k]===me?"green":"",parts[k]+" · "+value));
        }
        for(const [t,v] of items)if(v!==undefined&&v!==null&&v!=="")extra.append(el("div","",t+" · "+v));
        extra.open=expanded.has(r.id);
        extra.ontoggle=()=>{if(extra.isConnected){if(extra.open)expanded.add(r.id);else expanded.delete(r.id);}};
        card.append(extra);
        if(r.cancel)voided.push(card);
        else if(!live.length)past.push(card);
        else active[r.inbound?0:1].push({card,first,row:r});
    }
    const auto=active[1].filter(x=>x.first>=0).sort((a,b)=>a.first-b.first);
    let i=0;
    const panels=active.map((list,d)=>el("div","rp-panel",el("div","rp-head",(d?"Load":"Unload")+" · "+list.length),
        ...list.map(x=>x.first>=0?auto[i++].card:x.card),
        ...(!list.length?[bar("No active assignments.")]:[])));
    closed.append(el("summary","rp-head","Completed · "+past.length),...past);
    cancelled.append(el("summary","rp-head","Cancelled · "+voided.length),...voided);
    controls.append(bar(el("h2","","My Assignments"),state.label,changedOrder?el("b","warn","Order updated"):""));
    controls.append(bar(...["Unload","Load","Completed","Cancelled"].map((s,i)=>
        el("small","",s+" "+[...active,past,voided][i].length))));
    body.replaceChildren(...(!me?[bar("No linked supervisor account.")]:[]),el("div","rp-deck",...panels),closed,cancelled);
}
function render(){
    const formValues=page==="crews"?[...body.querySelectorAll("form input")].map(e=>e.value):[];
    controls.replaceChildren();
    ({crews:crewBuilder,sim,mine:personal,settings})[page]();
    if(formValues.some(Boolean)){
        body.querySelectorAll("form input").forEach((e,i)=>{e.value=formValues[i];});
        editing=true;
    }
}
render();
// Defer layout writes out of the observer delivery cycle (including WebKit).
function fitBoard(){
    if(page==="sim"&&layout()!==breakpoint&&!editing&&!saving&&!picker)sim();
}
if(page==="sim"){
    new ResizeObserver(()=>{
        if(layout()!==breakpoint)requestAnimationFrame(fitBoard);
    }).observe(root);
    root.addEventListener("focusout",()=>{if(layout()!==breakpoint)requestAnimationFrame(fitBoard);});
}

// Use the shared lifecycle. A write, dirty draft or hidden page invalidates an in-flight read.
const live=window.NeoLiveUpdates.create({
    root,intervalMs:30000,immediate:false,continuousWhileVisible:true,
    async poll(cycle){
        if(saving||blocked)return;
        const before=epoch;
        try{
            const res=await fetch(root.dataset.url,{signal:cycle.signal,headers:{"If-None-Match":'"'+version+'"',"X-Reptile-Live":"1"}});
            if(!cycle.current()||before!==epoch)return;
            if(res.redirected||[401,403].includes(res.status)){
                deny();return;
            }
            if(res.status===409){
                blocked=true;live.setEnabled(false);error("Live updates stopped. Check the current Sort.");return;
            }
            if(res.status===304){if(!editing)feedback.replaceChildren();return;}
            if(!res.ok)throw new Error();
            const result=await res.json();
            if(!cycle.current()||before!==epoch)return;
            if(result.data.operation!==state.operation||result.data.gateway!==state.gateway){
                blocked=true;live.setEnabled(false);error("Sort changed.");return;
            }
            if(editing||picker||root.querySelector("select:focus")){
                return;
            }

            if(page==="mine"){
                const before=queue(state.me), after=queue(result.data.me,result.data);
                changedOrder=before.length!==after.length||before.some((job,i)=>job!==after[i]);
            }
            accept(result);
        }catch(err){
            if(cycle.current()&&before===epoch){error("Refresh failed. Data may be stale.");throw err;}
        }
    }
});
// Settings use version-checked saves and the conflict response, not a live board.
if (page !== "settings") live.setEnabled(true);
})();
