# 对外 API v1

该接口供受信任的服务提交新任务和轮询状态。默认关闭。可在原有主机上额外绑定端口，也可[独立部署 API、协调器和 Worker](service-roles.md)，通过 PostgreSQL 共享回执和任务。v1 始终监听 127.0.0.1，拒绝跨站请求和转发头。跨主机使用[独立 HTTPS 网关与节点代理](api-ingress.md)，仅向授权服务网络开放。HTTP 速率限制仍按进程计算。

## 在原有主机上开启和授权

1. 先按[安装说明](installation.md)启动一次，使用内部控制台创建项目并记录项目 ID。选择隔离工作区。示例使用已有用户 `local-user` 和服务账号 `reporter`。将下面的字段合并到本机配置，保留原有用户、仓库和其余设置。首位用户及 dashboard_actor 必须是普通控制台用户。
2. 使用同一数据库和项目执行下方授权命令。默认 SQLite 使用 `log/super-agent.sqlite`，其他状态目录在子命令前指定 `--state-dir`。PostgreSQL 使用运行服务时相同的 `SUPER_AGENT_DATABASE_URL`。管理命令只读该环境变量选择 PostgreSQL，不自动加载 .env。
3. 启动或重启服务。也可以只在本次启动时传入 `python -m super_agent --api-v1-port 8766`。端口 0 表示自动分配，实际地址见启动输出。Worker 角色不会启动 HTTP。关闭时移除端口配置和启动参数并重启。关闭监听不会撤销已经受理的任务。

```json
{
  "allowed_actors": ["local-user", "v1:reporter"],
  "api_v1_port": 8766
}
```

客户端 ID 是以小写字母开头的 1 至 48 个小写字母、数字、下划线或连字符。请使用凭据管理器生成并保管至少 32 字节随机值的 URL 安全编码，例如使用 Python 的 `secrets.token_urlsafe(32)`。令牌长度限制为 43 至 128 个字母、数字、下划线或连字符。每个客户端使用不同的随机值。仅向管理命令的进程提供环境变量 `SUPER_AGENT_V1_PROVISION_TOKEN`，向调用者提供同一值。主服务和 Worker 不需要此环境变量。避免将令牌放入命令参数、配置、日志、URL 或请求正文。

```text
python -m super_agent.v1_admin grant reporter --project PROJECT_ID --scope tasks:submit --scope receipts:read --scope tasks:read --expires 2027-12-31T00:00:00Z
python -m super_agent.v1_admin rotate reporter
python -m super_agent.v1_admin revoke reporter
```

以上三个命令按需分别执行。将 PROJECT_ID 和有效期替换为实际值。grant 可重复给出 --project 和 --scope，完整替换授权并阻止原授权下的待执行工作继续启动。rotate 使用新的随机令牌，保留主体、授权和幂等记录，原令牌立即失效。revoke 无需提供令牌，撤销账号与项目授权。在途外部动作可能已经发生，撤销后需核对其结果。不要将同一个客户端 ID 重新分配给不同的主体。

项目需处于 active 状态，仓库必须与运行配置相符。服务主体同时受 allowed_actors 和项目授权表约束。已有 manual 渠道映射若与提交项目冲突会拒绝请求。所有执行节点需要一致的配置。执行器权限仍由项目原有授权链与沙箱策略控制。

## 调用契约

使用 `Authorization: Bearer` 请求头传入凭据。仅接受本机直接调用。无需浏览器 Cookie，不支持 URL 参数。带有效凭据可读 `GET /api/v1/openapi.json`，只列出下表中的操作。

| 操作 | 必要权限 | 返回 |
| --- | --- | --- |
| POST `/api/v1/tasks` | tasks:submit | 受理后返回 202、Location 和回执位置。相同请求已终结时返回 200。 |
| GET `/api/v1/receipts/{receipt_id}` | receipts:read | 受理状态、业务决定和对应的公开结果。 |
| GET `/api/v1/tasks/{task_id}` | tasks:read | 任务状态、时间、可用时的变更文件数量和模拟标记。 |
| GET `/api/v1/tasks/{task_id}/stream` | tasks:read | SSE 任务快照、状态变化和执行进度提示。 |

### 任务进度与换实例续读

