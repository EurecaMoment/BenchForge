[English](README.md)

# BenchForge数据库边界

`database`是唯一一个BenchForge创建发动机的地方,
产品启动需要:
`postgresql+psycopg` 每个运行时间和数据库回归测试都使用 PostgreSQL 没有嵌入式数据库适配器或倒车.

功能模块拥有域名查询和文件文物.
`database.schema` 通过 `database.engine` 现在,我们要去.
图像,轨迹,模型输出和其他大型产品仍然是文件;
PostgreSQL存储了它们的有限引用,状态,租和元数据.

## 所有权和配置

- `config.py`:明确配置,请求背景,环境和遗产部署
  配置但缺失的环境
  请求环境永远不会改变进程环境.
- `engine.py`:每一个URL每一个过程,一个有限的池;流离失所和过程关闭
  要求对象不处理共享池.默认:五
  连接持续,五次过,十秒等待,五秒等待.
  时间限期为connect/lock和32秒的statement/idle-transaction时间限期.
  `BENCHFORGE_DB_POOL_SIZE`, `MAX_OVERFLOW`, `POOL_TIMEOUT`, `CONNECT_TIMEOUT`
  (每一个具有`BENCHFORGE_DB_`前) 取消pool/connect设置.
- `transactions.py`:反弹,原子升级和交易范围的实体
  计划和评论锁定一个workspace/conversation,不是所有的会议.
  场景提交锁定其无权密钥;重试使用task/run行锁.
  场景服务拥有经营者授权的共享队列和场景库;
  运行ID和请求密钥保持全球性,而DSH operation/review/plan/job
  总是针对对话工作空间.
- 方案和进口交易不包括模型推断或模拟.
  DSH仍然使用其支持的子进程执行界面;短CLI调用
  具有过程本地池,而不是在操作系统过程中共享的池.
- `schema.py` / `migrations.py`:常规表格,顺序的方案版本和
  一个同时启动的PostgreSQL咨询锁.
- `import_records.py`:出口的JSONL记录的明确流入. 它从来没有运行
  在普通PostgreSQL中,读取并从来不重写新的目标行.

DSH 主机计时器,工作台阅读器和工具都具有相同的配置路径.
Python后端拥有SQL;Web客户端只接收域名结果.
审查检查使用`/stage-review/read`仅可读的PostgreSQL快照,
没有突变锁或缓存批准. 阅读有最后期限,可以取消.
DSH的 `sessionPersistence`, `storageDomain`和 `sessionProjections`仍然存在
这个包拥有BenchForge业务记录,而不是
内部格式的DSH对话档案或插件存储.

## 管理

设置`BENCHFORGE_DATABASE_URL` (或配置的`database_url_env`),然后运行:

```bash
python -m database check
python -m database initialize
python -m server.database_migration --workspace /absolute/workspace
```

每个命令都接受`--config /absolute/service.json`.
在进口前的来源;保存原始文件和进口报告.进口
每个工作空间都以原子方式进行调整,并将旧到新的审查ID映射返回,
因为旧整数ID可以在工作空间上碰撞. DSH解决进口审查名
通过主机阅读器,并恢复与正文身份证;历史会议
旧场景运行,工作项目,事件和请求键
由于不变身份的冲突,
命令永远不会删除源文件.
进口商在源工作空间中读取`database-import/<table>.jsonl`. 进口记录在升级之前;进口商没有旧的数据库驱动程序.
已注册的对话工作空间使用稳定的主机分配的ID.
未注册的工作空间保留其可行路径哈希,以确保兼容性.
`storage.access_identity.workspace_namespace`解决可信的 service/UI 根
没有依赖于线程本地模型背景的注册身份.
旧名称空间授权需要明确的管理员验证的地图化;
登记永远不会使每次会议都能看到以前的共享目录.

## 目标数据访问和资产版本

