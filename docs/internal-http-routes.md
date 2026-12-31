# 内部 Web 接口兼容清单

下表依据 [HTTP 处理器](../super_agent/server.py) 与 FastAPI 的内部路由整理。每行对应一个方法和路径。2B 收紧了事件流与交付的访问范围，新增三条内部查询路径。读操作也可能改变状态，不对生产请求做双写或影子回放。

## 请求边界

- 所有请求检查 Host（localhost 或 127.0.0.1 加实际端口）、Origin 和 Sec-Fetch-Site。拒绝跨站请求并返回 403。转发头不授予本机访问权。
- “读”沿用原有无需会话的查询范围。“凭据”要求 X-Super-Agent-Token 或 super_agent_session Cookie。“本机”在凭据之外允许显式启用的本机控制台，要求监听端和对端均为回环。“登录”使用正文令牌。“签名”使用 X-Hub-Signature-256 验证原始字节，另需 X-GitHub-Delivery 和 X-GitHub-Event。
- POST 要求 Content-Type 为 application/json，Content-Length 默认为 0 至 65,536 字节。技能包接口 `/api/settings/skills` 上限为 2 MiB，解压后文件合计不超过 1 MiB。全量保存角色和流程的 `/api/settings/agent-flows` 上限为 4 MiB，仍校验各项字数和数量。拒绝 Transfer-Encoding。认证失败返回 401，错误的 JSON 或业务输入返回 400，未找到返回 404，回执冲突返回 409，未处理异常只返回通用 500。应用错误均使用 error 字段。
- 异步头 X-Super-Agent-Async 可取 1、true 或 yes。回执范围包括 actor、project_id 和 thread_key。任务与回执按现有授权检查。工作项通过话题、任务与恢复选择返回。

## 两个入口的差异

| 事项 | FastAPI | 旧入口 |
| --- | --- | --- |
| HTTP 连接 | Uvicorn 使用 HTTP/1.1，普通请求可复用连接，SSE 可分块传输 | 标准库使用 HTTP/1.0 |
| JSON 格式 | 保留对象字段与 UTF-8，序列化空格可变 | 原序列化格式 |
| 接口说明 | 本机回环且提供有效令牌或会话后可读 `GET /openapi.json`，独立于下表 | 无 |
| 路径与请求头 | 拒绝路径中编码的斜线和重复的认证等关键头，不做尾部斜线跳转 | 沿用原路径匹配 |
| 非法 HTTP 报文 | 协议解析器可在路由前直接拒绝，应用的 JSON 错误约定适用于已解析请求 | 由标准库解析器处理 |
| 访问记录 | 可通过 Python 日志 `super_agent.web_api.asgi` 的 INFO 级别查看请求 ID、访问类别、路由模板、状态码和响应开始耗时 | 关闭请求日志 |

两种入口共享认证、收件、回执查询和任务存储。带 Forwarded 或 X-Forwarded-* 的请求都不能使用免登录本机权限。SSE 统一补齐安全响应头。网页地址、端口及调用方式见[安装和回退说明](installation.md)。

## 渠道、设置与交付兼容性

- GitHub 先验证原始请求字节，再解析 JSON。签名不能代替投递编号和事件类型。保留不认识的扩展字段，校验实际消费的文本和对象类型。飞书只接收启用后、来自授权群组的规范事件，用户权限继续由 Router 检查。
- FastAPI 严格校验模型配置和 Token 上限。保存模型时密钥只写，响应只返回是否已配置。旧版 11 个角色的配置仍可往返保存。
- 两个入口的 SSE 都要求凭据或显式本机授权。任务接口指向该任务所在的整个话题。每帧复查当前身份、来源、仓库、项目与话题归属。遇到混合主体或权限失效时拒绝或结束流。作业快照仅保留最近 12 行脱敏输出。
- 交付请求须带操作和当前快照的 64 位小写十六进制摘要。按操作限定文件路径、预览会话和输入。下载成功仍返回 `application/zip`，文件名为 `delivery.zip`。旧快照和非法路径返回 400。
- 静态预览的 `run` 响应包含入口路径 `entry`、入口文本 `html`、以相对路径索引的 Base64 资源 `assets` 和空 `session`。已有的快照所有权与运行授权检查仍然生效。预览最多接收 512 个文件、合计 8 MB，文本单文件上限 256 KB，受支持的二进制文件单个上限 2 MB。
- `/preview-frame` 只提供固定页面，不接受文件路径或会话凭据作为参数。控制台通过一次性消息通道交给它已筛选的资源。脚本在不透明来源中运行，不能直接请求网络。静态网页使用相对路径引用脚本、样式和媒体，可用 `fetch` 读取快照内 JSON。服务端接口仍走独立的沙箱服务预览。
- 对获准运行检查的网页交付，最终复核和原快照复验在隔离浏览器中检查控制台实际加载过程。使用包含 Playwright 和 Chromium 的验收镜像，例如 `super-agent-web-checks:browser-1`。预览加载失败将单独阻断通过，保留原验收项结果，可排查环境后复验。

