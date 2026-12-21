/** Recognize the composer's explicit execution contract, never incidental task keywords. */
/** 检查用户消息是否同时包含规范的执行模式、数量契约和实际生产指令。 */
export function isProductionRequest(message) {
  if (message?.source?.kind !== 'user') return false;
  const text = (message.content || []).filter(block => block.type === 'text').map(block => block.text).join('\n');
  return /^execution_mode=(production|exploration)[；;]quantity_contract=(exact|minimum|best_effort)[。.]?\s*$/m.test(text)
    && (/^请实际执行一次 BenchForge 评测数据集生产任务[，,]/m.test(text) ||
      /^请将以下要求应用于当前会话的生产任务[，,][^\n]*\r?\nproduction_action=append\r?\nexecution_mode=/.test(text.trimStart()));
}

/** 用户通过新建入口发出的显式动作；已有会话历史中的普通生产请求只恢复进度。 */
export function isNewProductionRequest(message) {
  if (!isProductionRequest(message)) return false;
  const text = (message.content || []).filter(block => block.type === 'text').map(block => block.text).join('\n');
  return /^请实际执行一次 BenchForge 评测数据集生产任务[，,][^\n]*\r?\nproduction_action=new\r?\nexecution_mode=/.test(text.trimStart());
}

/** Existing production round receives an explicit user append request. */
export function isAppendProductionRequest(message) {
  if (!isProductionRequest(message)) return false;
  const text = (message.content || []).filter(block => block.type === 'text').map(block => block.text).join('\n');
  return /^请将以下要求应用于当前会话的生产任务[，,][^\n]*\r?\nproduction_action=append\r?\nexecution_mode=/.test(text.trimStart());
}
