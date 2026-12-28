import assert from 'node:assert/strict';
import test from 'node:test';
import fs from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import {validateJsonSchemaValue} from '@deepseek-ai/dsh-tools';
import {HarnessError} from '@deepseek-ai/dsh-llm';
import {apply} from './tools.mjs';
import {reviewDenial} from '../../production/review_policy.mjs';

/** Establish local test services and tool registration contexts, recording pre-check requests and allowing control over response status and diagnostics. */
async function fixture(t) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-preflight-'));
  const requests = [], tools = new Map();
  const state = {status:200, reply:{}};
  const server = http.createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    requests.push({route:request.url, body:JSON.parse(body)});
    response.writeHead(state.status, {'Content-Type':'application/json'});
    response.end(JSON.stringify(state.reply));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    const resolved = await fs.realpath(directory);
    assert.equal(path.dirname(resolved), await fs.realpath(os.tmpdir()));
    assert.ok(path.basename(resolved).startsWith('benchforge-preflight-'));
    await fs.rm(resolved, {recursive:true, force:true});
  });
  const config = path.join(directory, 'service.json');
  await fs.writeFile(config, JSON.stringify({
    service_url:'http://127.0.0.1:' + server.address().port, operator_token:'fixture-only',
    execution_mode:'production', artifacts:directory,
  }));
  const context = {
    tools:{/** Collect tools registered by plugins by name for direct execution in tests. */ register:tool => tools.set(tool.name, tool)}, /** Provide a test event subscription interface; the current use case does not require a real event bus. */ on(){},
    llm:{}, attachments:{}, benchforgeCapture:{continuation:{}},
    /** Return services from tool plugin dependencies from the test context. */
    get(name){return this[name];},
  };
  await apply(context, {serviceConfig:config});
  return {requests, state, tools, tool:tools.get('benchforge_scene_preflight'),evidence:tools.get('benchforge_scene_evidence')};
}

test('registered layout sends task targets and Qwen routing context to the service', async t => {
  const {requests, state, tools} = await fixture(t);
  const layout = tools.get('benchforge_layout');
  const args = {name:'Connected rooms', description:'Keep the doorway and path visible.',
    plan_path:'/workspace/operations/s1/plan.json', scene_design_id:'connected_rooms',
    layout:{mode:'generate', prompt:'Two rooms through one doorway',
      capability_targets:['Doorway connectivity and path visibility']}};
  const agent = {session:{id:'layout-session',
    requestHeader:() => ({config:{provider:'qwen-route', model:'qwen-fixture'}})}};
  state.reply = {run_id:'sf_layout', state:'accepted', workflow:'layout'};
  const reply = await layout.execute(args, {signal:new AbortController().signal, agent, callId:'test-call'});
  assert.equal(reply.run_id, 'sf_layout');
  assert.deepEqual(requests, [{route:'/layout', body:{...args,
    request_key:'dsh:layout-session:test-call',
    context:{review_provider:'qwen-route', review_model:'qwen-fixture'},
  }}]);
});

test('registered evidence pages preserve task metadata and strip presentation parameters from HTTP',async t=>{
  const {requests,state,evidence}=await fixture(t);
  state.reply={task_id:'sf_one',state:'FAILED_FINAL',revision:0,data:{issues:Array.from({length:60},(_,i)=>'issue '+i)}};
  const args={task_id:'sf_one',file:'scene_review.json',json_pointer:'/issues',offset:20,limit:5};
  const value=await evidence.execute(args,{signal:new AbortController().signal});
  const rendered=JSON.parse(evidence.output.render(args,value)[0].text);
  assert.equal(rendered.task_id,'sf_one');
  assert.equal(rendered.state,'FAILED_FINAL');
  assert.deepEqual(rendered.data,state.reply.data.issues.slice(20,25));
  assert.equal(rendered.report_view.next_offset,25);
  assert.deepEqual(requests[0].body,{task_id:'sf_one',file:'scene_review.json'});
});

