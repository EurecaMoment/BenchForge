import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {runWithAccessScope} from '../../access/context.mjs';
import {apply} from './tools.mjs';
import {sealEpisode} from './template_episode_packet.mjs';

async function runtime(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'benchforge-review-play-'));
  const child = path.join(root, 'child');
  const parent = path.join(root, 'parent');
  await Promise.all([fs.mkdir(child), fs.mkdir(parent)]);
  t.after(() => fs.rm(root, {recursive: true, force: true}));
  const serviceConfig = path.join(root, 'service.json');
  const secret = 'local-review-fixture';
  await fs.writeFile(serviceConfig, JSON.stringify({
    service_url: 'http://127.0.0.1:1', operator_token_env: 'TEST_REVIEW_TOKEN',
  }));
  const tools = new Map();
  const calls = [];
  const cleanups = [];
  const ctx = {
    logger: () => console,
    agents: {list: () => []},
    get: name => name === 'launchEnvironment' ? new Map() : undefined,
    effect: effect => cleanups.push(effect()),
    on: () => {},
    tools: {register: tool => tools.set(tool.name, tool)},
    subprocess: {
      resolveExecutable: async () => 'fixture-python',
      spawn: request => {
        calls.push(request);
        return {
          done: Promise.resolve({exitCode: 0}),
          collected: {
            stdout: {readFrom: () => ({text: '{"state":"awaiting_action"}', lossy: false})},
            stderr: {readFrom: () => ({text: '', lossy: false})},
          },
          terminate: () => {},
          waitForExit: async () => true,
        };
      },
    },
  };
  await apply(ctx, {includeTools: [], serviceConfig,
    environment: {TEST_REVIEW_TOKEN: secret, PYTHONPATH: path.join(root, 'trusted')}});
  t.after(async () => {for (const cleanup of cleanups) await cleanup();});
  const scope = {host_id: 'host', owner_id: 'owner', session_id: 'reviewer',
    workspace_id: 'child-workspace', root_path: child, root_generation: 1, policy_epoch: 1};
  const reviewScope = {...scope, session_id: 'parent', workspace_id: 'parent-workspace', root_path: parent};
  const agent = {id: 'reviewer', session: {header: {id: 'reviewer', origin: 'subagent', cwd: child}}};
  const invoke = packet => runWithAccessScope(scope, () => tools.get('benchforge_template_play').execute({
    token: sealEpisode(packet, secret, scope), actions: [], step_index: 3,
    expected_state_version: 7, answers: {where: 'left'},
  }, {agent, signal: new AbortController().signal}));
  return {scope, reviewScope, invoke, calls, child, parent, tools, agent, ctx, secret};
}

test('native independent review invokes Python under the frozen parent scope and carries typed answers', async t => {
  const f = await runtime(t);
  const packet = {retained_interaction: {schema: 'retained'}, review_scope: f.reviewScope,
    execution_id: 'quality-review-frozen', template: {id: 'C82-T01'}};
  assert.equal((await f.invoke(packet)).state, 'awaiting_action');
  assert.equal(f.calls.length, 1);
  const request = f.calls[0];
  assert.equal(request.argv[request.argv.indexOf('--workspace') + 1], f.reviewScope.root_path);
  const input = JSON.parse(request.stdio.stdin.data);
  assert.equal(input.packet.execution_id, 'quality-review-frozen');
  assert.deepEqual(input.answers, {where: 'left'});
  assert.equal(input.step_index, 3);
  assert.equal(input.expected_state_version, 7);
  const identity = JSON.parse(Buffer.from(request.env.BENCHFORGE_ACCESS_TICKET.split('.')[0], 'base64url'));
  assert.equal(identity.workspace_id, f.reviewScope.workspace_id);
  assert.equal(identity.session_id, f.reviewScope.session_id);
  assert.equal(identity.root_path, f.reviewScope.root_path);
});

