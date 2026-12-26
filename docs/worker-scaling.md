# Worker 扩容与接管

## 部署

使用同一个 PostgreSQL 主库，保留一个活动协调器。每个 `worker` 进程启动配置项 `workers` 指定的线程数。两个进程各配置两个线程就有四个执行位置。API 数量、后台记忆消费者和协调器数量不随之增加。主机故障切换还需要可独立恢复的存储、网络和数据库。

多主机部署按[跨节点部署与接管](cross-node-deployment.md)分别预检。各主机的运行目录和沙箱独立，运行目录与共享卷、Git 基线禁止嵌套。所有会领取同一仓库任务的进程须统一版本、模式和账本。预检通过后再启动独立 Worker，禁止用未启用跨节点保护的进程混跑。

1. 停止新领取，等待已有执行结束。备份主库、检查点引用的快照和共享配置。旧版本不识别执行租约，避免与新版混用。
2. 按[分离部署说明](service-roles.md)配置数据库连接，单独运行一次 `python -m super_agent --config runtime.json --initialize-db`。协调器和独立 Worker 只打开已准备的数据库。
3. 同一组进程使用相同仓库、授权范围、执行模式、模型配置、定价和内容存储。独立 PostgreSQL `direct_model` Worker 要求已经启用的 `postgres_budget_ledger_id`。部署前核对共享配置和额度覆盖文件。账本被冻结、标识或策略不符时禁止新领取。模拟执行可以不配置模型账本。
4. 同机可共用后台目录。跨目录或跨节点执行请按项目跨节点预检要求配置共享基线、快照、交付目录和上下文恢复能力。新节点必须能访问同一份结果。不要用不同的本地 SQLite 文件分摊预算。
5. 为每个进程单独分配连接池容量，预留协调器、API、心跳、账本和维护连接。观察队列等待、连接池超时、模型限额、磁盘和单位任务费用后逐步增加进程。

在不同终端启动以下命令。第一条只需一个活动进程，后两条可以独立重启。

```sh
python -m super_agent --role coordinator --config runtime.json --state-dir log
python -m super_agent --role worker --config runtime.json --state-dir log
python -m super_agent --role worker --config runtime.json --state-dir log
```

也可以在准备好的 [Compose 示例](../compose.roles.yaml)上运行 `docker compose -f compose.roles.yaml up -d --scale worker=2 worker`。每个容器内的线程数仍由 `workers` 控制。

## 执行与恢复

- Worker 标识含主机名摘要、进程号、启动实例 UUID 和线程序号。每次领取另外生成派发 UUID。检查点续跑可沿用尝试次数，执行权仍会换代。
- PostgreSQL 在短事务内跳过被锁的队列行。任务指针、派发、尝试和订阅一起提交。Git 和模型调用在事务外运行。
- 独立心跳每隔 `min(5 秒, heartbeat_timeout / 3)` 续租一次。数据库时钟决定到期。跨节点接管的退避时间也由数据库时钟计算与检查。节点存活、日志增长和有效进展分开记录。长时间无实质进展需结合 `progress_timeout` 排查。
- 失联后由协调器的 Watchdog 加锁复查。通常在租约过期后的下一轮巡检处理，另计依赖探测、重试退避和排队时间。取消、暂停、最大尝试次数和重复故障限制继续生效。
- 接管保留订阅游标，释放与旧派发匹配的上下文及检查点租约。直接模型的恢复需要启用上下文管理及 `context_takeover_enabled`，并验证快照、账本和未决操作。已进入工作区的本地命令、CLI 和单次沙箱命令若失联会阻止自动重放。先核查外部副作用再决定是否重试。
- 每次派发使用独立的 `workspaces/<派发 ID 前两位>/<完整派发 ID>` 目录。报告和快照在发布前校验执行权，任务完成时复核归属。交付包先写临时目录，提交前再核对已提交的任务结果。未引用的临时文件不能作为成功证据。
- 额度在调用前按日和任务串行检查。迟到回包只能结算原预留，重复结算相同用量不会重复计费。结果不明的调用继续占用额度，走既有对账流程。租约不能撤回已发出的外部请求。
- 跨节点模式先检查可领取任务，再在队列事务外验证共享存储、Git 基线和账本权限，最后在事务内重新选择并锁定任务。旧执行费用待确认、结果未知或存在争议时，跳过该任务，保留其重试机会。恢复原结算或经证据核实并完成对账后自动恢复领取。运行中发现计费时区变化时，应停止相关节点并核实变更。

## 观察与回退

运行指标中的 `worker_heartbeats` 统计新鲜线程数，`stale_workers` 和 `late_assignments` 用于排查失联。可在主库只读核查，避免输出用户输入和模型内容。

```sql
SELECT worker_id, role, status, last_seen_at
FROM worker_nodes ORDER BY last_seen_at DESC LIMIT 30;

SELECT a.worker_id, a.ticket_id, a.id, a.attempt_no, a.heartbeat_at,
       a.lease_until_ms - (extract(epoch FROM clock_timestamp()) * 1000)::bigint AS remaining_ms
FROM assignments a JOIN tasks t ON t.current_assignment_id = a.id
WHERE a.status = 'running';

SELECT assignment_id, status, count(*), sum(tokens), sum(nano_usd)
FROM budget_entries WHERE kind = 'charge' AND assignment_id IS NOT NULL
GROUP BY assignment_id, status;

SELECT t.id, b.assignment_id, b.status, b.disputed, b.started_at
FROM tasks t JOIN budget_entries b ON b.task_id = t.id
JOIN budget_ledgers l ON l.ledger_id = b.ledger_id
WHERE t.status = 'queued' AND b.kind = 'charge' AND l.state = 'active'
  AND (b.status IN ('pending', 'unknown') OR b.disputed);
```

缩容时先停止额外实例领取，让已发出的调用完成并核对未结账项，保留一个协调器和至少一个可用 Worker。回退应用版本前先排空全部受租约保护的派发，保留增量字段及账本，禁止手改心跳或删除预留来强制恢复。

## 验证

`python -B -m unittest tests.test_worker_scaling` 默认执行本地测试。设置 `SUPER_AGENT_TEST_WORKER_DSN` 指向专用、空白、名称以 `_test` 结尾的临时 PostgreSQL 数据库后，可运行多进程争抢、静默等待、失联接管和迟到结算测试。测试会创建表，结束后由测试环境销毁专用数据库。
