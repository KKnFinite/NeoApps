'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync('app/static/js/neoscorpion_fuel_dispatch_live.js', 'utf8');

function field(response) {
    const messages = [], posts = [];
    const save = require('node:vm').runInNewContext(
        source.slice(source.indexOf('    const autosaveField ='), source.indexOf('    const updateAssignmentBaseline ='))
        + '\nautosaveField;', {
            FormData, autosaveUrl: '/autosave', syncDirtyState() {}, adoptFingerprint() {}, updateNeoFuel() {},
            pendingFuelDataRefresh: false, dispatchFeedback: (_, message) => messages.push(message),
            fetch: async (_, options) => {
                posts.push(options.body.get('expected_lbs'));
                if (!response) throw new Error('lost reply');
                return response;
            },
        });
    const input = {value: '51.0', dataset: {savedValue: '50.5', savedLbs: '50500'}};
    return {input, posts, messages, submit: () => save(input)};
}

test('lost or unreadable reply cannot resubmit on blur or overwrite the exact baseline', async () => {
    for (const response of [null, new Response('failure', {status: 502}), Response.json({ok: true})]) {
        const f = field(response);
        assert.equal(await f.submit(), false);
        assert.equal(await f.submit(), false);
        assert.deepEqual(f.posts, ['50500']);
        assert.equal(f.input.value, '51.0');
        assert.equal(f.input.dataset.savedLbs, '50500');
        assert.match(f.messages.at(-1), /unconfirmed/);
    }
});

test('authoritative rejection keeps the field editable and surfaces the reason', async () => {
    const f = field(Response.json({ok:false, error:'Live data changed.'}, {status:400}));
    assert.equal(await f.submit(), false);
    assert.equal(f.input.value, '51.0');
    assert.equal(f.input.dataset.autosaveUncertain, undefined);
    assert.equal(f.messages.at(-1), 'Live data changed.');
});
