/** Build the actual workbench modules with the host's React version. */
import {build} from '../../src/dsh/node_modules/esbuild/lib/main.js';
import {copyFile,mkdir,realpath} from 'node:fs/promises';
import path from 'node:path';

const modules=process.env.BENCHFORGE_BROWSER_MODULES ||
  'third_party/deepseek-harness4BenchForge/node_modules/.pnpm/node_modules';
await mkdir('logs',{recursive:true});
await build({
  entryPoints:['tests/browser/workbench.app.js'],bundle:true,platform:'browser',
  format:'iife',outfile:'logs/browser-workbench.bundle.js',
  define:{'process.env.NODE_ENV':'"production"'},
  alias:{
    react:await realpath(path.join(modules,'react/index.js')),
    'react-dom/client':await realpath(path.join(modules,'react-dom/client.js')),
  },
});
await copyFile('tests/browser/fixture.png','logs/browser-fixture.png');
await copyFile('tests/browser/fixture.webm','logs/browser-video.webm');
