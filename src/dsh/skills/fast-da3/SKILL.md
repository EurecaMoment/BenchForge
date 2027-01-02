---
name: fast-da3
description: Use FastDA3 to estimate metric depth from a single image and read camera parameters, correctly handling optional pose conditions, numerical arrays, and visualization, distinguishing predictions from simulation ground truth.
---

# FastDA3 depth estimation

Use when estimating temporal relationships, depth structure, or auxiliary geometry checks for existing images. Output is marked as `estimated_metric_depth`; even with meter units, it is a model prediction and cannot replace raw Isaac Sim depth or distance GT.

## Capability discovery and access boundaries

Call `benchforge_scene_catalog({"section":"generation_tools","item_id":"depth"})` using the current `benchforge_depth` schema. Use only configured tools; do not read `third_party`, deployment source code, configurations, or credentials, and do not infer service ports. Access only the current session workspace and task resources explicitly provided by tools; use approved inputs or actual receipt `source_path` for paths, and do not construct server directories.

## Interface: benchforge_depth

| Parameter | Usage |
| --- | --- |
| `source_image` | Required, the actual `source_path` of an image. |
| `input_size` | Optional integer, 140–1024, representing the provider's processing resolution parameter; omission uses the configured default and does not limit the original image file size. |
| `intrinsics` | Optional 3×3 camera intrinsic matrix. |
| `extrinsics` | Optional 3×4 or 4×4 world-to-camera extrinsic matrix. Must be provided together with `intrinsics`. |
| `request_key` | Optional stable request identity; reused only when re-fetching the same request; new request created after input changes. |

Current DSH tools accept only a single `source_image`. Providing both intrinsic and extrinsic parameters enables pose conditioning but does not turn this tool into a multi-image batch processing or multi-view reconstruction interface. Matrices must come from trusted camera records; if the camera is unknown, omit both, and do not use identity matrices or guessed values to masquerade as measured calibration.

Standard call:

```json
{"source_image":"<actual image source_path>"}
```

Pose condition calls must pass actual `intrinsics` and `extrinsics` numerical arrays in the same request. First confirm source coordinate definitions, matrix dimensions, and camera orientation; do not directly treat camera-to-world matrices as world-to-camera.

## Async Results and Artifacts

1. Save `run_id`, `task_id`; returning `accepted` only indicates acceptance.
2. Independent generation tasks require explicitly registering observation via `benchforge_wait({"run_id":"<run_id>","background":true})` or using a bounded wait with `timeout_seconds:30`; avoid duplicate submissions and high-frequency queries.
3. Determine completion and failure via `benchforge_scene_status`. After the task reaches `SUCCEEDED`, read `benchforge_scene_evidence({"task_id":"<task_id>","file":"generation_stage.json"})`.
4. Results include the depth array `source_path`, preview image `visualization`, `depth_type`, `units`, `scale`, `files`, and `gt_source:false`. The `worker` object also contains `depth`, `archive`, `intrinsics`, `extrinsics`, `extrinsics_convention`, `intrinsics_coordinates`, `pose_conditioned`, and the actual provider/model.
5. Read numerical arrays, NPZ archives, or preview images from the deliverables list and use the returned paths as-is. For workspace computations, obtain an allowed task copy; do not arbitrarily read files from the service directory.

Larger depth values indicate surfaces farther away. Preview images are normalized using the 2nd–98th percentiles of the current array. **Grayscale values are not meters and cannot be compared across images.** For measurements, read the numerical array, checking dimensions, finite values, and camera coordinate descriptions. Do not assume array dimensions match the original image. Retain `intrinsics_coordinates`, `extrinsics_convention`, and `pose_conditioned` alongside the array.

## Usage Boundaries and Fixes

- When creating new image-driven scenes, call `benchforge_layout` to obtain SAM3 masks, FastDA3 depth, TRELLIS assets, and initial placement estimates on the same reference image. If the reference image lacks real camera calibration, the returned world coordinates will carry virtual camera assumptions and must be adjusted by the planning model based on scene support and functionality.
- Useful for predictive geometric analysis, asset creation assistance, and troubleshooting obvious precedence; answers must mark model estimates and uncertainty.
- Do not write predicted depth as simulation depth in GT, nor conflate camera depth, Euclidean distance from camera to surface, and world height. Confirm the true meaning required for real collection from simulator interfaces and capture metadata.
- If only one matrix is provided, supply the actual corresponding matrix or remove both; correct resolution errors within 140–1024. If results are anomalous, first summarize image content, camera conditions, array range, and shape issues, then decide whether to correct inputs or requests; do not blindly increase attempts.
- Input path rejections require first correcting actual receipts and resource handoffs. Resource waits retain the current run; on failure, read failure records to avoid duplicate consumption via new requests. If the service is unreachable or unconfigured, report specific errors and IDs to maintainers; do not read credentials or modify deployments.
- Call `benchforge_cancel({"run_id":"<run_id>"})` when stopping is required; verify the task's final state before terminating.

Retain image source, request parameters, output array, and camera information together to ensure subsequent users can distinguish input calibration, model return values, and real simulation evidence.
