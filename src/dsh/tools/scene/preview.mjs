import Schema from '@deepseek-ai/schemastery';
import {defineTool} from '@deepseek-ai/dsh-tools';
import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {createServiceClient, loadServiceConfig} from './service_client.mjs';
import {objectOutput} from './contracts.mjs';

export const name = 'benchforge-child-scene-preview';
export const inject = ['tools', 'benchforgeAccess'];
export const Config = Schema.object({serviceConfig: Schema.string().required()});

export async function apply(ctx, config) {
  const launch = launchEnvironmentOf(ctx);
  const service = createServiceClient(await loadServiceConfig(config.serviceConfig, {
    getEnvironmentValue: name => launch.getFrom(name, ['process', 'project-env', 'user-env']),
  }), {when: ({agent}) => agent?.session?.header?.origin === 'subagent'});
  ctx.tools.register(defineTool({
    name: 'benchforge_scene_preview',
    description: 'Render scene.js inside this child session’s tasks/scene-preview/work. Returns preview/rgb.png and a sandbox receipt.',
    parameters: {},
    output: objectOutput,
    execute: async (_, exec) => {
      const header = exec.agent?.session?.header;
      if (header?.origin !== 'subagent') throw new Error('Scene preview requires a child preparation session.');
      const scope = await ctx.benchforgeAccess.scopeForHeader(header);
      return service('/task-code', {
        workspace_id: 'scene-preview',
        timeout_seconds: 120,
        code: "import subprocess\nsubprocess.run(['/run/benchforge-node','/run/benchforge-threejs/render.mjs','preview','scene.js','preview','768'],check=True)",
      }, exec.signal, {scope});
    },
  }));
}
