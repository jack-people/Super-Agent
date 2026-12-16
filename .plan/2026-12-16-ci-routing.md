# 按变更范围运行 GitHub Actions

日期：2026-12-16

## 一、为什么要改

只改 README 也会启动四组系统与 Python 版本测试和 Docker 构建，密钥扫描还会重复执行。

## 二、怎么改

保留 push 和 pull_request 入口。先在 checks 中统一执行全历史和索引密钥检查，然后根据 Git 差异选择任务。两个仓库共用 scripts/ci_changes.py，由 Git 识别项目目录前缀。

| 变更 | 密钥检查之外的任务 |
| --- | --- |
| Pending.md、.plan/ | 无 |
| 普通 Markdown | 检查改动文档中的仓库内文件与图片链接，不访问外部 URL，不检查页内锚点 |
| web/、前端契约测试 | Node.js 控制台与四组 HTTP 集成测试 |
| Docker、Compose | Docker 部署、控制台、数据库 |
| 安装脚本、安装清单 | Windows 和 Linux 安装与打包、Docker |
| Python、工作流、其他项目内文件或无法确定基线 | 完整运行原测试矩阵与 Docker |

多类改动合并执行，完整回归已含前端检查。重命名按旧路径与新路径计入。首次推送和无法取得旧提交时保守执行完整测试。保留两个仓库各自的工作目录。推送前的本地密钥防护不变。

## 三、这次改的依据

按用户确认的分类策略调整。验证覆盖双仓路径、push 与 PR 差异、混合改动、文档链接和缺失基线。可运行 python -B -m unittest discover -s tests -p test_ci_changes.py 复测。链接检查使用 markdown-it-py 4.x。
