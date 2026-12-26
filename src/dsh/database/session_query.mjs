import {createHash} from 'node:crypto';
import path from 'node:path';
import Schema from '@deepseek-ai/schemastery';
import {SessionQueryEngine, SessionQueryError, buildSessionEventSearchDocuments,
  materializeSessionEventResultFilters} from '@deepseek-ai/dsh-session-query';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {loadServiceConfig, createServiceClient} from '../tools/scene/service_client.mjs';
import {waitWithSignal} from '../runtime/cancellation.mjs';

/** Compute SHA-256 digests for serializable identities or content to generate stable host or index identifiers. */
const digest = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');
/** Construct a service exception with a session query error code. */
const failure = (message, code) => new SessionQueryError(message, 'SESSION_QUERY_' + code);

/** Official exact-read/restore behavior with a PostgreSQL search read model. */
export default class PostgresSessionQuery extends SessionQueryEngine {
  static inject = ['sessions', 'sessionPersistence'];
  static Config = Schema.object({productionConfig: Schema.string().required()});

  /** Establish a database session query service, holding host identity, index version, and unified cancellation lifetime. */
  constructor(ctx, config) {
    super(ctx);
    this.owner = ctx;
    this.revisions = new Map();
    this.documents = new Map();
    this.queue = Promise.resolve();
    this.lifetime = new AbortController();
    ctx.effect(() => () => this.lifetime.abort(), 'postgres-session-query');
    const environment = launchEnvironmentOf(ctx);
    this.hostId = digest(environment.get('DSH_HOME')?.value || path.resolve(config.productionConfig));
    this.client = /** Establish backend service clients on demand; clear the cache after connection failure to allow subsequent retries. */ () => this.service ||= loadServiceConfig(config.productionConfig, {
      /** Parse service config references from environment snapshot saved at host startup. */
      getEnvironmentValue: name => environment.get(name)?.value,
    }).then(createServiceClient).catch(error => { this.service = null; throw error; });
  }

  /** Rebuild event search documents only for sessions with version changes, recording the immutable observation version actually indexed. */
  async synchronize(records, signal) {
    const service = await this.client(), versions = [];
    for (const record of records) {
      signal.throwIfAborted();
      const id = record.header.id, live = this.owner.sessions.get(id);
      const revision = live ? 'live:' + live.seq : JSON.stringify((await this.owner.sessionPersistence.stat(id))?.revision);
      if (this.revisions.get(id) !== revision) {
        const observation = await this.observeSession(id, {signal, projectionMode: 'none'});
        try {
          const documents = buildSessionEventSearchDocuments(id, observation.events);
          // Fold the complete native surface so replacements also update earlier
          // sequences. Transfer only changed search documents after the first cut.
          const prior = this.documents.get(id);
          const next = new Map(documents.map(row => [row.seq, JSON.stringify(row)]));
          const changed = prior ? documents.filter(row => prior.get(row.seq) !== next.get(row.seq)) : documents;
          const removed = prior ? [...prior.keys()].filter(seq => !next.has(seq)) : [];
          if (!prior || changed.length || removed.length)
            await service('/session-search/replace', {host_id: this.hostId, session_id: id,
              documents: changed, ...(prior ? {incremental: true, removed_seqs: removed} : {})}, signal);
          this.documents.delete(id);
          this.documents.set(id, next);
          if (this.documents.size > 16) this.documents.delete(this.documents.keys().next().value);
          // Use the immutable cut actually indexed, never a later live revision.
          this.revisions.set(id, observation.source === 'live' ? 'live:' + (observation.cursor + 1) : JSON.stringify(observation.revision));
          record.header = structuredClone(observation.header);
        } finally { observation[Symbol.dispose](); }
      }
      versions.push([id, this.revisions.get(id)]);
    }
    return digest(versions.sort(([a], [b]) => a.localeCompare(b)));
  }

