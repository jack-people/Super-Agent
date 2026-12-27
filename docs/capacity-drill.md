# 隔离压测与容量评估

先确认哪一段在排队，再决定是否扩容。建议并排看三个数，即 202 的 p95、任务等到 Worker 领取的 p95、停止发请求后距最后一条本地交付确认的时间。

## 复现

真实 Git 历史、只读检查、代码修改、跨租期长任务、多仓库与突发限流的组合见[历史仓库混合负载验证](mixed-capacity.md)。

使用有 Git、项目 Web 和 PostgreSQL Python 依赖的开发环境。准备同一版本的 PostgreSQL 服务端、`initdb`、`pg_ctl`、`pg_basebackup` 和 `pg_verifybackup`。用普通用户在项目根目录执行。每次选择新的输出文件，避免与其他压测、编译或全量测试竞争资源。

```powershell
$env:SUPER_AGENT_TEST_PG_BIN = '你的 PostgreSQL bin 目录'
python -B -m tests.capacity_drill --smoke --output smoke.jsonl
python -B -m tests.capacity_drill --output burst.jsonl
python -B -m tests.capacity_report burst.jsonl
python -B -m tests.capacity_report burst.jsonl --workers
python -B -m tests.capacity_drill --paced --output paced.jsonl
python -B -m tests.capacity_report paced.jsonl
python -B -m tests.capacity_drill --steady-seconds 600 --rate 1 --worker-processes 2 --slots 2 --worktree --output steady.jsonl
python -B -m tests.capacity_report steady.jsonl
```

在 POSIX shell 里用 `export SUPER_AGENT_TEST_PG_BIN=/path/to/bin` 设置目录。只运行报告和统计测试无需安装数据库。执行 `python -B -m unittest tests.test_capacity_drill` 可验证统计和停止条件。

[测试程序](../tests/capacity_drill.py)仅用[一次性主备](../tests/pg_pair.py)，本机回环端口、临时数据目录、短期服务身份和临时 Git 仓库。禁止向它传入部署地址或生产数据。无外部模型请求，通知只写本地接收端。每次执行新建同步复制环境，正常结束或断言失败后停止测试服务并清理临时目录。强制杀死驱动进程可能中断清理。先确认数据目录和对应的测试端口再处理残留。报告只保留在本地。

## 负载

1. 先启动一个独立 FastAPI。协调器离线时专门把积压上限设为 2，8 个同时发出的请求应有 2 个 202 和 6 个 503。读取探针可用，就绪探针拒绝新流量。启动 Worker 与协调器，核对两次交付并确认就绪。恢复计时从启动协调器前开始，包含进程启动。
2. 默认模式按 1、8、32 个并发客户端，每档每类先用 1 或 2 个请求预热，再测三轮。客户端共用同一主体和项目，每个请求新建连接。`submit` 用不同幂等键在 v1 创建独立任务。`same_topic` 在驱动进程直接调用网页收件箱，提交有独立 ID 的同话题问题，校验持久化序号和完成顺序。该组没有 HTTP 和 Worker 执行成本。`hot` 重读同一任务，`spread` 轮读最近任务，`sse` 读取快照首帧并核对游标后断开。
3. 每个 Worker 进程一个执行槽，使用模拟执行器和真实 PostgreSQL 预算预留、结算、日志及工作区路径。每笔模拟调用固定 17 个输入和 4 个输出 Token，按每百万分别 1、2 美元计，预期为 25000 纳美元，无真实账单。基础等待 100 毫秒，慢模型对照 800 毫秒。保持一个协调器，依次测试 1 API 配 1、2 个 Worker，再测 2 API 配 2、4 个 Worker。双入口按客户端序号轮询。保留[默认并发与速率保护](service-operations.md)，**不重试**，分别统计拒绝和成功。默认组停用后台消费者以隔离变量，可能出现 `journal_unavailable` 共享统计缺失告警。
4. `--paced` 单独启动带共享日志监控采样的环境，保持两个 API，每档预热后独立按时钟到达，不等待上次请求返回。1 个 Worker 测每秒 1 个，2 和 4 个 Worker 分别测每秒 1、2 个。每个窗口 12 秒，按秒记录队列、执行中和完成数，停止后排空再升档。校验采样器最近 15 秒内发布过统计。`dispatch_lag_ms` 大时先排查压测端。`--smoke` 只做小规模链路检查，不参与容量对比。

5. `--steady-seconds` 支持 30 至 1800 秒的连续到达窗口，固定两个 API、每秒 0.5、1 或 2 个任务。每秒 0.5 个时使用偶数秒。可选 1、2、4 个 Worker 进程，每进程 1、2、4 个槽。默认每秒 1 个任务、2 个进程、每进程 1 个槽。预热后整个窗口不分批排空。每秒采样，每分钟输出一次在途及状态码计数。先核对截止时积压和压测端发起延迟，再看排空。
   原定速组仍要求全部 202。稳态组单列 429，按成功数计算交付吞吐并核验每笔受理。出现 429 时 `all_accepted=false` 表示未满足提交容量，即使末行有核账通过标志也不能认定为稳态达标。在线 503、零成功或核账异常仍会中止。