## 实时流恢复

1. 初次订阅先发 `snapshot`。快照与游标在同一个只读事务中取得。每个数据帧的 `id` 与 JSON 字段 `cursor` 相同，均为十进制字符串。心跳每 10 秒空闲时间发一次，无 ID。
2. 浏览器原生 EventSource 自动携带 `Last-Event-ID`。手动续读也可以使用 `?cursor=123`。两者并存时优先使用请求头。每个字段最多一次，值为 0 至 9223372036854775807 的 ASCII 十进制数。无效值返回 400。
3. 续读只返回该话题中游标之后的授权事件。全局序号可跳号。按话题保存已处理位置，忽略重复或更小的增量 ID。收到快照时无条件替换当前状态和游标，包括清理历史后游标变小的情况。新页面没有配套状态，应重新获取快照。
4. 找不到游标、游标来自其他话题或超过当前进度时发送 `reason=cursor_unavailable` 的快照。初始快照为 `reason=initial`。快照后继续增量读取。保留窗口见[数据库结构](database-schema.md)。
5. `once` 支持 1、true、yes、0、false、no。启用时初次仅取快照，续读仅补到开始时的位置，没有新帧时直接结束。`max_events` 为 1 至 9 位非负整数，仅统计增量帧，0 表示不取增量。每项最多一次。两种模式均不改变消息、作业或任务的执行状态。

## 交互时间线

内部 FastAPI 和兼容 Web 入口共享三个 GET 接口的查询与授权逻辑。通过控制台的“交互记录”查看当前任务、整个话题或消息回执。口令、会话、签名、提示正文和工具参数不进入列表或导出。关闭窗口会清除页面内的时间线详情。

- 共享控制台使用部署者指定的 `dashboard_actor` 与 `dashboard_source`（默认 manual，也可填 github 或 feishu）。单一授权用户可省略 actor。多用户必须指定允许名单中的一位，否则拒绝时间线、SSE 和交付访问。不能通过 URL 选择其他用户。共享令牌代表同一个操作身份，不能作为多用户登录系统使用。
- 正文读取开关 `timeline_body_access` 默认开启。有效令牌或会话可以读取授权范围内的脱敏正文。启用 `local_dashboard_access` 时，本机直连免登录用户可查看元数据及 **本次调用** 范围内的模型与工具正文。其他正文仍需有效凭据。设置 `"timeline_body_access": false` 可对两种访问方式关闭正文。元数据导出独立使用 `timeline_export_access`，默认关闭，开启后仍要求有效凭据。导出只下载当前页元数据。查询、正文及导出在服务端留下审计记录。
- 常规查询携带 `receipt_id`、`thread_id`、`task_id`、`memory_id` 之一。按登记时间倒序排列，默认 25 条，最多 50 条。用上一页的 `next_cursor` 继续。游标不能跨范围复用。请求正文时同样指定原范围，禁止直接按内容引用读取。范围不匹配或失去项目权限返回 404。正文缺失、过期、超限或只有引用时返回原因。
- 任务或回执可附加 `focus_id`，值为日志列表给出的模型请求或工具提议的交互编号。模型详情包括该次逻辑调用的各次尝试、返回及关联工具。工具详情包括提议、启动、授权、返回和最终结果。独立验收工具在任务的执行过程中查看。翻页、正文和导出均需保留该参数。即使请求编号相同，不同调用也不能混用游标或正文。
- 仅当调用没有任务和回执时，允许单独使用 `focus_id`，服务端仍检查所属渠道、用户、仓库、项目和已有话题。先规划后确认的调用按原请求及回执追溯，只读取与所选调用明确关联的事件。
- 用量按整个查询范围的角色和操作汇总，重复翻页不累加。未知用量单列。批处理的共享请求不会向单个用户暴露其他成员的交互。已记录的时间线与任务状态独立于会话恢复日志。
- 没有任务编号的直接答复可以按回执或话题查看。来源记录会显示关联记忆及其当前状态。对仍有效的个人记忆，可在正文权限下读取摘要校验一致的用户上下文片段，最多 128 字符。遗忘后停止提供该引用片段，原交互日志仍遵循自己的保留策略。

