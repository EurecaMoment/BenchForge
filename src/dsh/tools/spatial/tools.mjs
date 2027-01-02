import {Config, inject, registerPythonTools} from '../../host/python_tools.mjs';
import {definitions, schemas} from './contracts.mjs';

export {Config, inject};
export const name = 'spatial-learning-tools';

/** Register managed Python tools according to the definitions and structure of the spatial task module. */
export async function apply(ctx, config) {
  await registerPythonTools(ctx, config, {definitions, schemas, module: 'server.spatial_cli'});
}
