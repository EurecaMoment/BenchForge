import {execFileSync} from 'node:child_process';
import {cp, mkdir, mkdtemp, readFile, realpath, rm, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {WorkspaceTypertGenerator, writePackageArtifacts} from '@deepseek-ai/dsh-typert-generator';

const dsh = path.dirname(fileURLToPath(import.meta.url));
const directory = path.join(dsh, 'client');
const repository = path.resolve(dsh, '../..');
const contract = path.join(dsh, './remote');
const require = createRequire(path.join(dsh, 'package.json'));
const {build} = require('esbuild');
const workbenchOnly = process.argv.includes('--workbench-only');
const release = process.argv.find(arg => arg.startsWith('--release-dir='));
const releaseRoot = release ? path.resolve(release.slice('--release-dir='.length)) : null;
if (releaseRoot) {
  const runRoot = await realpath(path.join(repository, '.benchforge', 'run'));
  if (await realpath(path.dirname(releaseRoot)) !== runRoot || !path.basename(releaseRoot).startsWith('dsh-release-')) {
    throw new Error('Release staging must be inside the checkout run directory');
  }
}
const outputClient = releaseRoot ? path.join(releaseRoot, 'client') : directory;
const outputHost = releaseRoot ? path.join(releaseRoot, 'dist') : path.join(dsh, 'dist');

const protocol = '@deepseek-ai/dsh-typert-protocol';
const stage = await mkdtemp(path.join(tmpdir(), 'benchforge-typert-'));
const packages = path.join(stage, 'packages');
const workbench = path.join(packages, 'workbench');
const protocolRoot = path.join(packages, 'protocol');
const values = '@deepseek-ai/dsh-util-values';
const valuesRoot = path.join(packages, 'values');
const protocolTypes = './lib/types/index.d.ts';
/** Write package metadata for the build stage in indented JSON format. */
const json = (file, value) => writeFile(file, JSON.stringify(value, null, 2));

try {
  // Typert discovers TypeScript projects from the Host workspace aggregate.
  // Stage this external package and the pinned protocol declarations for that pass.
  await mkdir(packages, {recursive: true});
  const protocolManifest = require.resolve(protocol + '/package.json');
  const protocolDirectory = path.dirname(protocolManifest);
  await cp(path.join(protocolDirectory, 'lib/types'), path.join(protocolRoot, 'lib/types'), {recursive: true});
  await cp(path.join(contract, 'src'), path.join(workbench, 'src'), {recursive: true});
  await cp(path.join(contract, 'package.json'), path.join(workbench, 'package.json'));
  await cp(path.join(contract, 'tsconfig.host.json'), path.join(workbench, 'tsconfig.host.json'));
  await json(path.join(protocolRoot, 'package.json'), {name: protocol, type: 'module', exports: {'.': protocolTypes}});
  await json(path.join(protocolRoot, 'tsconfig.json'), {files: [protocolTypes]});
  const valuesDirectory = path.dirname(require.resolve(values + '/package.json'));
  await cp(path.join(valuesDirectory, 'src'), path.join(valuesRoot, 'src'), {recursive: true});
  await json(path.join(valuesRoot, 'package.json'), {name: values, type: 'module', exports: {'.': './src/index.ts'}});
  await json(path.join(valuesRoot, 'tsconfig.json'), {files: ['src/index.ts']});
  const options = JSON.parse(await readFile(path.join(contract, 'tsconfig.host.json'), 'utf8')).compilerOptions;
  await json(path.join(stage, 'tsconfig.host.json'), {
    files: [],
    compilerOptions: {
      target: options.target, module: options.module, strict: options.strict, skipLibCheck: options.skipLibCheck,
      paths: {
        [protocol]: ['./packages/protocol/lib/types/index.d.ts'],
        [values]: ['./packages/values/src/index.ts'],
        '@deepseek-ai/*': [path.join(dsh, 'node_modules/@deepseek-ai/*/lib/types/index.d.ts')],
      },
    },
    references: [{path: './packages/protocol'}, {path: './packages/values'}, {path: './packages/workbench/tsconfig.host.json'}],
  });
  const name = JSON.parse(await readFile(path.join(contract, 'package.json'), 'utf8')).name;
  const artifacts = new WorkspaceTypertGenerator(stage, {checkDiagnostics: false}).generate([name], ['host']);
  writePackageArtifacts(contract, artifacts);
} finally {
  const stageRoot = await realpath(stage);
  if (path.dirname(stageRoot) !== await realpath(tmpdir()) ||
      !path.basename(stageRoot).startsWith('benchforge-typert-')) {
    throw new Error('Typert temporary directory is outside the build directory');
  }
  await rm(stageRoot, {recursive: true, force: true});
}

execFileSync(process.execPath, [require.resolve('typescript/bin/tsc'), '-p', path.join(contract, 'tsconfig.host.json')],
  {stdio: 'inherit'});

const clientName = JSON.stringify(JSON.parse(await readFile(path.join(directory, 'package.json'), 'utf8')).name);
const client = await build({
  absWorkingDir: repository,
  entryPoints: [path.join(dsh, '../ui/workbench/entry.js')],
  outfile: path.join(directory, 'client.js'),
  bundle: true,
  external: ['zod'],
  preserveSymlinks: true,
  nodePaths: [path.join(dsh, 'node_modules')],
  platform: 'browser',
  format: 'iife',
  globalName: 'benchforgeClient',
  target: ['es2022'],
  loader: {'.png': 'dataurl'},
  write: false,
  legalComments: 'none',
  banner: {js: [
    '/* @auto-generated by src/dsh/build.mjs; edit feature client sources. */',
    'window.__ModuleLoader__.load({',
    '  id: ' + clientName + ',',
    '  factory(require) {',
  ].join('\n')},
  footer: {js: '    return benchforgeClient.default(require);\n  },\n});'},
});
const stylesheet = client.outputFiles.find(/** Locate stylesheets or browser scripts from build memory output by extension for subsequent client entry generation. */ (file) => file.path.endsWith('.css'));
const browserScript = client.outputFiles.find(/** Locate stylesheets or browser scripts from build memory output by extension for subsequent client entry generation. */ (file) => file.path.endsWith('.js'));
const styleMetadata = stylesheet
  ? '  meta: () => ({ stylesheets: { ' + clientName + ': { text: () => ' + JSON.stringify(stylesheet.text) + ' } } }),\n'
  : '';
await mkdir(outputClient, {recursive: true});
await writeFile(path.join(outputClient, 'client.js'), browserScript.text.replace(
  'window.__ModuleLoader__.load({\n', 'window.__ModuleLoader__.load({\n' + styleMetadata));

const source = path.resolve(dsh, '..');
await build({
  absWorkingDir: source,
  entryPoints: workbenchOnly ? {workbench: 'dsh/workbench/host.mjs'} : {
    workbench: 'dsh/workbench/host.mjs',
    'benchmark-tools': 'dsh/tools/benchmark/tools.mjs',
    'spatial-tools': 'dsh/tools/spatial/tools.mjs',
    'scene-tools': 'dsh/tools/scene/tools.mjs',
    'child-scene-preview': 'dsh/tools/scene/preview.mjs',
    'capture-runtime': 'dsh/tools/scene/capture/capture_runtime.mjs',
    'session-operations': 'dsh/host/session_operations.mjs',
    'quality-review-queue': 'dsh/host/quality_review_queue.mjs',
    'quality-review-play': 'dsh/host/quality_review_play.mjs',
    'quality-review-submit': 'dsh/host/quality_review_submit.mjs',
    examples: 'dsh/examples/host.mjs',
    'session-query': 'dsh/database/session_query.mjs',
    'live-release': 'dsh/presets/live_benchforge_preset.mjs',
    'subagent-policy': 'dsh/presets/subagent_policy.mjs',
    invocation: 'dsh/tools/invocation/executor.mjs',
    'review-policy': 'dsh/production/review_policy.mjs',
    'summary-policy': 'dsh/context/summary_policy.mjs',
    access: 'dsh/access/host.mjs',
    'component-skills': 'dsh/access/skills.mjs',
  },
  outdir: outputHost, outExtension: {'.js': '.mjs'},
  bundle: true, platform: 'node', format: 'esm', target: ['node24'],
  packages: 'external', nodePaths: [path.join(dsh, 'node_modules')],
  legalComments: 'none',
});
if (!workbenchOnly && !releaseRoot) await import('./stage_package.mjs');