test('review delegation validates the frozen host, owner and native execution before spawning', async t => {
  const f = await runtime(t);
  for (const changes of [
    {review_scope: {...f.reviewScope, host_id: 'different-host'}},
    {review_scope: {...f.reviewScope, owner_id: 'different-owner'}},
    {execution_id: 'different-execution'},
  ]) {
    await assert.rejects(f.invoke({retained_interaction: {schema: 'retained'},
      review_scope: f.reviewScope, execution_id: 'quality-review-frozen', ...changes}),
    /delegation does not match/);
  }
  assert.equal(f.calls.length, 0);
});

test('symbolic review keeps the independent reviewer workspace', async t => {
  const f = await runtime(t);
  await f.invoke({template: {id: 'composed'}, observation: {visible: true}});
  const request = f.calls[0];
  assert.equal(request.argv[request.argv.indexOf('--workspace') + 1], f.child);
  const identity = JSON.parse(Buffer.from(request.env.BENCHFORGE_ACCESS_TICKET.split('.')[0], 'base64url'));
  assert.equal(identity.session_id, f.scope.session_id);
});

test('assigned playback requires a unique, parent-granted, sealed review snapshot in the current child', async t => {
  const {scope, child, parent, tools, agent, ctx, secret, calls} = await runtime(t);
  const task = path.join('synthesis', 'item-quality-' + 'a'.repeat(32));
  await fs.mkdir(path.join(child, task), {recursive: true});
  const snapshot = path.join(path.dirname(child), 'resources', 'reviewer');
  await fs.mkdir(snapshot, {recursive: true});
  const item = path.join(snapshot, 'item.json');
  agent.session.header.parentSession = 'producer';
  const grant = {kind: 'input', parentSessionId: 'producer', path: item, source: path.join(parent, task, 'item.json')};
  const binding = {rootPath: child, parentSessionId: 'producer', grants: [grant]};
  const access = {get: id => id === 'producer' ? {rootPath: parent} : binding};
  const get = ctx.get;
  ctx.get = name => name === 'benchforgeAccess' ? access : get(name);
  const invoke = (input, current = scope) => runWithAccessScope(current, () =>
    tools.get('benchforge_template_play').execute(input, {agent, signal: new AbortController().signal}));
  const play = (token, current) => invoke(token === undefined ? {actions: []} : {actions: [], token}, current);
  const episode = sealEpisode({template: {id: 'example'}}, secret, scope);
  const packet = {item_id: 'item', episode, attachments: []};
  await fs.writeFile(item, JSON.stringify(packet));
  assert.equal((await play('assigned')).state, 'awaiting_action');
  assert.equal((await play(undefined)).state, 'awaiting_action');
  await invoke({actions: ['north', {action: 'pick', id: 3}]});
  assert.deepEqual(JSON.parse(calls.at(-1).stdio.stdin.data).actions, [{action: 'north'}, {action: 'pick', id: 3}]);
  await invoke({actions: [], prefixes: [['east'], [{action: 'north'}, 'STOP']]});
  assert.deepEqual(JSON.parse(calls.at(-1).stdio.stdin.data).prefixes,
    [[{action: 'east'}], [{action: 'north'}, {action: 'STOP'}]]);
  await assert.rejects(invoke({actions: [42]}), /invalid arguments/i);
  await assert.rejects(play('invalid'), /Invalid or expired/);
  await assert.rejects(play('assigned', {...scope, session_id: 'other'}), /scope differs/);
  binding.grants = [grant, grant];
  await assert.rejects(play('assigned'), /exactly one/);
  binding.grants = [{...grant, parentSessionId: 'other'}];
  await assert.rejects(play('assigned'), /exactly one/);
  binding.grants = [grant];
  await fs.writeFile(item, JSON.stringify({...packet, episode: 'truncated'}));
  await assert.rejects(play('assigned'), /Invalid or expired/);
  assert.equal(calls.length, 4);
});
