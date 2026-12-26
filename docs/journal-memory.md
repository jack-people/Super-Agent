# 后台记忆的日志取证与切换

后台提取的默认来源是统一交互日志。上下文继续管理任务工作集、即时召回和人工提案。未建立任务的有效用户输入也能独立消费。服务启动时按现有流程创建[相关表](database-schema.md)，不会自动扫描旧正文或删除已有进度。

## 启用范围

| 配置 | 效果 |
| --- | --- |
| `memory_enabled`、`memory_background_enabled` | 两者均开启且有可用模型网关时才装配后台调度器。后台默认关闭。 |
| `memory_background_source` | 默认 `journal`。仅保留旧路径时显式使用 `context`，且需要上下文管理已开启。一个进程只运行一个提取器。 |
| `memory_background_mode` | 默认 `shadow`。试运行仍可能调用付费模型，记录独立进度和候选摘要值，不写正式记忆。 |
| `memory_background_project_id` | 默认空，按仓库内各自授权处理。给定项目 ID 后仅领取该项目的日志证据。 |
| `memory_auto_publish_enabled` | 默认关闭。只有设为真且模式为 `active` 才处理正式提案，仍需配置 `memory_background_owner_id`。该值用于后台身份配置，记忆归属取自原始事件。 |
| `memory_auto_publish_scopes`、`memory_auto_publish_max_items` | 限定自动批准范围及每批数量。默认仅 `resident`，每批最多 1 条。其余合规提案进入人工审核。 |
| `memory_shadow_daily_calls`、`memory_shadow_daily_tokens` | 按 UTC 日限制试运行。批次预留采用保守估计，PostgreSQL 账本在实际发送时另行校验。详见[预算账本](postgresql-budget.md)。 |

## 证据与版本

- 只索引发给系统的结构化用户输入、成功的工具结果和通过验收的执行结果。排除服务账号、系统提示、模型回答、记忆召回和提取器自身输出。命令输出不能自行证明项目状态。当前只接受与已验收任务及产物摘要一致的工作区快照，提交给模型的是核实后的快照标识。
- 网页消息以受理记录作为原始来源，关联后来生成的路由事件。任务级记忆必须有有效的任务绑定。来源版本由数据库分配，批内序号只用于匹配模型返回。晚到的旧版本不能替换更新版本。
- 仓库、渠道、原始用户、项目、话题、任务均相同的证据才可合批。每批最多 50 项，证据 JSON 合计最多 12 KiB，单条文本最多 8 KiB。正文过期、缺失、被改动、含脱敏内容、绑定或授权变化均记录原因。不会从任务描述、摘要或上下文恢复缺失的原文。
- 每项提案只能引用本批对应的一个原始交互。只有具有明确偏好表述、内容逐字一致、标题来自原文且符合范围和额度的约定，才有资格自动批准。项目内证据不能升为全局偏好。模型无权指定身份、执行工具或撤销记忆。审核时复核提案摘要、权限和来源。
- 可从 `memory_log_items.entry_id` 反查 `root_id`、`batch_id`、`memory_log_sources.interaction_id` 和 `memory_evidence`。召回条目通过 `memory.recalled` 事件的 `derived_from` 关系关联原始证据，片段标识记录条目 ID 与修订。被拒绝、遗忘、撤销、归档或替代的来源不能再次作为独立证据。遗忘停止召回，原始日志遵守自身保留策略。

## 切换流程

以下示例在项目根目录运行，配置文件和状态目录应指向同一部署。PostgreSQL 使用服务对应的 `SUPER_AGENT_DATABASE_URL`，未设置时只打开指定目录已有的 SQLite 文件。命令会按标准流程初始化存储结构。清单和对照不启动服务、模型、工具或交付，也不打印用户正文。报告含内部标识，按运维数据保管。

