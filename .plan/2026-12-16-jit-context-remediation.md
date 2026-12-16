# 变更记录：即时上下文管理整改与离线复验（FIX-20261216-093611）

日期：2026-12-16

## 一、为什么要改

- 上一轮专项验收 `ACC-20261215-223929` 判定“不建议进入小规模真实模型验收”，T01/T10/T12 失败、T02–T06/T09/T11/T13–T15 部分通过、T16 未执行。
- 按 `docs/architecture/jit-context-remediation-plan.md` 执行 R0–R6 整改：先复现旧失败，再修复，保留修复前后原始证据，离线复验，不调用付费模型，不启用正式环境功能。
- 复现证据：`out/jit-context-acceptance/FIX-20261216-093611/raw/before/`（T01 12 轮停留 S1 且 `sandbox_deleted → finalize_step`；T10 三场景 `ready_for_review`；T12 PostgreSQL 主库仍写本地 SQLite）。

## 二、怎么改

业务源码（9 个文件，含 `runtime/executors.py` 与 `runtime/context/models.py`）：

- `super_agent/runtime/model_worker.py`：`run_tool_loop` 增加 `verify_step/final_gate/poll_inbox` 回调；步骤完成申请在活跃沙箱内验证并切换；同批次后续副作用工具冻结并保持工具配对；步骤边界重置临时对话并保留任务/轮次/预算；导出 `is_side_effect_tool`。
- `super_agent/runtime/direct_model_executor.py`：注入主库 `ContextStore`（缺失显式报错）；旧独立 `jit-context.sqlite` 单向导入；实现沙箱内快照/校验/终态回调；副作用前清除旧验证证据；交付前复核最终快照并据此写检查点/提交候选；报告增加 `context_step_transitions/business_steps/current_step/task_finished/final_gate`。
- `super_agent/runtime/context/manager.py`：`TaskState` 增加 `completed_steps/pending_completion/finished/final_gate` 并持久化；`step_complete` 持久化待验申请；`finalize_step` 校验快照与指令版本并提交证据、释放工作集、保存检查点；`final_gate` 统一交付门槛；指令入口与版本推进；`lease_seconds` 可配置。
- `super_agent/runtime/context/storage.py`：新增 `ContextStore.import_legacy_sqlite` 单向兼容导入。
- `super_agent/runtime/context/models.py`：`TaskState` 新字段、序列化与投影 `finished`。
- `super_agent/bootstrap/application.py`、`super_agent/runtime/workers.py`、`super_agent/runtime/executors.py`、`super_agent/application/memory.py`：按开关创建并注入主库上下文存储；`MemoryService.approve` 将上下文候选提升为真实项目记忆条目并同步 Markdown。

测试与驱动（`tests/jit_remediation/`，与批次 `harness/` 同版本）：

- 新增 `run_r1.py`（T01/T03 真实多步）、`run_r1_gate.py`（T10 门槛场景）、`run_t03.py`（六标记边界回放）、`run_r2.py`（T04 真实工具链召回、T02/T05、T06 容量与不可约阻断）、`run_r3.py` + `r3_worker_a/b.py`（T12 主库/旧库导入、T11 两进程租约接管）、`run_r4.py`（T13–T15）、`run_r5.py`（T07–T09 36 次配对回放与四图）、`run_r6.py`（T16）。
- `common.py`：输出路径参数化 `JIT_RUN_DIR`；修正 `traced_finalize` 步骤标签；`run_full_path` 支持预置指令与 `max_steps`。

验收交付：`out/jit-context-acceptance/FIX-20261216-093611/` 下总报告、测试矩阵、变更记录、复现指南、架构/失败/数据库/恢复/性能分报告、`raw/before` 与 `raw/after`、`charts/`、`harness/`、`changes.patch`。

## 三、这次改的依据

- 任务书：`docs/architecture/jit-context-remediation-plan.md`（R0–R6、输出文件与回复模板）。
- 验收结论：T01 PASS、T04 PASS、T06 PASS；T02/T03/T05/T07/T08/T09/T10/T11/T12/T13/T14/T15/T16 为 PARTIAL，其中 T10 最终答复竞态与 T12 跨目录快照/预算为 NOT TESTED。逐项证据见 `out/jit-context-acceptance/FIX-20261216-093611/test-matrix.csv` 与 `ACCEPTANCE_REPORT.md`。
- 回归：五条基线命令退出码均为 0（`test_jit_context.py` 17 项跳过 1、`test_direct_model_executor.py` 13 项、`test_worker_controls.py` 5 项、全量 483 项跳过 7、dashboard PASS），输出见 `raw/after/regression-*.txt`。
- 未解决项已同步记录至 `Pending.md`“即时上下文管理整改与复验（2026-12-16）”一节。
- 未调用付费模型，未启用正式环境功能；`context_management_enabled` 默认仍为 `False`。
