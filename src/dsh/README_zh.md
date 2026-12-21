[English](README.md)

# 集成DSH

这套装装有一个可扩展的工作台的定制**BenchForge**预设.
在当前对话中,按打开或关闭DSH的本地右侧边.
它保存了会议,草案,附件以及选定的阶段.
工作桌子关闭时开始.

在作曲家中实现**数据生产**,
通过`agentTeams.setEnabled`进行了这次对话.
编辑生产领域或重新开放工作台永远不会取代它.

| 位置 | 责任 |
| --- | --- |
| `presets/` | 编写官方标准预设,生成和安装个人资料 |
| `skills/` | 通过本地DSH技能提供商发现的包装组件使用指南 |
| `host/` | 分享会议范围,本机会议操作,交付和Python工具运行器 |
| `client/` | 浏览器表格和生成的捆绑;可编辑的视图直播在`../ui/` |
| `tools/` | 登记可重复使用的运营和内置流程入口点 |
| `tools/invocation/` | 在本地发送之前解决准确的公共工具名称和验证的工作空间参考 |
| `remote/` | 官方Typert发电机编制的Host/Client合同 |
| `workbench/` | 单个工作台的主机投影器和远程处理器 |
| `production/` | 产量预测,有限的进展提醒和持续的审查 |
| `context/` | 通过本地系统快速服务可复制的检查点指导 |
| `runtime/` | 没有商业状态或流程所有权的共享取消预期 |
| `build.mjs` | 生成Typert远程文物,并捆绑Host/browser输入 |
| `dist/` | 生成的包输入和资源;不包括版本控制 |

可重复使用的实现属于[capabilities](../capabilities/).
嵌入式组合属于 [管线](../pipelines/);它们选择步骤和
接受政策,而没有拥有底层服务的私人副本.
浏览器视图属于[ui](../ui/). 参见[完整源树](../README.md)].
浏览器进口远程合同和浏览器组件.主机处理器拥有授权
工作场所访问,服务通话和凭证.

## 构建和安装

使用Python 3.113.13和Node 24.9或后期.公共DSH依赖性被固定在
`0.2.2-rc.3` 更新子与目标带版本.

从存储库根:

```bash
python -m pip install -e '.[dsh,production]'
npm ci --prefix src/dsh
python src/dsh/presets/build_presets.py --package-imports --output src/dsh/cordis.patch.yml
dsh plugin --profile web add ./src/dsh
dsh --profile web --dump-config
```

`npm ci` 编辑源后,运行 `npm run prepare --prefix src/dsh` 现在,我们要去.
构建使用官方Typert生成器和TypeScript编译器,然后捆绑
运行`npm pack`在`src/dsh`中重建和
包装所有已发表的条目和资源.

套装默认为`python3`,`config/benchforge.local.json`和
对于DSH发射目录,`config/generated/benchforge-client.local.json`相对.
启动和同步部署配置与`benchforge_app.py init`
其他 `benchforge_app.py sync` 提供商URL和凭证属于部署
配置和发射环境.

对于现有配置文件,用`presets/build_presets.py`生成一个覆盖:
指定`--dsh-resolve-from /path/to/dsh-cli/package.json`,`--node /path/to/node`
`--python /path/to/python`, `--config <config-file>`, `--service-config <client-config>`
和`--output <overlay-file>`. 安装它
`python src/dsh/presets/install_preset.py --profile <profile-file> --preset <overlay-file>`.

`--dsh-root <checkout>`提供源支票的模块查找位置.
两种表格都解决了公开预设出口.
使用便携式包装或生成的覆盖.
之前的`benchforge-ui`和`benchforge`申报在`benchforge`中,
它不会重写保存的对话历史记录.
`hot_update.py` 通过公众更新部署配置 DSH 它们的接口.

对于现有部署,将更新的覆盖生成到单独的文件,
将它与`install_preset.py`合并;取代活跃的配置文件将会降低本地插件
预设读取当前目录从DSH的本地目录
运行时间背景,而不是`cwd`个性变量. 验证一个新的会议的第一个模型
在改变预设后,除了加载现有对话外,转换.

## 运行时间限制