/** Generate scenario diagnostics with numerous blocking issues, verifying the complete issue list and preview trimming behavior. */
function report() {
  const issues = Array.from({length:80}, (_, index) => ({
    id:'issue_' + index, code:'missing_support', path:'/objects/' + index + '/support',
    message:'Missing parent ' + index, severity:'error', blocking:true,
  }));
  return {schema:'benchforge.scene-diagnostics/v1', passed:false, status:'blocked',
    issues, skipped_checks:[{check:'geometry', path:'/objects/0', status:'not_evaluated'}],
    repair_groups:[{issue_ids:issues.map(row => row.id), object_ids:['related']}],
    report_path:'/artifacts/scene_preflights/fixture/scene_preflight.json',
    program_snapshot_path:'/artifacts/scene_preflights/fixture/program.json',
    geometry_preview:{objects:[]}, checked:[]};
}

test('preflight preserves every diagnostic and forwards mode through the registered tool', /** Verify the specific boundaries of BenchForge tool and host integration for this case, completing setup, invocation, and result assertions. Case: preflight preserves every diagnostic and forwards mode through the registered tool. */ async t => {
  const {requests, state, tool} = await fixture(t);
  state.reply = report();
  assert.equal(tool.isConcurrencySafe({scene_program_path:'/workspace/scene.json'}), true);
  const value = await tool.execute({scene_program_path:'/workspace/scene.json'},
    {signal:new AbortController().signal});
  assert.deepEqual(validateJsonSchemaValue(tool.output.schema, value, ''), []);
  const overviewText = tool.output.render({}, value)[0].text;
  const overview = JSON.parse(overviewText);
  assert.ok(overviewText.length < 8192);
  assert.equal(overview.report_view.complete, false);
  assert.equal(overview.passed, false);
  assert.equal(overview.report_path, state.reply.report_path);
  assert.equal(overview.issues.total, 80);
  const visible = JSON.parse(tool.output.render({detail:true}, value)[0].text);
  assert.deepEqual(visible.issues, state.reply.issues);
  assert.deepEqual(visible.repair_groups, state.reply.repair_groups);
  assert.deepEqual(visible.skipped_checks, state.reply.skipped_checks);
  assert.equal(visible.geometry_preview, undefined);
  assert.deepEqual(value, state.reply);
  assert.deepEqual(requests, [{route:'/scene-preflight',
    body:{scene_program_path:'/workspace/scene.json', execution_mode:'production'}}]);
});

test('preflight keeps its result when a display pointer is absent', async t => {
  const {requests, state, tool} = await fixture(t);
  state.reply = report();
  const args = {scene_program_path:'/workspace/scene.json', json_pointer:'/warnings', detail:true};
  const value = await tool.execute(args, {signal:new AbortController().signal});
  const render = options => JSON.parse(tool.output.render(options, value)[0].text);
  const missing = render(args);
  assert.equal(missing.report_path, state.reply.report_path);
  assert.equal(missing.passed, false);
  assert.equal(missing.blocking_total, state.reply.issues.length);
  assert.equal(missing.selection_error.json_pointer, '/warnings');
  assert.match(missing.selection_error.detail, /Available fields/);
  assert.deepEqual(render({...args, json_pointer:'/'}), render({...args, json_pointer:''}));
  assert.deepEqual(render({...args, json_pointer:'/geometry_preview'}).data, state.reply.geometry_preview);
  assert.deepEqual(requests, [{route:'/scene-preflight',
    body:{scene_program_path:'/workspace/scene.json', execution_mode:'production'}}]);
});

