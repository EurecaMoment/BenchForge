---
name: fast-trellis
description: Use FastTrellis2 to reconstruct selected image objects into registered Y-up PBR meshes, verify mask and mesh artifacts, and specify scale, physics, and simulation acceptance boundaries.
---

# FastTrellis2 object reconstruction

Use an object image and an explicit mask to generate a 3D mesh for scene assembly. Treat the output as a generated asset. Measured geometry, physical embodiment, robot control and scene acceptance each require independent evidence.

## Capability discovery and access boundaries

First read `benchforge_scene_catalog({"section":"generation_tools","item_id":"trellis"})`. This tool registers the generated mesh and returns an `asset_id`; query `item_id:"mesh_import"` only when importing a separate user mesh. Adhere to the current tool schema. Models and services are selected by deployment configuration; do not read `third_party`, deployment source code, configuration, or credentials, and do not guess addresses or directly poll providers. Use only task resources explicitly provided by the current session workspace and tools, and copy file paths exactly as returned.

## Rebuild interface: benchforge_trellis

| Parameter | Usage |
| --- | --- |
| `source_image` | Required, the actual `source_path` of the original image. |
| `objects` | Required, non-empty array; each item is a selected object in the same image. |
| `objects[].object_id` | Required non-empty string, unique within the same request, cannot be `.` or `..`, cannot contain `/` or `\`. |
| `objects[].source_mask` | Required, the real `source_path` of the selected mask, dimensions must match `source_image`. |
| `objects[].remesh` | Optional boolean. If the entity surface has obvious holes or tears, set to true to rebuild the surface using the original image and mask, and re-bake PBR materials. For thin rods, thin sheets, etc., prefer retaining default topology. |
| `objects[].seed` | Optional integer, takes precedence over the top-level seed. |
| `seed` | Optional integer, provides a default value for objects without a separately specified seed. |
| `request_key` | Optional stable request identity. The same identity is used only for the same request; create a new request if the image, mask, or object selection changes. |

```json
{"source_image":"<image source_path>","objects":[{"object_id":"chair_a","source_mask":"<verified chair mask source_path>"},{"object_id":"table_a","source_mask":"<verified table mask source_path>"}]}
```

Before submission, verify that the image and mask match, the mask fully covers the target, and neighbors are excluded. The current adapter pads both image and mask to 1024×1024 while preserving correspondence before sending to the provider; it does not require users to pre-stretch images into squares. `objects` supports multiple objects, but the current adapter submits and collects them sequentially, without guaranteeing GPU parallelism. Do not add unexposed parameters for face count, materials, sparse structures, or multi-view settings.

## Async Results and Recovery

1. Save the `run_id` and `task_id` returned by the submission; `accepted` does not imply reconstruction completion.
2. Independent generation tasks require explicitly calling `benchforge_wait({"run_id":"<run_id>","background":true})` to register observation, or using `timeout_seconds:30` for bounded waiting. Tracking of provider jobs is handled by the backend; the model does not directly manipulate their job URLs.
3. Check `benchforge_scene_status`; after task success, read `benchforge_scene_evidence({"task_id":"<task_id>","file":"generation_stage.json"})`.
4. Each item in `assets` includes `object_id`, mesh filename `asset`, `source_path`, `source_frame:"y_up"`, actual `model`, `provider_job_id`, `metric_reconstruction:false`, registered `asset_id`, and `registration`; `files` lists actual GLB and other evidence, with `gt_source:false` explicitly indicating generated attributes.
5. After a service interruption, first query the original run. The backend saves provider job receipts for recovery; do not resubmit the same object just because the GLB is temporarily missing. To recover failed stages, use `benchforge_retry` based on failure information; do not use retry to overwrite already frozen different inputs. Corrected inputs should create a new generation request.

## Use registered assets within SceneProgram

After the TRELLIS job reaches `SUCCEEDED`, read the object entry in `generation_stage.json`. This tool registers the generated mesh and returns `asset_id` in `assets[].asset_id`. Use that ID in SceneProgram with `kind:"mesh"`. Do not pass the same TRELLIS output to `benchforge_mesh_import` again.

`benchforge_mesh_import` imports standalone static meshes in GLB/glTF/OBJ/PLY/STL formats. TRELLIS.2 GLBs use the `y_up` coordinate system; when importing external files, declare the coordinate system based on the actual source, avoiding misreporting `y_up` as `sam3d_camera`. `source_gaussian` is used only for existing paired data and does not imply that the current TRELLIS call generates Gaussians. Query registered asset details via `benchforge_scene_catalog({"section":"generated_assets","item_id":"<asset_id>"})`.

## Scale, orientation, and acceptance

Reconstruction scale is not measured; Y-up only declares the up axis and does not prove objects are physically upright or semantically oriented correctly. `size_hint_m` is an expected size envelope, not measurement evidence; scene placement requires explicit actual dimensions and pose, maintaining source model proportions, and checking generated mesh bounds and rendering. Successful registration only indicates conversion and registration completion, not visual quality acceptance.

After using assets in SceneProgram, first batch pre-check related placement and contract issues, then verify appearance, support, collision, and interaction via Isaac Sim capture. Static robot shapes cannot be treated as real robot models with joints, actuators, and sensors; if the control body is missing, use the simulator's public catalog to find available bodies, and do not use generated shells as substitutes.

For new scenes, image layout can automatically perform TRELLIS reconstruction and registration for standard visible objects via `benchforge_layout`, returning `asset_id` and editable geometry estimates in `layout_estimate.json`. Do not redundantly call reconstruction or import for the same object. Standalone `benchforge_trellis` remains for adding new objects, reconstructing after mask fixes, and supplementing assets.

## Common error handling

If submission times out without receiving a model task ID, the acceptance status is unknown. Retain the original task receipt for maintainer verification; do not create a new identical request. If a model task ID exists, BenchForge will retry status queries within the configured timeout budget; report the original ID for persistent timeouts to facilitate query recovery.

If image and mask dimensions mismatch, revert to the corresponding SAM3 output and verify they originate from the same source image; do not move or stretch masks based on guesses. If masks are cropped or include background causing missing meshes, resolve all visible issues for all objects and correct selections in one pass before submitting a new request. For duplicate or invalid `object_id`s, correct only the identifier field. Resolve path rejections via receipts and authorized resource handoffs; do not search deployment directories. For resource waits, retain the original run; for persistent service errors, report the actual error and ID for maintainer handling. To stop, use `benchforge_cancel({"run_id":"<run_id>"})` and verify the final state.
