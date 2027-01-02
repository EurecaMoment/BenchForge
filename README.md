<div align="center">
  <h1>BenchForge</h1>
  <p><strong>A Closed-Loop Agentic Workflow for Embodied Benchmark Construction</strong></p>
  <p>
    <a href="https://eurecamoment.github.io/BenchForge/"><img src="https://img.shields.io/badge/Project%20Page-254B76?style=for-the-badge" alt="Project page"></a>
    <a href="https://arxiv.org/abs/2609.13082"><img src="https://img.shields.io/badge/Research%20Paper-9D2940?style=for-the-badge&amp;logo=arxiv&amp;logoColor=white" alt="Research paper on arXiv"></a>
    <a href="https://arxiv.org/pdf/2606.12207"><img src="https://img.shields.io/badge/Survey%20PDF-75435A?style=for-the-badge&amp;logo=arxiv&amp;logoColor=white" alt="Survey paper PDF"></a>
    <a href="https://huggingface.co/datasets/benchforge"><img src="https://img.shields.io/badge/Benchmarks-F5C451?style=for-the-badge&amp;logo=huggingface&amp;logoColor=2F250E" alt="BenchForge datasets on Hugging Face"></a>
  </p>
  <p><a href="readzh.md">Chinese translation</a></p>
  <a href="https://eurecamoment.github.io/BenchForge/"><img src="website/assets/images/overview.webp" alt="The BenchForge workflow builds benchmark artifacts, verifies them, and uses provenance to repair failures." width="880"></a>
  <p><strong>Offline EQA</strong> · 60,000 questions &nbsp; | &nbsp; <strong>Interactive Embodied</strong> · 220 executable tasks</p>
</div>

---

