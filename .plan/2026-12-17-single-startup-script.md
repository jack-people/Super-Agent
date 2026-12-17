# 变更记录：统一 Windows 启动脚本并默认使用 PostgreSQL

日期：2026-12-17

## 一、为什么要改

用户要求启动脚本只保留一个、默认使用 PostgreSQL，数据库密码放在环境变量或环境文件中，不再每次交互输入。此前 `run.ps1` 与 `run-postgres.ps1` 两个入口并存，`run.ps1` 默认走 `auto`（未设置连接时回退 SQLite），PostgreSQL 密码通过 `Read-Host` 读取；用户使用 `.\run-postgres.ps1` 时还遇到旧进程占用端口、页面显示旧版的问题。

## 二、怎么改

- 删除兼容入口 `run-postgres.ps1`，只保留 `run.ps1`。
- `run.ps1` 的 `-Database` 改为 `postgres`（默认）与 `sqlite` 两个取值；`sqlite` 仍会清空本次运行的数据库连接。
- 新增 `.env.local`、`.env` 读取：仅补充当前进程尚未设置的变量，不覆盖调用环境。PostgreSQL 密码优先取环境中的 `PGPASSWORD`，也接受包含密码的 `SUPER_AGENT_DATABASE_URL`；缺失时在启动前直接报错，不再交互询问。
- 就绪检查改为 `psql -d <SUPER_AGENT_DATABASE_URL>`，不再硬编码 `127.0.0.1:8001/super_agent`；错误信息只输出脱敏后的 host:port/数据库路径。
- 更新 `.env.example`、`docs/installation.md`、`docs/使用参考.md`、S03 启动手册和 `tests/test_project_layout.py`：断言旧脚本已移除、默认值为 `postgres`、脚本不含 `Read-Host` 且读取 `PGPASSWORD` 与 `.env.local`。

## 三、这次改的依据

用户 2026-12-17 明确要求：“启动脚本只留一个，默认 postgres，密码放在 env 里面”。验证：

- `run.ps1` PowerShell 语法解析通过。
- 无 `PGPASSWORD` 且无 `.env.local` 时运行 `.\run.ps1`，在连接数据库前报错 `PostgreSQL password is missing...`。
- 临时写入仅含测试占位密码的 `.env.local` 后运行 `.\run.ps1`，确认脚本读取该文件并进入 `psql` 就绪检查（因占位密码认证失败而退出，未泄露密码），随后删除临时文件。
- `python -m unittest tests.test_project_layout` 2 项通过。