使用支持响应流和 Bearer 请求头的 HTTP 客户端。同一客户端在不同实例上必须有相同的项目和任务访问权。首次订阅返回 `snapshot`，仅含任务 ID、状态、创建和更新时间、快照原因与游标。`task.status` 携带任务 ID、公开状态和游标，`worker.progress` 只携带任务 ID 和游标。流不包含作业输出、提示词、内部派发或其他任务的数据。期间每 10 秒空闲时间发送一次注释心跳。

处理完整帧后记下该任务最后的 SSE `id`，与 JSON 的 `cursor` 字符串相同。断线后可从另一实例向同一路径发起 GET，带上同一身份的凭据和 `Last-Event-ID`。保留窗口内只补发游标之后的授权事件。允许跳号，丢弃已处理的增量。游标不可用时收到 `reason=cursor_unavailable` 的新快照，用它替换状态和游标。没有本地状态时直接请求初始快照。无效游标返回 422，不支持 URL 查询参数。

每次发送前重新核对凭据、读取权限、项目授权、绑定版本和任务关联。授权失效或主库不可用时流会结束，重新请求后按 HTTP 状态处理。连接使用独立的 SSE 限额。进度仅供展示，完成状态与交付摘要以任务查询为准。

POST 仅接受 application/json、有效 Content-Length，最多 65,536 字节。正文只包含 project_id 和非空 instruction，指令最长 12,000 字符。必须提供 Idempotency-Key，长度 1 到 128，可用字母、数字、点、下划线、冒号和连字符。同一客户端在同一项目使用同一键时必须保持指令完全一致。超时或暂时故障应保留原键和原指令重试。不同项目和客户端可以分别复用相同键。使用新键会产生新话题。

### Python 调用示例

调用者通过自己的凭据管理器提供 `REPORTER_TOKEN`、`PROJECT_ID` 和本次请求的稳定 `REQUEST_KEY`。下面的示例使用标准库。遇到 429 或 503 时按 Retry-After 退避后再试。

```python
import json
import os
import time
from urllib.request import Request, urlopen

def call(path, data=None):
    headers = {"Authorization": "Bearer " + os.environ["REPORTER_TOKEN"]}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = os.environ["REQUEST_KEY"]
        body = json.dumps(data).encode()
    with urlopen(Request("http://127.0.0.1:8766" + path, body, headers), timeout=10) as response:
        return json.load(response)

ack = call("/api/v1/tasks", {"project_id": os.environ["PROJECT_ID"], "instruction": "生成测试报告"})
for _ in range(30):
    receipt = call(ack["location"])
    if receipt["status"] not in ("queued", "processing"):
        break
    time.sleep(1)
if "task_id" in receipt:
    print(call("/api/v1/tasks/" + receipt["task_id"])["status"])
else:
    print(receipt["decision"])
```

### 回执示例

以下省略共同的 receipt_id 和 status 字段。客户端按 decision 分支处理。提交权限本身不授予读取内容的权限。

```json
[
  {"decision":"received"},
  {"decision":"answered","answer":"可以按日期汇总。"},
  {"decision":"clarify","question":"需要哪一天的报告？"},
  {"decision":"pending_approval","next_action":"manual_intervention"},
  {"decision":"accepted","task_id":"0123456789abcdef0123456789abcdef"},
  {"decision":"rejected"}
]
```

inspect 同样返回新任务编号。clarify 需要补全指令并以新键重新提交。pending_approval 表示流程要求人工确认，当前没有服务账号代理审批或认领机制，请由有权人员人工处理。failed 和 manual_intervention 需要排查，尤其是 needs_review 状态，避免重复执行。完成受理不保证执行成功。任务状态 ready_for_review 表示待验收，accepted 表示交付已验收。v1 不提供取消、续接、审批、工作区访问、下载、日志或模型管理接口。

## 错误与重试

错误体包含 code、message、request_id、retryable。响应头 X-Request-ID 可用于定位本次访问。应用记录路由模板和耗时，不记录令牌、请求正文或幂等键。底层 HTTP 协议解析失败可能先由服务器拒绝。

| HTTP | 说明 |
| --- | --- |
| 401 | 未认证、无效、过期或已撤销 |
| 403 | 缺少操作权限、控制类指令或来源限制 |
| 404 | 对象不存在、项目授权无效、绑定变更或非原始客户端 |
| 409 | 幂等键冲突 |
| 413 / 422 | 请求过大或格式错误 |
| 429 / 503 | 提交与查询各有 16 个认证前并发槽位，认证后按[运行配置](service-operations.md)限制速率、并发和排队数量。等待响应头指定的秒数后以原幂等键重试 |
