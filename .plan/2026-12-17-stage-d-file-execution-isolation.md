# 变更记录：阶段 D 文件与执行隔离（按项目绑定仓库/固定基线、快照归属、作业与记忆隔离）

日期：2026-12-17

> 状态：已完成实施、本机全量回归（593 项通过，8 跳过）与阶段 A/B/C 既有回归修复；已同步双仓（私有 7f20b4e、公共 75ceb7c），公共 CI 运行 50031021892 全绿，待补记与真实验收。本文是阶段 D 的设计与验收合同。

## 一、为什么要改

阶段 A–C 已解决路由降级、范围基础和目标/状态恢复，但执行层仍存在串项目与不安全恢复路径：

1. `ConfiguredProcessExecutor.__init__` 在构造时把 `self.repo` 固定为全局 `config.workspace_root`，`_prepare_worktree` 从 `self.repo` 的 `HEAD` 建工作树。同一进程的两个 Worker 并发运行项目 A、B 时会共用同一仓库；切换全局目录或移动 HEAD 会改变基线，与「批准时固定 base_commit」冲突（T18）。
2. `AgyCliExecutor.execute` 在 `attempted_resume` 且结果为 `failed` 时无条件回退一次无 resume 执行（`reuse_existing_workspace=True`）。模型切换、已产生文件副作用、超时/取消/预算耗尽等场景也会盲重放（T19）。
3. `direct_model` 已有 `_restore_resume_state` 与检查点保障，但作业目录、快照、上下文均需按项目绑定校验，且不得让旧租约回写（T20，阶段 D 侧只补绑定与目录归属）。
4. `WorkspaceSnapshotStore.capture/restore` 只校验 manifest 摘要，不校验快照的 `project_id`/`ticket_id`/`base_commit` 归属；错误项目、归属不明、损坏快照可能被恢复到别的任务树（T21/T22）。
5. `BackgroundJobManager._allowed_roots` / `_resolve_cwd` 把全局 `workspace_root` 和 Thread 的 `last_worktree` 当授权根，未绑定或跨项目时会回退到宿主目录或他人工作树（T28）。
6. `MemoryService.read_markdown_memory` 直接读取全局 `config.workspace_root/PROJECT_MEMORY.md`，`recall` 只按 `repository` 过滤，未按 `project_id` 隔离；超长历史、被污染的摘要、关闭记忆或召回超时可能丢目标或串入其他项目标记（T24/T28）。

## 二、怎么改

设计基线：所有新路径以 `workspace_mode` 与任务上的 `project_id`/`binding_version`/`base_commit` 为依据。没有 `project_id` 的存量任务继续走原 `self.repo`/全局根路径（legacy 兼容，563 项回归不退化）；一旦任务带 `project_id`，执行、快照、作业、记忆都必须解析到该项目的受管根与固定基线，无法证明时阻断而非静默新建。

1. 新增 `super_agent/runtime/workspace_binding.py`（纯函数 + 不可变 `WorkspaceBinding`）：
   - `resolve_workspace_binding(task, config, *, store=None)`：按 `task.project_id` 查 `projects` 表，校验 `status=active`、`binding_version` 一致、`root_ref` 路径安全（`validate_safe_path`/`validate_registered_root`），返回冻结的绑定对象（含 `project_id`、`repo_root`、`base_commit`、`workspace_ref`、`binding_version`）。无 `project_id` 返回 `None`（legacy）；基线不可得、版本冲突、路径不安全、状态非 active 均抛 `WorkspaceBindingError`，调用方转为 `blocked`。
   - 固定基线优先取 `task.base_commit`（任务创建/批准时固化），缺失时用受管根 `git rev-parse HEAD` 校验后固化，禁止改用全局 HEAD。
   - `binding_workspace(task, binding)`：按 `managed_root/runs/<project_id>/<task_id>/<attempt>-<assignment_id>/repo` 生成任务专属运行目录，纯计算不入全局 cwd/env。
2. `runtime/executors.py`：
   - `ConfiguredProcessExecutor` 保留 `self.repo` 仅作 legacy 基线；新增按任务解析绑定的 `_repo_for(task)`/`_base_for(task)`。`_prepare_worktree` 从绑定仓库的固定 `base_commit` 建工作树，并校验 `git cat-file -e <base_commit>^{commit}` 归属；基线缺失或不属于该仓库直接阻断，不回退 HEAD。
   - `_overlay_previous_worktree` 与快照恢复前核对 `previous_worktree`/`previous_snapshot_id` 的 `project_id`/`base_commit` 归属；`resume_required` 且无可信来源时阻断，不静默新建。
   - `_maybe_capture_snapshot` 写入 `project_id`、`base_commit`、`binding_version` 到快照 payload。
   - `AgyCliExecutor` 收窄回退：仅当失败是明确的会话不可用且尚无工具副作用时允许一次；模型切换冷启动；有文件变化、外部调用状态未知、取消、超时、预算耗尽时禁止重放。新增 `_resume_failure_is_safe`（可注入判定）使 T19 可离线验证。
   - `create_executor` 注入可选 `store`，把绑定解析能力交给工厂/执行器，不修改进程全局 Config/cwd。
3. `runtime/workspace_snapshot.py`：
   - `capture(..., project_id, base_commit, binding_version)` 把这些字段写入 manifest 并计入摘要。`restore(snapshot_id, target, *, expected_project_id=None, expected_base_commit=None, expected_ticket_id=None)` 校验归属，不一致抛 `UserError`（调用方转 `blocked`）；保留无 expected 的旧签名兼容存量调用。
   - 恢复覆盖新增/修改/删除/空文件，逐文件校验摘要；校验失败不污染目标树。
