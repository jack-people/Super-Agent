# P4 高风险变更治理

P4 管理发布工件、预算和权限上限的变更。RSI 只提供调查线索和候选样本。模型、任务执行器、普通实验授权、网页会话都不能签发 P4 批准。没有运维身份、独立治理库或足够的核验回执时，受保护的操作保持禁止。

## 生效边界

| 入口 | 约束 |
| --- | --- |
| 真实执行器、已开启 RSI 的实例、共享账本、跨节点或使用模型服务的实例 | 仪表盘只读展示 Token 限额。即使暂时切回模拟模式，配置的真实执行器仍受保护。仅保留不启用 RSI、无真实执行器、无模型评估及后台记忆、无共享账本的本地模拟额度设置。 |
| 高级设置 | 预算、定价、权限上限、关键执行边界和身份范围禁止直接修改。混合请求整单拒绝。不能移除已开启的 RSI 复盘。开启 RSI 后不能从网页把模拟模式提升到真实执行。 |
| 发布与权限调整 | P4 只签发外部人工操作单并接收独立回执。没有部署命令、任意脚本、权限写入器或自动发布任务。外部发布系统须在执行时核对当前操作和版本，并实现幂等和隔离。 |
| 单机 Token 限额 | 可选的离线人工通道只允许改一个字段。须预先登记本机绑定，停止单机服务，持有主机锁，核对配置与旧额度，提交两人已批准的操作单。提交后仍须独立核验。 |

对保护字段的改动不能通过把审批编号放入 HTTP 请求来放行。已有受保护的 RSI 隔离模板和测试冻结规则维持不变。P4 不阻止拥有操作系统或数据库管理员权限的人绕过应用直接改文件或数据库。生产环境应限制这些权限，只允许经过审计的运维通道访问。

## 准备独立治理环境

1. 在运维端安装 `python -m pip install ".[governance]"`。使用 PostgreSQL 时安装 `".[governance,postgres]"`。应用服务不需要签名私钥。
2. 由管理人员在受控目录建立 `policy.json`。顶层仅含 `environment`、`nodes`、`keys`。节点名组成非空、去重且升序的数组。环境、节点和身份标识使用字母数字开头的短标识，可包括点、下划线和连字符。
3. `keys` 必须含 `proposer`、`business`、`risk`、`operator`，每个节点还须有独立的 `observer:节点名`。每个值均含 `id` 和 `public` 两个字段。公钥使用 Ed25519 的 32 字节原始公钥经标准 Base64 编码。人员标识与公钥必须分别唯一。身份与同一自然人的多账号归属需要人工核验。签名者各自在受控设备上保管加密 PEM 私钥，严禁让服务或 Worker 读取。
4. 使用可信来源核对当前状态，以 `inventory.json` 登记有效值。仅允许登记受支持的资源。发布键 `release` 使用不可变工件的 SHA-256 小写十六进制摘要。预算使用数值，单任务 Token 的 0 代表不限制。权限列表登记实际有效权限，不能把空默认设置当作实际权限。可登记的配置名称见 [边界定义](../super_agent/governance/boundary.py) 中的 `BUDGET` 和 `PERMISSIONS`。新方案只能修改已登记的一项。
5. 每个环境只使用一个控制库。单机使用本地 SQLite 文件，不能通过拷贝多个库并行发单。多机使用中心 PostgreSQL 专用数据库或空架构，通过运维端环境变量 `SUPER_AGENT_P4_DSN` 指定，以下示例中的 `--sqlite control.sqlite` 相应替换为 `--postgres`。初始化拒绝非空库或非空架构。应用启动和迁移不会创建 P4 表。

例如，单节点的清单可以只登记需要管理的字段。

```json
{"executor_task_tokens": 50000, "worker_permissions": ["checks.run", "workspace.read"]}
```

```text
python -m super_agent.governance --policy policy.json --sqlite control.sqlite init inventory.json
python -m super_agent.governance --policy policy.json --sqlite control.sqlite status
```

初始化输出的 `authority` 和策略摘要须独立登记。策略变更、审计链损坏和数据库时钟倒退会阻止后续操作。先撤销待执行单，核对未决操作和审计备份，再由管理人员安排身份轮换。不要通过重建、回滚或复制治理库规避版本校验。

## 从提案到生效

以下以节点 `east` 为例。命令的标准输出是 JSON。将每次的标准输出以 UTF-8 保存为流程中的对应文件。不要把签名私钥、密钥口令、数据库连接串或运行日志放进提案。

1. 将目标值单独写入 `target.json`，例如数字 `40000`。在运维端生成执行书并保存为 `plan.json`。使用实际冻结测试包的 SHA-256 替换占位符。默认和最大有效期为 1800 秒。影响等级固定为 L4，绑定策略、治理库、环境、节点、基线、版本、修改前后值、预算或权限差异、回退目标和冻结测试摘要。

```text
python -m super_agent.governance --policy policy.json --sqlite control.sqlite draft executor_task_tokens target.json --tests TEST_SHA256 --ticket OPS-123
```

