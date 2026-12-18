# 变更记录：S1 抽取沙箱生命周期（SandboxSession，保持 eager 顺序）

日期：2026-12-17

## 一、为什么要改

- 解耦计划 S1 要求先把 direct_model 主沙箱的创建、上传、导出与释放收敛到任务轮次级 SandboxSession，保持 eager 调用顺序，为 S2 并行/延迟启动和 S4 沙箱替换提供统一生命周期。
- 改造前 `DirectModelExecutor._execute_round` 直接持有裸 `sandbox_id`，创建、上传、多次下载和 finally 释放分散在同一大方法及闭包中；没有统一状态机、失败清理记录、代次句柄或并发等待者共享结果的能力。
- 取消、上传失败、删除失败等路径没有可追踪的清理记录；后续并行准备或替换沙箱时无法区分旧代次句柄和迟到结果。

## 二、怎么改

- 新增 `super_agent/runtime/sandbox_session.py`：
  - `SandboxState`：`NEW → PREPARING → READY → CLOSING → CLOSED`，准备异常进入 `FAILED`，所有路径最终经 `close()` 进入 `CLOSING`、`CLOSED`。
  - `SandboxSession`：提供 `prepare`、`ensure_ready`、`export_changes`、`close`、`retry_cleanup`。准备只启动一次，并发等待者观察同一结果（同一 sandbox id 或同一异常）；创建返回 id 后先登记归属再上传；`close` 幂等，与创建/上传竞态时由准备线程删除迟到结果；删除失败记录可重试清理项并按 owner 核对归属；创建失败无 id 时仅记录告警并依赖有界过期，不在会话内重复重建。
  - `SandboxHandle`：代次绑定句柄，`ensure_current` 拒绝过期/已关闭句柄；`export_changes` 在下载返回后复核状态与代次，丢弃迟到结果。
  - `SandboxCleanupRegistry`：进程内实例归属登记、待清理项与告警记录。
- 修改 `super_agent/runtime/direct_model_executor.py`：
  - 每轮按 `task_id`/`assignment_id`/`generation` 创建 `SandboxSession`，`prepare` 后取句柄；`should_upload` 保留创建后、上传前的取消/停止检查与原有返回语义。
  - `_verify_pending_intents`、`execute_tool`、`verify_intent`、`prepare_step_commit`、`verify_step`、`gate_in_sandbox` 与最终下载均改走句柄 `export_changes()`，工具分发前调用 `ensure_current()`；文件哈希缓存按轮次/代次重新建立。
  - finally 统一调用 `session.close()`；报告字段与计时事件名保持不变。`run_check`、步骤验证、交付复核的临时容器仍独立创建和清理，不使用主沙箱。
- 测试与探针：
  - 新增 `tests/test_sandbox_session.py` 12 项，覆盖状态机、并发等待共享结果、上传失败、取消与创建/上传竞态、删除失败重试归属校验、无 id 创建超时告警、归属冲突、过期句柄与迟到结果丢弃、三会话并发隔离。
  - `tests/test_direct_model_executor.py` 新增 `test_upload_failure_releases_created_sandbox`。
  - 新增 `.plan/s1_lifecycle_probe.py`（内部探针，不进入发布仓库）记录正常、取消、上传异常、评审修复四条路径的调用顺序、工具 schema 摘要、变更文件、评审结论和结果字段。

## 三、这次改的依据

- 计划：`.plan/2026-12-17-managed-agent-decoupling.md` 的 S1 节与“下一批工作”第 2 项。
- 改造前后探针输出完全一致：`out/s1/baseline_before.json` 与 `out/s1/baseline_after.json` 无差异，覆盖四条路径的沙箱调用顺序（创建、上传、下载、删除）、工具 schema 名称与 SHA-256、changed_files、review_history 状态与报告字段集合。
- 验证结果（源码工作副本，Python 3.13.14、Git 2.55.0）：
  - `python -B -m unittest discover -s tests -p test_sandbox_session.py`：12 项通过。
  - `python -B -m unittest discover -s tests -p test_direct_model_executor.py`：31 项，4 个既有评审模型标识子用例失败（改造前同样 4 个，源于源码副本的 `post_approval_model` 与测试断言差异，不属于本次改动）。
  - `test_startup_timing.py` 1 项、`test_workspace_binding.py` 6 项、`test_recovery_routing.py` 13 项、`test_jit_context.py` 18 项（1 跳过）、`test_worker*.py` 7 项通过。
  - 全量 `python -B -m unittest discover -s tests`：622 项，4 failures、7 skipped、0 errors（较改造前记录 609 项 5 failures、5 errors、5 skipped，本次未复现临时 Git 与文件占用错误；4 个失败仍为同一模型标识子用例）。日志见 `out/s1/full_tests.log`。
- 边界：本轮只做 eager 等价抽取；并行/延迟启动（S2）、会话日志（S3）、同票沙箱替换（S4）、跨进程接管（S5）、跨节点（S6）未开始；清理项注册表为进程内，真实 OpenSandbox 性能与 W3 复验未执行。

## 四、双仓同步与 CI

- 两个检出仅同步本次任务文件，未混入源码副本本地未同步的 `post_approval_model`/`case_verifier` 差异。私有提交 `960875b`、公共提交 `4d9c88a`，`scripts/push_both.py` 双边密钥预检 PASS、钩子安装并推送成功；两检出定向复跑 `test_sandbox_session.py`（12 项）与 `test_direct_model_executor.py`（私有 31 项、公共重点 4 项）均通过。
- 公共 CI 最终提交 `26b3d78`（运行 [50215290779](https://github.com/jack-people/Super-Agent/actions/runs/50215290779)）全部作业成功：`checks`、`docker`、`tests (ubuntu-latest, 3.10/3.12)`、`tests (windows-latest, 3.10/3.12)` 均 success，`frontend` 按路径过滤跳过。私有 CI 匿名不可查。
