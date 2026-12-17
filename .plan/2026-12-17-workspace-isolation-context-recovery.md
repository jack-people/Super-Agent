# Super-Agent 工作区隔离与上下文降级恢复改造计划

日期 2026-12-17 ｜ 状态：待实施 ｜ 面向接手开发、测试与发布的工程师或 AI

## 0. 交接指令

请在实际检出中先读 AGENTS.md、Pending.md 和本计划，核对下述函数是否仍存在。按第 8 节依赖顺序实施，每阶段先提交可复现的测试证据，再给出修复后的结果。本文是设计与验收合同，所有新增表名、字段、接口和返回码均为建议，现状以第 2 节和实际源码为准。当前没有实施迁移、切换配置、重启服务或跑回归。不要把用户的测试消息、真实仓库内容、配置或凭据带进测试、公开文档和模型请求。

原始需求有两条。第一，测试或新对话不应自动读取开发仓库。第二，Session 失效时，系统仍能定位工作、恢复上下文并在授权范围内推进。最小可交付修复见阶段 A，完整交付须覆盖执行、记忆、审批、历史数据、前端和双存储。只换 workspace_root、只改提示词或给 Session 加重试均无法满足要求。

## 1. 验收场景与边界

1. 空白网页发送“继续”。若没有可信目标，直接问“要继续哪项任务？请提供任务名称或编号，也可以回到原对话继续。”本地返回 clarify。允许写入接收、事件、回复及审计记录。不得读项目文件、调用任何模型、生成报告、分配工作树或创建任务。若有授权候选，可显示最少量选择信息。
2. 用户已提交需求，等待回答开放问题。页面刷新、服务重启或模型更换后发送“继续”，仍展示原版本及尚待回答的问题。等待确认时展示原确认指令。裸“继续”不能充当确认。
3. 用户在新对话按编号找回原任务。服务端核对身份、渠道、项目、工作项及访问许可。成功后仅重建目标所需内容，保留原历史，不能因为新 Thread 没有 Session 另起一份空实现。
4. 同一用户在项目 A 和 B 都有任务。A 的 README、记忆、快照、任务标题和工具输出不得进入 B 的上下文。空白会话无权自动挑选全局最近项目。显式新建与丢失会话是两种操作。
5. 恢复执行时文件快照失效，可以解释当前进度和缺少什么。若无法证明文件状态完整，停止写操作。不得用默认 HEAD、其他任务或更旧的状态静默替代。
6. 现有 GitHub、飞书、网页继续共用核心路由。保留异步回执、暂停恢复、只读检查、需求确认、独立复核、交付与取消语义。第一版不做任意目录浏览、自动克隆远程 URL、跨用户共享、全库向量检索或自动发布。

## 2. 代码调查与故障链

以下路径相对于 Super-Agent 根目录。私有仓库下需加 Super-Agent/。行号仅供定位。

| 位置 | 已核对行为 | 修改要求 |
|---|---|---|
| web/index.html 约 1989–2005 | 从当前 Thread、draftKey 或新 web 键构造 thread_key，repository 取全局 status | 传稳定项目引用和可选目标，保留异步去重 |
| super_agent/domain/events.py validate_event、server.py、application/inbox.py | 事件校验、HTTP 入口、异步提交及回执各有边界 | 新字段贯穿校验、入队、重放和返回，不能只加前端字段 |
| application/intent.py local_intent | 区分 resume、release、restart、fresh、mixed 等，并提取任务编号或名称 | 保留原始意图、参数和实际新增指令 |
| application/router.py receive 约 239–266 | direct_model 且 executor_review_enabled 时启用 requirements。transfer 分支把 resume 等归并为 work，跳过常规候选与 Thread bundle | 在归并前解析恢复请求，防止绕过审批 |
| application/requirements.py latest、route、analyze、project_context | 上次报告按 Thread、repository、source、actor 查询。analyze 自动读取全局目录 README.md、pyproject.toml、package.json，每文件最多 3000 字节，合并限制 6000 字符 | 先确定范围，显式传入可读资料。草稿也要有归属 |
| application/router.py _find_thread、_thread_revision、_admit | 按 external_key 或 thread:ID 定位，入库前检查版本、锁和去重 | 键只能定位，读取前校验归属，入库时复核跨线程目标 |
| application/work_items.py、infrastructure/work_items.py、application/decision.py | 已有 work_items、work_tickets、work_focus、别名、关联、合并、planning_targets、resolve_dispatch 及 resume_source | 复用持久工作项，保留飞书群范围与 GitHub 身份映射。现有 preferred or local or matches 会隐藏部分候选，应先按权限和项目过滤 |
| application/dispatcher.py claim、ticket_manager.py | 领取任务会用 Thread 的 last_branch、last_conversation_id，按 resume_source 或 checkpoint/result 调整，并注入历史与记忆 | 每份输入验证项目、工作项、来源轮次，防止 Thread 最后一次执行串入 |
| runtime/executors.py 约 181、601、823、1115 | 初始化绑定 self.repo，任务从 HEAD 建工作树，可覆盖旧工作树内容或还原快照。agy 原生恢复失败已有一次无 resume 回退 | 按任务绑定仓库和基线，收窄不安全重试，不再叠加第二套重试 |
| runtime/direct_model_executor.py _restore_resume_state、runtime/context/checkpoint.py、storage.py、models.py | JIT 已校验快照、预算、步骤提交和检查点，具备租约与意图记录 | 保留现有恢复保障。区分同票接管和新票继承 |
| application/memory.py、runtime/jobs.py、config.py | 记忆读取全局 workspace_root 及状态目录文件，作业 cwd 受全局根影响。多个真实执行模式要求 workspace_root | 同步改造所有旁路、配置校验和服务初始化 |

