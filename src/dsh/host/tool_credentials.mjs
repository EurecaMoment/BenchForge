import fs from 'node:fs/promises';
import path from 'node:path';

/** Read model provider and additional configurations; return an empty map if configuration is unspecified or the file does not exist. */
export async function configuredRegistry(configPath) {
  if (!configPath) return {};
  try { return JSON.parse(await fs.readFile(path.resolve(configPath), 'utf8')); }
  catch (error) { if (error.code === 'ENOENT') return {}; throw error; }
}

/** Select a unique primary LLM provider, then overlay configuration overrides for specified roles. */
export function modelRole(providers, role) {
  const configured = ['DSpark4A100','FastQwen'].map(name=>providers[name]).filter(spec=>spec?.model);
  if (configured.length > 1) throw new Error('Configure one primary language model provider; use roles for overrides');
  const provider = configured[0];
  return provider ? {...provider,...provider.roles?.[role]} : undefined;
}

// Only the tool consuming this provider receives its configured credential.
/** Validate model credential variable names and inject credentials from the trusted environment snapshot. */
export function providerEnvironment(base, snapshot, tokenName) {
  if (!tokenName) return base;
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(tokenName)) throw new Error('Invalid provider credential variable');
  const value = base[tokenName] ?? snapshot.get(tokenName)?.value;
  if (value === undefined) return base; // The provider reports a missing credential when invoked.
  return {...base, [tokenName]: value};
}

/** Use the Host's managed model credential only for the tool that invokes its route. */
export async function modelEnvironment(base, snapshot, credentials, tokenName) {
  const fallback = providerEnvironment(base, snapshot, tokenName);
  if (!tokenName || base[tokenName] !== undefined || !credentials) return fallback;
  const resolved = await credentials.resolve(tokenName);
  return resolved?.value ? {...fallback, [tokenName]: resolved.value} : fallback;
}
