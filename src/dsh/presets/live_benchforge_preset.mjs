import {isAbsolute} from 'node:path';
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
const hostRows = ['benchforge-session-operations', 'benchforge-workbench-ui'];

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

// The CLI snapshots --patch at boot. Refresh only the BenchForge declaration
// through the Loader, whose preset registry retains revisions bound to Agents.
export default class LiveBenchForgePreset {
  static inject = ['hmr', 'profileContext'];
  static Config = Schema.object({overlayPath: Schema.string().required(), hostOnly: Schema.boolean().default(false)});

  constructor(ctx, config) {
    this.ctx = ctx;
    this.overlayPath = config.overlayPath;
    this.hostOnly = config.hostOnly;
  }

  async *[Service.init]() {
    const {ctx, overlayPath} = this;
    if (!isAbsolute(overlayPath)) throw new Error('BenchForge overlay path must be absolute');
    const profile = ctx.profileContext;
    const ids = this.hostOnly ? hostRows : [rowId];
    const lookup = this.hostOnly ? hostRow : presetRow;
    const rows = ids.map(id => lookup(profile.overlays, id));
    const root = ctx[Context.root];
    const reconcile = () => reconcileProfilePatches(root, readProfilePatches('dsh', profile), 'dsh', ids);
    yield await ctx.hmr.watchConfig(overlayPath, async () => {
      const replacement = loadOverlayPatches('dsh', overlayPath);
      const changes = rows.flatMap((row, index) => {
        const next = lookup(replacement, ids[index]);
        const before = {name: row.name, config: row.config};
        const after = {name: next.name, config: next.config};
        return JSON.stringify(before) === JSON.stringify(after) ? [] : [{row, before, after}];
      });
      if (!changes.length) return;
      for (const {row, after} of changes) Object.assign(row, after);
      try {
        await reconcile();
      } catch (error) {
        for (const {row, before} of changes) Object.assign(row, before);
        await reconcile();
        throw error;
      }
    });
  }
}
