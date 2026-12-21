<div align="center">
  <h1>BenchForge</h1>
  <p><strong>A Closed-Loop Agentic Workflow for Embodied Benchmark Construction</strong></p>
  <p>
    <a href="https://eurecamoment.github.io/BenchForge/"><img src="https://img.shields.io/badge/Project%20Page-254B76?style=for-the-badge" alt="Project page"></a>
    <a href="https://arxiv.org/abs/2609.13082"><img src="https://img.shields.io/badge/Research%20Paper-9D2940?style=for-the-badge&amp;logo=arxiv&amp;logoColor=white" alt="Research paper on arXiv"></a>
    <a href="https://arxiv.org/pdf/2606.12207"><img src="https://img.shields.io/badge/Survey%20PDF-75435A?style=for-the-badge&amp;logo=arxiv&amp;logoColor=white" alt="Survey paper PDF"></a>
    <a href="https://huggingface.co/datasets/benchforge"><img src="https://img.shields.io/badge/Benchmarks-F5C451?style=for-the-badge&amp;logo=huggingface&amp;logoColor=2F250E" alt="BenchForge datasets on Hugging Face"></a>
  </p>
  <p><a href="README_zh.md">Chinese translation</a></p>
  <a href="https://eurecamoment.github.io/BenchForge/"><img src="website/assets/images/overview.webp" alt="The BenchForge workflow builds benchmark artifacts, verifies them, and uses provenance to repair failures." width="880"></a>
  <p><strong>Offline EQA</strong> · 60,000 questions &nbsp; | &nbsp; <strong>Interactive Embodied</strong> · 220 executable tasks</p>
</div>

---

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

