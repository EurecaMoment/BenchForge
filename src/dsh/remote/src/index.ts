import {Service, type Context} from '@deepseek-ai/cordis';
import type {} from '@deepseek-ai/dsh-api-gateway';
import {Remote, RemoteError, bindTypertRemote} from '@deepseek-ai/dsh-typert-protocol';
import type {ConversationProducts, JsonValue, ProductsQuery, ReadQuery, WriteQuery} from './types.js';
import type {StageReviewQuery, StageReviewResult, ProgressQuery, ProgressResult,
  SceneArtifactsQuery, SceneArtifactsResult} from './types.js';

type WorkbenchDispatch = (url: URL, input: {
  method: 'GET' | 'POST';
  signal: AbortSignal;
  headers: Headers;
  text: () => Promise<string>;
}) => Promise<JsonValue>;

declare module '@deepseek-ai/cordis' {
  interface Context {
    benchforgeWorkbench: WorkbenchRemote;
  }
}

export class WorkbenchRemote {
  readonly typertRemote = bindTypertRemote(this, 'benchforgeWorkbench');

  // Cordis binds the invocation Context when the Gateway gets the service.
  private readonly [Service.tracker] = {property: 'ctx'};
  declare private readonly ctx: Context;

  /** Save workbench distribution interfaces for reuse by authenticated native remote methods. */
  constructor(private readonly dispatch: WorkbenchDispatch) {}

  /** Forward native remote read requests and cancellation signals to the workbench dispatcher. */
  @Remote
  read(query: ReadQuery, signal: AbortSignal): Promise<JsonValue> {
    return this.call('GET', query, undefined, signal);
  }

  /** Hand off native remote write requests, request bodies, and cancellation signals to the workbench dispatcher. */
  @Remote
  write(query: WriteQuery, body: JsonValue, signal: AbortSignal): Promise<JsonValue> {
    return this.call('POST', query, body, signal);
  }

  /** Reads the structured artifact list for the current session. */
  @Remote
  async products(query: ProductsQuery, signal: AbortSignal): Promise<ConversationProducts> {
    return await this.call('GET', {view: 'products', ...query}, undefined, signal) as unknown as ConversationProducts;
  }

  /** Read phase review results and verify that status and continue-execution flags conform to conventions. */
  @Remote
  async stageReview(query: StageReviewQuery, signal: AbortSignal): Promise<StageReviewResult> {
    const result = await this.call('GET', {view: 'stage_review', ...query}, undefined, signal);
    if (!result || typeof result !== 'object' || Array.isArray(result) ||
        typeof result.state !== 'string' || typeof result.can_continue !== 'boolean') {
      throw new Error('Invalid stage review response');
    }
    return result as unknown as StageReviewResult;
  }

  /** Read production progress and check operation, pipeline, and snapshot time fields. */
  @Remote
  async progress(query: ProgressQuery, signal: AbortSignal): Promise<ProgressResult> {
    const result = await this.call('GET', {view: 'progress', ...query}, undefined, signal);
    if (!result || typeof result !== 'object' || Array.isArray(result) ||
        !Array.isArray(result.operations) || !Array.isArray(result.pipelines) || typeof result.snapshot_at !== 'string') {
      throw new Error('Invalid progress response');
    }
    return result as unknown as ProgressResult;
  }

  /** Read scene stage artifacts and validate the returned entry set. */
  @Remote
  async sceneArtifacts(query: SceneArtifactsQuery, signal: AbortSignal): Promise<SceneArtifactsResult> {
    const result = await this.call('GET', {view: 'stage_artifacts', ...query}, undefined, signal);
    if (!result || typeof result !== 'object' || Array.isArray(result) || !Array.isArray(result.items)) {
      throw new Error('Invalid scene artifact response');
    }
    return result as unknown as SceneArtifactsResult;
  }

  /** Restrict workbench access to host owners; convert query parameters and request bodies into unified dispatch requests. */
  private async call(method: 'GET' | 'POST', query: Record<string, string>, body: JsonValue | undefined, signal: AbortSignal) {
    if (this.ctx.invocation?.peer.principal.kind !== 'owner') {
      throw new RemoteError('gateway/bad-request', 'Workbench access requires the host owner', {});
    }
    const url = new URL('http://benchforge.invalid');
    url.search = new URLSearchParams(query).toString();
    return this.dispatch(url, {
      method, signal, headers: new Headers(), /** Serialize native remote request bodies into JSON text required by the dispatcher. */ text: async () => JSON.stringify(body),
    });
  }
}