本机原配置把 workspaces/Agent 作为全局目标，里面的 README 与反馈中的项目名称相符。需求分析发生在任务工作树创建前。因此本次现象不需要假设某个 Session 真的丢了。能确认的是路由降格与自动注入机制，无法仅凭报告判断当时的 Thread、历史或模型会话是否失效。当前 direct_model 与 agy 的恢复机制不同，不能强制两者都依赖供应商会话。

## 3. 目标模型与不可破坏的约束

- 身份由可信入口确定。保留 repository 作为渠道及 Mandate 的授权边界，新增 project_id 表示该边界内可访问的项目。相同 repository 可以有多个隔离项目。项目绑定不能扩大 repository、actor 或渠道已有权限。网页请求中的 actor 字符串不能自行证明身份。若当前入口只有本机共享凭证，限定在受信本机单用户模式，不能宣称多人隔离已完成。
- Thread 是对话容器，work_id 是跨轮工作项，task_id 与 ticket_id 对应一次执行票，assignment_id 标识领取，attempt 区分尝试。供应商 conversation_id/session_id 仅用于可选加速。receipt_id 只查询接收状态。沿用以上实体，不再引入意义重叠的 Conversation 表。
- 允许一个项目多个 Thread、一个 Thread 多个工作项、一个工作项多张票。一条已绑定 Thread 仅属于一个项目。切换项目创建新 Thread。跨 Thread 继续通过显式关联或确认选项建立焦点，不搬迁历史，不隐式合并工作项。
- 未绑定是合法持久状态。空白网页不关联任何代码库。普通聊天、目标澄清和纯文字草稿可在此状态完成。需要新项目时用户选择“新建空白项目”，或在确认流程中明确同意创建独立项目。绑定后重新签发与项目一致的确认版本，防止将旧确认套到新目录。
- 恢复分三步：先定位可信目标，再重建对话与状态，最后单独判断是否允许执行。任意一步都不能从不可信文本、模型建议、目录名、摘要或 Session 推导权限。

## 4. 持久化与接口设计

### 4.1 建议数据结构

复用 infrastructure/work_items.py 共享迁移模式，新增 infrastructure/projects.py，由 sqlite_store.py 和 postgres_store.py 初始化调用。以下字段为最小语义，可按既有类型约定调整。ID 由服务端生成，时间统一使用现有格式。先加可空字段和索引，验证回填后再收紧约束。

| 对象 | 字段及约束 | 使用说明 |
|---|---|---|
| projects | id 主键，repository、owner、kind、display_name、root_ref、binding_version、status、created_at、updated_at | kind 为 managed 或 registered。root_ref 指向服务端受控注册项。状态至少 provisioning、active、blocked、archived。根变更递增版本 |
| project_access 或现有授权映射 | project_id、可信 principal、source、权限、版本，组合唯一 | 默认仅创建者。已有渠道通过显式规则绑定。第一版可用 owner 加渠道映射实现，无需开放共享管理 |
| thread 绑定 | thread_id 唯一，project_id 可空，owner/source 或受信渠道范围、revision | 未绑定仍记录范围。禁止把已有异项目 Thread 重绑。外部键相同先验证范围再返回 |
| work_items、tasks、events | project_id，执行票额外固化 binding_version、base_commit | 事件保留接收时范围。工作项、票、来源和授权必须一致。需求阶段没有票时仍能定位项目 |
| 草稿索引 | draft_id、thread_id、project_id、actor、source、work_id 可空、latest_event_id、revision、status | 报告正文继续存 evaluations.plan_json.requirements。草稿索引只指向最新有效版本，事务内更新，不复制正文 |
| 执行与授权绑定 | task_id、assignment_id、attempt、project_id、binding_version、base_commit、workspace_ref、snapshot_id、digest | 复用现有表或加关联表。Mandate 固化项目、工作项、版本及批准报告摘要。快照归属从可信记录查，不从路径猜 |
| 记忆、附件、检索索引 | project_id、owner/可见范围、work_id 可空、来源和审批状态 | 数据库、Markdown、缓存、检索与导出全部按范围过滤。无归属旧数据不可自动召回 |
| 恢复选择 | opaque choice_id、principal、source、thread_id、project_id、目标类型及 ID、期望版本、到期时间、消费事件 | 用于跨对话或多候选选择。默认 10 分钟，单次消费，同一事件重放幂等。复用现有确认关联能力时也要复核版本 |

