[Chinese translation](README_zh.md)

# DSH integration

This package assembles one custom **BenchForge** preset with an expandable workbench.
The button opens or closes DSH's native right sidebar in the current conversation.
It preserves the session, draft, attachments and selected stage. New conversations
start with the workbench closed.

Enabling ** data production** in the composer enables native agent team collaboration for
that conversation through `agentTeams.setEnabled`. The native team switch remains
available; editing production fields or reopening the workbench never overrides it.

| Location | Responsibility |
| --- | --- |
| `presets/` | Compose the official standard preset, generate and install the profile |
| `skills/` | Packaged component usage guides discovered through the native DSH Skill provider |
| `host/` | Shared session scope, native session operations, handoffs and Python tool runner |
| `client/` | Browser manifest and generated bundle; editable views live in `../ui/` |
| `tools/` | Register reusable operations and built-in pipeline entry points |
| `tools/invocation/` | Resolve exact public tool names and verified workspace references before native dispatch |
| `remote/` | Host/Client contract compiled by the official Typert generator |
| `workbench/` | Host projections and Remote handlers for the single workbench |
| `production/` | Production projection, bounded progress reminders and durable review continuation |
| `context/` | Replayable checkpoint guidance through the native system prompt service |
| `runtime/` | Shared cancellation-aware waiting without business state or process ownership |
| `build.mjs` | Generate Typert Remote artifacts and bundle Host/browser entries |
| `dist/` | Generated package entries and resources; excluded from version control |

Reusable implementations belong to [capabilities](../capabilities/). The three
built-in compositions belong to [pipelines](../pipelines/); they select steps and
acceptance policies without owning private copies of the underlying services.
Browser views belong to [ui](../ui/). See the [complete source tree](../README.md).
The browser imports Remote contracts and browser components. Host handlers own authorized
workspace access, service calls and credentials.

## Build and install

Use Python 3.11–3.13 and Node 24.9 or later. Public DSH dependencies are pinned to
`0.2.2-rc.3`; update the pins together with the target Harness version.

From the repository root:

```bash
python -m pip install -e '.[dsh,production]'
npm ci --prefix src/dsh
python src/dsh/presets/build_presets.py --package-imports --output src/dsh/cordis.patch.yml
dsh plugin --profile web add ./src/dsh
dsh --profile web --dump-config
```

`npm ci` runs the build. After editing sources, run `npm run prepare --prefix src/dsh`.
The build uses the official Typert generator and TypeScript compiler, then bundles the
Host entries and browser contribution. Run `npm pack` inside `src/dsh` to rebuild and
package all published entries and resources.

The package defaults to `python3`, `config/benchforge.local.json` and
`config/generated/benchforge-client.local.json` relative to the DSH launch directory.
Initialize and synchronize deployment configuration with `benchforge_app.py init`
and `benchforge_app.py sync`. Provider URLs and credentials belong to deployment
configuration and the launch environment.

For an existing profile, generate an overlay with `presets/build_presets.py`:
specify `--dsh-resolve-from /path/to/dsh-cli/package.json`, `--node /path/to/node`,
`--python /path/to/python`, `--config <config-file>`, `--service-config <client-config>`
and `--output <overlay-file>`. Install it with
`python src/dsh/presets/install_preset.py --profile <profile-file> --preset <overlay-file>`.

`--dsh-root <checkout>` supplies the source checkout's module lookup location.
Both forms resolve public preset exports. No private Harness source is copied or patched.
Use either the portable package or the generated overlay. The installer consolidates
the former `benchforge-ui` and `benchforge` declarations into `benchforge` while
preserving user plugins. It does not rewrite saved conversation histories.
`hot_update.py` updates deployment configuration through public DSH interfaces.

For an existing deployment, generate the updated overlay to a separate file and
merge it with `install_preset.py`; replacing the active profile drops local plugin
and Host settings. The preset reads the current directory from DSH's native
runtime context, not a `cwd` persona variable. Verify a new session's first model
turn after changing a preset, in addition to loading existing conversations.

## Runtime boundaries

