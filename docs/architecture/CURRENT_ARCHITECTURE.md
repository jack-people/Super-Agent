# Super-Agent 当前架构（V0.7）

Super-Agent 是面向单仓库的 Python 模块化单体，当前包版本为 **0.7.0**，数据库 Schema 为 **V8**（SQLite `user_version=8`，PostgreSQL `super_agent_schema_migrations=8`；即时上下文存储 `ctx_schema_version=4`）。实现以《指导思想》中的连续交互、高效并发、克制主动和持久恢复为目标。控制面是统一的事件入口与协调点，Worker 在独立上下文和工作区执行任务，人工负责关键授权与结果验收。

## 运行与职责

| 组件 | 实际职责 |
| --- | --- |
| 控制面 | 接收网页对话、GitHub Webhook 和可选 REST 轮询事件。Router 决定任务归属，Dispatcher 管理领取，Outbox 统一汇报关键状态。 |
| 执行面 | Worker 原子领取任务，建立 Assignment 和 Thread 订阅，记录心跳与进展，并保存待审查产物。 |
| 状态层 | 默认使用 SQLite WAL，可通过 `SUPER_AGENT_DATABASE_URL` 和可选的 `psycopg 3` 切换至 PostgreSQL。应用层复用持久化协议。 |
| 交互面 | 本地 HTTP 服务绑定 `127.0.0.1`，单页控制台使用会话 Cookie 或 API Token。SSE 推送任务进展、追问注入和后台作业结果。 |

默认以 `--role all` 单进程运行，也可以拆为 `control-plane` 与一个或多个 `worker`。拆分后，控制面通过数据库中的 `realtime_events` 同步远端 Worker 事件，通过 `worker_nodes` 租约判断节点存活。跨主机部署使用共享数据库和共享快照目录；跨节点接管默认关闭，须按 [跨节点部署手册](../cross-node-deployment.md) 单独预检和演练。

## Router、状态与并发

- **确定性准入。** Router 按来源和外部事件 ID 检查幂等性。Fast Path 在读取会话上下文前校验仓库、操作者和跨仓 Fork。Slow Path 使用规则或 OpenAI 兼容、Anthropic、Gemini 网关。程序依据 Mandate 上限裁剪权限。
- **评估和写入。** Router 在一致的读事务内取得会话快照，释放数据库连接的锁后组织上下文、召回记忆并评估。写入前重新检查事件幂等性和会话快照版本，会话已变化时重新评估。短写事务原子保存事件、会话、任务、Mandate、评估和 Outbox 记录。
- **续接和汇报。** `Trigger → Thread → Ticket → Assignment → Attempt` 保存事件与执行关系。运行中的追问写入同一 Thread，由 Worker 订阅获取。待审查或阻断的任务可由后续请求开启下一轮。Outbox 去重并重试关键状态通知，渠道包括本地记录、GitHub、飞书与通用 Webhook。
- **订阅直通。** 授权后，明确补充或续接、结构化 CI 事件在匹配当前 Assignment、尝试及有效订阅时可跳过模型。写入前复核订阅、话题版本及任务状态。Worker 只接收绑定本任务的续接事件。
- **回复、检查与开发。** Router 分开判断消息意图、任务目标和派发。进度从已授权任务记录读取，普通问答和澄清走回复通道。只读检查派发受限执行并标记「检查完成」。新开发和续接分开，显式续接须引用活动任务或可恢复产物。没有匹配目标时先澄清。
- **项目隔离与固定基线。** 任务按 `project_id`、`binding_version`、`base_commit` 绑定项目仓库与固定基线；快照、记忆、后台作业和交付差异均按项目隔离。批准后移动 HEAD 不改变已排队任务的基线。

## 执行、上下文与验收（P0–P2）

