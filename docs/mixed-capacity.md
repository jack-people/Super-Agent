# 使用历史仓库验证混合任务容量

[6A 隔离压测](capacity-drill.md)支持真实历史、用户接口和本地进程执行器。测试会在临时目录创建独立 PostgreSQL 同步主备、2 个 API、1 个协调器和指定数量的 Worker。无需生产连接地址、远程仓库或模型凭证。

## 准备与执行

准备可信的本地独立 Git 检出，包含至少两个提交和可由当前 Python 解释器解析的 Python 源文件。使用其 HEAD 可达历史，不包含未提交的内容。树仅允许普通文件，不包含链接、子模块或根目录 capacity_example.py。为控制负载，限制至 1900 个文件、15 MiB 源码。还须满足当前[工作树指纹](worktree-lifecycle.md)、快照和路径上限。完整快照内容限制为 10,000,000 字节，Windows 换行和目录数量也会影响结果。建议选择约 5 至 8 MiB 以内的常用项目，确保临时磁盘余量充足。只使用允许复制到临时机器上的代码和历史。

在安装 PostgreSQL 服务器工具及项目依赖的普通账户下执行。各轮分别运行，避免同机跑其他压力测试。输出文件必须是新文件。

```powershell
$env:SUPER_AGENT_TEST_PG_BIN = '你的 PostgreSQL bin 目录'
$history = '可信的本地 Git 检出根目录'
python -B -m tests.capacity_drill --history $history --steady-seconds 30 --rate 0.5 --worker-processes 2 --slots 2 --output smoke-history.jsonl
python -B -m tests.capacity_drill --history $history --steady-seconds 120 --rate 0.5 --worker-processes 2 --slots 2 --projects 1 --output single.jsonl
python -B -m tests.capacity_drill --history $history --steady-seconds 120 --rate 0.5 --worker-processes 2 --slots 2 --projects 3 --spikes --output mixed.jsonl
python -B -m tests.capacity_drill --history $history --steady-seconds 120 --rate 0.5 --worker-processes 4 --slots 2 --projects 3 --output scale.jsonl
python -B -m tests.capacity_drill --history $history --steady-seconds 600 --rate 0.25 --worker-processes 2 --slots 2 --output hold.jsonl
python -B -m tests.capacity_report mixed.jsonl
```

默认 3 个项目。每个项目是一份独立的完整本地历史副本，使用相同版本便于控制变量。在每个副本中添加受控的数量汇总代码，使用命令行进程执行器检出到任务自己的工作树。不在源仓库登记工作树，不执行源仓库里的应用或测试脚本。若需在不同机器比较，先核对 history 记录中源码提交、文件数、Git 树大小与环境、进程和槽数。

## 测量内容

- 以独立时钟投递。可选每秒 0.2、0.25、0.5、1、2 个，固定窗口内需为整数个任务，最多 600 个。每十个任务含六次只读检查、三次修改、一次长修改。只读和普通修改分析至多 12 个实际 Python 文件。修改会改写受控的跟踪文件。长任务分析全部 Python 语法树并在子进程等待 24 秒，覆盖默认心跳租期。每次运行 100 个固定检查。模型替身仅模拟 100 毫秒调用和固定用量，账本预留、结算、Token 及对账走正常路径。
- 核对事件、授权项目、回执、任务、执行分配、报告、完整快照、通知和预算。核验本地可编辑文件与 ZIP、快照归属和摘要。核对 Git 实际登记、临时分支和源码基线。只读须全部回收，代码改动须全部保留。测试结束只销毁本轮临时环境。人工中断可能留有临时副本，请按本机数据保留要求处理。
- 每秒采样队列，每 30 秒写入检查点。按任务类型和项目统计排队、执行及入库至通知延迟。记录停止投递后的交付排空、等到本地导出出现的额外时间和最终维护收尾，避免混淆。工作树、管理目录、快照、报告和本地导出按逻辑字节计，不包含数据库、日志、源仓库及文件系统分配开销。进程内 CPU 不含 Git 和数据库子进程。单进程峰值不等于整机峰值。
- 混合窗口后分别并发 32 路查询同一任务与不同任务。开启 `--spikes` 后，再测试单客户端单项目、多客户端单项目、多客户端多项目的 32 路只读检查提交。报告单列第一轮受理、原因和成功延迟。只对突发提交的 429 原键按 Retry-After 退避并串行重试，最多三轮。重放已完成请求必须指向原回执。检查读健康及既有任务可查询。
- HTTP 的并发、速率、待处理队列拒绝保留原汇总计数，增加后缀区分 listener、global、client、project 等适用范围。同一次拒绝只选择一个具体原因。前两类限制按 API 进程和操作独立执行，数据库队列容量按事务检查。自动导出遇到暂时性文件占用，最多退避两次，每次重新验证授权和摘要，使用同一版本目录。export_retries、export_failures 为当前进程计数。失败后从验收面板重试导出，无需重新执行任务。

## 容量判读

### 归档对照

为上面的历史仓库命令添加 `--archive` 并指定新的输出文件，在隔离环境启用[项目归档与按需恢复](delivery-storage.md)。对照组使用原始自动导出，归档组两个 Worker 共享同一临时资产目录。每个项目有 128 MiB 归档额度，工作树保留期设为零、保留最近一棵，仍遵守 Worker 的宽限期。未启用副本额度。整个实验不接触生产配置。

归档组按每个项目核对唯一内容、版本清单、工作树与分支，交付后从另一个应用实例的读取组件调用交付恢复操作，逐笔核对恢复的 ZIP 摘要与修改文件。输出中 recovery 的副本用量和恢复耗时单列，不计入持续保留量或任务交付延迟。执行 `python -B -m tests.capacity_report 文件名.jsonl` 可检查任务、版本、恢复和保留数。测试结束统一清理本轮临时目录。

### 结果解释

以相同任务组合、相同代码版本下的队列趋势、排空、尾延迟和逐笔一致性共同判断。小样本 p95 接近最慢值。短时间无拒绝不能证明长期可持续。若加 Worker 后等锁、磁盘或进程资源显著上升，先分散仓库负载并测量存储增长。按未清理的修改数估算工作树、完整快照和本地导出的总占用，为保留策略、备份和回滚预留空间。不可据此删除已交付、已修改或可恢复的工作区。

评估 Redis 时对比热点和分散读取的数据库占用与分布式配额需求。评估独立消息队列时区分路由待处理和执行槽饱和。评估容器编排时还要验证跨主机部署、回滚耗时、故障恢复和成本。此测试不覆盖真实提供商吞吐、多节点存储延迟或生产数据规模。
