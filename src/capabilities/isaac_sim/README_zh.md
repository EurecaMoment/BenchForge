[English](README.md)

# 集成Isaac Sim

### 预备场景的新摄像头视图

通过正常的持久场景捕捉来准备源.
物理学成功的步骤 `scene.close(delete=false)` 在配置的模拟器上.
在几何,材料,照明或物理变化时,修改.
视觉相似的工作具有独立的场景身份.

在开始的DSH对话中,一次与电流调用`benchforge_isaac_sim`
`workspace` 取代样本任务ID和设置的准备
提供多达32台相机,其中包括16台用于调查.

```json
{
  "action": "capture_views",
  "request": {
    "task_id": "sf_example.scene0",
    "revision": 0,
    "cameras": [
      {"id": "front", "position": [2, 0, 1.5], "target": [0, 0, 0.5]},
      {"id": "side", "position": [0, 2, 1.5], "target": [0, 0, 0.5]}
    ]
  }
}
```

操作将整个摄像头列表记录在一起,
在谈话的`operations/<operation_id>/`下发布每个相机的ZIP.
`views`以输入顺序列出输入ID和ZIP路径. DSH提供批量身份.
一个已经运行的DSH会话可以使用其现有的`action: "invoke"`与
`feature_id: "benchforge.capture_views"` ,! `request` 工具指南列出了这些
BenchForge 工作空间的运行,并与现场模拟器的发现.
从一个由主机发行的原始访问门票的CLI运营商,通过相同的JSON加
一个稳定的顶级`request_id`到 `python -m服务器.cli isaac_sim --工作空间 <workspace>
--config <mode-config> --输入 <request.json>`. 一次精确的重试可以重新发布相同的曝光.
使用新的请求ID或DSH工具调用,以便再次接触.

使用原始对话的持有者身份证和签署的`X-BenchForge-Scope`门票
`POST /capture/retained-view` 一个单次请求返回一个新摄像头. Python 没有任何
在验证的 `RetainedViewService(store, config).capture(body)` 中返回相同的ZIP字节
`access_context`.

```json
{
  "task_id": "sf_example.scene0",
  "revision": 0,
  "request_id": "camera-01",
  "batch_id": "survey-07",
  "expected_views": 16,
  "size": 1024,
  "spp": 256,
  "camera": {
    "position": [2, 1, 1.5], "target": [0, 0, 0.5],
    "focal_length_mm": 24, "horizontal_aperture_mm": 36
  }
}
```

在一批中,同时发送所有16个请求,并使用不同的请求身份证和所选择的摄像头姿势,
使用一个批量ID,所有者,来源修改,图像大小和样本数量.
`scene.capture` 一个模拟器广告
通过运行工作,`retained_view_publication`将每一个完成的框架发布.
在RGB,注释阵列,标签地图和校准后,HTTP请求会返回
一个模拟器只发布终端文物,
一个失踪的成员在30秒后会.
删除两个批量字段,以便单次查看.完成请求的精确重复尝试将返回该框架的
使用新的识别符来进行新的曝光.

每个反应都包含原始的`rgb.png`,`annotations.npz` ,`labels.json`和`frame.json`.
原始数组键是 `depth_m` 现在 `range_m` 现在 `normal_world` 现在 `instance_id` 现在 `semantic_id` 并且
`valid` 框架的元数据包括源改,新的染工作和视图ID,结的物理点击,
视野水平,像素内在和分辨率.
`frame.json.delivery_timing` 记录当 BenchForge 观察了整个本土框架,开始
在Unix秒钟内,下载,验证文件和验证框架.
如果另一台相机失败,仍可获得验证的视图.
终端成功和每一个要求的视图的持久发布后,远程清理会得到确认.