索引至少覆盖 projects(repository,owner,status)、work_items(repository,owner,project_id)、tasks(project_id,actor,status,created_at)、草稿按线程与身份查最新、快照按项目和任务查归属。保留 events 的 UNIQUE(source,external_id)。同一键不同项目或不同有效载荷返回冲突，不得返回其他范围的旧回执。threads.external_key 目前全局唯一，第一版遇到跨范围冲突直接拒绝，不能静默改绑。检查 _find_thread 的两条分支及所有直接 SQL。

### 4.2 入口与配置

1. 建议新增 workspace_mode = legacy | isolated，受管根 managed_workspace_root，受信项目注册表及渠道映射。新安装默认 isolated。现有显式 legacy 实例只允许已配置的渠道映射，手工空白对话即使处于兼容期也执行“不自动读仓库”规则。旧配置未迁移时给出明确诊断，不能自动把全局根授予全部新消息。禁止切换本机真实配置作为实现手段。
2. 在 isolated 下放宽全局 workspace_root 必填条件，保留对执行命令、沙箱、模型及路径的校验。启动检查受管根和已启用注册项。未绑定可以启动和聊天，执行前必须拿到有效项目。GitHub webhook、轮询、飞书接入分别按已认证仓库、租户和会话规则匹配，未匹配只澄清或按原入口拒绝。不得用测试项目替换真实 GitHub repository。
3. 建议增加 GET /api/projects、POST /api/projects（仅受管空白项目）、GET /api/recovery/candidates（仅授权范围的最少信息）。注册已有路径只提供受信管理员配置。沿用原消息提交端点，增加可选 project_id、target_task_id、choice_id、expected_revision。显式目标冲突时拒绝。不得接收 root、任意 Git URL、snapshot 路径或供应商 Session 作为权限依据。
4. 在 domain/events.py 校验长度、格式、冲突和来源，再由服务端解析。同步检查批处理 batching.py、batch_collector.py 和 inbox.py，批次键包含身份、渠道、项目、Thread 和目标，确认、选择、取消等控制消息不得同普通消息拼接。异步接收保存不可变请求引用，后台重新鉴权。回执、列表、详情、日志、进度、附件和交付 API 使用相同可见范围。
5. 建议在现有结果上增加 recovery 字段，包含 outcome、reason_code、project_id、work_id、task_id、stage、requires_selection 和授权后的候选。只返回需要展示的字段。无权和不存在对外同文案。内部可区分原因。不要改掉现有 decision、clarification_prompt、final_answer、receipt 等契约。

示例为已有消息附加字段，省略原有必填字段：

```json
{"project_id":"<服务端项目ID>","target_task_id":"<32位任务ID>","text":"继续"}
```

```json
{"decision":"clarify","recovery":{"outcome":"choose","reason_code":"multiple_targets","requires_selection":true,"candidates":[{"choice_id":"<短期引用>","title":"修复导出","stage":"paused"}]}}
```

### 4.3 工作区生命周期

- 空白对话零建仓。用户创建项目时，用受管根下服务端生成的项目 ID 建独立 Git 仓库。初始化固定空树提交，使用进程级 Git 身份，验证顶层目录与 HEAD，不生成示例 README、不添加远端、不复制开发仓库。失败标 blocked，重复提交按创建请求幂等恢复。若项目规则要求安装钩子，按仓库指引执行，保留既有钩子。
- 目录建议为 managed_root/projects/<project_id>/base 和 managed_root/runs/<project_id>/<task_id>/<attempt>-<assignment_id>/repo。运行目录、状态目录、制品目录置于项目基线之外。已注册仓库只读作为来源，禁止嵌套注册其他项目或将平台根、凭据目录、运行根注册为普通项目。共享 Git worktree 有共同 Git 元数据，不能视为操作系统沙箱。不同项目不共享可写 Git 元数据，必要时使用独立受控镜像。
- 每次使用校验规范化绝对路径、允许根、Git 顶层、项目版本、路径组件和实际目标。拒绝符号链接、Windows junction/reparse、路径穿越、盘符逃逸、未许可网络路径及大小写别名。读取与执行前复核，禁止把请求中的路径拼接为目录。工具只挂载当前任务所需文件，不暴露父目录、宿主凭据和其他项目。
- 需求分析按需读取已授权且固定版本的项目资料。推荐从批准的 Git 提交取普通文件，沿用字节、字符和脱敏限制，忽略链接、二进制和超大输入。项目资料标明来源且视为不可信。需要未提交成果时只使用已核实的目标快照。纯“继续”、普通问答、无项目草稿不得调用 project_context。
- 执行阶段从批准时固定的 base_commit 创建工作树。校验仓库与提交归属。基线变化不得自动改用 HEAD。领取与清理使用项目级短锁和任务租约，避免切换共享 self.repo。可使用不可变 WorkspaceBinding 和按绑定创建的执行器实例，复用无状态客户端。不要修改进程全局 cwd、环境或 Config。
- 保留正在执行、暂停、待评审及被恢复引用的工作树和快照。清理先列出引用、验证可恢复性、支持 dry-run，禁止递归删除用户注册仓库。快照恢复应覆盖新增、修改、删除和空文件。先验证 manifest 归属与摘要，再在新受管工作树还原，失败不污染旧成果。

