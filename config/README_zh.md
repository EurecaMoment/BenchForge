[English](README.md)

# 部署配置

仓库的应用部署配置统一放在 `config/`。从 `benchforge.example.json` 初始化 `benchforge.local.json`，服务地址、模型、数据库及 Isaac Sim 端点都从这一个私有配置生成。

| 文件或目录 | 用途 |
| --- | --- |
| `benchforge.example.json` | 可提交的默认配置模板，不含真实凭据 |
| `benchforge.local.json` | 当前实例的私有设置，由 `python benchforge_app.py init` 创建 |
| `generated/` | `sync` 生成的服务端、客户端、DSH 与数据库配置，不手工复制到另一实例 |
| `dsh.env` | 当前实例的私有环境变量与凭据，不提交仓库 |
| `dsh.env.example` | 私有环境文件的变量模板；操作暂存目录必须设置在任务工作区之外 |
| `compose.yml` | 托管 PostgreSQL 的 组成声明,凭据由创建的私营环境提供 |
| `task-environment.requirements.txt` | DSH 专用任务 Conda 环境的基础依赖版本;不包含模型推理服务 |

`task_environment` 配置专用任务环境：`prefix` 默认 `../.benchforge/task-env`（相对 `config/`），
`conda` 为可执行文件,`clone` 可指定已有环境的绝对路径作为离线复用源.
`python benchforge_app.py setup` 会创建它；已有部署可运行 `bash setup-task-environment.sh`，
`bash setup-task-environment.sh --check` 只验证依赖。已有专用环境中的包不会升级，补库时锁定
已装版本；缺少兼容依赖会明确失败，不能修改共享环境来凑齐。

每个资产模型提供商的`max_concurrent_requests` 独立限制本后端流程发送到该服务的并行 HTTP 请求,默认值为 3,允许范围为1到32──服务返回429/503 在现有资源等待流程处理时仍然依赖;请求等待和执行耗时写入后端日志,根据实验调整各服务的限制.

检查通过后生成 `generated/task-runtime.json`，记录解释器、版本和允许读取的依赖路径。
标准启动器自动让DSH shell 和`benchforge_task_code` 使用该环境──自定义 tmux 启动器需要对
DSH 与后端共同设置 `BENCHFORGE_TASK_RUNTIME` 为该投影的绝对路径，并将其 `python` 所在
`bin/` 加到 **DSH 进程**的 `PATH` 首位。后端继续使用原服务解释器和原 PATH，只有
`benchforge_task_code` 根据投影选择任务解释器。环境仅可读，任务仍只写本会话工作区；不会开放
仓库、第三方组件源码或整个Conda安装目录──

显式传入配置路径仍受支持；同机多实例可以使用各自部署目录下的 `config/`。相对配置路径以引用的服务配置所在目录为基准。Python 服务及客户端共用 `service_access/service_config.py`，DSH 的语言入口通过共同配置样例核对行为。

场景看图复核默认使用提交或重试时生产会话选中的主模型。配置附加模型时，`models` 中对应条目的
`dsh_provider` 是 DSH 提供方 ID，`api` 可设为 `openai-completions` 或 `openai-responses`。
支持看图的条目在 `input` 中声明 `image`，密钥继续通过 `token_env` 引用 `dsh.env`。如需为复核指定固定模型，
可显式配置主提供方的 `roles.scene`。独立服务调用沿用服务配置中的模型。
交互输出与重试上限可用 `dsh_max_tokens` 和 `dsh_retries` 单独设置。
`benchforge_model_eval` 默认调用有HTTP端点的模型条例, `evaluation: false` 仅供对话的模型可被排除在默认名单外.
现有CPU PhysX 交互模板可通过 `server.isaac_cpu_python` 指向部署中已安装 OVPhysX、OVStage 和 OpenUSD 的解释器──该配置供服务端执行,工作区无需安装──
需要公开传感器输入的模型可在 `models` 配置中声明 `observation_adapters.sensor_table` 或 `observation_adapters.sensor_files` 的支持通道──数值表可配置 `max_sensor_table_cells`;文件表示仅用于实际支持该格式的答案端点──

