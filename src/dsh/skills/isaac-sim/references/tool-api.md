# Tool parameters and invocation examples

This file describes the usage contract for `benchforge_isaac_sim`. The Host automatically binds the current session's workspace and access identity; the model does not need to fill in `workspace` or authentication tokens; angle-bracket placeholders in the examples below should be replaced with actual tool return values.

## Action

| `action` | Additional Parameters | Return or Limit |
| --- | --- | --- |
| `guide` | Optional `operation` or `feature_id` | Description and real-time summary; `operation` selects the full capability, `feature_id` selects the full product feature; non-existent names trigger an error |
| `capabilities` | None | `result.capabilities` includes operations, availability, scope, and public schema |
| `catalog` | Optional `feature_id` | Product domain/features and `support`, `availability`, `request_schema`, `fixed_arguments`; filtered result is `result.features` |
| `assets` | None | Identifiers and relative filenames for uploaded assets; no arbitrary server-side file browsing |
| `upload` | `source_path`; optional `asset_id`, `relative_path` | Source must be a saved file within the current workspace; returns identifier and relative path in `asset`. May include `warnings` if USD format issues are detected |
| `submit` | `request`; optional `request_id` | `request` is a native task message; returns `job` and `receipt_path`. Acceptance does not imply completion. |
| `invoke` | `feature_id`, `request`; optional `request_id` | `request` contains the parameters for the feature directly, without an `extension` wrapper; returns a persistent job |
| `status` | `job_id` | Status, results, failure reasons, and artifact manifest of the `job` |
| `wait` | `job_id`; optional `timeout_seconds` | Observation time > 0, max 60 seconds, default 30 seconds; on timeout, return the same job without resubmission |
| `cancel` | `job_id` | Service confirms cancellation; running GPU jobs may reject cancellation |
| `download` | `job_id` | Accepts only successful jobs, downloads manifest files to the current workspace; returns `files`, `artifacts`, and receipts |
| `register_trajectory` | `request={task_id,revision,import_job_id,samples}` | Registers the mobile camera trajectory collected in the original session, returning `episode.id` for S3 reference |

`operation` is used only for `guide` filtering and does not replace `submit.request.extension.operation`. When `request_id` is unspecified, DSH generates a stable submission identity based on the session and tool call identity. To explicitly recover an uncertain submission, preserve the original identity and request; do not create a duplicate of the same work.

## Register existing camera trajectories

In the original session, list 3 to 64 successful native jobs in chronological order of simulation time. The following example shows three moments. Replace placeholders with actual job IDs; `task_id` and `revision` are taken from the source scene acceptance receipt, and `import_job_id` is taken from the `asset.import` job that imported the scene into the recording session.

```json
{
  "action": "register_trajectory",
  "request": {
    "task_id": "<accepted scene task ID>",
    "revision": 0,
    "import_job_id": "<Import Job ID>",
    "samples": [
      {"camera_edit":"<edit-1>","physics_step":"<step-1>","state_observation":"<observe-1>","sensor_capture":"<capture-1>"},
      {"camera_edit":"<edit-2>","physics_step":"<step-2>","state_observation":"<observe-2>","sensor_capture":"<capture-2>"},
      {"camera_edit":"<edit-3>","physics_step":"<step-3>","state_observation":"<observe-3>","sensor_capture":"<capture-3>"}
    ]
  }
}
```

If the tool menu for existing sessions only offers legacy actions, use `action="invoke"`, `feature_id="benchforge.register_trajectory"`, and pass the same `request`. Registration reuses existing jobs without re-rendering. After obtaining the returned `episode.id`, annotate, generate S3 candidates, and write it to `provenance.native_episode_id` in the corresponding record. If registration fails, first verify the job or source revision based on the specific reason returned.

In public samples using trajectory frames, `media` points to the corresponding native RGB images. `provenance.retained_frames` is populated item-by-item in the order of `media`, where each trajectory frame's `batch_id` is taken from `episode.id`, and `job_id` and `view_id` are taken from the return values of that frame in `episode.frames`.

