/* All report actions after Load Sort are confined to this document and its worker. */
(()=>{
"use strict";
const $=id=>document.getElementById("fs-"+id);
const scope="neoapps.sim.v1."+document.getElementById("fuel-sim").dataset.scope;
const el=(tag,text,cls)=>{
    const e=document.createElement(tag);
    if(text!=null)e.textContent=text;
    if(cls)e.className=cls;
    return e;
};
const btn=(label,fn)=>{
    const b=el("button",label);b.type="button";b.onclick=()=>safe(fn);return b;
};
const num=(x,d=0)=>numeric(x)?x.toLocaleString("en-US",{maximumFractionDigits:d}):"—";
const mins=x=>numeric(x)?num(x,1)+"m":"—";
const mean=xs=>xs.length?xs.reduce((a,b)=>a+b,0)/xs.length:null;
const sum=(list,get)=>list.reduce((x,v)=>x+(get(v)||0),0);
const say=(s,warn=false)=>{$("msg").className=warn?"warn":"";$("msg").textContent=s;};
function safe(fn){try{fn();}catch(error){say(error.message,true);}}
let data,config,worker,inFlight=false,resume=false,running=false,active,requestSet,formatter,localDays;
let profiles={},overrides=new Map(),runs=new Map(),pending=[],byKey,started,token=0;
const types=["B757","A300","B767ER","B747-400","B747-8"];
const factory=()=>({...structuredClone(defaults),rates:{...(data?.rates||Object.fromEntries(types.map(k=>[k,300])))}});
const freshTruck=i=>({id:"T"+(i+1),cap:9900,gas:9900,loc:"Remote",start:0,stops:[]});
const ramps=Object.fromEntries(locations.map((r,i)=>[r,["Remote","Alpha","Bravo","Charlie","Delta","Echo"][i]]));
const labels={travel:"Travel",setup:"Setup",pump:"Pumping",wrap:"Wrap-up",wait:"Wait",idle:"Idle",
    farmOut:"To farm",farmBack:"Return",queue:"Queue",fill:"Top-off",roundtrip:"Recorded trip",down:"Downtime",
    defuel:"Defuel",retired:"Defuel · out of service"};
const clock=(v,seconds=false)=>{
    if(!numeric(v)||!formatter)return "—";
    const stamp=formatter.format(new Date(Date.parse(data.anchor)+Math.round(v*60)*1000));
    return seconds?stamp:stamp.slice(0,5);
};
function initTime(){
    formatter=new Intl.DateTimeFormat("en-GB",{timeZone:data.zone,hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"});
    localDays=new Map();
    for(let i=-1440;i<=data.end+1440;i++){
        const k=clock(i);
        if(!localDays.has(k))localDays.set(k,[]);
        localDays.get(k).push(i);
    }
}
function readTime(s,name){
    if(!s)return null;
    const matches=localDays.get(s.slice(0,5))||[];
    const inside=matches.filter(v=>v>=0&&v<=data.end);
    if(inside.length>1)throw Error(name+" is ambiguous during the clock change.");
    const best=inside[0]??matches.sort((a,b)=>Math.abs(a-data.end/2)-Math.abs(b-data.end/2))[0];
    if(!numeric(best))throw Error("Invalid local time for "+name);
    return best+(Number(s.slice(6))||0)/60;
}
function table(host,headers,rows,classes=[],sortable=false){
    const t=el("table"),head=t.createTHead().insertRow(),body=t.createTBody();
    let direction=1;
    headers.forEach((label,i)=>{
        const th=el("th");
        if(sortable)th.append(btn(label,()=>{
            const text=r=>r.cells[i].innerText;
            const list=[...body.rows].sort((a,b)=>direction*text(a).localeCompare(text(b),"en",{numeric:true}));
            body.append(...list);direction*=-1;
        }));
        else th.textContent=label;
        head.append(th);
    });
    rows.forEach((cells,index)=>{
        const r=body.insertRow();r.className=classes[index]||"";
        cells.forEach((v,i)=>{
            const cell=r.insertCell();cell.dataset.title=headers[i];
            cell.append(v??"—");
        });
    });
    host.replaceChildren(t);
}
function invalidate(){
    pause();$("results").hidden=true;runs.clear();active=null;pending=[];token++;
    inFlight=resume=running=false;enable();
}
function enable(){
    for(const id of ["go","compare"])$(id).disabled=running||!data||!data.jobs.length||$("sort").value!==String(data.id);
}
function field(host,obj,key,label,kind="number",min=0,max=10000,change=null){
    const wrap=el("label",label);
    const select=typeof kind==="object";
    const input=el(select?"select":"input");
    if(select)for(const [k,s] of Object.entries(kind))input.add(new Option(s,k));
    else input.type=kind;
    if(kind==="number"){input.min=min;input.max=max;input.step="any";}
    if(kind==="text")input.maxLength=22;
    if(kind==="checkbox")input.checked=!!obj[key];else input.value=obj[key]??"";
    input.required=kind!=="checkbox";
    input.onchange=()=>{
        obj[key]=kind==="number"?input.valueAsNumber:kind==="checkbox"?input.checked:input.value.trim();
        invalidate();if(change)change();if(key==="defuel")review();
    };
    wrap.append(input);host.append(wrap);
    return input;
}
const grid=host=>{const e=el("div",null,"fields");host.append(e);return e;};
function vehicle(host,t,i,special=false){
    const box=el("div",null,"vehicle"),fields=grid(box);
    field(fields,t,"id","Truck ID","text");
    field(fields,t,"cap","Capacity · gal","number",1,100000);
    if(config.manual||special)field(fields,t,"gas","Start · gal","number",0,100000);
    field(fields,t,"loc","Start ramp",ramps);
    if(t.delay!=null)field(fields,t,"delay","Delay after OFF · min");
    else field(fields,t,"start","Start · min after open");
    const stops=el("div");
    const draw=()=>{
        stops.replaceChildren();
        t.stops.forEach((interval,n)=>{
            const f=grid(stops);
            field(f,interval,0,"Down · min after open");field(f,interval,1,"Back · min after open");
            f.append(btn("Remove interval",()=>{t.stops.splice(n,1);draw();invalidate();}));
        });
    };
    draw();box.append(stops,btn("+ Downtime · "+(t.id||i),()=>{t.stops.push([0,15]);draw();invalidate();}));
    host.append(box);
}
function settings(){
    const host=$("options"), c=config;
    const expanded=[...host.querySelectorAll("details[open]")].map(e=>e.dataset.key);
    host.replaceChildren();
    function section(name){
        const d=el("details");d.dataset.key=name;d.open=expanded.includes(name);
        d.append(el("summary",name));host.append(d);return d;
    }
    $("count").value=c.count;
    const fleet=section("Fleet configuration & downtime");
    let f=grid(fleet);
    field(f,c,"manual","Manual inventory","checkbox",0,0,settings);
    field(f,c,"min","Compare from","number",1,24).step="1";
    field(f,c,"max","Compare to","number",1,24).step="1";
    fleet.append(el("p","Starts and downtime use elapsed minutes from physical opening. Comparison adds full Remote trucks unless configured here."));
    for(let i=0;i<Math.min(24,c.count);i++){
        c.trucks[i]??=freshTruck(i);
        vehicle(fleet,c.trucks[i],i+1);
    }
    f=grid(section("Availability & timing"));
    for(const [k,name] of Object.entries({start:"Start after open",delay:"After Block-In",setup:"Setup",wrap:"Wrap-up"}))
        field(f,c,k,name+" · min");
    const rates=section("Aircraft pump rates");
    rates.append(el("p",data?"Inherited from NeoScorpion · "+Object.entries(data.rates).map(([k,v])=>k+" "+v).join(" / ")+" GPM. Changes are local.":"Load a Sort for configured GPM."));
    f=grid(rates);
    for(const k of types)field(f,c.rates,k,k+" · GPM","number",1);
    f=grid(section("Ramp travel"));
    for(const [k,label] of [["same","Same ramp"],["adjacent","Adjacent"],["extra","Each further ramp"]])field(f,c,k,label+" · min");
    locations.forEach((k,i)=>field(f,c.remote,i,"Remote ↔ "+ramps[k]+" · min"));
    const farm=section("Fuel farm & top-offs");
    const h=data?.stats;
    farm.append(el("p",h?.count?"Completed trips ≥30 min · "+h.first+" – "+h.last+" · "+h.count+" trips · mean "+mins(h.average)+" · median "+mins(h.median):"No qualifying roundtrips loaded."));
    f=grid(farm);
    field(f,c,"mode","Roundtrip",{fixed:"Fixed",calculated:"Calculated"},0,0,settings);
    if(c.mode==="fixed")field(f,c,"fixed","Total · min","number",1);
    field(f,c,"islands","Open islands","number",1,24).step="1";
    field(f,c,"reserve","Reserve · gal","number",0,100000);
    field(f,c,"threshold","Proactive below · gal","number",0,100000);
    field(f,c,"out","To farm · min");field(f,c,"back","To Remote · min");
    if(c.mode==="calculated"){
        field(f,c,"connect","Connect · min");field(f,c,"farm","Farm · GPM","number",1);
        field(f,c,"disconnect","Disconnect · min");
        farm.append(el("p","Provisional components · queue time is additional."));
    }
    const def=section("Defueling & replacement");
    f=grid(def);
    field(f,c,"strategy","Truck strategy",{unused:"Unused truck first",lowest:"Lowest inventory"},0,0,settings);
    field(f,c,"defuel","Fallback GPM · 0 off");
    for(const [key,label] of [["unused","Supply unused truck"],["replacement","Enable replacement"]]){
        if(key==="unused"&&c.strategy!=="unused")continue;
        const proxy={yes:!!c[key]};
        field(f,proxy,"yes",label,"checkbox",0,0,()=>{
            c[key]=proxy.yes?{...freshTruck(0),id:key==="unused"?"D1":"R1",...(key==="unused"?{gas:0}:{delay:0})}:null;
            settings();
        });
        if(c[key])vehicle(def,c[key],key,true);
    }
}
function check(){
    const bad=$("options").querySelector(":invalid");
    if(bad){
        $("settings").open=bad.closest("details").open=true;bad.reportValidity();
        throw Error("Check highlighted settings.");
    }
    const c=config;
    if(c.min>c.max)throw Error("The comparison minimum exceeds the maximum.");
    if(c.mode==="fixed"&&c.fixed<=c.out+c.back)throw Error("Leave positive island time in the fixed roundtrip.");
    for(const t of [...c.trucks.slice(0,c.count),c.unused,c.replacement].filter(Boolean)){
        if(!t.id||t.cap<=c.reserve||((c.manual||t===c.unused||t===c.replacement)&&t.gas>t.cap))
            throw Error("Check ID, capacity, reserve and starting gallons for "+t.id);
        if(t.stops.some(([a,b])=>a>=b))throw Error("Downtime must end after it begins.");
    }
}
function profilesList(value=""){
    $("profile").replaceChildren(new Option("Standard settings",""));
    for(const key of Object.keys(profiles).sort())$("profile").add(new Option(key,key));
    $("profile").value=value;$("name").value=value;
}
function restore(){
    config=Object.hasOwn(profiles,$("profile").value)?structuredClone(profiles[$("profile").value]):factory();
    $("name").value=$("profile").value;settings();invalidate();review();
}
function profileAction(action){
    const old=$("profile").value,key=$("name").value.trim();
    if(action!=="save"&&!old)throw Error("Select a named profile.");
    if(action!=="delete"&&(!key||["__proto__","constructor","prototype"].includes(key)))throw Error("Choose a profile name.");
    if(action!=="delete"&&Object.hasOwn(profiles,key)&&(key!==old||action==="copy"))throw Error("Choose a different name.");
    if(action==="save")check();
    const copy={...profiles};
    if(action==="delete"||action==="rename")delete copy[old];
    if(action!=="delete")copy[key]=structuredClone(action==="save"?config:profiles[old]);
    profiles=copy;
    profilesList(action==="delete"?"":key);restore();
    try{localStorage.setItem(scope,JSON.stringify(copy));say("Profile updated on this browser.");}
    catch{say("Storage unavailable. Profiles will last only until you leave.",true);}
}
const jobList=()=>data.jobs.map(j=>({...j,...overrides.get(j.key)}));
function review(){
    if(!data)return;
    const jobs=jobList();
    let gaps=0;
    const rows=jobs.map(j=>{
        const missingFields=missing(j,config);
        if(missingFields.length&&(j.cancel==null||j.cancel>data.end))gaps++;
        return [btn(j.flight,()=>edit(j)),j.dest,j.tail,j.type,j.park||j.ramp,j.kind,clock(j.arrival),clock(j.load),
            clock(j.qty),num(j.gal),clock(j.etd),el("span",j.cancel!=null?"Cancellation "+clock(j.cancel):
            missingFields.join(", ")||(j.manual?"Manual":j.source),missingFields.length?"warn":"")];
    });
    $("coverage").textContent=jobs.length+" requests · "+gaps+" with gaps · "+overrides.size+" overrides";
    table($("requests"),["Flight","To","Tail","Aircraft","Parking","Cycle","Block-In","Load","Qty at","Gal","ETD","Source / gaps"],rows,[],true);
    $("review").hidden=false;
}
function edit(j){
    const host=$("fields");host.replaceChildren();
    $("edit-title").textContent=j.flight+" · "+j.dest+" · "+j.kind+" · "+num(j.lbs)+" lb";
    const fields={};
    for(const [key,title,kind] of [
        ["tail","Aircraft tail","text"],["type","Aircraft type",types],["ramp","Ramp",locations],
        ["arrival","Block-In","time"],["eta","Known ETA","time"],["etaAt","ETA known at","time"],
        ["load","Load receipt","time"],["qty","Quantity known","time"],["gal","Required gal","number"],
        ["etd","Effective ETD","time"],["linked","Tail assigned","time"],["parkAt","Parking known","time"],
        ["cancel","Cancellation","time"],...(j.kind==="defuel"?[["duration","Duration · min","number"]]:[])]){
        const label=el("label",title),input=el(Array.isArray(kind)?"select":"input");
        if(Array.isArray(kind))for(const k of ["",...kind])input.add(new Option(ramps[k]||k||"Unknown",k));
        else input.type=kind;
        if(kind==="time")input.step=1;
        if(kind==="number"){input.min=0;input.max=100000;input.step="any";}
        input.value=kind==="time"?clock(j[key],true):j[key]??"";
        fields[key]=[input,input.value];label.append(input);host.append(label);
    }
    const apply=()=>{$("dialog").close();invalidate();review();say("Review updated for this Sort. Generate to apply.");};
    $("error").textContent="";
    $("cancel").onclick=()=>$("dialog").close();
    $("undo").onclick=()=>{overrides.delete(j.key);apply();};
    $("form").onsubmit=e=>{
        e.preventDefault();
        try{
            const patch={...overrides.get(j.key),manual:true};
            for(const [k,[input,value]] of Object.entries(fields)){
                if(input.value===value)continue;
                patch[k]=input.type==="time"?readTime(input.value,k):input.type==="number"?(input.value?input.valueAsNumber:null):input.value.trim();
            }
            if("gal" in patch&&numeric(patch.gal)&&patch.gal>0)patch.conflict=false;
            if("ramp" in patch)patch.park=patch.ramp;
            if("load" in patch&&j.cycle>1)patch.open=patch.load;
            if("eta" in patch&&!numeric(patch.etaAt??j.etaAt))throw Error("Enter when the estimate was known.");
            patch.edits=data.jobs.find(x=>x.key===j.key).edits.filter(x=>
                !(("gal" in patch||"qty" in patch)&&"gal" in x)&&!("etd" in patch&&"etd" in x));
            overrides.set(j.key,patch);apply();
        }catch(err){$("error").textContent=err.message;}
    };
    $("dialog").showModal();
}

// Collapse multiple physical visits and follow-up requests into aircraft outcomes.
function metrics(run){
    const jobs=run?run.jobs:data.jobs,blocks=run?run.blocks:data.actual;
    const groups=new Map(),waits=[],lengths=[],finishes=[],late=[];
    const duration=states=>sum(blocks,b=>states.includes(b.state)?b.end-b.start:0);
    for(const j of jobs){
        if(j.cancel!=null&&j.cancel<=data.end)continue;
        if(!groups.has(j.mid))groups.set(j.mid,[]);
        const off=run?j.off:j.actualOff,on=run?j.on:j.actualOn;
        groups.get(j.mid).push({off,due:run?j.deadline:j.finalEtd});
        const ready=run?j.ready:[j.load,j.arrival,j.qty].every(numeric)?Math.max(j.load,j.arrival,j.qty):null;
        if(numeric(ready)&&numeric(on)&&on>=ready)waits.push(on-ready);
        if(numeric(off)&&numeric(on)&&off>=on)lengths.push(off-on);
    }
    let uncertain=false;
    for(const list of groups.values()){
        if(list.some(j=>j.off==null))continue;
        const {off,due}=list.sort((a,b)=>b.off-a.off)[0];
        finishes.push(off);
        if(due==null)uncertain=true;
        else if(off>due+EPS)late.push(off-due);
    }
    const idle=duration(["idle"]),work=duration(["travel","pump","defuel","setup","wrap","farmOut","farmBack","queue","fill","wait"]);
    const gal=sum(blocks,b=>b.state==="pump"?b.gal:0);
    return {aircraft:groups.size,done:finishes.length,late:uncertain?null:late.length,unfinished:groups.size-finishes.length,
        remaining:!run||jobs.some(j=>!j.cancelled&&j.remaining==null)?null:sum(jobs,j=>!j.cancelled&&j.remaining),
        finish:finishes.length?Math.max(...finishes):null,lateness:uncertain?null:sum(late,x=>x),gal,
        idle:run?idle:null,travel:run?duration(["travel","farmOut","farmBack"]):null,
        queue:run?duration(["queue"]):null,util:run&&work+idle?100*work/(work+idle):null,
        tops:blocks.filter(b=>b.state===(run?"farmBack":"roundtrip")&&!b.cut&&!b.interrupted).length,
        replacements:run?.trucks.filter(t=>t.role==="replacement").length||0,
        wait:mean(waits),duration:mean(lengths)};
}
const util=m=>m.util==null?"—":num(m.util,1)+"%";
function compare(){
    const list=[...runs.values()];
    const covered=requestSet.jobs.every(j=>(j.cancel!=null&&j.cancel<=data.end)||!missing(j,config).length);
    const best=list.find(r=>covered&&r.stats.aircraft&&!r.stats.unfinished&&r.stats.late===0);
    const rows=list.map((r,i)=>{
        const m=r.stats,prev=list[i-1]?.stats;
        return [btn(r.count+(r===best?" ✓":""),()=>display(r)),m.replacements,m.done,m.late,m.unfinished,num(m.remaining),
            clock(m.finish),mins(m.lateness),m.tops,mins(m.travel),mins(m.idle),mins(m.queue),
            util(m),mins(m.wait),prev?(m.done-prev.done)+" done · "+(prev.late-m.late)+" fewer late":"—"];
    });
    table($("table"),["Fleet","+ Rep.","Done","Late","Open","Gal left","Last OFF","Late min","Trips","Travel","Idle","Queue","Util.","Wait ON","Gain"],rows,
        list.map(r=>(r===best?"best ":"")+(r===active?"selected":"")));
    $("table").prepend(el("p",best?"Smallest tested on-time fleet · "+best.count+" starting trucks"+
        (overrides.size?" with manual assumptions":""):covered?"No tested fleet finished every aircraft on time.":"Incomplete evidence · no valid minimum.",
        best?"good":"muted"));
}
function summary(){
    const m=active.stats,a=metrics(null);
    const row=(name,x)=>[name,x.done,x.late,x.unfinished,num(x.gal),mins(x.wait),mins(x.duration),x.tops,mins(x.idle),mins(x.travel),util(x),clock(x.finish)];
    table($("summary"),["Operations","Done","Late","Open","Gal fueled","Avail → ON","ON → OFF","Trips","Idle","Travel","Util.","Last OFF"],
        [row("Actual",a),row("Sim · "+active.count,m)]);
    $("summary").append(el("p",(m.done-a.done>=0?"+":"")+(m.done-a.done)+" aircraft completed vs actual · "+
        m.replacements+" replacements · "+active.history.filter(d=>d.reason.startsWith("Incomplete top-off")).length+
        " incomplete top-offs · "+num(m.remaining)+" gal remaining · "+overrides.size+" overrides. Actual totals use recorded visits only. — unknown."));
    const rows=active.jobs.map(j=>{
        const x=byKey.get(j.key),due=j.deadline??j.etd;
        const lag=numeric(j.ready)&&numeric(due)?Math.max(0,j.ready-due):null;
        const delay=numeric(j.off)&&numeric(due)?Math.max(0,j.off-due):null;
        return [btn(j.flight,()=>{seek(j.on??j.ready??0);inspect(null,j);$("detail").focus();}),
            j.dest,j.kind,clock(due),clock(j.ready),clock(x.actualOn),clock(x.actualOff),
            clock(j.on),clock(j.off),num(j.done),num(j.remaining),mins(lag),mins(delay==null||lag==null?null:delay-lag),
            el("span",j.cancelled?"Cancelled":j.off==null?j.reason:delay>0?"Late "+mins(delay):"Complete",delay>0||j.off==null?"warn":"good")];
    });
    table($("missions"),["Flight","To","Cycle","ETD","Ready","Act ON","Act OFF","Sim ON","Sim OFF","Gal","Left","Upstream","After ready","Outcome"],rows,[],true);
    $("missions").prepend(el("p","Upstream is eligibility past departure. After ready is additional lateness through OFF, including travel and service. Times reflect evidence availability, not individual performance."));
}

let pos=0,zoom=1,offset=0,frame=0,last=0,logPage=0,tracks=[],cursorNodes=[],liveAt=-1;
const bounds=()=>data.end/zoom;
const pct=t=>100*(t-offset)/bounds()+"%";
const isLate=b=>["pump","defuel"].includes(b.state)&&!b.cut&&!b.interrupted&&b.end>(b.segment?.deadline??byKey.get(b.job)?.finalEtd??Infinity);
const caption=b=>{
    const j=byKey.get(b.job);
    return b.truck+" · "+labels[b.state]+(j?" · "+j.flight+" "+j.dest:"")+" · "+clock(b.start,true)+" – "+clock(b.end,true)+
        (b.interrupted?" · interrupted":"")+(b.cut?" · cutoff":"")+(isLate(b)?" · late":"");
};
function inspect(b,j,d){
    const h=$("detail"),key=j?.key||b?.job||d?.job;
    const sim=b?.decision!=null||!b;
    const x=sim?byKey.get(key):data.jobs.find(v=>v.key===key);
    j=j||active.jobs.find(v=>v.key===key);
    d=d||active.history[b?.decision];
    const s=b?.segment||(!b?j?.segments.find(v=>v.truck===d?.truck)||j?.segments[0]:null);
    const top=b&&["fill","roundtrip"].includes(b.state);
    const facts=[
        ["Aircraft",x&&[b?.tail||x.tail,b?.type||x.type,x.park||x.ramp].filter(Boolean).join(" · ")],
        ["Request",x&&x.kind+" · "+num(x.lbs)+" lb"],["Block-In",clock(x?.arrival,true)],
        ["Arrival eligible",clock(sim&&numeric(x?.arrival)?x.arrival+config.delay:null,true)],
        ["Load received",clock(s?.load??x?.load,true)],["Quantity at",clock(x?.qty,true)],
        ["Dispatch",clock(s?.dispatch??b?.receipt,true)],["Travel / setup",mins(s?.travel)+" / "+mins(s?.setup)],
        ["ON / OFF",clock(sim?s?.on:top?null:b?.start,true)+" / "+clock(sim?s?.off:top?null:b?.end,true)],
        ["Available",clock(s?.available,true)],["Effective ETD",clock(sim?s?.deadline??j?.etd:x?.finalEtd,true)],
        ["Margin at dispatch",mins(s?.margin)],["Assigned / moved gal",num(s?.gal)+" / "+num(top&&numeric(b.before)&&numeric(b.after)?b.after-b.before:s?.delivered??b?.gal,1)],
        ["Inventory · gal",num(b?.before??s?.before,1)+" → "+num(b?.after,1)],
        ["Evidence",x?.manual?"Manual override":b?.provenance||x?.source],["Location",top?"Fuel farm":ramps[b?.location]||b?.location]
    ];
    h.replaceChildren(el("strong",b?caption(b):(x?.flight||"")+" "+(x?.dest||"")+" · "+(d?.reason||"Request")));
    const box=el("div",null,"facts");
    for(const [k,v] of facts){
        if(v==null||v==="—"||v==="— / —"||v==="— → —")continue;
        const field=el("div");field.append(el("small",k),v);box.append(field);
    }
    h.append(box);
    if(d)h.append(el("p",d.reason+" · "+d.details));
    if(sim&&j?.off==null&&j)h.append(el("p",j.reason,"warn"));
    if(b)h.append(btn("Jump to event",()=>seek(b.start)));
}
function draw(){
    const span=bounds();
    offset=Math.max(0,Math.min(data.end-span,pos-span/2));
    tracks=[];cursorNodes=[];
    const narrow=$("ruler").clientWidth<560;
    const step=[1,2,5,10,15,30,60,90,120,180,240,360,480,720].find(x=>span/x<=(narrow?4:10))||720;
    function lane(row,heading,blocks,truck,ruler=false){
        const left=el("span",heading),meter=el("small"),track=el("div",null,"track");
        left.append(meter);row.replaceChildren(left,track);
        for(let at=Math.ceil(offset/step)*step;at<offset+span;at+=step){
            const line=el("span",ruler?clock(at):"",ruler?"mark":"tick");
            line.style.left=pct(at);track.append(line);
        }
        if(truck)tracks.push({truck,blocks,meter});
        for(const b of blocks){
            const from=Math.max(offset,b.start),to=Math.min(offset+span,b.end);
            if(to<=from)continue;
            const x=byKey.get(b.job);
            const label=b.state==="retired"?"DEFUEL · OUT OF SERVICE":x&&["pump","defuel"].includes(b.state)?
                x.flight+" "+x.dest:labels[b.state];
            const block=el("button",label,"block "+b.state+(isLate(b)?" late":"")+(b.cut||b.interrupted?" cut":""));
            block.title=caption(b);block.setAttribute("aria-label",block.title);
            block.style.left=pct(from);block.style.width=100*(to-from)/span+"%";
            const width=(to-from)/span*($("ruler").clientWidth-(narrow?72:128));
            if(width<label.length*7+4){
                const flight=x&&["pump","defuel"].includes(b.state)?x.flight:"";
                block.textContent=flight&&width>=flight.length*7+5?flight:
                    flight&&width>=33?flight.replace(/^UPS/,""):width>=14?labels[b.state][0]:"";
            }
            block.onclick=e=>{
                e.stopPropagation();
                document.querySelector(".fs .chosen")?.classList.remove("chosen");
                block.classList.add("chosen");inspect(b);seek(from);
            };
            block.onpointerenter=e=>{if(e.pointerType==="mouse")inspect(b);};
            block.onfocus=()=>inspect(b);
            track.append(block);
        }
        const cursor=el("div",null,"cursor");cursorNodes.push(cursor);track.append(cursor);
        track.onclick=e=>seek(offset+(e.clientX-track.getBoundingClientRect().left)/track.clientWidth*span);
    }
    lane($("ruler"),data.zone.split("/").pop(),[],null,true);
    for(const actual of [true,false]){
        const host=$(actual?"actual":"sim");host.replaceChildren();
        const blocks=actual?data.actual:active.blocks;
        const trucks=actual?[...new Set([...data.fleet.map(t=>t.id),...blocks.map(b=>b.truck)])].map(id=>({id})):active.trucks;
        for(const t of trucks){
            const row=el("div",null,"lane");host.append(row);
            lane(row,t.id,blocks.filter(b=>b.truck===t.id).sort((a,b)=>a.start-b.start),actual?null:t);
        }
        if(!trucks.length)host.append(el("p","No recorded truck visits."));
    }
    liveAt=-1;paint();
}
function paint(){
    $("time").textContent=clock(pos,true);$("scrub").value=pos;
    for(const line of cursorNodes)line.style.left=pct(pos);
    if(liveAt===Math.floor(pos*60))return;
    liveAt=Math.floor(pos*60);
    const lines=[];let farm=0,queue=0,down=0;
    for(const {truck,blocks,meter} of tracks){
        const b=blocks.find(x=>x.start<=pos&&pos<x.end);
        let gas=b?.before??(pos<truck.start?truck.initial:truck.gas);
        if(b&&numeric(b.after)){
            const start=b.fillStart??b.start,end=b.fillEnd??b.end;
            const fraction=Math.min(1,Math.max(0,(pos-start)/Math.max(EPS,Math.min(end,b.end)-start)));
            gas+=(b.after-b.before)*fraction;
        }
        const state=b?.state|| (pos<truck.start?"inactive":truck.state);
        if(["farmOut","farmBack","fill"].includes(state))farm++;
        if(state==="queue")queue++;
        if(["down","retired","inactive"].includes(state))down++;
        meter.textContent=num(gas)+" gal";
        const status=state==="retired"?"DEFUEL — OUT OF SERVICE":labels[state]||"Not started";
        lines.push(truck.id+" · "+(ramps[b?.from]||b?.from||(pos<truck.start?truck.origin:truck.loc))+" · "+status);
    }
    const pumping=active.blocks.filter(b=>["pump","defuel"].includes(b.state)&&b.start<=pos&&pos<b.end);
    const jobs=active.jobs.filter(j=>j.cancel==null||j.cancel>pos);
    const done=jobs.filter(j=>j.off!=null&&j.off<=pos).length;
    const waiting=jobs.filter(j=>j.ready!=null&&j.ready<=pos&&(j.off==null||j.off>pos)&&!pumping.some(b=>b.job===j.key));
    const late=jobs.filter(j=>j.ready!=null&&j.ready<=pos&&j.etd<pos&&(j.off==null||j.off>pos));
    $("live").replaceChildren(el("strong",waiting.length+" waiting · "+pumping.length+" fueling · "+done+" complete · "+
        farm+" at farm / transit · "+queue+" queued · "+down+" unavailable · "+late.length+" late"),
        el("div",lines.join("   /   ")),
        el("div",[waiting.length?"Waiting · "+waiting.map(j=>j.flight).join(", "):"",
            pumping.length?"Fueling · "+pumping.map(b=>byKey.get(b.job).flight).join(", "):""].filter(Boolean).join("  /  ")));
}
function seek(value){
    if(!active)return;
    pos=Math.min(data.end,Math.max(0,value));
    if(pos<offset||pos>offset+bounds())draw();else paint();
}
function pause(){cancelAnimationFrame(frame);frame=0;$("play").textContent="Play";}
function play(){
    if(frame||document.hidden){pause();return;}
    if(pos>=data.end)seek(0);
    last=performance.now();$("play").textContent="Pause";
    function tick(at){
        if(document.hidden||!active||pos>=data.end){pause();return;}
        if(at-last>=60){seek(pos+(at-last)*parseInt($("speed").value,10)/60000);last=at;}
        frame=requestAnimationFrame(tick);
    }
    frame=requestAnimationFrame(tick);
}
function log(){
    const term=$("search").value.toLowerCase();
    const list=active.history.filter(d=>{
        const x=byKey.get(d.job);
        return [d.truck,x?.flight,x?.tail,x?.dest,d.reason,d.details].join(" ").toLowerCase().includes(term);
    });
    const pages=Math.max(1,Math.ceil(list.length/30));
    logPage=Math.max(0,Math.min(logPage,pages-1));
    $("page").textContent=(logPage+1)+" / "+pages+" · "+list.length+" decisions";
    $("prev").disabled=!logPage;$("next").disabled=logPage===pages-1;
    $("decisions").replaceChildren();
    for(const d of list.slice(logPage*30,logPage*30+30)){
        const button=btn("",()=>{
            $("decisions").querySelector(".current")?.classList.remove("current");
            button.classList.add("current");seek(d.at);
            const b=active.blocks.find(b=>active.history[b.decision]===d&&["pump","defuel","fill"].includes(b.state));
            inspect(b,null,d);$("detail").focus();
        });
        for(const v of [clock(d.at,true),d.truck||"—",byKey.get(d.job)?.flight||"—",d.reason])button.append(el("span",v));
        if(d.details)button.append(el("small",d.details));
        $("decisions").append(button);
    }
}
function display(run){
    pause();active=run;pos=0;zoom=1;logPage=0;
    $("results").hidden=false;$("scrub").max=data.end;
    $("sim-title").textContent="Simulated operations · "+run.count+" trucks";
    $("fleets").hidden=runs.size<2;
    if(runs.size>1)compare();
    $("detail").textContent="Select a block for service times, inventory and dispatch reasoning.";
    summary();draw();log();
}
function runNext(){
    if(!running||document.hidden||inFlight)return;
    if(resume){inFlight=true;worker.postMessage({token});return;}
    if(pending.length){
        inFlight=true;
        worker.postMessage({data:requestSet,c:config,count:pending.shift(),token});
        return;
    }
    running=false;enable();
    const elapsed=performance.now()-started;
    display(runs.get(config.count)||runs.values().next().value);
    $("fleets").open=runs.size>1;
    $("settings").open=$("review").open=false;
    say(runs.size+" scenario(s) · "+num(elapsed,1)+" ms locally · "+num(data.density,2)+" lb/gal · "+clock(0)+" – "+clock(data.end)+" "+data.zone);
}
function generate(compareFleet){
    check();
    if(!data||document.hidden||running)return;
    invalidate();review();connect();
    requestSet={end:data.end,jobs:jobList()};
    byKey=new Map(requestSet.jobs.map(j=>[j.key,j]));
    pending=compareFleet?Array.from({length:config.max-config.min+1},(_,i)=>config.min+i):[config.count];
    running=true;enable();say("Calculating locally…");started=performance.now();runNext();
}
function connect(){
    if(worker)return;
    worker=new Worker($("worker").src);
    worker.onerror=()=>{invalidate();say("Simulation worker failed to load.",true);worker.terminate();worker=null;};
    worker.onmessage=({data:message})=>{
        if(message.token!==token)return;
        inFlight=false;resume=message.more;
        if(resume){runNext();return;}
        if(message.error){invalidate();say(message.error,true);return;}
        const r=message.result;
        r.stats=metrics(r);runs.set(r.count,r);runNext();
    };
}
const cache=new Map(),changes=new Map();
async function load(){
    const id=$("sort").value;
    if(!id)return say("Select a completed Sort.",true);
    $("read").disabled=true;$("sort").disabled=true;invalidate();
    try{
        connect();
        if(!cache.has(id)){
            say("Reading historical evidence…");
            const response=await fetch(location.pathname+"?sort="+encodeURIComponent(id),{cache:"no-store"});
            if(!response.ok)throw Error("Unable to read this completed Sort. Check access and physical hours.");
            const payload=await response.json();
            if(String(payload.id)!==id)throw Error("Historical selection changed.");
            if(cache.size>=5)cache.delete(cache.keys().next().value);
            cache.set(id,payload);
        }
        data=cache.get(id);initTime();
        if(!changes.has(id))changes.set(id,new Map());
        overrides=changes.get(id);
        if(!$("profile").value)config.rates={...data.rates};
        $("info").textContent=clock(0)+" – "+clock(data.end)+" · "+data.zone;
        settings();review();$("review").open=true;
        say(data.jobs.length?data.label+" · review the evidence or generate now.":"No departure requests found.");
    }catch(err){say(err.message,true);}
    finally{$("read").disabled=$("sort").disabled=false;enable();}
}
$("sort").onchange=()=>{invalidate();$("review").hidden=true;data=null;say("Load the selected Sort to review evidence.");};
$("read").onclick=load;
$("config").onclick=()=>{$("settings").open=!$("settings").open;};
$("count").onchange=()=>{
    if(!$("count").checkValidity()||!$("count").value){$("count").value=config.count;return;}
    config.count=$("count").valueAsNumber;invalidate();settings();
};
$("profile").onchange=restore;
for(const action of ["save","copy","rename","delete"])$(action).onclick=()=>safe(()=>profileAction(action));
$("defaults").onclick=()=>{profilesList();restore();say("Factory settings restored.");};
$("reset").onclick=()=>{overrides.clear();profilesList();restore();say("Settings and current Sort overrides reset.");};
$("go").onclick=()=>safe(()=>generate(false));$("compare").onclick=()=>safe(()=>generate(true));
$("play").onclick=play;
$("restart").onclick=()=>{pause();seek(0);};
$("scrub").oninput=()=>seek($("scrub").valueAsNumber);
for(const [id,n] of [["more",2],["less",.5],["fit",0]])$(id).onclick=()=>{zoom=Math.min(16,Math.max(1,zoom*n));draw();};
$("search").oninput=()=>{logPage=0;log();};
$("prev").onclick=()=>{logPage--;log();};$("next").onclick=()=>{logPage++;log();};
for(const [k,v] of Object.entries(labels))$("key").append(el("span",v,k));
document.addEventListener("visibilitychange",()=>{
    if(document.hidden)pause();
    else if(running)runNext();
});
window.addEventListener("pagehide",()=>{pause();worker?.terminate();worker=null;running=false;});
window.addEventListener("pageshow",e=>{if(e.persisted&&data)enable();});
try{profiles=JSON.parse(localStorage.getItem(scope)||"{}")||{};}
catch{say("Local storage unavailable. Profiles are temporary.",true);}
profilesList();config=factory();settings();
})();
