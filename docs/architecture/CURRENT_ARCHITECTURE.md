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
- **订阅直通。** 授权后，明确补充或续接、结构化 CI 事件在匹配当前 Assignment、尝试及有效订阅时可跳过模型。写入前复核订阅、话题版本及任务状态。Worker 只接收绑定本任务的续接事件。
- **回复、检查与开发。** Router 分开判断消息意图、任务目标和派发。进度从已授权任务记录读取，普通问答和澄清走回复通道。只读检查派发受限执行并标记「检查完成」。新开发和续接分开，显式续接须引用活动任务或可恢复产物。没有匹配目标时先澄清。
- **上下文与记忆。** Router 和 Worker 按 Token 预算组织历史与追问。过长的 Worker 上下文可在脱敏后外置，跨 Thread 记忆经人工审批后参与召回。事件提交后先唤醒 Worker 并发布 SSE 事件，再生成滚动摘要。摘要只在原摘要和事件序列仍匹配时写回。

## 全双工、执行和恢复

- 模拟执行器和开启 `stream-json` 的 Agy CLI 支持运行中读取追问。后续评论在 Worker 启动前到达时可进入初始上下文。后台作业可独立运行，结果写回原 Thread，中断记录在控制面重启后恢复处理。
- 默认 `simulation` 用于验证调度闭环。显式配置可启用 `agy_cli`、`local_process` 或 `opensandbox`。真实执行以 Git Worktree 隔离目标仓库改动，OpenSandbox 提供额外的容器隔离。本地进程仍拥有运行账号的 OS 权限。跨节点恢复可用 SHA-256 校验的工作区快照保留未提交改动。
- Watchdog 检查心跳、停滞、软循环和可选的语义目标偏离。按策略先发送 `NUDGE` 纠偏，再阻断或在剩余预算内恢复。代码改动停在人工评审环节，RSI 实验同样进入 `needs_human_review`。

## 第四阶段至第六阶段补充

- **分类恢复**：`application/progress_evidence.py` 区分心跳、输出与有效进展；`application/recovery_policy.py` 按失败类别做有上限退避，取消、暂停、待验收、授权失效或执行器仍存活时不重跑，并在任务表持久化 `next_retry_at` 与 `failure_category`。
- **慢路径批处理**：`application/batching.py` 定义批处理策略，`application/batch_collector.py` 在网关层按权限边界收集并发语义事件，按事件 ID 映射回结果；直通事件与订阅快路径不进入批次。
- **多对多订阅与链式召回**：`application/subscription_policy.py` 区分共享观察事件与唯一写指令，禁止把写指令广播给多个 Worker；`application/chain_recall.py` 沿引用图逐跳召回，受深度、条数与 Token 上限约束。
- **路由追踪与依赖探测**：`application/route_trace.py` 记录脱敏后的意图、候选、命中规则、最终决策与耗时；`infrastructure/dependency_probe.py` 提供可注入的服务健康探测，供恢复策略与状态接口使用。

上述能力均有隔离环境测试与合成回放证据；真实渠道、真实模型与业务库指标仍列为待验证，见 `docs/phase5-acceptance.md` 与 `Pending.md`。

本文描述随代码交付的能力。设计依据见《指导思想》第 2、3、4、5、6 节，配置和运行命令见 [README](../../README.md)。
