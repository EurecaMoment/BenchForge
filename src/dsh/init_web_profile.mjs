// Seed the BenchForge web profile using the same DSH installation as the launcher.
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const [cliManifest, profileDirectory] = process.argv.slice(2);
const resolve = createRequire(cliManifest).resolve;
const { initProfile } = await import(pathToFileURL(resolve('@deepseek-ai/dsh-app-boot')));
const { PROFILE_TEMPLATES } = await import(pathToFileURL(resolve('@deepseek-ai/dsh-official-bundles')));
const bundles = new Set([
  ...PROFILE_TEMPLATES.web.bundles,
  '@deepseek-ai/dsh-timeline',
  '@deepseek-ai/dsh-experimental-forge-bundle',
  '@deepseek-ai/dsh-experimental-auto-review',
  '@deepseek-ai/dsh-experimental-inspector-profile',
  '@deepseek-ai/dsh-experimental-cot-translation-bundle',
  '@deepseek-ai/dsh-experimental-session-titles-bundle',
  '@deepseek-ai/dsh-personalized-recommendations',
  '@deepseek-ai/dsh-experimental-badge-skill-bundle',
]);
initProfile(profileDirectory, [...bundles]);
