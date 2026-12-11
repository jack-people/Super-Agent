# Super-Agent 当前架构（V0.6）

Super-Agent 是面向单仓库的 Python 模块化单体，当前包版本为 **0.6.0**，数据库 Schema 为 **V6**。实现以《指导思想》中的连续交互、高效并发、克制主动和持久恢复为目标。控制面是统一的事件入口与协调点，Worker 在独立上下文和工作区执行任务，人工负责关键授权与结果验收。

## 运行与职责

| 组件 | 实际职责 |
| --- | --- |
| 控制面 | 接收网页对话、GitHub Webhook 和可选 REST 轮询事件。Router 决定任务归属，Dispatcher 管理领取，Outbox 统一汇报关键状态。 |
| 执行面 | Worker 原子领取任务，建立 Assignment 和 Thread 订阅，记录心跳与进展，并保存待审查产物。 |
| 状态层 | 默认使用 SQLite WAL，可通过 `SUPER_AGENT_DATABASE_URL` 和可选的 `psycopg 3` 切换至 PostgreSQL。应用层复用持久化协议。 |
| 交互面 | 本地 HTTP 服务绑定 `127.0.0.1`，单页控制台使用会话 Cookie 或 API Token。SSE 推送任务进展、追问注入和后台作业结果。 |

默认以 `--role all` 单进程运行，也可以拆为 `control-plane` 与一个或多个 `worker`。拆分后，控制面通过数据库中的 `realtime_events` 同步远端 Worker 事件，通过 `worker_nodes` 租约判断节点存活。跨主机部署使用共享数据库和共享快照目录。

## Router、状态与并发

- **确定性准入。** Router 按来源和外部事件 ID 检查幂等性。Fast Path 在读取会话上下文前校验仓库、操作者和跨仓 Fork。Slow Path 使用规则或 OpenAI 兼容、Anthropic、Gemini 网关。程序依据 Mandate 上限裁剪权限。
- **评估和写入。** Router 在一致的读事务内取得会话快照，释放数据库连接的锁后组织上下文、召回记忆并评估。写入前重新检查事件幂等性和会话快照版本，会话已变化时重新评估。短写事务原子保存事件、会话、任务、Mandate、评估和 Outbox 记录。
- **续接和汇报。** `Trigger → Thread → Ticket → Assignment → Attempt` 保存事件与执行关系。运行中的追问写入同一 Thread，由 Worker 订阅获取。待审查或阻断的任务可由后续请求开启下一轮。Outbox 去重并重试关键状态通知，渠道包括本地记录、GitHub、飞书与通用 Webhook。
- **订阅直通。** 授权通过后，同话题匹配有效运行中 Assignment、当前尝试及 active 订阅的事件直接走程序 Fast Path；跳过模型评估和记忆召回，滚动摘要使用程序生成。写入时先锁订阅，再锁话题并核对版本与目标，失效则重新读取或回到 Slow Path。事件、评估和 Outbox 原子保存，Worker 通过已有订阅游标获取追问。无有效订阅的事件保持原有语义评估，追问不改变 Mandate。
- **普通问答。** 模型 Router 对明确呼叫且无需工具或项目操作的问题可返回 `answered` 和经校验的 `final_answer`，不创建 Ticket、Mandate 或 Worker。答案与事件、评估及 Outbox 原子持久化，正文经脱敏后发送到原有回执渠道，不转发执行日志或推理字段。运行中任务的追问仍优先续接；需要工具的问答和工程操作继续走任务流程。
- **上下文与记忆。** Router 和 Worker 按 Token 预算组织历史与追问。过长的 Worker 上下文可在脱敏后外置，跨 Thread 记忆经人工审批后参与召回。事件提交后先唤醒 Worker 并发布 SSE 事件，再生成滚动摘要。摘要只在原摘要和事件序列仍匹配时写回。

## 全双工、执行和恢复

- 模拟执行器和开启 `stream-json` 的 Agy CLI 支持运行中读取追问。后续评论在 Worker 启动前到达时可进入初始上下文。后台作业可独立运行，结果写回原 Thread，中断记录在控制面重启后恢复处理。
- 默认 `simulation` 用于验证调度闭环。显式配置可启用 `agy_cli`、`local_process` 或 `opensandbox`。真实执行以 Git Worktree 隔离目标仓库改动，OpenSandbox 提供额外的容器隔离。本地进程仍拥有运行账号的 OS 权限。跨节点恢复可用 SHA-256 校验的工作区快照保留未提交改动。
- Watchdog 检查心跳、停滞、软循环和可选的语义目标偏离。按策略先发送 `NUDGE` 纠偏，再阻断或在剩余预算内恢复。代码改动停在人工评审环节，RSI 实验同样进入 `needs_human_review`。

本文描述随代码交付的能力。设计依据见《指导思想》第 2、3、4、5、6 节，配置和运行命令见 [README](../../README.md)。
