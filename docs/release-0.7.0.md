# Super-Agent 0.7.0 发布记录、部署与回滚说明

日期：2026-12-22（UTC+8）

候选版本：`0.7.0`（包版本与 `super_agent.__version__` 统一为 `0.7.0`）。**正式运行服务的最后一次切换应在独立复验通过后执行**；本候选准备期间未切换正式服务。

## 一、发布内容

- 数据库 Schema V8：SQLite `user_version=8`、PostgreSQL `super_agent_schema_migrations=8`、即时上下文 `ctx_schema_version=4`。结构与备份说明见 [database-schema.md](database-schema.md)。
- 架构与能力：执行书 v2 + 逐步证据 + `final_gate`；`direct_model` + OpenSandbox；即时上下文、会话日志、影子重建与受控同机恢复（默认关闭）；P1 执行权与租约；P2 长任务/压缩/恢复；P3 跨节点预检、共享账本与双容器演练（跨节点默认关闭）。
- 关键修复：worktree 并发竞态串行化；公共/私有 `delivery_review` 模型契约一致；`step_complete` 语义与 `ARTIFACT_REFS_MISSING`；交付快照包含未修改已跟踪文件；复核证据 manifest/沙箱网络策略；评审 JSON 容错与 `judge_diagnostics`；跨任务证据隔离、工具结果去重顺序、`memory_load` 根来源失效、协议配对裁剪前校验、硬依赖阻断与项目归属。归档观测投影在预算压力下按条裁剪而非阻断受保护引用，且不再被当作真实用户轮次（修复 A11 恢复后偶发超限）。
- 完整变更见 [CHANGELOG.md](../CHANGELOG.md) 与 [CURRENT_ARCHITECTURE.md](architecture/CURRENT_ARCHITECTURE.md)。

## 二、部署前检查（Codex 独立验收时执行）

1. 确认当前无在途任务（`/api/status` 与任务列表无 running/pausing 任务），记录当前运行进程 PID 与 `/api/status` 基线。
2. 在停服或一致性窗口内，对三个 SQLite 库执行在线备份并校验 manifest：
   - `log/super-agent.sqlite`
   - `log/feishu-inbox.sqlite`
   - `log/worker-budget.sqlite`
   使用 `scripts/backup/backup_sqlite.py`，保留原文件与备份目录，不删除历史数据。
3. 保护现有 `config.local.json`、`.env`/`.env.local`、密钥与 `out/` 历史交付；不修改生产预算（`evaluator_max_tokens=1024`、`executor_max_tokens=16384`）与网络策略（`deny_all`）。
4. 核对双仓目标提交与公共 CI 结果（见最终实施报告）。
5. 确认 `cross_node_enabled` 保持关闭；本机继续使用 SQLite 单节点。

## 三、升级步骤

1. 停止旧主服务与飞书收件进程（按现有 `run.ps1` 约定，先确认无活动任务）。
2. 更新到候选版本代码（双仓公共/私有提交对应同一共享源码），不改动生效配置。
3. 启动前确认 Python 环境、OpenSandbox 依赖与 Docker 可用；按 `run.ps1` 正常入口启动主服务与飞书收件进程。
4. 启动后核对：
   - `/api/status` 返回 200，`database_backend=sqlite`、`executor_mode=direct_model`、仓库与 workers 配置与升级前一致；
   - 主库 `PRAGMA user_version=8`、`ctx_schema_version=4`，三库 `quick_check` 为 ok；
   - 原任务身份、状态与历史记录数量与升级前一致；
   - `dependencies_http=200`、OpenSandbox `/health` 200 且无残留沙箱；
   - 前端页面与 SSE 正常。
5. 记录新进程 PID、启动时间、备份目录与校验结果。

## 四、回滚步骤

1. 停止新版本主服务与飞书进程，确认无在途任务。
2. 将三库备份恢复到原路径（先保留新库副本用于排查，不直接删除）：
   - `log/super-agent.sqlite`
   - `log/feishu-inbox.sqlite`
   - `log/worker-budget.sqlite`
   恢复后运行 `PRAGMA quick_check` 与关键表行数核对。
3. 切回上一版本代码（`0.6.0` 对应部署包/提交），保持 `config.local.json` 不变。
4. 按原入口启动服务，核对 `/api/status`、任务列表与依赖状态。
5. 若仅需关闭跨节点能力，保持/设置 `cross_node_enabled=false` 后重启 Worker 即可，无需回滚数据库。

## 五、已知边界

- 真实双物理机部署、共享文件系统锁行为、生产放量与回退演练未执行，跨节点默认关闭，不得将双容器演练标记为生产跨物理机验收。
- 设计级遗留：REFERENCE 工具正文以 system 角色进入请求、步骤切换增量可见集合（R16）、回放上界（R20）、检查点开销与失败上报（R21）、非 Python 功能适配器、用量/缓存统计口径、真实飞书应用令牌、长期生产负载与成本指标。详见 [Pending.md](../Pending.md)。
- 本轮真实模型验收均使用隔离合成任务与受控预算；正式服务与真实历史数据库未被修改。