test('HTTP rejection retains the full report instead of only the bounded detail', /** Verify the specific boundaries of BenchForge tool and host integration for this case, completing setup, invocation, and result assertions. Case: HTTP rejection retains the full report instead of only the bounded detail. */ async t => {
  const {state, tool} = await fixture(t);
  state.status = 400;
  state.reply = {code:'scene_preflight_failed', detail:'summary', preflight:report()};
  await assert.rejects(tool.execute({scene_program_path:'/workspace/scene.json'},
    {signal:new AbortController().signal}), error => {
    assert.ok(error instanceof HarnessError);
    assert.equal(error.code, 'scene_preflight_failed');
    assert.deepEqual(error.response.preflight, state.reply.preflight);
    assert.match(error.message, /Missing parent 79/);
    return true;
  });
});

test('capture and retry rejection expose the same structured history to DSH', async t => {
  const {state, tools, requests} = await fixture(t);
  const code = 'S2_CAPTURE_BUDGET_EXHAUSTED';
  const budget = {scene_id:'room',scene_key:'frozen-room',limit:10,used:81,remaining:0,
    evidence:[{task_id:'sf_room.scene0',revision:2,token:'token',accepted:true,captured:true}]};
  state.status = 400;
  state.reply = {code, detail:'summary', issues:[{code,capture_budget:budget}]};
  for (const [name,args] of [
    ['benchforge_capture',{scene_program_path:'/workspace/scene.json'}],
    ['benchforge_retry',{task_id:'sf_room.scene0',capture_mode:'restart'}],
  ]) {
    await assert.rejects(tools.get(name).execute(args, {callId:'fixture-call',agent:{session:{id:'fixture-session'}},
      signal:new AbortController().signal}), error => {
      assert.ok(error instanceof HarnessError);
      assert.equal(error.code, code);
      assert.deepEqual(JSON.parse(error.message).issues[0].capture_budget, budget);
      return true;
    });
  }
  assert.deepEqual(requests.map(row=>row.route), ['/capture','/retry']);
});

test('layout, capture and retry forward the active parent model chosen by DSH', async t => {
  const {state, tools, requests} = await fixture(t);
  state.status = 400;
  state.reply = {error:'fixture rejection'};
  const parent = {
    session:{requestHeader:() => ({config:{provider:'sol-route',model:'sol',reasoningEffort:'max'}})},
    options:{provider:'default-provider',model:'qwen'},
  };
  const agent = {
    session:{id:'child',header:{parentSession:'parent'}},
    ctx:{get:() => new Map([['parent',parent]])},
    options:{provider:'child-provider',model:'child-model'},
  };
  for (const [name,args] of [
    ['benchforge_layout',{name:'room',description:'A table with a mug'}],
    ['benchforge_capture',{scene_program_path:'/workspace/scene.json'}],
    ['benchforge_retry',{task_id:'sf_room.scene0'}],
  ]) {
    await assert.rejects(tools.get(name).execute(args, {callId:'fixture-call',agent,
      signal:new AbortController().signal}), /fixture rejection/);
  }
  assert.deepEqual(requests.map(row => row.body.context), Array(3).fill({
    review_provider:'sol-route',review_model:'sol',review_effort:'max',
  }));
});

test('cancellation reaches the request without starting a capture', /** Verify the specific boundaries of BenchForge tool and host integration for this case, completing setup, invocation, and result assertions. Case: cancellation reaches the request without starting a capture. */ async t => {
  const {requests, tool} = await fixture(t);
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(tool.execute({scene_program_path:'/workspace/scene.json'},
    {signal:controller.signal}), {name:'AbortError'});
  assert.deepEqual(requests, []);
});

test('pending user review permits static preflight while still blocking capture', /** Verify the specific boundaries of BenchForge tool and host integration for this case, completing setup, invocation, and result assertions. Case: pending user review permits static preflight while still blocking capture. */ () => {
  const waiting = {state:'waiting_user', stage:'S1'};
  assert.equal(reviewDenial({name:'benchforge_scene_preflight'}, waiting, '/workspace'), undefined);
  assert.ok(reviewDenial({name:'benchforge_capture'}, waiting, '/workspace'));
});