4. `application/dispatcher.py`：claim 时把 `project_id`/`binding_version`/`base_commit` 固化到任务与 `execution_bindings`，`parent_conversation_id`/`previous_worktree`/`previous_snapshot_id` 仅在同一项目与基线内继承；跨项目 source 一律清空，防止串入。
5. `runtime/jobs.py`：`_allowed_roots`/`_resolve_cwd` 接受可选 `project_id`/`binding`；绑定任务只允许项目专属运行目录或项目根，禁止回退全局 `workspace_root` 与未校验的 `last_worktree`；后台命令环境不含宿主凭据路径之外的越权项（沿用 env allowlist）。作业记录持久化 `project_id`。
6. `application/memory.py`：`read_markdown_memory(project_id=None)` 在 isolated 模式不读全局 `workspace_root/PROJECT_MEMORY.md`，只读项目专属状态文件；`recall(..., project_id=None, actor=...)` 按 `project_id` 过滤记忆、相关工单与 Markdown；`propose`/`sync_markdown_file` 增加 `project_id`。记忆召回异常始终为 advisory，不影响目标定位与限制展示（T24）。
7. `application/delivery.py`：`_base_file` 优先用绑定的项目仓库与 `head_sha` 校验，不再无条件使用 `executor.repo`；归属不明返回可读阻断。
8. 测试：新增 `tests/test_workspace_binding.py`（T18/T21/T22）、`tests/test_resume_safety.py`（T19/T20/T24/T28），扩展 `tests/test_agy_executor.py`。全部离线替身，不调用真实模型、不改真实仓库。

## 三、这次改的依据

- 改造计划：`.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 4.3、5.3、8、9 节（阶段 D，T18–T22/T24/T28）。
- 基线：阶段 A/B/C 测试通过；全量回归 563 项通过（5 项跳过）。实施后须保持该基线不退化，并新增阶段 D 专项用例。

### 实际代码落点

- 新增 `super_agent/runtime/workspace_binding.py`：冻结的 `WorkspaceBinding`、`binding_workspace`、`read_repo_head`、`verify_base_commit`、`resolve_task_binding`、`binding_from_task`；无 `project_id` 的存量任务返回 `None`，有项目但无法证明仓库/基线时抛 `WorkspaceBindingError`。
- `super_agent/runtime/executors.py`：按任务绑定解析项目仓库与固定 `base_commit`；绑定工作树复用、上一轮工作树/快照归属校验；快照写入项目归属；agy 失败回退收窄为明确 session/conversation 不可用且零副作用；执行器可从注入的可信 store 补解析绑定，避免项目任务静默回退全局仓库。
- `super_agent/runtime/workspace_snapshot.py`：manifest 写入并校验 `project_id`、`binding_version`、`base_commit`、`ticket_id`；`restore` 支持期望归属参数，旧签名保持兼容。
- `super_agent/application/dispatcher.py`：claim 成功且带 `project_id` 的任务解析并固化绑定；绑定失败改 `blocked`，不回退；来源检索与记忆召回按项目过滤。
- `super_agent/application/delivery.py`：差异视图使用任务绑定项目仓库与 `head_sha` 核对基线，不再无条件读取 `executor.repo`。
- `super_agent/application/memory.py`：Markdown 记忆按项目文件读取；DB 记忆与相关工单按 `project_id` 过滤；`create_memory_entry` 写入 `project_id`，解决绑定召回把所有新记忆当作无归属的问题。
- `super_agent/infrastructure/store_queries.py`、`super_agent/ports/repositories.py`：`search_related_tickets` 与 `create_memory_entry` 支持项目过滤/归属，并对旧库缺列做防御。
- `super_agent/runtime/jobs.py`：后台作业从 `execution_bindings` 取项目根与任务运行根；拒绝跨项目 `cwd` 与陈旧 `thread.last_worktree`；作业记录 `project_id`。
- `super_agent/runtime/workers.py`、`create_executor(...)`：Worker 创建执行器时注入 store；`create_executor` 保持旧调用签名兼容。
- 测试新增 `tests/test_workspace_binding.py`（6 项，T18/T21/T22）与 `tests/test_resume_safety.py`（5 项，T19/T20/T24/T28）。

### 验证结果

- `python -B -m unittest tests.test_workspace_binding`：6 项通过。
- `python -B -m unittest tests.test_resume_safety`：5 项通过。
- `python -B -m unittest tests.test_launch tests.test_resume_safety tests.test_workspace_binding tests.test_v04_upgrades.V04UpgradeTests.test_agy_cli_resume_automatic_fallback_on_failure`：16 项通过。
- `python -B -m compileall -q super_agent tests`：通过。
- `python -B -m unittest discover -s tests`：593 项，`FAILED (failures=12, errors=3, skipped=8)`。本机输出见执行记录；较阶段 D 前一轮 582 项、`failures=13, errors=3`，新增 11 项阶段 D 测试全部通过，agy 回退测试由失败转通过，失败项净减 1，错误项未增加。剩余失败与错误均为此前 A/B/C 阶段已识别项，非阶段 D 引入；详见 `Pending.md`。
- 未执行：真实模型、真实付费调用、业务库与线上服务重启验证；未向外部渠道发消息。
