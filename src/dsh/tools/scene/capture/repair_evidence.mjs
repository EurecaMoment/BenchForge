import {readFile} from 'node:fs/promises';
import path from 'node:path';

/** Save images returned by the trusted evidence service as DSH image attachments. */
export async function saveSceneImage(attachments, imagePath, signal) {
  signal.throwIfAborted();
  const data = await readFile(imagePath, {signal});
  const name = path.basename(imagePath);
  const mediaType = /\.jpe?g$/i.test(name) ? 'image/jpeg' : 'image/png';
  const image = await attachments.saveImage({data, mediaType, name});
  signal.throwIfAborted();
  return image;
}

/** Convert feedback containing native real-shot filenames into references readable by the evidence tool. */
export function repairEvidence(task) {
  const review = task.failure?.scene_review;
  if (!review || review.passed !== false) return;
  const progress = review.repair_progress;
  const current = {task_id:task.id, revision:task.revision};
  const base = progress?.next_base;
  const files = [];
  const findings = progress?.findings || [];
  const finding = findings.find(row => row.kind === 'regressed') ??
    findings.find(row => row.kind === 'uncertain') ?? findings.find(row => row.kind === 'fixed');
  /** Record precisely locatable real images in the current and reference versions to avoid redundant loading. */
  function add(ref, view, role) {
    if (!ref?.task_id || !Number.isInteger(ref.revision) || !/^view_\d+\.png$/.test(view)) return;
    const file = 'capture/' + view;
    if (!files.some(item => item.task_id === ref.task_id && item.revision === ref.revision && item.file === file))
      files.push({task_id:ref.task_id,revision:ref.revision,file,role});
  }
  add(current, finding?.after_view, 'Current real capture');
  if (finding) add(progress.baseline, finding.before_view, 'Comparison with real capture');
  for (const issue of review.issues || []) {
    if (files.length >= 2) break;
    for (const match of String(issue).matchAll(/\b(view_\d+)(?:\.png)?\b/g)) {
      add(current, match[1] + '.png', 'Current real capture');
      if (files.length >= 2) break;
    }
  }
  if (!files.length && review.renderable === true) add(current,'view_0.png','Current real capture');
  const next = base || current;
  return {views:files, report:{...current,file:'scene_review.json'},
    ...(Number.isInteger(next.revision) && {program:{task_id:next.task_id,revision:next.revision,file:'program.json'}})};
}

/** Retrieve problem snapshots from the original session's authorization evidence interface, retaining remaining images and locations in the same batch if individual image reads fail. */
export async function repairImageContent(tasks, agent, signal, {access, service}) {
  const references = tasks.flatMap(task => repairEvidence(task)?.views || []);
  if (!references.length) return [];
  const llm = agent.ctx.get('llm'), attachments = agent.ctx.get('attachments');
  const route = agent.session.requestHeader()?.config ?? {};
  const info = await llm.resolveModelInfo(route.provider ?? agent.options.provider, route.model ?? agent.options.model, signal);
  if (!info.inputModalities?.includes('image')) return [];
  const scope = access.scope(agent.session);
  const results = await Promise.allSettled(references.map(async ({role,...reference}) => {
    const item = await service('/evidence', reference, signal, {scope});
    const attachment = await saveSceneImage(attachments, item.image_path, signal);
    return [{type:'text',text:`${role} ${reference.task_id}/revision_${reference.revision}/${reference.file}`},
      {type:'image',attachment}];
  }));
  signal.throwIfAborted();
  return results.flatMap((result,index) => result.status === 'fulfilled' ? result.value :
    [{type:'text',text:`Failed to attach ${references[index].file}; use benchforge_scene_evidence to re-read using the task_id, revision, and file from the notification.`}]);
}
