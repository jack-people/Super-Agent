# 变更记录：W1–W3 剩余独立验收项（授权链、快照完整性、空基线迁移、重解析点与 PostgreSQL）

日期：2026-12-18

## 一、为什么要改

[W1–W3 修复验收记录](2026-12-17-w1-w2-w3-acceptance.md) 的「尚未完成的验收」列出了未闭合项：

1. 完整 Router 选源 → Dispatcher 领取 → 隔离原工作树的 A→B→B 授权链尚未端到端验证；恢复计划只保存 `resume_source`，未保存不可变来源版本/快照引用，领取时也未复核来源授权是否仍然有效。
2. 快照恢复缺少绑定版本、外部可信摘要与请求 ID 校验；捕获达到容量上限或遇到符号链接时静默截断，仍返回可恢复快照；恢复对非法路径使用 `continue` 跳过，未先完整预检再写入；JIT 检查点恢复调用未传所有者与绑定期望。
3. 历史空基线记录只有阻断，没有只读分组清点与基于可信证据的条件回填入口。
4. 受管工作树路径缺少重解析点/junction、嵌套在项目主仓库内、游离 HEAD 的显式拒绝；领取后失败的新建工作树未清理。
5. 跨项目重绑、来源失权/版本变化、交付差异来源一致性缺少自动化断言；PostgreSQL 未在本次改动后复验。

用户要求先完成上述剩余部分。

## 二、怎么改

### 快照完整性（`super_agent/runtime/workspace_snapshot.py`）

- 新增 `WorkspaceSnapshotIncomplete`：捕获时遇到不安全路径、符号链接/junction、非常规文件、不可读文件、删除/状态列表不可用或超过 `MAX_SNAPSHOT_BYTES` 时抛出，不再返回部分结果；`capture` 写入 `request_id` 与 `complete=True`。
- `restore` 新增 `expected_binding_version`、`expected_digest`、`expected_request_id`：
  - 校验 manifest 的 `snapshot_id` 与文件名一致、`complete` 不为 false、`head_sha` 格式、manifest `ticket_id` 与 owner 一致；
  - 校验 owner 的 project/base/ticket/binding_version；同时校验 manifest 自报摘要与调用方提供的外部可信摘要；请求 ID 缺失或不匹配时失败关闭；
  - 写入前完整预检全部相对路径、删除清单、base64 编码、总大小、文件/删除/祖先路径冲突，以及目标工作树内每个组件的符号链接/junction 与越界；
  - 写入使用临时文件 + `os.replace`，任一步失败回滚已写文件、已删除文件与新建目录，不留半成品。
- `executors._maybe_capture_snapshot` 捕获不完整/失败时写入脱敏原因（如 `workspace snapshot incomplete: capacity_exceeded`、`capture_failed:<异常类型>`）并标记 `snapshot_resumable=False`，不暴露 `snapshot_id`。

### 工作树路径与恢复（`super_agent/runtime/workspace_binding.py`、`executors.py`、`direct_model_executor.py`）

- `workspace_binding.ensure_no_reparse_components` 逐段拒绝相对路径与现有组件中的符号链接、junction、重解析点。
- `verified_linked_worktree` 增加：候选必须为绝对路径且无重解析组件；不得嵌套在项目主仓库内；游离 HEAD 返回明确原因；仍校验顶层目录、Git 公共目录、分支归属与 worktree 登记。
- `_prepare_worktree`：绑定任务校验 workspace/repo 无重解析组件且不位于项目主仓库内；复用与继承路径要求工作树 HEAD 等于固定 `base_commit`；快照恢复传入 `expected_binding_version`、来源结果摘要 `previous_snapshot_digest` 与可选 `resume_request_id`；恢复/继承失败时回收本次新建的 worktree 与分支，下次领取从干净目标开始。
- `DirectModelExecutor._restore_resume_state` 接收当前 `task`，JIT 检查点快照恢复必须匹配当前任务票号；项目任务还要求项目、固定基线与绑定版本一致，`snapshot_ref` 不再能单独授予跨票读取能力。

### 授权链（`super_agent/application/router.py`、`dispatcher.py`、`delivery.py`）

- Router 创建票据时：
  - 记录 `evaluation.plan_json.base_commit` 作为可信审批证据；
  - 显式续做来源校验来源项目/成员/仓库/固定基线及 `binding_version` 与当前项目版本一致，并写入 `resume_authorization`（来源票、项目、绑定版本、基线、仓库、成员、来源快照 ID 与摘要）；无项目 legacy 任务写入空项目版本的来源授权记录。
- Dispatcher 领取时新增 `_verify_resume_source`，逐项复核：授权记录存在且与 `resume_source` 一致；来源票存在且仓库/成员/项目一致；项目任务的来源与目标 `binding_version`、`base_commit` 一致；`project_access` 仍有效；来源与目标属于同一工作项；来源结果当前快照 ID/摘要与授权记录一致；来源仍有可恢复产物。失败时复用 `_block_after_claim` 阻断任务、标记 assignment 失败、关闭订阅并发送带 `resume_authorization_failed` 原因的事件。
- B 自身已有检查点时整条来源记录切换为 B（`resume_source`、`previous_snapshot_id`、`previous_snapshot_digest`、分支、会话），不静默退回 A 的旧进度。
- `DeliveryReview._previous` 复核来源票项目与绑定版本、来源结果快照 ID/摘要与授权记录一致，交付差异与来源授权链保持一致。