## 5. 上下文降级恢复算法

### 5.1 目标定位

建议新增 application/recovery.py，输入为已通过入口校验的身份、事件、原始意图与参数、可选 Thread 和只读查询接口。输出不可变 RecoveryDecision，至少含 outcome、reason、target_kind、project_id、work_id、task_id 或 draft_id、revision、allowed_action、evidence_refs。解析函数不发模型请求、不读磁盘、不创建任务。权限拒绝和状态损坏属于停止条件，不能当成“没有匹配”继续扩大检索范围。

| 顺序 | 条件 | 决策 |
|---|---|---|
| 0 | 未寻址、来源非法、身份不符、CI、重复事件 | 保留 FastPathEvaluator、CI 与去重语义，未授权前不查询私有数据 |
| 1 | 明确从头、新建、重新开始、取消、暂停、查询进度、确认需求、确认关联 | 保留各自命令语义，避免进入普通 resume。重新开始需原授权检查 |
| 2 | 显式任务 ID、有效 choice_id、用户明确指定别名 | 按权限精确匹配，优先于焦点。ID 失效、多个目标相互冲突或无权时停止。不能退回最近任务 |
| 3 | 当前 Thread 有活跃草稿、明确 work_focus 或已选任务 | 同一工作项按阶段处理。不同目标冲突则列选项。已取消、失效焦点不得继续 |
| 4 | 当前 Thread 内有唯一符合条件的工作项 | 通过 work_items.candidates 按 work_id 去重，选相关有效轮次，不能把只读检查、空失败或进度问答当成新开发基线 |
| 5 | Thread 丢失或无结果，有可信项目边界 | 按同一授权主体、渠道可见范围和项目查可恢复工作项及草稿。跨 Thread 仅有一个也先展示确认，除非明确提供合法 ID 或已有授权关联。保留飞书群边界 |
| 6 | 无项目且无显式目标 | 空白页不扫描所有历史、目录或记忆。提示选择项目或任务。在用户主动打开选择器时只列当前身份可见项目 |
| 7 | 多候选、无候选、存储不可用 | 多候选最多首屏 5 项可分页，只显示安全标题、状态、时间和引用。无候选直接澄清。存储故障返回可重试错误，禁止当作新任务 |

备注：任务名只做授权集合内的精确别名或现有转义查询。模糊结果仅供选择。禁止按相似度或最后更新时间自动执行。若用户在项目 A 明确指定 B 的任务，要求先切换并重新鉴权。无项目页按编号恢复时仅在现有渠道权限允许的前提下绑定目标，不能把私有详情回显到其他群聊。

### 5.2 阶段与动作矩阵

| 目标状态 | 只说“继续” | 附带新增要求或明确操作 |
|---|---|---|
| 无任务、无草稿 | 固定澄清，不调用模型 | 目标足够的新需求进入独立分析。仅含指代的补充继续澄清 |
| draft 且有问题 | 原样展示版本和未答问题 | 在原草稿上合并反馈并生成新版本，旧确认失效 |
| draft 等待确认 | 重显已有确认指令，不升版 | 仅完整匹配现有确认标签、版本、主体、项目、权限且无开放问题时可建票 |
| invalid 或已取消草稿 | 说明缺失或取消状态，提示明确重发 | 不自动激活旧批准。允许用户显式新建或补充 |
| queued / running | 返回当前进度，不重复入队或把“继续”投给运行中 Worker | 既有范围内的更新走订阅策略。变更目标或写入范围重新走审批 |
| pausing / paused | pausing 返回状态。paused 定位并提示明确“恢复任务”，避免泛指误启动 | 明确恢复且仍有授权时调用原暂停恢复流程，沿用同一票与检查点 |
| blocked / failed | 显示阻塞原因、产物可恢复性和可选动作 | 原因消除且满足现有重试条件才恢复。需要新票时保留 work_id、resume_source 并走审批 |
| ready_for_review / accepted | 展示成果与下一步，询问需要复核还是继续修改 | 指定修改后，从已核验的上一轮成果形成修订草稿，审批后建新票 |
| cancelled、授权过期、项目归档、基线或摘要不匹配 | 可读范围内解释状态，禁止自动执行 | 明确重新授权或修复绑定后重新评估，不复活旧 Mandate |

