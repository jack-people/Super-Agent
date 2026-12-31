"""Run from the project root with playwright-core on NODE_PATH and CHROMIUM_PATH set."""
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from super_agent.bootstrap.application import Application
from super_agent.server import make_server
from super_agent.web_api.advanced import AdvancedSettings
from tests.test_navigation_mcp import settings
from tests.test_direct_model_executor import DirectModelExecutorTests, _init_git_repo


def main():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _init_git_repo(root / "repo")
        cfg = DirectModelExecutorTests()._config(
            root / "repo", local_dashboard_access=True, mcp_enabled=True, mcp_servers=settings(),
            mandate_permissions=("workspace.read", "mcp.access", "workspace.write"),
        )
        app = Application(root, cfg)
        app.advanced = AdvancedSettings(root / "config.local.json", {})
        server = make_server(app, 0, secrets.token_hex(16), backend="fastapi")
        output = Path(sys.argv[1]) if len(sys.argv) > 1 else root
        output.mkdir(exist_ok=True, parents=True)
        try:
            server.start()
            subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), str(server.server_port),
                            str(output), str(root)], timeout=180, check=True)
        finally:
            server.server_close()
            app.close()


if __name__ == "__main__":
    main()
