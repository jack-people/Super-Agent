# 跨主机 API 入口与故障转移

供可信服务网络中的 [v1 客户端](api-v1.md)使用。API A、B 分布在不同主机，两个网关也分别放在不同故障域。两台主机时可各放一套 API 和网关，验证每台都能承担全部流量。客户端只配置一个 HTTPS 服务名。

```text
客户端 ── TCP 443 冗余入口 ─┬─ 网关 A 8443 ─┬─ 节点 A 9443 ── 回环 API A 8766 ─┐
                          └─ 网关 B 8443 ─┴─ 节点 B 9443 ── 回环 API B 8766 ─┴─ 同一 PostgreSQL 主库
```

两个网关都主动探测两个节点。节点代理与本机 API 只共享网络命名空间，后端仍只认回环 Host 和直接连接。外部入口只提供 v1 与两个汇总状态码。网页、运维、消息渠道、制品和文件接口保留在独立管理网络中。参见[服务角色](service-roles.md)、[跨节点存储与恢复](cross-node-deployment.md)。

## 准备

1. 按服务角色说明准备数据库、项目和服务账号，单独执行数据库初始化。为各 API 配置一致的仓库、允许用户、隔离模式、[主备复制保护](postgresql-ha.md)和容量策略。逐台核对同一主库及同一版本。独立运行协调器和 Worker。预留单节点故障后的连接池、请求、长连接和带宽余量。
2. 仅在目标内网地址发布端口。防火墙限制 8443 仅允许入口及受控探测源访问，9443 仅允许两台网关，8766 不发布。验证宿主机的 Docker 转发规则。数据库仅对应用网段开放。不要向节点下发模型密钥，也不要把管理端口接到网关。
3. 使用不同用途的签发机构。证书目录放在检出目录外，文件只读挂载。PEM 身份文件包含证书链和对应的私钥，信任文件只含公开 CA 证书。容器用户 10001 需要读取权限。限制私钥的宿主机访问权限。

| 放置位置 | 文件 | 身份与用途 |
| --- | --- | --- |
| 每台节点的 `NODE_TLS_DIR` | `node.pem`、`gateway-ca.pem` | 服务端证书 DNS SAN 分别为 `api-a`、`api-b`。网关专用客户端 CA 只签发授权网关证书。 |
| 每台网关的 `GATEWAY_TLS_DIR` | `gateway.pem`、`node-ca.pem` | 客户端证书 CN 分别为 `gateway-a`、`gateway-b`。按节点专用 CA 和固定的 DNS 身份验证后端。 |
| 每台网关的同一目录 | `service.pem` | 服务端证书 DNS SAN 覆盖统一服务名，两个网关可用各自密钥。 |
| TCP 入口、客户端 | `service-ca.pem` | 校验服务名及签发链。客户端按惯例使用受信任 CA 时可使用系统证书库。 |

## 逐台启动

环境变量由部署系统分别注入各主机。下面命令在项目根目录执行。不要将凭据放进命令或版本库。构建含 PostgreSQL 驱动的发布镜像，在两台主机指定相同的 `API_IMAGE`，上线应固定已验证的镜像摘要。

```sh
docker build --build-arg INSTALL_EXTRAS=postgres -t "$API_IMAGE" .
```

在每台节点提供 `NODE_IP`（固定内网 IPv4）、`NODE_TLS_DIR`、`SUPER_AGENT_API_CONFIG`（只读 JSON 文件绝对路径）、`API_DB_DIR` 和 `SUPER_AGENT_DATABASE_URL`。数据库目录提供 `root.crt` 和用户 10001 拥有、权限 0600 的 `pgpass`。DSN 使用匹配证书的主库服务名、数据库用户与库名，要求 `sslmode=verify-full`，口令由挂载文件提供。每台节点保留独立状态卷。

```sh
docker compose -f compose.api-node.yaml config --quiet
docker compose -f compose.api-node.yaml run --rm --no-deps relay haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg
docker compose -f compose.api-node.yaml up -d --wait
docker compose -f compose.api-node.yaml exec api python -c "import http.client as h; c=h.HTTPConnection('127.0.0.1',8766,timeout=3); c.request('GET','/health/read'); print(c.getresponse().status)"
```

在每台网关提供 `GATEWAY_IP`（各自的固定内网 IPv4）、`GATEWAY_TLS_DIR`、`SERVICE_HOST`（统一 DNS 名，无协议和端口）、`API_A` 和 `API_B`（分别对应两个不同的固定节点 IPv4，无端口）。确认宿主机可路由到两个节点，包括同机节点。模板按固定地址启动，地址更换需逐台更新并重新创建网关。

```sh
docker compose -f compose.gateway.yaml config --quiet
docker compose -f compose.gateway.yaml run --rm --no-deps gateway haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg
docker compose -f compose.gateway.yaml up -d
docker compose -f compose.gateway.yaml logs --tail 40 gateway
curl --fail --cacert "$SERVICE_CA" --resolve "$SERVICE_HOST:8443:$GATEWAY_IP" "https://$SERVICE_HOST:8443/health/read"
```