[Project website](https://eurecamoment.github.io/BenchForge/) · [Research paper](https://arxiv.org/abs/2609.13082) · [Survey paper (PDF)](https://arxiv.org/pdf/2606.12207) · [Benchmarks on Hugging Face](https://huggingface.co/datasets/benchforge)

BenchForge composes reusable capabilities into three built-in pipelines for scene production, benchmark development, and spatial learning. The command line and HTTP service expose both workflows and individual capabilities. The DSH plugin adds one BenchForge preset with an expandable workbench. DSH is supplied by the pinned `deepseek-harness4BenchForge` submodule.

```mermaid
flowchart TB
  UI[Workbench UI] --> Remote[DSH Remote]
  Remote --> Entry[HTTP and CLI entry points]
  Tools[DSH tool bindings] --> Entry
  subgraph Pipelines[Built-in pipelines]
    Scene[Scene production]
    Bench[Benchmark]
    Learning[Spatial learning]
  end
  Entry --> Pipelines
  Entry --> Capabilities[Reusable capabilities]
  Pipelines --> Capabilities
  Capabilities --> Storage[Workspace and job storage]
  Pipelines --> Storage
  Capabilities --> Providers[Configured provider connections]
```

## Source directory

| Directory | Responsibility |
| --- | --- |
| [`src/capabilities/`](src/capabilities/) | Reusable scene, asset, capture, dataset, task catalog, scoring and training capabilities. |
| [`src/pipelines/`](src/pipelines/) | Built-in workflows, recipes, stage acceptance and experiment strategies. |
| [`src/server/`](src/server/) | HTTP and CLI entry points composing workflows, capabilities and job storage. |
| [`src/storage/`](src/storage/) | Files, workspace jobs, scene queues, stage reviews and training records. |
| [`src/service_access/`](src/service_access/) | Configuration, HTTP/OpenAI clients, execution context and process management. |
| [`src/dsh/`](src/dsh/) | DSH preset, tool registration, Host projections and Typert Remote contracts. |
| [`src/ui/`](src/ui/) | Expandable workbench and standalone training monitoring pages. |

Capabilities, storage and service access depend on lower layers. Pipelines, server, UI and DSH assemble the components above. The workbench reads and submits data over DSH Remote. Training monitoring accesses training records through its HTTP entry point. See the [source layout and dependency boundaries](src/README.md).

The `config/` directory holds deployment configuration. The `third_party/` directory holds pinned provider and simulation source.

## Standalone deployment and unified agent preset

Follow the [standalone Linux deployment](#standalone-linux-deployment) to install the Web service, BenchForge and a separate database in a new directory or on another machine. Use a separate project name, ports and workspace for each installation.

The `benchforge` preset opens the evaluation workbench in the right panel while retaining the current session, draft and execution state. Basic installation requires no GPU or model key. Model inference, image generation and simulator capture need separately configured providers.

## Current capabilities

- **Harness and workflows:** DSH plugin integration; a unified catalog of 587 built-in templates and support for custom templates; persistent pipelines that can resume; stage reviews; model and simulator adapters.
- **BenchForge:** scene programs, asset generation, simulation queue, capture evidence, operator review, and public data export. See the [integration guide](src/dsh/README.md).
- **Evidence and delivery:** keep model-visible questions separate from authority answers; record source and capture evidence; validate declared public assets before packaging.
- **Evaluation and training:** deterministic local scoring, dataset packaging, spatial capability templates, and local training tools.

The task/template catalog and the separate spatial-learning capability graph serve different purposes. Model predictions are candidate annotations, not ground truth. Ground truth must be derived from an accepted official source, executable task, or simulator evidence.

### Production workflow

The S1–S5 benchmark workflow freezes task and template versions, delegates independent scene construction and acceptance in S2, collects and registers native evidence in S3, generates questions from executable truth programs in S4, and audits and packages them in S5. Grouped production can advance independent shards when another shard is waiting. Shared evidence is bound to compatible scene versions, camera settings and native receipts. Three.js supports local scene previews and authored geometry; formal simulator evidence remains scoped to its capture contract. The Isaac Sim adapter supports native RGB-D, segmentation, calibrated trajectories and registered sensor observations, subject to the deployed backend and task contract.

The production service runs on Linux. Provider deployment guides retain NVIDIA A100, RTX 4090, and Iluvatar TG-V200 / CoreX profiles where supported. Hardware-specific runtime dependencies, weights and service addresses are configured independently. The repository's submodule revisions pin source, rather than the installed GPU drivers or model weights.

## Third-party provider libraries

[`third_party/`](third_party/README.md) includes pinned Git submodules for
the DSH runtime, FastTrellis2, DSpark4A100, IsaacSim4A100, FastSAM3, FastFLUX2Klein, FastDA3, FastQwen and the optional Tianshu vLLM runtime.
After pulling this repository, download their sources with:

```bash
git submodule sync --recursive
git submodule update --init --recursive --depth 1
```

These providers are optional for the base installation. Follow each provider's
own README to install its environment, weights, and service.

## Configuration

`config/benchforge.example.json` is the configuration template. `benchforge_app.py init` creates the private `config/benchforge.local.json`. Set ports, paths, models, the database, and the Isaac Sim gRPC endpoint in that file. `benchforge_app.py sync` generates the runtime files used by BenchForge, DSH, and Compose.

BenchForge uses one server configuration as the source for its execution mode and scene policy. In `production` mode, a valid scene policy is required. The client and DSH plugin read the resolved service URL and credentials without changing the server's environment.

The root `.gitignore` excludes local configuration and generated output.

## Verification

CI runs the complete Python and Node behavior suites on Ubuntu with Python 3.11 and 3.12, including branch coverage, disposable PostgreSQL integration, historical defect regression receipts, native DSH integration, and browser integration. GPU simulation requires a separately configured test environment.


## Standalone Linux deployment

Use Git 2.26 or later, Python 3.11–3.13 with venv, Node.js 24.9 or later, npm, Bash, a C/C++ toolchain, curl, ss and setsid. The managed database requires Docker Engine and Compose v2 with support for `--wait`. For isolated task execution, install bubblewrap and enable unprivileged user namespaces. Both the server and DSH must be able to find `bwrap` on their PATH.

### Install the application

Run these commands on the Linux server. Use an available set of ports and a unique Compose project name. This example assigns 3092 to the web interface, 3858 to the API and 55548 to PostgreSQL.

```bash
git clone --branch main https://github.com/EurecaMoment/BenchForge.git benchforge-3092
cd benchforge-3092
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dsh,production,research]'
npm ci --prefix src/dsh
.venv/bin/python benchforge_app.py setup
ss -lnt '( sport = :3092 or sport = :3858 or sport = :55548 )'
.venv/bin/python benchforge_app.py init --web-port 3092 --port 3858 --db-port 55548 --project benchforge-3092
```

Review `config/benchforge.local.json` before starting. Set `web.default_workspace` to the workspace for this instance. Supply model credentials through the environment variables named in your configuration. For an external database, configure a restricted reader through `database.reader_url_env` or grant the service account permission to create the reader role. See the [database guide](src/database/README.md).

### Configure DSH and start the services

```bash
.venv/bin/python benchforge_app.py dsh-setup
./start.sh
```

The setup command installs the pinned DSH revision and generates the BenchForge preset. The start script prints the authenticated web URL. Logs, process IDs and local session data live under `.benchforge/`. On your own computer, open a tunnel to the web port.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 13092:127.0.0.1:3092 your-user@your-server
```

Keep the tunnel open. Use the URL from the server with the local port 13092 and the original token. Select **BenchForge**, open the workbench and check that it displays S1 through S5. The [SpatialForge example](example/SpatialForge/README.md) uses its own workspace.

### Verify the installation

Run the following commands from the repository root on the server.

```bash
.venv/bin/python benchforge_app.py status
.venv/bin/python src/dsh/cli.py status --config config/generated/benchforge-client.local.json
```

The authenticated catalog response includes `benchforge.operator-catalog/v2` and the available sections. A fresh installation can report `model: unconfigured`. To diagnose startup failures, inspect `.benchforge/logs/benchforge.log` and `.benchforge/logs/dsh.log`. For a managed database, check the database container for the configured Compose project.

### Connect providers

Configure the endpoints you need in the local configuration, then run `.venv/bin/python benchforge_app.py sync` and `./restart.sh`. The [configuration guide](config/README.md) describes model roles and request defaults.

| Provider | Service |
| --- | --- |
| DSpark4A100 or FastQwen | OpenAI-compatible language and vision model endpoints used by the workbench and planning tools |
| FastFLUX2Klein | Image generation and editing |
| FastSAM3 | Text- or box-guided segmentation |
| FastDA3 | Depth and camera estimates |
| FastTrellis2 | Mesh and material generation |
| IsaacSim4A100 | Simulation, native evidence capture and task status via gRPC |

Set the Isaac Sim host, port and timeout under `providers.IsaacSim4A100.grpc`. Configure `token_env` and `tls_ca_file` when required. A capture timeout can leave the remote operation running. Check the operation ID before resubmitting. See the [Isaac Sim integration guide](src/capabilities/isaac_sim/README.md) and [service definition](src/capabilities/isaac_sim/grpc/simulation.proto).

### Connect to an existing backend

On a shared machine, set `client.service_config` to the service configuration file. For a remote backend, configure `service_url`, `operator_token_env`, `execution_mode` and `scene_policy_path` under `client`. Use the production scene policy that matches the backend.

```bash
.venv/bin/python benchforge_app.py sync
.venv/bin/python src/dsh/cli.py status --config config/generated/benchforge-client.local.json
.venv/bin/python benchforge.py setup
.venv/bin/python benchforge.py start --no-open
```

### Maintain an installation

Use `./restart.sh` after a configuration change. Use `./shutdown.sh --keep-db` to leave PostgreSQL running or `./shutdown.sh` to stop the instance and retain its database volumes.

Before upgrading, finish active jobs and back up the workspace, database, local configuration and customized DSH preset. For upgrades from older capture queues, follow the [migration instructions](src/capabilities/isaac_sim/README.md).

```bash
./shutdown.sh --keep-db
git pull --ff-only
.venv/bin/python -m pip install -e '.[dsh,production,research]'
npm ci --prefix src/dsh
.venv/bin/python benchforge_app.py setup
.venv/bin/python benchforge_app.py sync
```

If the DSH revision changed, run `.venv/bin/python benchforge_app.py dsh-setup` and reapply custom preset settings. Start the instance with `./start.sh` and repeat the catalog checks.