Follow the [standalone Linux deployment](#standalone-linux-deployment) to install the Web service, BenchForge and a separate database in a new directory or on another machine. Existing FIT services, DSH profiles and files from other branches are unnecessary for this installation.

The `benchforge` preset opens the evaluation workbench in the right panel while retaining the current session, draft and execution state. Basic installation requires no GPU or model key. Model inference, image generation and simulator capture need separately configured providers.

## Current capabilities

- **Harness and workflows:** DSH plugin integration; a catalog of 89 tasks and 267 measurement templates; persistent pipelines that can resume; stage reviews; model and simulator adapters.
- **BenchForge:** scene programs, asset generation, simulation queue, capture evidence, operator review, and public data export. See the [integration guide](src/dsh/README.md).
- **Evidence and delivery:** keep model-visible questions separate from authority answers; record source and capture evidence; validate declared public assets before packaging.
- **Evaluation and training:** deterministic local scoring, dataset packaging, spatial capability templates, and local training tools.

The task/template catalog and the separate spatial-learning capability graph serve different purposes. Model predictions are candidate annotations, not ground truth. Ground truth must be derived from an accepted official source, executable task, or simulator evidence.

### Production workflow

The S1–S5 benchmark workflow freezes task and template versions, delegates independent scene construction and acceptance in S2, collects and registers native evidence in S3, generates questions from executable truth programs in S4, and audits and packages them in S5. Grouped production can advance independent shards when another shard is waiting. Shared evidence is bound to compatible scene versions, camera settings and native receipts. Three.js supports local scene previews and authored geometry; formal simulator evidence remains scoped to its capture contract. The Isaac Sim adapter supports native RGB-D, segmentation, calibrated trajectories and registered sensor observations, subject to the deployed backend and task contract.

The production service runs on Linux. Provider deployment guides retain NVIDIA A100, RTX 4090, and Iluvatar TG-V200 / CoreX profiles where supported. Hardware-specific runtime dependencies, weights and service addresses are configured independently. The repository's submodule revisions pin source, rather than the installed GPU drivers or model weights.

## Third-party provider libraries

[`third_party/`](third_party/README.md) includes pinned Git submodules for
the DSH runtime, FastTrellis2, DSpark4A100, IsaacSim4A100, FastSAM3, FastFLUX2Klein, FastDA3, and FastQwen.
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

The following command is executed on the Bash terminal of the **Linux server**, only the SSH channel in Section 6 is on its own
Computer execution. Each set is successfully executed and the next set is executed; failure is dealt with first, to avoid half-installation.
For example, select Web `3092`, API `3858` and database `55548` to be converted into your own empty port in Section 3.

### 0. Prepared to run environment

| Software | Requirements | Check the command |
| --- | --- | --- |
| Git | **2.26 or updated**, DSH installation script has this requirement | `git --version` |
| Python | Complete deployment with 3.11 or 3.12 or 3.13, and include venv/ensurepip | `python3.11 --version` |
| Node.js / npm | Node 24.9 or updated | `node --version`、`npm --version` |
| Docker Engine / Compose | Current users can use Docker; Compose v2 supports `--wait` | `docker info`、`docker compose version` |
| System tools | `bash`、 `ss`, `curl`, `setsid` , C/C++ compiling tools | `command -v bash ss curl setsid cc make` |
| bubblewrap | Used when executing the isolation task code; base page acceptance does not call it | `command -v bwrap` |

This article unifies the environment with `python3.11`; when 3.12/3.13 has been installed, simply create the environment below.
`python3.11` replaced this command with `.venv/bin/python`. The `python3` of the system may still be used.
3.8, don't just go ahead with the commands. You need to connect to the Internet to download the GitHub source code, npm/PyPI packages and PostgreSQL mirrors.

**While Conda is available, it is recommended to create a dedicated environment to avoid modifying Git, Node or Python for other projects:**

```bash
# When the new terminal does not find the conda, it first loads the initialization script for its installation location.
# Miniconda is the default location:
source "$HOME/miniconda3/etc/profile.d/conda.sh"
# Miniforge user modified:source "$HOME/miniforge3/etc/profile.d/conda.sh"

conda create -n benchforge --override-channels -c conda-forge \
  --repodata-fn current_repodata.json python=3.11 nodejs=24 'git>=2.26' -y
conda activate benchforge
git --version
python3.11 --version
node --version
npm --version
```

If you stop at `Collecting package metadata` for a long time, click Ctrl+C to end the creation and then use
[Re-testing of the conda-forge mirror ](https://mirrors.tuna.tsinghua.edu.cn/help/anaconda/) by TUNA.]
The following commands are only used to create a selection of mirrors and do not change the overall Conda configuration of other projects:

```bash
conda create -n benchforge --override-channels \
  -c https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge \
  --repodata-fn current_repodata.json python=3.11 nodejs=24 'git>=2.26' -y
conda activate benchforge
git --version
python3.11 --version
node --version
npm --version
```

If `benchforge` is prompted to exist, activate and verify the version first; use it directly when the environment is already compliant.
When it is not appropriate to change a name for the new environment, keep the old environment.

If you don't have a Conda, you can click on [Miniforge official installation instructions ](https://github.com/conda-forge/miniforge#install)]
Install and then execute the above created environment commands; tools that meet the version requirements already exist to skip the created environment.
After logging back into the server, `conda activate benchforge` is used first, and then into the warehouse directory.

Ubuntu/Debian When a system tool is missing, the administrator can execute:

```bash
sudo apt-get update
sudo apt-get install -y build-essential curl ca-certificates iproute2 util-linux bubblewrap
```

`benchforge_task_code` forced to perform Python in a bubblewrap; DSH session
`danger-full-access` does not remove this layer of isolation.
`bwrap` is not setuid, or according to [bubblewrap upstream description ](https://github.com/containers/bubblewrap)]
Compile to the user directory. Add its `bin` directory to the **BenchForge backend with the PATH** of the DSH startup process,
Restarting both services. PATH that modifies only the interface terminals will not update the services that are already running.
This installation requires the host to allow non-privileged user namespaces; it cannot be judged by `bwrap --version` alone.
The isolation commands should be executed and the task file verified by `benchforge_task_code` can be written, source and asset read only.
The host network is inaccessible. The tool refuses to execute in the absence of a sandbox, and will not automatically be downgraded to uninsulated operation.

Docker When not yet installed, press [ Docker Official Linux Installation instructions ](https://docs.docker.com/engine/install/)
Select the system, install the Engine and Compose plugin.
[Configure ](https://docs.docker.com/engine/install/linux-postinstall/) settings after installation;
After logging in again, confirm the following two commands are successful and continue. Do not run the entire Python/DSH with sudo to avoid permission issues.

```bash
docker info
docker compose version
```

### 1. Clone a deployment branch into a new directory

`benchforge-3092` is a standalone directory name for example deployments; a new name is changed when the same directory is available.

```bash
cd "$HOME"
git -c http.version=HTTP/1.1 clone --branch "${BENCHFORGE_BRANCH:-main}" --single-branch https://github.com/EurecaMoment/BenchForge.git benchforge-3092
cd benchforge-3092
git branch --show-current
```

The final line prints the selected branch. Use `develop-tianshu` for the Tianshu deployment and `main` for the upstream release. Run subsequent server commands in the selected directory.
Do not copy the old `config/`, `.benchforge/` or `.benchforge/backend/` deployed.
`-c http.version=HTTP/1.1` is only valid for this clone and is used to reduce GitHub on some network links.
Disconnect without modifying Git's global configuration. If the download still fails, save errors and check the network; confirm the target before retrying.
The directory has not yet been created and the directory already exists has been renamed, so do not delete the already deployed ones.

### 2. Install Python rear end and Node plugins

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dsh,production,research]'
npm ci --prefix src/dsh
.venv/bin/python benchforge_app.py setup
```

`.venv/` is the core and DSH auxiliary program environment, while `.benchforge/backend/venv/` was the backend environment.
`npm ci --prefix src/dsh` installs plugins, generates Typert declarations, composes Host services and packs Web Client.
This step is complete without launching the service or configuring the model or simulator.

### 3. Initialize this instance configuration

Check the three ports first; no output indicates that it is not currently being monitored. If there is an output, replace the three empty ports and enter the message.
Use the corresponding numeric values in the following initialization, start and channel commands. Do not stop the process of other people occupying the port.

```bash
ss -ltnp | grep -E ':(3092|3858|55548)\b' || true
```

```bash
.venv/bin/python benchforge_app.py init \
  --web-port 3092 --port 3858 --db-port 55548 --project benchforge-3092
```

After that, edit **`config/benchforge.local.json`**. When multiple instances are deployed on the same machine, each set uses separate instances.
`database.project` and port. Repeat execution of `init` will use the configuration already in the native file.

| Configuration keys | Useful |
| --- | --- |
| `dsh` | From the DSH fork synchronized to the configuration template, the sub-module path, version and build requirements. |
| `web.port` | DSH Web port. Temporary coverage is available for `BENCHFORGE_WEB_PORT`. |
| `web.default_workspace` | DSH's default workspace directory. It supports absolute paths and paths for relative profile file directories. It creates or duplicates a directory and registers the workspace when it launches. The value of `null` is the default behavior along the DSH when  is used. |
| `server` | Native BenchForge API ports, service addresses, product directories, scenario strategies and environmental variable names that are open to customers. |
| `database` | PostgreSQL port, Compose project name and password environment variable name. Set `url` or `url_env` when duplicating an external database. |
| `client` | DSH and CLI-connected BenchForge rear-end. By default, native service is used, and `service_config` or `service_url` can be filled in. |
| `providers` | Six `third_party/` providers; including OpenAI dialog model, four HTTP tools, and Isaac Collection. |

`init` and `sync` produce the service end, client and compose configurations under `config/generated/`.
The startup service automatically establishes and verifies independent PostgreSQL read-only roles, with credentials kept in a native private configuration. When duplicating an external database, the service account requires `CREATEROLE`, or the name of an environment variable that has a restricted read-onely connection specified by `database.reader_url_env`; the lack of permissions will explicitly stop and no administrator connection will be used to replace model queries.
`dsh-setup` generates DSH default. Relative paths in configuration are referenced in the `config/benchforge.local.json` directory.
For example, set `web.default_workspace` to `../workspaces/benchforge` and use the directory when the Web has not selected a work area after restarting.
After updating the DSH sub-module version, run `python benchforge_app.py dsh-setup` to build a locked DSH and then start Web.
Model keys are entered through the environment variables specified in each field. First initialization will generate missing database passwords and service tokens in this instance, and the resulting data will be stored in the database.
It's in a state of deployment that's been ignored by Git.

### 4. Install DSH and generate the full default

```bash
.venv/bin/python benchforge_app.py dsh-setup
```

This command initializes the `third_party/deepseek-harness4BenchForge/` sub-module to construct the DSH `0.2.2-rc.3`, which is noted in the configuration.
Then generate a homogeneous preset and desktop plug-in by default.
`config/generated/benchforge.local.yml` and
`.benchforge/runtime.json`. The first source code build may take a few minutes and should be seen at the end.
`Ready. Run: python benchforge.py start`, and the command to exit code is 0.

This must be done using **`dsh-setup`**** or the following equivalent command), which presets the service configuration access in Section 3:

```bash
# The first option is not required to be repeated.
.venv/bin/python benchforge.py setup --benchforge-config config/generated/benchforge-client.local.json
```

`benchforge.py setup` uses `config/generated/benchforge-client.local.json` by default in this example.
The `npm ci --prefix src/dsh` section 2 will be re-executed from the previous version when upgraded, and the `dsh-setup` will be run to update the default.
DSH is installed by default through a locked pnpm version; no need to copy another DSH deployed.

If this step shows `unexpected eof`, `SSL_read` or `schannel` connection errors when downloading DSH
Confirm network recovery using Git 2.31+ (Conda environment requirements recommended above), as follows:
Re-test and let the Git that is called for this installation also use HTTP/1.1; these environment variables are only valid in the command:

```bash
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.version GIT_CONFIG_VALUE_0=HTTP/1.1 \
  .venv/bin/python benchforge_app.py dsh-setup
```

The command is still submitted using a sub-module locked by BenchForge.

### 5. Starting this example

```bash
./start.sh
```

The script then starts the PostgreSQL, BenchForge and DSH examples, logs and PIDs are written into the current directory.
`.benchforge/`. Successfully, the Web addresses of the tokens are printed, such as:

```text
http://127.0.0.1:3092/?token=ACTUAL_STARTUP_TOKEN
```

The SSH terminals will not be terminated after the back-end service is separated from the terminal, and the SSH terminal will be shut down after successful installation.
Web ports use the `web.port` configuration of the machine itself.
DSH sessions and settings are kept in the current `.benchforge/dsh-home/` directory.

If there is no normal end or no new address, check the case log first; port monitoring alone cannot prove that the plug-in load has been completed:

```bash
tail -n 40 .benchforge/logs/benchforge.log
tail -n 60 .benchforge/logs/dsh.log
```

### 6. Open a web page on your computer

On your ** computer ** new terminal, replace `your-user@your-server` with server account and address
(Also available with SSH names):

```bash
ssh -N -o ExitOnForwardFailure=yes -L 13092:127.0.0.1:3092 your-user@your-server
```

This command is running continuously. It is normal not to return the prompt and keep the terminal open.
The full URL of the output is changed to `3092` and the port is changed to local `13092`.

```text
http://127.0.0.1:13092/?token=TOKEN_FROM_STEP_5
```

Local `13092` is occupied only by changing the port on the left side of the channel and synchronizing the browser URL.
The root address of a direct opening without a token can be returned to `dsh web authentication required`.
After entering the page, select **`BenchForge`** to create a new session.
Click on the dashboard to open the panel; when the model has not been configured, complete the model service configuration.

### 7. Acceptance of basic installation

Return to the server's warehouse directory to perform:

```bash
# Check the database container for the instance and the state should be healthy. External database instances skip this section.
project="$(.venv/bin/python benchforge_app.py setting database.project)"
docker ps --filter "label=com.docker.compose.project=$project" --filter 'label=com.docker.compose.service=database'

# To create a genuine, authenticated POST/catalog, no manual copying of tokens is required.
.venv/bin/python benchforge_app.py status
.venv/bin/python src/dsh/cli.py status --config config/generated/benchforge-client.local.json

```

The two directory queries shall be returned to `catalog_schema: benchforge.operator-catalog/v2` and `sections`.
The `model: unconfigured` indicates that the rear-end planning model has not been configured yet, and the basic installation allows this state.
Do not replace HTTP 200 with normal `GET /catalog` checks: GET will return to the introduction page and the actual directory interface is POST.

If the port is occupied, edit `config/benchforge.local.json` to `web.port`、 `server.port` or
`database.port`, then restart the instance. Web ports can also be temporarily covered with `BENCHFORGE_WEB_PORT=3090 ./start.sh`.

It also confirms that only one BenchForge is enabled to log in, and that the workstation switch can be opened and started without loading errors.
The page accepts the use of **`BenchForge`** sessions, binds the standalone workspace in this instance and unlocks the worksite, confirming
The workbench opens all five stages: S1 planning, S2 scene selection or creation, S3 capture and annotation, S4 question production, and S5 quality inspection and delivery. S2 counts scenes by accepted service identity. S3 follows the native capture and annotation contract, with previews treated as preliminary evidence.
Only seeing the default Standard dialog page of DSH can't calculate the success of the desktop installation.
**Spacesheet · SpatialForge Spaces** and roofed and inserted into the independent **Spaced BenchForge Example Spaces*** work area.
The work area is located in the example `DSH_HOME/examples/SpatialForge`, and the default is
`.benchforge/dsh-home/examples/SpatialForge`; the sample product is copied to the `example/SpatialForge/`,
The right-hand desktop can read sample lists, scenarios, and graphs. Imports do not call models or simulation services, and do not automatically execute historical tasks.
The examples retain a complete history, but the public assets cover only three scenes, 10 collected records, 25 questions; the deleted product mentioned in old history does not mean that it still exists.
The newly created production dialog still displays a blank state, not mixing instances or other instances of tasks. Reboot, not importing, not covering user modifications.
The user will not automatically recover after archiving or deleting examples. When missing examples packages or files are damaged, explicit error reporting is initiated; scarcity detection must include `example/SpatialForge`.
Only installing the npm default package does not include this large asset; the complete `sourceDirectory` instance directory can be configured on the `benchforge-examples` host line.
If you want to turn off auto-input, set `config.enabled: false` to the same host line.
These results verify the underlying deployment; Isaac images, generating model quality and real production throughput need to be validated respectively.

### 8. Configure the models and simulations you need

Business database unification using PostgreSQL, configuration and migration input see
[Database description ](src/database/README.md). First stop DSH and back end, backup work area when upgrading the old deployment,
First export the old account to `database-import/<table>.jsonl` and then execute `python -m server.database_migration --workspace /absolute_workspace_path --config config/generated/benchforge-server.local.json` for each old workstation.
After the verification of import counts is restarted. The migration does not delete the historical source file or rewrite the DSH original dialog file and output.

Set the provider in the **`config/benchforge.local.json`** editor. New examples are from
[`config/benchforge.example.json`](config/benchforge.example.json) Initialization, in the template
The `null` address indicates that the corresponding service has not yet been configured.

| `providers` entries | Interfaces to be configured |
| --- | --- |
| `providers` entries | Interfaces and DSH tools |
| --- | --- |
| `DSpark4A100` / `FastQwen` | Select a configuration main model, fill in the OpenAI compatible base URL and deployment model ID, for use with DSH Host, scenic planning and marking. Roles can be covered in `roles`; the explicit `reasoning_effort` is also used for background checks, and will not be delayed by optimization shutdown. |
| `FastFLUX2Klein` | `benchforge_diffusion` uses the Images API to generate or edit images. |
| `FastSAM3` | `benchforge_scene_sam3` calls Chat Completions to get the corresponding partition masks for text or box prompting. |
| `FastDA3` | `benchforge_depth` calls for Depth Estimations to save predicted depths, camera parameters and previews. |
| `FastTrellis2` | `benchforge_trellis` Submit 3D missions and download Y-up GLB. Register with the `benchforge_mesh_import` selected grid. |
| `IsaacSim4A100` | Production acquisition and `benchforge_isaac_sim` collaboration with A100 and RTX SimulationService. |

The four HTTP providers are configured with `/v1` ending in `url`, `model` and `timeout_seconds` respectively.
When authentication is required, enter the key variable name `token_env` of the provider, the value from the startup environment or
`config/dsh.env` read. Provider API parameters can be set in `request_defaults`, such as
FLUX's `num_inference_steps` or DA3's `process_res`.

Isaac Sim It's a common operating protocol. `isaacsim_rpc.v1.SimulationService` [Definition of protocol] ](src/capabilities/isaac_sim/grpc/simulation.proto)  `providers.IsaacSim4A100.grpc` Fill in `host` It's not. `port` and
`timeout_seconds`; optional `token_env`, `tls_ca_file`. `capture_timeout_seconds` is the observation period, and the  is the period of observation.
Overtime retains remote operation; `max_concurrent_captures` controls the number of concurrent back end scenarios, by default 4.

Starting A100 The warehouse. `serve-grpc.sh` And then it runs. `python benchforge_app.py sync` And reboot the rear end and DSH - What?
DSH native tool `benchforge_isaac_sim` is available through public tool registry and executor
capabilities、catalog、assets、upload、submit、invoke、status、wait、cancel、download。
Read the online catalog first and submit according to its schema; return job_id is accepted, and only SUCCEEDED and real products can prove execution complete.
It was cancelled. `GetJob` Verify the end of the operation. The service continues to preserve the accepted operations when the client is observed.

`benchforge_capture` depending on the `Health` option to share snapshots or durable USD scene collection. The location of the same scene uses the same physical state. The TRELLIS grid with the original PBR sticker is mapped via asset registration, USD import and formally collects retained materials. The back end downloads RGB, meter depth and independent instance labels, returns products and operations to the site receipt. The original assets are available for `asset_sources` or authorized uplinking. The robot uses open operating directories deployed by interaction with the world.

Local configuration for version 4 was moved from `sync` to version 5, before preserving the old configuration copy and unifying the provider's spelling, removing the old collection connection configuration.
Database history, sessions and product preservation. Old equipment leases need to run once
`python -m server.migrate_capture --config config/generated/benchforge-server.local.json`，
It saves snapshots before the migration and marks unfinished old collection records as requiring explicit restoration, without speculating on whether old operations are completed.

### 9. Stop, restart and update

The following commands are still being executed in this instance directory, and the installed operating environment should be in an active state:

```bash
# After modifying the local configuration, retain the database and restart the application.
./restart.sh

# Just stop applying and keep the database running.
./shutdown.sh --keep-db

# Stop all service in this instance; database volumes remain.
./shutdown.sh
```

For an upgrade of the selected deployment branch, back up local configuration and data, wait for jobs to finish, stop the application, pull the branch, and update dependencies.

```bash
BENCHFORGE_WEB_PORT=3092 ./shutdown.sh --keep-db
git pull --ff-only origin "$(git branch --show-current)"
.venv/bin/python -m pip install -e '.[dsh,production,research]'
npm ci --prefix src/dsh
.venv/bin/python benchforge_app.py setup
.venv/bin/python benchforge_app.py sync
./start.sh
```

Don't run `dsh-setup` again unless you really need to re-create the default, or your own model configuration covers .
The `config/generated/benchforge.local.yml` must be backed up when it is re-generated, and the additional items must be reconfigured after it is generated.
There are instances where the first switch to the DSH fork, or the drawn version updates the DSH sub-module pointer, first performs the above backup and then runs.
`.venv/bin/python benchforge_app.py dsh-setup`, then start the instance.
Prior to upgrading the older version of the example, press the previous section to update `config/benchforge.local.json` and retain the original database connection and workflow paths.
When started, the old plugin source path in this instance is updated. DSH Using the profile
[`src/dsh/presets/hot_update.py`](src/dsh/presets/hot_update.py) updated ].
When the old collection deployment switched to the A100 gRPC, the
[Isaac Sim Access and Migration describes ](src/capabilities/isaac_sim/README.md) backup configuration and migration queue.]
Historical product retention. The original A100 function can be retrieved with the same endpoint with the same operating ID and retrieved in the new version of the service. The migration to an empty operating library must first deal with old tasks that are still being executed.

### 10. Common failures and handling

| The phenomenon | Causes and treatment |
| --- | --- |
| `Git 2.26 or newer is required` | The current terminal is still using the old Git. Perform Section 0 environment activation and version checks, confirming that `git --version` is back running Section 4. Do not skip the official installation check. |
| `Python 3.10+ is required` / `BenchForge requires Python 3.11` | Selecting the old system Python; preparing 3.11, according to section 0, and creating `.venv`. |
| `venv` / `ensurepip` is missing | The Conda route contains the required components; the system Python route requires the installation of the corresponding version of the venv package, such as the `python3.11-venv`. |
| Docker `permission denied` / daemon not available | After the Docker has been officially installed and reconfigured, `docker info` will be successful. |
| Port occupancy | The new deployment replaces the empty port and independent `--project` before initialization; do not allow the startup script to misidentify other instances of listening ports. |
| `benchforge-scene-tools` profile of `ENOENT` | Run `benchforge_app.py sync` and restart it; re-run `dsh-setup` if the default path is changed. |
| `Cannot find module '@deepseek-ai/...'` | In the warehouse execute `npm ci --prefix src/dsh` and then restart the current instance. |
| The token is invalid. `dsh web authentication required` | Using the new URL of the current process; only replacing the port when passing through the channel, retaining the full token. |
| The port has been monitored but no new tokens | See the true error of `.benchforge/logs/dsh.log`; not all cases are inotify problems. |
| `ENOSPC: file watchers` is clearly visible. | The host file monitor quota is exhausted; administrators can either increase the inotify quota, or close the hot update in the current instance using the following method: |
| Page with no available model / Model request failed | After completing Section 8, verify the provider, model ID, address and credentials; the page can be opened that does not represent that the model has been configured. |

Closing current instances: Added at the top of the list at **`config/generated/benchforge.local.yml`**
The following entry is followed by the restart command in Section 9. This is an optional fix that will not be automatically added when generating the default:

```yaml
- id: hmr
  disabled: true
```

Added pre-backup: `cp config/generated/benchforge.local.yml config/generated/benchforge.local.yml.bak-before-hmr`.
After disabling, each configuration modification needs to be restarted; re-generating the default also needs to re-preserve the coverage.

## How to connect in the back end

This route applies to those who are specifically required to use the existing service, and independent deployments can use Section 07.
When the same machine is replicated, fill in the existing service terminals in `config/benchforge.local.json`'s `client.service_config`
The client reads the addresses, operator tokens and production strategies from the JSON file.

```bash
.venv/bin/python benchforge_app.py sync
.venv/bin/python src/dsh/cli.py status --config config/generated/benchforge-client.local.json
.venv/bin/python benchforge.py setup
.venv/bin/python benchforge.py start --no-open
```

When connecting across machines, fill in `client` with `service_url`, `operator_token_env`, `execution_mode`
`scene_policy_path`. The production model uses a valid strategy document that is consistent with the back end.
After inserting the specified environment variable, perform the above verification and start-up. `--benchforge-config` is still available to specify existing client files.

This route is not used. `start.sh` Create another database. It's been built. DSH Can be added
`--dsh-root /path/to/deepseek-harness`; newcomers install independently without this option.

## Development of checks

The DSH plugins can be reconstructed during development and the CLI input of the Python can be checked.

```bash
npm ci --prefix src/dsh
.venv/bin/benchforge --help
```
