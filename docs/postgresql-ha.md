# PostgreSQL 同步主备与恢复手册

适用范围为 PostgreSQL 19、一主一物理同步备库、单活动的 PostgreSQL 预算账本。应用默认沿用[单库连接池配置](postgresql-pool.md)。仅配置多个地址可以重新选取可写连接，不能保证复制或隔离旧主。已有单库 Compose 文件也不会自动建立备库。

## 可用性取舍

已确认的回执、任务、交互记录、记忆、消费游标和预算预留共用主库的 WAL。同步提交要求指定备库完成重放。丢失这台备库时，系统主动停止新写入及新预算预留。仍能验证主库和账本身份时可进行只读核查。**恢复写入需要重新建立同步冗余**，应把这段时间计入写入恢复目标。大库全量复制可能需要很长时间。

生产环境应将数据节点分置在独立故障域，使用有仲裁、独立隔离手段和审计记录的外部高可用控制器，或由具备同等能力的托管服务执行。让一个控制面拥有提升和回切权限。两节点之间的连接超时、应用协调器选举和下面的只读检查都不能证明旧主已被隔离。无法确认隔离或存在分叉时停写，禁止自行提升。参见 PostgreSQL 的[故障切换说明](https://www.postgresql.org/docs/current/warm-standby-failover.html)。

## 部署前准备

1. 先完成[业务库初始化](service-roles.md)与[预算账本迁移和激活](budget-migration.md)。检查在途任务、待核账调用、消费进度、配置版本和未确认通知。验证最近备份可在隔离环境恢复。新空库先在独立初始化窗口完成这些步骤，再配置严格保护。保护开启后缺少活动账本会阻止访问。
2. 两端使用兼容的 PostgreSQL 版本、表空间和扩展。应用角色不持有提升权限。复制使用单独的受限复制角色、主机白名单、校验服务器身份的 TLS 和受保护的口令文件。只有指定物理备库可以使用该复制身份和名称。不要允许其他连接冒用同一名称。为应用提供读取复制状态和执行 `pg_control_system()` 所需权限，运维检查另需读取控制文件检查点、恢复状态、WAL 接收状态及账本和版本表。检查实际角色能看到发送进程的状态和 LSN。若托管平台隐藏这些信息或只提供异步复制，先验证适配方案，保持本模式关闭。
3. 在隔离部署窗口为两个节点准备以下参数。先准备物理备库并确认流复制，再在主库启用同步等待。变更生效方式遵循 PostgreSQL 的配置要求。启用同步等待前暂停业务写入。生产上还要按变更速率和磁盘容量设置复制槽的 WAL 保留上限，监控磁盘与槽失效，并维护独立的备份和 WAL 归档。

```ini
wal_level = replica
hot_standby = on
fsync = on
full_page_writes = on
max_wal_senders = 10
max_replication_slots = 10
synchronous_commit = remote_apply
synchronous_standby_names = 'FIRST 1 (sa_peer)'
```

### 建立或重建备库

在备库主机从已确认的唯一主库取新的物理基础备份。以下命令使用运维环境中的 libpq 连接配置，`PGHOST` 必须单独指定当前主库。目标使用全新的空目录。示例假设无额外表空间且槽尚未创建。存在表空间时先为每个表空间指定隔离映射。已有槽先核查归属、活跃情况及 WAL 保留状态，仅在确认可复用后去掉 `-C`。不要为解决重名自动删除槽。

```sh
pg_basebackup -D "$NEW_STANDBY_DIR" -X stream -C -S sa_peer -P
pg_verifybackup "$NEW_STANDBY_DIR"
```

校验通过后复核备份中继承的配置，尤其是 `postgresql.auto.conf`、归档路径、端口、恢复目标和旧的上游配置。在新目录创建空文件 `standby.signal`，设置以下参数。替换示例主机和账号，使用受管证书和口令文件。让控制器以备库身份启动新目录，确认 `pg_is_in_recovery()` 为真，写入路由不得指向它。不要重新启动旧主目录。

```ini
primary_conninfo = 'host=primary.example.invalid port=5432 user=replicator application_name=sa_peer sslmode=verify-full'
primary_slot_name = 'sa_peer'
recovery_target_timeline = 'latest'
```

用 [pg_basebackup](https://www.postgresql.org/docs/current/app-pgbasebackup.html) 建立物理副本。有关确认时点和备用服务器配置，见[同步复制说明](https://www.postgresql.org/docs/current/warm-standby.html)。

## 应用配置和检查

在隔离集群中验证过的诊断角色为普通登录角色，具有连接目标数据库和访问应用模式的权限，可读取 `budget_ledgers`、`super_agent_schema_migrations`、`ctx_schema_version`，可执行 `pg_control_system()`、`pg_control_checkpoint()`、`pg_get_wal_replay_pause_state()`，并具有 `pg_read_all_stats` 权限。统计读取权限覆盖整个实例，部署时请评估可见范围。该角色不需要复制、写入业务表或提升数据库的权限。应用运行角色另需原有业务权限。

在受信任的主库上通过 `SELECT system_identifier::text FROM pg_control_system()` 独立获取集群标识。保持所有[服务角色](service-roles.md)使用同一份受控配置。按环境替换下表中的值。

| JSON 字段 | 要求 |
| --- | --- |
| `postgres_ha_system_id` | 十进制字符串。物理副本沿用同一个系统标识，仅凭该值不能区分同源的旧快照 |
| `postgres_ha_standby` | 如 `sa_peer`，同时等于发送进程的应用名和活动物理复制槽名。只支持单一名称或 `FIRST 1 (名称)` |
| `postgres_ha_max_lag_bytes` | 非负整数，默认 16777216。主库已刷盘位置与备库刷盘、重放位置差值的上限。超过即停止写入。它不代表允许丢失的字节数 |
| `postgres_budget_ledger_id` | 已激活、通过核账的原账本 UUID，切换时保持不变 |

两个 HA 字段一起留空表示沿用原模式。严格模式拒绝退回 SQLite。通过环境变量 `SUPER_AGENT_DATABASE_URL` 提供受管主库入口或 [libpq 多地址 URI](https://www.postgresql.org/docs/current/libpq-connect.html)。例如 `postgresql://app@db-a.example.invalid:5432,db-b.example.invalid:5432/agent?sslmode=verify-full`。不要在 URI、命令行和日志放置凭据。使用直连或会话绑定的代理。每个候选地址可能单独耗费连接超时，故障期间单次借用可能先超时。

```sh
python -m super_agent.postgres_ha primary --config "$APP_CONFIG"
```

命令只读，成功返回 0。保存健康时的 `timeline`、`min_lsn`、取样时间和受控节点身份至独立的演练记录。核对监控与 [pg_stat_replication](https://www.postgresql.org/docs/current/monitoring-stats.html)。`flush_bytes` 与 `replay_bytes` 是本次观察到的字节差。发起计划切换时先排空所有写入，再取得最终位置。非计划故障时最后一次观测只能作为下限，不能证明之后的提交均已到达。

- 独立 API 的就绪检查随复制保护失败而关闭。业务进程的监控样本包含 `replication`，同步失效触发 `replication_unprotected` 严重告警。原因包括 `standby_unavailable`、`replication_lag` 和 `unsafe_policy`。无法查证集群或账本时按数据库不可用处理，拒绝读取和写入。
- 写事务进入及提交前检查物理复制状态。若备库在检查后断开，数据库提交仍可能阻塞。不可在线移除同步等待以强行释放请求。连接中断或取消同步等待可能发生在本地提交之后，查看 `commit_unknown` 并按原请求核对。
- Windows 启动器在严格模式下不拉起本机数据库服务。运行管理命令时也要传递同一份 `--config`，包括 `v1_admin`、`job_admin`、记忆和日志管理命令。独立迁移脚本只用于停写维护窗口。切换和回切期间禁止执行迁移。

## 主库故障处理

1. 停止新提交、任务领取、外部发送和维护操作，记录最后已确认回执、预算尝试 ID、消费游标和交付标识。先排除备库故障或单纯应用网络问题。
2. 从外部控制器获得仲裁和旧主隔离证据，确保旧主不能继续对任一客户端写入，禁止其自动重启。独立确认候选节点就是最后的同步备库，核对复制历史、提升前时间线、备份恢复历史和已确认写入。恢复出来的副本可能保留同一系统标识和时间线，严禁把它接入业务路由。
3. 确认旧主隔离后，由控制器停止候选库重连旧主。人工管理的备库将有效的 `primary_conninfo` 设为空字符串并重新加载配置，保留槽名和 `standby.signal`。确认配置生效，等待 `pg_stat_wal_receiver` 无记录。接收进程显示 `connecting` 时禁止提升。不要在确认旧主已隔离前断开复制。将 `SUPER_AGENT_HA_CANDIDATE_URL` 指向唯一的候选节点直连地址。使用故障前记录的时间线和最低 WAL 位置检查候选。

```sh
python -m super_agent.postgres_ha candidate --config "$APP_CONFIG" --timeline "$TIMELINE" --min-lsn "$MIN_LSN"
```

4. 要求命令退出码为 0。逐项核对系统标识、检查点时间线、恢复未暂停、接收连接已断开、已重放至接收位置和指定下限、物理槽配置、账本及结构版本。没有有效的下限、主备历史不明、缺少确认凭据或数据有差异时，保持隔离并转人工核查。
5. 由唯一控制器执行提升。人工管理的隔离集群可由 DBA 在候选主机执行 `pg_ctl -D "$CANDIDATE_DIR" -w promote`。确认退出恢复模式、新时间线生效，执行检查点并更新主库路由。检查程序自身没有提升权限。不要让人工和自动控制器同时发起提升。
6. 原主保持隔离。从新主重新制作物理备库，恢复同步后复验 `primary`。核对数据库只有一个可写主库，API 和后台连接池各自重连，协调器由备用进程或进程管理器以新代次注册。旧代次不能继续提交。
7. 复核回执和幂等映射、任务及交付记录、交互正文和来源、记忆撤销和消费位置、预算导入映射和预留。未知结果用原键、相同正文和原身份查证。核对已发送调用和通知接收端，未查明前禁止重发。确认可安全执行后逐步恢复流量。
8. 需要回切时重复停写、记录最终位置、隔离当前主库、核对候选、提升、重新建立冗余和业务核账。任一步失败时保留可证明的唯一主库，暂停新写入。不可将旧目录直接重启为主库或把客户端切回过期快照。

## 恢复演练

独立备份按保留策略保存。使用 [pg_verifybackup](https://www.postgresql.org/docs/current/app-pgverifybackup.html) 后，还需在完全隔离的目录、网络和端口恢复副本，禁止上游连接、自动注册、归档写回和业务流量。先核对恢复点、账本与删除、遗忘记录，再决定是否开放查询或继续恢复。

设置 `SUPER_AGENT_TEST_PG_BIN` 为 PostgreSQL 19 工具目录，使用有权在本机启动临时服务器的普通账号，安装项目 PostgreSQL 与 Web 依赖。执行以下测试。

```sh
python -B -m unittest -v tests.test_postgres_failover
```

[测试](../tests/test_postgres_failover.py)自行初始化随机目录、口令和回环端口，无需数据库连接地址。它模拟丢失备库、暂停重放、取消提交确认、立即关闭主库和计划回切，重新制作物理副本并恢复独立备份。每轮对照 14 张表，检查原键重试和预留结算。测试输出区分读恢复、同步冗余恢复和重新受理，时间从开始停止原主算起。未设置工具目录时此测试跳过。单机结果只覆盖小数据量的数据库进程故障，生产验收还需分别计入故障检测、外部仲裁、隔离和跨主机存储恢复耗时。
