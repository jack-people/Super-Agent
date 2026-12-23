# 变更记录：新建项目支持选择本地目录

日期：2026-12-23

## 一、为什么要改

用户反馈：网页端「新建空白项目」只能由服务端在受管根下创建空仓库，不能从本地选目录，也不清楚默认放在哪里。排查结果：

- 前端 `web/index.html` 的「新建空白项目」固定提交 `repository: 'managed/' + 仓库名`，`POST /api/projects` 只接受逻辑仓库名，在 `managed_workspace_root`（未配置时为 `state_dir/managed_workspaces`，即 `log/managed_workspaces`）下初始化空 Git 仓库，不接收本地路径。
- 服务层已有 `ProjectService.register_project` 与 `validate_registered_root`（本地目录注册能力），但没有任何 HTTP 端点或界面入口暴露它。
- 另外发现 `POST /api/projects` 建出的受管项目 `repository` 为 `managed/<repo>`，而项目列表查询按 `config.repository` 过滤，新建的受管项目会从下拉列表里消失。

需求：新建项目时支持选择本地目录，直接绑定已有的本地 Git 仓库。

## 二、怎么改

后端：

- `super_agent/application/projects.py`
  - 新增 `browse_local_directories(raw_path)`：只读列出指定绝对路径下的直接子目录，默认用户主目录；跳过隐藏项、符号链接/联接点，最多返回 500 项，拒绝 UNC 与相对路径；返回 `path/parent/roots/dirs/truncated`，供目录选择器使用。
  - 新增 `_verify_local_project_repo(repo_dir)`：要求本地目录是以自身为根的 Git 仓库且存在 `HEAD` 提交（任务基线 `base_commit` 依赖它），否则返回明确的中文错误。
  - 新增 `ProjectService.register_local_project(...)`：校验绝对路径与 Git 仓库后生成项目 ID，复用 `register_project` 完成路径安全校验（禁止平台/状态/受管目录、禁止符号链接、禁止嵌套）与授权写入；显示名缺省取目录名。
  - `register_project` 增加重复目录检查，重复注册同一目录时提示「该本地目录已注册为项目」。
- `super_agent/server.py`
  - `GET /api/fs/dirs?path=...`：目录浏览端点，受本机仪表盘白名单与会话/Token 鉴权保护，只返回目录名，不返回文件内容。
  - `POST /api/projects/register`：注册本地目录项目，校验可信 actor、`workspace_mode=isolated` 与逻辑仓库名，返回 `id/repository/display_name/kind/status/binding_version`。

前端（`web/index.html`）：

- 项目栏新增「从本地目录新建」按钮与目录选择对话框：可输入/粘贴绝对路径或逐级浏览子目录，显示盘符/根目录快捷入口与「上一级目录」，可填写显示名称，提交后自动刷新并切换到新项目。
- 修正「新建空白项目」提交的 `repository` 为 `status.repository`，与项目列表过滤条件一致，新建的受管项目能正常出现在下拉列表中。
- 目录浏览与注册请求沿用 `projectQuery()` 的 actor/source/repository 范围参数。

测试：

- 新增 `tests/test_local_project_registration.py`：覆盖本地 Git 项目注册与列表、默认显示名、非 Git 目录/仓库子目录/缺失路径/相对路径/重复目录/受管目录拒绝、目录浏览过滤与鉴权。
- `tests/test_dashboard.cjs` 增加第 13 组用例：打开本地目录对话框、进入子目录、提交注册并断言请求载荷与项目切换。

## 三、这次改的依据

- 用户需求：新建项目时支持从本地目录选择。
- 设计约束：`docs/workspace-isolation-release.md` 已定义 `registered_projects` 与 `register_project` 语义；`resolve_task_binding` 与路由层要求项目根为 Git 仓库并读取 `HEAD` 作为基线，因此注册时前置校验 Git 仓库根与提交。
- 验证：`tests/test_local_project_registration.py` 7 项通过；`node tests/test_dashboard.cjs` 通过；关联的 `test_channel_scope`、`test_project_scope`、`test_project_migration`、`test_workspace_binding`、`test_authorization_chain`、`test_r3_integrity`、`test_p2_http_flow` 均通过；全量回归运行至 423 项通过、0 失败时被后台任务中断（未出现失败用例）。
