# 安装与部署

## 常用入口

在项目根目录运行下列命令。备份和恢复会要求交互确认，恢复测试只能使用以 `_restore_test` 结尾的空库。

| 操作 | 命令或路径 |
| --- | --- |
| 查看执行器和消息渠道配置 | [配置模板索引](../config/README.md) |
| 使用本机 PostgreSQL 启动（默认） | `.\run.ps1` |
| 使用 SQLite 启动 | `.\run.ps1 -Database sqlite` |
| 给当前运行环境安装项目和 PostgreSQL 驱动 | `.\install.ps1 -Extras postgres -CurrentRuntime` |
| 备份数据库和工作区 | `.\scripts\backup\backup-all.ps1` |
| 验证 PostgreSQL 备份 | `.\scripts\backup\restore-postgres-test.ps1 -BackupFile <备份路径> -TargetDatabase super_agent_restore_test` |
| 单独备份 SQLite | `python scripts/backup/backup_sqlite.py --destination backups/manual.sqlite` |


## 下载

在公共仓库点击 Code → Download ZIP 并解压，或运行下面的命令。所有安装命令均在解压后的项目目录执行。

```sh
git clone https://github.com/jack-people/Super-Agent.git
cd Super-Agent
```

## Windows

安装 Python 3.10 或以上版本并启用 PATH，然后在 PowerShell 执行。

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
.\run.ps1
```

安装脚本建立 .venv 并安装项目；Git 克隆会自动启用推送前密钥检查钩子，run.ps1 优先使用该环境。打开终端打印的 Dashboard 登录链接，默认网页端口为 8765，默认状态目录为 log。run.ps1 默认使用本机 PostgreSQL；密码通过 `PGPASSWORD` 环境变量或项目根目录的 `.env.local`、`.env` 文件提供，脚本不会交互询问密码。需要 SQLite 时使用 `.\run.ps1 -Database sqlite`，SQLite 数据库位于 log/super-agent.sqlite。

需要 PostgreSQL 或 OpenSandbox 驱动时，安装对应的可选依赖。

```powershell
.\install.ps1 -Extras "postgres,opensandbox"
```

如果系统限制执行本地 PowerShell 脚本，可在当前终端使用上面的单次 ExecutionPolicy 参数启动脚本。无需修改系统策略。

## Linux / macOS

安装 Python 3.10 或以上版本以及 venv 支持。Debian/Ubuntu 可用 sudo apt install python3-venv 安装 venv 支持。

```sh
sh install.sh
.venv/bin/python -m super_agent
```

Git 克隆运行 install.sh 时也会自动启用推送前密钥检查钩子。ZIP 解压目录会提示跳过钩子安装，不影响应用安装；已有自定义钩子时会保留并明确报错，集成方式见 [推送安全说明](push-security.md)。

安装可选依赖可运行 sh install.sh postgres,opensandbox。基础安装包含 FastAPI、Pydantic 和 Uvicorn。

## Web 入口与回退

默认在 `127.0.0.1:8765` 启动。安装后的 `auto` 优先运行 FastAPI，直接从缺少 Web 依赖的源码环境启动时沿用旧入口。启动信息中的 `Web` 显示实际选择。独立 Worker 不启动 HTTP 服务。

[对外 API v1](api-v1.md) 默认关闭。配置 `api_v1_port` 或使用 `python -m super_agent --api-v1-port 8766` 开启独立的本机端口。使用专门的服务账号与项目授权。控制台令牌不能访问 v1。

| 入口 | Windows | Python |
| --- | --- | --- |
| 强制 FastAPI，缺依赖即报错 | `./run.ps1 -WebBackend fastapi` | `python -m super_agent --web-backend fastapi` |
| 回退到旧 HTTP 入口 | `./run.ps1 -WebBackend legacy` | `python -m super_agent --web-backend legacy` |

也可设置 `SUPER_AGENT_WEB_BACKEND`，命令行参数优先。切换前停止当前实例，沿用相同配置、数据库和状态目录。切换不需要迁移数据或重发消息。使用 `--port 0` 时以终端显示的实际端口为准。

参见[内部接口兼容清单](internal-http-routes.md)。在本机回环监听时，登录后或携带 API 令牌可读取 `/openapi.json`。不开放交互调试页面和对外 v1 服务。

## Windows 启动时自动准备配套服务

`run.ps1` 是唯一的启动脚本，默认 `-Database postgres`。使用 `run.ps1 -Database sqlite` 可在本次运行忽略环境中的数据库连接。PostgreSQL 密码只从环境读取：优先使用调用环境中的 `PGPASSWORD`，缺失时依次读取项目根目录的 `.env.local` 和 `.env`（已存在的环境变量不会被覆盖）。密码也可直接写在 `SUPER_AGENT_DATABASE_URL` 中；该变量未设置时使用本机 `postgresql://super_agent_app@127.0.0.1:8001/super_agent`。缺少密码时脚本会在启动前明确报错。