Compaction policy lives in `presets/context_policy.py`; it preserves operator
overrides and the main model's input/output limits. `context/summary_policy.mjs`
contributes replayable checkpoint guidance. Production reminders use durable
domain-state fingerprints, not tool counts, to avoid repeating unanswered notices.
Large scene evidence and preflight reports offer bounded overviews and
`json_pointer`/`offset`/`limit` selectors. `detail=true` returns complete selected
data. Original reports and image evidence remain intact; incomplete views do not
establish acceptance.

Component guides live in `skills/<component>/SKILL.md`, with detailed references
inside that component directory. The preset contributes the `benchforge-components`
filesystem provider through `customSkillDirs`; the native `skill` tool loads only
the requested guide. Both source overlays and the npm bundle include these files.
The provider does not scan additional user/project roots or watch the repository.
This limits this provider's discovery, not the permissions of other Host providers.

Guides describe public BenchForge tools, input/output contracts and limitations.
They contain no deployment credentials or machine-specific service addresses.
Service readiness and simulator operation schemas come from live discovery;
the existence of a guide never certifies that its service is running. Agents do
not need access to `third_party` source to use these guides. A confined execution
profile must expose the packaged guide resources read-only or serve them through
the trusted Skill provider; documentation alone does not enforce filesystem access.

- Scene tools call the configured HTTP service. FLUX, SAM3, DA3 and TRELLIS inference
  servers and weights belong to third-party deployments.
- Benchmark tools use `server.cli`; spatial learning tools use
  `server.spatial_cli`. Both record operations in the selected workspace.
- Files, shell execution, tasks, subagents, routing and conversation state use native
  DSH services. Client slots register the panel and switch; the conversation root remains native.
- Capture associations record current scene calls. Current scene tools handle background
  waiting without retired-Agent interception.
- Isaac Sim uses the upstream A100 gRPC protocol under `capabilities/isaac_sim/`.
  `benchforge_isaac_sim` uses the ordinary Python tool executor; scene capture is a
  leased backend stage. Native receipts and downloaded artifacts feed the existing
  workbench projection.
- Scene videos are saved under the configured artifacts directory's `scene-previews/`;
  browser playback reads the saved file.

The workbench displays S1 plans, S2 selected or newly created scenes, S3 collection
(including annotations), S4 questions, and S5 quality review and delivery.
Stage reviews and production decisions belong to the owning services. See
[client behavior](../ui/workbench/DESIGN.md).

Production uses a replayable `benchforgeProduction` session projection. The Host
stores pending review notices through `dsh-storage-domain`; pre-step and turn-stop
hooks request concise public progress and delivery. A committed released review
resumes the same saved plan once, including after reload. Paused or canceled work stays stopped.
The browser reads this projection and sends review actions through the existing
Remote API. It owns no continuation timer or acceptance policy.

Progress and continuation notices carry a typed review snapshot read from PostgreSQL,
including its revision. Replaying that native session message refreshes the projection;
an older review or revision cannot override the current gate. Release updates the
waiting state without completing a stage or advancing its number. Successful tool
retries clear only their own earlier invocation error; unrelated or older concurrent
results cannot erase it. Scene preflight diagnostics and their exact program snapshot
are S2 artifacts, not S5 delivery reports or proof of visual acceptance.

The explicit production request submitted by the workbench starts this tracking
before a plan exists. A reasoning-only or empty final response cannot substitute
for a saved result. The Host requests continuation at most `maxStopRecoveries`
times (default 2) for the same turn and business state, then reports
`BENCHFORGE_PRODUCTION_INCOMPLETE`. Recovery notices are replayable; read-only
chats do not activate this policy. User cancellation interrupts queued checks and
prevents their late responses from resuming the conversation.

Python tools and review checks release their managed process before accepting a
result. `cleanupTimeoutMs` defaults to 5000 in both Host plugins; review calls also
have a `reviewTimeoutMs` deadline of 15000. Unknown cleanup returns
`BENCHFORGE_PROCESS_CLEANUP_PENDING` and retains the handle for later disposal.
A timeout never certifies process exit or approves a stage. These settings belong
to the corresponding Host plugin's `Config`.

Review reads use short, consistent read-only snapshots. Local database lock contention
retries asynchronously for `reviewReadTimeoutMs` (default 10000), at
`reviewRetryIntervalMs` intervals (default 25), without blocking Stop. Persistent
contention reports `BENCHFORGE_REVIEW_STORAGE_BUSY`; it never approves a stage or
replays a submission. These fields belong to the session-operations, capture and
review-policy plugins. The policy reads immediately before dispatch through
`tools/execute`, after approval, rather than caching a synchronous guard result.

