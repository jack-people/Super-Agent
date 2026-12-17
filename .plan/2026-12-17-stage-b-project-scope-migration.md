# 变更记录：阶段 B 范围基础（双存储迁移、项目绑定、受管建仓与路径安全）

日期：2026-12-17

## 一、为什么要改

1. 原系统仅以逻辑 `repository` 和全局 `workspace_root` 作为执行边界，缺少同一 `repository` 下多项目隔离、主体授权边界、线程与草稿归属索引以及旧数据只读盘点能力。
2. 新安装或空白会话在 `isolated` 模式下不应强制要求全局 `workspace_root`。

## 二、怎么改

1. `super_agent/config.py`：
   - 新增 `workspace_mode`（默认 `"isolated"`，支持 `"isolated" | "legacy"`）、`managed_workspace_root`、`registered_projects`、`channel_project_mappings`。
   - `isolated` 模式下放宽 `direct_model` 对全局 `workspace_root` 的必填要求，`legacy` 模式保留必填校验。
2. `super_agent/infrastructure/projects.py`、`sqlite_store.py`、`postgres_store.py`：
   - 新增共享增量迁移 `migrate_projects(db, backend)`，在 SQLite（`user_version=8`）与 PostgreSQL 幂等创建 `projects`、`project_access`、`thread_bindings`、`draft_index`、`recovery_choices`、`execution_bindings` 表，并为 `work_items`、`tasks`、`events`、`memory_entries` 增加可空 `project_id` 与版本/基线列及索引。
   - 新增只读盘点 `inventory_legacy_data(db)` 与幂等迁移 `migrate_legacy_data(db, dry_run=..., project_mappings=...)`；未提供可信映射或基线未知的旧 Thread 标为 `legacy_unresolved`，不自动绑定空白项目或开发仓库。
3. `super_agent/application/projects.py`：
   - 实现 `validate_safe_path` 与 `validate_registered_root`（拒绝 `..`、UNC 路径、盘符逃逸、符号链接、Windows junction/reparse、大小写别名、根目录、凭据目录及嵌套注册）。
   - 实现 `ProjectService`：受管空白项目创建（`managed_root/projects/<id>/base`，进程级 Git 身份空树提交，无 README、无远端、并发幂等恢复，失败标 `blocked`）、注册校验、按主体查询及 `bind_thread`（禁止跨项目重绑）。
4. `super_agent/domain/events.py`、`super_agent/application/work_items.py`、`super_agent/infrastructure/work_items.py`、`super_agent/application/router.py`：
   - 支持 `project_id`、`target_task_id`、`choice_id`、`expected_revision` 校验与透传。
   - 在 `_find_thread`、`_authorized_project`、`_admit`、`receipt` 与 `work_items.candidates`/`manage` 中强制按主体与 `project_id` 隔离，阻止跨用户和跨项目访问、合并或重绑。
5. `tests/test_project_scope.py`、`tests/test_project_migration.py`：
   - 新增 T07–T11、T25 测试用例。

## 三、这次改的依据

- 改造计划：`.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 4、8、9 节（阶段 B）。
- 验证：`test_project_scope.py`（4 项）、`test_project_migration.py`（2 项）、`test_recovery_routing.py`（6 项）、`test_watchdog_semantic_nudge.py` 全部通过。