1. **清点旧数据。** 先备份并升级所有能运行提取器的实例，避免尚未识别发布代次的旧程序继续运行。保存下列报告，核对记忆数量、状态、修订、归属摘要值、旧进度、证据及待复核项。已有正式上下文进度时保留旧发布权。尚无发布记录时管理命令以第 1 代为初始值。

   ```sh
   python -m super_agent.memory_admin --config settings.json --state-dir log inventory
   python -m super_agent.memory_admin --config settings.json --state-dir log compare --since 2026-12-01T00:00:00Z --limit 200
   ```

2. **对照试运行。** 用 `--project PROJECT_ID` 限定对照项目。先查看 `unmapped_inputs`、`unmapped_context` 和 `availability`。确需补登记时先暂停消费者，再用 `map-history --since 2026-12-01T00:00:00Z --limit 200`。只映射有原始受理记录的非项目网页输入，不补发历史版本。映射后恢复消费可能产生费用。旧项目授权无法确认时保留缺口。

   若需同时对照，可让旧实例持有 `context` 发布权，另一个实例仅启用 `journal` 试运行，使用同一数据库及项目范围。对照按原始来源匹配，区分新增、遗漏、冲突、归属异常、仍待处理和不可比较。旧试运行只有序号而缺少候选摘要时无法判定内容一致。`truncated` 表示只展示最近一部分证据，`usage` 按指定时间和项目统计实际尝试次数、已知 Token、未知用量次数与总耗时，旧路径合并统计。重读报告不会重调模型。

3. **交接发布权。** 先停止旧提取器领取，排空有效租约。核对报告中的 `authority.generation`，用实际值替换示例中的 1。切换事务保存分区清单、旧进度和未决批次并递增代次。交接期间新事件仍会写入，逐来源回执避免用时间水位跳过晚提交的数据。

   ```sh
   python -m super_agent.memory_admin --config settings.json --state-dir log switch journal --generation 1
   ```

4. **小范围启用。** 再次核对 `entries_digest`、有效证据和遗忘项。先设置单个项目和试运行模式，再按需启用正式发布。试运行回执不能代替正式回执，正式阶段可能再次调用模型。旧路径已完成的来源不会再次发布。配置变更需要重启相应提取器。
5. **观察与回退。** 通过[运行指标](service-operations.md)的 `runtime.sample.journal` 观察 `memory_log_running`、`memory_log_retry`、`memory_log_review` 和 `memory_review` 告警。保留旧记录供核对。需要暂停时停止新领取、排空有效租约并使用 `switch paused --generation N`。恢复使用新代次执行 `switch journal`。已有日志正式批次后拒绝直接切回 `context`。切换发布权不会撤销已批准内容或更改服务配置。

## 故障恢复

日志提取按仓库内的证据分区、模式和策略分别领取。模型调用期间续租，发送和提交前复核批次、消费者代次和仓库发布权。试运行进度不推进正式进度。正式消费者失效时，没有完成回执的证据按下表处理。分配独立实例的步骤见[后台消费者部署与故障恢复](background-consumers.md)。

| 现象 | 处理 |
| --- | --- |
| 领取后、发送标记前进程退出 | 租约到期后重新领取。具有明确未发送证据的限流或预算拒绝按退避策略最多尝试 3 次，试运行日额度不足等到下一 UTC 日。 |
| 发送后超时、返回不合规、写入失败、旧消费者调用未核清 | 保留待复核批次。查看 `compare` 的 `review`，按批次 ID 关联调用尝试及账本。禁止只凭超时重发。 |
| 已核实不能重发 | 用 `resolve BATCH_ID close` 关闭该批次，不生成记忆。账本核销单独进行。 |
| 已核实从未发送 | 先处理旧路径未决状态，再用 `resolve BATCH_ID confirmed-not-sent` 允许重新领取。已有日志发送尝试时拒绝该操作。 |
| Markdown 写入失败 | 正式回执与记忆在同一事务提交，后续单独重建文件，不重新请求模型。 |

离线验证使用 `python -B -m unittest tests.test_journal_memory`。设置 `SUPER_AGENT_TEST_JOURNAL_MEMORY_DSN` 可同时验证 PostgreSQL，要求专用、空白且名称以 `_test` 结尾的数据库。测试只使用模拟模型。
