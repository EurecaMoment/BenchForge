# BenchForge workspace isolation and data access.

Status (2026-11-19): **Source code for this iteration is implemented, but formal deployment switching and end-to-end acceptance are not yet complete.** Linux stage checks passed 265 Python and 157 Node tests; native Host integration passed 2 tests, covering creation, tools, file/process boundaries, and session recovery via Host destruction and reconstruction after actual JSONL persistence. Real tool acceptance on preview endpoint `50053` passed 22 steps, including dual-camera capture, six types of cross-session rejection, and PostgreSQL ownership verification. This does not imply that the current DSH or Isaac Sim `50051` is running all new code.

The BenchForge preset covers workspaces, restricted execution, PostgreSQL records, asset reuse and session migration. Following the [DSH preset guidelines](DSH-Preset-Guidelines.md), the host manages identities, sessions and plugins, Python owns domain data, and the client consumes projections and remote services. DSH stores conversation history through its native `SessionPersistence` interface.

## 1. Identity and access boundaries

The Host generates a stable `workspace_id` for each new session, persisting `host_id`, `owner_id`, `session_id`, physical root directory, `root_generation`, and `policy_epoch`. The root directory is not derived from model parameters. Multiple turns within the same session maintain binding; new sessions and sub-agents have independent roots.

Currently a **deployment owner model for a single trusted Host**. `owner_id` defaults to the Host-configured `host-owner`, used for personal asset library authorization; it is not implemented multi-tenant login, organization membership, or cross-Host user authentication. Without additional authentication isolation, the same configuration must not be treated as a hosting service for multiple mutually untrusted users.

| Entry or Mode | Implementation Boundary for This Round |
| --- | --- |
| BenchForge `workspace-write` | File and process reads are constrained by Host-authorized roots; workspace is writable, published resource copies are read-only |
| BenchForge `read-only` | Similarly restricts external reads; file/process writes are handled by the DSH read-only policy, without automatically canceling submitted remote business jobs |
| User explicitly selects full permissions | Native file/process restrictions are relaxed according to DSH full permission semantics, no longer guaranteeing that arbitrary scripts cannot read other resources of the deployment account; business APIs still check session ownership |
| `benchforge_task_code` | Always use an independent restricted Python view, requiring trusted session identity and available bubblewrap; do not automatically fall back to non-isolated execution |
| Model database read | Fixed read-only business queries; no database credentials, arbitrary SQL, or caller-selected identities. |
| Trusted production service | Can write to the database, run simulations, and publish artifacts according to business protocols; its credentials are not exposed to task code. |

The Host binds scope via formal `agent/create`, `agent/created`, `tools/execute`, and `working-directory/access` extension points. Service requests carry short-lived signed identity tickets. Python verifies these against registrations, root directory generations, and permission versions in PostgreSQL. Paths, job IDs, `session_id`, or JSON owner fields alone do not grant authorization.

## 2. Actual directories and responsibilities

The root directory is determined by deployment configuration; the Host default workspace and data root come from `DSH_HOME`. There is currently no convention requiring the creation of `published/` or `imported-assets/`.

```text
<DSH_HOME>/
  workspaces/<workspace-id>/
    inputs/                       Session inputs
    tasks/                        Editable drafts and task code
      <task-label>/work/          Execution directory for benchforge_task_code
    outputs/                      Session-created deliverables
    operations/<operation-id>/    Copies of operation display files, not acceptance ground truth.
  resources/                      Skills, task support files, and read-only input snapshots
  <Official Persistence Config Location>/            Original dialogue and Host domain state; model is not granted root directory access

<service-artifacts>/
  <task-id>/revision_<n>/          Service-managed capture and production evidence.
  .generation-inputs/             Private frozen copy of asset inputs
  .shared-assets/bundles/<id>/    Published asset bundles

<private-deployment-state>/ Credentials, database connection configurations, and operational backups
```

Business operations are first executed in a service-private directory outside the workspace, then published as display files via fixed directory handles to prevent models from redirecting service writes using symbolic links. Official plans and run documents are versioned in PostgreSQL; modifying local `state.json`, `plan.json`, or manually writing success receipts does not alter the source of truth.