紧缩政策在`presets/context_policy.py`中存在;它保护运营商
主机型的input/output限制. `context/summary_policy.mjs`
产品提醒使用可再生检查点指导
域状态指纹,而不是工具数量,以避免重复未回答的通知.
大场证据和飞机前报道提供了有限的概述
`json_pointer`/`offset` / `limit`选择器. `detail=true`返回完整的选择
原始报告和图像证据保持完整;不完整的视图没有完整的图像.
建立接受性.

在`skills/<component>/SKILL.md`中提供指南
在该组件目录内. 预设贡献了`benchforge-components`
通过`customSkillDirs`的文件系统提供商;本土的`skill`工具只加载
源叠加和npm捆绑都包括这些文件.
提供商不扫描额外的user/project根或监视存储库.
这限制了这个提供商的发现,而不是其他托管提供商的权限.

指南描述了公共BenchForge工具,input/output合同和限制.
它们没有部署凭证或机器特定服务地址.
预备服务和模拟器运行方案来自现场发现;
导游的存在永远不会证明其服务运行.
不需要访问`third_party`源来使用这些指南.
个人资料必须暴露包装的指南资源,只能读取或通过
值得信赖的技能提供商;单独的文档不强制访问文件系统.

- 场景工具调用配置的HTTP服务.FLUX,SAM3,DA3和TRELLIS推断
  服务器和权重属于第三方部署.
- 基准工具使用`server.cli`;空间学习工具使用
  `server.spatial_cli` 两个记录在选定的工作空间中的操作.
- 文件, shell 执行,任务,分类,路由和对话状态使用本地
  DSH 客户端插槽登记面板并切换;对话根仍然是原始的.
- 采集协会记录当前场景调用.当前场合工具处理背景
  没有退休的特工拦截.
- Isaac Sim 使用上游的水道 A100 根据GRPC协议 `capabilities/isaac_sim/` 现在,我们要去.
  `benchforge_isaac_sim`使用普通的Python工具执行器;
  产品的原始回执和下载的文物,
  工作台投影.
- 在配置文物目录的`scene-previews/`下保存场景视频;
  浏览器播放读取保存的文件.

工作桌面显示 S1 计划 S2 选出或新创作的场景, S3 收藏
(包括注释),S4问题,以及S5质量审查和交付.
阶段审查和生产决策属于拥有者服务.
[客户行为](../ui/workbench/DESIGN.md).

制作使用可播放的`benchforgeProduction`会话投影.
通过`dsh-storage-domain`等待审查通知的商店;步骤前和转站
一个承诺的公开审查
停止或取消的工作停留.
浏览器阅读这个投影,并通过现有的
它没有延续计时器或接受政策.

进展和延续通知包含从PostgreSQL中读取的打字审查快照,
包括其修改.重播该原生会议消息更新了投影;
一个旧的修改或修改不能取消当前的门.
没有完成一个阶段或提升它的数量.
试图除了自己之前的调用错误;无关或旧的同步
现场飞行前诊断和他们的准确程序快照
是S2文物,而不是S5交货报告或视觉验收证明.

工作台提出的明确生产请求启动了这一跟踪
只有推理或空白的最终答案不能取代
对于保存的结果. 主机要求最多继续 `maxStopRecoveries`
在同一轮和业务状态下,次数 (默认2)
`BENCHFORGE_PRODUCTION_INCOMPLETE`. 恢复通知可重复播放;只可阅读
用户取消会打断排队检查,
阻止他们迟到的回复恢复对话.

在接受采访之前,Python工具和审查检查释放其管理过程.
在两个主机插件中,`cleanupTimeoutMs`默认为5000;
有15000年的`reviewTimeoutMs`截止日期.
`BENCHFORGE_PROCESS_CLEANUP_PENDING`,并保留手柄以后处置.
一个时间过关从来没有证实过程退出或批准一个阶段.
在相应的主机插件的`Config`.

审查阅读使用短暂,一致的仅阅读快照.
对于`reviewReadTimeoutMs` (默认10000),重复无同步尝试,在
没有阻断的`reviewRetryIntervalMs`间隔 (默认25),停止.持续
争端报告`BENCHFORGE_REVIEW_STORAGE_BUSY`;它从来没有批准任何阶段或
这些字段属于会议操作,采集和
收费政策插件.收费政策在发送之前立即阅读
在批准后,`tools/execute`,而不是缓存同步的防护结果.

