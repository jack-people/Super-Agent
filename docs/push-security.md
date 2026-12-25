# 推送前密钥检查

新克隆后运行 install.ps1 或 install.sh，会在项目虚拟环境安装完成后自动启用 Git pre-push 钩子。两个仓库各自安装，重复运行可更新本项目管理的钩子。安装只写入本地 Git 设置和钩子，不保存密钥。

已有自定义 pre-push 或 core.hooksPath 时，保留现有配置并停止安装流程，提示手动集成。ZIP 解压目录会提示跳过；放在其它仓库里的 ZIP 目录也会保留父仓库钩子。

```sh
python scripts/install_push_guard.py --repo /path/to/checkout --secrets-dir /path/to/local-settings
```

secrets-dir 指向存放本机 config.local.json 或 .env.local 的目录。路径只保存在本地 Git 配置中。普通 git push 会先运行检查器。新建检出运行项目安装脚本即可启用，也可以使用上述命令单独安装。

推送检查也拦截本机的 `.codex/`、`auth.json`、`models_cache.json`、`model-settings.json`、`model-library.json` 和 `model-keys/`。模型连接信息留在服务状态目录，密钥文件留在运行服务的用户目录。请勿把密钥复制到模型名称、文档或测试数据里。

## 同步推送

完成提交后，在任一包含本工具的项目目录运行下面的命令。private 指向 Agent 仓库根目录，public 指向 Super-Agent 仓库根目录。

```sh
python scripts/push_both.py --private /path/to/Agent --public /path/to/Super-Agent --secrets-dir /path/to/local-settings
```

工具检查两个 origin 地址与当前分支，先扫描两边，再开始推送。任何一边扫描失败，两边都停止上传。每次实际推送时，Git 钩子再次扫描实际推送的引用。网络或权限错误导致第二边上传失败时，需要解决错误后补推；工具会停止并提示。

## 检查范围

扫描完整待上传提交历史和暂存区，包括历史中已删除的文件、提交与标签说明、文件名。与本机可读取的凭据精确比对，并检查常见 API Key、访问令牌、私钥、凭据 URL 和本地配置文件。新分支也检查完整历史；浅克隆需要先运行 git fetch --unshallow。

命中时只显示文件路径、行号、类别和 Git 对象编号。不会输出密钥或附近文本。实际凭据命中始终阻止上传。特定现有脱敏测试的虚构值使用文件路径与精确哈希限定例外。

检查报错也会阻止推送。不要使用 --no-verify 绕过，也不要将真实密钥加入例外。若历史中出现真实凭据，应先停止推送并通知维护者，再处理涉及的提交。

GitHub CI 另运行历史扫描，作为远端补充检查。CI 无法读取开发者本机的凭据，推送前的本地检查仍需执行。

## GitHub Actions 如何选择检查

独立发布仓库每次推送和拉取请求都会先做密钥检查。日常回归使用 Ubuntu 和 Python 3.12，先运行固定的快速用例，再运行[分流脚本](../scripts/ci_changes.py)选中的相关测试。两批 Python 测试按模块去重。

| 改动范围 | 附加检查 |
| --- | --- |
| README 与其他 Markdown | 校验改动文档中的仓库内链接和图片 |
| Python 源码 | 按功能映射、同名测试和直接导入关系选取相关测试模块 |
| Python 测试 | 运行新增或修改的测试模块。共享辅助文件按导入和功能映射选择关联模块 |
| `web/`、控制台脚本或 HTTP 服务 | Node.js 控制台场景和相关 HTTP 集成测试 |
| Windows 启动脚本和服务测试 | Windows 服务启动场景及相关 Python 用例 |
| Dockerfile、Compose、`docker/`、`.dockerignore` | 构建并启动 Docker 服务，检查控制台和数据库 |
| 安装、打包或依赖配置 | Windows 和 Linux 安装、推送钩子、打包与启动检查，以及 Docker 检查 |
| 工作流和 CI 脚本 | 分流、计时与推送保护测试 |

变更跨多个范围时取并集。重命名会检查新旧两条路径。没有可用的 Git 基线时补跑一组集成测试和控制台场景。未分类的根目录文件也会补跑集成测试。`Pending.md` 和 `.plan/` 不增加专项检查。添加新功能时请同步维护功能映射和[分流测试](../tests/test_ci_changes.py)。

### 全量回归

独立发布仓库每天北京时间 03:17（UTC 19:17）计划运行全量回归，也可以在 **Actions → CI → Run workflow** 手动运行。只配置了手动入口的仓库沿用手动触发。全量任务覆盖 Ubuntu 和 Windows 上的 Python 3.10 与 3.12，执行完整的 Python 测试发现、控制台测试、安装与打包验证，并运行 Windows 服务测试和 Docker 部署检查。

### 查看每条测试的耗时

在 Actions 运行摘要中查看每组最慢的 15 条用例和失败列表。从 **Artifacts** 下载对应系统、版本和运行批次的 `timings-*`，其中的 `test-times.csv` 按耗时降序列出每条用例的分组、名称、状态和秒数，保留 14 天。即使测试失败也会尝试汇总和上传已执行的用例。

Python 按 `unittest` 测试方法统计，包含单例的准备、子测试、清理和收尾。前端和 Windows 服务按具名场景统计。下载依赖、启动运行器和构建镜像的耗时在各自的 Actions 步骤中查看。
