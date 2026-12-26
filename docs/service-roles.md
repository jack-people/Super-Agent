# 独立部署 API、协调器和 Worker

单机默认使用 `all`。当调用方需要独立重启、隔离故障或扩容提交与查询接口时，使用多个 `api`、一个协调进程和独立 `worker`，连接同一个 PostgreSQL 主库。先用模拟执行验证。

| 启动角色 | 内部网页、飞书接收 | 对外 FastAPI v1 | 收件、通知、巡检和渠道轮询 | 领取执行任务 |
| --- | --- | --- | --- | --- |
| `all` | 支持 | 可选 | 是 | 是 |
| `control-plane` | 支持 | 可选 | 是 | 否 |
| `coordinator` | 无 | 无 | 是 | 否 |
| `worker` | 无 | 无 | 否 | 是 |
| `api` | 无 | 独立端口 | 否 | 否 |
| `consumer` | 无 | 无 | 否 | 否 |

记忆提取、日志导出、保留期清理、全库日志统计与预算对账可由协调进程或独立 `consumer` 承担。通过 `consumer_jobs` 分配职责。独立进程要求已初始化的 PostgreSQL，无需协调器的 `--standby` 参数。参见[后台消费者部署与故障恢复](background-consumers.md)。

协调进程三选一。原有网页、内部话题 SSE、文件下载和飞书需要 `control-plane` 或 `all`。飞书接收依赖本机内部入口，启用时不可使用无 HTTP 的 `coordinator`。各项能力仍受对应开关和授权策略约束。拆分不改变记忆来源、审批和预算策略。

独立 `api` 实例通过 [v1 任务流](api-v1.md) 提供授权进度。连接相同 PostgreSQL 主库的实例可接续同一任务的游标，无需粘性会话。独立实例按 `cross_process_event_poll_interval` 轮询，默认 0.5 秒。空闲等待不占用数据库连接。升级时统一更新事件写入者，旧版写入者没有提交顺序保护。回退时关闭进度流并通过回执和任务接口读取最终状态。

## 单机部署

1. 按[安装说明](installation.md)安装 PostgreSQL 依赖。使用专用数据库和直连或会话模式连接。所有进程通过环境变量 `SUPER_AGENT_DATABASE_URL` 指向同一主库。不要在命令行中传入口令。每个进程独立计算连接池上限，协调进程还需一个专用连接。升级已有部署前，先停止新提交、核对在途任务、停旧进程、备份数据库和状态目录。旧版本没有协调锁，不要混跑。
2. 先运行一次初始化。需要创建项目时，临时使用内部控制台，按[接口授权](api-v1.md)创建项目、配置服务账号和项目权限，切换角色前停止原控制台。已有项目和凭据无需重建。初始化命令只准备主库，已有 PostgreSQL 预算账本仍沿用原配置。
3. 下例的 `runtime.json` 为协调进程和 Worker 使用的配置文件，`api.json` 只需一致的仓库、隔离工作区模式、允许用户和服务账号、限流及连接池设置。不要向 API 分发模型或渠道密钥。为每个 API 使用独立状态目录。单机后台进程共用受控的本机运行目录，以便访问同一项目文件、快照、模型设置和交付物。不要用网络盘共享本地 SQLite 文件。

```sh
python -m super_agent --config runtime.json --initialize-db
# 后续命令在不同终端启动
python -m super_agent --config runtime.json --role coordinator --state-dir log
python -m super_agent --config runtime.json --role worker --state-dir log
python -m super_agent --config api.json --role api --state-dir log-api-a --api-v1-port 8766
python -m super_agent --config api.json --role api --state-dir log-api-b --api-v1-port 8767
```

需要网页时，将上面的协调命令换成 `python -m super_agent --config runtime.json --role control-plane --state-dir log --port 8765`，并从该配置移除 `api_v1_port`，避免重复开启 v1。命令行角色覆盖 `runtime_role`。独立 API 端口依次采用 `--api-v1-port`、`api_v1_port`、`--port`，0 表示自动分配。只监听 127.0.0.1，拒绝外部绑定、转发头和 legacy 后端。

