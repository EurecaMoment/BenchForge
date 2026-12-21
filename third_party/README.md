[Chinese translation](README_zh.md)

# Third party reliance

The following nine warehouses were introduced in the **Git sub-module**, retaining their source code, licenses and version history.
Submission of BenchForge to fix the specific version of each sub-module; warehouse addresses in the root directory
[`.gitmodules`](../.gitmodules) maintained and used in
[`dependencies.json`](dependencies.json) is registered in the .

| Directory | Source warehouse | Useful |
| --- | --- | --- |
| `FastTrellis2/` | [EurecaMoment/FastTrellis2](https://github.com/EurecaMoment/FastTrellis2) | TRELLIS.2 3D grid with PBR produced |
| `DSpark4A100/` | [EurecaMoment/DSpark4A100](https://github.com/EurecaMoment/DSpark4A100) | Big model reasoning and service |
| `IsaacSim4A100/` | [EurecaMoment/IsaacSim4A100](https://github.com/EurecaMoment/IsaacSim4A100) | A100 and RTX 4090 deployment and unification of Isaac Sim gRPC services |
| `FastSAM3/` | [EurecaMoment/FastSAM3](https://github.com/EurecaMoment/FastSAM3) | SAM 3 Division and reasoning services |
| `FastFLUX2Klein/` | [EurecaMoment/FastFLUX2Klein](https://github.com/EurecaMoment/FastFLUX2Klein) | FLUX.2 Klein image creation and editing |
| `FastDA3/` | [EurecaMoment/FastDA3](https://github.com/EurecaMoment/FastDA3) | Depth Anything 3 meters depth, camera position and long video geometry |
| `FastQwen/` | [EurecaMoment/FastQwen](https://github.com/EurecaMoment/FastQwen) | Qwen model reasoning and deployment of source code |
| `vllm4tianshu/` | [EurecaMoment/vllm4tianshu](https://github.com/EurecaMoment/vllm4tianshu/tree/qwen4-35b-a3b) | Qwen4-35B-A3B BF16 inference and serving on Tianshu CoreX 4.3 |
| `deepseek-harness4BenchForge/` | [EurecaMoment/deepseek-harness4BenchForge](https://github.com/EurecaMoment/deepseek-harness4BenchForge) | DSH Agent and Web running |

Providers of `dependencies.json` in the `provider_submodules` configuration correspond to BenchForge.
FastQwen and vllm4tianshu are registered as independent deployment sources in `optional_submodules`.

## Downloaded

First download the main warehouse and all sub-modules, including their nested dependencies:

```bash
git clone --branch "${BENCHFORGE_BRANCH:-main}" --recurse-submodules --shallow-submodules https://github.com/EurecaMoment/BenchForge.git benchforge
cd benchforge
```

The BenchForge code is already available, and executed after a drag-and-drop update to the host repository:

```bash
git submodule sync --recursive
git submodule update --init --recursive --depth 1
```

It can be downloaded separately if you only need one library, such as:

```bash
git submodule update --init --recursive --depth 1 -- third_party/FastSAM3
```

`git clone` does not download the contents of the sub-module; GitHub's ZIP downloads do not contain the source code of the submodule.
`git submodule update` directories run in the off-time, without the need to manually copy other deployments.

## Installation and version updates

After downloading the source code, the operating environment, weight and services are configured according to the README configuration of each sub-module.
Sub-modules are independent optional dependency, initialized and deployed according to the actual needs of the service.
The availability of service calls also depends on the corresponding adapter, address configuration and service deployment, and cannot be inferred from the source code.
The libraries and their dependencies, powers and assets are licensed in their own documents.

When upgrading a library, the sub-module detects required submissions and submits the directory's version pointers from the main warehouse.
Normal `git submodule update --init --recursive` restores the main warehouse records and does not automatically track updates.

`benchforge_app.py dsh-setup` initializes and builds the DSH sub-module. The current version is `0.2.2-rc.3`.
Source and build requirements see [`config/benchforge.example.json`](../config/benchforge.example.json) of `dsh` ].
Upgrade the fork while updating the sub-module pointers and configuration versions, and run the `dsh-setup` again.

The repository also contains a source-only Hunyuan3D-2 geometry subset in `Hunyuan3D-2/`, with its upstream revision and license. It is used by the optional Hunyuan shape provider in FastTrellis2.

The Tianshu vLLM uses the `qwen4-35b-a3b` branch. See the [runtime integration guide](vllm4tianshu/tianshu/README.md) for building and serving.
