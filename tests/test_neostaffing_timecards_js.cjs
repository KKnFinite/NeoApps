const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const NeoFormFeedback = {
  attach: () => ({clear() {}, clearAll() {}, mark(input, error) { input.error = error; }}),
  status(target, textContent, state) { Object.assign(target, {textContent, state}); },
  focus() {},
};

async function mutation(clock = '22:00', original = '', expected = clock) {
  const events = {}, status = {}, controls = [{disabled:false}];
  const part = {querySelector: key => ({dataset:{original:key === '[data-start]' ? original : ''},value:key === '[data-start]' ? clock : '02:10'})};
  const row = {dataset:{timecardId:'3',version:'7'},querySelectorAll:()=>[part]};
  const root = {dataset:{nodeWorkspace:'sektor',nodeArea:'ebm'},addEventListener:(name, fn)=>events[name]=fn,
    querySelector:()=>status,querySelectorAll:()=>controls};
  let resolve, calls = 0, reloads = 0;
  const context = {document:{querySelector:key=>key === '[data-timecards]' ? root : {content:'csrf'}},
    window:{location:{reload:()=>reloads++}, NeoFormFeedback}, fetch:(_url, options)=>{
      calls++; const body = JSON.parse(options.body);
      assert.equal(body.node_workspace,'sektor'); assert.equal(body.node_area,'ebm');
      assert.deepEqual(body.commands,[{id:3,version:7,segments:[{start:expected,end:'02:10'}]}]);
      return new Promise(done=>resolve=done);
    }};
  context.document.addEventListener = () => {};
  vm.runInNewContext(fs.readFileSync('app/static/js/clock_time.js','utf8'),context);
  vm.runInNewContext(fs.readFileSync('app/static/js/neostaffing_timecards.js','utf8'),context);
  events.input({target:{closest:()=>row}});
  const event = {target:{closest:key=>key === '[data-save-times]' ? {} : null}};
  const pending = events.click(event);
  assert.equal(controls[0].disabled,true);
  await events.click(event); assert.equal(calls,1);
  resolve({ok:false,json:async()=>({error:'stale; reload'})}); await pending;
  assert.equal(reloads,0); assert.equal(status.textContent,'stale; reload');
  assert.equal(status.state,'error');
  assert.equal(calls,1); assert.equal(controls[0].disabled,false);
  const valid = events.click(event);
  resolve({ok:true,json:async()=>({saved:true})}); await valid;
  assert.equal(reloads,1);
}

async function archive(complete = true, interrupted = false) {
  let click, deliver, calls = 0, downloads = 0;
  const status = {}, button = {dataset:{archiveDownload:complete ? 'complete' : 'scoped'}};
  const root = {addEventListener:(_name, fn)=>click=fn,querySelector:key=>key === '[data-archive-week]' ? {value:'2026-09-06'} : status};
  const context = {document:{querySelector:key=>key === '[data-timecards]' ? root : {content:'csrf'},
      createElement:()=>({click:()=>downloads++})},
    window:{NeoFormFeedback},
    URL:{createObjectURL:()=> 'blob:fixture',revokeObjectURL:()=>{}},setTimeout:()=>{},
    fetch:async(_url, options)=>{
      calls++;
      if (calls === 1) return {ok:true,blob:()=>new Promise((done,reject)=>deliver=interrupted ? ()=>reject(new Error('Transfer interrupted')) : done),headers:{get:()=>complete ? 'signed-token' : null}};
      assert.deepEqual(JSON.parse(options.body),{token:'signed-token'});
      return {ok:true};
    }};
  vm.runInNewContext(fs.readFileSync('app/static/js/neostaffing_timecard_archive.js','utf8'),context);
  const pending = click({target:{closest:()=>button}});
  await new Promise(setImmediate);
  assert.equal(calls,1); assert.equal(downloads,0);
  deliver({}); await pending;
  assert.equal(calls,complete && !interrupted ? 2 : 1);
  assert.equal(downloads,interrupted ? 0 : 1);
  assert.match(status.textContent,interrupted ? /interrupted/ : complete ? /countdown started/ : /Retention unchanged/);
}

(async()=>{await mutation(); await mutation('22:00', '2026-09-12T22:00:00-05:00', '2026-09-12T22:00:00-05:00'); await mutation('', '2026-09-12T22:00:00-05:00', ''); await archive(); await archive(false); await archive(true,true); console.log('6 Timecards JS workflow checks passed');})().catch(error=>{console.error(error);process.exitCode=1;});

function bulkClock(typed, expected) {
  const events = {}, status = {}, start = {value:typed}, end = {value:'0030'};
  const startRow = {}, endRow = {};
  const host = {children:[], querySelector:key => key === '[data-start]' ? startRow : endRow};
  const row = {querySelector:key => key === '[data-time-segments]' ? host : {click(){}}};
  const root = {dataset:{}, addEventListener:(name, fn)=>events[name]=fn,
    querySelector:key=>key === '[data-bulk-start]' ? start : key === '[data-bulk-end]' ? end : status,
    querySelectorAll:()=>[row]};
  const context = {document:{querySelector:()=>root,addEventListener(){}},window:{NeoFormFeedback}};
  vm.runInNewContext(fs.readFileSync('app/static/js/clock_time.js','utf8'), context);
  vm.runInNewContext(fs.readFileSync('app/static/js/neostaffing_timecards.js','utf8'), context);
  events.click({target:{closest:key=>key === '[data-bulk-times]' ? {} : null}});
  assert.equal(startRow.value, expected);
  if (expected !== undefined) { assert.equal(endRow.value,'00:30'); assert.equal(start.value,expected); }
  else assert.match(start.error,/Use HHMM/);
}
bulkClock('2315', '23:15'); bulkClock('0712', '07:12'); bulkClock('2401'); bulkClock('1267');
bulkClock('930', '09:30');