### 历史空基线迁移（`super_agent/infrastructure/projects.py`）

- `migrate_projects` 新增 `task_baseline_migrations` 表记录每票迁移状态、提交、来源与证据引用。
- `inventory_legacy_data` 新增项目内空基线分组：总数、未执行、已执行、有唯一证据、冲突、无证据。
- `migrate_legacy_data` 新增 `baseline_confirmations` 参数与回填逻辑：仅当审批记录（`evaluations.plan_json` 的 `base_commit`/来源授权基线）或该票同版本 `execution_bindings` 记录能唯一确定提交时回填并保存来源；多个冲突提交保持待确认；无证据任务可由运维显式确认；其余保持 `pending` 继续被严格领取阻断；重复执行幂等，不覆盖已有固定值，不读取当前 HEAD。

### 测试

- `tests/test_workspace_binding.py` 新增 3 项：不完整捕获报告、恢复严格校验（摘要/版本/请求 ID/不完整/越界/冲突/junction/回滚）、JIT 恢复所有者与绑定校验。
- 新增 `tests/test_authorization_chain.py` 4 项：Router→Dispatcher→隔离工作树 A→B→B（含删除 A 本地工作树后仅凭快照恢复、篡改清单阻断且不残留工作树、B 自身检查点切回 B）、伪造/替换/失权/重绑/跨项目来源阻断、交付来源一致性、受管路径重解析点/嵌套/越界拒绝。
- `tests/test_project_migration.py` 新增 1 项：空基线只读清点、证据回填、冲突/无证据待确认、人工确认与幂等。

## 三、这次改的依据

- 方案依据：`.plan/2026-12-17-w1-w2-w3-repair.md` 第 1 批 W3、第 2 批 W1、第 3 批 W2 与验收设计 T02/T05/T06；`.plan/2026-12-17-w1-w2-w3-acceptance.md` 未完成验收清单；用户本轮要求完成所列剩余项。
- 专项结果：
  - `test_workspace_binding.py` 12 项通过；
  - `test_authorization_chain.py` 4 项通过；
  - `test_project_migration.py` 3 项通过；
  - `test_recovery_routing.py` 13 项通过；
  - `test_delivery.py` 6 项、`test_resume_safety.py` 5 项、`test_acceptance_review.py` 8 项、`test_jit_context.py` 18 项（1 跳过）、`test_project_scope.py` 4 项通过；
  - `test_direct_model_executor.py` 31 项中 4 个既有评审模型标识子用例失败，与改动前一致（源码副本 `post_approval_model` 与断言差异），非本次引入。
- PostgreSQL：使用一次性隔离容器 `postgres:15-alpine`（合成凭据、库名 `super_agent_test`、端口 55433，用后删除）运行 `tests.test_repository_contract`，40 项全部通过；另在干净 schema 上验证 `migrate_projects` 新表、`inventory_legacy_data` 与 `migrate_legacy_data` 空基线证据回填、幂等二次执行通过。
- 全量回归：`python -B -m unittest discover -s tests` 共 633 项，4 failures（均为源码副本既有评审模型标识子用例）、7 skipped、0 errors，日志 `out/w3_remaining/full_tests_final.log`；私有检出同步后专项 12+4+3+13 项与仓库契约 SQLite 20 项（1 跳过）通过。
- 未执行：真实两节点/跨进程跨节点工作区与共享状态接管（本机无第二节点环境），继续记录在 `Pending.md`。

## 四、双仓同步与 CI

- 两个检出仅同步本次任务文件（`super_agent/application/{router,dispatcher,delivery}.py`、`super_agent/infrastructure/projects.py`、`super_agent/runtime/{direct_model_executor,executors,workspace_binding,workspace_snapshot}.py`、`tests/test_workspace_binding.py`、`tests/test_project_migration.py`、`tests/test_authorization_chain.py`、`.plan/2026-12-18-w1-w2-w3-remaining-acceptance.md`、`Pending.md`），未混入源码副本本地的 `post_approval_model`/`case_verifier` 差异。私有提交 `e6d3046`、公共提交 `515f7a7`，`scripts/push_both.py` 双边密钥预检 PASS、钩子安装并推送成功；公共检出定向复跑 `test_workspace_binding`、`test_authorization_chain`、`test_project_migration` 共 19 项通过。
- 公共 CI 运行 [50220485930](https://github.com/jack-people/Super-Agent/actions/runs/50220485930)（代码提交 `515f7a7`）全部作业成功：`checks`、`docker`、`tests (ubuntu-latest, 3.10/3.12)`、`tests (windows-latest, 3.10/3.12)` 均 success，`frontend` 按路径过滤跳过。私有 CI 匿名不可查。