  /** Place index coordination and queries in the same serial generation; limit query duration and preserve native cancellation semantics. */
  async search(request, exec = {}, grouped) {
    const signal = AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(30000), ...(exec.signal ? [exec.signal] : [])]);
    // Keep reconcile + query as one generation. Callers can cancel even while queued.
    const task = this.queue.catch(() => {}).then(() => this.searchPage(request, signal, grouped));
    this.queue = task.catch(() => {});
    try { return await waitWithSignal(task, signal); }
    catch (error) {
      if (error instanceof SessionQueryError) throw error;
      throw new SessionQueryError(signal.aborted ? 'Session search cancelled or timed out' : 'PostgreSQL session search failed',
        signal.aborted ? 'SESSION_QUERY_ABORTED' : 'SESSION_QUERY_INDEX_FAILED', {cause: error});
    }
  }

  /** Validate queries and filter scopes, synchronize the authorized session's index, then read one page of search results. */
  async searchPage(request, signal, grouped) {
    signal.throwIfAborted();
    const query = typeof request.query === 'string' ? request.query.trim() : '', limit = request.limit ?? 30;
    if (typeof query !== 'string' || !query || query.length > 500) throw failure('Query must contain 1..500 characters', 'INVALID_QUERY');
    if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw failure('Limit must be between 1 and 100', 'INVALID_LIMIT');
    const filters = materializeSessionEventResultFilters(request.eventFilters || request.filters || []);
    if (filters.some(row => row.kind === 'text')) throw failure('Use query for text search', 'INVALID_FILTER');
    const records = await this.filterSessions(grouped ? request.sessionFilters || [] : [{kind: 'id', values: [request.sessionId]}], signal);
    if (!grouped && !records.length) throw failure('Session not found', 'SESSION_NOT_FOUND');
    const key = digest({...request, query, limit, cursor: undefined, grouped});
    let cursor;
    if (request.cursor) {
      try {
        cursor = JSON.parse(Buffer.from(request.cursor, 'base64url').toString());
        if (cursor.key !== key || !Number.isSafeInteger(cursor.offset) || cursor.offset < 0) throw Error();
      } catch { throw failure('Invalid search cursor', 'INVALID_CURSOR'); }
    }
    const generation = await this.synchronize(records, signal);
    if (cursor && cursor.generation !== generation) throw failure('Search corpus changed; restart this search', 'STALE_CURSOR');
    const offset = cursor?.offset || 0, service = await this.client();
    const result = await service('/session-search/query', {host_id: this.hostId,
      sessions: records.map(row => row.header.id), query, filters, grouped, offset, limit}, signal);
    const byId = new Map(records.map(row => [row.header.id, row]));
    return {
      items: grouped ? result.items.map(hit => ({...byId.get(hit.sessionId), bestMatch: hit})) : result.items,
      ...(!grouped ? {session: records[0].header} : {}),
      ...(result.hasMore ? {nextCursor: Buffer.from(JSON.stringify({key, generation, offset: offset + result.items.length})).toString('base64url')} : {}),
    };
  }

  /** Rebuild the read model from native logs without starting any Agent. */
  async rebuildIndex({sessionIds, limit = 25} = {}, exec = {}) {
    if (!Number.isInteger(limit) || limit < 1 || limit > 100)
      throw failure('Index batch limit must be between 1 and 100', 'INVALID_LIMIT');
    if (sessionIds !== undefined && (!Array.isArray(sessionIds) ||
        sessionIds.some(id => typeof id !== 'string') || new Set(sessionIds).size !== sessionIds.length))
      throw failure('Index sessions must be distinct native IDs', 'INVALID_FILTER');
    const signal = AbortSignal.any([this.lifetime.signal, ...(exec.signal ? [exec.signal] : [])]);
    const task = this.queue.catch(() => {}).then(async () => {
      signal.throwIfAborted();
      const records = await this.filterSessions(sessionIds ? [{kind: 'id', values: sessionIds}] : [], signal);
      const batch = records.slice(0, limit);
      await this.synchronize(batch, signal);
      return {indexed_sessions: batch.map(row => row.header.id),
        remaining_session_ids: records.slice(limit).map(row => row.header.id)};
    });
    this.queue = task.catch(() => {});
    return waitWithSignal(task, signal);
  }

  /** Execute session-grouped searches, reusing unified indexing and permission validation flows. */
  searchSessions(request, exec) { return this.search(request, exec, true); }
  /** Search specific session events, returning matches not aggregated by session. */
  searchEvents(request, exec) { return this.search(request, exec, false); }
}
