import {test} from 'node:test';
import assert from 'node:assert/strict';
import PostgresSessionQuery from './session_query.mjs';

/** Construct session query instances without a real database; provide controllable index generations and paginated service responses. */
function provider() {
  const value = Object.create(PostgresSessionQuery.prototype);
  Object.assign(value, {lifetime: new AbortController(), queue: Promise.resolve(), hostId: 'a'.repeat(64), generation: 'v1'});
  value.filterSessions = /** Return only the single session authorized by the fixture, verifying that search requests do not expand the scope. */ async () => [{header: {id: 'session-a'}, sources: ['live']}];
  value.synchronize = /** Return the index generation currently specified by the test. */ async () => value.generation;
  value.client = /** Record the search parameters sent to the service and generate deterministic paginated responses based on offsets. */ async () => async (_route, args) => {
    value.last = args;
    return {items: [{sessionId: 'session-a', seq: args.offset}], hasMore: args.offset === 0};
  };
  return value;
}

test('search pagination is bound to request and indexed generation', /** Verify the specific boundaries of session search pagination and index generation in this use case, completing preparation, invocation, and result assertions. Use case: search pagination is bound to request and indexed generation. */ async () => {
  const query = provider(), request = {sessionId: 'session-a', query: 'Scene', limit: 1};
  const first = await query.searchEvents(request);
  assert.equal(first.session.id, 'session-a');
  assert.equal((await query.searchEvents({...request, cursor: first.nextCursor})).items[0].seq, 1);
  query.generation = 'v2';
  await assert.rejects(query.searchEvents({...request, cursor: first.nextCursor}), {code: 'SESSION_QUERY_STALE_CURSOR'});
  await assert.rejects(query.searchEvents({...request, query: 'Other', cursor: first.nextCursor}), {code: 'SESSION_QUERY_INVALID_CURSOR'});
});

test('search validates limits, query and official inclusive filters', /** Verify the specific boundaries of session search pagination and index generation in this use case, completing preparation, invocation, and result assertions. Use case: search validates limits, query and official inclusive filters. */ async () => {
  const query = provider();
  await assert.rejects(query.searchSessions({query: 'x', limit: 0}), {code: 'SESSION_QUERY_INVALID_LIMIT'});
  await assert.rejects(query.searchSessions({query: 3}), {code: 'SESSION_QUERY_INVALID_QUERY'});
  const page = await query.searchSessions({query: 'Scene', eventFilters: [{kind: 'seq', from: 1, to: 4}]});
  assert.deepEqual(query.last.filters, [{kind: 'seq', from: 1, to: 4}]);
  assert.equal(page.items[0].bestMatch.sessionId, 'session-a');
});

test('queued search cancels immediately without waiting for previous search', /** Verify the specific boundaries of session search pagination and index generation in this use case, completing preparation, invocation, and result assertions. Use case: queued search cancels immediately without waiting for previous search. */ async () => {
  const query = provider(), pending = Promise.withResolvers(), abort = new AbortController();
  query.queue = pending.promise;
  const call = query.searchSessions({query: 'Scene'}, {signal: abort.signal});
  abort.abort();
  await assert.rejects(call, {code: 'SESSION_QUERY_ABORTED'});
  pending.resolve();
  await query.queue;
  assert.equal(query.last, undefined);
});

test('incremental indexing updates shadowed history and removes rewritten documents', async () => {
  const query = Object.create(PostgresSessionQuery.prototype);
  const records = [{header: {id: 'session-a'}}], calls = [];
  let events = [{seq: 0, time: 1, type: 'user/message', surfaceOp: 'append',
    data: {id: 'one', source: {kind: 'user'}, content: [{type: 'text', text: 'original'}]}}];
  const live = {seq: 1};
  Object.assign(query, {revisions: new Map(), documents: new Map(),
    owner: {sessions: new Map([['session-a', live]])}});
  query.client = async () => async (route, args) => calls.push({route, args});
  query.observeSession = async () => ({header: {id: 'session-a'}, source: 'live',
    cursor: live.seq - 1, events, [Symbol.dispose]() {}});
  await query.synchronize(records, new AbortController().signal);
  assert.equal(calls[0].args.documents.length, 1);
  assert.equal(calls[0].args.incremental, undefined);
  events = [...events, {seq: 1, time: 2, type: 'user/message',
    surfaceOp: {op: 'replace', startSeq: 0, endSeq: 0}, sourceEventSeqs: [0],
    data: {id: 'two', source: {kind: 'user'}, content: [{type: 'text', text: 'replacement'}]}}];
  live.seq = 2;
  await query.synchronize(records, new AbortController().signal);
  assert.deepEqual(calls[1].args.documents.map(row => [row.seq, row.surface]),
    [[0, 'shadowed'], [1, 'current']]);
  assert.equal(calls[1].args.incremental, true);
  events = [];
  live.seq = 0;
  await query.synchronize(records, new AbortController().signal);
  assert.deepEqual(calls[2].args.removed_seqs, [0, 1]);
  assert.deepEqual(calls[2].args.documents, []);
});

test('maintenance reindex uses native filters and returns remaining IDs without starting Agents', async () => {
  const query = provider();
  let selected, synchronized;
  query.filterSessions = async filters => {
    selected = filters;
    return ['session-a', 'session-b'].map(id => ({header: {id}}));
  };
  query.synchronize = async records => { synchronized = records.map(row => row.header.id); };
  const result = await query.rebuildIndex({sessionIds: ['session-a', 'session-b'], limit: 1});
  assert.deepEqual(selected, [{kind: 'id', values: ['session-a', 'session-b']}]);
  assert.deepEqual(synchronized, ['session-a']);
  assert.deepEqual(result.remaining_session_ids, ['session-b']);
});