以上为推荐保守默认值。实施前用现有测试核实 release、resume、restart 的区别，保留明示且已授权的原有操作。区分“继续”“继续 <任务ID>”“继续修复导出并加测试”“继续任务”“先看进度，再继续”。local_intent 会剥离部分前缀，保留 raw_text 与原始 span，不能把名称直接当新增要求，也不能丢掉编号后的修改指令。未确定目标时先保存待处理文本，选择后再次校验，同一文本只应用一次。

### 5.3 重建上下文的数据优先级

定位成功后按用途分层加载。每一层可缺省，但缺少必要授权或执行证据时必须禁写。所有层先按范围过滤，再做截断与脱敏。

1. **事实与授权**。读取任务状态、最新合法审批、需求版本、原始目标、验收条目、未决问题、最近复核结果、当前限制和本次用户输入。以数据库有效状态为准。approved 不等于当前仍具备有效 Mandate。
2. **可执行状态**。同票中断使用 TaskState、最新已提交步骤、checkpoint、事件游标、预算、租约、意图去重记录。检查工作树或共享快照与固定基线。新票只继承已授权目标、上一轮有效文件成果及必要反馈，不复用旧票租约、游标、权限或已消费的外部操作。
3. **会话内容**。优先同工作项摘要与近期授权事件。摘要过期时按事件序列重建，去掉重复指令、进度噪声和其他工作项消息。Thread 含多个工作项时，无法确定归属的共享摘要不注入。只有 Thread 而无 Task 时可恢复草稿和问答，不能推断已批准。
4. **补充信息**。按需调用项目范围内已批准的 memory、chain recall 和资料读取。关闭记忆、索引丢失或召回超时不影响核心目标定位。记忆不能生成审批、修改目标或选择工作区。
5. **供应商会话**。只有主体、项目、工作项、模型供应商、执行器、权限范围和基线兼容才尝试原生恢复。缺失、模型切换或过期时直接使用以上数据构造新请求。沿用 ContextBudget、ThreadContextBuilder、JIT 精简机制，优先保留目标、限制、验收、未决事项和本轮指令。关键项仍超限时分段或澄清，不能截掉权限限制。

agy 现有失败回退需收窄到明确的会话不可用且尚无工具副作用。只允许一次。若已产生文件变化、外部调用状态未知、取消、超时、预算耗尽或权限拒绝，先核对步骤和幂等记录，禁止整轮盲重放。direct_model 直接复用 _restore_resume_state 对已提交步骤领先 checkpoint 的处理。只有证明未发生需恢复的写操作时才允许从无检查点的初始状态进入。已变更文件不可恢复时返回 resume_artifact_missing 或 snapshot_mismatch，并保留现场。

### 5.4 路由与事务伪代码

```text
validate_event -> trusted_identity -> duplicate / fast_path
raw_intent, argument = local_intent(event)
读取授权范围与修订号
若属于控制指令或上下文依赖型请求
    resolve_target -> decide_stage
    若只需澄清、展示或选择，构造本地回复
    若需实际变更，构造带恢复目标的审批或执行请求
否则按普通新需求、检查或对话处理
只在有必要时，在事务外读取允许的资料和调用模型
_admit 依次复核事件去重、权限、范围、目标版本、状态和订阅
    若有变化，丢弃旧结果并有限重算
    同事务写事件、焦点、草稿版本、恢复引用和必要的票据
claim -> 再校验绑定、Mandate、租约与基线 -> 分配隔离工作树
执行 -> 保存项目归属、步骤和快照 -> 复核与交付再次校验
```

在 router.receive 保留原始意图，不要简单移除 transfer 条件导致绕过 requirements。新增明确的本地决策分支，检查 decision.decide 与 _admit 不会把 clarify 再转为 resume。保留现有 event → owner → subscription → thread 相关锁序；多 Thread 按稳定顺序取锁，所有写路径保持一致。扩展 _thread_revision 的比较对象，包含项目版本、草稿版本、work_focus、来源票状态和 attempt。_admit 目前部分校验位于有 thread_key 的分支，跨 Thread 和无键也必须复核。建议首次冲突后最多重算两次，仍冲突则提示刷新。禁止在持锁阶段发模型请求或执行 Git。

## 6. 分模块实施清单