需要为当前运行环境补装项目和 PostgreSQL 依赖时，执行 `install.ps1 -Extras postgres -CurrentRuntime`。默认安装仍使用项目虚拟环境。

再次执行 `run.ps1` 会**重启同一状态目录、同一角色的 Super-Agent 主服务**。脚本先检查配置、状态锁和目标端口。端口由无关进程监听时会报告 PID 并中止。确认数据库和配套服务就绪后，脚本再核对原主进程及其飞书接收器，等待它们退出并检查锁与端口，最后按这次的参数启动。只改 `-Port` 仍会重启同一主服务。要保留两个独立实例，请分别指定不同的 `-StateDir` 和 `-Port`，并隔离各自的数据和集成配置。

新版会收到本机会话内的退出信号，按正常流程关闭。等待超过 `-ServiceTimeout`（默认 120 秒）时脚本会停止启动，等原进程退出后可重试。**首次重启不支持退出信号的旧版本会直接结束已核实的旧进程**，可能中断任务，建议先确认任务已完成。无需手动删除 `host.lock` 或 `feishu.lock`。单独运行的 `worker` 不参与主服务重启。

配套服务的启动检查如下。

- PostgreSQL 使用本机连接地址且端口尚未监听时，尝试启动指定的 Windows 服务，再等待端口就绪，并用 `psql` 验证账号和密码。
- 本机 OpenSandbox 配置会检查 Docker Engine，必要时启动已安装的 Docker Desktop 并等待。
- OpenSandbox Server 尚未运行时，使用现有 ~/.sandbox.toml 隐藏启动，等待带认证的 /sandboxes 接口返回正常。
- 已就绪的 PostgreSQL、Docker 和 OpenSandbox 直接复用。模拟配置与 SQLite 不会额外启动相应服务。远程沙箱进行 API 检查，远程或复杂 PostgreSQL 配置交由数据库驱动在应用初始化时解析和验证。远端服务由对应主机管理。
- 服务启动失败、认证失败或等待超时，会在应用接收任务前报错。OpenSandbox 启动日志保存在状态目录的 service-logs 下。

首次使用需已安装并配置对应服务。沙箱运行时优先使用本机独立的 Super-Agent/opensandbox-server 虚拟环境，也可通过 SandboxPython 参数指定；若未找到独立运行时，会尝试项目 Python。该运行时需安装 opensandbox-server==1.3.0。

```powershell
.\run.ps1 -ServiceTimeout 180
.\run.ps1 -Database sqlite -Config config.local.json -SandboxPython 'C:\path\to\server-env\Scripts\python.exe'
```

PostgreSQL 密码可以放在 `.env.local` 中（该文件已被 `.gitignore` 忽略，不要提交）：

```text
PGPASSWORD=你的数据库密码
```

PostgresService 参数默认 postgresql-x64-19，可按实际服务名修改。启动 Windows 数据库服务需要对应权限；权限不足时，在有服务管理权限的终端运行启动脚本。

## Python 安装包

