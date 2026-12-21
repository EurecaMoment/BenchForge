[English](README.md)

# 原始主机集成门

从BenchForge存储库根运行在Linux阶段主机上:

```bash
node third_party/deepseek-harness4BenchForge/node_modules/vitest/vitest.mjs run \
  --config tests/dsh_host_integration/vitest.config.mjs
```

要求:Node 24.9+,附着的DSH源清算与其开发
已安装的依赖性 (Vitest 和 TypeScript),其匹配的Linux原生
包装的`node-addon-system`包,用于JSONL文件锁定,包装的Ripgrep,Bash,
且可使用 bubblewrap/user 测试故意失败,
它不需要模型键,GPU或PostgreSQL.
`BENCHFORGE_HOST_TEST_ROOT`可选择可写的母目录
在`/tmp`之外;默认情况下,该装置使用用户的单独目录
在停止所有服务后,只能移除该装置.

配置将每个本源包都解决到固定的DSH **源**,包括
来自BenchForge`.mjs`的进口,因此安装的旧`lib/`不能
默默测试不同的API或创建第二个Cordis实例.

这个门安装了真正的Cordis, AgentLoop,SessionController,预设注册表,
工作空间注册表,本地
工具执行器,文件系统policy/provider,技能,子工艺和沙盒
Bash. 控制器测试支持只提供未使用的attachment/upload,
模板故障和运输流程;它不模仿代理制造,工具,
文件系统,政策,持久性或进程执行.

声明涉及同时创建独立的本地会议
根源,本地会议observation/resume搜索,拥有read/write,兄弟姐妹和
交互链接拒绝,六个包装技能和实际技能加载,可信任范围
尽管伪造的参数,但同时调用工具,并且实际的Bash输出
两个会议都通过了原生文件.
`ctx.sessions.flush(session)` 保存的修改不能是
一个单独的测试将整个宿主处置,
通过使用相同的状态目录,在新的语境中提供服务,并恢复会议
它验证了原始标题,绑定和草稿存活,
没有本土群体的支持,因此,
而不是允许一个显然成功的仅存储器会议.
这与PostgreSQL/RLS测试分开,
不要求完全部署的UI或GPU工作流程接受.