| 模块 | 必做改动 | 容易漏掉的回归 |
|---|---|---|
| application/intent.py、router.py、decision.py、requirements.py | 增加原始意图和 RecoveryDecision，拆分目标解析、阶段决策、分析输入。analyze 仅消费已构造输入，移除自动全局读盘。latest 按草稿和项目限制 | 旧确认标签、取消草稿、fresh 不带上版、mixed、无 Thread、同一 Thread 多工作项 |
| application/work_items.py、infrastructure/work_items.py | 把授权过滤与候选排序分开，增加按项目查候选，检查 focus、关联、合并、别名、planning_targets 的全部入口 | cannot-link 跨项目、显式 ID 未命中禁止回退、失败空轮不能盖过有效成果 |
| application/dispatcher.py、ticket_manager.py、delivery.py、domain/mandates.py | 在建票、claim、暂停恢复、复核、交付核对相同范围。验证 resume_source 和当前 work_id 的继承关系。禁止无证据沿用 last_branch、last_conversation_id | 旧票重试、权限撤销、Worker 换机、交付目标与测试项目错配 |
| runtime/executors.py、direct_model_executor.py、workspace_snapshot.py、runtime/context/ | 新增按票解析绑定的工厂，传递固定提交、尝试目录和归属，校验覆盖来源、快照身份、哈希与预算。复用 CheckpointManager | self.repo 并发串用、reuse_existing 旧目录、reset/clean 误作用用户目录、CLI 重复执行 |
| application/memory.py、context_builder.py、runtime/jobs.py、application/tool_session.py、tools/permissions.py | Markdown、数据库记忆、上下文溢出文件、检索、工具、后台命令 cwd 与环境统一按项目和任务授权 | 全局 PROJECT_MEMORY.md、未绑定作业 cwd 退回宿主当前目录、工具越界读 |
| server.py、domain/events.py、adapters/、application/inbox.py、batching.py、batch_collector.py | 鉴权、项目映射、请求幂等、回执、分组、选择确认、历史列表统一范围 | 手工伪造 actor、Webhook 同名、乱序回执、旧客户端缺字段、CI 事件 |
| web/index.html | 新对话默认“未绑定项目”，提供新建、切换、选择任务、回原任务、明确恢复和查看阻塞原因。以服务端状态渲染 | pending、draftKey、contextKey 按项目和 Thread 隔离。切换后旧响应只更新原会话；刷新后从服务端取状态 |
| config.py、config/、启动入口、存储初始化、部署与备份脚本 | 支持新模式、迁移预览、受管卷、权限检查、跨节点注册映射、备份和恢复说明 | Docker 路径不同、Windows 长路径、SQLite 与 PostgreSQL 升级顺序、旧配置启动 |

实施时全局搜索 workspace_root、self.repo、last_conversation_id、parent_conversation_id、previous_worktree、snapshot_id、resume_source、thread_key、config.repository、PROJECT_MEMORY、verify_mandate 和 work_focus。对每处记录“已改造 / 已由上层保证 / 不涉及”的依据，特别核查后台 Watchdog、订阅、批处理、日志与下载接口。不能只覆盖网页主路径。

## 7. 迁移、灰度与回滚

1. **只读盘点**。按渠道和授权范围统计 Thread、票、草稿、活动任务、快照、记忆与可验证基线数量。输出缺失归属、跨范围冲突和活跃执行数，不输出正文或凭据。确认当前运行副本与两个实际 Git 检出的版本差异。
2. **备份与演练**。数据库、制品、项目映射和未提交工作树分别备份，在临时环境做恢复。SQLite 与 PostgreSQL 都要覆盖。升级前暂停新领取，等待运行任务完成或安全检查点，不能直接终止有未确认副作用的进程。
3. **增量迁移**。先部署可空列、关联表、索引和兼容读取，按批次幂等回填。只有管理员确认的旧根与仓库映射、可信所有者和可验证文件来源齐备时才绑定历史票。旧 Thread 混有多个项目或基线未知时设 legacy_unresolved，允许授权只读查看，禁止自动注入、执行和交付。旧草稿不自动获批。不要把所有历史一刀切指向空项目或开发仓库。
4. **受控启用**。先在合成数据环境比较新旧路由，影子判断只使用元数据，不重复发模型请求。先启用网页测试入口，再验证飞书与 GitHub 映射，最后开放多 Worker。控制面与 Worker 必须同时支持绑定版本，旧 Worker 不领取隔离票。检查启动、备份、路径映射和服务重启后再扩面。
5. **观测**。建议记录脱敏 reason_code、恢复层级、目标类型、绑定版本、候选数量、是否读盘、是否模型调用、是否回退、冲突次数和耗时。统计无目标误建票、跨项目拒绝、会话回退成功、检查点阻塞、重复执行、审批冲突。禁记完整提示词、私聊、真实路径、密钥和原生会话令牌。
6. **回滚**。若出现串项目、错票、越权、重复执行或摘要不一致，立即停止相关写入和领取，保留受影响工作树与快照。关闭新建与自动恢复，保留受限读取和澄清。不允许回滚到自动读取全局目录的路径。新票不得被无法理解项目字段的旧版本消费。数据库默认保留增量结构，只有核对备份和新增数据后才执行恢复。复测后恢复服务。