test('first-build review keeps both SAM3 receipts and the authored IDs through the service call', async t => {
  const {requests, state, tools} = await fixture(t);
  const review = tools.get('benchforge_first_build_review');
  const args = {
    design_task_id:'sf_design.scene1', first_build_manifest_path:'/workspace/first_build/manifest.json',
    reference_sam_task_id:'sf_reference.scene1', render_sam_task_id:'sf_render.scene1',
    defects:[{object_id:'gauge', reason:'The first render lacks the visible dial recess.'}],
  };
  state.reply = {review_id:'review-fixture', approved_refinements:{}};
  assert.deepEqual(await review.execute(args, {signal:new AbortController().signal}), state.reply);
  assert.deepEqual(requests, [{route:'/scene/first-build-review',body:args}]);
});


test('task-code submissions keep host retry identity and artifact cursors across calls', async t => {
  const {requests, state, tools} = await fixture(t);
  const tool = tools.get('benchforge_task_code');
  const exec = {signal:new AbortController().signal, agent:{session:{id:'task-session'}}, callId:'same-call'};
  state.reply = {job_id:'task-code-' + 'a'.repeat(32), state:'running'};
  await tool.execute({action:'submit', code:'print(1)'}, exec);
  assert.deepEqual(requests.at(-1).body, {
    action:'submit', code:'print(1)', request_key:'dsh:task-session:same-call',
  });
  const {runWithAccessScope} = await import('../../access/context.mjs');
  const args = {action:'artifacts', call_id:'code_' + 'b'.repeat(12), cursor:'page-two', limit:25};
  state.reply = {call_id:args.call_id, workspace_path:'/workspace/tasks/scene-preview/work', artifacts:[],
                 next_cursor:null, has_more:false};
  await runWithAccessScope({scene_assignment:{design_id:'room'}}, () => tool.execute(args, exec));
  assert.deepEqual(requests.at(-1).body, args);
});

test('candidate screening crosses the tool boundary without execution arguments', async t => {
  const {requests, state, tools} = await fixture(t);
  const tool = tools.get('benchforge_task_code');
  const {runWithAccessScope} = await import('../../access/context.mjs');
  const args = {action:'screen', evidence:'/workspace/candidates.jsonl', plan:'/workspace/plan-copy.json', offset:200, limit:100};
  state.reply = {schema:'benchforge.candidate-screen/v1', state:'screened', keep_records:[201]};
  const exec = {signal:new AbortController().signal, agent:{session:{id:'candidate-session'}}, callId:'screen'};
  const result = await runWithAccessScope({scene_assignment:{design_id:'room'}}, () => tool.execute(args, exec));
  assert.deepEqual(requests.at(-1), {route:'/task-code',body:args});
  assert.equal(result.state, 'screened');
});

test('read operations ignore a transport key and reject incompatible requests locally', async t => {
  const {requests, state, tools} = await fixture(t);
  const task = tools.get('benchforge_task_code');
  const exec = {signal:new AbortController().signal, agent:{session:{id:'scene-reader'}}, callId:'projection'};
  const args = {action:'project', task_id:'sf_x.scene0', revision:0, views:[3], object_ids:['box-1']};
  const calls = requests.length;
  await assert.rejects(async () => task.execute({...args, object_ids:['*']}, exec), /view_3.json/);
  await assert.rejects(async () => task.execute({...args, views:[]}, exec), /view_indices/);
  await assert.rejects(async () => task.execute({action:'screen', evidence:'a', code:'x'}, exec), /Remove code/);
  assert.equal(requests.length, calls);
  state.reply = {views:[]};
  await task.execute({...args,request_key:'read-only'},exec);
  assert.deepEqual(requests.at(-1).body, args);
  const screen = {action:'screen', evidence:'candidates.jsonl'};
  await task.execute({...screen, request_key:'screen-key'},exec);
  assert.deepEqual(requests.at(-1).body,screen);
});
