# DSH vs. Isaac Sim Interface Comparison

This document describes the simulation interface for merged branches. Supported operations can be queried via `Health`, `GetCapabilities`, and `GetApiCatalog`.

BenchForge's DSH preset uses the `isaacsim_rpc.v1.SimulationService` gRPC service via `benchforge_isaac_sim`. Regular scene production is submitted to the BenchForge backend by tools like `benchforge_capture`, which then calls the same gRPC service. **Runtime relies on capabilities, parameter definitions, and actual job results returned by the service; do not determine functionality based on Git commit numbers.** Git submodule information is used only for maintainer deployment and source code traceability.

This document distinguishes three things: tools are registered, services declare availability, and real task acceptance passes. The first two cannot individually prove the third. `api_version` and `simulator_version` in the protocol can help with diagnostics but cannot replace specific operation and parameter checks.

## Usage entry and responsibilities

| Entry | Purpose | Execution Responsibility |
| --- | --- | --- |
| `benchforge_isaac_sim` | Online capability/catalog queries, asset uploads, native task submission, observation, cancellation, and downloads | DSH official tool executor → BenchForge Python adapter → gRPC |
| `benchforge_capture` | Capture scene after saving the complete SceneProgram, generating real images and physical receipts | BenchForge backend scheduling, admission, native capture, and quality acceptance |
| `benchforge_refine` / `benchforge_extend` | Modify or extend scenes, preserving source versions and acceptance rules | New backend production tasks, executed through the same collection stage |
| `benchforge_retry` | Resumes failed or interrupted stages | Reuses frozen requests, native job receipts, and partial downloads; creates a new attempt only for terminal failures |
| `benchforge_scene_status` / `benchforge_wait` | Query or subscribe to BenchForge production progress | Host's collection continuation service, not equivalent to native `GetJob` |
| Right-side Evaluation Workbench | Displays plans, scenes, collections, questions, and acceptance artifacts | Consumes saved receipts and projections; does not directly call gRPC or infer task pass/fail |

BenchForge restricts workspace-write reads to the current workspace, required runtimes, authorized skills and asset versions. Other sessions, third-party sources, weights and credentials are excluded by default. Users can explicitly select full access, which allows scripts broader host access. The workbench never escalates automatically. Invoke the configured simulation service directly. See [workspace isolation and outstanding checks](BenchForge-Workspace-Isolation.md).

The formal documentation entry point for the model is the [isaac-sim Skill](../src/dsh/skills/isaac-sim/SKILL.md) provided with the preset, loaded on demand via DSH's native `skill({"name":"isaac-sim"})`. Actions, parameters, receipt lifecycles, and examples are located in [references/tool-api.md](../src/dsh/skills/isaac-sim/references/tool-api.md) within the same package, while scene operations and session boundaries are in [references/scene-operations.md](../src/dsh/skills/isaac-sim/references/scene-operations.md). The model uses these documents and the real-time `guide` without needing to read third-party source code. The source code locations and deployment instructions in the latter half of this file are for maintainer verification and are not part of the data production model's troubleshooting workflow.

## `benchforge_isaac_sim` actions and gRPC methods

`workspace` is the current DSH session workspace injected and verified by the Host; model input is no longer required. The following examples use model-visible parameters; the simulator deployment directory is not part of the task input.

