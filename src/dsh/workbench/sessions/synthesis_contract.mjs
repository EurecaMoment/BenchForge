import path from 'node:path';

export class SynthesisError extends Error {
  /** Attach the response status to preparation errors. */
  constructor(message, status = 400) { super(message); this.status = status; }
}
/** Check that the preparation file and record directory are in the managed workspace. */
export const inside = (root, value) => {
  const relative = path.relative(root, value);
  return relative === '' || relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
};
/** Report missing or blank text fields by name. */
export const nonempty = (value, field) => {
  if (typeof value !== 'string' || !value.trim()) throw new SynthesisError(`${field} must be non-empty text`);
  return value;
};
