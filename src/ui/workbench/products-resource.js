import {sameSnapshot} from './record-snapshot.js';
import {isSessionId} from '../../dsh/production/identities.mjs';
/** Wait for the next resource refresh interval; immediately cancel the wait and clean up timers and listeners upon cancellation. */
const waitForRefresh = (signal, delay) => new Promise((resolve) => {
  /** End refresh waiting, remove the current timer, and cancel event listeners. */
  const finish = () => {
    clearTimeout(timer);
    signal.removeEventListener('abort', finish);
    resolve();
  };
  const timer = setTimeout(finish, delay);
  signal.addEventListener('abort', finish, {once: true});
  if (signal.aborted) finish();
});


/** Suspend a retained resource while its browser document is hidden. */
const waitForVisible = signal => {
  if (typeof document === 'undefined' || document.visibilityState !== 'hidden' || signal.aborted)
    return Promise.resolve();
  return new Promise(resolve => {
    const finish = () => {
      if (!signal.aborted && document.visibilityState === 'hidden') return;
      document.removeEventListener('visibilitychange', finish);
      signal.removeEventListener('abort', finish);
      resolve();
    };
    document.addEventListener('visibilitychange', finish);
    signal.addEventListener('abort', finish, {once: true});
    finish();
  });
};

/** Convert resource read exceptions into unified displayable failure results. */
function failure(error) {
  return {ok: false, error: {message: error?.message || 'Conversation products are unavailable'}};
}

/** The client resource owns refresh and cancellation; UI components only subscribe. */
/** Create a session artifact resource provider that continuously refreshes and terminates reads upon cancellation. */
export function createProductsResource(remote) {
  return {
    protocol: 'benchforge-workbench',
    /** Validate session identity in resource addresses, output artifact snapshots or readable errors in order, and wait for the next refresh. */
    async *open(address, {signal}) {
      let query;
      try {
        const url = new URL(address);
        const segments = url.pathname.split('/');
        const [, resource, sessionId] = segments;
        if (url.protocol !== 'dsh-resource:' || url.host !== 'benchforge-workbench'
            || segments.length !== 3 || resource !== 'products' || !isSessionId(sessionId)) {
          yield failure(new Error('Conversation products address is invalid'));
          return;
        }
        query = {session_id: sessionId, workspace_path: url.searchParams.get('workspace_path') || ''};
      } catch (error) {
        yield failure(error);
        return;
      }
      let previous;
      while (!signal.aborted) {
        await waitForVisible(signal);
        if (signal.aborted) return;
        let result;
        try {result = await remote.benchforgeWorkbench.products(query, signal);}
        catch (error) {
          if (signal.aborted) return;
          result = failure(error);
        }
        if (!sameSnapshot(previous, result)) {previous = result; yield result;}
        await waitForRefresh(signal, 4000);
      }
    },
  };
}

/** Generate stable native resource addresses for valid sessions and workspaces, returning empty addresses when ownership information is missing. */
export function productsResourceAddress(sessionId, workspacePath) {
  if (typeof sessionId !== 'string' || !isSessionId(sessionId)
      || typeof workspacePath !== 'string' || !workspacePath) return '';
  const query = new URLSearchParams({workspace_path: workspacePath});
  return `dsh-resource://benchforge-workbench/products/${encodeURIComponent(sessionId)}?${query}`;
}
