---
name: fast-sam3
description: Use SAM3 to segment provided images via text or pixel box prompts, check masks, boxes, and scores, providing explicitly selected inputs for object reconstruction.
---

# SAM3 image segmentation

Use this tool to locate a subject, generate an object mask or select an instance for 3D reconstruction. Masks, labels, boxes and scores are predictions. Use simulator ground truth for instance and semantic labels.

## Capability discovery and access boundaries

Call `benchforge_scene_catalog({"section":"generation_tools","item_id":"sam3"})` and verify the current `benchforge_scene_sam3` schema. Services and models are selected by deployment configuration; do not read `third_party`, deployment source code, configurations, or credentials, nor connect directly to guessed addresses. Use only task resources explicitly provided by the current session workspace and tools. `source_image` must come from approved inputs or actual tool receipts, passed verbatim; do not expand file access to fix path errors.

## Interface: benchforge_scene_sam3

| Parameter | Usage |
| --- | --- |
| `source_image` | Required, the actual `source_path` of the image to be segmented. |
| `prompts` | Optional string array, e.g., `["chair","table"]`; searches for objects using semantic descriptions. |
| `instances` | Optional array of objects. Box-prompt instances should provide `id` (integer), `label` (text), and `box` (pixels `[x0,y0,x1,y1]`); `segmentation_prompt` can be used for supplementary description. |
| `confidence` | Optional numeric value used as detection threshold; if omitted, service configuration is used. Adjust based on actual missed/false detection evidence; do not treat scores as correctness probabilities or acceptance results. |
| `request_key` | Optional stable request identity; the same identity corresponds only to the same request. Use a new request if the image, prompt, or boxes are modified. |

At least one of `prompts` or `instances` must be non-empty. Box coordinates must correspond to pixel coordinates in the original input image; do not pass thumbnail coordinates, normalized coordinates, or boxes from another image. Although the instance schema does not mark each sub-field as required, the current service adapter uses `id`, `label`, and `box`; all three should be provided.

Text examples:

```json
{"source_image":"<actual image source_path>","prompts":["chair","table"]}
```

Prompt for structural examples in the box; numbers are illustrative only and must be replaced with boxes verified on the current image:

```json
{"source_image":"<actual image source_path>","instances":[{"id":1,"label":"chair","box":[120,80,620,700],"segmentation_prompt":"the complete chair"}]}
```

The current interface processes only a single image and does not provide video tracking or cross-image instance identity guarantees. Text mode retains all non-empty detections returned by the service. Box mode currently sorts by score and box matching, selecting one candidate per instance; results may include `candidate_count` and `selection_margin`. Do not claim that box mode returns all candidates, and do not forcibly confirm object identity based on a low selection margin.

## Async Results and Checks

1. Save the `run_id` and `task_id` returned by submission; `accepted` does not indicate segmentation completion.
2. Independent generation tasks require explicitly calling `benchforge_wait({"run_id":"<run_id>","background":true})` to register observation, or using a bounded wait with `timeout_seconds:30`. Continue independent work without high-frequency polling.
3. Check status using `benchforge_scene_status`; after task success, call `benchforge_scene_evidence({"task_id":"<task_id>","file":"generation_stage.json"})`.
4. Read `segments`: each item contains `id`, `label`, `text_prompt`, `score`, `box`, mask filename `mask`, and mask `source_path`. Box mode also includes candidate selection info. `files` is the actual artifact manifest; `gt_source:false` explicitly indicates predicted attributes.
5. Use evidence tools to view selected masks and original images, checking for object completeness, adjacent object contamination, and boundary clipping of limbs/details. Use only approved workspace copies for numerical processing; do not modify original production evidence.

## Hand over to reconstruction

After selecting a mask, call `benchforge_trellis` using the same `source_image`, and provide a unique `object_id` and the selected mask's `source_mask` in `objects`. Do not pass self-concatenated bare filenames like `mask_0000.png`; pass the full `source_path` from the receipt. The mask must match the original image dimensions; select multiple subjects separately, do not merge them into one object and claim independent control.

Use `benchforge_layout` for the initial layout of new scenes; the backend runs SAM3 and FastDA3 on the same reference image and automatically hands off ordinary visible objects to TRELLIS and asset registration. The standalone SAM3 tool remains suitable for targeted segmentation, mask redoing, and manual instance selection on existing images.

## Empty results, errors, and fixes

`segments:[]` indicates no usable masks even if the task is `SUCCEEDED`; do not fabricate masks or falsely report success. First verify subject visibility, image correctness, and whether the prompt is too broad; use corresponding pixel boxes for overlapping or ambiguous objects. Consolidate issues such as missed selections, mixed selections, and edge cuts before retrying. Input adjustments require new requests while preserving previous evidence; if waiting for provider resources, retain the original run and do not resubmit tasks.

On path rejection, verify receipts and authorized resources; if the service is unreachable or unconfigured, log actual errors and IDs, report maintenance needs, and do not read configs, credentials, or source code for troubleshooting. Stop using `benchforge_cancel({"run_id":"<run_id>"})` and verify terminal state. Output predictions can assist asset creation and visual review but cannot serve directly as benchmark answers or official annotations.
