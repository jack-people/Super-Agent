# ADR-0001：保留 Python，采用模块化单体

- 状态：Accepted
- 日期：2026-11-25

## 背景

现有 Super-Agent 0.1 是 Python 项目，已有可运行的 HTTP API、模拟 Worker、SQLite 持久化和 34 项测试。改写为 NestJS/TypeScript 会带来迁移成本，却不解决当前缺少 Thread、Assignment、事件连续性和真实 Executor 的核心问题。

## 决策

保留 Python 后端，按 domain/application/runtime/infrastructure 分层。`super_agent.core` 暂时作为兼容导出层。前端暂时保留原生 HTML。

## 后果

- 可以复用现有业务状态机和测试。
- 后续模块可以独立演进。
- Python 继续承担核心服务；Node.js 仅用于前端构建/测试或工具。