2. 各签名人在自己的设备运行下面对应的一条命令，核对完整计划和摘要。签名命令无需连接治理库。每次都将生成的签名结果单独传给运维端，使用 `submit` 登记后再进入下一步。提案、两次审批、节点基线和操作单是不同事件，签名有效窗口为 300 秒。任何细节改变都必须重新立项。审批命令会在本机比对测试包字节摘要。

```text
python -m super_agent.governance --policy policy.json sign proposer propose plan.json --key proposer.pem
python -m super_agent.governance --policy policy.json sign business approve plan.json --key business.pem --bundle frozen.bin
python -m super_agent.governance --policy policy.json sign risk approve plan.json --key risk.pem --bundle frozen.bin
python -m super_agent.governance --policy policy.json --sqlite control.sqlite submit signed.json
```

3. 两人审批完成后，各节点核验人员独立从目标环境读取清单中的所有有效值，保存为 `observed.json`。禁止拿提案的目标值冒充实测值。先登记每个节点的基线确认，再由运维人员签署并提交 `claim`。任一基线不符时使同版本的提案失效。签名过期时重新读取并签署。

```text
python -m super_agent.governance --policy policy.json sign observer:east baseline plan.json --snapshot observed.json --key east.pem
python -m super_agent.governance --policy policy.json sign operator claim plan.json --key operator.pem
```

4. 唯一操作编号 `operation`、单调递增的版本 `fence` 与占用状态在同一事务写入。签发后环境保持占用。外部执行端必须在变更前向权威库核对当前有效操作和旧状态，拒绝更低版本，对同一操作去重并持久化结果。若外部系统无法提供这些约束，停止执行。不得围绕超时请求自动重试。状态不明时查询 `status` 和 `audit`。
5. 在每个节点重新独立读取有效结果并提交签名。所有确认均须属于当前操作，且在 300 秒内齐全。收到失败、不确定或状态摘要不一致的回执会冻结。没有回执也会持续占用环境。外部流程禁止直接修改治理状态。

```text
python -m super_agent.governance --policy policy.json sign observer:east verify plan.json --operation OPERATION_ID --snapshot observed.json --result ok --key east.pem
python -m super_agent.governance --policy policy.json --sqlite control.sqlite submit signed.json
python -m super_agent.governance --policy policy.json --sqlite control.sqlite audit
```

结果取 `ok`、`failed`、`unknown`。只有 `unknown` 可省略快照。审计回放逐项校验签名、顺序、前序摘要和控制表末端摘要。定期把审计摘要和记录备份到独立受限介质，以发现整库恢复或替换。

## 撤销与回退

- 提案人或任一审批人用原计划签署 `revoke` 并提交。执行前立即作废。执行中转入 `frozen`，禁止继续正向操作。撤销不会自动停止外部进程。
- 在所有节点停止并隔离原操作，分别签署 `stopped`，附加 `--operation 原操作编号`。全部停止回执齐全且新鲜时，运维人员才能签署并提交 `rollback`，同样附加原操作编号。回退只能恢复两名审批人预先核对的原值。
- 回退具有新编号与更高版本。按新编号独立核验。失败后保持 `reconciling`，消除不一致后重新采集所有节点的回执。不得重复执行未知副作用。已确认生效的变更需要新方案才能再变更。

## 可选的单机限额通道

仅限单节点 `runtime_role=all` 且未开启跨节点执行。创建提案时指定 `--channel local-limit`。其他流程不能临时切换到此通道。由独立管理员在受保护的服务状态目录预置 `p4-binding.json`，不接受来自 HTTP 或提案的目标路径。文件字段如下。

| 字段 | 内容 |
| --- | --- |
| `authority`、`policy`、`node` | 权威库的标识、策略摘要、唯一节点名 |
| `directory`、`config` | 实际状态目录和实际启动配置的绝对路径，目录使用解析后的路径 |
| `config_sha256` | 原始启动配置文件的 SHA-256 小写十六进制摘要 |
| `ledger` | 解析后的控制库绝对路径，或使用中心治理库时的字符串 `postgres` |

核对无在途操作并停止单机服务。在操作单签发时，使用以下命令替换普通 `submit`，输入仅接受运维人员签署的 `claim` 或 `rollback`。其他签名仍按通常方式提交。启用 PostgreSQL 预算账本时，运维环境的 `SUPER_AGENT_DATABASE_URL` 必须指向真实预算账本，不能与控制库混用。

```text
python -m super_agent.governance --policy policy.json --sqlite control.sqlite apply-limit signed.json --state-dir STATE_DIRECTORY
```

操作先核对主机锁、绑定与原额度，再持久消费授权并重新检查操作状态。文件采用原子替换，PostgreSQL 同时锁定账本、核对原策略与新策略。两者不能跨介质原子提交。若进程在中途退出，保留占用，核对两侧后走撤销、停止确认和受控回退。回退拒绝未登记的第三种额度或策略。独立核验完成后再恢复服务。
