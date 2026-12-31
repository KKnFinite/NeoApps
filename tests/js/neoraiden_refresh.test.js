const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../../app/static/js/neoraiden.js"),"utf8");

test("refresh serializes requests, skips hidden tabs, and honors Retry-After", async () => {
    let pending, calls=0, now=0;
    const timers = new Map();
    const tick = () => {
        for (const [callback, due] of [...timers]) if (due <= now && timers.delete(callback)) callback();
    };
    const elements = {};
    function element(name) {
        return elements[name] ||= {
            addEventListener(event,listener) { this[event] = listener; },
            options: [{value:"30"}], value:"30",
            replaceChildren() {this.innerHTML="";}
        };
    }
    const root={ dataset:{revision:"initial",state:"/neoraiden/state",windows:"[[0,145000]]",intervalMs:"15000"}, querySelector:s=>element(s.slice(6,-1)) };
    const document={hidden:false,querySelector:selector=>selector.startsWith('meta')?{content:root.dataset.windows}:root,addEventListener(event,listener){this[event]=listener;}};
    const fetch = (_url, args) => {
        calls++;
        assert.equal(args.headers["If-None-Match"], '"initial"');
        assert.equal(args.headers["X-Raiden-Automatic"], "1");
        return new Promise(resolve=>{pending=resolve;});
    };
    class Clock extends Date {
        constructor(...args) { super(...(args.length ? args : [now])); }
        static now() {return now;}
    }
    const window = {addEventListener(event, listener) { this[event] = listener; }};
    const flush = () => new Promise(resolve => setImmediate(resolve));
    const setTimeout = window.setTimeout = (fn, ms) => { timers.set(fn,now+ms); return fn; };
    const clearTimeout = window.clearTimeout = fn => timers.delete(fn);
    const lifecycle = fs.readFileSync(path.join(__dirname, "../../app/static/js/live_updates.js"), "utf8");
    vm.runInNewContext(lifecycle + "\n" + source, {document, window, fetch,
        Math: Object.assign(Object.create(Math), {random: () => 0.5}),
        Date:Clock, setTimeout, clearTimeout, AbortController});
    assert.equal(elements.countdown,undefined);
    assert.equal(elements.refresh, undefined);
    assert.equal(elements.interval, undefined);
    assert.deepEqual([...timers.values()].sort((a,b)=>a-b),[15000,145000]);
    now=14999;
    window.pageshow({persisted:true});
    assert.equal(calls,0);
    now=15000;
    tick();
    tick();
    assert.equal(calls,1);
    pending({status:429,ok:false,headers:{get:key=>key==="Retry-After"?"90":null}});
    await flush();
    assert.match(element("stale").textContent, /rate limited/);
    assert.equal(Date.parse(element("success").dateTime), 0);
    now=104999;
    tick();
    assert.equal(calls,1);
    now=112500;
    document.hidden=true;
    document.visibilitychange();
    assert.equal(timers.size, 0);
    tick();
    assert.equal(calls,1);
    document.hidden=false;
    document.visibilitychange();
    assert.equal(calls,2);
    pending({status:304,headers:{get:key=>key==="ETag"?'"initial"':null}});
    await flush();
    assert.equal(element("stale").hidden,true);
    assert.equal(Date.parse(element("success").dateTime), 112500);
    now = 113000;
    document.hidden = true;
    document.visibilitychange();
    document.hidden = false;
    document.visibilitychange();
    assert.equal(calls, 2);
    assert.ok([...timers.values()].includes(117500));
    now = 127500;
    tick();
    pending({status:503,ok:false,headers:{get:()=>null}});
    await flush();
    assert.match(element("stale").textContent, /unavailable/);
    assert.equal(Date.parse(element("success").dateTime), 112500);
    now = 142500;
    tick();
    pending({status:429,ok:false,headers:{get:key=>key==="Retry-After"?"90":null}});
    await flush();
    now = 245000;
    tick();
    document.visibilitychange();
    assert.equal(calls, 4);
    assert.equal(element("refresh-status").textContent, "Outside Sort hours");
    assert.equal(timers.size,0);
});

test("a restored TV discards the cancelled Raiden request and coalesces wake events", async () => {
    const requests = [], timers = new Map(), events = {}, fields = {};
    let now = 0;
    const root = {
        dataset:{revision:"r1", state:"/state", windows:"[[0,50000]]", intervalMs:"5000"},
        querySelector(name) {return fields[name] ||= {addEventListener(){}};},
        dispatchEvent(event) {this.last = event.detail;},
    };
    const window = {addEventListener(name,fn) {events[name]=fn;},
        setTimeout(fn,ms) {timers.set(fn,ms);return fn;}, clearTimeout(fn) {timers.delete(fn);}};
    const document = {hidden:false, addEventListener:window.addEventListener,
        querySelector:selector => selector.startsWith("meta") ? {content:root.dataset.windows} : root};
    const clock = class extends Date {static now(){return now;}};
    const fetch = (url,{signal}) => new Promise(resolve => requests.push({signal,reply:html=>resolve({
        ok:true,status:200,headers:{get:()=>null},json:async()=>({html}),
    })}));
    const lifecycle = fs.readFileSync(path.join(__dirname, "../../app/static/js/live_updates.js"),"utf8");
    vm.runInNewContext(lifecycle + "\n" + source, {window, document, fetch, Date:clock, AbortController,
        setTimeout:window.setTimeout,clearTimeout:window.clearTimeout,
        CustomEvent:class {constructor(_,args){this.detail=args.detail;}}});
    now=5000;
    [...timers].find(([,ms])=>ms===5000)[0]();
    assert.equal(requests.length,1);
    events.pagehide({persisted:true});
    assert.ok(requests[0].signal.aborted);
    assert.equal(timers.size,0);
    events.pageshow({persisted:true});
    events.visibilitychange();
    events.online();
    assert.equal(requests.length,2);
    requests[1].reply("latest");
    await new Promise(resolve=>setImmediate(resolve));
    requests[0].reply("obsolete");
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(root.last,"latest");
    assert.equal([...timers.values()].filter(ms=>ms===5000).length,1);
});
