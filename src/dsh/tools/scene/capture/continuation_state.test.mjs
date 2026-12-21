import test from 'node:test';
import assert from 'node:assert/strict';
import {createCaptureHistory} from './continuation_state.mjs';

test('native session history reads only new events and skips unchanged snapshots',()=>{
  const events = Array.from({length:20000},(_,seq)=>({seq,type:'turn/start',data:{turn:seq+1}}));
  const ranges = [], session = {header:{cwd:'/w'},get seq(){return events.length;},
    snapshotEvents(from = 0,to = events.length){ranges.push([from,to]); return events.slice(from,to);}};
  const history = createCaptureHistory();
  assert.equal(history(session).turn,20000);
  const before = ranges.length;
  history(session);
  assert.equal(ranges.length,before);
  for (let index = 0; index < 100; index++) {
    events.push({seq:events.length,type:'turn/start',data:{turn:20001+index}});
    assert.equal(history(session).turn,20001+index);
    assert.equal(ranges.at(-1)[1]-ranges.at(-1)[0],1);
  }
});

test('history truncation resets ownership and legacy full-log adapters remain compatible',()=>{
  for (const native of [false,true]) {
    let events = [{seq:0,type:'tool/call',data:{callId:'capture',name:'benchforge_capture',arguments:{}}},
      {seq:1,type:'tool/result',data:{message:{toolCallId:'capture',content:[{type:'text',text:'{"run_id":"sf_old","state":"RUNNING"}'}]}}}];
    const session = {header:{cwd:'/w'},get seq(){return native ? events.length : undefined;},
      snapshotEvents(from = 0,to = events.length){return native ? events.slice(from,to) : events;}};
    const history = createCaptureHistory();
    assert.equal(history(session).captures.length,1);
    events = [{seq:0,type:'turn/start',data:{turn:1}}];
    assert.equal(history(session).captures.length,0);
    events.push({seq:1,type:'turn/start',data:{turn:2}});
    assert.equal(history(session).turn,2);
  }
});
