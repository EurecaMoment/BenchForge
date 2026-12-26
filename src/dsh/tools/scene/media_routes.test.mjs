import assert from 'node:assert/strict';
import {mkdtemp, writeFile, rm} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {createSceneQueries} from './queries.mjs';
import {conversationProducts, openConversationArtifact} from '../../workbench/artifacts/files.mjs';

test('scene and conversation media obey the same single byte range contract', async t => {
  const directory = await mkdtemp(path.join(os.tmpdir(), 'benchforge-ranges-'));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const file = path.join(directory, 'media.mp4');
  await writeFile(file, 'abcdefgh');
  const roots = [{id: 'media', path: directory}], evidence = [
    {sessionId: 'session-test', revision: 1, files: [{path: file, source: 'present', seq: 1}]},
  ];
  const queries = createSceneQueries({workbenchUrl: () => '', pipelineSceneIds: () => []});
  const config = {productionConfig: '/test.json',
    _executePython: async () => ({stdout: JSON.stringify({source_path: file, content_type: 'video/mp4'})})};
  const url = new URL('http://local/api?view=stage_media&session_id=session-test&scene=sf_probe&task=sf_probe.scene0&revision=0&file=media.mp4');
  const products = await conversationProducts({sessionId: 'session-test', evidence, roots});
  for (const range of [null, 'bytes=0-', 'bytes=2-4', 'bytes=-4', 'bytes=40-', 'bytes=-0', 'bytes=9007199254740992-', 'bytes=0-1,3-4']) {
    const request = new Request(url, {headers: range ? {range} : {}});
    const scene = await queries.sceneMedia(config, roots, url, request);
    const artifact = await openConversationArtifact(products.items[0].id, {evidence, roots, request});
    assert.equal(scene.status, artifact.status, range);
    assert.equal(scene.headers.get('content-range'), artifact.headers.get('content-range'), range);
    assert.equal(await scene.text(), await artifact.text(), range);
  }
});

test('registered bare UUID scene reads retain their exact native identity', async () => {
  const calls = [], id = '123e4567-e89b-12d3-a456-426614174000';
  const queries = createSceneQueries({workbenchUrl: () => '', pipelineSceneIds: () => []});
  const config = {productionConfig: '/test.json', _libraryCache: new Map(), _libraryQueue: new Map(),
    _executePython: async (_python, args) => {calls.push(args); return {stdout: JSON.stringify({selected: []})};}};
  await queries.sceneLibrary(config, [{path: '/workspace'}],
    new URL('http://local/api?view=scene_selection&session_id=' + id), new AbortController().signal);
  assert.ok(calls[0].includes(id));
  await assert.rejects(queries.sceneLibrary(config, [{path: '/workspace'}],
    new URL('http://local/api?view=scene_selection&session_id=' + id + ':'),
    new AbortController().signal), error => error.status === 403);
});
