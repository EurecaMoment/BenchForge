[Chinese translation](README_zh.md)

# Deployment configuration

The deployment configuration of the warehouse application is unified into `config/`. From `benchforge.example.json` initial to `benchforge.local.json`, service addresses, models, databases and Isaac Sim endpoints are generated from this private configuration.

| Documents or directories | Useful |
| --- | --- |
| `benchforge.example.json` | Default configuration templates that can be submitted without authentication |
| `benchforge.local.json` | Private settings of the current instance, created by `python benchforge_app.py init` |
| `generated/` | `sync` generated server end, client, DSH configured with a database, not manually copied to another instance |
| `dsh.env` | Private environment variables and evidence in current instances, not submitted to warehouses |
| `dsh.env.example` | Template variables for private environment files; the Operating Temporary Directory must be set outside the task area |
| `compose.yml` | Compose declaration of PostgreSQL host that credentials are provided by a private environment generated |
| `task-environment.requirements.txt` | DSH dedicated task Basic dependent version of the Conda environment; does not include model reasoning services |

`task_environment` Configure the dedicated task environment: `prefix` By default `../.benchforge/task-env`(relative to `config/`),
`conda` can execute files for Conda, and `clone` is able to specify the absolute path of an existing environment as an offline reuse source.
`python benchforge_app.py setup` will create it; `bash setup-task-environment.sh` has been deployed to run it,
`bash setup-task-environment.sh --check` only verifies dependency. Packages already in a dedicated environment will not be upgraded and locked when supplied.
Version installed; lack of compatibility dependence will clearly fail and cannot modify the shared environment to fit.

The `max_concurrent_requests` of each asset model provider independently limits the backend process to send the service a parallel HTTP request, with a default value of 3, allowing a range of 1 to 32. When the service returns to the 429/503, the process is still processed according to the existing resources; the request waiting and execution time is written in the backend log, which allows the service to be adjusted according to a test. This restriction is the ratio of the entire array of the model service itself to the GPU in the process, without replacing the model.

Checks the `generated/task-runtime.json`, recording interpreters, versions, and dependency paths that allow reading.
The standard launcher automatically lets the DSH shell and `benchforge_task_code` use the environment.
DSH set the absolute path of the projection with `BENCHFORGE_TASK_RUNTIME` at the rear end, and set its `python` to the right of the projector.
`bin/` adds the first `PATH` to the **DSH process**. The rear end continues to use the original server interpreter and the original PATH, only
`benchforge_task_code` Select Task Interpreter based on projection. The environment is read-only, the task is still written in the session workspace only; not open.
Warehouse, third-party component source code or entire Conda installation directory.

Clear input configuration paths are still supported; multiple instances of the same machine can be used under their respective deployment directories. `config/` The relative configuration path is based on the service configuration directory referenced. Python Sharing services and customers `service_access/service_config.py` And the Lord is with us. DSH The language input is verified by co-configuration samples.

The scene shows the main model of the production session selection when submitting or retesting by default. When configuring the add-on model, the corresponding items in `models` are
`dsh_provider` is the DSH provider ID, and `api` can be set to `openai-completions` or `openai-responses`.
The entry that supports viewing the chart states `image` in `input`, and the key continues to refer to `dsh.env` via `token_env`. If required for the specified fixed model to be reviewed,
The `roles.scene` of the explicitly configurable host provider. The model in the service configuration for independent service calls.
Interactive output and re-testing limits are available separately for `dsh_max_tokens` and `dsh_retries`.
`benchforge_model_eval` excludes models with HTTP endpoints from the default call list. `evaluation: false` can exclude models for dialogue only.
The existing CPU PhysX interaction template can be used by `server.isaac_cpu_python` to point to the interpreters of OVPhysX、OVStage and OpenUSD that are installed in the deployment. This configuration is executed for the server end without installation in the workspace.
Models that require open sensor input can declare the path `observation_adapters.sensor_table` or `observation_adapters.sensor_files` is supported in the `models` configuration. The numerical table can configure `max_sensor_table_cells`; the file represents only the Response endpoints that actually support this format.

`api` can be used to select Chat Completions or Responses. Input is limited to open topics and media, and standard answers are left to the raters.

