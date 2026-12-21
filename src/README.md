[Chinese translation](README_zh.md)

# Source directories and boundaries of dependence

`src/` will use three mature processes as a built-in pipeline. Reusable implementation is concentrated in `capabilities/`, for process, HTTP and CLI input calls. Each capability is named after its actual responsibilities.

| Directory | Responsibilities |
| --- | --- |
| [`pipelines/`](pipelines/) | `catalog.py`: A collection of scenarios and data formulas. |
| [`capabilities/`](capabilities/) | Provides independent Python operational and corresponding field contracts and static resources. |
| [`server/`](server/) | HTTP, CLI, work area and training monitoring inputs, responsible for submitting requests to processes or independent capabilities. |
| [`database/`](database/) | PostgreSQL Connections, Unified Table Definitions, Migration and Transactions; not dependent on business capabilities or interfaces. |
| [`storage/`](storage/) | Perpetuation of workpieces, file locks, scene operations, work area tasks, phase review and training records. |
| [`service_access/`](service_access/) | Configuration, HTTP and OpenAI protocol access, context requests, progress recording and process control. |
| [`dsh/`](dsh/) | DSH Preset, Host service installation, tool adaptation, desktop projection and Typert Remote contract |
| [`ui/`](ui/) | Workstation components, status and style, and browser pages for training monitoring. |

These capabilities are shared by the three built-in processes. Each of them has the decision-making and stage status required by the process.

| The process | Content organized |
| --- | --- |
| [`scene_production/`](pipelines/scene_production/) | Planning scenarios, generating assets, queuing for collection, acceptance and repair. Creating, collecting, refining, expanding and preparing for asset conservation scenarios. |
| [`benchmark/`](pipelines/benchmark/) | Apply evaluation plans, binding steps and products, advance five evaluation phases, manage artificial reviews and progress. |
| [`spatial_learning/`](pipelines/spatial_learning/) | Organize training courses, perform space learning training, and compare A/B/C experiments with the same budget. |

| List of competencies | Operations and Resources |
| --- | --- |
| `asset_generation/` | Asset generation, layout references, grid processing and asset review. |
| `benchmark_design/` | Assessment of design contracts, templates and tests. |
| `capture/` | Scope of collection, image quality inspection and general observation evidence. |
| `data_acquisition/` | Simulator collectors, evidence import, cleaning and measurement. |
| `dataset_authoring/` | Subject matches, evidence datasets, space assignments generated, packaged and exported. |
| `evaluation/` | Assessment of protocol scores, baselines and reports, and space mission scores and assessments. |
| `isaac_sim/` | Isaac Sim native A100 gRPC, operational feedback, scene compilation, concurrent collection and evidence adaptation. |
| `literature/` | Research materials are extracted and organized. |
| `scene_authoring/` | SceneProgram contracts, directory of real assets, geography, location, pre-checking and validation. |
| `scene_library/` | Scenario directory, source strategy, session selection, preview and correction of the context. |
| `task_catalog/` | Assessment of task templates and spatial capability charts. |
| `training/` | Independent model training executor that can be called. |

`capabilities/` It's not. `storage/` and `service_access/` It's just a matter of relying on the underlying modules and prohibiting reverse importation. `pipelines/` It's not. `server/` It's not. `ui/` and `dsh/` - What?
The evaluation process is responsible for projecting the completion of the activity evaluation plan to the scenarios, general queries and document indexation of the scenarios at the capability level.
The HTTP/OpenAI provider executes the model reasoning configuration, and the Isaac Sim connection and acquisition execution is managed by `capabilities/isaac_sim/`.

DSH installs only one `benchforge` default. The desktop opens, picks up, keeps the draft and execute in the same session.
`dsh/remote/` declares a workstation contract, and `ui/workbench/` uses the client calls generated accordingly to Host.
`ui/training_monitor/` uses independent training to monitor HTTP inputs.

Submit and retest rules at `pipelines/scene_production/lifecycle.py`, by the same directory
`service.py` is installed in Store; `storage/scene_jobs/` maintains transactions, leases, status conversions and release fences.
Batch pre-checks by `pipelines/scene_production/preflight.py` combination
Complete diagnosis of `scene_authoring/validation/` is limited by the adapter for `isaac_sim/scene_requirements.py`.
HTTP and DSH only convey structured results; fault grouping and access judgement do not enter the browser,
The field of scenarios is also not reverse dependent on specific simulators. Each pre-check preserves input snapshots, static warnings separated from the original live receiver.
Cross-processing is a product inspection by `pipelines/reviews/`, combined with the product inspection, without feedback between processes.
The number of common templates is `capabilities/task_catalog/allocation.py`.
The S4 split distribution with the actual delivery of S5 is determined by the evaluated `production_allocation.py` and Z respectively.
`delivery_contract.py` Coordinated Activity Plans.

`storage/operation_index.py` is responsible for the migration of the work area index and the screening of meetings.
`storage/native_jobs.py` is responsible for native simulation operations, and `file_lock.py` provides cross-process file locks.
The query input is at `server/workspace_operations.py`; DSH Host reads domain data through the service interface, without direct access to database tables.
Configuring the readings is without side effects, and only `apply_runtime_environment` can be executed by the service input call.

I'm going to go to [] DSH Developing specifications ](../docs/DSH-%E9%A2%84%E8%AE%BE%E8%83%BD%E5%8A%9B%E4%B8%8E%E7%BC%96%E5%86%99%E8%A7%84%E8%8C%83.md) The Commission is expected to continue to adopt
`defineTool` and `ctx.tools.register` contributing tools; Host has a process and session lifecycle, which is the same as the host.
`remote/src/` Declaration Stage Review, Progress and Scenario Product Agreement, which the UI reads through the client generated.
Business acceptance is not included in the front end, and backend resources are released with Host's `ctx.effect`.
The replicable measurement script is maintained in the capability directory only and is placed in the bundle `dist/task_support/` when constructed.

The regression test is located in the field `tests/`, DSH/front-end behaviour test adjacent to the corresponding module.
`tests/test_source_boundaries.py` checks the reverse dependence of the bottom layer and the Python module loop,
Ubuntu CI runs Python 3.11/3.12 and Node behavior contracts, branch coverage, PostgreSQL integration, native DSH integration, and browser integration.

The following is the task index, a complete list of version-controlled files to be queried using `git ls-files src`. Avoid manual maintenance of file trees causing leaks; new modules should update the task description for the corresponding fields at the same time.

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

Open running configurations, model templates and container layouts are unified into the warehouse root `config/`; the machine's private configuration should also be in the deployed `config/` directory and excludes version control. DSH requires bundle declarations, package lists, compile configurations and protocol/task data to retain their specifications, not mixed with running configurations.

The workstation runs a status query through the service end of the PostgreSQL authority record, the task file is a projection of the workpiece and a download. Example sessions use self-contained static data, and cannot cover real tasks with a false completion status in the file. JSON workpieces share strictly limited numerical sequencing and atomic release; access scope and domain authorization are still validated by their respective inputs.