## 日志中心

两个内部 Web 后端均支持 `GET /api/logs`。侧栏默认展示最近 7 天。选择 **仅看异常** 后可继续按异常类型筛选。聊天中的 **查看错误原因** 会定位到相关请求或任务，保留原有的 **交互记录** 入口。

- **本次调用** 可核对每次模型尝试、耗时、用量与工具结果。模型行预览前 6 次关联工具操作。**执行过程** 按时间倒序展示整轮任务，包括步骤验收、独立检查和最终状态。通过 **更早记录** 继续查看。执行中的首页会自动刷新，阅读展开的正文或向下滚动时暂停。**查看关联请求** 保留原来的请求筛选功能。
- 打开 **本次调用** 后，页面自动展开当页可用的模型输入、响应、最终输出以及工具参数和返回结果。多次尝试按序号区分，同名工具用提议编号对应。正文只在进入详情时读取。默认保留 14 天，单条超过 1 MiB 仅保存摘要信息。服务未返回有效响应时，只能查看已记录的错误信息。
- 模型等待期间显示已记录的请求状态。执行轮次、步骤编号和步骤验收决定从升级后开始补充记录，既有模型和工具事件仍可按已保存的关联查询。系统不展示模型内部推理。输入、返回值和验收明细遵循上面的正文权限、脱敏和保留策略。
- 聊天页可选中部分文字，或点击消息旁的 **复制**。选择文字时暂停替换聊天内容，取消选区后显示最新数据。浏览器禁止自动复制时，可在弹窗中手动复制。复制需求报告会取报告原文，保留尚未发送的草稿。
- 身份来自上文的控制台配置。每一页都会检查渠道、仓库、所有者与项目当前授权。身份不明确时只能看到服务信息。系统告警属于当前服务，按项目或任务筛选时页面隐藏全局告警。元数据访问留有审计记录。
- `category` 支持 `all`、`alert`、`route`、`model`、`task`、`tool`、`service`。`days` 支持 1、7、30，省略或 0 表示不限时间。`problems=1` 只查异常。`status` 可细分为 `failed`、`blocked`、`unknown`、`rejected`、`fallback`、`open`、`needs_review`、`timed_out`、`dead`。
- 可传 `project_id`、`task_id`、`trace_id` 或聊天事件的 `event_id`。按登记时间倒序，每页默认 25 条，最多 50 条。使用 `next_cursor` 翻页时保留原筛选条件和 `limit`。当前告警 `active` 与历史记录 `items` 分开返回。若历史库不可用，检查 `unavailable` 和监控新鲜度 `fresh`。
- 日志只显示预定义的原因和处理建议，不返回消息正文、模型原始响应、工具参数或异常堆栈。HTTP 402 表示本次调用被服务方拒绝。发送前拦截单独标记，前一次状态和当时的等待秒数仅在有记录时显示。详情过期、超限或校验失败时仅提供一般性建议。
- 新决策随评估保存路由路径，升级前的记录可能只包含决策结果。服务监控启停和告警变化从升级后开始记录，数据库不可写期间可能缺失。原 `/api/route-traces` 保留进程内最近 200 条的兼容接口。

## 逐路由对照

