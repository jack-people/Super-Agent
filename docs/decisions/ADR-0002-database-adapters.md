# ADR-0002：SQLite 与 PostgreSQL 双适配器，单一活动数据库

- 状态：Accepted
- 日期：2026-11-25

## 决策

保留 SQLite 作为轻量开发和测试 Adapter；新增 PostgreSQL 19 Adapter。单次运行只选择一个数据库，通过 `SUPER_AGENT_DATABASE_URL` 切换。禁止 SQLite/PostgreSQL 双写。

## 后果

- 旧 SQLite 测试不依赖外部数据库。
- 本机可使用 PostgreSQL 持久化长期数据。
- PostgreSQL Driver 为可选依赖；实际 Windows 连接需要本机验收。
- SQLite → PostgreSQL 复制工具只做追加复制，不删除源数据。
