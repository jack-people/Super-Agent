# 工作区隔离与上下文恢复：发布验收与升级说明

日期：2026-12-17 ｜ 适用范围：`workspace_mode=isolated`（默认）｜ 面向：升级部署的运维与使用者

本文汇总“工作区隔离与上下文降级恢复”改造（阶段 A–F）的发布范围、数据结构变化、升级与回滚步骤、权限边界、用户路径与验证证据。设计与逐阶段实现记录见 `.plan/2026-12-17-workspace-isolation-context-recovery.md` 及各阶段记录。本文只描述已实现并经过离线验证的行为；真实模型、真实渠道、业务库重启与跨节点验收的边界见文末“未执行与限制”。

---

## 1. 交付范围

| 阶段 | 能力 | 关键开关/字段 |
| --- | --- | --- |
| A | 裸“继续”与未绑定手工请求不再隐式读取开发仓库或调用模型；保留 resume 意图 | 路由本地恢复分支 |
| B | 双存储增量迁移、项目与授权范围、线程/草稿归属、旧数据只读盘点 | `workspace_mode`、`managed_workspace_root`、`registered_projects`、`channel_project_mappings` |
| C | 确定性恢复解析、选择令牌、审批与跨 Thread 关联、版本复核 | `choice_id`、`target_task_id`、`expected_revision`、`recovery` 返回字段 |
| D | 任务按项目仓库与固定 `base_commit` 执行；快照归属校验；作业与记忆隔离 | `project_id`、`binding_version`、`base_commit` |
| E | 项目选择器、项目/渠道映射、回执按 actor/project/thread 隔离、旧客户端兼容 | `GET/POST /api/projects`、`/api/recovery/*` |
| F | 全回归、隔离 PostgreSQL 演练、本说明、双仓审查与 CI | 本文 |

**核心约束**：身份由可信入口确定。`repository` 仍是渠道与 Mandate 的授权边界，`project_id` 只表示该边界内可访问的项目，不会扩大原有权限。网页请求里的 `actor` 只是查询维度，权限由服务端 `project_access` 决定。当前入口若为共享本机凭证，属于**受信本机单用户模式**，不宣称多人隔离。

---

## 2. 数据结构差异（增量、可回滚）

迁移函数为 `migrate_projects(db, backend)` 与 `migrate_work_items(db, backend)`，在 SQLite 与 PostgreSQL 上幂等执行。SQLite 以 `user_version` 记录版本（阶段 B 升至 8），PostgreSQL 由存储初始化时自动调用。

**新增表**（均可空字段起步，先验证回填再收紧约束）：

| 表 | 用途 |
| --- | --- |
| `projects` | 项目主记录：`repository`、`owner`、`kind`（managed/registered）、`display_name`、`root_ref`、`binding_version`、`status` |
| `project_access` | 项目可信主体与权限，默认仅创建者 |
| `thread_bindings` | Thread→项目归属，禁止跨项目重绑；旧数据标 `legacy_unresolved` |
| `draft_index` | 最新有效草稿版本指针，正文仍在 `evaluations.plan_json` |
| `recovery_choices` | 短期选择令牌，默认 10 分钟、单次消费、重放幂等 |
| `execution_bindings` | 执行票的 `project_id`、`binding_version`、`base_commit`、`workspace_ref`、`snapshot_id` |

**加列**：`work_items`、`tasks`、`events`、`memory_entries` 增加可空 `project_id`；任务/票增加基线相关列并建索引。保留 `events` 的 `UNIQUE(source, external_id)`。

**不引入**意义重叠的 Conversation 表；Thread 是对话容器，`work_id` 是跨轮工作项，`task_id`/`ticket_id` 是一次执行，`receipt_id` 只查询接收状态。

---

## 3. 升级预览

升级前先只读盘点，输出数量统计而非正文：

```text
inventory_legacy_data(db)
  -> threads_total, tasks_total, tasks_missing_project, active_tasks,
     work_items_missing_project, memory_missing_project, mixed_threads,
     unresolved_threads, drafts_total
```