- **直连模型执行器（`direct_model`）。** 宿主机调用 OpenAI 兼容模型 API（tool calling），工具在 OpenSandbox 容器内执行；只读 Mandate 仅开放读工具，写任务零变更判 `blocked`。默认 `opensandbox_network_policy=deny_all`，容器不持有模型密钥。
- **执行书 v2 与逐步证据。** 获批需求绑定 v2 执行书（步骤、依赖、验收标准、用例）。`step_complete` 只提交请求，程序在沙箱内执行检查并 `finalize_step` 写入步骤证据；`final_gate` 校验终态、步骤证据、指令版本与最终快照后才允许交付，原因码包括 `NOT_FINISHED`、`CHECK_MISSING`、`NO_EVIDENCE`、`ARTIFACT_REFS_MISSING` 等。
- **即时上下文（`context_management_enabled`）。** `ctx_task_states`、`ctx_info`、`ctx_dependencies`、`ctx_workset`、`ctx_pins`、`ctx_events`、`ctx_checkpoints`、`ctx_session_entries`、`ctx_artifacts`、`ctx_candidates`、`ctx_instructions`、`ctx_intents` 保存任务状态、外部记忆、依赖图、工作集与恢复信息。`ctx_info` 以 `object_id` 全局唯一，实例 ID 包含任务/来源/版本作用域；工具输出、`memory_load` 副本与文件版本失效按根来源追踪。
- **会话日志、影子重建与同机恢复。** `ctx_session_entries` 单调事件日志带协议与摘要校验；影子重建对比实际请求；受控恢复默认关闭，开启后按检查点、租约与历史来源校验恢复，非法/截断历史拒绝恢复并保留证据。压缩评审异步执行，工具组后按检查点边界合并历史。
- **同机接管与租约（P1/S5）。** `claim_lease`/`renew_lease` 以严格递增 epoch 和条件更新保护执行权；失租执行者迟到写入/交付被拒；管理接口与执行器完成路径区分可信管理与派发归属。
- **任务隔离与资源回收。** 每任务独立 Git Worktree（同一源仓库的 `worktree add/remove` 使用跨进程咨询锁串行化）、独立沙箱与快照；任务结束清理沙箱、工作树与临时目录。交付快照在最终交付时包含全部已跟踪文件（含未修改测试），步骤检查点保持精简变更快照。
- **独立复核与沙箱测试。** `review_delivery` 生成/执行 `python_compile`、`python_unittest` 与 `functional_ACnn` 检查，记录实际 `network_policy` 与镜像；LLM 评审容错解析围栏/额外字段，缺失或非法判定阻断；`direct_model` 可在交付沙箱运行测试与预览。

## 跨节点与持久恢复（P3）

- `scripts/verify_cross_node.py` 与 `super_agent/runtime/cross_node.py` 实现失败即关闭的共享依赖预检：`cross_node_enabled`、运行角色、共享状态目录、制品/快照存储、可事务访问的共享预算账本（`worker-budget.sqlite`）、统一 PostgreSQL 与固定 Git 基线。
- 执行器在领取、心跳、续租与预算结算时复核共享依赖；账本缺失或不可用阻断执行，恢复原账本保留既有预留与扣费，不创建新账本。
- 已验证：真实独立 PostgreSQL 契约 23/23；两个独立 Docker 容器（同一 Docker 宿主）配合真实 PostgreSQL、独立私有卷、共享合成存储完成接管、预算连续性与制品/账本/Git 基线/数据库断开演练 17/17。**该演练不等同于生产双物理机验收**；真实双机网络、共享文件系统锁与正式放量/回退仍为目标部署待验证项，`cross_node_enabled` 保持默认关闭。

## 恢复与治理

- Watchdog 检查心跳、停滞、软循环与可选语义偏离，按策略 `NUDGE`、阻断或有限退避恢复；`application/progress_evidence.py` 区分心跳、输出与有效进展；取消、暂停、待验收、授权失效或执行器存活时不重跑。
- 分类恢复、慢路径批处理、多对多订阅策略、链式召回、路由追踪与依赖探测均已接入或提供可注入契约；合成回放与隔离证据见 `docs/phase5-acceptance.md`，真实渠道 SLA、真实模型成本/缓存命中与业务负载指标仍列为待验证。
- 推送前密钥检查与 pre-push 钩子见 [push-security.md](../push-security.md)；发布与回滚见 [release-0.7.0.md](../release-0.7.0.md)；数据库结构见 [database-schema.md](../database-schema.md)。

本文描述随代码交付的能力。设计依据见《指导思想》第 2、3、4、5、6 节，配置和运行命令见 [README](../../README.md)，未解决事项见 [Pending.md](../../Pending.md)。
