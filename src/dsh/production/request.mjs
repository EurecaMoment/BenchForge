import {historic} from './legacy_input.mjs';

// Match explicit composer contracts only. Archived requests can resume their
// original production round even when they predate the action field.
const modeLine = new RegExp(String.raw`^execution_mode=(production|exploration)[${historic.semicolon};]quantity_contract=(exact|minimum|best_effort)[${historic.period}.]?\s*$`, 'm');
const create = `(?:${historic.executeOnce} BenchForge ${historic.productionTask}|Please actually execute one BenchForge evaluation dataset production task|Please run a BenchForge dataset production task)[${historic.comma},]`;
const append = `(?:${historic.applyRequirements}|Apply the following requirements to the current session’s production task|Apply these requirements to the current production task)[${historic.comma},]`;
const existing = new RegExp('^' + create, 'm');
const newAction = new RegExp(String.raw`^${create}[^\n]*\r?\nproduction_action=new\r?\nexecution_mode=`);
const appendAction = new RegExp(String.raw`^${append}[^\n]*\r?\nproduction_action=append\r?\nexecution_mode=`);

function contractText(message) {
  if (message?.source?.kind !== 'user') return '';
  const text = (message.content || []).filter(block => block.type === 'text').map(block => block.text).join('\n');
  return modeLine.test(text) ? text : '';
}

export function productionRequestSettings(message) {
  const text = contractText(message).trimStart();
  if (!newAction.test(text) && !appendAction.test(text)) return undefined;
  // The composer puts the settings immediately after the action. Other
  // matching lines can come from free-text requirements or attachments.
  const match = modeLine.exec(text.split(/\r?\n/, 3)[2] || '');
  return match && {execution_mode:match[1], quantity_contract:match[2]} || undefined;
}

export function isProductionRequest(message) {
  const text = contractText(message);
  return existing.test(text) || appendAction.test(text.trimStart());
}

export function isNewProductionRequest(message) {
  return newAction.test(contractText(message).trimStart());
}

export function isAppendProductionRequest(message) {
  return appendAction.test(contractText(message).trimStart());
}
