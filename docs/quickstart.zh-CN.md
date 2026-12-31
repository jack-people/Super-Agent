# Super-Agent 使用指南

[English README](../README.md)

**Super-Agent 是一个可自托管的多 Agent 研发协作平台，长期目标是让人与 Agent 组成对共同结果负责的智能组织。**

你在网页或飞书里提出需求，明确目标和验收标准。Agent 在授权范围内分工设计、开发和评审。你可以随时回到原话题补充要求，核对代码差异、测试证据和交付文件，再决定验收或要求修改。

今天，你可以交办“修复网页预览白屏，并从控制台验证”。我们希望未来你能直接交办“持续提高首次预览成功率”。为此，系统还需要跨任务安排优先级、在合并版本上联合验收，并在发布后跟踪实际效果。详见[智能组织产品差距评估](智能组织产品差距评估.md)。

[快速开始](#快速开始) · [从消息到交付](#从消息到交付) · [启动已配置的服务](#启动已配置的服务) · [真实执行](#真实执行) · [上下文与记忆](#上下文与记忆) · [交付与恢复](#交付与恢复) · [部署与运维](#部署与运维)

## 工作台演示

[观看操作录屏（MP4）](media/workbench.mp4) · [新对话](media/workspace.png) · [代码变更](media/diff.png) · [功能管理](media/advanced.png)

[![切换项目、核对交付文件和修改配置的操作预览](media/tour.gif)](media/workbench.mp4)

从侧栏选择项目，用 `Alt N` 开始对话，用 `Ctrl K` 或 `⌘ K` 查找历史任务。待验收时可以逐文件核对变更、预览页面、查看测试记录，再决定验收或要求修改。点击右上角的脉冲图标查看运行概览。

遇到分析受阻或任务失败，点击消息旁的 **查看错误原因**。

- 跨对话排查时，打开侧栏的 **日志中心**，勾选 **仅看异常**，按时间、项目、任务 ID 或异常类型筛选。在 **模型调用** 中，可以查看模型服务商返回的错误，也能识别发送前就被拦截的请求。
- 点击模型或工具记录旁的 **本次调用**，查看每次尝试的脱敏输入和响应，包括模型输出、工具参数和返回结果。点击 **查看关联请求**，对照路由决策和相关调用。
- 在聊天页右上角点击 **交互记录**，查看当前任务或整个话题的时间线。

在侧栏将鼠标移到项目上，点击 **… → 删除项目**，核对名称后确认。控制台绑定的手动渠道账号必须是该项目的所有者。删除前，请先处理完所有待办消息、后台作业和排队、运行或暂停中的任务。

删除后，所有用户都将看不到该项目。原目录、历史记录和交付物会保留。重新打开同一目录会创建新项目。

以下 29 张截图和录屏来自隔离运行的本地 Web 服务。项目、任务、模型条目、目录选择和沙箱测试记录使用演示数据。代码差异来自临时 Git 仓库，配置更改只写入演示实例。

<details>
<summary>工作台与项目 · 10</summary>

| 新对话 | 浅色外观 |
| --- | --- |
| [![新对话](media/workspace.png)](media/workspace.png) | [![浅色外观](media/light.png)](media/light.png) |

| 项目菜单 | 打开本地工作区 |
| --- | --- |
| [![项目菜单](media/project-menu.png)](media/project-menu.png) | [![打开本地工作区](media/project.png)](media/project.png) |

| 项目选项 | 确认删除项目 |
| --- | --- |
| [![项目选项](media/project-options.png)](media/project-options.png) | [![确认删除项目](media/delete-project.png)](media/delete-project.png) |

| 执行中 | 待处理 |
| --- | --- |
| [![执行中](media/running.png)](media/running.png) | [![待处理](media/waiting.png)](media/waiting.png) |

| 待验收任务 | 进度查询 |
| --- | --- |
| [![待验收任务](media/conversation.png)](media/conversation.png) | [![进度查询](media/answer.png)](media/answer.png) |

</details>

<details>
<summary>交付与追踪 · 7</summary>

| 交付文件 | 代码变更 |
| --- | --- |
| [![交付文件](media/files.png)](media/files.png) | [![代码变更](media/diff.png)](media/diff.png) |

| 隔离预览 | 测试记录 |
| --- | --- |
| [![隔离预览](media/preview.png)](media/preview.png) | [![测试记录](media/checks.png)](media/checks.png) |

| 本轮交互 | 整个话题 |
| --- | --- |
| [![本轮交互](media/timeline.png)](media/timeline.png) | [![整个话题](media/thread.png)](media/thread.png) |


**日志中心与路由追踪**

[![从分析受阻消息查看模型错误和路由决策](media/routing.png)](media/routing.png)

</details>

<details>
<summary>系统设置 · 6</summary>

| 常规 | 外观 |
| --- | --- |
| [![常规](media/general.png)](media/general.png) | [![外观](media/appearance.png)](media/appearance.png) |

| Token 与用量 | 模型管理 |
| --- | --- |
| [![Token 与用量](media/tokens.png)](media/tokens.png) | [![模型管理](media/models.png)](media/models.png) |

| 添加模型 | 运行概览 |
| --- | --- |
| [![添加模型](media/provider.png)](media/provider.png) | [![运行概览](media/activity.png)](media/activity.png) |

</details>

<details>
<summary>功能管理 · 4</summary>

| 身份与权限 | 配置目录 |
| --- | --- |
| [![身份与权限](media/access.png)](media/access.png) | [![配置目录](media/advanced.png)](media/advanced.png) |

| 限流设置 | 保存前核对 |
| --- | --- |
| [![限流设置](media/limits.png)](media/limits.png) | [![保存前核对](media/changes.png)](media/changes.png) |

</details>

<details>
<summary>手机布局 · 2</summary>

| 新对话 | 功能管理 |
| --- | --- |
| [![新对话](media/mobile.png)](media/mobile.png) | [![功能管理](media/mobile-settings.png)](media/mobile-settings.png) |

</details>

### 管理启动配置

在左下角进入 **系统设置 → 功能管理**。可按中文名或配置键搜索全部 196 个 `Config` 字段，筛选 13 个分类，恢复默认值或撤销单项修改。保存前会列出新旧值和生效范围。

1. 普通用户通过原有控制台授权并直连本机后，即可编辑配置，无需额外令牌。开启 `local_dashboard_access` 时，能直连此控制台的本机用户都能修改权限、执行命令和网络策略等启动设置。
2. 使用本机 `127.0.0.1` 监听和 `config.local.json` 或其他 `*.local.json` 配置启动。示例模板受保护，无指定文件时首次保存会创建 `config.local.json`。
3. **17 项支持即时生效**，包括本进程的 HTTP 限流、收件箱容量、部分告警阈值和模型熔断。其余 179 项可在线编辑，重启对应服务后读取。多进程部署须分别重启其他实例。命令行参数、已保存执行模式和模型、Token 专用设置可能覆盖启动值。
4. 页面仅处理启动配置。数据库连接串、启动参数和环境密钥仍由部署环境管理。命令、外部服务地址、MCP 服务和注册项目仅支持整项替换，原值不会回显。文件版本冲突时请重新加载并核对。外观与显示偏好仅保留在当前页面。

## 快速开始

准备 Python 3.10 或更高版本。在包含 `super_agent/` 的目录中，建议使用虚拟环境运行以下命令。

```sh
python -m pip install .
python -m super_agent --config config/default.example.json --database-url= --state-dir log/demo --port 0
```

打开终端打印的 **Dashboard** 登录链接，保管好链接中的凭据。使用默认身份 `local-user`，在同一话题里依次发送两条消息。

> 排查停用账号仍能登录的问题，先只分析，列出要检查的文件。

> 另外，请重点检查停用前创建的会话。

观察消息回执和任务状态，再刷新页面回到原话题。**模拟模式**无需模型密钥，不会读取目标仓库、修改代码或运行测试。示例用 `--database-url=` 忽略环境中的 PostgreSQL 地址，单独使用 `log/demo` 下的 SQLite 和系统分配的端口。按 `Ctrl+C` 停止演示。

## 启动已配置的服务

已经有 `config.local.json` 时，按部署方式选一条命令。单机使用 `all`，由同一实例启动控制台、协调器、Worker 和已配置的后台作业。已在运行的实例无需重复启动。

| 运行方式 | 在项目根目录执行 |
| --- | --- |
| Windows，使用已配置的 PostgreSQL | `.\run.ps1 -Config config.local.json -Role all` |
| Windows，使用本地 SQLite | `.\run.ps1 -Database sqlite -Config config.local.json -Role all` |
| 直接使用 Python，依赖已就绪 | `python -m super_agent --config config.local.json --role all` |

Windows 启动器读取 `.env.local` 和 `.env`，默认使用 PostgreSQL，并检查所需的本机依赖。Python 入口直接读取进程环境，未设置 `SUPER_AGENT_DATABASE_URL` 时使用 SQLite。**切换数据库连接不会自动搬迁数据。**

默认网页地址为 `http://127.0.0.1:8765/`。首次登录使用终端给出的链接。通过 `/health/ready` 检查就绪状态，在控制台或已授权的 `/api/status` 核对 `mode`、`database_backend` 和 `runtime_role`。

**如何读启动横幅**　单机与独立 Worker 的 `mode=` 表示启动时选定的执行器。例如 `DIRECT MODEL (OpenSandbox tools, network=deny_all) | mode=direct_model` 表示宿主调用模型，工具在 OpenSandbox 中执行。单机优先沿用状态目录中有效的模式选择，运行中切换后请查看当前状态。独立 Worker 使用自身配置。仅运行控制面时，`configured_mode=` 表示配置值，`Workers: 0` 表示本进程不启动 Worker。

**沙箱网络**　`allow_llm_only` 在当前 SDK 适配器中生成默认允许、出口规则为空的策略。两种沙箱模式都会在横幅中提示这一点。需要限制出口时，请先核实部署环境的实际网络控制。

[安装与可选依赖](installation.md) · [配置模板](../config/README.md)

## 从消息到交付

以修复预览白屏为例。使用单机 `direct_model` 时，在网页新建任务，选择[先确认方案再开发](agent-workflows.md#先试用一条流程)，然后发出需求。

> 多文件网页在本地打开正常，控制台预览却是白屏。请先复现并说明原因。保留现有隔离策略，修复后从控制台验证样式加载和按钮交互。

架构师提交方案后，任务暂停，等你确认或退回。确认后，开发工程师按授权修改，代码评审员只读检查，随后进入交付验收。你可以展开步骤查看交接记录，也可以为角色配置[技能和插件](extensions.md)。

同一任务中的角色按步骤交接。多个独立任务可以由不同的 [Worker](worker-scaling.md) 在各自的 Git 工作区并行处理。验收通过只确认本轮交付，合并和部署仍需另行安排。

| 你在做什么 | 系统如何处理 |
| --- | --- |
| 发送消息 | 网页提交后，数据库保存消息和回执。收到 `202` 表示已受理，随后由 Router 检查意图并安排工作。相同幂等键重试可取回原回执。 |
| 补充要求 | 同一话题的消息按顺序路由，不同话题可以并行。Worker 按任务授权执行，补充要求不会自动扩大权限。 |
| 离开页面再回来 | 实时事件流（SSE）按游标续传。旧游标不可用时重新加载快照。通过时间线查看已授权的模型调用、工具操作和结果记录。 |
| 审阅改动 | 查看差异和验证证据，下载 ZIP，或在原话题要求修改。符合条件的历史版本可以恢复到新目录。 |

## 真实执行

从[配置模板](../config/README.md)选择一个执行器，将需要的字段合并到 `config.local.json`。设置 `repository`、`allowed_actors` 和指向受信任 Git 仓库的绝对路径 `workspace_root`。通过环境变量提供密钥，先核对[工具权限](../config/README.md)、模型价格和预算，再[启动服务](#启动已配置的服务)。

| 执行器 | 适用场景 |
| --- | --- |
| [direct_model](../config/executors/direct-model.json) | 宿主机调用支持工具的模型，OpenSandbox 在沙箱内读写文件、搜索代码和运行检查。 |
| [opensandbox](../config/executors/opensandbox.json) | 在容器内运行指定的编码命令，需要准备镜像和命令。 |
| [agy_cli](../config/executors/agy.json) | 调用本机安装的 Antigravity CLI。 |
| `local_process` | 在宿主机直接运行受信任的命令，无容器隔离。 |

**共享控制台**使用固定身份。允许多个用户时，将 `dashboard_actor` 设置为已获项目授权的普通用户，并用 `dashboard_source` 指定渠道，例如 `manual`。身份或渠道不匹配时，时间线、事件流和交付可能返回 `404`。正文查看和时间线导出分别授权，默认关闭。仅在可信单用户设备上启用 `local_dashboard_access`，同机进程也能操作任务。请勿转发控制台端口。[访问规则](internal-http-routes.md)

## 上下文与记忆

- **当前任务**保留目标、约束、已完成项和下一步。[即时上下文管理](即时上下文.md)先去重，输入仍达到有效预算的 80% 时，Worker 会选择保留原文、摘要或归档。该功能默认关闭，可在 `direct_model` 中设置 `"context_management_enabled": true`。
- **长期记忆**从[统一交互日志](journal-memory.md)提取有来源的证据。已注入的记忆和模型复述不能充当新证据。后台提取默认关闭，开启后默认试运行，独立记录进度，仍可能产生模型费用。正式发布和自动批准需单独配置。
- **模型分工**在“设置 → 模型管理”中配置需求规划、任务执行和质量验收。展开“辅助模型”可调整对话、记忆与监控。在“专家设置”中可为 11 个环节按需添加单独的模型规则。[角色与继承规则](model-roles.md)

## 交付与恢复

| 目标 | 操作 |
| --- | --- |
| 取出当前版本 | 下载 ZIP，或打开版本目录。导出只包含允许交付的文件。 |
| 保留本地编辑，再取一份历史版本 | 选择可核验的完整版本，点击“恢复到新目录”。不支持完整恢复的旧快照仍可按原能力下载或导出。 |
| 控制长期磁盘占用 | 按项目配置 `delivery_storage`，为归档和导出副本分别设置配额。新完整快照在项目内去重。工作树达到保留条件后还须通过所有权、完整性和本地修改检查才能回收。 |

[归档与历史恢复](delivery-storage.md) · [工作树安全回收](worktree-lifecycle.md)

## 部署与运维

单机可直接使用数据库保存待处理消息和任务，无需额外部署 Redis 或独立消息队列。需要拆分进程时，先准备 PostgreSQL。保留网页和飞书可用 `control-plane`，无网页的协调进程使用 `coordinator`，再按需独立部署 `api`、`worker` 和 `consumer`。对外 API v1 默认关闭，使用独立端口、客户端凭据和项目授权。

| 要做的事 | 从这里开始 |
| --- | --- |
| 接入消息与服务 | [飞书](../config/integrations/feishu.json) · [GitHub](../config/integrations/github.json) · [FastAPI v1](api-v1.md) · [话题顺序与队列](queue-routing.md) |
| 扩容与接管 | [服务角色](service-roles.md) · [多 Worker](worker-scaling.md) · [后台消费者](background-consumers.md) · [跨节点部署](cross-node-deployment.md) |
| 管理数据与成本 | [数据库结构](database-schema.md) · [主备切换](postgresql-ha.md) · [预算账本](postgresql-budget.md) · [历史账本迁移](budget-migration.md) |
| 监控与压测 | [健康检查、告警与限流](service-operations.md) · [容量评估](capacity-drill.md) · [混合业务负载](mixed-capacity.md) |
| 参与开发 | [架构](architecture/CURRENT_ARCHITECTURE.md) · [任务路由](router-work-items.md) · [Worker 工具与 MCP](worker-navigation.md) · [参与贡献](../CONTRIBUTING.md) · [推送保护](push-security.md) |

## 验证

```sh
python -m pip install ".[dev]"
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

PostgreSQL 测试使用独立的测试库，库名以 `_test` 结尾。前端测试需要 Node.js。

[已知限制](../Pending.md) · [更新记录](../CHANGELOG.md) · [MIT 许可证](../LICENSE)
