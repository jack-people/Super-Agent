# 变更记录：阶段 E 渠道与界面（项目 API、渠道映射、回执与前端按项目隔离）

日期：2026-12-17

> 状态：已实施，本机全量回归通过（603 项通过、8 跳过），前端 DOM 测试通过；已双仓同步并推送（私有 `520004d`、公共 `727fdfe`），密钥预检 PASS。依据 `.plan/2026-12-17-workspace-isolation-context-recovery.md` 阶段 E（T26–T30）。

## 一、为什么要改

阶段 A–D 已在后端建立项目作用域、恢复解析、绑定迁移与文件/执行隔离，但面向渠道与界面的接线层仍缺失，导致这些能力无法通过网页和消息入口生效：

1. `super_agent/bootstrap/application.py` 未组装阶段 B 的 `ProjectService`；`server.py` 没有 `GET /api/projects`、`POST /api/projects`、`GET /api/recovery/candidates`、`GET /api/recovery/choices/{id}` 端点。前端无法列出授权项目、无法新建受管空白项目、无法在重启后通过项目选择与任务确认找回原工作（T30）。
2. `super_agent/application/inbox.py` 的 `MessageInbox` 回执索引仅为 `(source, external_id)`，`_public`/`find`/`get` 未绑定 `actor`、`project_id`、`thread_key`。网页从项目 A 切到 B 后，相同来源与 external_id 的回执可能被另一上下文读取或误判为重复；同 key 换项目或换正文时冲突语义不完整（T26、T29）。`Router.receipt` 已有 actor 过滤但服务端未传 actor/project。
3. `server.py` 的 `/api/feishu/events`、`/api/github/webhook`、`/api/github/poll` 未应用 `Config.channel_project_mappings`，渠道侧事件无法归属到受控项目；飞书不同群、GitHub 身份映射可能跨项目串用（T27）。
4. `web/index.html` 提交的 payload 只有全局 `state.status.repository`，不带 `project_id`；`pending`、`draftKey`、`contextKey` 只按 thread 区分，未含项目维度。切换项目后旧回执可能更新到新会话，刷新后无法从服务端恢复项目绑定（T26、T30）。
5. `/api/receipts`、`/api/sidebar`、`/api/tasks`、`/api/events`、`/api/threads/<id>/stream` 等回执、列表与订阅端点未统一按身份与项目范围过滤（T26、T28）。

## 二、怎么改

设计基线：所有新行为受 `workspace_mode` 与显式 `project_id` 保护。无 `project_id` 的旧请求与旧客户端继续走现有链路（legacy 兼容）；一旦请求带 `project_id` 或渠道映射命中，服务端必须校验授权范围、回执归属与幂等冲突，前端必须按项目隔离渲染。不切换本机真实配置、不调用真实模型或真实渠道、不读真实业务仓库。

1. **Application 组装与项目 API**
   - `bootstrap/application.py`：构造 `self.projects = ProjectService(self.store, config, self.state_dir)`，供 server 复用。
   - `server.py` 新增：
     - `GET /api/projects?actor=&source=&repository=`：列出当前主体有 `project_access` 的项目（复用 `ProjectService.list_projects`），仅返回展示所需字段。
     - `POST /api/projects`：创建受管空白项目；仅允许 `repository` 为受控逻辑名、owner 为当前 actor；`request_id` 幂等；不接收 root、Git URL 或快照路径。
     - `GET /api/recovery/candidates?actor=&source=&repository=&project_id=`：只读列出授权范围内的任务/草稿候选（标题、状态、时间、引用），最多 5 项。
     - `GET /api/recovery/choices/{id}`：经 `lookup_recovery_choice` 复核主体、来源、项目、过期与消费状态。
   - 复用现有鉴权（token/cookie）；项目列表按 principal=source 维度过滤，网页 actor 不自行证明身份（沿用 allowed_actors 约束）。

2. **回执作用域与幂等冲突**
   - `inbox.py`：`submit` 接收并保存 `actor`、`project_id`、`thread_key`（来自已校验事件）；索引键扩展为 `(source, external_id)` 仍用于去重，但 `find/get` 支持可选 `actor`、`project_id`、`thread_key` 过滤，不匹配返回 404。
   - 同 `(source, external_id)` 且正文或 `project_id` 变化时，保持现有 `UserError("external_id already exists with a different payload")` 冲突语义，并在 `duplicate` 回执中标明 `scope_conflict`。
   - `server.py` `/api/receipts` 与 `/api/receipts/{id}` 透传 query 中的 `actor`、`project_id`、`thread_key`；`engine.receipt`/`router.receipt` 增加 `project_id` 过滤参数（沿用已有 actor 过滤）。

