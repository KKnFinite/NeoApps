/* Immutable request snapshot. All comparisons, including drilldowns, are local. */
(() => {
  'use strict';
  const present = (v, t) => v != null && v <= t;
  const minute = (a, b) => a != null && b != null && b >= a ? (b-a)/60 : null;
  const mean = values => values.length ? values.reduce((a,b) => a+b, 0)/values.length : null;
  const number = n => n == null ? '—' : n.toLocaleString('en-US', {maximumFractionDigits:1});
  const metrics = ['total','arrived','loads','pounds','entered','both','red','yellow','neither',
                   'ready','unknown','truck','on','done','partial'];
  const empty = () => Object.fromEntries(metrics.map(k => [k,0]));
  const timing = {
    arrivalLoad:'Arrival → load', loadArrival:'Load → arrival', bothOn:'Both → ON',
    loadTruck:'Load → truck', truckOn:'Truck → ON', duration:'ON → OFF',
    waitingLoad:'Waiting on load', waitingArrival:'Waiting on aircraft', waitingOn:'Waiting on start'
  };

  function at(m, t) {
    if (m.created != null && t < m.created) return null;
    const linked = !!m.tail && (m.linked == null || m.linked <= t);
    const arrival = linked && present(m.arrival,t) ? m.arrival : null;
    const known = linked && (m.arrival != null || m.pending);
    const truck = present(m.truck,t) ? m.truck : null;
    let first = null, load = null, pounds = null;
    for (const [when, value] of m.loads) {
      if (when > t) break;
      pounds = value;
      load = value == null ? null : (load ?? when);
      if (load != null) first ??= load;
    }
    const visits = linked ? m.visits.filter(([start]) => present(start,t)) : [];
    const on = visits.length ? Math.min(...visits.map(v => v[0])) : null;
    const done = (!m.tail || linked) && m.completions.some(([a,b]) => present(a,t) && !present(b,t));
    const unknown = !known || (load == null && (m.undated || (m.revised && first == null)));
    const group = unknown ? 'unknown' : arrival != null ? (load != null ? 'both' : 'red')
                                                         : (load != null ? 'yellow' : 'neither');
    const ready = group === 'both' && on == null && !done;
    const available = group === 'both' ? Math.max(arrival,load) : null;
    const wait = group === 'red' ? minute(Math.max(arrival, m.linked ?? arrival,
      m.loads.filter(([when])=>when<=t).at(-1)?.[0] ?? arrival),t) : group === 'yellow' ? minute(load,t)
               : ready ? minute(available,t) : null;
    const counts = {total:1, arrived:+(arrival != null), loads:+(first != null), pounds:pounds ?? 0,
      entered:+(pounds != null), [group]:1, ready:+ready, truck:+(truck != null),
      on:+(on != null), done:+done, partial:+(first != null && !m.initial)};
    return {m, linked, arrival, first, load, pounds, truck, on, visits, done, group, available, wait, counts};
  }

  function snapshot(sort, t) {
    const counts = empty(), rows = [], times = Object.fromEntries(Object.keys(timing).map(k => [k,[]]));
    const add = (k,n) => { if (n != null) times[k].push(n); };
    for (const m of sort.missions) {
      const row = at(m,t);
      if (!row) continue;
      rows.push(row);
      for (const [k,n] of Object.entries(row.counts)) counts[k] += n;
      const {arrival,load,truck,on,available,wait,group} = row;
      if (m.initial && load != null && load === row.first) {
        if (arrival != null && load != null) {
          if (arrival < load) add('arrivalLoad', minute(arrival,load));
          if (arrival > load) add('loadArrival', minute(load,arrival));
        }
        add('bothOn',minute(available,on));
        if (m.truckVerified) add('loadTruck',minute(load,truck));
      }
      if (m.truckVerified && (m.linked == null || truck >= m.linked)) add('truckOn',minute(truck,on));
      for (const [start,end] of row.visits) if (present(end,t)) add('duration',minute(start,end));
      if (group === 'red') add('waitingLoad',wait);
      if (group === 'yellow' && m.initial) add('waitingArrival',wait);
      if (row.counts.ready && m.initial) add('waitingOn',wait);
    }
    return {sort, t, counts, times, rows};
  }

  // One sweep of event deltas. No mission × minute grid, interpolation or future values.
  function series(sort) {
    const changes = new Map();
    for (const m of sort.missions) {
      const points = [m.created, m.linked, m.arrival, m.truck, ...m.loads.map(v=>v[0]),
        ...m.visits.map(v=>v[0]), ...m.completions.flat(), -864000];
      let before = {};
      for (const time of [...new Set(points)].filter(v=>v != null).sort((a,b)=>a-b)) {
        const after = at(m,time)?.counts || {};
        const change = changes.get(time) || empty();
        for (const k of metrics) change[k] += (after[k] || 0) - (before[k] || 0);
        changes.set(time,change);
        before = after;
      }
    }
    const counts = empty();
    return [...changes].sort(([a],[b])=>a-b).map(([time,change]) => {
      for (const k of metrics) counts[k] += change[k];
      return {time, ...counts};
    });
  }

  // Store UTC elapsed seconds for durations. Align graphs by gateway wall time.
  function clock(sort, zone) {
    const start = Date.parse(sort.anchor);
    const formatter = new Intl.DateTimeFormat('en-GB',{timeZone:zone,hourCycle:'h23',
      hour:'2-digit',minute:'2-digit',second:'2-digit'});
    const label = t => formatter.format(start+t*1000);
    const offset = t => {
      const [h,m,s] = label(t).split(':').map(Number);
      return ((h*3600+m*60+s-t+432000+43200)%86400)-43200;
    };
    let lo=0, hi=172800;
    const shift=offset(hi);
    if (shift) while (hi-lo>1) {
      const mid=Math.floor((lo+hi)/2);
      if (offset(mid)) hi=mid; else lo=mid;
    }
    const local = t => t + (t>=hi ? shift : 0);
    const utc = t => t>=hi+shift ? t-shift : t>=hi ? hi-1 : t;
    const stamp = t => {
      if (t == null) return '—';
      const d = Math.floor((t+offset(t))/86400);
      return label(t).slice(0,5)+(d ? (d>0 ? '+' : '')+d : '');
    };
    return {local,utc,stamp,fold:shift<0 ? [hi+shift,hi] : null};
  }

  if (typeof module !== 'undefined') module.exports = {at, snapshot, series, clock};
  if (typeof document === 'undefined') return;
  const root = document.querySelector('#fuel-analysis');
  if (!root) return;
  const $ = id => root.querySelector('#fa-'+id);
  const list = sel => Array.from(root.querySelectorAll(sel));
  const options = list('#fa-options input');
  const plots = list('[data-chart]');
  const palette = ['#ffd21a','#58cef9','#cf9bff','#5ee3ad','#ff9385','#91a5ff','#ef9ed0'];
  const colors = new Map();
  let sorts=[], shown=[], position, lower, upper, locked=false, detail=null, frame;
  const hour = 3600;
  const stamp = t => new Date(t*1000).toISOString().slice(11,19)+(t>=86400?' +1':'');
  const node = (tag,value,cls) => {
    const el=document.createElement(tag);
    if (value != null) el.textContent=value;
    if (cls) el.className=cls;
    return el;
  };
  const sortName = sort => {
    const label=node('strong',sort.label);
    label.style.color=sort.color;
    return label;
  };
  function selection() {
    const selected=options.filter(o=>o.checked);
    $('selected').textContent=selected.length===1 ? selected[0].parentElement.textContent :
      selected.length+' selected · choose up to 30 Sorts';
    $('go').disabled=!selected.length || selected.length>30;
    return selected;
  }
  $('options').onchange=selection;
  $('search').oninput=()=>{
    const term=$('search').value.trim().toLowerCase();
    for (const o of options) o.parentElement.hidden=!o.parentElement.textContent.toLowerCase().includes(term);
  };
  function choose(n) {
    const first=selection()[0] || options[0];
    const chosen=(n==='weekday' ? options.filter(o=>o.dataset.day===first.dataset.day) : options)
      .slice(0,n==='weekday'?30:Number(n));
    for (const o of options) o.checked=chosen.includes(o);
    $('search').value=''; $('search').oninput(); selection();
  }
  list('[data-quick]').forEach(b=>b.onclick=()=>choose(b.dataset.quick));
  $('clear').onclick=()=>choose(0);
  selection();
  let busy=false;
  async function generate(ids) {
    if (busy || !ids.length) return;
    busy=true;
    $('message').textContent='Retrieving selected Sorts…';
    $('go').disabled=$('refresh').disabled=true;
    try {
      const url=new URL(root.dataset.source,location.origin);
      ids.forEach(id=>url.searchParams.append('sort',id));
      const response=await fetch(url,{cache:'no-store',redirect:'error'});
      const data=await response.json();
      if (!response.ok) throw new Error(data.error);
      const hidden=new Set(sorts.filter(s=>s.hidden).map(s=>s.id));
      sorts=data.sorts.map(s=>{
        const i=colors.size;
        if (!colors.has(s.id)) colors.set(s.id,palette[i] || 'hsl('+((i*137)%360)+' 82% 69%)');
        const axis=clock(s,data.zone);
        return {...s,axis,color:colors.get(s.id),hidden:hidden.has(s.id),points:series(s)};
      });
      if (sorts.every(s=>s.hidden)) sorts[0].hidden=false;
      $('zone').textContent=data.zone;
      $('key').replaceChildren(...sorts.map(s=>{
        const label=node('label'), input=node('input');
        input.type='checkbox'; input.checked=!s.hidden;
        input.onchange=()=>{
          if (!input.checked && shown.length===1) { input.checked=true; return; }
          s.hidden=!input.checked; display();
        };
        label.append(input,sortName(s)); return label;
      }));
      $('message').textContent=''; $('picker').open=false; $('results').hidden=false;
      detail=null; lock(false); display(true);
    } catch (error) {
      $('message').textContent=(error.message && !error.message.includes('fetch') ? error.message :
        'Unable to retrieve data. Check access and try again.')+(sorts.length?' Previous report retained.':'');
    } finally { busy=false; selection(); $('refresh').disabled=!sorts.length; }
  }
  $('go').onclick=()=>generate(selection().map(o=>o.value));
  $('refresh').onclick=()=>generate(sorts.map(s=>s.id));

  function display(reset=false) {
    shown=sorts.filter(s=>!s.hidden);
    const night=shown.every(s=>s.night);
    const base=night?12*hour:0;
    lower=Math.min(...shown.map(s=>s.start??(night?18:6)*hour));
    upper=Math.max(...shown.map(s=>s.end??(night?30:20)*hour));
    for (const s of shown) for (const p of s.points) {
      const t=s.axis.local(p.time);
      if (t>=base && t<=base+24*hour && p.total) {
        lower=Math.min(lower,Math.floor(t/hour)*hour);
        upper=Math.max(upper,Math.ceil(t/hour)*hour);
      }
    }
    upper=Math.min(upper,...shown.map(s=>s.axis.local(s.now)));
    lower=Math.min(lower,upper-60);
    $('range').min=lower; $('range').max=upper;
    position=reset?upper:Math.max(lower,Math.min(upper,position));
    draw();
  }

  const fields=[
    ['total','Missions'],['arrived','Arrived'],['loads','Loads*'],['pounds','Requested lb'],
    ['avg','Avg lb'],['both','Both'],['red','Need load'],['yellow','Need aircraft'],
    ['neither','Neither'],['ready','No start'],['unknown','Unknown'],['truck','Truck*'],
    ['on','ON'],['done','Complete'],['duration','Avg min']
  ];
  function openDetail(s,k) {
    detail={id:s.id,k}; lock(true); update();
    $('detail').scrollIntoView({block:'nearest'});
  }
  function countButton(s,k,n) {
    const b=node('button',number(n),k);
    b.type='button';
    b.setAttribute('aria-label',s.label+' '+(k==='red'?'waiting on load':'waiting on aircraft')+' '+n);
    b.onclick=()=>openDetail(s,k);
    return b;
  }
  function summary({sort,counts:c,times}) {
    const row=node('article'), values=node('div',null,'fa-stats');
    row.append(sortName(sort),values);
    for (const [k,name] of fields) {
      const cell=node('div',null,k);
      const value=k==='avg' ? (c.entered?c.pounds/c.entered:null) : k==='duration'?mean(times.duration):c[k];
      cell.append(node('small',name),k==='red'||k==='yellow'?countButton(sort,k,value):node('b',number(value)));
      values.append(cell);
    }
    row.append(node('small',c.partial+' of '+c.loads+' loads use earliest surviving evidence · '+c.unknown+' unknown availability'));
    return row;
  }
  function intervals({sort,times}) {
    const box=node('article'), grid=node('div',null,'fa-stats');
    box.append(sortName(sort),grid);
    for (const [k,label] of Object.entries(timing)) {
      const values=times[k], cell=node('div');
      cell.append(node('small',label),node('b',number(mean(values))+' (n='+values.length+')'));
      if (k.startsWith('waiting')) cell.append(node('small','Max '+number(values.length?Math.max(...values):null)));
      grid.append(cell);
    }
    return box;
  }
  function mission(row,sort,t) {
    const {m,linked,arrival,first,load,pounds,truck,on,visits,wait}=row;
    const time=sort.axis.stamp;
    const line=node('article',null,'fa-mission');
    line.append(node('strong',[m.flight,linked?m.tail:'—',linked?m.type:null,m.dest].filter(Boolean).join(' · ')));
    const current=wait ?? (arrival != null && load != null ? Math.abs(load-arrival)/60 : null);
    line.append(node('span','In '+time(arrival)+' · Load '+time(first)+(first!=null&&!m.initial?'*':'')+
      ' · '+number(pounds)+' lb · '+(wait!=null?'Waiting ':'Gap ')+number(current)+' min'));
    line.append(node('span','Truck '+time(truck)+(truck!=null&&!m.truckVerified?'*':'')+' · ON '+time(on)+
      ' · '+(row.done?'Complete '+time(m.completions.find(([a,b])=>present(a,t)&&!present(b,t))[0]):'Incomplete')));
    for (const [when,value] of m.loads) if (when<=t && when!==first)
      line.append(node('span',time(when)+' · '+(value==null?'Cleared':number(value)+' lb')));
    for (const [start,end,kind] of visits)
      line.append(node('span',kind.toUpperCase()+' '+time(start)+' – '+time(present(end,t)?end:null)));
    return line;
  }
  function details(data) {
    const target=$('detail'), item=data.find(d=>d.sort.id===detail?.id);
    target.hidden=!item;
    if (!item) return;
    const {sort,rows,t}=item;
    const close=node('button','Close');
    close.onclick=()=>{detail=null; target.hidden=true;};
    const title=node('div',null,'fa-line');
    title.append(sortName(sort),node('b',detail.k==='red'?'Waiting on load':'Waiting on aircraft',detail.k),
      node('span',stamp(position)),close);
    const matching=rows.filter(r=>r.group===detail.k);
    target.replaceChildren(title,...matching.map(r=>mission(r,sort,t)));
    if (!matching.length) target.append(node('p','No matching missions at this time.'));
  }
  function destinations(data) {
    const container=$('routes'), average=$('dest-avg').checked;
    const expanded=new Set(Array.from(container.querySelectorAll('details[open]'),d=>d.dataset.dest));
    const routes=new Map();
    data.forEach(({rows},i)=>rows.forEach(row=>{
      const key=row.m.dest;
      if (!routes.has(key)) routes.set(key,data.map(()=>[]));
      routes.get(key)[i].push(row);
    }));
    container.replaceChildren(...Array.from(routes.keys()).sort().map(dest=>{
      const box=node('details'), head=node('summary'), grid=node('div',null,'fa-columns');
      box.open=expanded.has(dest); box.dataset.dest=dest;
      const values=[];
      grid.append(node('strong',dest));
      routes.get(dest).forEach((rows,i)=>{
        const {sort}=data[i], col=node('div');
        const lbs=rows.map(r=>r.pounds).filter(v=>v!=null);
        const value=lbs.length?(average?mean(lbs):lbs.reduce((a,b)=>a+b,0)):null;
        if (value!=null) values.push(value);
        col.append(sortName(sort),node('b',number(value)+' · '+lbs.length+'/'+rows.length));
        grid.append(col);
      });
      grid.append(node('b','Average '+number(mean(values))));
      head.append(grid); box.append(head);
      const fill=()=>{
        if (!box.open || box.children.length>1) return;
        routes.get(dest).forEach((rows,i)=>{
          const {sort,t}=data[i];
          if (rows.length) box.append(sortName(sort),...rows.map(row=>mission(row,sort,t)));
        });
      };
      box.ontoggle=fill; fill(); return box;
    }));
  }

  const names={loads:'Loads',both:'Both',red:'Need load',yellow:'Need aircraft',neither:'Neither',
    ready:'No start',volume:'lb',done:'Complete',truck:'Truck',on:'ON'};
  function lines(key) {
    if (key==='availability') return $('metric').value==='gap'?['red','yellow']:[$('metric').value];
    if (key==='done') return ['done',...['truck','on'].filter(k=>$(k).checked)];
    return [key];
  }
  function percent(key) { return $(key+'-pct')?.checked; }
  function value(c,k,key) {
    if (k==='volume') return $('average').checked ? (c.entered?c.pounds/c.entered:null) : c.pounds;
    return percent(key)?(c.total?100*c[k]/c.total:null):c[k];
  }
  const left=48, right=12;
  function drawPlot(plot) {
    const key=plot.dataset.chart, canvas=plot.querySelector('canvas');
    const {width:w,height:h}=canvas.getBoundingClientRect();
    const scale=Math.min(devicePixelRatio,2);
    canvas.width=w*scale; canvas.height=h*scale;
    const ctx=canvas.getContext('2d');
    ctx.scale(scale,scale);
    const x=t=>left+(w-left-right)*(t-lower)/(upper-lower);
    let max=1;
    const paths=[];
    for (const s of shown) {
      const a=s.axis.utc(lower), b=s.axis.utc(upper);
      const start=s.points.findLast(p=>p.time<=a) || empty();
      const points=[{...start,time:a}, ...s.points.filter(p=>p.time>a && p.time<=b)];
      if (s.axis.fold) {
        const [from,to]=s.axis.fold;
        const repeated=points.findLast(p=>p.time<=to);
        if (repeated && a<from && to<=b) points.push({...repeated,time:to});
        points.sort((p,q)=>p.time-q.time);
      }
      lines(key).forEach(k=>{
        const pairs=[];
        for (const p of points) {
          const fold=s.axis.fold;
          if (fold && p.time>=fold[0] && p.time<fold[1]) continue;
          const n=value(p,k,key);
          max=Math.max(max,n??0);
          pairs.push([x(s.axis.local(p.time)),n]);
        }
        paths.push({color:s.color,k,pairs});
      });
    }
    const unit=10**Math.max(0,Math.floor(Math.log10(max/4)));
    const step=percent(key)?25:Math.max(1,Math.ceil(max/4/unit)*unit);
    const top=percent(key)?100:step*Math.ceil(max/step);
    const y=n=>h-24-(h-36)*n/top;
    ctx.font='12px NeoFontPlain, sans-serif'; ctx.fillStyle='#abb7c4'; ctx.textAlign='right';
    ctx.strokeStyle='#303943';
    for (let n=0;n<=top;n+=step) {
      ctx.fillText(n>=1000000?number(n/1000000)+'M':n>=1000?number(n/1000)+'k':number(n)+(percent(key)?'%':''),left-7,y(n)+4);
      ctx.beginPath(); ctx.moveTo(left,y(n)); ctx.lineTo(w-right,y(n)); ctx.stroke();
    }
    ctx.textAlign='center';
    const spacing=[300,900,1800,3600,7200,10800,14400,21600,43200].find(v=>v*(w-left-right)/(upper-lower)>52) || 43200;
    for (let t=Math.ceil(lower/spacing)*spacing;t<=upper;t+=spacing) {
      ctx.fillText(stamp(t).slice(0,5),Math.min(w-19,x(t)),h-5);
      ctx.beginPath(); ctx.moveTo(x(t),12); ctx.lineTo(x(t),h-24); ctx.stroke();
    }
    for (const {color,k,pairs} of paths) {
      ctx.beginPath(); ctx.lineWidth=2; ctx.strokeStyle=color;
      ctx.setLineDash(k==='yellow'||k==='truck'?[7,4]:k==='on'?[2,4]:[]);
      let previous=null;
      for (const [px,n] of pairs) {
        if (previous!=null) ctx.lineTo(px,y(previous));
        if (n!=null) {
          if (previous==null) ctx.moveTo(px,y(n)); else ctx.lineTo(px,y(n));
        }
        previous=n;
      }
      if (previous!=null) ctx.lineTo(w-right,y(previous));
      ctx.stroke();
    }
  }
  function draw() { plots.forEach(drawPlot); update(); }
  function update() {
    if (!shown.length) return;
    $('time').textContent=stamp(position);
    $('range').value=position;
    const data=shown.map(s=>snapshot(s,s.axis.utc(position)));
    $('summary').replaceChildren(...data.map(summary));
    if ($('intervals').open) $('times').replaceChildren(...data.map(intervals));
    for (const plot of plots) {
      const key=plot.dataset.chart;
      plot.querySelector('.fa-reading').textContent=stamp(position);
      const w=plot.querySelector('canvas').getBoundingClientRect().width;
      plot.querySelector('.fa-cursor').style.left=(left+(w-left-right)*(position-lower)/(upper-lower))+'px';
      plot.querySelector('.fa-values').replaceChildren(...data.map(({sort,counts})=>{
        const label=node('div',null,'fa-line');
        label.append(sortName(sort));
        for (const k of lines(key)) {
          const n=value(counts,k,key);
          if (k==='red'||k==='yellow') label.append(node('span',names[k],k),countButton(sort,k,n));
          else label.append(node('b',names[k]+' '+number(n)+(percent(key)?'%':''),k));
        }
        return label;
      }));
    }
    details(data);
    if ($('dest').open) destinations(data);
  }
  function lock(next) {
    locked=next;
    $('lock').setAttribute('aria-pressed',String(next));
    $('lock').textContent=next?'Unlock time':'Lock time';
  }
  function move(t) {
    position=Math.round(Math.max(lower,Math.min(upper,t)));
    cancelAnimationFrame(frame); frame=requestAnimationFrame(update);
  }
  for (const plot of plots) {
    const canvas=plot.querySelector('canvas');
    function seek(event) {
      const rect=canvas.getBoundingClientRect();
      move(lower+(event.clientX-rect.left-left)*(upper-lower)/(rect.width-left-right));
    }
    canvas.onpointermove=e=>{ if (!locked) seek(e); };
    canvas.onclick=e=>{ if (!locked) seek(e); lock(!locked); };
    plot.onchange=draw;
  }
  $('lock').onclick=()=>lock(!locked);
  $('range').oninput=e=>{lock(true); move(+e.target.value);};
  $('dest').ontoggle=$('intervals').ontoggle=$('dest-avg').onchange=update;
  new ResizeObserver(()=>{if (shown.length) draw();}).observe(root.querySelector('canvas'));
})();