BenchForge 呼唤公众 `isaacsim_rpc.v1.SimulationService` 服务
其他 其他 相关 问题 ](https://github.com/EurecaMoment/IsaacSim4A100) 现在,我们要去.
后端时间表被采集为普通的租阶段.
需要BenchForge采集 daemon,设备锁定,回调终端点或本地Kit运行时间.

| 模块 | 责任 |
| --- | --- |
| `grpc/simulation.proto` 现在 `grpc/native.proto` 产生了结合, `protocol.json` | 上游协议和来源 |
| `grpc/transport.py` | 在模拟服务,限制式观察和基于表现的转移中保留的本土任务和功能 |
| `grpc/tasks.py` | 持久要求身份证,结的有效载荷和工作回执 |
| `grpc/receipts.py` | 在子工艺中每次请求和每次下载的所有权 |
| `tool_api.py` | 在 DSH `benchforge_isaac_sim`工具背后的工作空间操作 |
| `guide.py` | 与现场服务的发现响应相结合的模特可读性使用 |
| `authoring.py` | 可移植场景项目到美元编写 |
| `mesh_materials.py`, `usd_materials.py` | 没有纹理的PBR因素,面部材料和美元字体 |
| `native_geometry.py` | 从模拟器的美元出口中测量的边界和启用的碰撞器 |
| `scene_requirements.py` | 在排队前验证适配器能力 |
| `capture_contract.py` | 在上传之前,比较实际的import/edit请求字段与现场操作方案 |
| `capture_stage.py` | 进口,模拟,检查,采集和发布 |
| `evidence.py` | 原产品和注释转换 |
| `recovery.py` | 明确的简历或新尝试政策 |

设置`providers.IsaacSim4A100.grpc`为`config/benchforge.local.json`,然后
运行`python benchforge_app.py sync`和通常的backend/DSH发射脚本.
配置版本4一次迁移到版本5,保留模型设置
默认记录到1024像素和256spp.
实际采样率是配置的地板最大,
节目请求.`Health`提供了选定的发动机的最大图像
如果一个网关保留了旧的网关,
在新服务中,A100的工作,其原始身份证和请求回执仍然可使用.

未使用的本地套装收藏器 (`data_acquisition/collectors/isaac.py`) 和遗产
已删除了`capture_requests/`记录器辅助器.
维护的部署发射器没有使用任何路径.
之前进口的这些路径必须使用公共的gRPC采集入口点;
在 Git 中仍然可以恢复历史实现.

开始使用`benchforge_isaac_sim({"action":"guide"})`;使用
读取一个操作的`{"action":"guide","operation":"extension.asset.import"}`
发布范围和方案,或为一个目录特征`feature_id`.
没有 Git 版本检查或部署目录的发现.
总体对象方案不描述支持的字段.  `AVAILABLE` 平均
目前的准备性,而不是任务接受性;实际的工作结果和文物仍然存在
查看[DSHIsaac Sim接口地图](../../../docs/DSH-IsaacSim-%E6%8E%A5%E5%8F%A3%E5%AF%B9%E7%85%A7.md)
对于呼叫,来源位置和单独的部署接受记录.

DSH工具阅读发现并发送保留任务和目录功能
通过 `SubmitJob` 通过RTX快照,它使用了 `GetJob` 没有任何
`WatchJob` 现在 `CancelJob` 现在 `UploadAsset` 其他 `DownloadArtifact` 工具是什么?
申请人将返回本地工作证明与其原始工作证明,并要求身份证.提交未完成.
一个请求身份需要相同的有效载荷.
取消模拟器工作;该取消必须由服务部门确认.
工作空间,会议和模拟器终端点在
`storage/native_jobs.py` 状态,等待,取消和下载验证所有权
在与模拟器联系之前.历史工作需要匹配的会议
运营记录和结的回执.

原产资产界限使用仅使用CPU的`usd-core`阅读器.
适配器措施出口points/transforms和启用碰撞机,记录
导出文件,并将文件与采集证据保存.
不证实本地边界. 这不取代contact/support检查
或在实际模拟器上视觉接受.

独立的场景支持同时提交和观察,
可配置的限度捕捉容量.实际模拟和染
多部摄像头使用原生批量
最多为32个; 其他作者意见分为其他批次,
模拟器拥有每个世界内部的同步.

场景程序捕捉支持便携式几何学,注册的纹理网格以及选定的染器材料,灯光和注释.
适配器限制,并使用现场gRPC目录用于本地robot/world操作.
没有支持的要求明确失败;没有代理机器人,制造的运动,
RTX要求或合成接受取代.

要求日志和原生文物保持在任务尝试目录下.
出版物检查现有舞台所有者并保存以前的采集.
用户端模块使用普通操作回执和场景文物;它们不使用
进口gRPC,SQL或模拟器代码.

通过`defineTool`保持DSH注册的预设状态,
`ctx.tools.register`. `src/dsh/host/python_tools.mjs`具有子工艺寿命,
取消和清理;普通工具流程保持验证,
`src/dsh/workbench/artifacts/` 预示返回的
产品引用.原始操作元数据分配它们的阶段,包括
S3 为了 `world.collect` 没有模拟器特定的前端协议.

在显示文本中使用 **Isaac Sim**, **IsaacSim4A100**
提供商,以及** isaac_sim ** 对于集成模块和工具后.
提供商拼写仅出现在单向配置迁移及其测试中.

## 当前渲染与传感器合同

提交作业前，通过服务发现配置的模拟器操作及能力上限。TG-V200/CoreX 后端根据 worker 能力提供混合渲染和路径追踪模式。保留场景采集绑定版本化场景与相机、持久作业 ID 和逐机位回执。长作业可沿已有作业恢复。原生合同支持时，登记的轨迹观测可以包含 RGB-D、点云和 IMU。具身传感器挂载合同绑定相机与载体位姿，并检查相应标定和时间对齐。
