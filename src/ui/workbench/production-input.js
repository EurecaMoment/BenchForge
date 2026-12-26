import {canStartProduction} from './production-permissions.js';

export const PRODUCTION_SOURCE = 'benchforge-production';

/** Register production configuration sources integrated with native input boxes, responsible for configuration block updates, validation, and serialization upon sending. */
export function createProductionInput({ctx, requestWorkbench, productionRequest, productionContext, t}) {
  /** Obtain native input controller bound to the specified session. */
  const inputFor = (sessionId) => ctx.conversation.input.for(ctx.sessions.binding(sessionId).ctx);
  /** Insert, replace, or remove current production settings only when the input box is idle and the configuration block is correctly positioned. */
  const configureProduction = (sessionId, demand, enabled) => {
    const input = inputFor(sessionId);
    const state = input.state.getSnapshot();
    if (state.phase !== 'plain' || state.claim) throw new Error(t('draftBusy'));
    const occurrence = state.occurrences.find((row) => row.source === PRODUCTION_SOURCE);
    if (occurrence && occurrence.offset !== 0) throw new Error(t('productionMoved'));
    const span = {start: 0, end: occurrence ? 1 : 0, draftRev: state.draftRev};
    if (!enabled) {
      if (occurrence && !ctx.sessions.binding(sessionId).ctx.bail('slash/input-consume-token', {guard: {kind: 'span', span}})) {
        throw new Error(t('draftBusy'));
      }
      return;
    }
    if (!occurrence && state.draft.trimStart().startsWith('/')) throw new Error(t('productionCommandHint'));
    const applied = input.insertReference({source: PRODUCTION_SOURCE,
      ref: JSON.stringify({version: 1, sessionId, demand}),
      label: t('productionSettings'), clipboardText: '[' + t('productionSettings') + ']'}, span);
    if (!applied) throw new Error(t('draftBusy'));
  };
  const source = {
    trigger: '@', name: PRODUCTION_SOURCE, showGroupTitle: false,
    /** Production configuration is inserted only via explicit interfaces, so no auto-completion candidates are provided. */
    candidates: async () => [],
    /** Retain the input source selection interface; production configuration is handled by a dedicated settings UI. */
    onPick: () => undefined,
    codec: {
      /** Provide short localized placeholder text used when copying configuration blocks. */
      clipboardText: () => '[' + t('productionSettings') + ']',
      /** Validate configuration block versions and fields, read current scenario constraints, and generate production instructions and context for actual dispatch. */
      serialize: async (ref, signal) => {
        let value;
        try {value = JSON.parse(ref);} catch {throw new Error(t('productionConfigInvalid'));}
        if (value?.version !== 1 || typeof value.sessionId !== 'string' || !value.demand ||
            !['new', 'append'].includes(value.demand.mode) ||
            typeof value.demand.capability !== 'string' ||
            !['production', 'exploration'].includes(value.demand.executionMode) ||
            !['exact', 'minimum', 'best_effort'].includes(value.demand.quantityContract)) {
          throw new Error(t('productionConfigInvalid'));
        }
        const {sessionId, demand} = value;
        const binding = ctx.sessions.binding(sessionId);
        if (binding.session.projections.faceOf('agentPreset').getSnapshot() !== 'benchforge') throw new Error(t('productionConfigInvalid'));
        if (!canStartProduction(binding.session.projections.faceOf('permissions').getSnapshot())) {
          throw new Error(t('permissionsPending'));
        }
        const input = inputFor(sessionId).state.getSnapshot();
        const occurrence = input.occurrences.find((row) => row.source === PRODUCTION_SOURCE && row.ref === ref);
        if (!occurrence) throw new Error(t('productionConfigInvalid'));
        const objective = input.draft.slice(0, occurrence.offset) + input.draft.slice(occurrence.offset + occurrence.length);
        if (!objective.trim() && !input.attachmentIds.length) throw new Error(t('requestRequired'));
        if (demand.mode !== 'append') {
          if (!Number.isSafeInteger(Number(demand.count)) || Number(demand.count) <= 0) throw new Error(t('positiveCount'));
          if (demand.sceneCount && (!Number.isSafeInteger(Number(demand.sceneCount)) || Number(demand.sceneCount) <= 0)) throw new Error(t('positiveSceneCount'));
          if (demand.storageBudget && (!Number.isFinite(Number(demand.storageBudget)) || Number(demand.storageBudget) <= 0)) throw new Error(t('positiveBudget'));
        }
        const workspacePath = ctx.sessions.list.getSnapshot().byId[sessionId]?.cwd;
        const query = {workspace_path: workspacePath, session_id: sessionId};
        const [selection, template, review] = await Promise.all([
          requestWorkbench({...query, view: 'scene_selection'}, {signal}),
          requestWorkbench({...query, view: 'plan_template'}, {signal}),
          requestWorkbench({...query, view: 'stage_review'}, {signal}),
        ]);
        signal.throwIfAborted();
        if (selection.error || review.error) throw new Error(selection.error || review.error);
        if (!selection.sources?.length && !selection.allow_new_scenes) throw new Error(t('chooseSceneRequired'));
        if (template.schema !== 'benchforge.assessment-template/v1' || !template.assessment) throw new Error(t('templateReadFailed'));
        let prefix = productionRequest({...demand, objective: t('composerObjective')}) + productionContext(selection, template);
        if (['waiting_user', 'paused', 'needs_input', 'check_failed'].includes(review.state)) {
          const result = await requestWorkbench({...query, view: 'stage_review'}, {
            body: {action: 'instruction', review_id: review.review_id, instruction: objective}, signal,
          });
          if (result.error) throw new Error(result.error);
          if (binding.session.getSnapshot().running) {
            const result = await binding.session.cancel();
            if (!result.ok) throw new Error(result.error.message);
          }
          prefix = 'User instructions during stage waiting have been saved. First read stage_review(action=status), apply the following requirements, then process subsequent stages; do not bypass waiting gates.\n' + prefix;
        }
        signal.throwIfAborted();
        return prefix + '\n\n';
      },
    },
  };
  return {configureProduction, source};
}
