import {permitsProductionPreset} from '../../dsh/production/permissions.mjs';

/** Production uses the Host's permission presets; the UI never grants tool access. */
/** Allow production startup only if the current session has workspace write or full access permissions. */
export function canStartProduction(selection) {
  return permitsProductionPreset(selection?.currentValue);
}
