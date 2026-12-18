# 变更记录：将 W1–W3 探针转为显式断言回归用例（第一批）

日期：2026-12-17

## 一、为什么要改

- 解耦计划“下一批工作”第 1 项要求按 1.2 节将已通过的 `s0_approval_probe.py` 与 `s0_workspace_probe.py` 转为有明确断言的回归用例。两个探针主要打印结果或只做宽泛断言，无法在后续重构中锁定错误原因、固定基线与拒绝边界。
- 完整授权链、篡改与不完整清单、历史空基线迁移等场景仍需后续补齐；本批先固化探针已覆盖且已通过的路径，不改生产代码。

## 二、怎么改

- `tests/test_workspace_binding.py` 新增 3 项（该文件共 9 项）：
  - `test_w3_approval_pins_base_commit_across_restart_and_head_move`：经真实 `Engine.receive` 审批、移动 HEAD、重复审批、关闭并重开应用后领取，断言 `project_id` 与 `base_commit` 保持批准时提交，重复审批返回 duplicate 且不覆盖基线。
  - `test_w3_empty_base_commit_is_blocked_and_pinned_value_survives_head_move`：固定值在 HEAD 移动后保留；空 `base_commit` 与不属于仓库的提交均抛出 `WorkspaceBindingError`，并分别断言错误原因。
  - `test_w1_w2_linked_worktree_reuse_inheritance_snapshot_and_rejections`：断言 linked worktree 分支前缀与固定 HEAD、同票复用保留未提交变更与空文件、同库其他票复用被拒（`another ticket`）、跨轮继承复制变更、同票与获准来源票快照恢复、跨项目快照被拒、错误分支与外部仓库分别以不同原因拒绝。
- 两个探针文件保留作为手工复核工具。

## 三、这次改的依据

- 计划 `.plan/2026-12-17-managed-agent-decoupling.md` 1.2 节与下一批工作第 1 项；[S0 验收报告](2026-12-17-s0-acceptance.md) 第四节；[W1–W3 修复方案](2026-12-17-w1-w2-w3-repair.md) 的 T01/T03/T05 验收设计。
- 运行 `python -B -m unittest discover -s tests -p test_workspace_binding.py`：9 项通过（Python 3.13.14，临时 Git 仓库与 SQLite）。
- 剩余未覆盖（已记入 `Pending.md`）：经 Router 选择来源、Dispatcher 领取并隔离原工作树的 A→B→B 授权链；快照可信摘要、绑定版本、篡改与不完整清单；历史空基线证据迁移、项目重绑、提交不可用和交付差异一致性；受管路径重解析点与越界路径。

## 四、双仓同步与 CI

- 私有提交 `bcfa080`、公共提交 `26b3d78`，`scripts/push_both.py` 双边密钥预检 PASS 并推送成功；两检出分别复跑 `test_workspace_binding.py` 均 9 项通过。
- 公共 CI 运行 [50215290779](https://github.com/jack-people/Super-Agent/actions/runs/50215290779)（提交 `26b3d78`）全部作业 success，`frontend` 按路径过滤跳过；私有 CI 匿名不可查。
