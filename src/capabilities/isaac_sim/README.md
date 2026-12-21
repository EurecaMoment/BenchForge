[Chinese translation](README_zh.md)

# Isaac Sim integration

### New camera views of a prepared scene

Prepare the source once through a normal persistent-scene capture. Its published task revision must have
a successful physics step and `scene.close(delete=false)` on the configured simulator. Use a new prepared
revision when geometry, material, lighting, or physics changes. Reuse is explicit through the source task
and revision. Visually similar jobs have independent scene identities.

In the originating DSH conversation, call `benchforge_isaac_sim` once with the current
`workspace` and these arguments. Replace the sample task ID and poses with the prepared
revision and your chosen cameras. Supply up to 32 cameras, including all 16 for a survey.

```json
{
  "action": "capture_views",
  "request": {
    "task_id": "sf_example.scene0",
    "revision": 0,
    "cameras": [
      {"id": "front", "position": [2, 0, 1.5], "target": [0, 0, 0.5]},
      {"id": "side", "position": [0, 2, 1.5], "target": [0, 0, 0.5]}
    ]
  }
}
```

The operation registers the full camera list together, renders it in one native job and
publishes the ZIP for each camera under the conversation's `operations/<operation_id>/`.
`views` lists the input IDs and ZIP paths in input order. DSH supplies the batch identity.
An already-running DSH session can use its existing `action: "invoke"` with
`feature_id: "benchforge.capture_views"` and the same `request`. The tool guide lists this
BenchForge workspace operation alongside the live simulator discovery.
From an operator CLI with the original Host-issued access ticket, pass the same JSON plus
a stable top-level `request_id` to `python -m server.cli isaac_sim --workspace <workspace>
--config <mode-config> --input <request.json>`. An exact retry can republish the same exposure.
Use a fresh request ID or DSH tool call for another exposure.

Use the original conversation's bearer credential and signed `X-BenchForge-Scope` ticket to
`POST /capture/retained-view`. A single request returns one fresh camera render. In Python,
`RetainedViewService(store, config).capture(body)` returns the same ZIP bytes under a verified
`access_context`.

```json
{
  "task_id": "sf_example.scene0",
  "revision": 0,
  "request_id": "camera-01",
  "batch_id": "survey-07",
  "expected_views": 16,
  "size": 1024,
  "spp": 256,
  "camera": {
    "position": [2, 1, 1.5], "target": [0, 0, 0.5],
    "focal_length_mm": 24, "horizontal_aperture_mm": 36
  }
}
```

For a batch, send all 16 requests concurrently with distinct request IDs and chosen camera poses,
using one batch ID, owner, source revision, image size and sample count. The service submits one
`scene.capture` after all members arrive. A simulator advertising
`retained_view_publication` publishes each finished frame through its running job. The associated
HTTP request returns as soon as its RGB, annotation arrays, label map and calibration have been
verified. Views can finish out of order. A simulator that publishes only terminal artifacts delivers
views from its final manifest. A missing member expires the assembly after 30 seconds.
Omit both batch fields for a single view. An exact retry of a completed request returns that frame's
receipt and bytes. Use fresh identifiers for a new exposure.

Each response contains the original `rgb.png`, `annotations.npz`, `labels.json`, and `frame.json`.
The native array keys are `depth_m`, `range_m`, `normal_world`, `instance_id`, `semantic_id`, and
`valid`. Frame metadata includes the source revision, new render job and view IDs, frozen physics tick,
native camera-to-world matrix, horizontal field of view, pixel intrinsics, and resolution.
`frame.json.delivery_timing` records when BenchForge observed the complete native frame, started
downloading, verified the files and validated the frame, in Unix seconds. The server persists that
camera receipt before returning its ZIP. Verified views remain available if another camera fails.
Remote cleanup is acknowledged after terminal success and durable publication of every requested view.

