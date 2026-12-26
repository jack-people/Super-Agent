# 后台消费者部署与故障恢复

单机可继续用 `all`。需要独立重启、扩容或故障接管时，将多个 `consumer` 连接同一个已初始化的 PostgreSQL 主库。它们不启动 Web、收件箱、通知、渠道轮询、任务执行器或协调者选举。`api` 和 `worker` 不参加全库消费。

## 分配职责

`consumer_jobs` 默认包含下表五项，各职责仍需满足相应授权和依赖。`all`、`control-plane`、`coordinator` 可用空列表外移全部消费职责。独立消费者没有实际可运行的职责时拒绝启动。

| 名称 | 租约范围 | 持久化进度 |
| --- | --- | --- |
| `memory` | 试运行或正式、策略版本、含仓库和来源身份的证据分区 | 已处理证据数、批次和逐项结果 |
| `export` | 仓库、主体、渠道、目标名 | 为事件分配连续位置，按事件 ID 去重。默认关闭 |
| `cleanup` | 全库，约每 5 分钟 | 已处理的超时调用和到期正文数。每轮有上限，重新查找剩余对象 |
| `monitor` | 全库，按 `monitor_interval_seconds` | 最新日志统计和成功采样次数。每个服务仍独立检查本机依赖、线程和连接池 |
| `reconcile` | 账本身份，约每 5 分钟 | 复查待确认用量，记录处理量。保留未决差异，不自动退款或释放额度 |

独立记忆消费者要求日志来源、有效模型配置和已核验的 `postgres_budget_ledger_id`。独立对账仅在配置共享账本时运行。SQLite 账本仍由原协调进程负责。各实例需核对仓库、模型、预算策略、项目存储路径和身份配置。跨主机同步项目 Markdown 时应能访问同一项目目录。

## 启动与接管

例如将下列配置保存为 `maintenance.json`，在两台主机分别设置相同的 `SUPER_AGENT_DATABASE_URL` 并启动。

```json
{
  "consumer_jobs": ["cleanup", "monitor"],
  "consumer_lease_seconds": 30
}
```

```sh
python -m super_agent --role consumer --config maintenance.json --state-dir log-maintenance
```

Windows 也支持 `./run.ps1 -Database postgres -Role consumer -Config maintenance.json -StateDir log-maintenance`。为各实例限制凭据、文件访问与数据库权限。`consumer_jobs` 只控制启动哪些循环。

- 数据库取时，按职责锁定进度行。租期默认 30 秒，可设 3 至 3600 秒。模型调用约每三分之一租期续租。短事务过期或代次失效时回滚，其他实例后续扫描时接管。单实例需要服务管理器重启。
- 记忆同时校验仓库发布来源和交接代次，保留原审批策略。发送前失联可接续，可能已发送的调用按[记忆复核步骤](journal-memory.md)处理。项目 Markdown 是可重建副本，独立领取后核对内容再替换。数据库与文件系统无法联合提交，中断后按待同步标记重建。
- 尚无共享样本时，首次探测允许等待一个周期。下一轮仍缺样、已有样本过期或采样查询失败时检查 `journal_unavailable`。各实例应保持采样周期一致，至少一个实例启用 `monitor`。出现 `consumer_lease_expired` 时核对消费进程和数据库连接。不要手动清空租约、降低代次或删除回执。

## 授权导出

在现有受控配置中显式启用下列字段。替换为实际仓库、主体和渠道。配置多个主体时须指定 `dashboard_actor`。

```json
{
  "repository": "example/project",
  "allowed_actors": ["local-user"],
  "dashboard_actor": "local-user",
  "dashboard_source": "manual",
  "consumer_jobs": ["export"],
  "timeline_export_access": true,
  "journal_export_enabled": true,
  "journal_export_destination": "local",
  "consumer_batch_size": 50
}
```

按上节方式启动导出消费者。每轮最多处理 `consumer_batch_size` 条，范围 1 至 500。目标名是本库内的订阅标识。后台只登记事件引用和位置，不发送到外部。使用受控配置和相同数据库分页读取。

```sh
python -m super_agent.journal_export --config export.json --after 0 --limit 50
```

返回的 `items` 仅含位置、事件 ID、记录时间和类型。原文、工具参数、附件与模型响应不随之导出。下游处理成功后持久保存 `next` 并作为下一次的 `--after`。下游按事件 ID 去重。更改目标名会建立新进度。时间戳较早但较晚提交的记录会获得新位置。

发布和读取都按仓库、主体、渠道和当前项目授权过滤并记录访问审计。撤权后，已发布的引用也会被隐藏。恢复授权后如需查看跳过的位置，从更早的游标重新读取。已导出的外部副本由接收方管理。网页时间线仍使用原有权限与分页。

## 检查和回退

```sql
SELECT consumer, mode, policy_version, count(*) AS partitions,
       sum(cursor) AS completed, max(updated_at) AS last_change
FROM consumer_offsets
GROUP BY consumer, mode, policy_version;
```

`cursor` 的单位见上表。仅在同一目标内用导出位置续读，其他计数不可用于跳过历史。领取和续租也会改变 `updated_at`。按最小授权查看 `consumer_results` 和记忆批次。避免对外暴露分区键和结果内容。

升级前停止旧版写入者并核对未决调用。新版本复用现有表。退回内置部署时先停止独立消费者，保留主库进度，在同版本协调器恢复对应职责。若需回退程序，先停全部新消费者并复核在途调用、记忆发布来源和账本，避免混跑不识别租约的旧版程序。

运行 `python -B -m unittest tests.test_consumer_recovery` 验证。设置 `SUPER_AGENT_TEST_CONSUMERS_DSN` 时另测专用空 PostgreSQL 数据库，库名须以 `_test` 结尾。包括跨目录进程退出后的接管，使用合成事件和模拟模型。
