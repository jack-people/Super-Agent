# 即时上下文管理：离线回放对照（2026-12-15）

状态：**仅离线回放**。本文件记录可重复的同一驱动对照，不代表真实模型调用或真实账单。功能开关 `context_management_enabled` 默认关闭；真实付费调用需另行授权。

## 运行命令

从项目根目录运行，全部使用离线回放驱动，不传付费参数：

```powershell
python -B scripts/benchmark_worker_tools.py
python -B scripts/benchmark_worker_tools.py --jit
python -B scripts/benchmark_worker_tools.py --suite jit
python -B scripts/benchmark_worker_tools.py --suite jit --jit
python -B -m unittest discover -s tests -p "test_jit_context.py"
```

`core` 四样本与原基线完全一致；`jit` 四样本固定为短任务、跨文件修改、长上下文、中途改需求。两个套件在关闭/启用时使用同一文件集、同一策略驱动、同一顺序和同一预算。新增的 `estimated_input_tokens` 由项目既有字符/Token 估算器在每次请求前计算，包含消息和工具定义；`input_bytes` 是驱动序列化请求体的 UTF-8 字节数，**不能当作 Token 或费用**。

## 汇总

| 运行 | 样本 | 通过 | 累计输入字节 | 估算输入 Token | 工具配对完整 |
|---|---|---:|---:|---:|---|
| 改动前 core（基线） | 4 | 4/4 | 105,658 | 未统计 | 未统计 |
| 改动后 core，开关关闭 | 4 | 4/4 | 105,658 | 未统计 | 未统计 |
| 改动后 core，开关启用 | 4 | 4/4 | 149,488 | 35,426 | 4/4 |
| jit 样本，开关关闭 | 4 | 4/4 | 150,745 | 未统计 | 未统计 |
| jit 样本，开关启用 | 4 | 4/4 | 182,794 | 44,042 | 4/4 |

改动前后关闭路径的字节数逐样本相同，说明默认路径没有改变。启用后两组样本都通过，且每次多工具调用都有唯一结果 ID；长上下文样本的超长用户载荷被移到带版本的任务引用后仍保留约束前缀。

## 判定

- 必要约束保留、协议完整、工具配对、状态隔离、过期写入拒绝、恢复检查点与权限拒绝：见 `tests/test_jit_context.py` 的 A01–A16，全部通过。
- 成功率：本组离线样本关闭与启用均为 100%（8/8 各一组）。这不是真实任务成功率。
- 长任务累计输入 Token 期望下降 40%、重复读取期望下降 30%：**未达到、未实测**。本组小样本启用后请求体字节数反而增加，主要来自 7 个新增受控工具定义和结构化状态投影；估算 Token 只有启用侧采集，关闭侧没有同口径数值，不能计算下降比例。第三方可用原始 JSON 重算，但不得把字节数改称为 Token。
- 成本、缓存命中、输出 Token、中位数与 P95：**待验证**，需要同一模型、同一沙箱镜像、共享额度账本和付费授权。
- 保留失败样本，未通过提前中断降低统计成本；本轮没有失败样本。

原始脱敏结果保存在本机 `out/jit-context/*.json`（不随代码提交）；文件名分别为 `baseline-before.json`、`baseline-after-core-off.json`、`after-core-on.json`、`jit-suite-off.json`、`jit-suite-on.json`。