3. **渠道到项目映射**
   - 新增纯函数 `application/channel_scope.py`：`channel_project_id(config, event)`，按 `channel_project_mappings` 的键（如 `feishu:oc_xxx`、`github:owner/repo`、`manual:repository`）解析 `project_id`；无映射返回 None（legacy），不放大既有权限。
   - `Engine.receive` 在校验后、入队前注入映射得到的 `project_id`（仅当请求未显式提供时）；已有显式 `project_id` 且冲突时拒绝。
   - `server.py` `/api/feishu/events` 保留现有群白名单校验；`/api/github/webhook` 与 `/api/github/poll` 保留签名与身份映射；映射只归属项目，不改变原授权结果。飞书长连接发送侧带入映射后的 `project_id`。

4. **前端项目选择与隔离**
   - `web/index.html`：新增项目选择下拉（含“未绑定项目”默认态）；状态刷新时拉取 `/api/projects` 并渲染；选择项目后保存到按 `(actor, source, repository)` 作用域的本地状态，但仅作为 UI 提示，权限以服务端为准。
   - 提交 payload 增加 `project_id`（未绑定则不发送该字段），保留 `thread_key`、`expected_revision`、`choice_id` 透传。
   - `pending`、`draftKey`、`contextKey` 加上 `project_id` 维度：切换项目后旧回执只更新原 `contextKey` 对应的上下文，不覆盖新项目会话；刷新后从服务端取项目绑定与候选状态。
   - 保留转义、确认按钮匹配、异步去重与旧客户端兼容。

5. **测试（全离线替身，不改真实仓库/渠道/模型）**
   - 新增 `tests/test_channel_scope.py`：T27（渠道映射与授权、多候选控制消息不合并）、T29（同 key 换项目/正文冲突、原请求重发幂等）、T30（重启后项目选择与确认恢复）。
   - 扩展 `tests/test_async_intake.py`：回执按 actor/project/thread 过滤、跨项目回执 404。
   - 扩展 `tests/test_dashboard.cjs`：T26（A→B 切换、回执逆序、刷新、网络重发只归原上下文）、项目选择器渲染与 payload 带 `project_id`。
   - 扩展 `tests/test_project_scope.py`：项目 API 列表/新建授权与只读候选。

## 三、这次改的依据

- 改造计划：`.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 4.2、6、8、9 节，阶段 E 与 T26–T30。
- 阶段 A–D 已建立且回归通过的契约：`recovery.py`、`projects.py`、`workspace_binding.py`、双存储迁移、回执与异步收件箱；本阶段只补接线与隔离，不重做后端能力。
- 现状证据（2026-12-17 源码核对）：`bootstrap/application.py` 无 `ProjectService`；`server.py` 无项目端点、回执端点不传 actor/project；`inbox.py` 索引仅 `(source, external_id)`；`config.py` 的 `channel_project_mappings` 无引用；`web/index.html` payload 无 `project_id`。
- 验收基线：全量 `python -B -m unittest discover -s tests` 593 项通过/8 跳过；阶段 E 后须保持不退化，并新增专项用例。

## 四、实际代码落点与验证

### 代码落点

- 新增 `super_agent/application/channel_scope.py`：`channel_project_id`、`apply_channel_project` 纯函数，仅按精确映射键归属项目，legacy/未映射保持不变，显式冲突项目拒绝。
- `super_agent/application/engine.py`：`receive` 统一注入渠道映射（覆盖 manual/feishu/github 三条入口）；`receipt` 增加 `actor`/`project_id` 作用域过滤。
- `super_agent/application/inbox.py`：回执记录保存 `actor`/`project_id`/`thread_key`；`find`/`get` 支持作用域过滤；`_public` 返回归属字段；自定义 engine 两参数 `receipt` 兼容回退。
- `super_agent/bootstrap/application.py`：组装 `self.projects = ProjectService(...)`。
- `super_agent/server.py`：`/api/status` 暴露 `workspace_mode`/`project_selection_enabled`；新增 `GET/POST /api/projects`、`GET /api/recovery/candidates`、`GET /api/recovery/choices/{id}`；`/api/receipts` 透传 actor/project/thread 作用域；本地 dashboard 白名单纳入项目端点。
- `web/index.html`：项目选择器（未绑定默认态、新建、切换）；payload 带 `project_id`；`pending`/`draftKey`/`contextKey` 加项目前缀；回执查询带作用域；切换项目后旧回执不更新新会话；保留异步去重与旧客户端兼容。
- 测试：新增 `tests/test_channel_scope.py`（11 项：T27/T29/T30）；扩展 `tests/test_async_intake.py`（+1 项 HTTP 回执作用域）；扩展 `tests/test_dashboard.cjs`（+2 项 T26/T29 前端隔离与作用域兼容）。

### 验证结果

- `python -B -m unittest tests.test_channel_scope tests.test_async_intake`：16 项通过。
- `python -B -m unittest discover -s tests`：603 项通过，`OK (skipped=8)`（较基线 593 增 10 项，无回归）。
- `node tests/test_dashboard.cjs`：通过（含新增项目隔离用例）。
- `python -B -m compileall -q super_agent tests`：通过。
- 未执行：真实模型、真实渠道、业务库重启、跨节点恢复（属验收项，需授权环境，见 Pending.md）。
