"""Run with python -m super_agent, then open the printed local URL."""
import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading

from . import __version__
from .roles import DASHBOARD, ROLES
from .core import Application, Config, UserError
from .domain.errors import DatabaseUnavailable
from .server import make_server, web_backend


def _executor_label(config: Config) -> str:
    mode = config.executor_mode
    if mode == "simulation":
        return "SIMULATION ONLY"
    if mode == "local_process":
        return "LOCAL PROCESS (UNSANDBOXED)"
    if mode == "agy_cli":
        return "AGY CLI (SANDBOXED)" if config.executor_sandbox else "AGY CLI (UNSANDBOXED)"
    if mode in ("opensandbox", "direct_model"):
        policy = config.opensandbox_network_policy
        # The default SDK adapter currently sends no model-only egress rules.
        if policy == "allow_llm_only":
            policy = "allow_llm_only requested, SDK default=allow, no egress rules"
        if mode == "direct_model":
            return f"DIRECT MODEL (OpenSandbox tools, network={policy})"
        return f"OPENSANDBOX ({policy})"
    raise UserError(f"unsupported executor mode: {mode}")


def main():
    product = f"Super-Agent {__version__}"
    parser = argparse.ArgumentParser(description=f"{product} — local Agent runtime")
    parser.add_argument("--version", action="version", version=product)
    parser.add_argument("--config", type=Path, help="optional JSON config")
    parser.add_argument("--state-dir", type=Path, default=Path("log"))
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1", help="listen address; use 0.0.0.0 inside a container")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--api-v1-port", type=int, help="enable the isolated loopback v1 API (0 selects a free port)")
    parser.add_argument("--web-backend", choices=("auto", "fastapi", "legacy"),
                        default=os.environ.get("SUPER_AGENT_WEB_BACKEND", "auto"),
                        help="use FastAPI when installed, or explicitly select the rollback listener")
    parser.add_argument("--role", choices=ROLES, default=None, help="override the configured service role")
    parser.add_argument("--standby", action="store_true", help="wait for the current PostgreSQL coordinator to leave or expire")
    parser.add_argument("--initialize-db", action="store_true", help="prepare PostgreSQL and exit without services")
    parser.add_argument("--database-url", default=os.environ.get("SUPER_AGENT_DATABASE_URL"), help="optional PostgreSQL DSN; defaults to local SQLite")
    parser.add_argument("--windows-startup-check", choices=("prepare", "recheck"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    # Do not forward the administrator credential to child processes or tools.
    admin = os.environ.pop("SUPER_AGENT_ADMIN_TOKEN", "")
    app = server = external = feishu_process = stop_event = None
    stopping = threading.Event()
    try:
        config_path = args.config
        local_config = Path("config.local.json")
        if config_path is None and local_config.is_file():
            config_path = local_config
        values = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path else {}
        if not isinstance(values, dict):
            raise UserError("config must be a JSON object")
        if args.role:
            values["runtime_role"] = args.role
        if args.api_v1_port is not None:
            values["api_v1_port"] = args.api_v1_port
        config = Config(**values)
        if not 0 <= args.port <= 65535:
            raise UserError("port must be between 0 and 65535")
        role = config.runtime_role
        if args.standby and (role != "coordinator" or args.initialize_db or
                             not (args.database_url or "").startswith(("postgresql://", "postgres://"))):
            raise UserError("--standby requires --role coordinator and PostgreSQL")
        if args.initialize_db:
            if args.windows_startup_check or not (args.database_url or "").startswith(("postgresql://", "postgres://")):
                raise UserError("--initialize-db requires PostgreSQL and runs separately from startup")
            from .infrastructure.postgres_store import PostgresStore
            try:
                PostgresStore(args.database_url, config=config).close()
            except Exception:
                raise UserError("PostgreSQL initialization failed. Check connectivity and schema permissions.") from None
            print("PostgreSQL schema ready", flush=True)
            return
        if role == "consumer" and not (args.database_url or "").startswith(("postgresql://", "postgres://")):
            raise UserError("The consumer role requires a prepared PostgreSQL database")
        if role == "api":
            if args.host != "127.0.0.1" or args.web_backend == "legacy":
                raise UserError("Standalone v1 requires loopback and FastAPI")
            if not (args.database_url or "").startswith(("postgresql://", "postgres://")):
                raise UserError("The api role requires a prepared PostgreSQL database")
            try:
                from .web_api.v1 import make_v1_server
            except ImportError:
                raise UserError("Install the Web dependencies to enable API v1") from None
            port = args.port if config.api_v1_port is None else config.api_v1_port
        if role in DASHBOARD:
            backend = web_backend(args.web_backend)
            if config.api_v1_port and config.api_v1_port == args.port:
                raise UserError("The internal and external ports must differ")
            if (backend == "fastapi" or config.api_v1_port is not None) and args.windows_startup_check != "recheck":
                try:
                    from .web_api.host import WebServer  # Validate before replacing a live host.
                    if config.api_v1_port is not None:
                        from .web_api.v1 import make_v1_server
                except ImportError:
                    if config.api_v1_port is not None:
                        raise UserError("Install the Web dependencies to enable API v1") from None
                    raise UserError("Install the Web dependencies or select --web-backend legacy") from None
            token = os.environ.get("SUPER_AGENT_TOKEN") or secrets.token_urlsafe(32)
            if len(token) < 16 or len(token) > 256 or not token.isascii() or not all(c.isalnum() or c in "-_" for c in token):
                raise UserError("SUPER_AGENT_TOKEN must contain 16-256 ASCII letters, digits, - or _")
        if args.windows_startup_check:
            if os.name != "nt":
                raise UserError("Windows launcher checks require Windows")
            from .infrastructure.windows_processes import startup_owners
            owners = startup_owners(args.state_dir, port if role == "api" else args.port, config)
            if args.standby and owners["host"]:
                raise UserError("Use a separate state directory for the standby. No process was stopped.")
            if (role in ("api", "coordinator") and args.database_url
                    and args.windows_startup_check == "prepare" and owners["host"]):
                from .infrastructure.postgres_store import PostgresStore
                PostgresStore(args.database_url, config=config, migrate=False).close()
            # Validate the receiver before displacing a live instance. Avoid importing
            # its SDK on every lock recheck or twice on an ordinary cold start.
            if role in DASHBOARD and args.windows_startup_check == "prepare" and config.feishu_enabled and any(owners.values()):
                from .adapters.feishu import check_dependencies
                check_dependencies()
            print(json.dumps(owners))
            return
        if config.feishu_enabled and role in DASHBOARD:
            from .adapters.feishu import check_dependencies
            check_dependencies()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stopping.set())
        if os.name == "nt" and config.runtime_role not in ("worker", "consumer"):
            from .infrastructure.windows_processes import HostStopEvent
            stop_event = HostStopEvent()
        if role == "api":
            from .bootstrap.api import ApiRuntime
            app = ApiRuntime(args.state_dir, config, args.database_url)
            external = make_v1_server(app, port)
            external.start()
            print(f"API v1: http://127.0.0.1:{external.server_port}/api/v1 | role=api", flush=True)
            while not stopping.is_set() and not (stop_event and stop_event.is_set()):
                external.handle_request()
            return
        app = Application(args.state_dir, config, database_url=args.database_url, start_in_simulation=args.config is None)
        if role in DASHBOARD:
            from .web_api.advanced import AdvancedSettings
            app.advanced = AdvancedSettings(config_path or local_config, values, args.role, args.api_v1_port,
                                            admin=admin if admin != token else "")
        if role == "consumer":
            app.start()
            print(f"{product} | CONSUMER | role=consumer | Backend: {app.store.backend}", flush=True)
            while not stopping.wait(0.5):
                app.check_running()
            return
        config = app.engine.config
        for dependency in app.dependency_probe.unhealthy():
            print(f"Dependency warning: {dependency.name} is unhealthy ({dependency.detail}); affected recoveries will wait.", flush=True)

        if role == "coordinator":
            if args.standby:
                print("Waiting for PostgreSQL coordinator ownership", flush=True)
                app.start(standby_stop=lambda: stopping.wait(1) or (stop_event and stop_event.is_set()))
                if stopping.is_set() or (stop_event and stop_event.is_set()):
                    return
            else:
                app.start()
            print(f"{product} | COORDINATOR | role=coordinator | Backend: {app.store.backend}", flush=True)
            while not stopping.wait(0.3) and not (stop_event and stop_event.is_set()):
                app.check_running()
        elif role == "worker":
            app.start()
            print(f"{product} | WORKER ({_executor_label(config)}) | role=worker | mode={config.executor_mode}", flush=True)
            print(f"Repository: {config.repository} | Workers: {config.workers} | Backend: {app.store.backend}", flush=True)
            print(f"State directory: {app.state_dir}", flush=True)
            print(f"Output directory: {app.outputs.root}", flush=True)
            print("Worker pool active (detached compute mode). Ctrl+C to stop.", flush=True)
            while not stopping.wait(0.5):
                pass
        else:
            server = make_server(app, args.port, token, os.environ.get("SUPER_AGENT_WEBHOOK_SECRET", ""),
                                 host=args.host, backend=backend)
            if config.api_v1_port is not None:
                external = make_v1_server(app, config.api_v1_port)
            app.start()
            if backend == "fastapi":
                server.start()
            if external:
                external.start()
                print(f"API v1: http://127.0.0.1:{external.server_port}/api/v1", flush=True)
            if config.feishu_enabled:
                environment = dict(os.environ)
                environment.update({
                    "SUPER_AGENT_TOKEN": token,
                    "SUPER_AGENT_FEISHU_CONFIG": json.dumps(asdict(config)),
                    "SUPER_AGENT_FEISHU_STATE_DIR": str(app.state_dir),
                    "SUPER_AGENT_FEISHU_LOCAL_URL": f"http://127.0.0.1:{server.server_port}",
                })
                feishu_process = subprocess.Popen(
                    [sys.executable, "-B", "-m", "super_agent.adapters.feishu"],
                    env=environment, stdin=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            if role == "control-plane":
                banner = f"CONTROL PLANE | configured_mode={config.executor_mode}"
                local_workers = 0
            else:
                banner = f"{_executor_label(config)} | mode={config.executor_mode}"
                local_workers = config.workers
            print(f"{product} | {banner} | http://127.0.0.1:{server.server_port}", flush=True)
            print(f"Repository: {config.repository} | Role: {role} | Workers: {local_workers} | Channels: {', '.join(config.outbound_channels)} | Web: {backend}", flush=True)
            if config.github_polling_enabled:
                print(f"GitHub Poller: ENABLED ({', '.join(config.github_poll_events)}, every {config.github_poll_interval}s)", flush=True)
            print(f"State directory: {app.state_dir}", flush=True)
            print(f"Output directory: {app.outputs.root}", flush=True)
            if config.local_dashboard_access and args.host == "127.0.0.1":
                print(f"Dashboard: http://127.0.0.1:{server.server_port}/", flush=True)
            else:
                print(f"Dashboard (auto-login): http://127.0.0.1:{server.server_port}/?token={token}", flush=True)
                print(f"Local API token (API / fallback): {token}", flush=True)
            if role == "all" and config.executor_mode == "local_process":
                print("Local process execution runs on the host without a security sandbox.", flush=True)
            print("Ctrl+C to stop.", flush=True)
            while not stopping.is_set() and not (stop_event and stop_event.is_set()):
                app.check_running()
                if feishu_process is not None and feishu_process.poll() is not None:
                    raise UserError("Feishu receiver exited; check application credentials and event permissions")
                if external:
                    external.check_running()
                server.handle_request()
    except DatabaseUnavailable:
        parser.exit(1, "Database unavailable. Check connectivity and coordinator ownership.\n")
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(1, f"Startup error: {exc}\n")
    finally:
        if feishu_process is not None and feishu_process.poll() is None:
            feishu_process.terminate()
            try:
                feishu_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                feishu_process.kill()
                feishu_process.wait()
        with ExitStack() as cleanup:
            if stop_event:
                cleanup.callback(stop_event.close)
            if app:
                cleanup.callback(app.close)
            if server:
                cleanup.callback(server.server_close)
            if external:
                cleanup.callback(external.server_close)


if __name__ == "__main__":
    main()
