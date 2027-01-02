// Shared by the release observer and independently versioned access hosts.
export const residentInvocations = globalThis[Symbol.for('benchforge.residentInvocations')] ??= new WeakMap();

// A resident adapter can outlive its original host. Older adapters still use
// that host during settlement, after tools/post-execute. Let any batch already
// inside the adapter finish. Hold the next one only after its journal commit.
export function holdAfterBatch(agent, wait) {
  const lease = residentInvocations.get(agent);
  if (!lease) return;
  const current = lease.executor;
  const barrier = {
    sections: current.sections,
    describe: definitions => current.describe(definitions),
    async execute(input) {
      const result = await current.execute(input);
      await wait();
      return result;
    },
  };
  lease.executor = barrier;
  return () => {
    // Publication or rollback may already have installed the next adapter.
    if (lease.executor === barrier) lease.executor = current;
  };
}