## 批次现场前飞行

在采集或修复提交之前,打电话
`benchforge_scene_preflight({scene_program_path: "<complete task JSON>"})`.
它检查独立的字段,对象,支持组件,资产,保存的计划,
一次传输的摄像头声明和已知捕捉适配器限制.
工具没有启动模型或模拟,
没有修改候选人.

阅读完整的`issues`,`repair_groups`和`skipped_checks`.
与现有的原生和视觉证据,共同修复相关缺陷,
在重新采集之前,将修改完整的候选人预飞.
身体失败不再抑制了
截取图像可用时可进行视觉检查;未能接受仍会阻止出口.

`error` 阻碍入口. `warning` 确定一个研究的假设,
包括保守的边界重叠,包装填充不完整和房间边界.
这些都不证明碰撞,偏向错误,外观不好或被遮蔽.
`pending` 保持用户要求和正确的检查
资产;不要缩小,旋转或移除它们,只是为了沉默一个论.
通过静态检查并不能取代原生编译,运行时间物理,
每次视觉审查或场景接受.

HTTP终端点是`POST /scene-preflight`;运营商CLI也接受
`python -m server.scene_cli scene-preflight <scene.json>` 每个明确的检查和
输入未完成的提交保存了独立的报告和输入快照
产品根的`scene_preflights/<id>/`.`report_path`和`program_snapshot_path`
HTTP 错误总结是有限的.
`preflight` 字段保留了所有收集的数据.
报告,而原生工具则将每个问题和维修组都进行无需切割.

注册工具使用`defineTool`,一个明确的输出方案,取消
在未完成的用户审查期间,
静态检查;这不会释放阶段或授权采集.
编写规则在`capabilities/scene_authoring/validation/`中生动,适配器规则
在`capabilities/isaac_sim/scene_requirements.py`中,及其成分在
`pipelines/scene_production/preflight.py`. DSH和浏览器代码没有重复
现场接受规则.

在 `capabilities/benchmark_design/resources/production-stages.json`中进行阶段定义
计划者,运行者,预设和客户共享. Python 跑步者需要
具体情况 S2   `scene.acceptance` 其他 S3   `collection.validate`
在S4问题和S5包装之前.
当地`passed`文件不能批准场景.
来自答案文件使用`benchforge.native-derivation/v1`:支持确定性
模板 Oracle 从被接受的本土JSON选择器中播放,以及它们的来源
不支持的衍生品仍未经验证.
遗失的原生机器人轨迹仍然是`needs_evidence`,
计划返回`needs_plan_revision`. 工具标识是通过注册共享的,
通过`capabilities/benchmark_design/resources/tool-names.json`进行提示和UI.

S2 其他地方的景象,包括重用或新景象设计.
预览采集不代表生产轨迹. S2 审查 S3
收集观察,本地事件和注释,并验证其来源,
排列,分配和分区.`collection.validate`验证实实输入;
现有`evidence.validate`计划保留
他们的运营身份证和 `annotations.json` 其他项目,新计划保存 `collection.json` 现在,我们要去.
用户界面可以预览旧文件,但从来没有声明. S3 完整的 image/JSON 合在一起.

预设的`review-policy`模块使用公共`tools/execute`事件来读取
在发送前,持续的会议审查异步.
编辑任务草案,封锁新的生产提交,子和可执行
孩子的会议使用他们的父母审查.用户的远程控制可以
提前释放一个窗口;模型工具不能制造用户指令或
这是DSH发送政策,而不是操作系统的沙箱或一种方法
撤销已出于发送途径之外的工作.

预设 BenchForge 通过 `ctx.tools.setExecutor` 来选择一个本地执行器.
它委托时间表,方案验证,保证,取消和结果政策
为了 DSH 现在, `ToolExecutionPipeline` 其他 `executeToolBatch` 只有观察到的
`benchmarkforge_` 预写和声明的流程运营ID可以解决为
它没有复制工具,而且从来没有记录过
其他未知的名称保留原始错误.