In `dsh.env`, `TMPDIR` , `TMP` and `TEMP` refer to writeable directories outside the task workspace. DSH launcher will pass these configurations to the tool process, allowing limited operations to create private temporary directories; do not cover them again in systemd environment.

DSH bundle required `src/dsh/cordis.patch.yml` belongs to the plug-in declaration; the configuration, protocol schema, production formula and test samples are maintained in their respective modules, not mixed with deployment settings.

BenchForge is set to compression strategy according to the configured model window and responds to budget generation.
`headroomTokens=32768`  `maxTokens=16384` abstract, the actual input trigger point is 98304 tokens (includes system tips and tool definitions).
In the main model, the context responds to the upper limit and the reasoning intensity remains the original configuration. `sync` complements the missing strategy with the default installation/update;
Native `modelPolicies`, which is explicitly configured by the operator, is preferred and will not be silently covered by the generator.
`benchforge-summary-policy.targetTokens` defaulted to 4000, only instructing checkpoints to be correct, without interrupting normal responses or required user constraints.
The workstation shows production progress in real time. Audit releases, new failures diagnostics and collection of results are notified by the production meeting through their respective business events.
The `reportMaxChars=6000` of the Scenario Tool cuts the reservation space for the native result, supporting `json_pointer`, `offset`、 `limit` and `detail=true`;
The original evidence is always preserved in its entirety, and both the overview and the split page clearly mark the unread portion and cannot be used as a basis for acceptance.

### Isaac Sim collected simultaneously

 `providers.IsaacSim4A100.capture_workers` After filling in the gRPC addresses of each individual worker behind the router, the scheduler will access access the worker's health and queue, memory balance adjustments according to the available collection items, effective leases, and the host's memory balance. The actual work is still submitted through the original service terminals. Each available worker is provided with an execution location. When the gateway has a queue task, or the same worker has accepted multiple operations, the worker suspends the contribution of additional prepared positions. All workers are backed up when they are pressed, suspended new collection, and wait for the work to be completed naturally. `max_concurrent_captures` Control of the maximum. `capture_workers` It is also used in fixed and parallel configurations.

`GET /scheduler/capture-capacity` can be accessed through existing operator authentication to see current targets, number of routes, number of available routes, health sampling and regulation reasons for each worker.

### Isaac Sim Trajectory and Scene Preview

When registering the historical trajectory, if the original upload operation does not save the file summary, the original gRPC endpoints can be mapped to the simulation asset directory in the privately configured `providers.IsaacSim4A100.trajectory_asset_roots`, such as `{"127.0.0.1:50051":"/mnt/isaac/assets"}`. Fill in the BenchForge registration process readable. The actual absolute path is managed by the deployed maintainer.

In addition to the private configuration, the preview can be accessed on a pre-enabled deployment. `providers.IsaacSim4A100` It's in there. `interactive_preview` After the physical stabilization, BenchForge It is also available on the same gRPC service. `scene.preview` The official collection of resolutions, samples and labels is controlled by the collection of configurations.

```json
{"size": 1024, "spp": 4}
```

### node1 service log

And then there's the DA3, the FLUX, the SAM3, the node 1. TRELLIS It's a great way to share gRPC, scenarios, previews and services with IsaacSim. `config/node1-service-logs/99-benchforge-logs.conf` Systemd adds standard output and standard error to the `/slow_share2/jby/benchforge-logs/node1/<service_name>.log`  `%N` Open as a service name. When changing the shared disk location, create a new directory to write to the service account, update the configuration, and execute it. `systemctl --user daemon-reload` It is also possible to use the service after the end of the day. `readlink /proc/$(systemctl --user show spatialforge-trellis -p MainPID --value)/fd/1` Check the actual writing path.

In closed-scene switching, `providers.IsaacSim4A100.grpc` can be set to `retainedCaptureEndpoint` to point to the collection gateway that shares the same scene storage, formatted as `host:port`. The original scene's creation and release continue to bind the original point. The CUDA service supports `retainedCaptureStrategy` with `view_parallel` (different locations are allocated to each card) or `sample_parallel` ((four cards share the same machine sample).