Windows 可以用 `./run.ps1 -Database postgres -Config runtime.json -InitializeDb` 初始化，随后分别使用 `-Role coordinator`、`-Role worker` 或 `-Role api -Config api.json -StateDir log-api-a -ApiV1Port 8766`。请为后台角色也显式传入对应的 `-Config` 和 `-StateDir`。启动器只匹配对应角色的主进程锁。独立 API 不启动沙箱，协调器不检查 HTTP 端口。

## 探测与故障处理

多进程扩容、账本要求、失联判定与回退步骤见 [Worker 扩容与接管](worker-scaling.md)。

部署前可按[多角色联合故障演练](cluster-recovery.md)在专用空库验证两个 API、主备协调器、两个 Worker 和两个消费者共同运行时的消息恢复、交付去重与预算核对。

独立 API 的三个探针允许回环直连的无参数 GET，不返回任务详情、认证信息或数据库地址。内部主机继续使用原运维接口。多主机部署、主动排空与故障演练见[双网关和 API 节点](api-ingress.md)。

| 探测或场景 | 行为 |
| --- | --- |
| `GET /health/live` | HTTP 服务存活返回 200，不访问数据库。 |
| `GET /health/read` | 反映能否查询回执、任务和事件。主库、复制保护或结构检查失败时返回 503。提交积压不影响查询池。 |
| `GET /health/ready` | 反映当前能否接受新提交。返回 `ready`、`coordinator`、`backlog`。主库不可用、结构不兼容或积压达到阈值时返回 503。 |
| API 退出 | 通过另一实例用原凭据查回执。响应丢失时用相同项目、幂等键和正文重试，禁止更换键盲目重发。 |
| 协调器失联 | 已提交的回执可查。新请求最多受理到 `api_offline_max_pending`（默认 64，设为 0 可停收），同时受全局、项目及客户上限约束。达到离线或全局上限返回 503 和 Retry-After。已受理请求仍可按原键重试。 |
| Worker 不可用 | 已派发任务继续排队，API 可以查询。恢复 Worker 后领取，协调器在线不代表有可用执行资源。 |

积压按全库待处理、处理中、待核查的回执及排队任务计数。就绪检查只反映全局容量，单客户限流和授权仍分别生效。协调器掉线但还有余量时可以返回 200，应同时监测 `coordinator`。检测受数据库识别断连及心跳超时影响。

协调进程使用单库登记、持有者代次、数据库时钟和专用会话验证所有权。默认第二个协调进程启动失败。需要自动接管时，可使用独立目录运行 `--role coordinator --standby`。原持有者断开或心跳过期后，待命实例可领取下一代。外部命令结果不明时须独立核查。详见[后台作业租约与故障恢复](job-recovery.md)。

回退到同版本合并模式时先停收并核查在途工作，停止拆分进程，在原主库和后台目录启动 `all`，按需恢复 v1 端口。不要清库、删除回执或重置消费进度。

## 容器示例

[compose.roles.yaml](../compose.roles.yaml) 是独立的单机示例。使用新数据库卷、共享后台目录及独立 API 文件系统。配置 `POSTGRES_PASSWORD` 和两个容器可读 JSON 文件的绝对路径 `SUPER_AGENT_ROLE_CONFIG`、`SUPER_AGENT_API_CONFIG`。空对象可用于模拟启动和探针检查，实际提交仍需授权和项目。示例各角色使用相同数据库账号，生产环境应单独管理迁移权限和运行账号。

```sh
docker compose -f compose.roles.yaml config --quiet
docker compose -f compose.roles.yaml up --build -d
docker compose -f compose.roles.yaml exec api python -c "import http.client as h; c=h.HTTPConnection('127.0.0.1',8766); c.request('GET','/health/ready'); print(c.getresponse().read())"
docker compose -f compose.roles.yaml down
```

示例不发布主机端口。仅在 API 容器内或与之共享网络命名空间的可信客户端访问回环地址。不要将回环监听改成公网绑定。停止时保留数据卷。主服务正常后可以[单独启动待命协调器](job-recovery.md#容器演练)。
