const {test} = require('node:test');
const assert = require('node:assert/strict');
const {at,series,snapshot,clock} = require('../../app/static/js/neoscorpion_analytics.js');

const base = {created:0,tail:'N100UP',arrival:100,loads:[[200,30000],[300,34000]],
  visits:[[400,500,'fuel'],[650,750,'uplift'],[790,810,'defuel']],
  completions:[[550,600],[820,null]],truck:320,truckVerified:true,initial:true};

test('arrival first, positive revisions, reopening, and multiple visits count only once',()=>{
  const sort={missions:[base]};
  assert.equal(at(base,50).group,'neither');
  assert.equal(at(base,100).group,'red');
  assert.equal(at(base,200).group,'both');
  assert.equal(at(base,200).counts.ready,1);
  assert.equal(at(base,400).counts.ready,0);
  assert.equal(at(base,299).pounds,30000);
  assert.equal(at(base,300).pounds,34000);
  assert.equal(at(base,550).counts.done,1);
  assert.equal(at(base,600).counts.done,0);
  assert.equal(at(base,819).counts.done,0);
  const final=snapshot(sort,820);
  assert.equal(final.counts.done,1);
  assert.equal(final.counts.on,1);
  assert.equal(final.times.duration.length,3);
  assert.deepEqual(final.times.arrivalLoad,[100/60]);
  assert.deepEqual(final.times.bothOn,[200/60]);
  for (const point of series(sort)) {
    const {time,...counts}=point;
    assert.deepEqual(counts,snapshot(sort,time).counts);
  }
});
test('load first, substitutions, unknown evidence, partial timing and current waits',()=>{
  const first={...base,arrival:275};
  assert.equal(at(first,200).group,'yellow');
  assert.equal(at({...first,linked:290},280).group,'unknown');
  assert.equal(at({...first,arrival:null},400).group,'unknown');
  assert.equal(at({...first,loads:[],undated:true},400).group,'unknown');
  assert.equal(at({...base,revised:true},150).group,'unknown');
  const sort={missions:[base, first, {...first,initial:false}]};
  assert.deepEqual(snapshot(sort,300).times.loadArrival,[75/60]);
  assert.deepEqual(snapshot(sort,150).times.waitingLoad,[50/60]);
  assert.equal(snapshot(sort,199).counts.pounds,0);
  assert.equal(snapshot(sort,450).times.duration.length,0);
  assert.equal(at({...base,loads:[[100,30000],[200,null]]},210).group,'red');
});
test('equivalent local clocks across midnight and Central daylight transitions',()=>{
  for (const [anchor,elapsed] of [['2026-03-07T06:00:00Z',26],['2026-11-01T05:00:00Z',28],
                                  ['2026-08-18T05:00:00Z',27]]) {
    const axis=clock({anchor},'America/Chicago');
    assert.equal(axis.local(elapsed*3600),27*3600);
    assert.equal(axis.utc(27*3600),elapsed*3600);
    assert.equal(axis.stamp(elapsed*3600),'03:00+1');
  }
});