| Source Location | Responsibility |
| --- | --- |
| [src/dsh/access/](../src/dsh/access/) | Workspace binding, call scope, data publication, input handoff, migration orchestration |
| [src/dsh/host/](../src/dsh/host/) | Trusted Python calls, private configuration, session operations, and process lifecycle |
| [src/dsh/remote/](../src/dsh/remote/), [workbench/](../src/dsh/workbench/) | Owner Remote, projection, and assembly; does not hold SQL or simulation rules |
| [src/database/](../src/database/) | PostgreSQL connection pool, schema v6, migrations, access transactions, RLS, reader configuration |
| [src/storage/](../src/storage/) | Domain queries, identity mapping, asset versioning, authoritative documents, restricted file I/O, and publishing |
| [src/service_access/](../src/service_access/) | Service context, identity tickets, task paths, and resource file authorization |
| [task_workspace.py](../src/server/task_workspace.py) | Restricted task Python; does not mount all service source code, assets, or the real HOME |
| [src/capabilities/](../src/capabilities/) | Consumes authorized inputs by business type, checks dependencies, and publishes results |

Generic changes in DSH dependencies provide `readAccess`, restricted file targets, permission generations, and lease revocation; do not write BenchForge table names, server paths, or stage rules within the agent loop.

## 3. Files, execution, and subtasks

Restricted Linux processes use explicit mount views, providing necessary system binaries, dynamic libraries, current Node, and ripgrep; other runtime resources require explicit configuration. Do not expose the entire source repository, environment root, weights, other sessions, or credential directories merely because code is located in `third_party/` or Conda.

`read`, image reading, `write/edit`, retrieval, bash, terminal, and PTC native consumption entry points are integrated with read scopes. File targets carry policy versions; invalid targets reject further reads; process leases are cancelled upon permission revocation. Python proxy read/write uses fixed directory handles from [storage/confined_files.py](../src/storage/confined_files.py) to avoid uncontrolled file opening after path checks. Linux 5.4 does not rely on Landlock or `openat2`; target machines must still empirically test bubblewrap and user namespaces.

The `workspace_id` in task code is merely an in-session task label mapped to `tasks/<label>/work`, not a global workspace selector. The session root is mounted read-only via a fixed directory handle, with only the current task's `work` directory writable; thus, standard file tools can read session materials using the same absolute paths. Python relative paths resolve from the task execution directory, while relative inputs for scenario submission and asset tools resolve from the session root, without falling back to the backend process directory. The returned `workspace_path`, `conversation_path`, and artifact `source_path` explicitly distinguish these locations. Shared assets must first be copied as inputs via authorized interfaces; direct reads from other sessions or service resource roots are prohibited. The execution view provides the Python standard library and explicitly listed numerical/image packages, isolates network access, and uses private HOME/temporary directories; it fails if isolation capabilities are missing. GPU and production networks require formal tools.

Sub-agents do not directly inherit the parent directory. Specified inputs are frozen into read-only snapshots, and drafts are returned to the parent via the Host's restricted handoff. Stage reviews remain with the parent session, while draft judgments use the execution session root. The parent-child relationship does not grant arbitrary file read access, and sub-preparation drafts are not equivalent to accepted production artifacts.

Deployment switches must still handle existing processes and terminals under old permissions. Revocation handling and unit tests in the source code do not imply that old handles, processes, or remote jobs from production instances have been reclaimed.

## 4. PostgreSQL v6 and fixed queries

The current PostgreSQL database has **20 tables**: `schema.py` declares 19, and `migrations.py` separately maintains `benchforge_schema_versions`. There is no SQLite fallback for business operations. DSH native JSONL and Host domain continue to use official interfaces and are not counted in these business tables.

| Group | Table |
| --- | --- |
| Migration Ledger | `benchforge_schema_versions`, `benchforge_migrations` |
| Identity | `workspaces`, `workspace_sessions` |
| Asset | `assets`, `asset_versions`, `asset_grants` |
| Authoritative Documents and Search | `pipeline_documents`, `dsh_session_documents` |
| Runtime | `runs`, `work_items`, `events`, `benchforge_request_keys` |
| Operations and Reviews | `operations`, `reviews`, `active_plans`, `native_jobs`, `dataset_groups` |
| Historical ID Mapping | `legacy_review_ids`, `legacy_events` |

v5 adds session identity, relational constraints, and RLS; v6 adds personal library authorization, asset provenance, and `pipeline_documents`. JSON fields use JSONB; some historical time fields retain their original representation without full conversion of all legacy data. Legacy relational constraints are added as `NOT VALID`, checking new writes, but historical validation, cleanup, and `VALIDATE CONSTRAINT` still require explicit migration.

