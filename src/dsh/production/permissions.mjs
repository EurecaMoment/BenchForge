const writingPresets = new Set(['workspace-write', 'danger-full-access', 'auto', 'auto-review']);
const automaticPresets = new Set(['danger-full-access', 'auto', 'auto-review']);

/** Native tool policy remains responsible for individual operation admission. */
export const permitsProductionPreset = preset => writingPresets.has(preset);
export const automaticPreset = preset => automaticPresets.has(preset);
