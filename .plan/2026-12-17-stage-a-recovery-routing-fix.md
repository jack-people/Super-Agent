# 变更记录：阶段 A 立即修复（裸“继续”本地澄清、草稿重显与未绑定手工需求去隐式资料）

日期：2026-12-17

## 一、为什么要改

1. 在 `direct_model` + `executor_review_enabled=True` 模式下，空白网页或无有效目标会话发送“继续”时，`router.receive()` 的 `transfer` 分支将 `resume` 意图覆盖为 `work` 并转入 `requirements.route()` -> `requirements.analyze()`，触发 `project_context(config)` 读取全局 `workspace_root` 并调用模型，甚至可能将开发仓库信息带入新对话。
2. 已有 `draft`（待回答问题或待确认）在页面刷新/会话丢失后发送裸“继续”时，同样会重新调用模型而非本地重显原版本与问题/确认指令。
3. 未绑定项目的手工需求会通过 `requirements.analyze()` 自动读取 `config.workspace_root` 下的项目文件及通过 `Router._evaluate()` 召回全局仓库记忆。

## 二、怎么改

1. `super_agent/application/router.py`：
   - 在 `receive()` 中保留 `resume`、`restart`、`mixed` 意图边界：裸“继续”且当前 Thread 有活跃 `draft` 时保留 `intent="resume"` 转入 `requirements.route` 本地重显；无活跃 `draft` 或携带显式 32 位任务 ID 时不进入 `transfer`，走 `direct` 交互分支并保留 `work_items.candidates` 澄清。
   - 在 `_admit()` 中避免 `intent == "resume"` 的通用分支覆盖 `requirements.route` 已生成的草稿澄清文案；当无目标且为裸“继续”时返回固定澄清文案“要继续哪项任务？请提供任务名称或编号，也可以回到原对话继续。”。
   - 对未绑定项目的 `manual` 来源，在 `receive()` 传入 `allow_project_context=False`，并在 `_evaluate()` 中跳过 `memory.recall`。
2. `super_agent/application/requirements.py`：
   - `analyze()` 与 `route()` 增加 `allow_project_context=True` 参数；为 `False` 时不调用 `project_context(config)`。
   - `route()` 在 `intent == "resume"` 且存在 `draft` 时，本地校验一致性并重显原版本问题或确认指令，不调用模型、不修改版本。
3. `super_agent/application/decision.py`：
   - `resolve_dispatch()` 在裸 `resume` 且无候选时返回一致的澄清提示。
4. `tests/test_recovery_routing.py`：
   - 新增 T01–T06 验收用例，先复现原问题（6 项全失败），修复后全部通过。

## 三、这次改的依据

- 改造计划：`.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 1、2、8、9 节（阶段 A）。
- 验证：`test_recovery_routing.py`（6 项）、`test_acceptance_review.py`（8 项）、`test_async_intake.py`、`test_execution_book.py`、`test_work_items.py`、`test_execution_book_scenario.py`、`test_direct_model_executor.py` 全部通过。
