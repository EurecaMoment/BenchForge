import {launchEnvironmentOf} from '@deepseek-ai/dsh-launch-environment';
import {currentAccessScope, runWithAccessScope} from '../../access/context.mjs';
import {attachReviewQueue} from './delivery/review_queue.mjs';
import {databaseEnvironment} from '../../host/database_environment.mjs';
import {loadServiceConfig, signAccessScope} from '../scene/service_client.mjs';
import {invoke} from '../../host/python_tools.mjs';
import {createTemplateReview} from './template_review.mjs';
import {openEpisode, sealEpisode} from './template_episode_packet.mjs';

export function createTemplateReviewRuntime(ctx, config, preparation) {
  const verifyTemplate = async (action, workspace, request, signal) => {
    const scope = currentAccessScope();
    if (!scope || !config.serviceConfig) throw new Error('Candidate admission needs the trusted BenchForge service');
    const launch = launchEnvironmentOf(ctx);
    const environment = {...config.environment, ...await databaseEnvironment(config.serviceConfig, launch, config.environment)};
    const access = await loadServiceConfig(config.serviceConfig, {
      getEnvironmentValue: key => environment[key] ?? launch.get(key)?.value,
    });
    const call = (operation, input, callScope = scope) => invoke(ctx.subprocess, config.python || 'python3', callScope.root_path || workspace, null, operation, input, signal, {
      ...config, module: 'pipelines.benchmark.execution.template_review',
      environment: {...environment, BENCHFORGE_SERVICE_CONFIG: config.serviceConfig,
        BENCHFORGE_ISAAC_CPU_PYTHON: config.environment?.BENCHFORGE_ISAAC_CPU_PYTHON
          ?? launch.get('BENCHFORGE_ISAAC_CPU_PYTHON')?.value ?? '',
        BENCHFORGE_ACCESS_TICKET: signAccessScope(operation === 'admit' ? {
          ...callScope, template_review: {
            candidate_key: input.candidate_key, reviewers: input.reviewers,
          },
        } : callScope, access.operatorToken),
        BENCHFORGE_ACCESS_KEY: access.operatorToken},
    });
    if (action === 'packets') {
      const preview = await call('preview', {...request, packets: true});
      return Object.fromEntries(Object.entries(preview.items).map(([id, packet]) => [id, {
        case_binding: packet.case_binding,
        ...(packet.template ? {episode: sealEpisode(packet, access.operatorToken, scope)} : {}),
        ...(packet.retained_interaction ? {retained: true} : {}),
      }]));
    }
    if (action === 'quality_item') {
      const {_episode_packet: episode, ...publicPacket} = await call(action, request);
      return {...publicPacket,
        ...(episode ? {_episode_token: sealEpisode(episode, access.operatorToken, scope)} : {})};
    }
    if (action === 'play') {
      const packet = openEpisode(request.token, access.operatorToken, scope);
      const reviewScope = packet.retained_interaction ? packet.review_scope : null;
      if (reviewScope && (reviewScope.host_id !== scope.host_id || reviewScope.owner_id !== scope.owner_id
          || !packet.execution_id?.startsWith('quality-review-'))) {
        throw new Error('Native review delegation does not match this Host and owner');
      }
      return call('play', {packet, actions: request.actions, execution_id: request.execution_id,
        step_index: request.step_index, expected_state_version: request.expected_state_version,
        answers: request.answers, prefixes: request.prefixes}, reviewScope || scope);
    }
    return call(action, request);
  };
  const review = createTemplateReview(preparation, verifyTemplate,
    session => ctx.benchforgeSessions.qualityTarget(session));
  return {verifyTemplate, review};
}

export function attachScopedQualityReviewQueue(ctx, config, review, targetFor, options = {}) {
  return attachReviewQueue(ctx, {
    ...options,
    targetFor,
    scopeFor: header => ctx.get('benchforgeAccess').scopeForHeader(header),
    review: (args, agent, signal, scope) => runWithAccessScope(scope, () => review(args, {agent, signal})),
    advance: (workspace, target, agent, signal, scope) =>
      advanceScopedProduction(ctx,config,workspace,target,agent,signal,scope),
  });
}

export async function advanceScopedProduction(ctx,config,workspace,target,agent,signal,scope) {
  if(scope.session_id!==agent.id) throw new Error('Production scope differs from the current parent');
  const launch = launchEnvironmentOf(ctx);
  const environment = {...config.environment, ...await databaseEnvironment(config.serviceConfig, launch, config.environment)};
  const access = await loadServiceConfig(config.serviceConfig, {getEnvironmentValue: key => environment[key] ?? launch.get(key)?.value});
  return invoke(ctx.subprocess, config.python || 'python3', workspace, config.configPath,
    'pipeline_run', target, signal, {...config, module:'server.cli', modelReceipt:true, environment:{
      ...environment, BENCHFORGE_SERVICE_CONFIG:config.serviceConfig, BENCHFORGE_DSH_SESSION_ID:agent.id,
      BENCHFORGE_ACCESS_TICKET:signAccessScope(scope, access.operatorToken), BENCHFORGE_ACCESS_KEY:access.operatorToken,
    }});
}