| 方法 | 路径 | 认证 | 请求字段与头 | 原响应及兼容结果 | 调用者 |
| --- | --- | --- | --- | --- | --- |
| GET | `/` | 读 | token 可选 | 200 HTML 或 302 回到 /，有效令牌设置 Cookie | 浏览器 |
| GET | `/preview-frame` | 读 | 无 | 200 静态预览框架，独立沙箱策略，不含任务数据 | 控制台 |
| POST | `/api/auth/session` | 登录 | token | 200 authenticated 及会话 Cookie，401 令牌无效 | 网页 |
| POST | `/api/auth/logout` | 凭据 | 空对象 | 200 authenticated=false 并清 Cookie | 网页 |
| GET | `/api/status` | 读 | 无 | 200 模式、存储、路由、模型、代理、authenticated 和 dashboard_actor，未授权或无绑定时该身份为空串 | 网页、启动探测 |
| GET | `/api/dependencies` | 本机 | 无 | 200 healthy 与 dependencies | 运维、使用引导 |
| GET | `/api/logs` | 本机 | category、days、problems、status、project_id、task_id、trace_id、event_id、limit、cursor | 200 当前告警、授权项目、日志摘要与下一页游标 | 网页 |
| GET | `/api/route-traces` | 本机 | 无 | 200 traces 倒序，去掉 receipt_ms | 兼容旧客户端 |
| GET | `/api/sidebar` | 读 | 无 | 200 tasks、threads，已授权控制台的无任务话题也带 project_id | 网页 |
| POST | `/api/sidebar/delete` | 本机 | kind、id | 200 删除结果，400 非法对象 | 网页 |
| GET | `/api/projects` | 读 | actor、source、repository | 200 projects，未授权为空数组 | 网页 |
| POST | `/api/projects` | 本机 | 查询 actor，正文 repository、display_name、request_id | 201 项目摘要，400 非法项目或作用域 | 网页 |
| POST | `/api/projects/register` | 本机 | 查询 actor，正文 root_ref、repository、display_name | 201 已注册项目，400 路径或授权错误 | 网页 |
| POST | `/api/projects/delete` | 控制台绑定的 manual 所有者 | id、binding_version | 200 归档项目登记并保留文件，400 无权限，409 版本变更或仍有在途工作 | 项目侧栏 |
| GET | `/api/fs/dirs` | 本机 | path | 200 目录信息，400 非法路径 | 网页 |
| POST | `/api/fs/pick` | 本机 | 查询 actor，空对象 | 200 path 或 unavailable，400 无可信用户 | 网页 |
| GET | `/api/recovery/candidates` | 读 | actor、project_id、source、repository | 200 candidates，最多 5 项 | 网页 |
| GET | `/api/recovery/choices/{choice_id}` | 读 | actor、project_id、source | 200 outcome 为 resolved 或 denied | 网页 |
| GET | `/api/tasks` | 读 | 无 | 200 tasks 含用量 | 网页 |
| GET | `/api/tasks/{task_id}` | 读 | 路径 task_id | 200 任务、进度与用量，404 未找到 | 网页 |
| GET | `/api/threads` | 读 | 无 | 200 threads | 网页 |
| GET | `/api/threads/{thread_id}` | 读 | 路径 thread_id | 200 话题详情，404 未找到 | 网页 |
| GET | `/api/assignments` | 读 | 无 | 200 assignments | 本机客户端 |
| GET | `/api/assignments/{assignment_id}/events` | 读 | 路径 assignment_id | 200 events，读取会推进确认游标 | Worker |
| GET | `/api/events` | 读 | 无 | 200 events | 本机客户端 |
| POST | `/api/events` | 本机 | source=manual、external_id、actor、repository、kind、text、addressed，可选话题与 agent_flow_id（工作流 ID 或 `agent:<角色ID>`），支持异步头 | 200 路由结果或 202 持久回执，400、404、409 | 网页、本机客户端 |
| GET | `/api/receipts` | 本机 | source、external_id 及范围 | 200 回执，400 缺少参数，404 无权或不存在 | 网页 |
| GET | `/api/receipts/{receipt_id}` | 本机 | 路径 receipt_id 及范围 | 200 回执，404 无权或不存在 | 网页 |
| POST | `/api/tasks/{task_id}/cancel` | 本机 | 空对象 | 200 取消结果，404 未找到 | 网页 |
| POST | `/api/tasks/{task_id}/pause` | 本机 | 空对象 | 200 暂停结果，400 状态不符 | 网页 |
| POST | `/api/tasks/{task_id}/resume` | 本机 | 普通暂停用空对象，流程确认须带 confirmation，附加 feedback 表示退回 | 200 恢复结果，400 状态不符 | 网页 |
| POST | `/api/tasks/{task_id}/retry` | 本机 | 空对象 | 200 重试结果，400 状态不符 | 网页 |
| GET | `/api/threads/{thread_id}/jobs` | 读 | 路径 thread_id | 200 jobs，404 未找到 | 网页 |
| POST | `/api/threads/{thread_id}/jobs` | 凭据 | command、label、cwd、timeout、simulated_steps、notify_thread、task_id | 202 作业，400 参数错误 | 本机客户端 |
| POST | `/api/jobs/{job_id}/cancel` | 凭据 | 空对象 | 200 [取消请求及当前状态](job-recovery.md)，待执行者确认，404 未找到 | 本机客户端 |
| GET | `/api/timeline` | 本机 | 单个范围、limit、cursor | 200 分页元数据、用量和验证状态 | 网页 |
| GET | `/api/timeline/{interaction_id}/body` | 凭据或本机单次调用授权，须开启正文 | 单个范围 | 200 已脱敏正文或缺失原因，403 未开放 | 网页 |
| GET | `/api/timeline/export` | 凭据与导出权限 | 单个范围、limit、cursor | 200 timeline.json 元数据，403 未开放 | 网页 |
| GET | `/api/threads/{thread_id}/stream` | 本机 | once、max_events、cursor、Last-Event-ID | 200 SSE，400 参数错误，401 未登录，404 未找到或无权 | 网页 |
| GET | `/api/tasks/{task_id}/stream` | 本机 | once、max_events、cursor、Last-Event-ID | 200 SSE，400 参数错误，401 未登录，404 未找到或无权 | 网页 |
| POST | `/api/tasks/{task_id}/delivery` | 本机 | action 及交付参数 | 200 JSON 或 delivery.zip，400、404 | 网页 |
| POST | `/api/feishu/events` | 凭据 | 飞书事件、thread_key | 200 路由结果，400 范围错误，404 禁用 | 飞书接收器 |
| POST | `/api/github/webhook` | 签名 | GitHub 原始事件及签名头 | 200 路由结果或 ignored，401 验签失败，404 禁用 | GitHub |
| POST | `/api/github/poll` | 凭据 | 空对象 | 200 轮询结果 | 本机客户端 |
| POST | `/api/evaluator/test` | 凭据 | 事件样本，可省略字段 | 200 dry_run 与评估详情 | 本机客户端 |
| GET | `/api/settings/advanced` | 已获访问权限且直连本机的普通控制台用户 | 无 | 200 功能管理配置目录、版本与生效范围，401 未登录，403 不可用 | 系统设置 |
| POST | `/api/settings/advanced` | 同上 | revision、changes | 200 保存后目录，400 无效配置，409 并发冲突 | 系统设置 |
| GET | `/api/settings/agent-flows` | 本机 | 无 | 200 [角色与顺序流程](agent-workflows.md)、版本及支持状态 | 网页 |
| GET | `/api/settings/extensions` | 本机 | 无 | 200 五类扩展、允许的本地操作与分类错误 | 网页 |
| POST | `/api/settings/extensions/check` | 已授权直连本机 | type、id | 200 本地配置检查，不启动进程或外发 | 网页 |
| POST | `/api/settings/plugins` | 已授权直连本机 | action、manifest 或 id，写入带 revision | 200 预览或目录，409 冲突 | 网页 |
| POST | `/api/settings/hooks` | 已授权直连本机 | action、rule 或 id，写入带 revision | 200 试运行或规则，409 冲突 | 网页 |
| GET | `/api/settings/hooks/history` | 已授权直连本机 | 可选 id、before | 200 按项目过滤的最近 50 条触发记录 | 网页 |
| GET | `/api/settings/skills` | 本机 | 无 | 200 技能目录、引用、版本和可选 MCP 工具 | 网页 |
| POST | `/api/settings/skills` | 本机 | action 为 load、save、delete、rollback、import 或 export，写入附 revision | 200 目录或技能数据，400 输入无效，409 版本冲突 | 网页 |
| POST | `/api/settings/agent-test` | 本机 | agent、prompt | 200 隔离调试结果和用量，400 配置或输入无效 | 网页 |
| POST | `/api/settings/agent-flows` | 本机 | 保存传 agents、flows、revision，运行前只读检查传 action=check、flow、revision | 200 保存结果或检查结果 steps、warnings，400 非法设置，409 版本冲突 | 网页 |
| GET | `/api/settings/models` | 本机 | 无 | 200 [角色、覆盖及版本](model-roles.md)，含兼容的 11 项 roles | 网页 |
| POST | `/api/settings/models` | 本机 | groups 与 revision，兼容 roles | 200 配置，400 非法设置，409 版本冲突 | 网页 |
| POST | `/api/settings/model-library` | 本机 | action、profile，可带 revision | 200 模型库结果，400 非法设置，409 版本冲突 | 网页 |
| POST | `/api/settings/tokens` | 本机 | executor_task_tokens | 200 用量上限，400 非法上限 | 网页 |
| POST | `/api/settings/executor-mode` | 凭据 | mode | 200 mode，400 不可切换 | 网页 |
| GET | `/api/memory` | 读 | status、q | 200 memories | 本机客户端 |
| POST | `/api/memory` | 凭据 | repository、kind、title、content、scope、来源和 decision 等 | 201 提案或 200 决策，400 校验失败 | 本机客户端 |
| POST | `/api/memory/{entry_id}/approve` | 凭据 | 空对象 | 200 批准结果 | 本机客户端 |
| POST | `/api/memory/{entry_id}/reject` | 凭据 | 空对象 | 200 拒绝结果 | 本机客户端 |
| POST | `/api/memory/{entry_id}/revoke` | 凭据 | 空对象 | 200 撤销结果 | 本机客户端 |
| POST | `/api/memory/{entry_id}/archive` | 凭据 | 空对象 | 200 归档结果 | 本机客户端 |
| POST | `/api/memory/{entry_id}/forget` | 凭据 | 空对象 | 200 遗忘结果 | 本机客户端 |
| GET | `/api/notifications` | 读 | status | 200 notifications | 本机客户端 |
| POST | `/api/notifications/dispatch` | 凭据 | 空对象 | 200 发件统计 | 本机客户端 |
| POST | `/api/notifications/{delivery_id}/retry` | 凭据 | 空对象 | 200 重试结果 | 本机客户端 |
| GET | `/health/live` | 读 | 无 | 200 进程存活 | 运维 |
| GET | `/health/ready` | 读 | 无 | 200 就绪或 503 暂不可用 | 运维 |
| GET | `/api/alerts` | 凭据 | 无 | 200 活动告警和最近状态变化 | 运维 |
| GET | `/api/metrics` | 凭据 | 可选 `scope=database` 或 `scope=runtime` | 200 指标、[预算账本](postgresql-budget.md)和记忆状态，指定范围时只返回[数据库指标](postgresql-pool.md)或[运行快照](service-operations.md)，无需借用连接 | 运维 |
| GET | `/api/metrics/history` | 凭据 | 无 | 200 history | 运维 |
| POST | `/api/metrics/capture` | 凭据 | 空对象 | 201 指标快照 | 运维 |
| GET | `/api/rsi/experiments` | 读 | 无 | 200 experiments | 运维 |
| POST | `/api/rsi/experiments` | 凭据 | name、hypothesis、baseline_version、variant | 201 实验摘要 | 运维 |
| POST | `/api/rsi/experiments/{experiment_id}/evaluate` | 凭据 | baseline_metrics、variant_metrics、notes | 200 评估结果 | 运维 |

## 传输差异

- FastAPI 入口使用 HTTP/1.1。旧入口使用 HTTP/1.0。日期、连接复用、流式分块、JSON 空白和字段顺序不参与比对。两端保留 no-store、nosniff 和页面安全策略。
- 新入口关闭自动补斜杠和交互文档，不注册对外 v1。新增的 `GET /openapi.json` 只对有凭据的本机回环请求开放。协议层无法解析的 HTTP 帧可能在进入应用前直接返回 400。
- [对照测试](../tests/test_fastapi.py) 核对清单覆盖率、真实端口、认证、关键路径及故障清理。两套服务分别使用独立状态目录。
