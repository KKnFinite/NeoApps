const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');

test('Callouts filters names locally and retains the query when the live panel changes', async () => {
  const row = name => ({dataset: {calloutName: name}, hidden: false});
  const search = {value: '', addEventListener(_, listener) { this.input = listener; }, focus() {}};
  const clear = {addEventListener(_, listener) { this.click = listener; }};
  let rows = [row('Anne Smith'), row('Sam Jackson')];
  const empty = {};
  const list = {querySelectorAll: () => rows, querySelector: selector =>
    selector === '[data-callout-no-results]' ? empty : rows[0]};
  const panel = {contains: () => false, querySelectorAll: () => [list],
    set innerHTML(_) { rows = [row('Sam Jackson'), row('Anna Smith')]; }};
  const root = {dataset: {refresh: '{"live_screen_refresh_interval_ms":10000}',
    operationId: '123', stateUrl: '/callouts?state=1'}, querySelector: key => ({
    '[data-callout-search]': search, '[data-callout-clear]': clear, '[data-deicer-panel]': panel,
  })[key]};
  let poll, requests = 0;
  vm.runInNewContext(readFileSync('app/static/js/neosubzero_deicer_management.js', 'utf8'), {
    document: {querySelector: () => root}, URL,
    window: {location: {href: 'https://example.test/callouts'}, NeoLiveUpdates: {
      create(options) { poll = options.poll; return {setServerStatus() {}}; },
    }},
    fetch: async () => {
      requests++;
      return {ok: true, json: async () => ({operation_id: 123, revision: 'next', html: 'new panel'})};
    },
  });
  search.value = '  ANNE    SM';
  search.input();
  assert.deepEqual(rows.map(item => item.hidden), [false, true]);
  assert.equal(requests, 0);
  await poll({signal: new AbortController().signal, current: () => true});
  assert.equal(search.value, '  ANNE    SM');
  assert.ok(rows.every(item => item.hidden));
  assert.equal(empty.hidden, false);
  clear.click();
  assert.ok(rows.every(item => !item.hidden));
  assert.equal(empty.hidden, true);
  assert.equal(requests, 1);
});