## 8. 分阶段工作包与交付顺序

| 阶段 | 依赖 | 具体交付 | 退出条件 |
|---|---|---|---|
| A 立即修复 | 无 | 写原问题失败测试。保留 resume 意图，裸继续优先本地回答或重显草稿，未绑定手工需求禁用隐式资料。暂不开放跨 Thread 自动执行 | T01–T06，通过现有审批与异步测试。即使后续未完成也能安全上线此修复 |
| B 范围基础 | A | 双存储迁移、授权范围对象、注册表、项目绑定和草稿索引、旧数据 dry-run | T07–T11、T25，无真实配置变更 |
| C 目标与状态恢复 | B | 候选解析、选择、审批、跨 Thread 关联、版本复核、结构化审计 | T12–T17、T23。尚未改造完执行器时新项目只读 |
| D 文件与执行隔离 | B、C | 基线固定、工作树工厂、Mandate、快照、JIT、agy、作业、记忆和交付范围 | T18–T24、T28。文件不可恢复必须阻断 |
| E 渠道与界面 | B、C，写入依赖 D | 项目选择器、回执隔离、渠道映射、订阅和批处理验证 | T26–T30，旧客户端兼容 |
| F 发布验收 | A–E | 全回归、恢复演练、升级说明、双仓审查与必要 CI | 发布清单完整，无未解释失败或绕过检查 |

建议阶段 A 单独成最小补丁。B–E 新路径默认受开关保护，在隔离能力齐备前不得允许新项目执行。每阶段变更单独写 .plan 记录，未完成项与阻塞同步 Pending.md。

## 9. 可执行验收清单

测试夹具使用临时目录、临时 Git 仓库 A、B、空白仓库和独立状态目录。A、B 使用相同逻辑 repository、不同项目 ID 和独有的假标记。另建不同 repository 和两个主体、两个渠道。分别在 README、记忆、旧摘要、快照、任务输出植入不同测试标记。使用模型替身捕获完整输入和调用计数，拦截项目文件读取、Git 建树、执行器调用和外部副作用。验证数据库前后差异，不依赖回复文案猜测有无读盘。禁用真实模型、真实消息发送和真实仓库写入。

| 编号 | 操作与故障注入 | 必须断言 |
|---|---|---|
| T01 | direct_model + review 开启，全局配置指向有 README 的 A，新 web 键发送“继续” | clarify，项目文件读取、模型调用、建票、建树均为 0。无 requirements 新报告 |
| T02 | 无 thread_key、失效 Thread、新 Session 分别发送“请继续！”和 continue | 均可正常响应，无默认仓库和全局历史注入 |
| T03 | 草稿有问题，删除供应商 Session 后继续 | 同版本同问题，无模型请求，无审批或建票 |
| T04 | 草稿待确认，发送继续、错误版本、正确版本重复提交 | 前两者不执行，正确版本最多一票。read_only 不能确认 |
| T05 | 未绑定发送明确新需求，随后普通聊天和显式从头开始 | 可仅基于文字分析，不携带 A 文件、旧草稿或未授权记忆 |
| T06 | review 关闭、CI、进度、暂停、取消、恢复任务、混合指令 | 原控制流、只读限制与非确认模式不回退。新增指令不丢失 |
| T07 | 连续两次运行双存储迁移 | 数量、映射、约束一致，无重复或历史丢失 |
| T08 | 主体 U2 使用 U1 的 Thread 键、thread:ID、task_id、回执或下载引用 | 无标题、正文、路径或存在性泄露，无模型或执行调用 |
| T09 | 同主体、同 repository、不同项目，使用 A 焦点或别名进入 B | 无跨项目 focus、关联、合并、候选、记忆或交付 |
| T10 | 两个请求同时创建同一受管项目，模拟 Git 初始化中断 | 一份可复用记录，成功时空 HEAD 可建树，无远端，失败时不可执行 |
| T11 | 伪造路径、根目录子目录、junction、链接、目录逃逸及注册项替换 | 创建或读写前拒绝，根外标记不出现在任何输入 |
| T12 | 同 Thread 一项工作多轮，末轮为空失败，前轮有快照 | 按 work_id 去重，保留已核验成果。需要选择时清楚标注，不能静默回退丢变更 |
| T13 | 新 Thread 有唯一授权候选，无明确 ID | 先确认关联。选择后恢复原 work_id，原 Thread 保留 |
| T14 | 多候选、明确编号与焦点冲突、显式无效编号 | 多候选不自动选最近。合法编号优先，无效编号不退到焦点 |
| T15 | waiting、running、pausing、paused、blocked、已取消和待复核轮流测试 | 用实际枚举映射第 5.2 节。无重复派单或暗中恢复写入 |
| T16 | “继续 <ID>，增加导出测试”且已有批准报告 | 保留追加文本并生成修订审批，旧版本不能授权新增范围 |
| T17 | 选择过期、重复点击、并发变更目标、切换项目或撤权 | 复核阻止旧选择，重放幂等，无跨范围结果写回 |
| T18 | 两个 Worker 并发运行 A、B，切换全局目录或移动 HEAD | 固定提交与工作树互不串用，基线不可得则阻塞 |
| T19 | agy 原生会话失效、模型切换、执行发生副作用后失败 | 仅安全会话错误最多补一次；模型切换冷启动；副作用未知不重放 |
| T20 | direct_model 重启、无 Session、最新步骤领先 checkpoint | 使用已验证步骤和预算，游标无重复，旧租约不能回写 |
| T21 | 旧工作树删除但可信快照存在，含新增、删除和空文件 | 在新工作树精确恢复，校验摘要，旧项目不受影响 |
| T22 | 快照损坏、错误项目、归属不明、预算丢失、旧树及快照均缺失 | 返回明确阻塞，允许查看进度，无空白重做、无越权写 |
| T23 | 修改审批后项目绑定、撤销权限、旧 Worker 尝试领取或交付 | 建票、领取、恢复与交付各自拒绝过期范围 |
| T24 | 插入超长历史、污染 Thread 摘要、关闭记忆、召回超时 | 目标、审批限制、未决条件保留，无其他工作项标记，不因缺少可选记忆丢目标 |
| T25 | 旧库混合项目、旧草稿、未知基线、活动票迁移及回滚 | 不自动绑定空白项目或开发仓库，不丢记录，旧 Worker 不领新票 |
| T26 | 网页 A 发消息后切 B，回执逆序、刷新、网络重发 | 结果只归原上下文，回执可查，重复请求不建新票 |
| T27 | 飞书不同群、GitHub 身份映射、Webhook 和轮询、批处理、订阅并发 | 保留渠道授权和去重，无跨群数据，控制指令不被合并 |
| T28 | 后台作业 cwd、工具读写、Markdown 记忆、日志、制品下载、审批交付 | 所有旁路遵守相同项目绑定，不回退宿主目录或全局记忆 |
| T29 | 同来源同 external_id 更换项目或请求正文 | 按冲突处理，不误复用旧结果。原请求重发仍幂等 |
| T30 | 重启服务并清空浏览器本地状态和供应商会话，保留数据库和制品 | 通过授权项目选择和任务确认找回原工作、阶段、审批和成果，无需原 Session |

