// Bring the actual reference and latest render together at the existing review.
// These are production observations, not a separate model evaluator or score.
/** Read review media based on the actual collection view and optional reference images, converting them into image blocks usable by the current model. */
export function createDeliveryVisuals({ api, images }) {
  return /** Read the current task’s actual capture view and optional design references, returning only review images consumable by the model. */ async ({ task, agent, signal, readOwned = api }) => {
    const hasReference = Boolean(task.unit.intent.layout);
    const count = Number.isInteger(task.result?.report?.frames) && task.result.report.frames > 0
      ? task.result.report.frames : 1;
    const indices = task.result?.report?.capture_scope?.view_indices ?? Array.from({ length: count }, (_value, index) => index);
    const views = indices.map(index => `capture/view_${index}.png`);
    const files = [...(hasReference ? ['layout/reference.png'] : []), ...views];
    const reads = await Promise.allSettled(files.map(file => readOwned('/evidence', {
      task_id: task.id, revision: task.unit.revision, file,
    }, signal)));
    // Wait for every owned evidence read, including on cancellation/failure.
    const failed = reads.find(read => read.status === 'rejected');
    if (failed) throw failed.reason;
    const evidence = reads.map(read => read.value);
    const paths = evidence.map(item => item.source_path);
    const blocks = await images(paths, agent, signal);
    const labels = [
      ...(hasReference ? ['Design reference (appearance intent, not geometry or simulator GT)'] : []),
      ...indices.map(index => `Latest capture view_${index} (captured scene appearance, not a visual-quality acceptance)`),
    ];
    const content = paths.flatMap((path, index) => [
      { type: 'text', text: `${labels[index]}: ${path}` },
      ...blocks[index] ? [blocks[index]] : [],
    ]);
    if (!hasReference) content.unshift({ type: 'text', text: 'Actual renders; no linked design reference. When matching a user-selected reference, inspect that image alongside these views. Link an existing image with layout={mode:"reference",source_image:<source_path>}. A scene requested without a reference needs no reference image.' });
    return content;
  };
}