| `action` | gRPC Method | Primary Input | Result and Notes |
| --- | --- | --- | --- |
| `guide` | `GetCapabilities` + `GetApiCatalog` | Optional `operation` or `feature_id` | Usage instructions directly readable by the model and online operation summaries; returns full online fields when specifying an operation/feature; documentation does not replace real job acceptance |
| `capabilities` | `GetCapabilities` | No additional input | Online operation names, availability, reasons, and parameter definitions; also saves `capabilities.json` |
| `catalog` | `GetApiCatalog` | Optional `feature_id` | Product capability catalog, `support`, `availability`, `request_schema`, `fixed_arguments`, and implementation boundaries |
| `assets` | `ListAssets` | No additional input | Upload assets registered and authorized for this session; does not return arbitrary server-side file browsing capabilities |
| `upload` | `UploadAsset` | `source_path` in the workspace; optional `asset_id`, `relative_path` | Returns `asset_id` / `relative_path`; subsequent requests reference this identifier pair, not server-side absolute paths |
| `submit` | `SubmitJob.native_task` | `request`, optional stable `request_id` | `request` is the native task message; do not redundantly embed `request_id` within it; returns an accepted job, not completion |
| `invoke` | `SubmitJob.native_feature` | `feature_id`, `request`, optional stable `request_id` | Place the feature's parameters directly in `request`; do not wrap them in an `extension` shell. Read feature IDs from the current directory |
| `status` | `GetJob` | `job_id` held in the same session | Read native status, failure reasons, results, and deliverables list |
| `wait` | `GetJob` + `WatchJob` | `job_id`, `timeout_seconds` | Each observation lasts up to 60 seconds. On timeout, the remote task is retained; do not resubmit, and this does not imply failure or cancellation |
| `cancel` | `GetJob` + `CancelJob` | `job_id` | Cancellation is confirmed by the service; executed GPU jobs may not be cancellable, and disconnecting observation does not imply stopping |
| `download` | `GetJob` + `DownloadArtifact` | Successful `job_id` | Downloads only artifacts listed in the job manifest to the current workspace; returns actual file paths and display references. |
| `register_trajectory` | BenchForge trajectory registration | Accepted `task_id`, `revision`, `import_job_id`, and per-moment `samples` | Verifies jobs completed in this session and returns an `episode.id` referenceable by S3 |

