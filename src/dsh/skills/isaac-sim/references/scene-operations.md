# Scene operations and session boundaries

These instructions are for understanding publicly available persistent scene operations. They are not a fixed availability list: first query the full capabilities or product features of `guide`; actual fields and availability are subject to the current service.

## Three naming conventions and two session types

| Identifier Location | Standard Scenario Example | Extended Scenario Example |
| --- | --- | --- |
| Capability Name / `guide.operation` | `extension.asset.import` | `extension.extended.asset.import` |
| `submit.request.extension.operation` | `asset.import` | `extended.asset.import` |
| Product Catalog ID / `invoke.feature_id` | Catalog may return `sessions.asset.import` | Catalog may return `sessions.extended.asset.import` |

Product IDs must be taken from the live catalog. Only the `extension.` prefix in capability names is removed during native submission; the subsequent `extended.` is an operation namespace and must not be arbitrarily deleted.

Different operation families create independent sessions; do not pass standard `session_id` to extension families, nor use extension family robot or sensor parameters to call same-named standard scene operations. Availability of existing multi-robot or multi-world capabilities must be queried separately via the relevant operation's schema, scope, and results; success in standard rigid-body capture does not prove these capabilities also succeed.

## Common sequence for standard persistent scenes

Upload real USD and required dependencies → `asset.import` → optional `scene.edit` → `physics.step` → `world.observe` / `scene.inspect` → `scene.capture` / `scene.export` → download and accept → `scene.close` when no longer needed.

Re-complete stepping after each scene modification to read physical observations or collections consistent with the current scene. Wait for each change operation to succeed before executing dependent next steps; save scene sessions and corresponding job receipts.

| Operation | Key Inputs and Boundaries |
| --- | --- |
| `asset.import` | Upload handle `source={asset_id,relative_path}`; optional `path`, `session_id`, `fix_base`, `mass_kg`, `physics`, `source_up_axis`. Standard scenes accept USD formats; URDF/MJCF/GLB support is not inferred from this. |
| `scene.edit` | `session_id`, `changes`; bounded transformations or semantic label modifications, not arbitrary USD edits |
| `physics.step` | `session_id`, `steps`, `dt`; set step size and count within real-time range, save measured physics receipts |
| `world.observe` | `session_id`, optional `bodies`; the standard implementation only accepts `imu=false` and `contacts=false`, with no `robots` parameter |
| `scene.inspect` | `session_id`, `limit`, `cursor`; standard implementation has no `path` filter. Paginate using `has_more` and the returned `next_cursor` as-is |
| `scene.capture` | For open sessions, pass defined camera prim paths via `cameras`. Settled snapshots closed with `delete=false` can temporarily specify static camera positions using `camera_views` according to the online schema. Both can set `size`, `spp`, and `annotations` |
| `scene.export` | `session_id`, `format=usd|usdz`; standard implementation has no `zip` format, files downloaded via job manifest |
| `scene.close` | `session_id`, optional `delete=false`; closing preserves historical artifacts, does not equal deleting files |

When importing without passing `fix_base`, retain existing USD references. Asset normalization and collision configuration are executed only when explicitly passed; `false` also creates a dynamic rigid body. `mass_kg` applies only to that dynamic rigid body. Friction and restitution coefficients in `physics` affect contact. `collider` and `mass_source` record caller metadata only and do not alter collider selection or mass. Acceptance of parameters does not imply all metadata changes simulation behavior.

## Multi-camera, concurrency, and acceptance

Split camera batches according to the real-time contract; multiple views captured under the same physical state cannot masquerade as multiple trajectory timestamps. Concurrent submission, simultaneous observation of multiple jobs, and actual parallel execution by the simulator are distinct capabilities. Standard persistent scene implementations queue Kit operations and render cameras sequentially; do not claim GPU parallelism solely based on fast interface returns.

### Capture multiple simulation timestamps for the same scene

1. When starting from an accepted scene, use `benchforge_scene_evidence` to obtain the `scene.usdz` exported as-is. Pass `request={task_id,revision}` during upload, then use the returned asset handle to execute `asset.import`, preserving the original scene's geometry and physics settings. Save the source revision, import job, and new session ID. The new session uses its own simulation clock.
2. Check the online catalog to confirm subsequent operations are supported. Use `scene.inspect` to find actual Camera prims and rigid body paths. To move the camera, modify its pose using `scene.edit` within the same open session, then execute `physics.step` with the `dt` from the plan.
3. After successful stepping, use `world.observe` to read the rigid body state for the current step. Call `scene.capture` with `cameras=[Camera prim path]` and `annotations=true`. Proceed to the next step only after both jobs succeed. When the plan requires five timestamps, retain five strictly increasing native ticks, align images, depth, instances, camera calibration, and body state per group by session, tick, and frame ID, and save native jobs and artifacts.
4. After completing the camera trajectory, use `register_trajectory` in the original session to submit the import job and the four native job IDs for each timestamp. First obtain `episode.id`, then annotate and generate candidates, referencing them via `provenance.native_episode_id`. See [registration example](tool-api.md).
5. Use `capture_views` to retake static measurement views from a closed acceptance snapshot. Its camera positions share the same tick. Submit time-series observations and static samples separately for stage review, recording actual passed items according to production validation receipts. If the runtime lacks required operations, report the missing operations and observations.
