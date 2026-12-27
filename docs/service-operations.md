# 服务健康检查、告警与限流

调整并发、队列或进程数量前，可先运行[隔离压测与容量评估](capacity-drill.md)，分别核对主动限流、数据库等待、排队和交付耗时。

分离部署的连接预留、同话题顺序和通知降级见[消息容量与并行路由](queue-routing.md)。

## 接入

健康检查使用内部 Web 端口，FastAPI 和兼容入口均支持。保留原有 Host、Origin 和同站检查。外部 [v1 端口](api-v1.md) 没有内部诊断路由。独立 Worker 不监听 HTTP，使用本地告警日志及控制端采样的共享心跳判断运行状态。

| GET 路径 | 认证 | 用途 |
| --- | --- | --- |
| `/health/live` | 无 | 200 和 `{"live":true}` 表示 HTTP 进程能响应。不会访问数据库、模型或沙箱 |
| `/health/ready` | 无 | 就绪时 200，否则 503 和 `Retry-After: 1`。只返回 ready 布尔值 |
| `/api/metrics?scope=runtime` | 凭据 | 查询当前实例运行快照，包含最近的数据库采样、实时池状态、HTTP、模型、业务计数和告警。无需新连接 |
| `/api/metrics?scope=database` | 凭据 | 读取[连接池](postgresql-pool.md)的进程内计数，无需新连接 |
| `/api/alerts` | 凭据 | 读取活动告警、最近 100 次变化和采样新鲜度 |
| `/api/metrics`、`/api/metrics/history` | 凭据 | 完整指标与原有 RSI 历史，需要数据库。运行快照仅附加到当前指标中 |
| `/api/dependencies` | 凭据或显式启用的本机控制台 | 既有依赖探测明细，可能发起实际检查 |

凭据指有效的控制台会话或 `X-Super-Agent-Token`。已有的匿名指标采集客户端需要补上凭据。不要把令牌放进 URL。探针响应不包含节点、队列、路径、凭据或错误细节。

## 就绪与故障处置

应用启动后按 `monitor_interval_seconds` 采样，默认 5 秒。首次成功采样前、服务关闭中、关键循环停止、池已满或已关闭、主库或账本不可用、迁移版本异常、磁盘空间不足时就绪返回 503。样本有效期取采样间隔的三倍与依赖探测超时的两倍加 3 秒中的较大值。监控线程使用短事务，PostgreSQL 最多等 250 毫秒借连接，每条采样语句最多 750 毫秒，仍受更短的数据库配置限制。客户端轮询健康接口不会触发采样。

- 监控确认数据库、账本、存储或服务循环故障后暂停收件箱新增受理、领取和受监控的模型发送。数据库仍可读取时可查询历史和重放已受理请求的回执。主库不可用时业务查询也可能失败。先检查 `runtime.database` 和 `runtime.sample`，恢复后等待新采样。不要把就绪失败直接当成重启条件。
- 独立 Worker 将必需的执行依赖异常视为未就绪。合并进程和控制端保留查询与排队服务。执行所需的 Docker 或沙箱不可用时，停止领取新的执行任务，继续发送心跳。已有执行、租约、授权及结算规则继续生效。
- 复用既有非生成式依赖检查。受监控的真实模型请求按操作分别统计。HTTP 401、402、403、429 立即暂停相应操作，其他失败默认连续 5 次暂停。默认冷却 60 秒，之后只放行一次正常业务调用尝试恢复。成功时解除暂停，失败后继续冷却。不会为验证恢复重发旧请求。模型异常不会导致 Web 存活失败。
- 发现 `budget_unconfirmed`、`model_payment_required` 或 `memory_review` 时，检查[账本](postgresql-budget.md)和服务商证据。未知用量单独统计，不推算为零，不自动释放预留或重试未确认发送。未决记录本身不代表账本不可用。

## 运行指标和告警

`runtime.http` 按监听器和操作汇总。total、errors、client_errors、limited、unavailable 为启动以来的计数。inflight 为当前占用。error_percent 是最近 60 秒最多 2048 个已结束请求中的 5xx 比例，latency_ms 为同一窗口的 p50、p95、p99。空窗口返回 null。SSE 耗时包括连接持续时间，另看 sse_connections。每类至少有 10 个样本时才评估慢请求和错误率，排除探针和 SSE。

`runtime.sample.queues` 包括未结束消息、人工复核、最老消息与排队任务时长、待发通知、有效及过期 Worker 心跳和超时分配。`runtime.sample.budget` 给出当前账本的预留与未确认情况。完整结算统计见内部 metrics 的 budget。`runtime.database` 复用池等待和加锁语句计时，后者含查询执行时间。

