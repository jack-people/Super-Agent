# 变更记录：S4 同一 Harness 内安全替换沙箱

日期：2026-12-18

## 一、为什么要改

[解耦计划](2026-12-17-managed-agent-decoupling.md) S4 要求在同一个 Harness 内、同一任务/同一审批版本下，对确认失效的沙箱实例做一次保守替换，并在结果不确定时绝不盲目重试。此前执行器一旦遇到沙箱实例失效就直接失败或误把业务错误当成实例丢失，缺少以下能力：

1. 没有区分「瞬时错误 / 确认实例失效 / 结果未知 / 权限拒绝 / 业务校验失败」的分类，普通 `INTERNAL_ERROR` 会错误触发重建。
2. 没有统一的失败即关闭门禁：上下文是否开启、检查点是否存在、快照/游标/预算/截止/授权是否可核对、意图是否未决、重试上限等条件没有集中校验。
3. 中断位置决策缺失：派发前、只读请求、已确认写入、命令/MCP/外部未知、步骤已提交但检查点未写、取消/授权撤销/预算耗尽各应有不同处置，未知副作用不得盲重试。
4. 恢复点只保存了「变更文件」快照，没有基线内容恢复点；且替换流程存在三个真实缺陷：
   - `_read_current_files` 误调用 `self._current_sandbox_invalid`（实为局部函数），确认实例失效时抛 `AttributeError`；
   - 基线 + 变更快照的恢复只哈希了变更文件，与检查点记录的全量沙箱哈希不符，导致 `restored_snapshot_mismatch`；
   - `rebind` 把恢复内容写入候选沙箱后调用 `session.regenerate()` 又创建了全新基线沙箱，丢弃已验证的恢复内容，返回句柄指向错误实例。
5. 报告缺少可审计的替换决策、尝试次数、代次和痕迹，关闭开关时也不保留失败证据供人工恢复。

## 二、怎么改

### 替换控制器与决策

- 新增 `super_agent/runtime/sandbox_replacement.py`：
  - `FailureKind`（实例失效/瞬时/结果未知/权限拒绝/业务校验）与 `classify_sandbox_failure`；`SandboxInvalid`、`SandboxReplacementBlocked`。
  - `replacement_gate` 按失败即关闭顺序检查 18 项前置条件（开关、确认失效、上下文、检查点、快照、游标、票号/修订一致、未决意图、未知副作用、基线/快照/预算/截止/授权、重试上限），返回 `ReplacementDecision`。
  - `interruption_action` 中断决策表：派发前重派、只读请求版本核对后重读、已确认写入恢复已验证快照、命令/外部未知转人工核对、步骤已提交从已提交步骤对齐游标、取消/授权撤销/预算耗尽停止且不替换。
  - `SandboxProfile`、`SandboxReplacementController.rebind`：切换代次、恢复并校验快照、验证新实例身份/所有权、失败回收候选实例、旧句柄失效；`freeze_tools` 冻结新代次工具定义。

### 实例生命周期修复

- `super_agent/runtime/sandbox_session.py`：`SandboxSession` 增加 `is_ready`。修复 `rebind` 丢弃恢复内容的缺陷：新增 `adopt_generation(generation, sandbox_id)` 让同一会话直接采纳已创建并验证过的候选实例，推进代次与 owner、转移清理所有权、回收旧代次实例；新增 `detach()` 释放候选的清理声明但不删除被采纳实例。`regenerate` 保留为无需恢复时的普通换实例入口。
- `rebind`：恢复并校验候选内容后调用 `candidate.detach()` + `session.adopt_generation(...)`，不再用 `session.regenerate()` 覆盖恢复内容。

### 执行器接入

