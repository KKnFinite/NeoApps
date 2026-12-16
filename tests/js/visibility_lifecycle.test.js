"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const settle = () => new Promise(resolve => setImmediate(resolve));

function fixture(periods = [[1000, 101000]]) {
    let now = 1000, id = 0;
    const timers = new Map(), document = new EventTarget(), window = new EventTarget();
    document.hidden = false;
    document.querySelector = selector => selector.includes('physical-sort-windows')
        ? {content:JSON.stringify(periods)} : null;
    Object.assign(window, {
        setTimeout(fn, delay) {timers.set(++id, {due:now + delay, fn});return id;},
        clearTimeout(key) {timers.delete(key);},
    });
    const ctx = vm.createContext({window, document, AbortController, Date:{now:()=>now}});
    for (const script of ["live_updates", "form_actions"]) {
        vm.runInContext(fs.readFileSync("app/static/js/" + script + ".js", "utf8"), ctx);
    }
    const emit = name => (["visibilitychange","freeze","resume"].includes(name) ? document : window)
        .dispatchEvent(new Event(name));
    return {api:window.NeoLiveUpdates, actions:window.NeoPageActions, timers, emit,
        hidden(value) {document.hidden = value; emit("visibilitychange");},
        async advance(ms) {
            const end = now + ms;
            for (;;) {
                const pair = [...timers].filter(([,t])=>t.due<=end).sort((a,b)=>a[1].due-b[1].due)[0];
                if (!pair) break;
                timers.delete(pair[0]); now = pair[1].due; pair[1].fn(); await settle();
            }
            now = end;
        }};
}

test("one wake after hidden + frozen + restored + reconnected, no focus requirement", async () => {
    const h = fixture();
    let requests = 0;
    const c = h.api.create({intervalMs:5000, continuousWhileVisible:true, poll:()=>requests++});
    c.setEnabled(true); await settle();
    h.emit("blur"); await h.advance(5000);
    assert.equal(requests, 2);
    for (let i = 1; i <= 4; i++) {
        h.hidden(true); h.emit("pagehide"); h.emit("freeze"); h.emit("offline");
        assert.equal(h.timers.size, 0);
        await h.advance(10000);
        h.emit("resume"); h.emit("pageshow"); h.emit("online"); await settle();
        assert.equal(requests, 1 + i);
        h.hidden(false); h.emit("online"); h.emit("pageshow"); h.hidden(false); await settle();
        assert.equal(requests, 2 + i);
    }
    await h.advance(5000); assert.equal(requests, 7);
    c.destroy(); assert.equal(h.timers.size, 0);
});

test("aborted reads cannot paint, overlap or swallow the queued wake", async () => {
    const h = fixture();
    const calls = [], paint = [];
    const c = h.api.create({intervalMs:5000, continuousWhileVisible:true, poll:async cycle=>{
        const n = calls.length;
        await new Promise(release => calls.push({cycle,release}));
        if (cycle.current()) paint.push(n);
    }});
    c.setEnabled(true); await settle();
    h.hidden(true); h.hidden(false); h.emit("pageshow"); await settle();
    assert.ok(calls[0].cycle.signal.aborted);
    assert.equal(calls.length, 1);
    calls[0].release(); await settle(); assert.equal(calls.length, 2);
    c.restart(); c.restart(); calls[1].release(); await settle();
    assert.equal(calls.length, 3);
    calls[2].release(); await settle();
    assert.deepEqual(paint, [2]);
    h.emit("neo-tv:leaving"); h.emit("pageshow"); await h.advance(18000);
    assert.equal(calls.length, 3); assert.equal(h.timers.size, 0);
});

test("scheduled opening while hidden, closing during a read and screen OFF", async () => {
    for (const disabled of [true, false]) {
        const h = fixture([[2000, 12000], [10000, 20000]]);
        const calls = [];
        const c = h.api.create({intervalMs:5000, immediate:false, continuousWhileVisible:true,
            poll:cycle=>new Promise(resolve=>calls.push({cycle,resolve}))});
        c.setServerStatus({reason:"outside_sort_window", auto_refresh_enabled:false,
            poll_windows:disabled ? [] : [[3000, 12000]], physical_sort_end_ms:12000});
        h.hidden(true); await h.advance(6000); assert.equal(calls.length, 0);
        h.hidden(false); await settle();
        assert.equal(calls.length, disabled ? 0 : 1);
        await h.advance(5000);
        if (!disabled) {
            assert.ok(calls[0].cycle.signal.aborted);
            calls[0].resolve(); await settle();
        }
        h.hidden(true); h.hidden(false); await h.advance(5000);
        assert.equal(calls.length, disabled ? 0 : 1);
        assert.equal(h.timers.size, 0);
    }
});

test("queued actions keep only the intended draft and never replay a submitted save", async () => {
    const h = fixture([]);
    let saves = 0, release;
    const first = h.actions.later(()=>assert.fail("superseded draft"), 10);
    h.hidden(true); h.actions.cancel(first);
    h.actions.later(()=>{saves++; return new Promise(resolve=>{release=resolve;});}, 10);
    await h.advance(10000); assert.equal(h.timers.size, 0); assert.equal(saves, 0);
    h.hidden(false); await h.advance(10); assert.equal(saves, 1);
    h.hidden(true); release(); h.hidden(false); await h.advance(5000);
    assert.equal(saves, 1); assert.equal(h.timers.size, 0);
});

