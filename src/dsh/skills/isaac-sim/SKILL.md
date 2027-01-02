---
name: isaac-sim
description: Query capabilities, import assets, execute simulations, collect observations, and download real artifacts via the BenchForge-configured Isaac Sim service. Used for simulation tool invocation and failure recovery; not for service deployment or source code modification.
---

# Isaac Sim

Use `benchforge_isaac_sim` to call configured services. For full SceneProgram production tasks, prioritize production tools like `benchforge_capture`; use native interfaces for online capability queries, explicit simulation operations, and job observation. Success of native operations does not substitute for scene quality acceptance and stage review of production tasks.

This Skill and its `references/` are the entry points for interface usage documentation. Do not read `third_party`, Git, deployment directories, or simulator source code to infer functionality, do not start another simulation process, and do not change service configurations. If documentation is insufficient, query the real-time interfaces below; if necessary capabilities or parameter contracts are missing, report specific gaps instead of guessing parameters and trial-and-error.

## Discover First, Then Call

1. Call `benchforge_isaac_sim({"action":"guide"})`. `guide` returns lifecycle instructions, online operation summaries, and product domain counts, without requiring reading the entire directory.
2. Select an action by task, then use `action="guide", operation="<the full capability name>"` to retrieve its complete scope and parameters; when invoking by product feature, use `feature_id` to obtain the full feature description. Use `capabilities` or `catalog` when you need the original list.
3. Rely on the real-time returned `availability`, `support`, `reason`, `scope`, and schema. `AVAILABLE` indicates currently routable/ready; `PARTIAL` and `UNVERIFIED` require scope verification; `UNAVAILABLE` and `UNSUPPORTED` cannot be treated as availability guarantees. A schema consisting only of `{"type":"object"}` does not specify fields and cannot be used to infer support for or rejection of specific fields.
4. Save input files in the current session workspace and submit according to the published contract. Batch-check required parameters and capabilities, fixing known input issues in one pass; do not delete user requirements to bypass quality failures.

Workspace and access identities are automatically bound by the Host; the model does not need to pass `workspace` or authentication tokens. Preserve returned `source_path`, `asset_id`, `relative_path`, `job_id`, and `session_id` exactly; do not rewrite paths or identifiers from memory.

To use native assets uploaded in this session, set the SceneProgram object to `kind="native"`. In `native_asset`, supply `asset_id`, `relative_path`, `size`, `source_up_axis` from the source asset. Set `fix_base` if needed. Do not modify native directories, deployment configurations, or server global asset directories in the source code. A `configured` directory binding does not establish that assets exist, render correctly or support robot motion. An `unconfigured` directory cannot be used directly. Standard `mesh_import` accepts GLB/glTF/OBJ/PLY/STL static meshes; converting USD does not guarantee joint semantics. Even after preserving the robot’s native representation, joint, control, and data acquisition capabilities must be verified via actual simulator feedback.

For the base color of entire objects in hand-written USD geometry, use `color3f[] primvars:displayColor = [(r, g, b)] (interpolation = "constant")`. If the upload returns `usd_display_color_scalar`, correct the workspace layer as prompted, preserving the original RGB, then upload and import the corrected asset. Rendering results are based on the actual `scene.capture` images.

### Motion ontology and official assets

Static robot shapes use FastTrellis. When users require body movement, walking, grasping, or joint actions, prioritize joint models explicitly available in the Isaac Sim capability or asset catalog; verify sources and measurement notes, and confirm actual joints, actuators, and control receipts. A robot name, USD suffix, or `configured` status alone does not prove the model is controllable. Pose-baked or joint-stripped display models are for static appearance only.

When no suitable configured model is available, use USD/URDF/MJCF assets officially released by the manufacturer or NVIDIA with permissive licenses. Place assets in the current session workspace, then register them using the `upload` operation and the real-time directory import exposed by `benchforge_isaac_sim`; submit the SceneProgram using the returned handle. Do not convert official assets to static meshes, guess host paths, bypass session uploads, or edit global directories. Robot motion must be validated using actual simulation receipts.

## Completion observed, verify artifacts

`submit` / `invoke` returns an accepted job. Save the returned `job.job_id` and `receipt_path`, and call `status` or `wait` (max 60 seconds) for the same job. `QUEUED`, `RUNNING`, `accepted`, and observation timeouts do not indicate completion; wait timeouts do not resubmit the job or automatically cancel it.

Only download artifacts listed in the job manifest if `job.state="SUCCEEDED"`. Use the `files` / `artifacts` returned by the download to inspect actual content and present it to the user; whether images, depth, physics receipts, or trajectories meet requirements requires independent acceptance. For `FAILED`, `CANCELLED`, or `INTERRUPTED` states, report the true status and reason; do not generate substitute artifacts to fake success.

If the submission response is lost, reuse the original `request_id` and the exact same request. Parameter changes must use a new identity. Place `request_id` at the top level of tool parameters, not inside `request`. Stopping observation does not equal canceling remote work; `cancel` success is determined by the status confirmed by the service.

When S3 uses a moving camera trajectory, first register existing import jobs and per-frame jobs in the original session using `register_trajectory`. After obtaining `episode.id`, proceed with annotation and candidate generation, writing this value to `provenance.native_episode_id`. See [Trajectory Registration Example](references/tool-api.md) for specific parameters.

## Select correct operation family

Capability names, commit operation names, and product feature IDs are three distinct identifiers. `extension.asset.import` corresponds to `asset.import` in the commit; `invoke.feature_id` must be obtained from the catalog, do not directly fill in the capability name.

The same service may provide both standard scenes and the `extended.` extension family. Identical suffixes do not imply identical parameters or shared sessions; `session_id` must return to the operation family that created it. Do not pass standard scene IDs to extended robot interfaces, or retry by only changing the prefix after failure. Concurrent submission does not prove parallel simulator execution, and multiple camera counts do not prove simultaneous rendering.

## On-demand reading

- On first submission, upload/download, or job resumption, read [Tool Parameters and Full Call Examples](references/tool-api.md).
- When using persistent scene import, stepping, multi-camera capture, or processing interfaces with same-name extensions, read [Scene Operations and Session Boundaries](references/scene-operations.md).

These references are provided with the Skill; runtime still relies on real-time discovery and actual job results.
