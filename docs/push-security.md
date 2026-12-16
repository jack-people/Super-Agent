# 推送前密钥检查

新克隆后运行 install.ps1 或 install.sh，会在项目虚拟环境安装完成后自动启用 Git pre-push 钩子。两个仓库各自安装，重复运行可更新本项目管理的钩子。安装只写入本地 Git 设置和钩子，不保存密钥。

已有自定义 pre-push 或 core.hooksPath 时，保留现有配置并停止安装流程，提示手动集成。ZIP 解压目录会提示跳过；放在其它仓库里的 ZIP 目录也会保留父仓库钩子。

```sh
python scripts/install_push_guard.py --repo /path/to/checkout --secrets-dir /path/to/local-settings
```

secrets-dir 指向存放本机 config.local.json 或 .env.local 的目录。路径只保存在本地 Git 配置中。普通 git push 会先运行检查器。新建检出运行项目安装脚本即可启用，也可以使用上述命令单独安装。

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

每次推送或提交拉取请求，`checks` 都先运行密钥扫描。随后[分流脚本](../scripts/ci_changes.py)比较本次提交与变更前的版本，按下表选择附加检查。

| 改动范围 | 附加检查 |
| --- | --- |
| `Pending.md`、`.plan/` | 无 |
| README 与其他 Markdown | 校验改动文档中指向仓库内文件和图片的链接，不访问外部网址，不校验页内锚点 |
| `web/`、`tests/test_dashboard.cjs` | Node.js 控制台测试及启动、侧边栏、交付和直接答复的 HTTP 集成测试 |
| Dockerfile、Compose、`docker/`、`.dockerignore` | 构建并启动 Docker 服务，检查控制台和数据库 |
| 安装脚本、`MANIFEST.in` | Windows 与 Linux 安装、打包和启动检查，以及 Docker 检查 |
| Python、工作流及未分类的项目文件 | 完整跨平台回归和 Docker 检查 |

同一次提交涉及多个范围时合并检查，完整回归已覆盖前端测试。重命名同时考虑旧路径和新路径。首次推送分支或缺少可用基线时执行完整回归。GitHub 上显示为 `Skipped` 的任务可能是分流规则主动跳过的。
