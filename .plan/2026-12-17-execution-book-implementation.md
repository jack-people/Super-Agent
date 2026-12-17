# 变更记录：任务执行书 v2 与逐步证据验证（B0–B4）

日期：2026-12-17

## 一、为什么要改

按 `.plan/2026-12-17-pro-planning-flash-execution.md`（Pro 仅用于初始规划，Flash 执行与独立验证）实施第 0–5 节行为：

- 原 `requirements.py` 只有 v1 需求报告，Pro/Worker 共用同一模型配置，缺少步骤、依赖和可执行用例；
- 执行器无法按步骤强制核验全部用例证据，模型声称完成或同类检查可通过即可推进；
- 每轮上下文没有按当前步骤注入获批用例正文，也没有受任务限制的只读分段查询；
- 需要在不破坏 v1 摘要、确认协议、订阅、权限、暂停恢复与独立复核的前提下，为每个任务维护一份获批执行书。

## 二、怎么改

- 新增 `super_agent/application/execution_book.py`：v2 规范化（临时 ID 一次性映射 REQ/AC/TC/S，稳定 Kahn 拓扑排序）、严格校验（环、未知引用、重复 ID、遗漏 AC/TC、无预期、路径越界、不支持 profile、64 KiB 上限、拒绝模型提供审批/权限/通过/证据字段）、摘要（排除 `version`）、`label()`、渲染 Markdown、审批绑定、`load_approved_plan`、`render_step_brief`/`render_repair_brief`、`verify_case_set`、`verify_plan_coverage`、`plan_read_section`。
- `super_agent/config.py`：新增 `planner_model`（默认空字符串保留旧流程），非空时校验直连、JIT、独立复核、model_gateway evaluator 端点/模型，并逐项报告缺项。
- `super_agent/application/requirements.py`：新增独立规划客户端 `planner_gateway`（复用 evaluator 端点与密钥变量，不接触 Worker 端点）；`analyze(..., planner=None)` 与 `route(..., planner=None)` 支持 v2 规划、修改草稿、版本确认；批准后不再调用规划器；v2 报告/渲染/审批/工作流分派到 execution_book，v1 解析和摘要保持不变。
- `super_agent/application/router.py`：订阅路由判断提前到需求门禁之前；待确认阶段的补充进入原规划会话，不创建写任务；显式答复/确认与活跃订阅补充按计划优先级处理，不广播多写目标。
- `super_agent/runtime/context/workflow.py`：v2 首次绑定按依赖顺序初始化 milestones/current_step/required_checks；恢复或重复 bind 只补派生索引，不重置进度；`verifying` 保留逐用例状态；`record_review` 整改步骤继承失败标准关联用例。
- `super_agent/runtime/context/models.py`、`working_set.py`：完整执行书只持久化一份；每轮投影只含索引（去掉 `plan`），按当前步骤确定性注入完整用例正文（完整/精简模式一致，恢复与切换步骤自动替换），固定信息超预算显式阻塞而非截断。
- `super_agent/runtime/context/manager.py`、`tools.py`：新增只读 `plan_read(section, ids, cursor, limit)`（task_id 由宿主注入，跨任务拒绝）；`finalize_step` 在推进前按获批版本核验当前步骤全部用例证据（缺失/过期/失败/未验证/不支持/拒绝/超时/零用例/全跳过分别阻断），并尊重基础检查失败；`final_gate` 检查整份清单覆盖率与最终快照；整改完成后回到可复核阶段；获批任务禁止模型改写里程碑/当前步骤/必验项；`final_gate` 固化提交修订号以支持幂等复用；`verification_report` 输出逐用例结果。
- 新增 `super_agent/runtime/step_verifier.py`：逐用例独立验证（每个用例独立沙箱、独立上下文），支持 `inspect`、`python_compile`、`python_unittest`（独立 Flash 仅把原用例转为可执行测试，保留编号/前置/操作/预期）；`dashboard_dom` 等无适配器记为 unsupported；权限取验证器与任务授权交集；零用例/全跳过/缺依赖/超时/拒绝均不可通过。
- `super_agent/runtime/direct_model_executor.py`：v2 任务初始化步骤里程碑，`verify_step` 在 `finalize_step` 前调用逐用例验证并传入证据，支持注入 `case_verifier` 供离线测试。
- `super_agent/bootstrap/application.py`：simulation 兼容配置清除 `planner_model`，避免 `replace()` 校验失败。
- 配置示例与说明：`config/executors/direct-model.json` 增加空 `planner_model`；`config/README.md` 增加启用组合、权限要求、支持 profile、回退方法。
- 测试：新增 `tests/test_execution_book.py`（14，含停用后获批文书仍可校验）、`tests/test_execution_book_context.py`（6）、`tests/test_step_evidence.py`（11）、`tests/test_execution_book_scenario.py`（2，经真实 Application 事件入口到 Worker/独立复核/整改）。

关键取舍：用例证据按步骤用例集校验而不是复用通用 `required_checks`，避免同 profile 多用例被合并；`required_checks` 只保留非用例配置检查；规划/执行/验证分别注入客户端，不全局替换 Config；未实现部分记录在 `Pending.md`。

## 三、这次改的依据

- 计划：`.plan/2026-12-17-pro-planning-flash-execution.md` 第 0–12 节与验收矩阵 V01–V20。
- 离线验证（模型与沙箱替身，不调用真实模型）：
  - `python -B -m unittest discover -s tests -p test_execution_book.py`：14 项通过；
  - `python -B -m unittest discover -s tests -p test_execution_book_context.py`：6 项通过（V07/V08/V09 状态所有权）；
  - `python -B -m unittest discover -s tests -p test_step_evidence.py`：11 项通过（V09–V13、最终覆盖、适配器失败模式）；
  - `python -B -m unittest discover -s tests -p test_execution_book_scenario.py`：2 项通过（获批后规划器零调用、三步内单步执行+独立复核、整改轮次继承用例并复验）；
  - 回归：`test_jit_context.py` 18 项（1 跳过）、`test_acceptance_review.py` 8 项、`test_subscription_wiring.py` 8 项、`test_full_duplex.py` 5 项、`test_direct_model_executor.py` 30 项、`test_async_intake.py` 4 项、`node tests/test_dashboard.cjs` 均通过。
- 未验证项见 `Pending.md`：阻塞反馈与用户答复恢复（B5）、网页完整执行书视图与问题答复（B6）、PostgreSQL 实时与旧库迁移验证、真实模型与真机浏览器实测等。