`runtime.sample.journal` 用最新 500 条交互检查尝试记录缺失、正文不可用、可用正文大小、记录延迟及过期状态。仅引用内容不视为丢失。未确认尝试、已有消费记录中仍处于领取或重试的数量、导出消费者待办和记忆试运行状态来自各自的共享表。pending_exports 只统计已登记的 export 消费，不代表未注册的下游系统。窗口中的 stored_bytes 不是全库体积。另看进程累计写入的正文大小、过期清理数与磁盘可用空间。

`runtime.models` 按固定操作键统计发送尝试、失败、已知 Token、用量未知及最近 256 次耗时。`runtime.memory_cost` 按 shadow、publish、manual 记录记忆调用。`runtime.events` 包括重复命中、限流、租约失败、正文写入和清理，以及记忆批次、证据、跳过原因、候选和采纳结果。计数用于诊断，最终费用以账本为准。进程计数和告警历史在重启后重置，数据库采样反映共享状态。外部汇总不能重复累加多个实例的共享表计数。

告警分为 critical 和 warning。首次出现及恢复时在 `super_agent.application.health` 写入固定代号、级别和状态，持续故障不会每轮重复写入。默认不向外部发送消息。可通过受保护的告警接口轮询，或由现有日志系统收集。持续异常时先查活动告警、采样时间和 fresh，再核对相应的队列、账本、依赖或心跳。进程完全失联需要由外部探针发现。

## 默认配置与退避

以下配置在重启后生效。建议先保留默认值，根据实际吞吐、池等待、拒绝数和延迟分位数调整。执行端的 CPU、连接余量及阶段计时见 [Worker 资源配置](worker-capacity.md)。

| 配置 | 默认值 | 含义 |
| --- | ---: | --- |
| http_submit_per_minute | 120 | 提交、登录、其他写操作与新建流分别计量 |
| http_read_per_minute | 1200 | 查询及诊断分别计量 |
| http_control_per_minute | 120 | 取消与暂停使用独立容量 |
| http_max_concurrent / http_max_per_client / http_max_per_project | 12 / 8 / 8 | 每个监听器、每类操作的总并发、客户端并发和项目并发 |
| http_max_streams / http_streams_per_client / http_streams_per_project | 32 / 8 / 8 | SSE 并发，断开时释放 |
| inbox_max_pending / inbox_client_max_pending / inbox_project_max_pending | 1000 / 100 / 200 | 共享收件积压总量、主体和项目上限 |
| inbox_routing_concurrency | 4 | 后台并行路由数，整数 1 到 16 |
| postgres_queue_notifications | true | 使用独立 PostgreSQL 会话传递空载荷唤醒信号，关闭后继续轮询 |
| worker_cpus_per_slot / worker_pool_reserve | 0 / 0 | 每槽逻辑 CPU 数、计算槽数时预留的 PostgreSQL 连接数 |
| worker_repo_limit | 4 | 每个项目同时运行的任务上限，跨 Worker 生效 |
| worker_worktree_gc / worker_worktree_grace_seconds | true / 5 | [托管临时树回收](worktree-lifecycle.md)开关和结束后最短等待秒数 |
| monitor_interval_seconds / monitor_worker_stale_seconds | 5 / 90 | 采样间隔与心跳过期时间 |
| monitor_queue_age_seconds / monitor_disk_min_mb | 60 / 128 | 最老积压告警秒数与可用空间下限 MiB |
| monitor_error_percent / monitor_latency_ms | 10 / 3000 | 5xx 比例及 p95 延迟告警阈值 |
| model_failure_threshold / model_cooldown_seconds | 5 / 60 | 连续失败次数及冷却时间 |

HTTP 速率采用令牌桶，容量为每分钟额度，按时间连续补充。客户端与已解析的项目分别扣减。内部使用直连地址，不相信转发头。v1 使用已认证服务身份。只有能解析出项目的请求计入项目额度。每类操作最多保留 2048 个近期额度键。进程间不共享 HTTP 配额或模型暂停状态，横向扩容时需在网关另做全局限流。

收件事务在授权与幂等检查之后核对 queued、processing、needs_review 消息及 queued 任务。PostgreSQL 使用事务级锁，SQLite 使用写事务。该检查针对经持久化收件箱的提交。已有回执不重复占位，仍需遵守 HTTP 限制。查询和取消不创建收件记录。

429 表示请求超出速率、并发或主体及项目额度。503 表示服务暂不可用或总积压已满。按 Retry-After 秒数等待，增加随机抖动并限制重试次数。网页使用原 external_id，v1 使用原 Idempotency-Key 与相同正文。响应丢失后先查回执。同键不同内容仍会冲突。恢复时确认积压下降、SSE 连接数回落、告警转为 resolved。回退程序时保留当前账本和数据库配置，本次无需迁移表结构。
