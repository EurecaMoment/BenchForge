[Chinese translation](README_zh.md)

# Source layout and dependency boundaries

BenchForge provides three built-in pipelines. Reusable implementations reside in `capabilities/` and are called by pipelines and HTTP/CLI entry points.

| Directory | Responsibility |
| --- | --- |
| [`pipelines/`](pipelines/) | Workflow orchestration, recipes, stage acceptance, and recovery. |
| [`capabilities/`](capabilities/) | Independent Python capabilities, domain contracts, and static resources. |
| [`server/`](server/) | HTTP, CLI, workspace, deployment, and training monitoring entry points. |
| [`database/`](database/) | PostgreSQL connections, schema, migrations, and transactions. |
| [`storage/`](storage/) | Artifacts, file locking, scene jobs, workspace tasks, stage reviews, training records, question groups, and capture evidence. |
| [`service_access/`](service_access/) | Configuration, HTTP/OpenAI access, request scope, progress, and process control. |
| [`dsh/`](dsh/) | Preset, Host services, tool adapters, workbench projections, and Typert Remote contracts. |
| [`ui/`](ui/) | Workbench and training monitoring components. |

| Pipeline | Responsibility |
| --- | --- |
| [`scene_production/`](pipelines/scene_production/) | Scene planning, asset generation, queued capture, acceptance, and repair. |
| [`benchmark/`](pipelines/benchmark/) | Five-stage assessment production, plan and evidence binding, question generation, quality review and packaging. |
| [`spatial_learning/`](pipelines/spatial_learning/) | Training curriculum, spatial learning execution, and matched-budget comparisons. |

| Capability | Responsibility |
| --- | --- |
| `asset_generation/` | Asset generation, layout references, mesh processing, and review. |
| `benchmark_design/` | Assessment design contracts and validation. |
| `capture/` | Capture scope, visual quality, and observation evidence. |
| `data_acquisition/` | Evidence import, acquisition, processing, and measurement. |
| `dataset_authoring/` | Question contracts, evidence, executable answer programs, and dataset export. |
| `evaluation/` | Deterministic scoring, baselines, and reports. |
| `isaac_sim/` | Native gRPC, job receipts, scene compilation, concurrent capture, and evidence adapters. |
| `threejs/` | Programmatic scene rendering, preview publication, and incremental asset reuse. |
| `literature/` | Research material extraction and organization. |
| `scene_authoring/` | SceneProgram contracts, geometry, views, preflight, and acceptance. |
| `scene_library/` | Scene catalog, provenance, previews, and trajectory evidence. |
| `task_catalog/` | Task templates, spatial capability graph, and allocation. |
| `training/` | Model training execution. |

Capabilities, storage, and service access depend on lower layers. Pipelines, server, UI, and DSH assemble them. `tests/test_source_boundaries.py` checks forbidden reverse dependencies and Python import cycles.

The scene production lifecycle is in `pipelines/scene_production/lifecycle.py`. Scene jobs retain transactions, leases, state transitions and publication fences in `storage/scene_jobs/`. Preflight combines scene-authoring diagnostics and live simulator capabilities. The browser displays structured results, while authoritative acceptance belongs to the service.

Benchmark production uses shared allocation contracts, versioned templates and scene evidence, and independent question groups. `storage/question_groups.py` owns their capture subscriptions, receipts and delivery state. S4 allocation and S5 delivery are aligned with the active plan through the production allocation and delivery contract modules.

DSH installs one `benchforge` preset. Its workbench opens within the current session and retains the draft and execution state. `dsh/remote/` declares the interface used by the generated workbench client. Training monitoring exposes its own HTTP entry point. Tools register through `defineTool` and `ctx.tools.register`. The Host owns process and session lifecycles and releases resources through `ctx.effect`. Reusable measurement scripts live in the owning capability and are packaged under `dist/task_support/`.

`storage/operation_index.py` indexes workspace operations, `storage/native_jobs.py` records native job ownership, and `storage/file_lock.py` provides cross-process locking. Host queries use the server interface, and configuration loading is side-effect-free until the runtime entry point applies the environment.

Ubuntu CI runs Python 3.11/3.12 and Node behavior contracts, coverage, PostgreSQL integration, native DSH integration, and browser integration. See [the root README](../README.md) for deployment and [the test workflow](../.github/workflows/test.yml) for the current verification commands.

The following is a responsibility map. Use `git ls-files src` for the full tracked file list.

```text
src/
├── database/              # PostgreSQL infrastructure
├── storage/               # domain storage, authorization, artifact publication and authoritative queries
├── service_access/        # configuration, identity, provider access and cancellation
├── capabilities/          # independent capabilities, with no pipeline or UI imports
│   ├── asset_generation/  # generation, asset lookup and authorization
│   ├── isaac_sim/         # native gRPC, live contracts, capture and evidence
│   ├── scene_authoring/   # scene contracts, geometry and batch preflight
│   └── scene_library/     # scene sources, selection and artifact index
├── pipelines/             # orchestration, stage review and recovery
├── server/                # domain HTTP/CLI query and submission endpoints
├── dsh/                   # presets, Host, tools, skills and workbench projection
│   ├── workbench/         # Host assembly with separate query and projection components
│   ├── remote/            # shared Remote contract
│   └── skills/            # model-readable capability and API documentation
└── ui/                    # presentation and interaction; domain acceptance belongs to the service
```

Public configuration templates and container orchestration live in `config/`. Each deployment maintains its own private configuration outside version control. DSH bundle manifests, build settings, protocol schemas and task data live with their owning modules.

The workbench reads authoritative PostgreSQL state through the service. Workspace files are artifact and download projections. Example sessions use fixture data, and file contents cannot override formal task completion. JSON artifacts share finite-number serialization and atomic publication. Access scope and domain authorization are enforced at the owning entry points.
