# 变更记录：阶段 C 目标与状态恢复（恢复解析器、选择持久化、阶段动作矩阵与绑定版本校验）

日期：2026-12-17

## 一、为什么要改

1. 缺少独立的确定性恢复定位器（零磁盘读取、零模型调用、零建票），在多候选、跨 Thread 关联、失效编号、运行中/暂停/取消/待复核等阶段下容易误触发模型或重复派单。
2. `继续 <ID>，追加要求` 会丢失追加文本；审批后若项目绑定版本升级或权限被撤销，领取/恢复/交付缺少阻断校验。

## 二、怎么改

1. `super_agent/application/recovery.py`：
   - 新增不可变 `RecoveryDecision` 与 `resolve_recovery(...)`，按第 5.1 节优先级（`choice_id` / `target_task_id` / 显式 ID -> 当前 Thread 草稿 -> 当前 Thread 工作项与 `planning_targets` -> 项目内跨 Thread 确认 -> 无目标澄清）解析目标与阶段动作矩阵（第 5.2 节）。
   - 新增 `create_recovery_choices`、`lookup_recovery_choice`、`consume_recovery_choice`，支持短期 `choice_id` 单次消费、过期拒绝、权限复核与同事件重放幂等。
2. `super_agent/application/intent.py`：
   - 新增 `extract_resume_extra(text, task_id)`，保留显式任务 ID 后的追加修改指令。
3. `super_agent/application/router.py`：
   - 接入 `resolve_recovery`、返回公开 `recovery` 字段；移除裸“继续”对运行中任务的 `subscription_intent` 误投递；支持 `继续 <ID>，追加要求` 生成修订草稿；在 `_admit` 事务内校验 `expected_revision` 与消费 `choice_id`。
4. `super_agent/application/projects.py`、`dispatcher.py`、`ticket_manager.py`：
   - 新增 `verify_project_binding(db, task)`，在 `claim`、暂停恢复与 `finish` 交付前核对项目状态、`binding_version` 与 `project_access`。
5. `tests/test_recovery_routing.py`：
   - 新增 `StageCRecoveryTests`（T12–T17、T23）。

## 三、这次改的依据

- 改造计划：`.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 5、8、9 节（阶段 C）。
- 验证：`test_recovery_routing`（T01–T06、T12–T17、T23）、`test_work_items`、`test_subscription_wiring`。