The production backend's `POST /production/register-trajectory` accepts the tool's `request` object, using the original session ticket issued by the Host. Both the tool and HTTP interface return `{"action":"register_trajectory","episode":{...}}`. Use the `episode.id` from the receipt to populate `provenance.native_episode_id`. [Full Call Example](../src/dsh/skills/isaac-sim/references/tool-api.md#register-existing-camera-trajectory)

Concurrent tasks are submitted separately via `SubmitJob`, with clients saving their respective job IDs. After disconnection, use `GetJob` or `WatchJob` to continue querying the same job.

Tasks and assets use different identities: `operation_id` is a BenchForge tool call record; `job_id` is a native job; the native `session_id` is a simulation scenario session, distinct from the DSH session ID. Ownership of jobs, uploaded assets, and retained scenes/worlds is stored in PostgreSQL by workspace, DSH session, and endpoint. Other sessions cannot download, control, or overwrite resources using external IDs. Strict session mode rejects global operations without independent world identity; the native task table below describes protocol capabilities and does not imply all native tasks are open to restricted models.

Uploads first freeze session files, then validate their dependency closure. USD, materials, textures, URDF/MJCF, and glTF must not contain out-of-bounds paths or unauthorized external links; uploads are rejected if necessary parsers are missing. New sessions from the same owner can reuse generated meshes, materials, and textures via authorized asset versions without reading the original conversation directory. Asset sharing does not automatically grant control over the original simulation world.

USD Upload checks reuse existing layer parsing, listing in the receipt `warnings` up to 16 instances with scalar RGB default values in `primvars:displayColor`, including layer filenames and property paths. The A100 material reader treats this property as a color array. For whole-object base color, write the original RGB as `color3f[] primvars:displayColor = [(r, g, b)] (interpolation = "constant")`. Upload and import the new version, then capture observations. Validation reads only uploaded layers and layer members inside USDZ archives. It preserves the original bytes and receipts. [Upload examples](../src/dsh/skills/isaac-sim/references/tool-api.md#upload-submit-observe-download)

### SceneProgram references native assets of this session

`asset_id` and `relative_path` returned by `benchforge_isaac_sim(action=upload)` can be written directly to the object's `native_asset`, with the object using `kind="native"`. This field also requires `size:[x,y,z]` in meters under source coordinates and `source_up_axis:"Y"|"Z"`, with optional `fix_base`. The object's own `size` represents the target dimensions in the scene's Z-up coordinate system. The adapter converts source size axes before calculating scaling, reusing `asset.import` and `scene.edit`, without requiring modifications to source directories, static asset tables, or deployment configurations.

Handles verify session and server endpoint ownership during pre-checks, task admission, and background compilation. Generic identity recovery is in `src/service_access/task_access.py`, data contracts in `src/capabilities/scene_authoring/catalog/native_reference.py`, permission validation in `src/capabilities/isaac_sim/scene_requirements.py`, and import orchestration in `authoring.py` and `capture_stage.py` in the same directory. Task submissions with trusted session identities must not degrade to unauthenticated maintenance tasks due to missing context.

The `configured`, `unconfigured`, and `unknown` states in the `native_assets` directory only indicate provider binding status; the directory does not guarantee file existence, rendering success, joint validity, or flight control availability. Uploads and static pre-checks do not constitute visual or robotic acceptance. `benchforge_mesh_import` only imports GLB/glTF/OBJ/PLY/STL static meshes; USD, URDF/MJCF, etc., return explicit native import guidance before submission to avoid queue conversion failures and loss of joint information.

### Two operation families within the same gateway

The current deployment uses the same gRPC gateway to combine two sets of services: the 8 standard operations for the A100 retained scene are used for SceneProgram collection; the original 20 extended operations are retained in the `extended.` namespace for multi-world and robot functions. The official `50051` switched to the A100 gateway on 2026-11-19, and the original preview `50053` has been retired; this describes only this instance, and other deployments must still verify online interfaces and accept them item by item.

| Operation Family | `GetCapabilities` Name | `submit.request.extension.operation` | `GetApiCatalog` / `invoke.feature_id` |
| --- | --- | --- | --- |
| A100 Standard Scene | `extension.asset.import`, `extension.scene.capture`, etc. | `asset.import`, `scene.capture`, etc. | `sessions.asset.import`, `sessions.scene.capture`, etc. |
| Reserved extension operations | `extension.extended.asset.import`, `extension.extended.world.collect`, etc. | `extended.asset.import`, `extended.world.collect`, etc. | `sessions.extended.asset.import`, `sessions.extended.world.collect`, etc. |

Names in the table must actually exist in the current service catalog to be used. Two sets of schemas and implementation boundaries with the same name suffix may differ: parameters accepted by the standard `asset.import` cannot be directly applied to `extended.asset.import`. The `session_id` must always be returned to the operation family that created it; the same gateway does not imply a shared scene session. Current BenchForge production collection uses standard operations; after a failure, the scene session must not be directly handed over to extended operations for attempts.

This instance's deployment topology uses `127.0.0.1:50051` as the unified entry point, with the standard scene service internally on `18324`, and the original multi-world services `8323/8324` retained. These addresses belong to this instance's deployment configuration; DSH and BenchForge clients use configured gRPC endpoints and do not probe internal HTTP. Gateway composition and namespaces are deployment adaptations; do not claim that starting only the original A100 scripts automatically provides two operational sets.

Tool downloads mark artifact stages based on native operations: `scene.capture` / `scene.export` map to S2, while `world.collect` / `extended.world.collect` map to S3. Operations without explicit mappings remain unassigned; do not infer completed production results from filenames.

### Minimal call sequence

The following are DSH tool parameter examples. `<job_id>` etc. must use actual return values, not literal strings; the workspace is injected by the Host.

First read the tool's built-in usage instructions; this does not require the model to enter the service source directory to find documentation:

```json
{"action":"guide"}
```

Read the complete online schema for a native operation:

```json
{"action":"guide","operation":"extension.asset.import"}
```

`guide` defaults to returning only operation summaries and product domain counts to avoid flooding the context with the entire catalog. Use the full `operation` to read the complete `details.parameter_schema` for a single capability; use `feature_id` to read the complete `request_schema` for the corresponding product feature. For example, to read the description for an extended operation, select `extension.extended.world.collect`; when calling via the product entry, use `sessions.extended.world.collect` as actually returned by the catalog. Unknown names result in explicit errors rather than generated speculative documentation.

Read raw capabilities and catalogs only when precise checks are needed:

```json
{"action":"capabilities"}
```

```json
{"action":"catalog"}
```

First confirm required operations are available, then save the USD file in the workspace and upload:

```json
{"action":"upload","source_path":"tasks/example/work/scene.usda"}
```

Submit independent scene imports based on upload results. The `extension` operation name does not include the `extension.` prefix from the capability list:

```json
{
  "action":"submit",
  "request_id":"example-scene-import-1",
  "request":{
    "extension":{
      "operation":"asset.import",
      "arguments":{
        "source":{"asset_id":"<asset_id returned from upload>","relative_path":"<relative_path returned from upload>"},
        "path":"/World/Scene"
      }
    }
  }
}
```

```json
{"action":"wait","job_id":"<job_id>","timeout_seconds":30}
```

Only use the `session_id` from the result for subsequent stepping, collection, and export when `job.state` is `SUCCEEDED`. Downloads target successful jobs that produced the required files:

```json
{"action":"download","job_id":"<job_id of successful collection or export job>"}
```

If the commit response is lost, reuse the same `request_id` and exactly the same parameters. Use a new request identity when modifying scenes or parameters; do not overwrite the original request. `SUCCEEDED` only proves the success of this native operation; BenchForge scene acceptance and production stage audits must still pass independently.

## Native task classification

`submit.request` must select exactly one item from the protocol's `oneof task` field, e.g., `{"snapshot":{}}`. The table below lists all task fields for this protocol; it describes the service's routing and implementation scope, **not implying that all these services are currently started or accepted in this instance**. `invoke` selects the same task types via `feature_id` from the online product catalog, which may further constrain parameters.

| `request` Task fields in | Server-side implementation scope |
| --- | --- |
| `simulate`, `randomize` | Independent rigid-body scenes and CUDA rendering; randomization is seeded independent sampling and does not guarantee automatic collision exclusion |
| `render_asset` | Preloads mesh/Gaussian asset rendering; not a camera interface for retained scenes |
| `snapshot`, `step`, `control`, `dynamics` | State, stepping, joint control, and dynamics of the pre-configured robot world; the basic control path targets the two-joint manipulator in the configuration, not arbitrary robot control |
| `scan`, `capture` | Planar collision geometry scanning and image/annotation capture in the robot world; scan uses 180 beams, not optical lidar signal simulation |
| `gripper`, `trajectory`, `inspect_gains` | Constrained grasping, trajectory execution for configured arms, joint and effective inertia checks; no native Surface Gripper or automatic gain optimization guarantees |
| `differential_drive`, `rl_step` | Wheel speed command calculation, batched observation/reward steps; the former excludes mobile robot dynamics, the latter excludes training algorithms or Isaac Lab integration |
| `cloth` | Independent Newton XPBD cloth, not bidirectionally coupled with PhysX. |
| `export_scene`, `ros2_status` | Export robot world; check configured ROS 2 bridge and counts, does not imply Nav2/SLAM availability |
| `import_robot`, `newton`, `convert_asset` | URDF/MJCF to USD conversion in separate processes, XPBD/MuJoCo numerical validation, GLB material baking conversion; distinct from `asset.import` in retained scenes |
| `extension` | Named operations registered by the service and their parameters; clients cannot use this to load arbitrary Python code |

## Native operations used for scene collection

Names in the capability list are `extension.<operation>`. Submit as `request.extension.operation=<operation>`. The table below describes the retained scene implementation for A100; do not mix parameters from other robots or extension sessions into same-named scene operations. Upon launch, confirm that each same-named operation has a single explicit route. The scene `session_id` must return to the implementation that created it.

| Operation | BenchForge Usage | Parameters and Boundaries for Retained Scene Implementation |
| --- | --- | --- |
| `asset.import` | Import compiled USD, then import explicitly configured native assets item by item | `source` is the `asset_id` and `relative_path` returned from upload; supports `path`, optional `session_id`, `fix_base`, `mass_kg`, `physics`, `source_up_axis`. Accepts USD series files; does not accept URDF, MJCF, GLB, or heightmaps; see below for specific import semantics |
| `scene.edit` | Arrange native asset poses, scales, and semantic names | `session_id`, `changes`; up to 256 items, supporting only transform and `a100sim:semanticLabel` string settings, not an arbitrary USD editor |
| `physics.step` | Scene settling, saving poses and velocities measured by CUDA | `session_id`, `steps`, `dt`; steps 1–1200, `dt` 0.0001–0.02 seconds |
| `world.observe` | Retrieve rigid body observations and generate physics receipts | `session_id`, optional `bodies`, `imu=false`, `contacts=false`; must complete stepping after the last scene modification. This implementation does not support the `robots` parameter or IMU/contact observations |
| `scene.inspect` | Paginated reading of prim, transform, and collision attributes | `session_id`, `limit`, `cursor`; max 2000 items per page, no `path` filter. When `has_more=true`, pass back the `next_cursor` string exactly |
| `scene.capture` | Captures the scene after physical stepping and its annotations | `session_id`, `cameras`, `size`, `spp`, `annotations`; 1–32 defined cameras per batch, 64–2048 pixels, 1–1024 spp. BenchForge batches additional cameras without discarding user-specified cameras |
| `scene.export` | Retrieve real geometry, USD scene, and dependency packages | `session_id`, `format=usd|usdz` (no `zip` format); downloads return files from the job manifest, not direct server path reads |
| `scene.close` | End unused scene sessions | `session_id`, optional `delete=false`; retains scene and historical artifacts, does not promise deletion |

`asset.import` preserves original USD references when `fix_base` is not passed; asset units are normalized, geometry centers adjusted, and collisions configured only when explicitly passed. `fix_base=false` additionally creates a dynamic rigid body. `mass_kg` applies only to this dynamic rigid body. `physics.static_friction`, `dynamic_friction`, and `restitution` are contact parameters; `physics.collider` and `mass_source` retain only caller metadata and do not alter collider selection or mass. Do not infer that a field changes physical behavior simply because it is accepted.

If a service's exposed schema is only `{"type":"object"}`, it must not be interpreted as supporting arbitrary parameters, nor should the absence of a field imply lack of support. Complete field documentation is maintained and returned by the server; execution failures must be diagnosed based on specific errors and the original request. Robot control, joint trajectories, mobile robots, and multi-device observations use their respective online directory descriptions and are not derived from rigid-body scene capabilities.

BenchForge can concurrently submit independent scenes and limit the number of in-flight requests; this does not imply that each simulation process executes in parallel. This retained scene implementation serializes Kit operations via a single-process main-thread queue, rendering cameras sequentially for each capture. Concurrent throughput, latency, and isolation across multiple scenes must be measured in deployment and cannot be guaranteed solely by `max_concurrent_captures` or tool return speeds.

## Source Code Location

The following BenchForge links are relative to the repository root. Simulator links point to the `A100` branch of the standalone repository `IsaacSim4A100`; when using submodule checkout, they are located under `third_party/IsaacSim4A100/`.

| Responsibility | BenchForge Source Code |
| --- | --- |
| Tool actions, parameters, and model instructions | [src/dsh/tools/benchmark/contracts.mjs](../src/dsh/tools/benchmark/contracts.mjs) |
| DSH Native Tool Registration | [src/dsh/tools/benchmark/tools.mjs](../src/dsh/tools/benchmark/tools.mjs) |
| Workspace verification, Python execution, cancellation, and process cleanup | [src/dsh/host/python_tools.mjs](../src/dsh/host/python_tools.mjs) |
| Python tool dispatch and operation receipts | [src/server/operations.py](../src/server/operations.py), [src/storage/workspace_jobs.py](../src/storage/workspace_jobs.py) |
| `benchforge_isaac_sim` action implementation | [src/capabilities/isaac_sim/tool_api.py](../src/capabilities/isaac_sim/tool_api.py) |
| Model-callable instructions and online catalog composition | [src/capabilities/isaac_sim/guide.py](../src/capabilities/isaac_sim/guide.py) |
| Official Skills loadable on demand and intra-package references | [src/dsh/skills/isaac-sim/SKILL.md](../src/dsh/skills/isaac-sim/SKILL.md) |
| gRPC connection, observation, and asset transfer | [src/capabilities/isaac_sim/grpc/transport.py](../src/capabilities/isaac_sim/grpc/transport.py) |
| Request identity, frozen parameters, and checkpoint recovery | [src/capabilities/isaac_sim/grpc/tasks.py](../src/capabilities/isaac_sim/grpc/tasks.py), [receipts.py](../src/capabilities/isaac_sim/grpc/receipts.py) |
| Native Job Attribution | [src/storage/native_jobs.py](../src/storage/native_jobs.py) |
| Retained world/uploaded asset ownership and upload dependency checks | [resource_access.py](../src/capabilities/isaac_sim/resource_access.py), [upload_access.py](../src/capabilities/isaac_sim/upload_access.py) |
| `capture/refine/extend/retry` registration | [src/dsh/tools/scene/tools.mjs](../src/dsh/tools/scene/tools.mjs) |
| SceneProgram compilation and capture execution | [authoring.py](../src/capabilities/isaac_sim/authoring.py), [capture_stage.py](../src/capabilities/isaac_sim/capture_stage.py), [evidence.py](../src/capabilities/isaac_sim/evidence.py) |
| Background observation, notifications, and continuation | [src/dsh/tools/scene/capture/capture_runtime.mjs](../src/dsh/tools/scene/capture/capture_runtime.mjs) |
| Protocol copy used by the client | [src/capabilities/isaac_sim/grpc/simulation.proto](../src/capabilities/isaac_sim/grpc/simulation.proto); `protocol.json` in the same directory only records the source |
| Presets and Role Descriptions | [src/dsh/presets/preset_definition.py](../src/dsh/presets/preset_definition.py) |

| Responsibility | IsaacSim4A100 source code (see the fixed submodule version in this repo) |
| --- | --- |
| External gRPC protocol | [simulation.proto](../third_party/IsaacSim4A100/rtx4090_grpc/proto/isaacsim_rpc/v1/simulation.proto) |
| gRPC methods and backend selection | [a100/a100sim/rpc/server.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/server.py) |
| Product feature catalog and `SubmitJob.native_feature` mapping | [a100/a100sim/rpc/catalog.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/catalog.py) |
| Basic task routing, capability boundaries, and independent workflows | [a100/a100sim/rpc/backend.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/backend.py), [workflows.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/workflows.py) |
| Job queue, status, and receipts | [a100/a100sim/rpc/jobs.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/jobs.py) |
| Asset boundaries and artifact manifest | [a100/a100sim/rpc/storage.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/storage.py) |
| Retained scene operation registration, asset resolution, and service routing | [a100/a100sim/rpc/scenes.py](../third_party/IsaacSim4A100/a100/a100sim/rpc/scenes.py) |
| Scene service lifecycle and queue | [a100/a100sim/scenes/service.py](../third_party/IsaacSim4A100/a100/a100sim/scenes/service.py) |
| Import, editing, physics, observation, collection, and export implementations | [a100/a100sim/scenes/sessions.py](../third_party/IsaacSim4A100/a100/a100sim/scenes/sessions.py) |
| Scene Rendering | [a100/a100sim/usd_renderer.py](../third_party/IsaacSim4A100/a100/a100sim/usd_renderer.py), `a100/a100sim/scenes/materials.py`, `meshes.py` |
| New scene service and gRPC startup scripts | [a100/start-scenes.sh](../third_party/IsaacSim4A100/a100/start-scenes.sh), [a100/serve-grpc.sh](../third_party/IsaacSim4A100/a100/serve-grpc.sh) |

### Source for candidate deployment adaptation

The following paths record candidate preparation locations for maintainer reproduction; they do not indicate a switch to the official service, nor are they part of general client configuration or runtime model capability assessment.

- Combined release directory: `/home/jiangbaoyang/github/BenchForgeV2/.deployment/g3005/isaac-a100/releases/a100-34876f47-20261118/`.
- In this release directory, `a100sim/rpc/extensions.py` adds the `extended.` namespace to the original 20 operations when `A100SIM_SCENE_URL` is enabled, merging standard contracts into the operation set used by `catalog.py`; the base `backend.py` remains unchanged.
- Reproducible namespace patch: `/home/jiangbaoyang/github/BenchForgeV2/.deployment/g3005/maintenance/isaac-20261118/extended-namespace.patch`. This is a deployment adaptation and does not assume that the upstream original startup script includes this combination.
- The accurate standard scene schema in `a100sim/rpc/scenes.py` and the new `a100sim/scenes/contracts.py` constitutes the upstream candidate change for this round. The current candidate source code is located in the maintenance worktree `work/isaac-scene-contract-fix/a100/`; until merged upstream, links to the remote `A100` branch must not be considered as containing this patch.

The 12 CPU and loopback gRPC checks passed by previous candidate changes only covered contracts and invocation boundaries. On 2026-11-19, the official entry point completed 39 real tool operations and 10 jobs, covering URDF dependency uploads, robot imports, GLB conversion, rigid body stepping, dual-camera images and annotations, downloads, attribution isolation, and scene closure; native imports with mass/contact parameters/axes succeeded, and exported USDs verified specified masses. This does not cover native multi-robot control or all extension capabilities. The standard 8 operations do not provide complete native multi-robot control.

## Parameter validation and service switching verification

Allowing extra fields in an interface is distinct from whether those fields are actually effective. BenchForge's native `request` remains open; the simulator determines the specific operation contract. Clients must not falsely modify online schemas, remove physical requirements to accommodate legacy services, or silently ignore misspelled fields. Necessary file boundary, resource ownership, single task type, and basic data type checks remain in place.

Fixed four adaptation false positives: upload target `relative_path` is preserved as the asset's internal relative path; layout requests accept context injected by the Host; asset import/conversion does not require establishing a simulation world first; plan files accept boolean `validate_only`, with explicit tool parameters taking precedence, while business fields still prohibit dual-source conflicts.

`src/capabilities/isaac_sim/capture_contract.py` performs field compatibility checks against the live `GetCapabilities` of the configuration endpoint. All native objects share the same parameter construction; report missing operations and fields explicitly rejected by `additionalProperties:false` once before uploading and creating the world. Checks cover only the operations and object fields actually required by the adapter, not full JSON Schema validation. Recursively check explicit field constraints for objects and array elements, without inferring open metadata, combined schemas, or value domains. `service_contract_mismatch` is explicitly handled by deployment configuration/adapters, with a prompt not to remove scene requirements or repeat capture as-is. After static scene pre-checks pass, perform one read-only service check; during capture execution, re-verify based on actual output. These checks do not replace rendering and physical acceptance.

Deployment cutover must verify the configuration endpoint, its online contract, and actual job results; verifying only a separate preview port is insufficient. Clear or wait for relevant queues before cutover, preserving official asset states and endpoint identities. After cutover, reconcile historical assets item-by-item and remove preview launch entry points. The 2026-11-19 cutover retained 227 assets from the original official entry point.

## Maintenance and stale interface determination

| Content | Processing Rules |
| --- | --- |
| BenchForge legacy HTTP collection daemon, legacy connection config, legacy provider spellings | Not used as current call entry points; retain code required for one-time config/historical migration, avoid deleting historical data |
| Stable RPCs in the native protocol, queryable historical jobs | Do not delete due to non-use or unmapped tool status |
| `benchmarkforge_*` legacy tool names | New documents use only `benchforge_*`; normalizing names for legacy conversation compatibility does not constitute a second tool registration |
| Extended operations in old deployments conflicting with retained scene names | Standard 8 retained operations have no prefix; original extensions are uniformly prefixed with `extended.`, with independent sessions and schemas for both families. Incomplete old requests are recovered based on original receipts; do not arbitrarily switch operation families for replay. |
| `UNAVAILABLE` / `UNSUPPORTED` / `UNVERIFIED` in the directory | Display reasons truthfully, do not treat as callable promises; do not delete real capability boundaries to make the directory 'all green' |
| Source ID and digest in `protocol.json` | Preserves protocol source traceability; runtime code does not use it as a gate for service availability. |

Deployment validation must at least cover: tool and description discovery in current DSH presets, consistency between capabilities/directories, real uploads and imports, physics stepping, observations, multi-camera annotation, artifact downloads, request replay, and failure states. CPU protocol tests alone are insufficient for accepting CUDA physics, image quality, or production throughput. Real acceptance reports should save server endpoints, dates, inputs, job IDs, artifacts, and failed items; production scenarios must also pass their own quality audits.

This description does not present incomplete deployment acceptance as success. Specific instance status is based on maintainer field reports and corresponding job receipts.
