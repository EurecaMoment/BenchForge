[Chinese guide](../readzh.md)

# Third-party dependencies

BenchForge pins each submodule to a Git commit. The [dependency manifest](dependencies.json) lists the provider and optional model repositories. The workbench uses the DSH fork.

| Directory | Repository | Purpose |
| --- | --- | --- |
| `FastTrellis2/` | [EurecaMoment/FastTrellis2](https://github.com/EurecaMoment/FastTrellis2) | Mesh and PBR material generation |
| `DSpark4A100/` | [EurecaMoment/DSpark4A100](https://github.com/EurecaMoment/DSpark4A100) | Model inference and serving |
| `IsaacSim4A100/` | [EurecaMoment/IsaacSim4A100](https://github.com/EurecaMoment/IsaacSim4A100) | Isaac Sim adapters and gRPC services for A100, RTX 4090 and Tianshu |
| `FastSAM3/` | [EurecaMoment/FastSAM3](https://github.com/EurecaMoment/FastSAM3) | Prompted segmentation |
| `FastFLUX2Klein/` | [EurecaMoment/FastFLUX2Klein](https://github.com/EurecaMoment/FastFLUX2Klein) | Image generation and editing |
| `FastDA3/` | [EurecaMoment/FastDA3](https://github.com/EurecaMoment/FastDA3) | Depth and camera estimation |
| `FastQwen/` | [EurecaMoment/FastQwen](https://github.com/EurecaMoment/FastQwen) | Qwen model serving |
| `vllm4tianshu/` | [EurecaMoment/vllm4tianshu](https://github.com/EurecaMoment/vllm4tianshu/tree/qwen4-35b-a3b) | Qwen4-35B-A3B inference on Tianshu CoreX 4.3 |
| `deepseek-harness4BenchForge/` | [EurecaMoment/deepseek-harness4BenchForge](https://github.com/EurecaMoment/deepseek-harness4BenchForge) | DSH agent and web runtime |

## Install sources

Run the following commands from the BenchForge root to fetch all pinned revisions.

```bash
git submodule sync --recursive
git submodule update --init --recursive --depth 1
```

To fetch one provider, append its directory to the update command.

```bash
git submodule update --init --recursive --depth 1 -- third_party/FastSAM3
```

GitHub source archives omit submodule contents. Use a Git checkout for deployment. Follow each provider's documentation for weights, runtime packages and licensing. The [Hunyuan3D-2 subset](Hunyuan3D-2/) includes the geometry source, license and upstream revision used by the optional FastTrellis2 shape provider.

Run `python benchforge_app.py dsh-setup` to initialize and build the DSH fork. When updating the fork, align the submodule revision with the version in [the example configuration](../config/benchforge.example.json).

The optional vLLM runtime uses the dedicated `qwen4-35b-a3b` branch. See the [CoreX integration guide](vllm4tianshu/tianshu/README.md).
