const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {ownedInlineScript} = require('./template_scripts.cjs');

const page = fs.readFileSync('app/templates/neomotherbrain/sort_timeline.html', 'utf8');
const script = ownedInlineScript(page, '[data-sort-timeline-autosave]');

function setup() {
    const events = {}, calls = [], timers = [];
    const status = {dataset: {}, textContent: '', after() {}};
    const clock = {value: '', matches(selector) {return selector.includes('[data-military-time]');},
        setCustomValidity(value) {this.validity = value;}, removeAttribute() {}, setAttribute() {}};
    const form = {addEventListener(name, handler) {events[name] = handler;},
        querySelectorAll(selector) {return selector === '[data-military-time]' ? [clock] : [];}};
    const document = {activeElement: clock, addEventListener() {}, createElement() {return {};},
        querySelector(selector) {return selector === '[data-sort-timeline-autosave]' ? form : status;},
        querySelectorAll() {return [];}};
    const window = {location: {href: '/motherbrain/sort-timeline'},
        NeoFormFeedback: {
            attach() {return {mark(control, message) {control.error = message;}, clear(control) {delete control.error;}};},
            focus(control) {document.activeElement = control;},
            status(node, text, state) {Object.assign(node, {text, state});},
        },
        clearTimeout() {}, setTimeout(handler) {timers.push(handler); return timers.length;}};
    const context = {document, window, AbortController,
        FormData: class {constructor() {this.time = clock.value;}},
        fetch(_url, options) {calls.push(options.body.time); return Promise.resolve({ok:true,json:async()=>({status:"saved"})});}};
    vm.runInNewContext(fs.readFileSync('app/static/js/clock_time.js', 'utf8'), context);
    vm.runInNewContext(script, context);
    return {clock, document, events, calls, timers, status};
}

test('Sort Timeline never autosaves partial mobile input; blur sends normalized HH:MM', async () => {
    const h = setup();
    for (const partial of ['0', '05', '050']) {
        h.clock.value = partial;
        h.events.input({target:h.clock});
        assert.equal(h.timers.length, 0);
        assert.equal(h.calls.length, 0);
    }
    h.clock.value = '0500';
    h.events.input({target:h.clock});
    assert.equal(h.clock.value, '0500');
    h.document.activeElement = null;
    h.events.focusout({target:h.clock});
    h.timers.pop()();
    await new Promise(setImmediate);
    assert.equal(h.clock.value, '05:00');
    assert.deepEqual(h.calls, ['05:00']);
    assert.equal(h.status.textContent, 'AUTO-SAVE READY');
});

test('Sort Timeline invalid time never reaches autosave; dynamic Special Poll uses same input', () => {
    const h = setup();
    h.clock.value = '2400'; h.document.activeElement = null;
    h.events.focusout({target:h.clock});
    assert.equal(h.calls.length, 0);
    assert.equal(h.timers.length, 0);
    assert.match(h.clock.error, /INVALID TIME/);
    assert.equal(h.document.activeElement, h.clock);
    const dynamic = page.slice(page.indexOf('const specialRowMarkup'), page.indexOf('const ensureSingleBlankSpecialRow'));
    assert.match(dynamic, /inputmode="numeric"/);
    assert.match(dynamic, /data-military-time/);
});
