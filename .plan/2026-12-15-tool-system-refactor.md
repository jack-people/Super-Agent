# 变更记录：直连执行器工具注册中心与权限拆分（Batch 01～05）

日期：2026-12-15

## 一、为什么要改

原直连执行器把 `list_files`、`read_file`、`write_file`、`run_command` 四个工具的定义、权限判断和分发集中在 `runtime/direct_model_executor.py`，新增工具需要反复修改 Agent Loop。`workspace.write` 同时绑定写文件与任意命令，无法单独授权。写文件只能整文件覆盖，缺少文本搜索、局部编辑和差异查看。

## 二、怎么改

- 新增 `super_agent/tools/` 包（仅用 Python 标准库）：`result.py` 统一结果与错误码；`context.py` 提供任务级上下文；`base.py` 定义工具接口与参数校验；`permissions.py` 复用 Mandate 做工具可见性与执行时复核；`registry.py` 管理任务级注册与 Schema 生成；`dispatcher.py` 按序校验、复核权限、处理取消与超时、限制输出并记录元数据日志。
- 内置工具：迁移 `list_files`、`read_file`、`write_file`、`run_command`；新增 `search_text`，增强 `read_file`（分页、行号、全文件 `sha256`、截断标记与续读位置），新增 `edit_file`（要求 `read_file` 返回的全文件哈希，唯一精确匹配，保留换行与权限，原子替换，失败清理临时文件）和 `get_diff`（基于上传基线计算新增/修改/删除与统一差异，不依赖 `.git`，二进制文件单独标记）。
- 权限拆分：`KNOWN_PERMISSIONS` 新增 `workspace.delete`、`commands.run`、`mcp.access`、`network.access`；默认上限保持 `workspace.read`、`workspace.write`、`checks.run`。只读工具需要 `workspace.read`，`write_file` 需要 `workspace.write`，`edit_file` 需要 `workspace.read` + `workspace.write`，`run_command` 需要 `commands.run` + `workspace.write`。
- `runtime/direct_model_executor.py` 每次任务新建 Registry 与 Context，按权限生成工具清单与系统提示词，保留沙箱生命周期、变更回收、Mandate 回滚、预算、心跳与报告；`runtime/model_worker.py` 统一按结果 `ok` 与错误字段判定失败；`runtime/worker_budget.py` 修复多 Worker 并发首次创建共享账本时的只读数据库竞争。
- 文档与样例：`config/README.md` 说明权限拆分与旧配置迁移，`config/executors/direct-model.json` 显式声明四个权限，`README.md` 与 `docs/architecture/CURRENT_ARCHITECTURE.md` 更新说明；补充 `docs/指导思想.md`、`docs/phase5-acceptance.md`、`docs/archive/PLAN-v0.3.md` 与 `CHANGELOG.md`。

## 三、这次改的依据

- 需求来源：工具系统重构实施计划第 4～6 节与第 10 节首轮验收要求。
- 新增测试：`tests/test_tool_registry.py`、`test_tool_permissions.py`、`test_tool_filesystem.py`、`test_tool_editor.py`、`test_tool_search.py`、`test_tool_diff.py`、`test_tool_command.py` 与 `tests/tool_test_support.py`，覆盖正常注册与重复注册、越权调用与权限过期、分页与路径越界、匹配冲突与版本冲突、搜索过滤与分页、差异摘要与二进制、命令超时与截断。
- 更新 `tests/test_direct_model_executor.py`：模拟沙箱按沙箱隔离目录，显式授权命令，适配新工具清单与错误格式，新增搜索→读取→冲突编辑→成功编辑→差异→过期哈希的端到端流程，覆盖旧配置迁移和三个并发 Worker 的隔离。
- 未新增第三方运行依赖。真实付费模型与真实 OpenSandbox 端到端验收仍未执行。