`pipeline_documents` stores service documents with revision numbers, rejecting overwrites of concurrent modifications by comparing versions. `dsh_session_documents` is a rebuildable search index of official session observations and does not replace the original conversation. The Host extends the native `SessionQueryEngine`; precise reading and replay remain the responsibility of official persistence.

The model entry point is `benchforge_records(resource, limit, after)`. The server endpoint is `/records`, supporting `runs/tasks/events/operations/reviews/plans/native_jobs`. Each page returns up to 100 items with limited fields and a cursor. SQL, expressions, or arbitrary table names are not accepted. Reading does not advance reviews, release stages, or resume production.

Queries use a dedicated reader role, prohibiting admin privileges, `BYPASSRLS`, table ownership, inherited write permissions, and schema CREATE. Read-only short transactions set timeouts and transaction-level identities; RLS checks validate workspace, session, Host, and permission versions. Connection pools do not retain the previous transaction scope. Trusted production services retain business write permissions.

Custom PostgreSQL settings are not credentials: the security premise is that the model cannot access connections or arbitrary SQL, and only trusted services set identities. `current_setting()` cannot be promoted alone as an authentication mechanism resistant to spoofing by arbitrary database clients.

`benchforge_app.py sync/serve` Integrated reader credential generation, schema initialization, and real login checks. Automatic creation requires the service administrator to have CREATEROLE; external databases are available. `database.reader_url_env` Configure pre-built roles. Existing passwords are not automatically rotated, and failures do not fall back to owner connections. Private connections remain in ignored committed credentials and `database.env`, Service JSON stores only environment variable names. See commands in [database README](../src/database/README.md).

## 5. Sharing complete 3D asset bundles

The shared objects for this round are **meshes, materials, textures, and necessary dependencies generated and formally registered upon completion of each round**, not the entire workspace, raw conversations, prompts, stage audits, or hidden answers. Images, masks, unregistered temporary meshes, and failed generations do not automatically become formal shared assets.

[asset_generation/shared_library.py](../src/capabilities/asset_generation/shared_library.py) and [storage/shared_assets.py](../src/storage/shared_assets.py) are responsible for:

1. Inspect full meshes, materials, and texture references. Dependencies must reside within the package; missing files, out-of-bounds references, or links prevent publication.
2. Freeze to the service-private `.shared-assets/bundles/<id>/`; the manifest records files, sizes, and content digests. These checks serve release version integrity and do not require repeatedly computing digests for all working files.
3. Register immutable `asset_version_id`, version, dependency versions, limited public metadata, and private sources. The database rejects updates to published versions, and service files are stored as read-only.
4. Automatically grants the generator `owner_id` read and derivation permissions for the personal library. **Current and future sessions of the same owner can reuse versions without reading the original conversation directory.** Knowing the asset ID does not grant permissions to other owners.
5. Modifications create derived versions or new assets, without rewriting versions used by other sessions. Top-level version authorization does not imply authorization of its dependencies.

Existing generated asset directories and resolution chains are integrated with the authorized version; continue using them via directories, imports, and SceneProgram references without browsing the shared storage root. Cross-session results do not return original session text, prompts, service paths, or complete private provenance. Metadata such as licenses must be filled in according to the true source; do not automatically presume public distribution rights.

Revocation or expiration blocks future service access but does not reclaim files already legally copied. There is currently no automatic physical garbage collection or complete multi-user asset management interface. There is also no feature to automatically publish existing generated directories without ownership verification.

Publishing existing GPU artifacts and reusing them in new sessions has been verified on the target machine: complete references and SHA-256 hashes for 532,462 vertices, 942,725 triangles, 1 material, 2 textures, and 7 files remain consistent. A new session with the same owner created after publication retrieved the asset via the real `GenerationTools` reuse entry point; it is invisible to other owners, and the source session and original generation directory are unreadable. Acceptance used an independent test schema and explicitly selected existing artifacts, without automatically migrating historical ownership, re-running GPU generation, or verifying final render appearance.

## 6. Isaac Sim and Service Proxy Reading