6. 可追加 `--worktree` 在同一临时托管仓库为每个合成任务创建真实 Git 工作树。默认只校验 Git 基线并生成模拟报告。两种模式均不调用外部 Agent CLI。工作树大小与元数据数量影响测量，长时间测试需给临时目录预留额外空间。参见 [Worker 配置](worker-capacity.md)。
7. 工作树组只发布独立报告，未修改的树应在宽限期后自动回收。每分钟记录工作树状态分布。交付完成后单独等待维护，最多 180 秒。核对所有任务含预热与离线测试的登记数、已回收数、实际 Git 注册和临时分支。维护尾部时间含 Git 最终检查，不并入交付耗时。报告含路径、变更、检查点的任务需要另测[保留策略](worktree-lifecycle.md)。

## 读数与停止条件

普通并发报告加 `--workers` 只展示任务提交。阶段耗时取各进程 p95 最大值后再取三轮中位数。每笔开销先按本轮成功数归一化。横线表示未采集。稳态报告默认包含 Worker 明细。

[汇总工具](../tests/capacity_report.py)读取带结束标记的完整运行，剔除预热。并发组的请求数为三轮总和，速率及各百分位取三轮对应指标的中位数，非合并分位数。每轮按最近秩法计算，样本少时 p95 和 p99 常等于最大值。定速组每档只有一个窗口，适合查找积压拐点，长期容量需另做稳态和峰谷复测。

| 字段 | 口径 |
| --- | --- |
| `latency_ms`、`success_per_s` | 仅成功请求的客户端延迟。成功数除以首批同步放行至最后响应的时间是短突发速率。另查 `status` 和 `rejection_ms` |
| `route_ms`、`queue_ms`、`execution_ms` | 收件箱创建至路由结束、任务创建至分配开始、分配开始至结束。来自服务时间戳，阶段可能重叠，百分位不可直接相加 |
| `completion_ms`、`delivered_per_s`、`drain_s` | 消息入库至执行结束。整批吞吐按放行至观察到本地交付确认计算，普通问题只等到路由结束。排空从最后响应或定速窗口截止开始，含约 100 毫秒轮询误差及查询开销 |
| `processes` | 每进程 CPU 秒增量和进程生命周期峰值常驻内存 MiB，驱动单列。未计 PostgreSQL 和 Git 子进程，多个峰值可能不同步 |
| `delivery_ms`、`notification_ms` | 从消息入库、从分配结束分别计至本地通知确认。包含发件箱轮询等待 |
| `claim_ms`、`binding_ms`、`worker_ms`、`executor_ms`、`worktree_ms`、`model_budget_ms`、`finish_ms`、`publication_ms` | 各 Worker 成功领取、绑定、执行全过程、执行器、可选 Git、合成调用含记账、结束处理与发布检查。稳态汇总取各进程 p95 最大值，不合并样本 |
| `git_wait_ms`、`git_add_ms` | 新建工作树时分别计量等待仓库锁和持锁执行 Git 的时间，两者均包含在 `worktree_ms` 中 |
| `requests_num_per_task`、`statements_per_task` | Worker 业务池借用次数、Transaction.execute 调用次数分别除以本轮成功数。含空闲探测及心跳，语句数不包括驱动内部 SQL、其他进程或独立通知会话 |
| `acquire_ms`、`transaction_ms`、`locking_query_ms` | 连接获取含检测，事务耗时含提交，锁语句计时含 SQL 往返。`capacity_lock_ms` 单列收件箱容量锁，`quota_lock_ms` 含额度锁记录准备和加锁。`n` 为样本数，`total` 为累计毫秒，并发时可超过墙钟时间 |
| `depth`、`peak_reservations` | 定速采样的 ready 为库内累积值，汇总的完成数已扣除前一轮。预留峰值来自预留至结算时间区间交叠，包含记账开销 |

每批核对回执、事件、任务、分配、交付物、本地通知和费用。异常状态、重复记录、核账差异、无成功样本、在线 503 或数据库超时等会令程序失败。保留标准错误和已输出的汇总行，查明原因后用新文件复测。相同负载下 p95 恶化超过 20% 建议调查，同时看成功数和工作量是否可比。

## 如何决定下一步

- 热点查询持续占用主库资源或多入口必须共享精确限额时，评估 Redis。用相同授权范围对比命中率、失效延迟、数据库负荷和缓存故障。撤回时限并发回主库。鉴权和计费以数据库为准。
- 比较待路由与待执行两种积压。Worker 忙时先优化执行链，增加消息代理不会释放执行槽。若索引、批量领取和消费者调整后仍长期投递滞后，再用事务发件箱试验独立队列，按事件和业务键去重，回退前停发布并核对游标。
- 编排决策还需要跨节点发布、故障接管、回滚耗时和人工干预数据。可先对无状态 API 做试点，保留原部署并排空后切回。配合[联合故障演练](phase5-drill.md)查证恢复行为。

此测试未覆盖真实提供商限额、长时间 SSE、真实沙箱、跨主机网络、共享盘争用或生产历史数据规模。按实际任务的执行时间和并发上限重新校准。