执行器将该参数输入到
BenchForge 图像的相对路径.
对于一个不存在的绝对读取参考,只有一个确切的后续三组件
工作空间和其实际根允许原始维修的内部现有文件.
已有的路径,缺失文件名称,穿越和逃离的标志链接没有修复.
会议活动中仍有原来的调用; `meta.benchforgeInvocation` 记录
已解决的名称和已更改的字段,以及明确的纠正将返回模型.
工作台预测消耗了这些元数据.
仅保留用户内容,CLI操作ID和文件系统路径.

从存储库根中执行集中回归检查:

```bash
python -m pytest tests -ra
node --test src/dsh/host/session_operations.test.mjs src/dsh/production/lifecycle.test.mjs src/dsh/workbench/artifacts/artifacts.test.mjs
node --test src/dsh/tools/invocation/*.test.mjs src/dsh/tools/benchmark/guidance.test.mjs
npm run prepare --prefix src/dsh
```

这些测试采用受控回执来验证生命周期和验证行为;
没有认证模拟器控制器或生成的基准数据.

### 迁移现有对话工作空间

新的BenchForge对话得到了一个独立的主机拥有的工作空间.
虽然无约束性的对话仍然可读,但它的工具需要迁移.
拥有者管理入口是现有的`benchforgeWorkbench`遥控器
`view: "workspace_migration"` 这不是一个模型工具或文件传递路线.

在注册的DSH浏览器的开发人员中
控制台,调用身份验证的本地远程终端点来预览候选人:

```js
async function migrationCall(method, query, body) {
  const endpoint = 'benchforgeWorkbench/' + method;
  const response = await fetch('/api/' + endpoint, {
    method: 'POST', credentials: 'same-origin',
    headers: {'content-type': 'application/json'},
    body: JSON.stringify({type: 'client-request', rpcId: crypto.randomUUID(),
      method: endpoint, payload: {args: {query, ...(body === undefined ? {} : {body})}}}),
  });
  if (!response.ok) throw new Error('Migration request failed: ' + response.status);
  const reply = await response.json();
  if (!reply.result?.ok) throw new Error(JSON.stringify(reply.result));
  return reply.result.value;
}
const query = {view: 'workspace_migration', session_id: 'session-REPLACE_WITH_SOURCE_ID'};
const preview = await migrationCall('read', query);
console.table(preview.candidates.map(({id, relativePath, kind}) => ({id, relativePath, kind})));
console.table(preview.omitted);
```

选择保留的确切候选身份证,然后应用预览修改:

```js
const selected = []; // Paste the reviewed candidate IDs; [] creates a clean workspace.
const migrated = await migrationCall('write', query, {
  source_revision: preview.source_revision, selected,
});
console.log(migrated); // Open migrated.session_id using the ordinary conversation list.
```

东道主从DSH的注册文物投影和
PostgreSQL操作指数. 在 `tasks/` 下成功的母语写字可以复制
官方证据也必须属于已完成的操作
仅可读的资源快照.
在预览中明确列出的常规文件被复制;丢失,无所有,
报告外部,链接或目录引用,而不是回复扫描.
预览包括最新的201项操作和多达500个原生文件引用;
`truncated_operations` 报告操作限制.旧历史和文件仍然存在
在原始对话中可获得的证据.
工作空间仍然存在,不会成为可写的草稿.

选择使用候选人ID,而不是操作员提供的路径.
修改或选择的文件需要一个新的预览.主机使用原生无效
在复制附加源的同时维护;它通过
`sessionController.create`并将迁移起源通知记录在本地收件箱中
移动复制无任务控制,阶段批准
旧的会议标题和历史永远不会被重写.

## 当前生产集成

BenchForge 预设支持独立的场景子会话。子智能体按场景授权自行建模、预览、发布和验收。生产宿主跟踪持久采集作业与回执，推进独立任务，并在输出触顶或可恢复的传输异常后续接。正式阶段控制和工作区权限继续生效。工作台根据服务端的场景和数据集验收证据显示完成情况。

安装 `test` 可选依赖后，用 `python -m pytest tests -ra` 运行 Python 合同测试。Linux CI 还执行 Node、原生宿主与生命周期集成及浏览器集成测试。
