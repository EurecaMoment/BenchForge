import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {createHmac} from 'node:crypto';
import {currentAccessScope} from '../../access/context.mjs';
import {HarnessError} from '@deepseek-ai/dsh-llm';
import {budgetRejection, captureBudgetCode} from './capture/budget.mjs';

export class ScenePreflightRejected extends HarnessError {
  /** Preserve the complete response and HTTP status for scenario pre-check failures to provide actionable diagnostics for tools and interfaces. */
  constructor(response, status) {
    super(JSON.stringify(response), 'scene_preflight_failed');
    this.status = status;
    this.response = response;
  }
}

/** Recursively scan JSON object keys, rejecting duplicate fields to avoid ambiguity in configuration parsing. */
function rejectDuplicateObjectKeys(source) {
  let index = 0;
  /** Advance the parsing cursor, skipping whitespace characters between JSON values. */
  const whitespace = () => { while (/\s/.test(source[index] || '') && index < source.length) index += 1; };
  /** Read JSON strings containing escape characters and decode them into object field names. */
  const readString = () => {
    const start = index++;
    while (index < source.length) {
      if (source[index] === '\\') { index += 2; continue; }
      if (source[index++] === '"') return JSON.parse(source.slice(start, index));
    }
    return '';
  };
  /** Recursively traverse objects, arrays, and scalars, while verifying field uniqueness within each object. */
  const readValue = () => {
    whitespace();
    if (source[index] === '{') {
      index += 1;
      whitespace();
      const keys = new Set();
      if (source[index] === '}') { index += 1; return; }
      while (index < source.length) {
        whitespace();
        const key = readString();
        if (keys.has(key)) throw new Error(`Duplicate JSON key: ${key}`);
        keys.add(key);
        whitespace();
        index += 1;
        readValue();
        whitespace();
        if (source[index] === '}') { index += 1; return; }
        index += 1;
      }
      return;
    }
    if (source[index] === '[') {
      index += 1;
      whitespace();
      if (source[index] === ']') { index += 1; return; }
      while (index < source.length) {
        readValue();
        whitespace();
        if (source[index] === ']') { index += 1; return; }
        index += 1;
      }
      return;
    }
    if (source[index] === '"') { readString(); return; }
    while (index < source.length && !/[\s,\]}]/.test(source[index])) index += 1;
  };
  readValue();
}

/** First reject duplicate object keys, then use a standard JSON parser to validate full syntax. */
function parseStrictJson(source) {
  rejectDuplicateObjectKeys(source);
  return JSON.parse(source);
}

/** Retrieve variable values from the injected trusted environment reader or process environment, supporting return structures with metadata. */
async function environmentValue(getEnvironmentValue, name) {
  /** Unwrap values from environment read results, preserving plain string results. */
  const get = async key => {
    const result = getEnvironmentValue ? await getEnvironmentValue(key) : process.env[key];
    return result && typeof result === 'object' && 'value' in result ? result.value : result;
  };
  return get(name);
}

/** Expand environment variable references in configuration strings, immediately reporting errors if referenced variables are missing. */
async function expandEnvironment(value, getEnvironmentValue) {
  if (typeof value !== 'string') throw new Error('Configuration path/value must be a string');
  const reference = /\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|%([A-Za-z_][A-Za-z0-9_]*)%/g;
  const matches = [...value.matchAll(reference)];
  let result = value;
  for (const match of matches) {
    const name = match[1] || match[2] || match[3];
    const replacement = await environmentValue(getEnvironmentValue, name);
    if (replacement === undefined || replacement === null)
      throw new Error(`Configuration references unset environment variable ${name}`);
    result = result.replace(match[0], String(replacement));
  }
  return result;
}

/** Expand environment references first, then resolve target paths relative to the current configuration file. */
async function resolveConfigPath(value, configPath, getEnvironmentValue) {
  const expanded = await expandEnvironment(value, getEnvironmentValue);
  const homePath = expanded === '~' ? os.homedir() : expanded.startsWith('~/') || expanded.startsWith('~\\')
    ? path.join(os.homedir(), expanded.slice(2)) : expanded;
  const resolved = path.resolve(path.dirname(configPath), homePath);
  return resolved;
}

