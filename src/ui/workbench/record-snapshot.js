/** Observation times do not invalidate unchanged business data. */
export function sameSnapshot(left, right) {
  if (Object.is(left, right)) return true;
  if (left == null || right == null) return false;
  try {
    const content = value => JSON.stringify(value, (key, item) => key === 'snapshot_at' ? undefined : item);
    return content(left) === content(right);
  } catch { return false; }
}
