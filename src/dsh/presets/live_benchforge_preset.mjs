import {createReleaseBoundary, publishHostGeneration, releaseOptions} from './release_runtime.mjs';
import components from '../production/release-components.json' with {type: 'json'};
import {isAbsolute} from 'node:path';
import fs from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';

// Resolve against the running DSH CLI to use its Loader and Context instances.
const runtime = createRequire(process.argv[1]);
const hostImport = name => import(pathToFileURL(runtime.resolve(name)).href);
const {Context, Service} = await hostImport('@deepseek-ai/cordis');
const {loadOverlayPatches, readProfilePatches, reconcileProfilePatches} = await hostImport('@deepseek-ai/dsh-app-boot');
const {default: Schema} = await hostImport('@deepseek-ai/schemastery');

const rowId = 'preset-benchforge';
const presetModule = '@deepseek-ai/dsh-agent-preset';
const hostRows = components.host.map(component => component.id);

function hostRow(patches, id) {
  const matches = patches.flatMap(patch => patch.insert ?? []).filter(row => row.id === id);
  if (matches.length !== 1 || typeof matches[0].name !== 'string')
    throw new Error('Expected one BenchForge host declaration for ' + id);
  return matches[0];
}

function presetRow(patches) {
  const matches = patches.flatMap(patch => patch.insert ?? [])
    .filter(row => row.id === rowId && row.name === presetModule && row.config?.id === 'benchforge');
  if (matches.length !== 1) throw new Error('Expected one BenchForge declaration in the launch overlay');
  return matches[0];
}

function normalizeRevisions(patches) {
  for (const component of components.host) {
    if (!component.revision_field) continue;
    const row = hostRow(patches, component.id);
    const value = row.config?.[component.revision_field];
    if (typeof value === 'number') row.config[component.revision_field] = String(value);
  }
  return patches;
}

/** One manifest publishes both preset definitions and the shared Host services. */
export default class LiveBenchForgePreset {
  static inject = ['hmr', 'profileContext', 'agents'];
  static Config = Schema.object({overlayPath: Schema.string().required(), hostOnly: Schema.boolean().default(false),
    receiptPath: Schema.string().default(''), drainTimeoutMs: Schema.number().default(180000)});

  constructor(ctx, config) {
    this.ctx = ctx;
    this.overlayPath = config.overlayPath;
    this.hostOnly = config.hostOnly;
    this.receiptPath = config.receiptPath;
    this.drainTimeoutMs = config.drainTimeoutMs;
  }

  async *[Service.init]() {
    const {ctx, overlayPath} = this;
    if (!isAbsolute(overlayPath)) throw new Error('BenchForge overlay path must be absolute');
    const profile = ctx.profileContext;
    const presetRows = ['persona', ...components.preset.map(component => component.id)];
    const ids = this.hostOnly ? hostRows : [...hostRows, rowId, ...presetRows];
    const presetPluginRow = (patches, id) => {
      const matches = (presetRow(patches).config.plugins || []).filter(row => row.id === id);
      if (matches.length !== 1) throw new Error('Expected one BenchForge preset plugin declaration for ' + id);
      return matches[0];
    };
    const lookup = (patches, id) => id === rowId ? presetRow(patches)
      : hostRows.includes(id) ? hostRow(patches, id) : presetPluginRow(patches, id);
    const root = ctx[Context.root];
    const boundary = createReleaseBoundary(ctx, {timeoutMs: this.drainTimeoutMs});
    let queue = Promise.resolve();
    const record = async values => {
      if (!this.receiptPath) return;
      const temporary = this.receiptPath + '.' + process.pid + '.' + randomUUID() + '.tmp';
      await fs.writeFile(temporary, JSON.stringify({pid: process.pid, module: import.meta.url, ...values}), {mode: 0o600});
      await fs.rename(temporary, this.receiptPath);
    };
    const refresh = () => {
      const task = queue.catch(() => {}).then(async () => {
        const replacement = normalizeRevisions(loadOverlayPatches('dsh', overlayPath));
        const before = normalizeRevisions(structuredClone(profile.overlays));
        const after = structuredClone(before);
        const changed = ids.filter(id => {
          const old = lookup(after, id), next = lookup(replacement, id);
          return JSON.stringify([old.name, old.config]) !== JSON.stringify([next.name, next.config]);
        });
        if (!changed.length) return;
        for (const id of changed) {
          const row = lookup(after, id), next = lookup(replacement, id);
          Object.assign(row, {name: next.name, config: structuredClone(next.config)});
        }
        const retiredIds = changed.filter(id => hostRows.includes(id));
        const domainOwners = components.host.filter(component =>
          component.storage_domain && changed.includes(component.id));
        const publish = overlays => publishHostGeneration({ctx, root, profile, overlays, domainOwners,
          requiredIds: ids, retiredIds,
          readPatches: readProfilePatches, reconcile: reconcileProfilePatches});
        const adopt = async () => {
          try { await publish(after); }
          catch (error) {
            await publish(before);
            throw error;
          } finally {
            // The access service can mount before its dependent tools. Rebuild
            // masks against the settled generation before releasing any inbox.
            ctx.get('benchforgeAccess')?.refreshActiveRoles?.();
          }
        };
        // A preset contains its plugins. A bundle-only edit also marks the
        // enclosing preset changed. Ignore that duplicate for drain policy
        // only after proving every other setting is byte-for-byte equivalent.
        let affected = changed;
        if (changed.includes(rowId)) {
          const projected = structuredClone(before);
          for (const id of changed.filter(id => presetRows.includes(id))) {
            lookup(projected, id).name = lookup(replacement, id).name;
          }
          if (JSON.stringify(presetRow(projected)) === JSON.stringify(presetRow(replacement))) {
            affected = changed.filter(id => id !== rowId);
          }
        }
        await boundary(adopt, releaseOptions(affected));
        await record({adopted: true, changed,
          preset_modules: ctx.get('agentPresets').definitions.get('benchforge')?.config?.plugins
            ?.filter(row => row.id?.startsWith('benchforge') || row.id === 'spatial-learning-tools')
            .map(row => [row.id, row.name])});
      }).catch(async error => { await record({error: error.message}); throw error; });
      queue = task;
      return task;
    };
    yield await ctx.hmr.watchConfig(overlayPath, refresh);
    const initial = setImmediate(async () => {
      try {
        if (this.receiptPath) {
          await record({ready: true});
        }
        await refresh();
      } catch (error) { ctx.logger.error(error); }
    });
    ctx.effect(() => () => clearImmediate(initial), 'benchforge-release-initial');
  }
}