## Capabilities and Product Entry Points

```json
{"action":"guide"}
```

The following reads capability names. If it is not in the online list, select the actual capability required for the task; do not fabricate names:

```json
{"action":"guide","operation":"extension.asset.import"}
```

The product catalog is first retrieved via `catalog`; `feature_id` is the actual ID from this catalog:

```json
{"action":"guide","feature_id":"<feature ID returned by catalog>"}
```

The default `result.live.operations` in `guide` is a summary; the full `details.parameter_schema` for a capability is included only after selecting an `operation`. After selecting a `feature_id`, `result.live.features` contains the complete feature. Absence of details in the summary does not indicate missing functionality.

## Upload, submit, observe, download

Prepare real USD files in the current workspace and verify service support for the following import operations.

```json
{"action":"upload","source_path":"tasks/example/work/scene.usda"}
```

If `warnings` contains `usd_display_color_scalar`, open the layer specified by `layer`, and in the attribute specified by `path`, retain the original RGB but change it to a single-element array.

```usda
color3f[] primvars:displayColor = [(0.72, 0.68, 0.62)] (
    interpolation = "constant"
)
```

Hints are returned with the upload receipt. After correction, upload the new version from the workspace, import using the handle in the new receipt, and then confirm the effect with the actual image from `scene.capture`. The above syntax is for base colors of entire objects; per-vertex and per-face colors continue to use arrays with the corresponding interpolation method.

Use `asset.asset_id` / `asset.relative_path` returned from upload:

```json
{
  "action":"submit",
  "request_id":"<stable identity saved for this import>",
  "request":{
    "extension":{
      "operation":"asset.import",
      "arguments":{
        "source":{"asset_id":"<asset.asset_id>","relative_path":"<asset.relative_path>"},
        "path":"/World/Scene"
      }
    }
  }
}
```

`submit.request` selects only one native task field. For example, use `{"snapshot":{}}` for native `snapshot` tasks; use the aforementioned `extension` structure for extended tasks. Specific tasks and fields are subject to the online contract.

```json
{"action":"wait","job_id":"<job.job_id>","timeout_seconds":30}
```

Only use the actual scene `session_id` returned in `job.result` for subsequent operations after successful import. Result shapes may vary across operations; do not guess nested paths.

Download after successful jobs producing images or export files:

```json
{"action":"download","job_id":"<job_id of successful collection or export job>"}
```

Downloads can only access artifacts listed in the job manifest. Subsequent reads and displays use the returned `source_path` and `artifacts`; do not concatenate remote filesystem paths. `operation_id` represents a single BenchForge tool call, `job_id` represents the native job, and `session_id` represents the simulation scenario; these three are not interchangeable.

## Structure of product function calls

```json
{
  "action":"invoke",
  "feature_id":"<feature ID returned by catalog>",
  "request_id":"<stable identity saved for this parameter set>",
  "request":{}
}
```

The example above shows only the outer structure. Fill `request` according to the feature's `request_schema`; do not submit an empty object directly, nor wrap it in `arguments` or `extension`. `fixed_arguments` are catalog-defined operation mappings, not arbitrary override entry points.

## Failure recovery

| Situation | Handling |
| --- | --- |
| Submission response lost, acceptance status unknown | Resume with the same `request_id` and identical parameters; do not resubmit with a new identity. |
| `wait` returns still running | Log progress and continue observing the same job; do not treat timeouts as job failures. |
| Parameter Rejected | Compare against the complete real-time schema and specific errors; batch fix known input issues; use a new identity for modified requests |
| Insufficient schema or unavailable capability | Save accurate interface/missing fields/error receipts and report; do not guess by reading source code or retry the same error. |
| Job succeeded but quality failed | Fix inputs based on actual artifacts and re-execute necessary stages; success status does not substitute for scene acceptance |
| To stop a remote job | Call `cancel` and check the returned status; disconnecting observation does not prove it has stopped |
| Job ownership verification failed | Confirm the current session and returned job ID; do not borrow receipts from another session to bypass verification |
