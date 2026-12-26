import contract from '../../capabilities/benchmark_design/resources/production-stages.json' with {type: 'json'};

export const stageContract = contract;
export const STAGES = contract.stages;
export const COLLECTION_OPERATIONS = new Set(contract.collection_operations);
/** Return production stage names by language; retain original identifiers for unknown stages. */
export const stageName = (id, language = 'en') => STAGES.find(row => row.id === id)?.[language].name || id;
/** Generate complete stage flow description in specified language following standard order. */
export const stageSummary = (language = 'en') => STAGES.map(row => row.id + ' ' + row[language].name).join(' → ');
/** Infer plan step stages primarily based on required operations and explicit review stages. */
export const stageOfStep = step => contract.required_operations[step.uses] ||
  (STAGES.some(row => row.id === step.review_stage) ? step.review_stage : contract.default_operations[step.uses]) || null;
/** Generate UI navigation, titles, descriptions, and output text from unified stage definitions. */
export const stageCopy = language => Object.fromEntries(STAGES.flatMap(({key, [language]: text}) => [
  [key + 'Nav', text.nav], [key, text.heading], [key + 'Desc', text.description], [key + 'Output', text.output],
]));