最后一行从允许探测的主机执行，`SERVICE_CA` 指向 `service-ca.pem`。对两个网关分别检查 `/health/read` 和 `/health/ready`，再以真实授权的测试账号验证提交、查询和任务流。

**统一入口**使用冗余的四层负载均衡服务或已配好仲裁与漂移的 VIP。TCP 443 透传至网关 8443，主备或双活均可。主动以 HTTPS GET 探测 `/health/read`，校验服务证书并发送正确的 Host，只有 200 接流量。禁用 PROXY 协议和转发头。连接空闲超时至少 80 秒。参考 [HAProxy 3.2 配置](https://docs.haproxy.org/3.2/configuration.html)与[主备 TCP 模板](../docker/tcp-entry.cfg)。模板监听 8443，传入 `GATEWAY_A`、`GATEWAY_B` 的固定内网地址和 `SERVICE_HOST`，挂载 `/tls/service-ca.pem`。单个 TCP 代理仍是单点，模板本身不分配或漂移 VIP。

## 探测、限流与重试

| 路径或事件 | 流量处理 |
| --- | --- |
| 节点回环 `/health/live` | 容器存活检查，不访问主库。容器健康不代表已接流量。 |
| `/health/read` | 查询与 SSE 使用最少连接策略。按主库、表结构、复制保护以及本机排空标记判断。 |
| `/health/ready` | 提交池轮询。还需检查队列深度及协调器离线阈值。 |
| 只有查询池健康 | 继续查询和续传。提交也可进入查询池，由应用先校验授权与原键，已有请求返回原回执，正文冲突返回 409。新请求必须在数据库锁内重新检查容量，达到上限返回 503。 |
| 整个查询池不可用 | 网关查询返回 503，入口剔除该网关。所有网关失效时 TCP 可能直接断开，不能据此判定提交未落库。 |

网关的两个探针只返回汇总 HTTP 状态。模板初始关闭流量，平时每 2 秒检查，状态转换时每 1 秒检查。连续失败两次摘除，连续成功两次恢复。连接超时、TLS 握手、检查超时和客户端退避都会影响实测中断时间。监控每个网关的上下游状态变化、剩余健康节点数、503/429、连接数与响应耗时。单池只剩一个节点时预警，查询池清空时立即告警。网关请求日志仅保留后端、节点、状态和响应时间。HTTP 速率限制按 API 实例计算，跨节点总量另在可信入口控制。

代理关闭自动请求重试。客户端遇到连接断开、超时或 5xx 时，优先查原回执。没有收到回执时只用相同凭据、项目、幂等键及正文做有限退避重试，遵守 Retry-After。SSE 每次处理完整帧后保存游标，断线后带原凭据和 Last-Event-ID 重连，收到快照时以快照替换本地状态。原连接不会迁移。

## 维护与回退

先核实另一节点能独立承担流量。在目标节点写入本机标记，等两个网关的查询和提交池都摘除该节点，等待在途请求完成后再停机。标记持久保存在状态卷内，不会强行中断已连接的 SSE。长连接可在停止 API 后按游标重连。

```sh
docker compose -f compose.api-node.yaml exec api touch /var/lib/super-agent/api.drain
docker compose -f compose.api-node.yaml stop api
# 更新或回滚镜像后启动。更换网络命名空间时一并重建 relay 和 api。
docker compose -f compose.api-node.yaml up -d --wait
docker compose -f compose.api-node.yaml exec api python -c "from pathlib import Path; Path('/var/lib/super-agent/api.drain').unlink()"
```

移除标记后确认两池健康，再维护下一台。网关升级时先从四层入口摘除一台，排空、换版并验证后重新加入。换 CA 先让验证端同时信任新旧链，逐台更换身份，再移除旧链。若探测异常，撤回问题实例，核实地址、证书、主库和容量，保留原回执、主库及状态卷。必要时撤销外部入口，恢复可信回环客户端。不要放宽 TLS、Host 或授权规则。

## 复现实验

需要本地 Docker Compose v2、Python 和测试依赖 cryptography。使用独立网络、随机项目名、临时证书和全新的 PostgreSQL 19。脚本从上述两个 Compose 模板生成隔离配置，取消端口发布和自动重启，数据库链路仅在实验网络内。测试退出时回收该项目的容器和卷。

```sh
docker pull postgres:19
docker pull haproxy:3.2-alpine
docker build -t super-agent-ingress-check:5c --build-arg INSTALL_EXTRAS=postgres .
python -B tests/ingress_drill.py
```

脚本检查错误证书与伪造头、负载分配、容量耗尽、主动排空、进程被终止、原键去重、跨节点 SSE 续传和重入。以发出故障指令到连续十次成功查询中的首次成功估算中断时间，限时 15 秒，核对回执、映射和任务各一条。这个同机测试不覆盖物理断电、网络分区、真实 VIP、跨机数据库链路和数据库主备切换。上线验收需要在目标故障域复测，记录每次故障的开始、恢复、重试、原回执和事件游标，并核对业务与预算。