源码目录内可以运行 python -m pip install .，安装后使用 super-agent 命令启动。离线分发时，在联网构建环境运行下面的命令生成 wheel。

```sh
python -m pip wheel --no-deps --wheel-dir dist .
```

将 dist 中的 .whl 文件复制到目标机器，用 python -m pip install 文件路径 安装。离线部署需同时准备 Web 依赖及所需的可选集成依赖。wheel 包含网页资源，可从任意工作目录启动。

服务默认在当前工作目录创建 log 作为状态目录；首次以默认目录启动时，会从旧 data 目录一次性导入数据库、收件箱、通知、执行器模式与快照，历史 Git 工作树仍留在原处。项目根目录的 config.local.json 会被 run.ps1 自动作为 --config 传入；也可通过 --state-dir 和 --config 显式指定其它位置。已有实例若以 --state-dir data 启动，会继续使用 data，不会自动迁移。

## Docker Compose

需要运行中的 Docker Engine 或 Docker Desktop，以及 Docker Compose。

```sh
docker compose up -d --build
docker compose logs app
```

打开日志中的 Dashboard 链接。默认映射到本机 127.0.0.1:8765。镜像以非 root 用户运行，SQLite、任务状态与模式选择保存在 agent-data 命名卷。

```sh
docker compose ps
docker compose stop
docker compose start
docker compose down
```

down 会移除容器，数据卷保留。更新代码后重新执行 up -d --build。

应用监听端口与浏览器 URL 端口需要一致。更换端口时，同时修改 Compose 的 ports 和应用 command 中的 --port 参数，以及健康检查请求地址。

## Compose 与 PostgreSQL

先设置 POSTGRES_PASSWORD 环境变量，然后合并 PostgreSQL 部署配置。

PowerShell 可以通过交互输入设置当前终端变量。

```powershell
$credential = Get-Credential -UserName super_agent_app -Message '设置部署数据库密码'
$env:POSTGRES_PASSWORD = $credential.GetNetworkCredential().Password
docker compose -f compose.yaml -f compose.postgres.yaml up -d --build
```

Linux/macOS 可使用 read -r -s POSTGRES_PASSWORD 交互输入后 export POSTGRES_PASSWORD，再执行同样的 compose 命令。

PostgreSQL 部署将数据库存入 postgres-data 命名卷，应用状态继续存入 agent-data。数据库默认仅在 Compose 网络内使用。查看日志中的 Dashboard 链接，网页「数据库」应显示 PostgreSQL。

## 配置真实执行器

从[配置模板目录](../config/README.md)选择模板，复制为 config.local.json，配置目标 Git 仓库、授权账号与执行命令。使用 install.ps1 或 install.sh 的可选依赖参数安装所需 SDK，然后启动应用。

Compose 中启用真实执行器还需挂载配置文件与目标 Git 仓库，并按配置传入环境变量。OpenSandbox 的服务、镜像、网络与目标工作区需要单独配置；初次部署建议先验证默认模拟运行。

使用 Aider 时，执行器会在容器内建立临时 Git 源码索引，使仓库地图可以发现文件。宿主 Git 元数据不会传入容器，临时索引和地图缓存不会同步回项目，自动提交保持关闭。兼容旧配置中的 --no-git 参数。具备写入权限的 Aider 任务如果没有文件变更，会标记为 blocked 并要求检查日志和任务上下文；只读检查仍可正常完成。继续已有任务时，应在原话题回复并明确源码路径，新的话题不会自动绑定其他话题中的任务。

## 运行检查

- 网页无法连接时，查看启动终端或 docker compose logs app，确认端口可用。
- 缺少 Python 时，安装 Python 3.10 或以上并重新打开终端。
- 缺少 psycopg 或 opensandbox 时，在项目虚拟环境中安装对应可选依赖。
- 从启动终端或 `GET /api/status` 确认实际执行模式。已有状态目录优先沿用保存的模式。
- 服务重启后状态应保留。迁移部署时，需要备份应用数据卷以及使用中的 PostgreSQL 数据库。
