# PostgreSQL 连接池与事务

使用项目的 `postgres` 可选依赖安装 Psycopg 3 与同步连接池。已有安装升级时也要更新这个依赖组。只用 SQLite 时不需要安装这两个包。切换数据库仍沿用原有数据库地址配置，连接池参数写在运行配置 JSON 中。不要把数据库地址或凭据写进监控标签和共享示例。

## 参数和容量

| 配置项 | 默认值 | 含义 |
| --- | ---: | --- |
| `postgres_pool_min_size` | 1 | 空闲连接低水位，可设为 0。 |
| `postgres_pool_max_size` | 8 | 每个应用运行实例的最大连接数，必须大于 0 且不小于最小值。 |
| `postgres_pool_max_waiting` | 32 | 允许排队等连接的请求上限，超出时直接拒绝。 |
| `postgres_pool_timeout_seconds` | 5 | 申请连接的等待上限，单位为秒。 |
| `postgres_pool_close_timeout_seconds` | 5 | 退出时等待连接池线程和在途事务归还的时间预算，单位为秒。 |
| `postgres_statement_timeout_ms` | 30000 | 事务内每条业务 SQL 的执行上限，单位为毫秒。 |
| `postgres_lock_timeout_ms` | 3000 | PostgreSQL 单次等锁上限，单位为毫秒。建议小于语句上限。 |

同一应用进程内的 Web、路由、任务线程、后台记忆和数据库依赖检查使用同一个仓储。每个独立启动的应用进程各有自己的池。不要在创建连接池后再派生进程。独立迁移、管理工具和启动预检也要计入部署预算。

估算业务连接上限时，按角色分别计算进程数乘以单池上限，再相加。例如 1 个控制进程上限 8，3 个 Worker 进程各上限 4，业务最多占用 20 个连接。要从实际可分配连接数中扣除其他服务、迁移、运维和故障切换余量，再设置池大小。增加线程数不会自动增加池上限。

## 事务契约

- 服务采用同步 `store.tx()`。一个外层事务借一次连接，锁定、授权复核、写入和回执更新共用该连接。已有事务时直接向内部函数传递 `db`。仓储读方法自动加入同一线程的当前事务。
- 顶层 `store.tx(write=False)` 使用 PostgreSQL 可重复读、只读快照。在现有事务中显式嵌套 `tx` 使用保存点，继承外层的隔离级别。只读事务禁止升级为写事务。事务对象不能跨线程或在退出后使用。
- 模型调用、文件传输、沙箱执行和等待 SSE 通知应放在事务外。读取快照后先归还连接，写结果前重新检查归属、版本和权限。SQLite 沿用独立的连接与写锁，嵌套读取可复用外层事务。
- 借出前检查连接能否写入，失效或降为只读的连接退出池。新连接按原地址重连，数据库服务地址必须能指向当前主库。连接池不负责选主。归还时清除会话设置、临时对象和会话级锁。
- 已发送的业务 SQL 不会自动重放。收到 503 或连接中断时，先查原回执或确认业务结果。有幂等机制的提交使用原来的键和相同请求内容。提交结果不明确时不得用新键重新扣款或创建任务。
- 停机时停止借出并限时等待。在途连接在归还时关闭。这个上限约束连接池关闭环节，其他后台服务各自有停止流程。

## 查看运行指标

使用控制台会话或 X-Super-Agent-Token 读取 `GET /api/metrics`，其中 `database` 字段随现有指标快照保存。单独请求 `GET /api/metrics?scope=database` 只读本进程的内存计数，即使业务连接全部占用也无需排队借连接。这个接口不执行探活查询。SQLite 仅报告后端和是否启用连接池。外部 v1 服务不提供内部指标接口。详见[健康检查和运行监控](service-operations.md)。

| 观察项 | 指标与诊断 |
| --- | --- |
| 连接容量 | `pool_max`、`pool_size`、`pool_available`、`active`、`requests_waiting`。连接可能正在建立或清理，空闲数加活跃事务数未必等于池容量。 |
| 排队 | `requests_num`、`requests_queued`、`acquire_timeouts`、`rejected`。先检查慢事务和连接故障，再决定是否调整上限。 |
| 事务 | `reads`、`writes` 按外层事务开启模式统计。`committed`、`rolled_back`、`commit_unknown` 分别记录正常提交、回滚和提交阶段失联。嵌套保存点不会重复计数。 |
| 超时和冲突 | `statement_timeouts`、`lock_timeouts`、`deadlocks`、`serialization_failures`。检查写入顺序、持锁时长和并发竞争。 |
| 连接故障 | `connections_num`、`connections_errors`、`connections_lost`、`returns_bad` 来自连接池，`disconnects` 记录执行阶段的连接故障。 |
| 时延 | `acquire_ms`、`transaction_ms`、`locking_query_ms` 各取最近 512 次的 p50、p95、p99，单位为毫秒。最后一项是显式加锁 SQL 总耗时，包含数据库执行和通信，无法单独推算纯等待时间。 |

连接池计数随进程重启重置，不记录 SQL 正文、数据库地址、用户和任务标识。[预算账本](postgresql-budget.md)使用持久化流水，未切换的部署继续使用原预算文件。