/** Load and strictly validate service configurations and optional base configurations, resolving service addresses, execution modes, and operation credentials. */
export async function loadServiceConfig(configFile, {getEnvironmentValue, requireOperatorToken = true} = {}) {
  let configPath = await resolveConfigPath(configFile, path.join(process.cwd(), '_config'), getEnvironmentValue);
  let config = parseStrictJson(await fs.readFile(configPath, 'utf8'));
  if (!config || typeof config !== 'object' || Array.isArray(config))
    throw new Error('BenchForge service configuration must be a JSON object');
  if (config.service_config) {
    const basePath = await resolveConfigPath(config.service_config, configPath, getEnvironmentValue);
    const base = parseStrictJson(await fs.readFile(basePath, 'utf8'));
    if (!base || typeof base !== 'object' || Array.isArray(base))
      throw new Error('Referenced BenchForge service configuration must be a JSON object');
    const {service_config: ignored, ...overrides} = config;
    for (const field of ['port', 'service_url', 'execution_mode', 'scene_policy_path']) {
      if (field in overrides && field in base && overrides[field] !== base[field])
        throw new Error(`${field} in ${path.basename(configPath)} conflicts with referenced service configuration`);
    }
    config = {...base, ...overrides};
    configPath = basePath;
  }

  const configuredMode = config.execution_mode || 'production';
  const environmentMode = await environmentValue(getEnvironmentValue, 'BENCHFORGE_EXECUTION_MODE');
  if (config.execution_mode !== undefined && environmentMode && environmentMode !== config.execution_mode)
    throw new Error('BENCHFORGE_EXECUTION_MODE conflicts with configured execution_mode');
  const executionMode = config.execution_mode !== undefined ? config.execution_mode : environmentMode || configuredMode;
  if (!['production', 'exploration'].includes(executionMode))
    throw new Error('execution_mode must be production or exploration');
  config.execution_mode = executionMode;

  const pathFields = [
    ['artifacts', 'BENCHFORGE_ARTIFACTS'],
    ['harness', 'BENCHFORGE_HARNESS'],
    ['models_config', 'BENCHFORGE_MODELS_CONFIG'],
    ['task_root', 'BENCHFORGE_TASK_ROOT'],
    ['scene_policy_path', 'BENCHFORGE_SCENE_POLICY'],
  ];
  for (const [field, envName] of pathFields) {
    const override = await environmentValue(getEnvironmentValue, envName);
    const value = override ?? config[field];
    if (value !== undefined && value !== null)
      config[field] = await resolveConfigPath(String(value), configPath, getEnvironmentValue);
  }

  const urlOverride = await environmentValue(getEnvironmentValue, 'BENCHFORGE_SERVICE_URL');
  const urlValue = urlOverride || config.service_url;
  if (urlValue) {
    config.service_url = (await expandEnvironment(String(urlValue), getEnvironmentValue)).replace(/\/+$/, '');
  } else {
    const port = Number(config.port ?? 3841);
    if (typeof config.port === 'boolean' || !Number.isInteger(port) || port < 1 || port > 65535)
      throw new Error('port must be between 1 and 65535');
    let host = await expandEnvironment(String(config.service_host || '127.0.0.1'), getEnvironmentValue);
    if (host.includes(':') && !host.startsWith('[')) host = `[${host}]`;
    config.service_url = `http://${host}:${port}`;
  }

  const envName = await expandEnvironment(config.operator_token_env || 'BENCHFORGE_OPERATOR_TOKEN', getEnvironmentValue);
  const configuredToken = await environmentValue(getEnvironmentValue, envName);
  const token = config.operator_token_env ? configuredToken : config.operator_token || configuredToken;
  if (requireOperatorToken && !token) throw new Error(`Configure operator_token or set ${envName}`);
  config.operator_token = token || '';

  const service = new URL(config.service_url);
  if (!['http:', 'https:'].includes(service.protocol))
    throw new Error('service_url must be an absolute HTTP or HTTPS URL');
  return {config, configPath, serviceUrl: config.service_url, operatorToken: token || '', executionMode};
}

/** Sign scoped access for trusted sessions, limiting service audience and setting a five-minute validity period. */
export function signAccessScope(scope, secret, now = Date.now()) {
  const value = {
    host_id: scope.host_id, owner_id: scope.owner_id, session_id: scope.session_id,
    workspace_id: scope.workspace_id, root_path: scope.root_path,
    policy_epoch: scope.policy_epoch, root_generation: scope.root_generation,
    legacy_namespace: null, aud: 'benchforge-service', exp: Math.floor(now / 1000) + 300,
    ...(scope.parent_session_id ? {parent_session_id: scope.parent_session_id} : {}),
    ...(scope.scene_assignment ? {scene_assignment: scope.scene_assignment} : {}),
    ...(scope.template_review ? {template_review: scope.template_review} : {}),
  };
  const encoded = Buffer.from(JSON.stringify(value)).toString('base64url');
  return encoded + '.' + createHmac('sha256', secret).update(encoded).digest('hex');
}

/** Create a service requester carrying operation credentials and session-scoped signatures, normalizing and validating returned results. */
export function createServiceClient({serviceUrl, operatorToken}) {
  return /** Send JSON requests with operation credentials and trusted session signatures, check for service errors, and normalize returned data. */ async (route, args, signal, {scope = currentAccessScope()} = {}) => {
    const response = await fetch(serviceUrl + route, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + operatorToken,
        ...(scope ? {'X-BenchForge-Scope': signAccessScope(scope, operatorToken)} : {})},
      body: JSON.stringify(args), signal,
    });
    // Isaac camera matrices can contain -0.0; DSH's JSON transport rejects signed zero.
    const value = JSON.parse(await response.text(), (_key, item) => Object.is(item, -0) ? 0 : item);
    if (!response.ok) {
      if (response.status === 400 && value.code === 'scene_preflight_failed' && value.preflight)
        throw new ScenePreflightRejected(value, response.status);
      if (response.status === 400 && budgetRejection(value))
        throw new HarnessError(JSON.stringify(value), captureBudgetCode);
      if (response.status === 400 || response.status === 403) {
        const code = value.code ?? (response.status === 403 ? 'scope_denied' : 'invalid_request');
        const diagnostic = {...value, code, retryable:false};
        if (response.status === 403 && code === 'scope_denied' &&
            ['/observe','/inspect','/wait','/evidence'].includes(route)) {
          if (!value.next_action || value.next_action.startsWith('Use the assigned workspace'))
            diagnostic.next_action = 'Stop polling this run. For an approved library scene, copy task_id and revision '+
            'from the selected scene receipt and call benchforge_scene_acceptance({task_id, revision}). '+
            'For a running capture, use a run_id returned to this conversation. If another worker owns it, '+
            'wait for its handoff or use a different approved source. Keep the current plan and permissions.';
        }
        throw Object.assign(new Error(JSON.stringify(diagnostic)), {
          status:response.status, code, retryable:false, response:diagnostic,
        });
      }
      throw Object.assign(new Error(JSON.stringify(value)), {status:response.status, response:value});
    }
    return value;
  };
}
