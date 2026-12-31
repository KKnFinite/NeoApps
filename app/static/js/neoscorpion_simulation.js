/* Deterministic event clock. All times are elapsed minutes from physical Sort opening.
 * The future input tape is private to the clock. Scheduling only sees released facts. */
"use strict";
const EPS=1e-7;
const DEFAULT_TRUCK_GPM=300;
const locations=["Remote","A","B","C","D","E"];
const defaults={
    count:6, min:3, max:8, reserve:500, threshold:5000, manual:false, trucks:[],
    start:0, delay:5, setup:5, wrap:3, same:2, adjacent:4, extra:2,
    remote:[0,1,3,5,7,9], islands:3, mode:"fixed", fixed:40,
    out:5, connect:3, farm:300, disconnect:2, back:5,
    strategy:"unused", defuel:0, unused:null, replacement:null
};
function travel(c,a,b){
    const i=locations.indexOf(a), k=locations.indexOf(b);
    if(i<0||k<0)throw Error("Unknown ramp");
    if(!i||!k)return c.remote[i+k];
    return i===k?c.same:c.adjacent+(Math.abs(i-k)-1)*c.extra;
}
function trip(c,t){
    const fill=(t.cap-t.gas)/c.farm;
    const island=c.mode==="fixed"?c.fixed-c.out-c.back:c.connect+fill+c.disconnect;
    if(!(island>0))throw Error("Roundtrip must exceed outbound plus return travel.");
    return {island,total:island+c.out+c.back};
}
const numeric=x=>typeof x==="number"&&Number.isFinite(x);
function missing(j,c){
    const out=[];
    if(j.conflict)out.push("Transfer conflicts with estimate");
    if(!j.tail)out.push("tail");
    if(!numeric(j.arrival))out.push("Block-In");
    if(!numeric(j.load))out.push("load receipt");
    if(!numeric(j.qty))out.push("quantity time");
    if(!numeric(j.gal)||j.gal<0)out.push("gallons");
    if(!numeric(j.etd))out.push("departure");
    if(!locations.includes(j.ramp))out.push("ramp");
    if(j.kind==="defuel"&&!(j.duration>0||c.defuel>0))out.push("defuel duration or rate");
    return out;
}
function* transitions(data,c,count=c.count){
    const end=data.end, tape=[], jobs=[], trucks=[], blocks=[], history=[], islands=new Set();
    let now=0, seq=0, loops=0, cursor=0, replaced=false;
    const event=(time,run)=>{ if(numeric(time))tape.push({time:Math.max(0,time),run,seq:seq++}); };
    const note=(reason,j=null,t=null,details="")=>{
        if(history.length>=20000)throw Error("Decision limit exceeded. Check settings.");
        history.push({at:now,reason,job:j?.key,truck:t?.id,details});
        return history.length-1;
    };
    const fmt=x=>Math.round(x*10)/10;
    const addTruck=(spec,index,role="fleet")=>{
        const cap=spec?.cap??9900, id=spec?.id||"T"+(index+1);
        const gas=role==="fleet"&&!c.manual?cap:spec?.gas??cap;
        if(!(cap>c.reserve&&gas>=0&&gas<=cap)||trucks.some(t=>t.id===id))throw Error("Check capacity, starting fuel and unique ID for "+id);
        const gpm=spec?.gpm??DEFAULT_TRUCK_GPM;
        if(!numeric(gpm)||gpm<1||gpm>10000)throw Error("Check pump GPM for "+id);
        const t={id,cap,gas,gpm,initial:gas,role,origin:spec?.loc||"Remote",loc:spec?.loc||"Remote",state:"inactive",at:now,
            start:Math.max(now,c.start,spec?.start??0),next:Infinity,stops:spec?.stops||[],used:0};
        trucks.push(t);
        return t;
    };
    for(let i=0;i<count;i++)addTruck(c.trucks[i],i);
    if(c.unused&&c.strategy==="unused")addTruck(c.unused,0,"unused");
    // Do not reveal revised quantities, arrival times, or cancellations to planning.
    const measured=new Map();
    for(const input of data.jobs){
        const {key,flight,tail,type,ramp,park,kind,dest,mid,cycle}=input;
        const j={key,flight,tail,type,ramp,park,kind,dest,mid,cycle,done:0,off:null,on:null,
            reason:"Waiting for evidence",segments:[],source:input.source,manual:input.manual,conflict:input.conflict};
        jobs.push(j);
        if(kind==="defuel"&&input.duration>0)measured.set(key,input.duration);
        const facts=(at,values)=>event(at,()=>Object.assign(j,values));
        facts(input.created??0,{visible:true,etd:input.etd});
        facts(input.linked??input.created??0,{linked:true});
        facts(input.parkAt??0,{placed:true});
        facts(input.open??input.created??0,{opened:true});
        facts(input.load,{load:input.load});
        facts(input.qty,{qty:input.qty,gal:input.gal});
        facts(input.arrival,{arrival:input.arrival});
        facts(input.etaAt??input.created??0,{eta:input.eta});
        for(const change of input.edits||[])event(change.at,()=>{
            if("etd" in change)j.etd=change.etd;
            if("eta" in change)j.eta=change.eta;
            if("gal" in change){
                j.gal=change.gal; j.qty=change.at;
                if(change.load!=null)j.load=change.load;
                if(j.gal==null||j.done+EPS<j.gal){if(j.off!=null)j.ready=null;j.off=null;j.deadline=null;}
                // A revised target replaces the whole cycle, never the fuel already delivered.
                let need=remaining(j);
                for(const t of crew(j)){
                    t.amount=Math.min(t.amount,need);
                    need-=t.amount;
                    if(!t.amount)release(t,"Revised requirement",true);
                    else if(pumping(t))t.next=now+t.amount/t.rate;
                }
            }
            note(change.source||"Revised evidence",j,null,JSON.stringify(change));
        });
        event(input.cancel,()=>{
            j.cancelled=true; j.cancel=now;
            for(const t of crew(j))release(t,"Cancelled",true);
            note("Cancellation received",j);
        });
    }
    tape.sort((a,b)=>a.time-b.time||a.seq-b.seq);
    const crew=j=>trucks.filter(t=>t.job===j);
    const remaining=j=>Math.max(0,(j.gal??0)-j.done);
    const available=t=>t.state==="idle";
    const fueling=t=>t.role!=="unused"&&available(t);
    const pumping=t=>["pump","defuel"].includes(t.state);
    const deliver=t=>Math.max(0,t.gas-c.reserve);
    const priority=(a,b)=>a.margin-b.margin||a.drive-b.drive||a.j.key.localeCompare(b.j.key);
    const earlier=j=>jobs.some(k=>j.mid===k.mid&&k.cycle<j.cycle&&k.visible&&!k.cancelled&&k.off==null);
    const waiting=j=>j.visible&&j.linked&&j.placed&&j.opened&&!j.cancelled&&j.off==null&&
        numeric(j.load)&&numeric(j.qty)&&numeric(j.gal)&&j.gal>=0&&numeric(j.etd)&&j.tail&&
        locations.includes(j.ramp)&&!earlier(j)&&!crew(j).length;
    const eligible=j=>waiting(j)&&!trucks.some(t=>t.job?.tail===j.tail)&&numeric(j.arrival)&&now+EPS>=j.arrival+c.delay;
    const minutes=(j,t,g)=>j.kind==="defuel"?(c.defuel?g/c.defuel:0):g/t.gpm;
    const choices=(j,pool)=>pool.map(t=>({t,drive:travel(c,t.loc,j.ramp)}))
        .sort((a,b)=>a.drive-b.drive||a.t.gas-b.t.gas||a.t.id.localeCompare(b.t.id));
    function close(t,interrupted=false){
        if(t.block&&now>t.at+EPS){
            Object.assign(t.block,{end:now,after:t.gas,interrupted,location:t.loc});
            if(pumping(t)){
                t.block.gal=Math.abs(t.gas-t.block.before);
                if(!t.block.cut)t.block.off=now;
            }
            blocks.push(t.block);
        }
        t.block=null;
    }
    function begin(t,state,duration,decision=t.decision){
        close(t);
        t.state=state;t.at=now;t.next=now+duration;t.decision=decision;
        t.block={truck:t.id,state,start:now,before:t.gas,from:t.loc,job:t.job?.key??t.segment?.job,decision,
            segment:t.segment, island:t.island};
    }
    function idle(t){
        if(t.segment)t.segment.available=now;
        t.refillFor=null; t.segment=null;t.job=null;t.idleReason=null;t.decision=null;
        begin(t,"idle",Infinity);
    }
    function retire(t){
        const d=note("Defuel — out of service",null,t);
        begin(t,"retired",Infinity,d);
        if(c.replacement&&!replaced&&now<end){
            replaced=true;
            const r=addTruck({...c.replacement,start:(t.segment?.off??now)+c.replacement.delay},0,"replacement");
            note("Replacement authorized",null,r,"Available at minute "+fmt(r.start));
        }
    }
    function release(t,why,wrap=false){
        const j=t.job;
        if(!j)return;
        const wasPumping=pumping(t);
        if(wasPumping){
            t.segment.off=now;
            t.segment.delivered=Math.abs(t.gas-t.block.before);
        }
        close(t,true);
        t.segment.interrupted=why;
        t.job=null;
        if(j.kind==="defuel"&&t.contaminated)retire(t);
        else if(wrap&&wasPumping)begin(t,"wrap",c.wrap);
        else idle(t);
    }
    function finish(t){
        const j=t.job;
        switch(t.state){
        case "travel":
            t.loc=j.ramp;
            if(t.second&&crew(j).some(x=>x!==t))begin(t,"wait",Infinity);
            else begin(t,"setup",c.setup);
            break;
        case "setup":{
            const def=j.kind==="defuel";
            // Only the in-service clock uses historical duration, never priority or retention.
            t.rate=def?(measured.has(j.key)?j.gal/measured.get(j.key):c.defuel):t.gpm;
            t.segment.on=now; j.on??=now;
            begin(t,def?"defuel":"pump",t.amount/t.rate);
            break;
        }
        case "pump":case "defuel":
            t.segment.off=now;t.segment.delivered=Math.abs(t.gas-t.block.before);
            t.job=null;
            if(remaining(j)<EPS){
                j.off=now; j.deadline=j.etd;
                note("Fueling OFF",j,t,fmt(j.done)+" gal · "+fmt(j.etd-now)+" min margin");
            }
            begin(t,"wrap",c.wrap);
            break;
        case "wrap":
            if(t.contaminated)retire(t); else idle(t);
            break;
        case "farmOut":
            t.loc="Farm";begin(t,"queue",Infinity);break;
        case "fill":
            t.gas=t.cap;
            islands.delete(t);t.island=null;
            begin(t,"farmBack",c.back);break;
        case "farmBack":
            t.loc="Remote";note("Returned full",null,t,fmt(t.gas)+" gal");idle(t);break;
        case "down":
            note("Downtime ended",null,t);
            if(t.contaminated)retire(t);
            else if(t.loc==="Farm")begin(t,t.gas<t.cap-EPS?"queue":"farmBack",t.gas<t.cap-EPS?Infinity:c.back);
            else idle(t);
            break;
        }
    }
    function settle(){
        for(const t of trucks){
            if(t.next<=now+EPS)finish(t);
            if(t.state==="inactive"&&t.start<=now+EPS)idle(t);
            if(t.state==="retired"||t.state==="inactive")continue;
            const stop=t.stops.find(([a,b])=>a<=now+EPS&&now<b-EPS);
            if(stop&&t.state!=="down"){
                const j=t.job;
                const d=note("Downtime · "+t.state,j,t,j?fmt(j.done)+" gal transferred · "+fmt(remaining(j))+" gal remain":"Activity suspended");
                if(j)release(t,"Breakdown");
                else close(t,true);
                islands.delete(t);t.island=null;
                if(t.state!=="retired"){
                    t.segment=null;begin(t,"down",stop[1]-now,d);
                }
            }
        }
        for(const t of trucks){
            if(t.state==="wait"&&crew(t.job).length===1)begin(t,"setup",c.setup);
        }
        for(const t of trucks.filter(t=>t.state==="queue").sort((a,b)=>a.at-b.at||a.id.localeCompare(b.id))){
            if(islands.size>=c.islands)break;
            t.island=1;
            while([...islands].some(x=>x.island===t.island))t.island++;
            islands.add(t);
            const d=note("Island "+t.island+" · replenish",null,t,
                fmt(t.cap-t.gas)+" gal · queue "+fmt(now-t.at)+" min");
            begin(t,"fill",trip(c,t).island,d);
        }
    }
    const atFarm=t=>["farmOut","queue","fill","farmBack"].includes(t.state);
    function queueDelay(candidate){
        const lanes=Array(c.islands).fill(now);
        for(const t of islands)lanes[t.island-1]=t.next;
        for(const t of trucks.filter(t=>["farmOut","queue"].includes(t.state))
            .sort((a,b)=>a.at-b.at||a.id.localeCompare(b.id))){
            const i=lanes.indexOf(Math.min(...lanes));
            if(t===candidate)return Math.max(0,lanes[i]-(t.state==="queue"?now:t.next));
            lanes[i]=Math.max(lanes[i],t.state==="queue"?now:t.next)+trip(c,t).island;
        }
        return Math.max(0,Math.min(...lanes)-now-c.out);
    }
    function send(t,j,necessary){
        const delay=queueDelay(t), info=trip(c,t);
        const d=note((necessary?"Required refill":"Proactive refill")+(delay>EPS?" · queue":""),
            j,t,fmt(t.gas)+" → "+t.cap+" gal · "+fmt(info.total)+" min + "+fmt(delay)+
            " queue · "+(necessary?"no sufficient single available":"below "+c.threshold+" gal, no uncovered fit"));
        t.refillFor=j?.key;
        begin(t,"farmOut",c.out,d);
    }
    function returningAt(t){
        if(t.state==="farmBack")return t.next;
        if(t.state==="fill")return t.next+c.back;
        return (t.state==="queue"?now:t.next)+queueDelay(t)+trip(c,t).island+c.back;
    }
    function pick(j,pool,returns){
        const g=remaining(j);
        if(j.kind==="defuel"){
            if(!measured.has(j.key)&&!(c.defuel>0))return {reason:"Missing defuel duration / rate"};
            const possible=pool.filter(t=>t.cap-t.gas+EPS>=g).sort((a,b)=>
                Number(b.role==="unused")-Number(a.role==="unused")||a.gas-b.gas||a.id.localeCompare(b.id));
            if(!possible.length)return {reason:"No truck with receiving capacity"};
            const t=possible[0];
            return {pair:[t],drive:travel(c,t.loc,j.ramp),reason:t.role==="unused"?"Unused defuel truck":"Lowest inventory with space"};
        }
        const candidates=choices(j,pool.filter(fueling));
        const singles=candidates.filter(x=>deliver(x.t)+EPS>=g);
        const single=singles.find(x=>now+x.drive+c.setup+g/x.t.gpm<=j.etd)||singles[0];
        if(single)return {pair:[single.t],drive:single.drive,reason:"Single · nearest, then best fit"};
        const home=travel(c,"Remote",j.ramp);
        const latest=t=>j.etd-home-c.setup-g/t.gpm;
        const returning=returns.find(t=>t.cap-c.reserve>=g&&(!t.refillFor||t.refillFor===j.key)&&returningAt(t)<=latest(t));
        if(returning){
            returns.splice(returns.indexOf(returning),1);
            return {reason:"Single truck returning before deadline"};
        }
        if(trucks.some(t=>t.state==="wrap"&&!t.contaminated&&deliver(t)>=g&&
            t.next+travel(c,t.loc,j.ramp)+c.setup+g/t.gpm<=j.etd))
            return {reason:"Waiting for sufficient truck in wrap-up"};
        const refills=candidates.map(x=>x.t).filter(t=>t.cap>t.gas+EPS)
            .sort((a,b)=>trip(c,a).total-trip(c,b).total||a.cap-b.cap||a.id.localeCompare(b.id));
        const sufficient=refills.filter(t=>t.cap-c.reserve>=g);
        const refill=sufficient.find(t=>now+trip(c,t).total+queueDelay(t)<=latest(t));
        if(refill)return {refill,drive:home,reason:"Single after refill"};
        let best;
        for(const a of candidates)for(const b of candidates){
            if(a===b||deliver(a.t)+deliver(b.t)+EPS<g)continue;
            const over=deliver(a.t)+deliver(b.t)-g;
            const duration=Math.max(a.drive+c.setup+deliver(a.t)/a.t.gpm,b.drive)+c.setup+(g-deliver(a.t))/b.t.gpm;
            if(!best||duration<best.duration-EPS||(Math.abs(duration-best.duration)<EPS&&over<best.over))
                best={pair:[a.t,b.t],duration,drive:a.drive,over,reason:"Sequential split · no timely single"};
        }
        if(best)return best;
        const pending=trucks.filter(t=>atFarm(t)&&t.refillFor===j.key);
        if(pending.some(t=>t.cap-c.reserve>=g)||pending.length>=2)return {reason:"Replenishment underway"};
        const potential=trucks.filter(t=>t.role!=="unused"&&!t.contaminated&&t.state!=="inactive")
            .map(t=>t.cap-c.reserve).sort((a,b)=>b-a);
        if(g>(potential[0]||0)+(potential[1]||0)+EPS)return {reason:"Exceeds available two-truck capacity"};
        // For heavy demand replenish only the uncovered part of the pair.
        const extra=refills.find(t=>Math.max(0,...pending.map(x=>x.cap-c.reserve),
            ...candidates.filter(x=>x.t!==t).map(x=>deliver(x.t)))+t.cap-c.reserve>=g);
        const need=sufficient[0]||extra||(!pending.length&&refills.sort((a,b)=>b.cap-a.cap)[0]);
        return need?{refill:need,drive:home,reason:"Necessary replenishment"}:{reason:"Awaiting available inventory"};
    }
    function dispatch(){
        for(const j of jobs.filter(eligible)){
            j.ready??=now;
            if(remaining(j)<EPS){
                j.off=now;j.deadline=j.etd;note("No transfer needed",j);
            }
        }
        let attempts=0;
        while(++attempts<=trucks.length+1){
            const pool=trucks.filter(available);
            if(!pool.length){
                for(const j of jobs.filter(eligible))j.reason="No available truck";
                break;
            }
            const ranked=[];
            const returns=trucks.filter(atFarm).sort((a,b)=>returningAt(a)-returningAt(b));
            for(const j of jobs.filter(eligible).sort((a,b)=>a.etd-b.etd)){
                const plan=pick(j,pool,returns);
                j.reason=plan.reason;
                if(!plan.pair&&!plan.refill)continue;
                const margin=j.etd-now-(plan.duration??(plan.drive+c.setup+minutes(j,plan.refill||plan.pair[0],remaining(j))));
                ranked.push({...plan,j,margin});
            }
            ranked.sort(priority);
            // Avoid a farm queue when the candidate can cover an immediate job.
            if(ranked[0]?.refill&&queueDelay(ranked[0].refill)>EPS){
                const alternative=ranked.findIndex(p=>p.pair?.includes(ranked[0].refill));
                if(alternative>0)ranked.unshift(...ranked.splice(alternative,1));
            }
            if(!ranked.length)break;
            const {j,pair,refill,reason,margin}=ranked[0];
            if(refill){
                j.reason="Replenishment underway";
                send(refill,j,true);
                continue;
            }
            let need=remaining(j);
            const other=ranked.slice(1).map(x=>x.j.flight+" "+fmt(x.margin)+"m").join(", ");
            const alternatives=choices(j,pool.filter(t=>j.kind==="defuel"?t.cap-t.gas>=need:fueling(t)))
                .map(x=>x.t.id+" "+fmt(x.t.gas)+" gal / "+fmt(x.drive)+"m").join(", ");
            for(const [i,t] of pair.entries()){
                const drive=travel(c,t.loc,j.ramp);
                const g=j.kind==="defuel"?need:Math.min(need,deliver(t));
                const d=note(reason,j,t,fmt(g)+" gal · "+fmt(margin)+" min margin · reserve "+c.reserve+
                    " · trucks "+alternatives+" · other feasible "+(other||"none")+
                    (j.kind==="defuel"?(measured.has(j.key)?" · measured duration at ON":" · manual defuel rate")+
                        (!c.defuel?" · priority excludes unknown duration":""):"")+
                    (j.manual?" · manual inputs":""));
                t.job=j;t.amount=g;t.second=i>0;
                t.segment={job:j.key,dispatch:now,travel:drive,setup:c.setup,gal:g,margin,deadline:j.etd,
                    before:t.gas,truck:t.id,decision:d,eligible:j.ready,load:j.load};
                j.segments.push(t.segment);
                begin(t,"travel",drive,d);
                need-=g;
            }
        }
        // Match each known future requirement only once. Do not read the future tape.
        const idleFleet=trucks.filter(fueling);
        const holds=new Map();
        const demand=jobs.filter(j=>waiting(j)&&j.kind!=="defuel"&&remaining(j)>EPS);
        let discretionary=demand.length-trucks.filter(atFarm).length;
        for(const j of demand.sort((a,b)=>a.etd-b.etd||a.key.localeCompare(b.key))){
            if(trucks.some(t=>t.refillFor===j.key&&["farmOut","queue","fill","farmBack"].includes(t.state)))continue;
            const candidates=idleFleet.filter(t=>!holds.has(t)&&deliver(t)>0).sort((a,b)=>a.gas-b.gas||a.id.localeCompare(b.id));
            const single=candidates.find(t=>deliver(t)>=remaining(j));
            const cover=single?[single]:candidates.slice().reverse().slice(0,2);
            if(cover.reduce((s,t)=>s+deliver(t),0)+EPS<remaining(j))continue;
            for(const t of cover)holds.set(t,j);
        }
        for(const t of idleFleet.sort((a,b)=>a.gas-b.gas||a.id.localeCompare(b.id))){
            const h=holds.get(t), info=trip(c,t);
            const congested=islands.size>=c.islands||queueDelay(t)>EPS;
            const horizon=info.total*(congested?2:1);
            const protect=h&&(numeric(h.arrival)||!numeric(h.eta)||h.eta<=now+horizon);
            const work=jobs.some(j=>waiting(j)&&j.kind!=="defuel"&&j.gal>j.done+EPS);
            if(discretionary>0&&work&&!protect&&t.gas<c.threshold&&t.gas<t.cap-EPS&&now+info.total+queueDelay(t)<end){
                send(t,null,false);discretionary--;
            }else{
                const msg=protect?"Retain for "+h.flight:!work?"No uncovered known demand":
                    t.gas>=c.threshold?"Above refill threshold":discretionary<=0?"Refills already cover known demand":"No useful refill before cutoff";
                if(t.idleReason!==msg){
                    t.idleReason=msg;
                    const d=note(msg,protect?h:null,t,fmt(t.gas)+" gal · look-ahead "+fmt(horizon)+" min");
                    begin(t,"idle",Infinity,d);
                }
            }
        }
    }
    while(now<end-EPS){
        if(loops&&loops%32===0)yield;
        if(++loops>30000)throw Error("Too many transitions. Check timing inputs.");
        while(cursor<tape.length&&tape[cursor].time<=now+EPS)tape[cursor++].run();
        settle();
        if(trucks.some(t=>t.next<=now+EPS))continue;
        dispatch();
        let next=Math.min(end,tape[cursor]?.time??Infinity);
        for(const j of jobs)if(numeric(j.arrival)&&j.arrival+c.delay>now+EPS)next=Math.min(next,j.arrival+c.delay);
        for(const t of trucks){
            if(t.start>now+EPS)next=Math.min(next,t.start);
            next=Math.min(next,t.next);
            for(const [a] of t.stops)if(a>now+EPS)next=Math.min(next,a);
        }
        if(next<=now+EPS)continue;
        for(const t of trucks){
            if(pumping(t)){
                const g=Math.min(t.amount,(next-now)*t.rate);
                t.gas+=t.state==="defuel"?g:-g;
                t.job.done+=g;t.amount-=g;
                if(t.state==="defuel"&&g>0)t.contaminated=true;
            }else if(t.state==="fill"){
                const fixed=c.mode==="fixed";
                const span=fixed?t.next-t.at:t.next-t.at-c.connect-c.disconnect;
                const fraction=Math.min(1,Math.max(0,(next-t.at-(fixed?0:c.connect))/span));
                t.block.fillStart=t.at+(fixed?0:c.connect);t.block.fillEnd=t.block.fillStart+span;
                t.gas=t.block.before+fraction*(t.cap-t.block.before);
            }
            if(t.gas< -EPS||t.gas>t.cap+EPS)throw Error("Inventory invariant violated");
        }
        now=next;
    }
    now=end;
    for(const t of trucks){
        if(t.next<=end+EPS&&t.state!=="setup")finish(t);
        if(["farmOut","queue","fill","farmBack"].includes(t.state))note("Incomplete top-off at cutoff",null,t);
        if(pumping(t))t.segment.delivered=Math.abs(t.gas-t.block.before);
        if(t.block)t.block.cut=t.next>end+EPS&&(Number.isFinite(t.next)||["wait","queue"].includes(t.state));
        close(t);
    }
    for(const j of jobs){
        j.remaining=j.gal==null?null:remaining(j);
        if(j.off==null&&!j.cancelled){
            const gaps=missing({...j,duration:measured.get(j.key)},c);
            j.reason=gaps.length?"Missing or not yet available · "+gaps.join(", "):
                crew(j).length?"Interrupted by Sort close":earlier(j)?"Prior cycle unfinished":
                j.ready==null?"Eligibility after cutoff":j.reason;
            note("Unfinished",j,null,j.reason);
        }
    }
    return {jobs,blocks,history,count,trucks:trucks.map(({id,cap,gas,gpm,initial,loc,origin,start,role,state})=>({id,cap,gas,gpm,initial,loc,origin,start,role,state}))};
}
if(typeof module!=="undefined"){
    const simulate=(...args)=>{
        const run=transitions(...args);
        let step;
        do{step=run.next();}while(!step.done);
        return step.value;
    };
    module.exports={simulate,defaults,travel,trip,missing};
}else if(typeof document==="undefined"){
    // Each slice needs permission from the visible document to continue.
    let run;
    self.onmessage=({data:{data,c,count,token}})=>{
        try{
            if(data)run=transitions(data,c,count);
            const step=run.next();
            self.postMessage({token,more:!step.done,result:step.value});
        }catch(e){self.postMessage({token,error:e.message});}
    };
}
