# 变更记录：S2 缩短首次推理等待（eager / parallel / lazy）

日期：2026-12-18

## 一、为什么要改

[解耦计划](2026-12-17-managed-agent-decoupling.md) S2 的出口要求尚未实现：执行器仍先创建主沙箱、上传工作树文件，再发出首次模型请求，首次推理一直等待环境准备。S1 已把沙箱生命周期抽成 `SandboxSession`，具备把准备移到后台或首次需要时再触发的条件，但还存在以下阻碍：

1. 工具描述与运行上下文绑定，工具注册表/提示词生成时就需要沙箱 ID，无法在沙箱创建前发出模型请求。
2. 工具没有逐项声明是否需要主沙箱、是否可能有副作用；若直接延迟准备，MCP、上下文工具和文件工具无法区分“必须等待”和“本地即可执行”。
3. 后台准备后，工具执行、步骤验证、交付导入和失败清理可能读取到不同代次的沙箱，或在取消、暂停、超时、授权变更后继续使用过期环境。
4. 无文件完成的回答仍会创建沙箱；但若无明确任务契约或必需检查仍依赖环境，零创建退出会漏掉安全验收。
5. 准备失败时模型消费已经发生，若仍然导入结果或进入复核，会把环境失败误报为成功。

用户要求“开始 S2”，按计划先保持默认 eager 行为不变，再实现并验证 parallel/lazy 实验策略。

## 二、怎么改

### 配置与控制器

- `super_agent/config.py` 新增 `DIRECT_MODEL_SANDBOX_START_POLICIES = ("eager", "parallel", "lazy")`、`Config.direct_model_sandbox_start`（缺省 `eager`）及配置加载校验；`config/executors/direct-model.json` 显式写入缺省值。非法值（空值、非字符串、未知策略）在 `Config` 与 `normalize_sandbox_start_policy` 两处拒绝。
- 新增 `super_agent/runtime/sandbox_start.py`：
  - `SandboxStartController` 包装每轮 `SandboxSession`，`start()` 同步准备（eager），`start_background()` 经共享有界池提交（parallel），`ensure_ready()` 首次需要时准备（lazy）；多个等待者共享一次 `prepare`，`can_start` 在后台启动前再次确认允许，`failure_reason()` 与 `status()` 暴露统一失败原因和状态，退出时 `close()` 可重复调用。
  - `SandboxPreparePool` 使用 daemon 线程与 `BoundedSemaphore` 限制并发，复制 contextvars，记录 `active/peak/submitted`；模块级默认池供 parallel 使用。
  - `workspace_free_exit_allowed()` 仅在 lazy、尚未创建沙箱、任务显式 `allow_no_workspace is True`、无写入工具调用且没有 JIT 检查点/意图时返回 True。

### 工具描述与能力声明

- `super_agent/tools/base.py` 新增只读 `ToolCapabilities` 与 `tool_capabilities()`；`ToolBase` 新增 `requires_sandbox`、`has_side_effects`，未分类或声明为 None 的工具按 `(True, True, False)` 保守处理。
- `super_agent/tools/context.py` 新增 `SandboxUnavailable` 与 `ToolContext.sandbox_provider`；`require_sandbox()` 只在有沙箱 ID 或 provider 能给出非空 ID 时返回句柄，否则拒绝。`make_context` 接受空沙箱 ID、客户端和 provider，工具和 schema 可在沙箱存在前生成。
- 逐项声明：只读文件/搜索/差异/符号/仓库地图工具 `(True, False)`；写入、编辑、补丁、命令 `(True, True)`；`read_artifact` `(False, False)`；JIT 上下文工具 `(False, side_effects)`，其中 memory 保存/固定/释放、任务状态、步骤完成有副作用；MCP `RemoteTool` `(False, True)`。`run_sandbox_python`、`upload_helper_request`、`write_file`、`run_command`、`run_check`、符号工具改为调用 `context.require_sandbox()`，`run_check` 继续核对当前沙箱 ID。

### 执行器集成

