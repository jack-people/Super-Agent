# Known limitations

Updated 2026-12-11.

## Optional service integration

- Status — Open.
- Observation — PostgreSQL, OpenSandbox, and Feishu require separately configured services and credentials.
- Impact — Offline CI does not establish production readiness for these external integrations.
- Next step — Maintain dedicated integration environments and publish reproducible results.

## Optional executor deployment

- Status — Open.
- Observation — Source installers, a wheel, and Compose deployment are available. Real executors still need an external coding agent or OpenSandbox service and a target Git workspace.
- Impact — Enabling real execution requires environment-specific configuration.
- Next step — Expand reproducible real-executor deployment examples and integration coverage.

## Aider 沙箱源码发现与零变更验收

- 状态：代码修复已验证
- 更新日期：2026-12-11
- 现象与影响：Aider 没有源码上下文，返回补充信息请求，但零变更被误报为待验收。
- 原因：容器没有源码 Git 索引，旧配置禁用仓库地图，完成判定仅检查退出码。
- 处理与验证：容器临时索引支持文件发现并排除运行缓存，禁用自动提交；Aider 可写任务零变更标记 blocked，保留只读结果。132 项回归有 1 项跳过，受限环境的两项失败在宿主复核通过。真实模型沙箱源码修改及结果断言通过。
- 下一步：已有进程需重启加载；续接任务请使用原话题并给出目标源码，新的话题不会自动关联旧任务。历史零变更通知不能证明实现已交付。
