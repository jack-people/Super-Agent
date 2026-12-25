# 迁移已有的 Worker 预算账本

适用于业务主库已经使用 PostgreSQL、执行费用仍由 SQLite 保存的部署。主库迁移和预算迁移独立进行。操作工具为 [migrate_worker_budget.py](../scripts/migrate_worker_budget.py)，计费口径见[预算说明](postgresql-budget.md)。以下命令在项目根目录运行，使用安装了 PostgreSQL 依赖的运行环境。

## 1. 定位与演练

通过受保护的进程环境传递 `SUPER_AGENT_DATABASE_URL` 及数据库凭据。工具不读取启动器的环境文件。核实数据库名、角色、配置、计费时区和所有节点的旧路径。跨节点模式从配置读取共享目录，单机使用状态目录。只认该目录的 `worker-budget.sqlite`。存在多份来源时先独立核实归属和重叠范围，不要合并导入。配置发布需有单独备份。

```powershell
$tool = 'scripts/migrate_worker_budget.py'
$local = @('--config','config.local.json','--state-dir','log','--timezone','Asia/Shanghai')
python $tool preflight @local
```

检查退出码和 JSON 的 `ok`。任一命令失败都要停下。确认来源完整、历史任务都属于目标主库、执行及后台作业已空闲、旧引用能逐个解释。工具不会根据检查点里的路径打开文件。已有执行检查点必须有对应任务的历史费用。仅当失败任务没有检查点、已完成步骤为空且有可核验的辅助历史时，才接受零执行费用的旧任务状态。

先用独立恢复副本演练以下全过程。副本的旧引用必须与其隔离路径一致，不能修改线上历史会话。测试环境可将 `SUPER_AGENT_TEST_BUDGET_MIGRATION_DSN` 指向全新、专用、名称以 `_test` 结尾的空库。运行 `python -m unittest tests.test_budget_migration`。不设置该变量时只运行无需数据库的用例。

## 2. 停写和备份

暂停入口，排空已发请求，停止 Web、协调器、独立 Worker、评估和后台模型，核实进程和租约。迁移命令会检查本地宿主锁和主库工作状态，独立节点仍须逐一确认停写。记录未决预留。为本次操作新建受限备份目录，备份业务主库、配置、额度设置、快照和渠道状态。将主库实际恢复到隔离实例，核对表和记录数。单独创建预算在线备份，保留同目录清单，确认可以恢复。不可直接复制活动 SQLite 文件。

```powershell
$source = 'log/worker-budget.sqlite'  # 跨节点时改为实际共享账本
$snapshot = 'backups/maintenance/worker-budget.sqlite'
python scripts/backup/backup_sqlite.py --source $source --destination $snapshot
$id = [guid]::NewGuid().ToString()
$frozen = $local + @('--ledger-id',$id,'--snapshot',$snapshot,'--writers-stopped','--backups-verified')
```

记录本次 UUID、主库备份编号、版本、时间和脱敏报告。两个确认参数只能在完成停写和恢复验证后使用。后续重试必须使用原 UUID 和原备份。不要公开原始备份、路径清单和配置。

## 3. 分批导入和独立核账

```powershell
python $tool import @frozen
python $tool import @frozen
python $tool verify @frozen
```

首次导入按项目现有逻辑升级业务表。每批默认 500 行，可用 `--batch-size` 调整。相同快照的二次导入应显示 `inserted=0`。工具在内存中比对完整快照，较大账本须在演练时评估内存和维护窗口。已完成的批次不重复写入。其他活动账本、同键不同内容、孤立明细、冲突的尝试标识或来源变化都会阻断切换。

- 按来源引用摘要、快照摘要、原费用主键或辅助流水的冻结行号保留来源。保留已知尝试 ID。相同内容的不同辅助行不会合并。原始单价、日期、Token 拆分和来源未知时保留空值。
- 旧待确认费用使用 `unknown`，预留 Token 和纳美元继续占额。不会自动退款或重发。辅助用量不扣执行额度。
- 逐行核对后按任务、计费日、提供方、角色和类别比对。检查 `verified_rows`、`groups`、`content_digest` 和 `totals`，其中 `tokens` 是执行与辅助的已知总量，`reserved_tokens` 另列。验证还会比较新旧仪表盘的总量、拆分和未确认笔数，并执行不留记录的写入探针。
- 若切换前旧写入方改变了来源，先重新停写。仅对尚未发布且旧文件未设写保护的暂存批次执行 `python $tool abort @frozen`。保留原批次，重做预检和备份，选择新 UUID。

## 4. 激活与观察

```powershell
python $tool activate @frozen --publish-config
python $tool verify @frozen
python $tool status --ledger-id $id
```

激活会重复核账。数据库在同一事务发布活动账本、旧路径摘要和逐任务历史凭证。提交前先为旧 SQLite 表安装拒写触发器，保护旧客户端。新检查点使用逻辑账本标识，旧会话原文不改。可选的 `--publish-config` 在数据库提交后原子替换指定本机 JSON 配置，更新 `postgres_budget_ledger_id`。所有其他节点在重启前也要部署同一 ID 和策略。配置文件会重新格式化，切换期间请勿编辑。

先启动一个受控实例，核实预算指标、只读任务查询和旧检查点恢复，再放开其他进程。以下操作允许服务在线，核对冻结历史和旧文件写保护，不会锁住运行中的宿主。

```powershell
python $tool audit @local --ledger-id $id --snapshot $snapshot
```

已有新写入时，对照来源逐笔验证导入历史及有审计证据的后续处理。新增业务单独对账，实时总量应包括增量。保留账本、校验清单和恢复记录。持续观察一次计费日切换、实例重启、旧任务恢复和断连恢复。故障注入仅在隔离环境实施。

## 5. 故障处理

| 情况 | 处理 |
| --- | --- |
| 批次中断 | 原来源、原备份和原 ID 重跑导入及核账。 |
| 激活结果未知 | 停写并查询 `status`。若仍在暂存且已核验，重试激活。若已激活但本机配置发布失败，执行 `python $tool verify @frozen --publish-config`。两侧都关闭时不要拆除写保护。 |
| 上线后异常 | 暂停入口和工作进程，执行 `python $tool freeze --ledger-id $id`，随后检查状态。冻结可单独执行，无需依赖原文件。 |
| 没有新写入，且没有新增逻辑检查点引用 | 冻结后执行 `python $tool rollback @frozen --publish-config`。逐笔复核后先停用 PostgreSQL 账本、保留已退役历史，再解除本次 SQLite 写保护。中断可重试。确认全部配置恢复后再启动旧版本。 |
| 已有新预留、结算或辅助流水 | `live_writes=true` 时禁止退回旧文件，即使新预留已释放。保留兼容 PostgreSQL 的应用，先备份排查并修复，执行 `python $tool resume @frozen`，复核后恢复服务。若必须逆迁移，需另行无损重建到新副本并复核全部增量、未决记录及逻辑引用。工具不会覆盖旧库或强制降级。 |

禁止清空配置绕过冻结、手动改动来源摘要、删除触发器或用旧业务库备份覆盖切换后的新消息。
