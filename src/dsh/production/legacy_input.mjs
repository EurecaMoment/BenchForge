/** Input-only aliases from archived messages and artifact labels.
 * Keep exact Unicode scalars for matching. The composer sends English requests.
 */
const token = String.fromCodePoint;
export const historic = Object.freeze({
  scene: token(22330, 26223),
  openQuote: token(12300),
  closeQuote: token(12301),
  semicolon: token(65307),
  period: token(12290),
  resume: token(32487, 32493),
  resumeExecution: token(32487, 32493, 25191, 34892),
  exclamation: token(65281),
  executeOnce: token(35831, 23454, 38469, 25191, 34892, 19968, 27425),
  productionTask: token(35780, 27979, 25968, 25454, 38598, 29983, 20135, 20219, 21153),
  comma: token(65292),
  applyRequirements: token(35831, 23558, 20197, 19979, 35201, 27714, 24212, 29992, 20110, 24403, 21069, 20250, 35805, 30340, 29983, 20135, 20219, 21153),
  annotation: token(26631, 27880),
  question: token(39064, 30446),
  parentPublishes: token(29238, 20250, 35805, 32487, 32493, 36127, 36131, 21457, 24067),
  returnFile: token(22238, 20132),
  markedImage: token(26631, 35760, 22270),
  numberedImage: token(32534, 21495, 22270),
  annotatedAttachment: token(26631, 27880, 38468, 20214),
  originalImage: token(23454, 25293, 21407, 22270),
  original: token(21407, 22987),
  rawCapture: token(21407, 22987, 37319, 38598, 22270),
  officialScore: token(23448, 26041, 35780, 20998),
  colon: token(65306),
  evaluationPlan: token(35780, 27979, 35745, 21010),
  evaluationSettings: token(35780, 27979, 37197, 32622),
  collectionReceipt: token(37319, 38598, 39564, 25910, 22238, 25191),
  openParen: token(65288),
});