评测可用 `api` 选择聊天完成或答案──输入仅限于公开题目和媒体,标准答案留给评分机──

在 `dsh.env` 中将  `TMPDIR` ,我知道. `TMP` 和  `TEMP` 指向任务工作区以外的可写目录 DSH 启动器将这些配置传输到工具进程,以限制操作创建私有暂时存储目录;不要在系统环境中再覆盖它们.

DSH捆绑必需的 `src/dsh/cordis.patch.yml` 属于插件声明;构建配置"",协议方案"",生产配套和测试样本保留在各自的模块中,不混入部署设置――

BenchForge 预设按已配置模型的窗口和回答预算生成压缩策略。256K 窗口、128K 回答上限时，
`headroomTokens=32768` 摘要 `maxTokens=16384` 实际输入触发点为9804个代币 (包含系统提示和工具定义)
主模型上下文、回答上限和推理强度保持原配置。`sync` 与预设安装/更新都会补齐缺失策略；
操作者显式配置的原生 `modelPolicies` 优先，不会被生成器静默覆盖。
`benchforge-summary-policy.targetTokens` 默认为 4000，只指导检查点正文，不截断正常回答或必需的用户约束。
工作台显示实时生产进度。审核放行、新的失败诊断和采集结果通过各自的业务事件通知生产会话。
场景工具的 `reportMaxChars=6000` 为原生结果裁剪预留空间，支持 `json_pointer`、`offset`、`limit` 和 `detail=true`；
原始证据始终完整保留，概览和分页都明确标记未读部分，不能作为验收通过的依据。

### Isaac Sim 采集并发

在 `providers.IsaacSim4A100.capture_workers` 在填充路由器后面各个独立工人的gRPC地址后,调度器会按可取采集工作项目的有效租,工人健康与队列,主机内存余额调整准入. `max_concurrent_captures` 控制总上限. `capture_workers` 时沿用固定并发配置.

通过已有的操作员认证访问`GET /scheduler/capture-capacity`,可查看当前目标,在途径数量,可领取数量,各员工的健康采样和调节原因.

### Isaac Sim 轨迹与场景预览

登记历史轨迹时,若原上传作业未保存文件摘要,可在私有配置的`providers.IsaacSim4A100.trajectory_asset_roots`中将原始gRPC端点映射到仿真器资产目录,例如`{"127.0.0.1:50051":"/mnt/isaac/assets"}`──填写BenchForge 登记过程可读取、由部署维护者管理的实际绝对路径──新上传的资产使用原生上传回默认中的文件身份,此配置认为空──

在启动预览部署时,可在私人配置的`providers.IsaacSim4A100`中设置`interactive_preview`──物理稳定后,BenchForge 通过同一个gRPC 服务提交`scene.preview`,将服务返回版本化 PNG 显示在工作台──正式采集的分辨率、采集和标记由采集配置控制──

```json
{"size": 1024, "spp": 4}
```

### node1 服务日志

节点1的DA3、FLUX、SAM3、 TRELLIS 和IsaacSim的GRPC、场景、预览服务共享 `config/node1-service-logs/99-benchforge-logs.conf` ◎系统将标准输出和标准错误添加到 `/slow_share2/jby/benchforge-logs/node1/<服务名>.log` 其中 `%N` 展开为服务名. 修改共享盘位置时,先创建可写的服务账号新目录,再更新配置,执行. `systemctl --user daemon-reload` 在工作结束后重新启动相应服务. `readlink /proc/$(systemctl --user show spatialforge-trellis -p MainPID --value)/fd/1` 核对实际写入路径──

在已关闭场景上换机位时，可以在 `providers.IsaacSim4A100.grpc` 设置 `retainedCaptureEndpoint` 指向共享同一场景存储的采集网关，格式为 `host:port`。原场景的创建和放行回执继续绑定原端点。四卡 CUDA 服务支持 `retainedCaptureStrategy` 取 `view_parallel`（不同机位分配给各卡）或 `sample_parallel`（四卡分担同一机位的样本）。单卡部署保留两个字段的空值。
