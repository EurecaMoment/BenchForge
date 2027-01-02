/** Create session-isolated workbench view storage, coordinating persistent routing and production requirements. */
export function createWorkbenchViewStore(defineStore) {
  return defineStore({
    /** Construct initial routing, requirements, and initialization state for the session. */
    init: () => ({route: null, demand: null}),
    persist: 'bfw:workbench-view:v1',
    actions: {
      /** Load and save the initial workbench state for the specified session. */
      initialize: (state, route, demand) => {
        state.route ??= route;
        state.demand ??= demand;
      },
      /** Merge routing changes and persist the current session's browsing position. */
      updateRoute: (state, patch) => {Object.assign(state.route, patch);},
      /** Merge production requirement fields and write to the local save record of the current session. */
      changeDemand: (state, patch) => {Object.assign(state.demand, patch);},
      /** Switch to requirements editing mode while preserving the existing production context. */
      requestChange: (state) => {state.demand.mode = 'append';},
      /** Navigate to the scene selection interface while preserving other view states of the current session. */
      openScenes: (state) => {state.route.timelineView = 'library';},
    },
  });
}