## Batch scene preflight

Before capture or a repair submission, call
`benchforge_scene_preflight({scene_program_path: "<complete task JSON>"})`.
It checks independent fields, objects, support components, assets, saved plans,
camera declarations and known capture-adapter limitations in one pass. Failed
submission uses the same diagnostics. The tool starts no model or simulation and
does not modify the candidate.

Read the complete `issues`, `repair_groups` and `skipped_checks`. Combine these
with existing native and visual evidence, repair related defects together, and
preflight the revised complete candidate before recapture. An invalid component
does not hide other independent problems. A physical failure no longer suppresses
visual checks when captured images are available; failed acceptance still blocks export.

`error` blocks admission. `warning` identifies a hypothesis to investigate,
including conservative bounds overlap, incomplete envelope fill and room bounds.
These do not prove collision, wrong orientation, bad appearance or occlusion.
`pending` and skipped checks are not passes. Preserve user requirements and correct
assets; do not shrink, rotate or remove them just to silence a heuristic.
Passing static checks does not replace native compilation, runtime physics,
per-view visual review or scene acceptance.

The HTTP endpoint is `POST /scene-preflight`; the operator CLI also accepts
`python -m server.scene_cli scene-preflight <scene.json>`. Each explicit check and
failed submission saves an independent report and input snapshot under the configured
artifact root's `scene_preflights/<id>/`. `report_path` and `program_snapshot_path`
refer to that exact invocation. The HTTP error summary is bounded; its structured
`preflight` field retains every collected issue. Geometry detail stays in the saved
report, while the native tool renders every issue and repair group without truncation.

The registered tool uses `defineTool`, an explicit output schema, cancellation
and concurrency-safe execution. It is available during pending user review as a
static inspection; this does not release the stage or authorize capture.
Authoring rules live in `capabilities/scene_authoring/validation/`, adapter rules
in `capabilities/isaac_sim/scene_requirements.py`, and their composition in
`pipelines/scene_production/preflight.py`. DSH and browser code own no duplicate
scene acceptance rules.

Stage definitions live in `capabilities/benchmark_design/resources/production-stages.json`
and are shared by the planner, runner, preset and client. The Python runner requires
explicit S2 `scene.acceptance` and S3 `collection.validate`
before S4 questions and S5 packaging. Acceptance comes from the production service's
task record and captured file versions. Local `passed` files cannot approve a scene.
Derived answer files use `benchforge.native-derivation/v1`: supported deterministic
template oracles are replayed from accepted native JSON selectors, and their source
versions remain frozen between stages. Unsupported derivations stay unverified.
Missing native robot trajectories remain `needs_evidence`, and older incomplete
plans return `needs_plan_revision`. Tool identifiers are shared by registration,
prompts and UI through `capabilities/benchmark_design/resources/tool-names.json`.

S2 counts accepted scene identities, including reuse or new scene designs. Its
preview captures do not stand for production trajectories. After S2 review, S3
collects observations, native episodes and annotations and validates their sources,
alignment, allocations and partitions. `collection.validate` validates real inputs;
it does not generate missing captures. Existing `evidence.validate` plans retain
their operation IDs and `annotations.json` artifacts. New plans save `collection.json`.
The UI can preview old files but never declares S3 complete from image/JSON pairing.

The preset's `review-policy` module uses the public `tools/execute` event to read
the durable session review asynchronously before dispatch. Pending reviews allow reads, inspection
and task draft edits, and block new production submissions, shells and executable
delegation. Child sessions use their parent review. The user's Remote controls can
release a window early; the model tool cannot manufacture a user instruction or
release it itself. This is a DSH dispatch policy, not an OS sandbox or a way to
revoke jobs already submitted outside the dispatch path.

The BenchForge preset selects a native executor through `ctx.tools.setExecutor`.
It delegates scheduling, schema validation, guards, cancellation and result policy
to DSH's `ToolExecutionPipeline` and `executeToolBatch`. Only the observed
`benchmarkforge_` prefix and the declared pipeline operation IDs can resolve to
an existing, admitted canonical tool. It registers no duplicate tools and never
retries a side effect. Other unknown names retain the native error.