- `super_agent/config.py` 新增 `direct_model_sandbox_replace_enabled`（缺省 `False`）与 `direct_model_sandbox_max_replacements`（整数 1–3，拒绝布尔/字符串）；`config/executors/direct-model.json` 写入缺省值。
- `direct_model_executor.py`：
  - `_sandbox_failure` 只把显式实例失效报告（`SANDBOX_UNAVAILABLE`、含 `sandbox invalid`/`sandboxinstanceinvalid`、或 `INTERNAL_ERROR` 同时含 sandbox 与 invalid）当作确认失效，业务 `INTERNAL_ERROR` 不触发替换。
  - `_maybe_replace_sandbox` 失败即关闭：刷新检查点与未决意图，按中断位置与未知副作用判定，调用门禁，成功则换实例并重试安全调用，任何异常都保留带原因的证据。
  - `_prove_export_works`：替换前若旧实例仍能导出则判定未失效并拒绝替换，避免丢弃快照未覆盖的未提交内容；导出结果未知同样拒绝。
  - `_baseline_upload_files` + `_RESTORABLE_SNAPSHOT_PREFIXES`：支持基线内容恢复点 `workspace_snapshot_sha256:<hash>`；`prepare_step_commit` 在无文件变化时写入该引用；`_restore_checkpoint_snapshot` 与 `_restore_resume_state` 接受并校验基线恢复点。修复基线 + 变更快照恢复时只哈希变更文件的问题：恢复时先把可信基线文件铺进暂存目录，再叠加快照变更文件，然后按全量哈希核对检查点摘要。
  - 修复 `_read_current_files` 对 `_current_sandbox_invalid` 的误调用，确认失效时改为局部函数。
  - `_interrupted_at`、`_sandbox_call_ctx`：只读调用可重试；`upload_bundle` 内 `write_file` 视为幂等（携带完整内容）；其余副作用标记未知、零盲重试。替换后重建 `known_hashes`、清空工具缓存/删除集合/验证凭据，报告写入 `sandbox_replace`（enabled、attempts、max_attempts、replacements、events、trace、generation）。
  - 关闭替换时仅记录证据、阻断交付并保留上传包供人工恢复；超过上限给出 `replacement_limit_reached` 明确原因。

### 测试

- `tests/test_sandbox_replacement.py`（7 项）：分类保守性、18 项门禁前置、中断表、`rebind` 换代次并校验快照且拒绝旧句柄、替换失败回收候选、关闭替换保留证据、配置缺省与校验。
- 新增 `tests/test_sandbox_replacement_e2e.py`（3 项）：经真实 `Application` 跑通 v2 执行书任务，先提交一步产生带快照的检查点，再注入确认失效：
  - 启用替换与无故障对照的最终文件、步骤、验收完全一致，替换代次/原因/痕迹正确；
  - 未知副作用零盲重试、不产生替换；
  - 超过重试上限给出 `replacement_limit_reached` 且只替换一次。

## 三、这次改的依据

- 方案依据：[解耦计划](2026-12-17-managed-agent-decoupling.md) S4 条目与出口条件、中断决策表；依赖 S1 生命周期、S3 会话日志与 W1/W3 授权/快照门禁。
- 本地专项：`test_sandbox_replacement`、`test_sandbox_session`、`test_sandbox_replacement_e2e`、`test_sandbox_start`、`test_session_log`、`test_jit_context` 共 64 项通过（2 跳过）。
- 全量回归：从仓库根目录 `python -B -m unittest discover -s tests -p 'test_*.py'` 共 667 项，4 failures（同一既有评审模型标识子用例）、8 skipped、0 errors；该差异源于本地副本测试钩子，同步到双仓时按既有方式剔除。
- 未执行/未完成：真实 OpenSandbox 中创建/上传/命令/下载/步骤提交各注入点的端到端故障演练只覆盖了本地假客户端与已实现门禁；真实两节点接管（S5）与跨节点/共享存储放量（S6）尚未执行。缺省关闭替换，需按任务或配置显式开启，可独立回退。

## 四、双仓同步与验证

- 代码提交：私有 `3e47a81`、公共 `13d418a`（与 S3/S5/S6 合并提交，因文件与门禁高度重叠，未按阶段拆分提交）。`Pending.md` 与本报告作为后续记录提交。
- 公共干净检出全量 680 项 `OK (skipped=8)`，其中 `test_sandbox_replacement_e2e` 3 项通过；私有检出全量 680 项为 4 failures、8 skipped、0 errors，4 项为既有本地 `post_approval_model` 评审模型标识差异。
- 同步时继续剔除本地 `post_approval_model` 钩子；公共保留 `case_verifier=self.case_verifier`，因为 v2 最终逐用例复核依赖该可注入验证接缝。真实 OpenSandbox 故障注入仍未执行。