1. **备份**：按 [安装与部署](installation.md) 中的备份入口分别备份数据库、制品与未提交工作树；停服后操作，验证归档可读。内部详细 Runbook 见私有仓库 `docs/implementation/S03-Backup-Migration-Startup-Runbook.md`（不属于公开发布内容）。
2. **迁移预览**：对旧库执行 `migrate_legacy_data(db, dry_run=True, project_mappings=...)`，检查 `threads_marked_unresolved` 与 `threads_bound`。未提供可信映射或基线未知的旧 Thread 会标为 `legacy_unresolved`，允许授权只读查看，禁止自动注入、执行和交付。旧草稿不会自动获批。
3. **应用迁移**：设置 `workspace_mode=isolated`（默认新安装即是），配置 `managed_workspace_root`，按需配置 `registered_projects` 与 `channel_project_mappings`，再启动服务。迁移在存储初始化时自动完成，重复执行幂等。
4. **受控启用**：先在合成数据影子环境比较新旧路由；先启用网页入口，再验证飞书/GitHub 映射，最后开放多 Worker。控制面与 Worker 必须同时支持绑定版本，旧 Worker 不领取隔离票。
5. **升级前置检查**：迁移顺序必须先项目表（`migrate_projects`）再工作项（`migrate_work_items`）；旧配置若未显式设置 `workspace_mode` 且依赖全局工作区根，需先确认归属，不得把全局根自动授予全部新消息。

---

## 4. 项目注册与渠道映射示例

配置字段（`config.local.json`，属本机文件，不进仓库）：

```json
{
  "workspace_mode": "isolated",
  "managed_workspace_root": "D:/super-agent-managed",
  "registered_projects": [
    {"id": "proj-a", "repository": "example/demo", "kind": "registered", "root_ref": "...", "owner": "alice"}
  ],
  "channel_project_mappings": {
    "feishu:oc_xxx": "proj-a",
    "github:example/demo": "proj-b",
    "manual:example/demo": "proj-a"
  }
}
```

映射键格式为 `<source>:<scope>` 或 `<source>`（该来源默认值）；飞书 scope 取 `thread_key` 中的群 ID，GitHub/manual 取 `repository`。**精确匹配**：未命中或 legacy 模式返回未绑定，行为与旧客户端一致；事件显式 `project_id` 与映射冲突时拒绝，不会把事件归到无授权的项目。

新建受管空白项目通过 `POST /api/projects` 完成：服务端在受管根下以项目 ID 建独立空 Git 仓库（空树提交、无 README、无远端、进程级 Git 身份），失败标 `blocked`，重复提交按请求幂等恢复。禁止把平台根、凭据目录、运行根注册为项目，禁止嵌套注册。

---

## 5. 权限矩阵

| 主体/入口 | 可见范围 | 约束 |
| --- | --- | --- |
| 项目创建者 | 自己创建的项目 | 默认 `project_access` 仅创建者 |
| 网页 `actor` | 仅查询维度 | 权限以服务端 `project_access` 为准，伪造 actor 无效 |
| 飞书群 | 配置的群/主题范围 | 群内数据不外泄到其他群；映射只做归属，不扩权 |
| GitHub webhook/轮询 | 已认证仓库 | 身份映射按既有规则，不用测试仓库替换真实仓库 |
| 跨项目引用 | 需显式切换与重新鉴权 | 在项目 A 指定 B 的任务须先切换并重新授权，不隐式合并工作项 |

无权限与不存在对外使用同一文案；内部可区分原因但不回显标题、正文、路径或存在性。

---

## 6. 备份、恢复与回滚

- **备份**：数据库（SQLite 文件或 PostgreSQL `pg_dump`）、制品（`out/`）、未提交工作树分别备份；备份要求停服保证一致性。PostgreSQL 备份用 `scripts/backup/restore-postgres-test.ps1` 在 `_restore_test` 空库验证可读。
- **恢复**：只向空的、名称以 `_test` 结尾的专用库做恢复演练；严禁写业务库。恢复后核对表结构、归属列与草稿指针。
- **回滚触发**：出现串项目、错票、越权、重复执行或摘要不一致时，立即停止相关写入与领取，保留受影响工作树与快照；关闭新建与自动恢复，保留受限读取与澄清。
- **回滚方式**：数据库默认保留增量结构，不物理删列；只有核对备份和新增数据后才执行结构回退。禁止回滚到自动读取全局目录的路径。新票不得被无法理解 `project_id` 的旧版本 Worker 消费（控制面与 Worker 版本需一起回退）。

