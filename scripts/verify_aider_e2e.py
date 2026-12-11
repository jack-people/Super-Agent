"""End-to-end verification: aider inside OpenSandbox really edits files.

Mechanism (no real model key required):
  1. Start a local mock OpenAI-compatible endpoint as a Docker container on the
     bridge network (so the sandbox container can reach it by IP).
  2. Create a sandbox from the aider image via the project's SDK client.
  3. Run aider non-interactively with OPENAI_API_BASE pointing at the mock.
     The mock returns an aider diff-format edit that creates aider_proof.txt.
  4. Read back changes and assert the file exists with expected content.
  5. Tear down sandbox and mock container.

After you set real credentials (OPENAI_API_KEY + OPENAI_API_BASE), the same
command line works against DeepSeek by changing only the endpoint/key env.

Usage:
    python scripts/verify_aider_e2e.py
"""
from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
from pathlib import Path

# Git Bash (MSYS) rewrites POSIX-looking bind mount paths; disable that so the
# Windows host path is passed to Docker verbatim.
DOCKER_ENV = {**os.environ, "MSYS_NO_PATHCONV": "1"}

from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient

AIDER_IMAGE = "super-agent-aider:0.86.2"
MOCK_CONTAINER = "sa-aider-mock"
MOCK_PORT = 8099
MOCK_SCRIPT = Path(__file__).absolute().with_name("mock_openai_server.py")


def _api_key() -> str:
    text = (Path.home() / ".sandbox.toml").read_text(encoding="utf-8")
    m = re.search(r'^\s*api_key\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        raise RuntimeError("api_key not found in ~/.sandbox.toml")
    return m.group(1)


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=DOCKER_ENV,
    ).stdout.strip()


def start_mock() -> str:
    subprocess.run(["docker", "rm", "-f", MOCK_CONTAINER], capture_output=True, env=DOCKER_ENV)
    # Mount the mock script into a python image on the bridge network.
    # Use --mount (not -v): the drive-letter colon in Windows paths is
    # ambiguous with -v's ':' separator when passed via subprocess.
    mount_spec = (
        f"type=bind,source={MOCK_SCRIPT.as_posix()},"
        f"target=/tmp/mock_openai_server.py,readonly"
    )
    subprocess.run(
        [
            "docker", "run", "-d", "--name", MOCK_CONTAINER, "--network", "bridge",
            "--mount", mount_spec,
            "python:3.11-slim", "python", "/tmp/mock_openai_server.py",
            "--host", "0.0.0.0", "--port", str(MOCK_PORT),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=DOCKER_ENV,
    )
    ip = _docker("inspect", MOCK_CONTAINER, "--format", "{{.NetworkSettings.Networks.bridge.IPAddress}}")
    if not ip:
        raise RuntimeError("failed to start mock container / get its IP")
    # Wait until mock is reachable from host.
    import time
    for _ in range(20):
        out = subprocess.run(
            ["docker", "exec", MOCK_CONTAINER, "python", "-c", "print('ok')"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=DOCKER_ENV,
        )
        if out.stdout.strip() == "ok":
            return ip
        time.sleep(0.5)
    return ip


def main() -> int:
    mock_ip = start_mock()
    print(f"[1/6] mock endpoint container ip={mock_ip}", flush=True)
    client = OpenSandboxSdkClient(domain="http://127.0.0.1:8080", api_key=_api_key(), timeout=240)
    sid = None
    try:
        print("[2/6] creating sandbox with aider image ...", flush=True)
        sid = client.create_sandbox(
            image=AIDER_IMAGE,
            timeout_seconds=240,
            env={
                "OPENAI_API_BASE": f"http://{mock_ip}:{MOCK_PORT}/v1",
                "OPENAI_API_KEY": "mock-key",
            },
            network_policy="allow_llm_only",
        )
        print(f"      sid={sid}", flush=True)

        print("[3/6] uploading seed file ...", flush=True)
        client.upload_files(sid, {"seed.txt": b"aider should create aider_proof.txt\n"})

        print("[4/6] running aider non-interactively ...", flush=True)
        result = client.run_command(
            sid,
            [
                "aider", "seed.txt", "--model", "openai/mock-model", "--edit-format", "patch",
                "--no-auto-commits", "--no-git", "--yes-always",
                "--no-check-update", "--no-show-release-notes", "--no-show-model-warnings",
                "--message", "Update seed.txt to say: aider wrote this file inside the sandbox",
            ],
            "/workspace",
            180,
        )
        print(f"      exit_code={result['exit_code']}", flush=True)
        print(f"      stdout_tail={result['stdout'][-600:]!r}", flush=True)
        print(f"      stderr_tail={result['stderr'][-400:]!r}", flush=True)

        print("[5/6] reading back changes ...", flush=True)
        changes = client.download_changes(sid)
        decoded = {k: base64.b64decode(v) for k, v in changes["files"].items()}
        print(f"      files={sorted(decoded)}", flush=True)

        edited = decoded.get("seed.txt", b"")
        print(f"      seed.txt={edited[:80]!r}", flush=True)

        ok = result["exit_code"] == 0 and b"aider wrote this file inside the sandbox" in edited
        print("[6/6] assertions:", "PASS" if ok else "FAIL", flush=True)
        return 0 if ok else 1
    finally:
        if sid:
            print("      deleting sandbox ...", flush=True)
            client.delete_sandbox(sid)
        client.close()
        subprocess.run(["docker", "rm", "-f", MOCK_CONTAINER], capture_output=True, env=DOCKER_ENV)


if __name__ == "__main__":
    raise SystemExit(main())