### 建议测试位置与命令

新增 tests/test_recovery_routing.py、test_project_scope.py、test_workspace_binding.py、test_project_migration.py、test_resume_safety.py。扩展 test_acceptance_review.py、test_async_intake.py、test_agy_executor.py、test_direct_model_executor.py、test_jit_context.py、test_subscription_wiring.py、test_feishu.py、test_github_and_notifications.py、test_dashboard.cjs。按实际仓库的 AGENTS.md 包装以下命令，在项目根运行。

```text
python -B -m unittest discover -s tests -p test_recovery_routing.py
python -B -m unittest discover -s tests -p test_project_scope.py
python -B -m unittest discover -s tests -p test_workspace_binding.py
python -B -m unittest discover -s tests -p test_project_migration.py
python -B -m unittest discover -s tests -p test_resume_safety.py
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

另在隔离 PostgreSQL 测试库实跑迁移、锁竞争、幂等、领取与重启恢复。记录后端及连接成功证据，不能用 SQLite 测试或跳过项替代。按仓库 CI 矩阵验证 Windows、Linux、支持的 Python 版本及 Docker。故障注入至少覆盖入库前、建票后领取前、文件写入后检查点前、步骤提交后检查点前、回执发送前。输出用例 ID、断言、结果、跳过原因及脱敏证据。

## 10. 接手方交付检查

- [ ] 给出故障前后路由证据和测试计数，重点是 T01、T03、T19、T22、T30。
- [ ] 提供数据结构差异、升级预览、项目注册示例、权限矩阵、备份恢复和回滚步骤。说明哪些路径仍只支持单用户，哪些测试未实际完成。
- [ ] 不改真实用户配置，不操作真实开发仓库作为测试夹具。实际切换前展示受影响入口、旧任务清单统计及恢复办法。
- [ ] 遵循 AGENTS.md。核对运行目录和实际 Git 检出，保留未提交的无关变更。实施时按模板独立记录，及时更新 Pending.md。私有和公共仓库独立审查、独立历史，内部计划和本机配置不进入公共仓库。
- [ ] 实施完成后按项目规定安装并核验钩子，用 scripts/push_both.py 在任一推送前完成双边历史和暂存区检查。任一检查失败均停止上传，脱敏记录阻塞。两边必要 CI 成功后分别报告分支和提交号。
- [ ] 最终演示三条用户路径：空白“继续”只澄清；已有草稿跨重启重显原版；已授权任务在无 Session 且原工作树丢失时从可信快照恢复，快照不可信时安全停止。