The simulation service uses `isaacsim_rpc.v1.SimulationService` gRPC. BenchForge validates native jobs, uploaded assets, and session/endpoint ownership for retained scenes/worlds. Knowing an external ID is insufficient for querying, controlling, overwriting uploads, or downloading. Strict session mode rejects global robot operations without independent world identity; this does not imply all native RPCs implement multi-tenant isolation.

Uploads first freeze inputs, then check references for USD/USDZ, URDF/MJCF, glTF/GLB, OBJ/MTL, etc. USD reads only layer metadata and does not open and traverse unauthorized Stages first; it rejects if parsers are missing. USD prim paths like `/World/Robot` are handled according to the protocol and are not treated as host paths. Native artifacts are downloaded according to the job manifest.

Consumer-side checks are integrated for nested reads in data import, brief/plan, image processing, report packaging, and asset conversion, not just the outermost JSON. See [DSH and Isaac Sim Interface Comparison](DSH-IsaacSim-Interface-Comparison.md). The official `50051` has not completed this round of switching; online capabilities and GPU results must be verified on the actual service.

## 7. Legacy sessions and database migration

Previous sessions can be viewed for continuation; tool permissions for shared old roots are not directly exposed without independent binding. The owner management entry point is `workspace_migration` in the `benchforgeWorkbench` Remote, with steps detailed in the [DSH README](../src/dsh/README.md#migrate-an-existing-conversation-workspace). Model tools and standard file fetches do not provide migration.

Host generates candidates from official session observations and PG session operation attribution; users explicitly select candidate IDs. Successfully natively written records under `tasks/` can be copied as editable drafts; completed session operation evidence is copied as read-only snapshots. Native maintenance operations keep the source idle; preview refresh is required if revision or file size/mtime changes. Targets are created via `sessionController.create`; source descriptions enter the native inbox log; old headers and events are not rewritten.

Currently, view at most the most recent 201 operations and 500 native file references; do not recursively scan old shared directories. Unattributed items, directory references, links, missing files, and evidence outside the workspace are not automatically migrated and remain in old records/admin paths. Migration does not transfer task control, stage pass status, or production attribution, nor does it allow new sessions to unconditionally continue old jobs.

Database history import is a separate explicit action: stop writes, backup, explicitly import from `database-import/<table>.jsonl`, preserving original files and old ID mappings. Normal queries do not import history, nor infer ownership from modifiable JSON. Old path namespaces are only used for mappings confirmed by management, not opened by default to every session.

## 8. Materials and incomplete acceptance

The preset provides seven `src/dsh/skills/` resources: `isaac-sim`, `fast-flux`, `fast-sam3`, `fast-da3`, `fast-trellis`, `fast-qwen`, and `dspark`. The Host publishes read-only copies, loaded by the native filesystem skill provider and `skill`. Skills explain workflows, while online guides/catalogs provide current parameters; resource existence, registration success, service availability, and real acceptance are recorded separately.

Remaining tasks before official release:

- Native Host persistence and restart recovery have passed; image/retrieval, terminal/PTC, stop, and undo still require integration verification on the target machine. See [Host integration README](../tests/dsh_host_integration/README.md) for entry points.
- Instance write-stop and configuration switch; verify reader/RLS, ensure old sessions remain viewable, handle explicit migration and independent roots for new sessions, and manage existing high-privilege processes.
- Reuse of existing GPU artifacts across new sessions has been verified via full mesh, material, texture, dependency hash, and source session isolation; automatic publishing after new GPU generation and final rendering appearance still require formal production acceptance.
- Formal `50051` switch, workbench display, cancellation, and disconnection recovery receipts. Preview `50053` passed real `Runtime` → `tool_api` upload, import, physics stepping, dual-camera capture, download, and shutdown. Access to job/world/asset from another session was denied. Ownership consistency was verified for 22 operations, 5 native jobs, and 2 resource documents. This is synthetic cube interface acceptance, not production scene quality acceptance.
- Verify ownership of existing data and `NOT VALID` historical constraints, conduct database recovery drills; rollback code does not substitute for database recovery.
- Throughput, p50/p95, connection pool/queue wait, and cancellation latency under the same load; functional tests do not prove low latency or absence of performance regression.

Deployment reuses existing Conda environments and standalone tmux startup scripts, does not use Slurm, does not upgrade unrelated dependencies, and operations reuse existing SSH connections. Source implementation, test passing, formal deployment, and production acceptance must be recorded separately.