- `DirectModelExecutor._execute_round` 在任务开始时锁定策略，评审轮次沿用同一策略；先准备工作树、校验固定基线、冻结上传包，再构造不含沙箱 ID 的上下文和工具 schema。
- eager 同步准备；parallel 在发出模型请求的同时提交后台准备；lazy 在首次需要沙箱的工具/收尾步骤准备。所有沙箱消费点通过 `current_handle()` 获取当前句柄，`export_changes()` 统一导出。
- 依赖沙箱或未分类的工具执行前等待准备完成，随后重新检查取消、截止时间、授权和工具权限；等待期间取消/暂停/超时会停止工具调用，准备失败返回 `SANDBOX_UNAVAILABLE` 并阻断交付。后台准备仍受原有心跳、预算、暂停和截止时间约束。
- 待核对副作用、快照不一致、基线不确定的任务保持原恢复门禁；准备失败时保留上传包作为产物副本，但不导入、不验收、不复核，报告写入 `sandbox_start`、`sandbox_prepare_failed`，结果以 `sandbox_prepare_failed` 阻断并记录实际模型消费。合规的无工作区退出允许 `sandbox_id` 为空且不创建任何沙箱。
- 临时验收容器、路径校验、删除再授权、不确定补丁拒收和快照哈希校验保持原语义。

### 测试

- 新增 `tests/test_sandbox_start.py` 15 项：配置缺省/校验/样例、能力声明与保守回退、无工作区契约、同步屏障证明模型请求早于上传完成且真实文件操作晚于上传、准备失败阻断交付并保留消费、并行上传中取消/超时清理并跳过工具、lazy 零创建退出、无契约与写入任务仍在交付时创建、首轮多工具只创建一次、等待后重新鉴权、两个并发请求只创建一次、准备池并发上限、评审重试两种策略、无上限任务三种策略。

## 三、这次改的依据

- 方案依据：[解耦计划](2026-12-17-managed-agent-decoupling.md) S2 第 1–5 条与出口条件、2.3 测试与放量判据、2.4 独立回退要求；S1 [变更记录](2026-12-17-s1-sandbox-session.md) 的生命周期接口。
- 本地专项：`tests/test_sandbox_start.py` 15 项全部通过；`test_sandbox_session.py` 12 项通过；工具/运行时相关 122 项通过（4 跳过）；Worker、复核、恢复相关 58 项通过。
- 兼容回归：`test_direct_model_executor.py` 31 项中仅 4 个既有评审模型标识子用例失败，与 S2 前工作区结果一致；该差异源于本地副本的 `post_approval_model`/`case_verifier` 测试钩子，同步到双仓时按既有方式剔除。
- 全量回归：从仓库根目录执行 `python -B -m unittest discover -s tests -p 'test_*.py'` 共 648 项，4 failures（同一既有评审模型标识子用例）、7 skipped、0 errors，日志 `.plan/s2-full-suite-root.log`；从 `tests/` 目录启动时 `test_baseline.CliTests.test_cli_output_file_and_compare` 因相对路径 `scripts/eval_baseline.py` 找不到而额外失败，改用仓库根目录启动后该项通过，与 S2 改动无关。
- 未执行/未完成：真实 OpenSandbox 环境中的 p50/p95 对比与放量阈值判定未做（本机只有假客户端与确定性屏障）；W3 真实环境复验、跨节点演练和真实模型费用样本仍属后续阶段。缺省仍为 eager，parallel/lazy 只作为按任务/配置显式开启的实验策略，可独立回退。

## 四、双仓同步与 CI

- 代码提交：私有 `43ee6c6`、公共 `89192c1`（`Complete S2 sandbox start policies (eager/parallel/lazy)`，21 文件）。同步时沿用既有方式剔除本地副本的 `post_approval_model` 与新增 `case_verifier=self.case_verifier` 测试钩子，只对双仓写入 CRLF 文本；私有 `Pending.md` 用中文、公共 `Pending.md` 用英文，各自的变更记录与代码一致。解耦计划仍按内部文档留在工作区，不进入双仓。
- `python -B scripts/push_both.py --private D:/A_ZJJ_Project/sync-work/private/Super-Agent --public D:/A_ZJJ_Project/sync-work/public --secrets-dir D:/A_ZJJ_Project/super-agent_v1.1`：双边密钥预检 PASS，推送完成（`d2b965e..43ee6c6`、`ccfa10f..89192c1`）。
- 双仓专项：私有与公共各自的 `test_sandbox_start.py`、`test_sandbox_session.py`、`test_direct_model_executor.py` 共 58 项全部通过；公共干净检出从仓库根目录执行全量 646 项为 OK（7 skipped），无本地副本的 4 个模型标识差异。
- 公共 CI：代码提交 `89192c1` 对应 [运行 50234072853](https://github.com/jack-people/Super-Agent/actions/runs/50234072853) 结论 success；`checks`、`docker`、Ubuntu/Windows 3.10/3.12 四组测试全部 success，`frontend` 按路径过滤跳过。私有 CI 匿名不可查。
