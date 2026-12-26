import {test} from 'node:test';
import assert from 'node:assert/strict';
import {zstdCompressSync} from 'node:zlib';
import {decodeArchive, offloadMissingArchiveImages, relocate} from './archive.mjs';

test('decodes and validates a current-format example archive', /** Verify the specific boundaries of example resource import and workbench recovery in this use case, completing preparation, invocation, and result assertions. Use case: decodes and validates a current-format example archive. */ () => {
  const header = {type: 'session', version: 4, id: 'session-example-test', createdAt: 1,
    cwd: '/old/workspace', isSeeded: false, delegationDepth: 0, agentPreset: 'standard'};
  const event = {type: 'permission/preset', seq: 0, time: 2, data: {preset: 'workspace-write'}};
  const bytes = Buffer.concat([zstdCompressSync(Buffer.from(JSON.stringify(header) + '\n')),
    zstdCompressSync(Buffer.from(JSON.stringify(event) + '\n'))]);
  const result = decodeArchive(bytes);
  assert.equal(result.header.id, header.id);
  assert.deepEqual(result.events, [event]);
});

test('relocates archived paths without changing longer path prefixes', /** Verify the specific boundaries of example resource import and workbench recovery in this use case, completing preparation, invocation, and result assertions. Use case: relocates archived paths without changing longer path prefixes. */ () => {
  const source = '/old/workspace';
  assert.equal(relocate(`${source}/a.json ${source}-backup`, [source], '/new/workspace'),
    '/new/workspace/a.json /old/workspace-backup');
  assert.deepEqual(relocate({path: source + '/scene.json'}, [source], '/new/workspace'),
    {path: '/new/workspace/scene.json'});
});


test('only unavailable image occurrences in the imported prefix are offloaded', async () => {
  const image = (attachment, offloaded = false) => ({type: 'image', attachment, offloaded});
  const events = new Map([
    [3, {type: 'tool/result', content: [image('already', true), {type: 'text'}, image('present'), image('missing')]}],
    [7, {type: 'user/message', content: [image('new-missing')]}],
  ]);
  const reads = [], writes = [];
  const attachmentError = Object.assign(new Error('missing'), {code: 'ATTACHMENT_NOT_FOUND'});
  const attachments = {
    isAttachmentError: error => error === attachmentError,
    readImage: async ref => {
      reads.push(ref);
      if (ref === 'missing') throw attachmentError;
    },
  };
  const session = {
    surface: {nodes: [3, 7]},
    eventAt: seq => events.get(seq),
    deriveEventMessage: event => event,
    append: (type, data) => writes.push({type, data}),
  };
  assert.equal(await offloadMissingArchiveImages(session, attachments, 7), 1);
  assert.deepEqual(reads, ['present', 'missing']);
  assert.deepEqual(writes, [{type: 'image/offload', data: {targets: [{seq: 3, imageIndexes: [2]}]}}]);
  attachments.readImage = async () => { throw new Error('corrupt'); };
  await assert.rejects(offloadMissingArchiveImages(session, attachments, 7), /corrupt/);
  assert.equal(writes.length, 1);
});