BenchForge calls the public `isaacsim_rpc.v1.SimulationService` service from
[IsaacSim4A100](https://github.com/EurecaMoment/IsaacSim4A100).
The backend schedules capture as an ordinary leased stage. No additional
BenchForge capture daemon, device lock, callback endpoint or local Kit runtime is needed.

| Module | Responsibility |
| --- | --- |
| `grpc/simulation.proto`, `grpc/native.proto`, generated bindings, `protocol.json` | Upstream protocol and provenance |
| `grpc/transport.py` | Retained native tasks and features on SimulationService, bounded observation and manifest-based transfer |
| `grpc/tasks.py` | Durable request IDs, frozen payloads and job receipts |
| `grpc/receipts.py` | Per-request and per-download ownership across subprocesses |
| `tool_api.py` | Workspace operation behind the DSH `benchforge_isaac_sim` tool |
| `guide.py` | Model-readable usage joined with the live service's discovery responses |
| `authoring.py` | Portable SceneProgram-to-USD authoring |
| `mesh_materials.py`, `usd_materials.py` | Untextured PBR factors, face materials and USD literals |
| `native_geometry.py` | Measured bounds and enabled colliders from the simulator's USD export |
| `scene_requirements.py` | Adapter capability validation before queue admission |
| `capture_contract.py` | Compare actual import/edit request fields with live operation schemas before upload |
| `capture_stage.py` | Import, simulate, inspect, capture and publish |
| `evidence.py` | Native artifact and annotation conversion |
| `recovery.py` | Explicit resume or new-attempt policy |

Set `providers.IsaacSim4A100.grpc` in `config/benchforge.local.json`, then
run `python benchforge_app.py sync` and the usual backend/DSH launch scripts.
Configuration version 4 migrates once to version 5, preserving model settings
and backing up retired settings. Captures default to 1024 pixels and 256 spp.
The effective sampling rate is the larger of the configured floor and the
SceneProgram request. `Health` supplies the selected engine's maximum image
size, samples per pixel and number of views. When a gateway retains an old
A100 job, its original ID and request receipt remain usable on the new service.

The unused local Kit collector (`data_acquisition/collectors/isaac.py`) and legacy
`capture_requests/` recorder helpers have been removed. Repository references and
the maintained deployment launchers used neither path. External scripts that
previously imported those paths must use the public gRPC capture entry points;
historical implementations remain recoverable from Git.

Start with `benchforge_isaac_sim({"action":"guide"})`; use
`{"action":"guide","operation":"extension.asset.import"}` to read one operation's
published scope and schema, or `feature_id` for one catalog feature. These are
live service reads, not Git version checks or deployment-directory discovery.
A generic object schema does not describe supported fields. `AVAILABLE` means
current readiness, not task acceptance; the actual job result and artifacts remain
necessary. See [DSH–Isaac Sim interface map](../../../docs/DSH-IsaacSim-%E6%8E%A5%E5%8F%A3%E5%AF%B9%E7%85%A7.md)
for calls, source locations and the separate deployment acceptance record.

The DSH tool reads discovery and sends both retained tasks and catalog features
through `SubmitJob` on the same service as RTX snapshots. It uses `GetJob`,
`WatchJob`, `CancelJob`, `UploadAsset` and `DownloadArtifact` there. The tool
returns the native job receipt with its original job and request IDs. Submission is not completion. Reusing
a request identity requires the same payload. Disconnecting a wait does not
cancel the simulator job; cancellation must be confirmed by the service.
Job ownership is persisted by workspace, session and simulator endpoint in
`storage/native_jobs.py`. Status, wait, cancel and download verify that ownership
before contacting the simulator. Historical jobs require matching session
operation records and frozen receipts.

Native asset bounds use the CPU-only `usd-core` reader from the production extra.
The adapter measures exported points/transforms and enabled colliders, records
the export digest, and keeps that file with the capture evidence. Catalog sizes
do not certify the native bounds. This does not replace contact/support checks
or visual acceptance on the actual simulator.

Independent scenes support concurrent submission and observation, with
configurable bounded capture admission. Actual simulation and rendering
parallelism depends on the selected backend. Multiple cameras use native batches
of up to 32; additional authored views are split into further batches without
dropping views. The simulator owns synchronization inside each world.

SceneProgram capture supports portable geometry, registered textured meshes and the selected renderer’s materials, lights and annotations. Read the capability catalog for
adapter limits and use the live gRPC catalog for native robot/world operations.
Unsupported requirements fail explicitly; no proxy robot, fabricated motion,
RTX claim or synthetic acceptance is substituted.

Request journals and native artifacts stay under the task attempt directory.
Publication checks the current stage owner and preserves previous captures.
UI modules consume ordinary operation receipts and scene artifacts; they do not
import gRPC, SQL or simulator code.

DSH registration remains in the preset through `defineTool` and
`ctx.tools.register`. `src/dsh/host/python_tools.mjs` owns subprocess lifetime,
cancellation and cleanup; the ordinary tool pipeline retains validation,
permissions and logging. `src/dsh/workbench/artifacts/` projects the returned
artifact references. Native operation metadata assigns their stage, including
S3 for `world.collect`, without a simulator-specific frontend protocol.

Use **Isaac Sim** in displayed text, **IsaacSim4A100** for the repository and
provider, and **isaac_sim** for the integration module and tool suffix. The old
provider spelling appears only in one-way configuration migration and its tests.

## Current rendering and sensor contracts

Discover the configured simulator's operations and limits before submitting work. The TG-V200/CoreX backend exposes hybrid and path-traced render modes, depending on the worker capability. Retained capture uses versioned scene and camera identities, durable job IDs and per-view receipts. Long-running requests can be resumed through their existing job. Registered trajectory observations can include RGB-D, point clouds and IMU where the native contract supports them. The embodied sensor mount contract binds camera and carrier poses and checks the applicable sensor calibration and time alignment.
