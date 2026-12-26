import {AsyncLocalStorage} from 'node:async_hooks';

// Each plugin is bundled independently. A process-owned symbol keeps their
// trusted call context shared without making any model argument authoritative.
const key = Symbol.for('benchforge.access.context');
const scopes = globalThis[key] ??= new AsyncLocalStorage();

/** Trusted Host call context; never initialized from model arguments. */
/** Bind read-only access scopes during trusted host calls; scopes can only be established by the host, not taken from model parameters. */
export function runWithAccessScope(scope, operation) {
  return scopes.run(Object.freeze({...scope}), operation);
}

/** Background operations must pass their own persisted, verified scope. */
/** Read the trusted access scope for the current async call; background tasks must pass their own persisted and validated scope. */
export function currentAccessScope() { return scopes.getStore(); }