The current session owns the workspace: the executor supplies that parameter to
BenchForge tools and omits it from model schemas. Use relative paths for images.
For a nonexistent absolute read reference, only an exact trailing three-component
workspace anchor and an existing file inside its real root permit ancestor repair.
Existing paths, missing filenames, traversal and escaping symlinks are not repaired.
Original calls remain in session events; `meta.benchforgeInvocation` records the
resolved name and changed fields, and explicit corrections feed back to the model.
Workbench projections consume this metadata. Guidance qualification touches prose
only, preserving user content, CLI operation IDs and filesystem paths.

Run the focused regression checks from the repository root:

```bash
python -m pytest tests -ra
node --test src/dsh/host/session_operations.test.mjs src/dsh/production/lifecycle.test.mjs src/dsh/workbench/artifacts/artifacts.test.mjs
node --test src/dsh/tools/invocation/*.test.mjs src/dsh/tools/benchmark/guidance.test.mjs
npm run prepare --prefix src/dsh
```

These tests use controlled receipts to verify lifecycle and validation behavior;
they do not certify simulator controllers or generated benchmark data.

### Migrate an existing conversation workspace

New BenchForge conversations receive an independent Host-owned workspace. An old
conversation without a binding remains readable, but its tools require migration.
The owner administration entry is the existing `benchforgeWorkbench` Remote with
`view: "workspace_migration"`. It is not a model tool or a file-fetch route.

Stop the source conversation first. In the signed-in DSH browser's developer
console, call the authenticated native Remote endpoint to preview candidates:

```js
async function migrationCall(method, query, body) {
  const endpoint = 'benchforgeWorkbench/' + method;
  const response = await fetch('/api/' + endpoint, {
    method: 'POST', credentials: 'same-origin',
    headers: {'content-type': 'application/json'},
    body: JSON.stringify({type: 'client-request', rpcId: crypto.randomUUID(),
      method: endpoint, payload: {args: {query, ...(body === undefined ? {} : {body})}}}),
  });
  if (!response.ok) throw new Error('Migration request failed: ' + response.status);
  const reply = await response.json();
  if (!reply.result?.ok) throw new Error(JSON.stringify(reply.result));
  return reply.result.value;
}
const query = {view: 'workspace_migration', session_id: 'session-REPLACE_WITH_SOURCE_ID'};
const preview = await migrationCall('read', query);
console.table(preview.candidates.map(({id, relativePath, kind}) => ({id, relativePath, kind})));
console.table(preview.omitted);
```

Select the exact candidate IDs to retain, then apply that preview revision:

```js
const selected = []; // Paste the reviewed candidate IDs; [] creates a clean workspace.
const migrated = await migrationCall('write', query, {
  source_revision: preview.source_revision, selected,
});
console.log(migrated); // Open migrated.session_id using the ordinary conversation list.
```

The Host derives candidates from DSH's registered artifact projection and the
PostgreSQL operation index. Successful native writes under `tasks/` can be copied
as editable drafts. Formal evidence must also belong to a completed operation of
the exact source session and is copied to a read-only resource snapshot. Only
regular files explicitly listed in the preview are copied; missing, unowned,
external, symlinked or directory references are reported, not recursively scanned.
The preview covers the latest 201 operations and up to 500 native file references;
`truncated_operations` reports the operation limit. Old history and files remain
available through the original conversation. Backend evidence outside the source
workspace remains there and does not become a writable draft.

Selection uses candidate IDs, not operator-supplied paths. A changed session
revision or selected file requires a fresh preview. The Host uses native idle
maintenance while copying an attached source; it creates the destination through
`sessionController.create` and logs a migration-origin notice in its native inbox
without starting a model turn. Migration copies no task control, stage approval
or production ownership. The old session header and history are never rewritten.

## Current production integration

The BenchForge preset supports independent, scene-scoped child sessions which can author, preview, publish and validate their assigned scene. The production host tracks durable capture jobs and receipts, advances independent work and resumes at output-limit or recoverable transport boundaries. Formal stage controls and workspace access continue to apply. The workbench reports accepted scene and dataset evidence through the service rather than inferred completion.

Run the Python contract suite with the `test` extra and `python -m pytest tests -ra`. CI also runs the Node suite, native Host/lifecycle integration and browser integration on Linux.