方案版本5和6增加`workspaces`,`workspace_sessions`和`assets`
`asset_versions` 现在 `asset_grants` 其他 `pipeline_documents` 现有 `session`
作者仍然得到支持:评论和积极的计划揭示了
`session_id`读取别名.旧关系外键安装 `NOT VALID`
在检查新写作时保存历史行列;历史限制
验证仍然是一个明确的迁移任务.新的JSON字段使用JSONB,
现有时间表格是没有
没有自动授权从JSON文件中推断.

`database.access.AccessScope`由验证的主机身份创建.
服务解决其违反注册所有权,根源生成和政策
在访问前的时代. `read_transaction`使用交易本地设置,
固定查询 API 在
`storage.access_queries`接受资源类型和边界页面化,而不是SQL.
模型客户端从来没有接收连接链. PostgreSQL 定制设置是
不是凭证:随意SQL的调用者可以改变它们,所以主机必须
不暴露任意的SQL或其服务凭证.

管理管理局的政策保留现有的所有者服务书籍,并限制独立的
读者:读者必须是没有行政特权的非所有者,
经过两次的经验, 继承了所有权或写作补贴. `benchforge_app.py sync`
在 `serve` 部署中,自动创建和验证此读器:生成
凭证保持在被忽视的私人设置和`config/generated/database.env`中;
服务配置仅包含`reader_database_url_env`,而不是其URL.
启动初始化方案,创建缺席的限制Login角色,补助
在启动HTTP之前,固定阅读表面检查一个真正的读者登录.

对于现有外部数据库,设置`database.reader_url_env`
`config/benchforge.local.json` 对于一个包含单独的环境变量
提供相同database/schema.的读者URL 商业服务角色
必须拥有表格,以便允许这些阅读表面.
读者,自动创建需要CREATEROLE;缺失的权限停止启动
没有回归主机连接.
创业公司永远不会转换现有角色的密码或改变其所有权.

同样的管理步骤可以独立使用:

```bash
python -m database initialize
python -m database provision-reader --config config/generated/benchforge-server.local.json
python -m database grant-reader --role benchforge_reader
```

`grant-reader` 管理员创造的角色仍然可用.
命令只读取environment/configuration的凭证,从来没有CLI参数
输出中没有连接字符串.  `enforce_role=False` 是
专用于可信的内部域名调用,而不是外部数据库终端点.
商业服务的最初连接仍然是私密的.

资产版本具有不可变的表格和私有存储引用.
工作场所,图书馆所有者和公共资助是明确的,适用于
个人图书馆资助范围为认证所有者,包括
内容的排版从未授予许可.
发行验证mesh/material/texture
服务私人存储,并发布一个
图书馆所有者授权.目录和文件分辨率检查授权和哈希;
它们不会将整个`generated_assets`目录暴露于目标会议.
撤销将停止未来访问;它不会恢复以前复制的字节.
垃圾的自动收集是故意缺席的.

`storage.access_documents`存储有限制服务授权的流程文件
在本地JSON文件是投影;
没有更新提交的文件. 流程运行名称空间是不同的
在场景队列中, 的DSH对话保持了官方的持久性.

## 验证

```bash
BENCHFORGE_TEST_POSTGRES_URL=postgresql+psycopg://.../disposable_test_db \
  python -m pytest tests -ra
```

测试PostgreSQL使用独特的临时工作空间和一次性方案;
测试只与测试数据库进行运行.测试创建孤立的PostgreSQL方案,并在每次测试后删除它们.测试需要数据库的测试URL不在时,明确跳过.

## 搜索提供商DSH

主机插件`src/dsh/database/session_query.mjs`扩展了官方版
`SessionQueryEngine`:精确的读取和重播仍然使用DSH持久性;语义
在PostgreSQL中通过认证后端路由重新构建搜索文件.
`src/storage/session_search.py`拥有SQL,命名空间隔离和原子指数
曲器将绑定到索引修改,并拒绝改变的体格.
预设禁用上游`session-query-sqlite` Loader行,并安装
`benchforge-session-query` 旧名称只是需要的兼容目标
禁用上游插件,从来没有启用提供商或倒退.

固定的DSH依赖性可能会分配可选的数据库插件.
不删除文件从上游依赖或删除
为了掩盖它们的存在.
