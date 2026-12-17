# 变更记录：阶段 F 发布验收（全回归、恢复演练、升级说明、双仓审查与 CI）

日期：2026-12-17

> 状态：已实施，本机全量回归与隔离 PostgreSQL 演练通过；双仓已推送。依据 `.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 8 节阶段 F 与第 9/10 节验收清单。

## 一、为什么要改

1. 阶段 A–E 已完成工作区隔离与上下文恢复的实现与单阶段回归，但缺少面向发布的整体验收：需要全量回归、关键恢复用例复跑、隔离 PostgreSQL 迁移证据、升级/回滚说明与双仓发布审查。
2. 总体计划第 10 节要求交付发布清单，明确数据结构差异、升级预览、项目注册示例、权限矩阵、备份恢复与回滚步骤，并如实说明单用户边界与未执行项。
3. 阶段 F 演练在同一份隔离 PostgreSQL 测试库上复跑仓库契约，用于发现仅在 PostgreSQL 后端暴露的回归。

## 二、怎么改

1. **测试契约修复（演练中发现）**：`tests/test_repository_contract.py` 的 `test_work_item_survives_multiple_threads_and_restarts` 直接调用 `migrate_work_items(db)`，使用默认 `backend="sqlite"`；在 `PostgreSQLRepositoryContractTests` 下执行时会向 PostgreSQL 发出 `PRAGMA table_info`，抛 `psycopg.errors.SyntaxError`。生产路径 `PostgresStore._migrate()` 已显式传入 `"postgres"`，故仅测试夹具受影响。改为按 `self.store1.backend` 归一化后传入正确的后端 token，SQLite 契约行为不变。
2. **发布验收文档**：新增 `docs/workspace-isolation-release.md`，集中给出阶段 A–F 范围、数据结构差异、升级预览（含迁移顺序与 dry-run）、项目注册与渠道映射示例、权限矩阵、备份/恢复/回滚步骤、三条用户路径演示、验证证据索引、单用户边界与未执行项。该文档属公开发布内容，同步到公共仓；内部本机细节留在私有仓 Pending.md。
3. **Pending.md**：记录阶段 F 结论、上述测试修复、验证证据与仍未完成的真实验收/CI 项。
4. 不修改业务运行时代码，不切换本机真实配置，不操作业务库与真实渠道。

## 三、这次改的依据

- 需求来源：`.plan/2026-12-17-workspace-isolation-context-recovery.md` 第 8 节阶段 F 退出条件“发布清单完整，无未解释失败或绕过检查”，第 9 节 T01/T03/T19/T22/T30 与隔离 PostgreSQL 实跑要求，第 10 节交付检查。
- 缺陷证据：隔离 PostgreSQL 15（`super_agent_test`，合成口令、一次性容器 55433 端口）运行 `python -B -m unittest tests.test_repository_contract` 得 38 项、1 项错误：`migrate_work_items(db)` 在 PostgreSQL 上执行 `PRAGMA table_info(work_items)` → `psycopg.errors.SyntaxError`。
- 验证计划：全量 `python -B -m unittest discover -s tests`、`node tests/test_dashboard.cjs`、`compileall`；隔离 PostgreSQL 契约复跑与幂等迁移复跑；两仓密钥预检与推送。

## 四、验证结果

- 全量 `python -B -m unittest discover -s tests`：**606 项通过、8 跳过**（阶段 E 基线 603 通过，本阶段新增 3 项：契约测试 mixin 的 `test_project_inventory_and_legacy_migration_are_backend_portable` 在 SQLite 与 PostgreSQL 各 1 项，其余修复不减项）。
- 前端 `node tests/test_dashboard.cjs`：通过（含项目隔离用例）；`python -B -m compileall -q super_agent tests`：通过。
- 关键恢复用例定向复跑（T01–T04、T19、T21/T22、T25 等，`test_recovery_routing`/`test_resume_safety`/`test_workspace_binding`/`test_project_migration`）：26 项通过。
- 隔离 PostgreSQL 15 演练（一次性容器、合成凭据、独立库 `super_agent_test`、用完即删）：仓库契约 **40 项通过**（修复前 38 项中 1 项错误，定位为本记录第二节两处缺陷）；双重幂等迁移、旧数据盘点 dry-run、重复应用幂等均通过，六张新表存在。
- 公共 CI（阶段 F 代码提交 `e719217`，运行 50043104611）：**全部作业成功**——`checks`、`docker`、`tests (ubuntu-latest, 3.10/3.12)`、`tests (windows-latest, 3.10/3.12)` 均 success；`frontend` 按路径过滤跳过（前端测试已含在全量回归中）。过程：首次运行 50041644822（提交 `a203be1`）的 `checks` 因发布文档链接到公共仓未发布的 `docs/implementation/S03-...` 失败；改为公共 `installation.md` 链接 + 纯文本引用后运行 50042256952（提交 `bfdefef`）`checks` success 但测试矩阵按路径跳过；追加触碰 `tests/test_repository_contract.py`（增强 drafts_total 断言）的 `e719217` 触发完整矩阵并全绿。阶段 E 提交 `727fdfe`（50037127242）与 `bdba97a`（50037573559）亦 confirmed success。私有 CI 匿名不可查。
- 未执行（如实标注）：真实付费模型、真实飞书/GitHub 渠道回执、业务库重启回填、跨节点/多 Worker 接管；以上均不计达标，记入 Pending.md 与发布文档第 10 节。
- 双仓提交：代码/文档私有 `ededc2f`、公共 `a203be1`；链接修复为后续提交（推送后补号）。

## 五、产出文件

- `docs/workspace-isolation-release.md`：发布验收清单与升级/回滚说明（公共仓）。
- `tests/test_repository_contract.py`：修复后端 token 并新增可移植回归用例。
- `super_agent/infrastructure/projects.py`：修复 `LIKE` 字面 `%` 在 PostgreSQL 的占位符解析。
- `Pending.md`：阶段 F 结论与未执行项记录。
