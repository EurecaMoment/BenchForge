import {sameSnapshot} from './record-snapshot.js';
/** Create native workbench request adapters, prioritizing typed remote interfaces and unifying read, write, and error handling. */
export function createWorkbenchRequest(remote) {
  return /** Select typed native remote read interfaces per view; use unified workbench write methods for writes and propagate cancellations. */ async (params, {body, signal} = {}) => {
    const query = Object.fromEntries(new URLSearchParams(params));
    const methods = {stage_review: 'stageReview', progress: 'progress', stage_artifacts: 'sceneArtifacts'};
    const method = methods[query.view];
    const {view: _view, ...typedQuery} = query;
    const result = body === undefined
      ? await (method ? remote.benchforgeWorkbench[method](typedQuery, signal) : remote.benchforgeWorkbench.read(query, signal))
      : await remote.benchforgeWorkbench.write(query, body, signal);
    if (!result.ok) {
      signal?.throwIfAborted();
      throw new Error(result.error.message);
    }
    if (query.view === 'scene_library' && Array.isArray(result.value.items)) {
      const items = result.value.items.map((row) => {
        const reference = row.diffusion_reference;
        if (!reference) return row;
        const media = new URLSearchParams({view: 'stage_media', library: '1', scene: row.run_id,
          session_id: query.session_id, task: row.task_id, revision: String(row.revision), file: reference.file});
        if (query.workspace_path) media.set('workspace_path', query.workspace_path);
        return {...row, diffusion_reference: {...reference, url: 'api/benchforge/workbench?' + media}};
      });
      return {...result.value, items};
    }
    return result.value;
  };
}

/** Create workbench queries and visibility hooks, unifying polling, cancellation, page recovery, and result state management. */
export function createApiHooks({React}) {
  /** Manage request data and refresh state by query key; update views only when data or error states change. */
  function useRecord(requestWorkbench, params, revision, interval = 0, active = true) {
    const key = params ? new URLSearchParams(params).toString() : '';
    const [record, setRecord] = React.useState({key: '', value: null, error: null, loading: false});
    const shouldPoll = typeof active === 'function' ? Boolean(active(record)) : Boolean(active);
    const shouldPollRef = React.useRef(shouldPoll);
    shouldPollRef.current = shouldPoll;
    const timerRef = React.useRef(null);
    const loadRef = React.useRef(null);

    React.useEffect(/** Manage single reads and periodic refreshes; cancel old requests on unmount or query changes. */ () => {
      if (!key) return;
      let stopped = false, controller, inFlight = false;
      const clearTimer = () => {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      };
      const schedule = () => {
        clearTimer();
        if (!stopped && interval && shouldPollRef.current && document.visibilityState !== 'hidden')
          timerRef.current = setTimeout(() => loadRef.current?.(), interval);
      };
      const load = async () => {
        if (stopped || inFlight) return;
        inFlight = true;
        controller = new AbortController();
        const deadline = setTimeout(() => controller.abort(), new URLSearchParams(key).get('view') === 'progress' ? 40000 : 16000);
        setRecord((old) => old.key === key && old.value ? old : old.key === key
          ? {...old, loading: true, refreshing: true}
          : {key, value: null, error: null, loading: true, refreshing: true});
        try {
          const response = await requestWorkbench(key, {signal: controller.signal});
          if (!stopped) setRecord((old) => {
            let value = response;
            if (response.scenes && old.key === key && old.value?.scenes) {
              const prior = old.value.scenes.runs || [];
              const runs = response.scenes.status === 'unavailable' ? prior : (response.scenes.runs || []).map((row) => row.error
                ? {...(prior.find((previous) => previous.run_id === row.run_id) || row),
                    ...Object.fromEntries(['error', 'diagnostic_id', 'code', 'error_type', 'status', 'partial', 'stale']
                      .filter((field) => field in row).map((field) => [field, row[field]]))} : row);
              value = {...response, scenes: {...response.scenes, runs}};
            }
            const unchanged = old.key === key && sameSnapshot(old.value, value);
            if (unchanged && old.error == null && !old.delayed && !old.refreshing) return old;
            return {key, value, error: null, delayed: false, loading: false, refreshing: false,
              updatedAt: unchanged ? old.updatedAt : new Date().toISOString()};
          });
        } catch (error) {
          if (!stopped) setRecord((old) => {
            const timedOut = controller.signal.aborted;
            const next = {...old, key, delayed: timedOut && Boolean(interval),
              error: timedOut ? (interval ? null : 'Request timed out, please retry.') : error.message,
              loading: timedOut && Boolean(interval) && !old.value, refreshing: false};
            return old.key === next.key && old.error === next.error && old.delayed === next.delayed &&
              old.loading === next.loading && old.refreshing === next.refreshing ? old : next;
          });
        } finally {
          clearTimeout(deadline);
          inFlight = false;
          schedule();
        }
      };
      loadRef.current = load;
      const resume = () => {
        clearTimer();
        if (shouldPollRef.current && document.visibilityState !== 'hidden') load();
      };
      load();
      if (interval) document.addEventListener('visibilitychange', resume);
      return () => {
        stopped = true;
        clearTimer();
        controller?.abort();
        document.removeEventListener('visibilitychange', resume);
        if (loadRef.current === load) loadRef.current = null;
      };
    }, [requestWorkbench, key, revision, interval]);

    React.useEffect(() => {
      if (!key || !interval || !shouldPoll || document.visibilityState === 'hidden') {
        clearTimeout(timerRef.current);
        timerRef.current = null;
        return;
      }
      if (!timerRef.current) timerRef.current = setTimeout(() => loadRef.current?.(), interval);
    }, [key, interval, shouldPoll]);

    return record.key === key ? record : {value: null, error: null, loading: Boolean(key)};
  }
  /** Use IntersectionObserver to track panel visibility, disconnecting on unmount. */
  function usePanelVisible(ref) {
    const [visible, setVisible] = React.useState(false);
    React.useEffect(() => {
      const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting));
      observer.observe(ref.current);
      return () => observer.disconnect();
    }, []);
    return visible;
  }
  return {useRecord, usePanelVisible};
}
