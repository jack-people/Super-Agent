# Super-Agent 使用指南

Super-Agent 将网页对话、任务调度、隔离执行与持久化状态连接起来。当前版本为 0.6.0，处于早期开发阶段。

完整的 Windows/Linux 安装脚本、Docker 与 PostgreSQL 部署步骤见 [安装部署指南](installation.md)。

## 启动体验

安装 Python 3.10 或以上版本，在仓库根目录执行下面的命令。

```sh
python -m super_agent --config config/default.example.json
```

打开终端输出的 Dashboard 链接，以默认 local-user 身份发送任务。默认模拟执行用于体验事件路由和任务闭环。

## 配置真实执行器

从[模板目录](../config/README.md)中选择一个 JSON 文件，将它复制为根目录的 config.local.json，填写仓库名称、操作者白名单、目标 Git 工作区和执行命令。OpenSandbox 还需要安装 Python SDK、运行沙箱服务并准备执行镜像。

运行 `python -m super_agent --config config.local.json` 后，通过终端确认实际执行模式。已有状态目录优先沿用保存的模式。仅在可信单用户环境可设置 `local_dashboard_access` 为 `true`，在回环地址直接打开面板。本机其他进程也能操作任务，请勿转发端口。

模式会保存在状态目录。分离运行的 control-plane 和 worker 使用各自的启动配置。

## 数据库

默认使用 log/super-agent.sqlite。使用 PostgreSQL 时，执行 `pip install ".[postgres]"` 安装驱动，再通过 SUPER_AGENT_DATABASE_URL 环境变量配置连接地址。

数据库相关 PowerShell 工具默认连接 8001 端口，客户端目录为 D:\PostgreSQL\19\bin，请按实际安装环境修改。应用网页端口默认为 8765。

## 验证

```sh
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

可选服务需要额外配置，具体示例见仓库根目录的配置模板。将凭证放入环境变量，并在使用真实执行器前审查权限配置。