---

## 7. 三条用户路径（离线验证）

1. **空白“继续”只澄清**：未绑定网页发送“继续”，本地返回澄清，项目文件读取、模型调用、建票、建树均为 0，不生成新需求报告。（T01/T02，测试 `test_recovery_routing.py`）
2. **草稿跨重启重显原版**：草稿带开放问题或无 Session 时“继续”，重显同版本与问题，不调用模型、不升版、不建票；等待确认时重显原确认指令，裸“继续”不作确认。（T03/T04，测试 `test_recovery_routing.py`）
3. **无 Session 且原工作树丢失时从可信快照恢复**：已授权任务按 `project_id`/`binding_version`/`base_commit` 绑定，快照带归属与摘要校验，含新增/修改/删除/空文件精确恢复；快照损坏、错误项目或归属不明时返回明确阻塞并保留现场，不空白重做、不越权写入。（T18/T19/T21/T22，测试 `test_workspace_binding.py`、`test_resume_safety.py`）

完整验收场景与故障注入矩阵见总体计划第 9 节（T01–T30）。

---

## 8. 验证证据（阶段 F）

- 全量 `python -B -m unittest discover -s tests`：**通过，8 项跳过**（跳过为符号链接权限与未设置 PostgreSQL 测试 DSN 的固有项，非失败）。
- 前端 `node tests/test_dashboard.cjs`：通过，含项目隔离用例。
- 关键恢复用例定向复跑（`test_recovery_routing` / `test_resume_safety` / `test_workspace_binding` / `test_project_migration`）：26 项通过。
- 隔离 PostgreSQL 15（一次性容器、合成凭据、名称 `_test`、用完删除）：
  - 仓库契约 `tests.test_repository_contract`：**40 项通过**（SQLite 与 PostgreSQL 各 20 项）；
  - 双重幂等迁移、旧数据盘点 dry-run、重复应用幂等：通过；六张新表均存在。
  - 演练中发现并修复两处仅在 PostgreSQL 暴露的缺陷（详见第 9 节）。

---

## 9. 本阶段修复的两处 PostgreSQL 缺陷

1. 契约测试 `test_work_item_survives_multiple_threads_and_restarts` 调用 `migrate_work_items(db)` 时使用默认 `backend="sqlite"`，在 PostgreSQL 下发出 `PRAGMA` 导致 `SyntaxError`。已按存储后端归一化后显式传参；生产路径 `PostgresStore._migrate()` 原本就正确。
2. `inventory_legacy_data()` 中 `LIKE '%"requirements"%'` 的字面 `%` 被 psycopg 当作占位符，导致升级 dry-run 盘点在 PostgreSQL 失败。已改为参数绑定（`LIKE ?` 传值），两种存储通用。以上均有回归用例覆盖。

---

## 10. 未执行与限制（不计达标）

以下需授权环境，本阶段未执行，不据离线通过推断结果：

- 真实付费模型调用、真实飞书群与 GitHub 渠道回执、业务库重启后的数据回填、跨节点/多 Worker 接管与共享快照。
- 公共 CI 状态：本机无 `gh`，匿名 GitHub API 因限流返回 403，未取得阶段 E/F 提交的 CI 结论；私有仓库 CI 匿名不可查。已由本机全回归与隔离 PostgreSQL 演练覆盖，但不替代远端 CI。
- 项目端点以本机共享 token/cookie 鉴权，属受信本机单用户模式。
- 阶段性兼容：无 `project_id` 的存量任务继续走 legacy 路径；`legacy_unresolved` 线程只做受限读取。

真实验收完成后，按 [安装与部署](installation.md) 更新能力表述并开放相应开关。
