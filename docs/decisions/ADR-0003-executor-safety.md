# ADR-0003：Executor 默认模拟，真实本地进程必须显式启用

- 状态：Accepted
- 日期：2026-11-25

## 决策

默认使用 `SimulatedExecutor`。`ConfiguredProcessExecutor` 必须同时配置 `executor_mode=local_process`、本地 Git 仓库路径和固定命令数组。子进程使用 `shell=False`，在独立 Git Worktree 运行，受超时和日志大小限制，不自动 commit/push/merge/deploy。

## 安全边界

独立 Worktree 不是 OS 沙箱。子进程仍有当前 Windows 用户权限。容器/OS 隔离完成前，不接受不可信任务，不开启无人值守真实编码执行。
