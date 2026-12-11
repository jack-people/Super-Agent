"""End-to-end smoke test for the official OpenSandbox SDK against a local server.

Usage:
    python scripts/verify_opensandbox_e2e.py

The API key is read from ~/.sandbox.toml (never printed). This script performs
real Docker work: it pulls the execd/sandbox images (first run) and creates and
destroys a sandbox container. It is a verification utility, not part of the
production runtime.
"""
from __future__ import annotations

import asyncio
import re
import sys
import time
from pathlib import Path

from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.filesystem import WriteEntry, DirectoryListEntry
from opensandbox.models.sandboxes import NetworkPolicy


def _load_api_key() -> str:
    cfg_path = Path.home() / ".sandbox.toml"
    text = cfg_path.read_text(encoding="utf-8")
    match = re.search(r'^\s*api_key\s*=\s*"([^"]+)"', text, re.M)
    if not match:
        raise RuntimeError(f"api_key not found in {cfg_path}")
    return match.group(1)


async def _main() -> int:
    domain = "http://127.0.0.1:8080"
    api_key = _load_api_key()
    conn = ConnectionConfig(domain=domain, api_key=api_key)
    policy = NetworkPolicy(defaultAction="deny", egress=[])
    image = sys.argv[1] if len(sys.argv) > 1 else "python:3.12-slim"

    started = time.monotonic()
    print(f"[1/6] creating sandbox image={image} ...", flush=True)
    sandbox = await Sandbox.create(
        image,
        connection_config=conn,
        timeout=__import__("datetime").timedelta(seconds=300),
        network_policy=policy,
        env={"E2E_MARKER": "super-agent"},
    )
    sid = getattr(sandbox, "id", "?")
    print(f"      sandbox created id={sid}", flush=True)

    try:
        print("[2/6] uploading file /workspace/e2e_input.txt ...", flush=True)
        await sandbox.files.write_files([
            WriteEntry(path="/workspace/e2e_input.txt", data=b"hello from super-agent\n"),
        ])

        print("[3/6] running command (python reads file + writes result) ...", flush=True)
        execution = await sandbox.commands.run(
            [
                "python", "-c",
                "p='/workspace/e2e_input.txt'; "
                "d=open(p,'rb').read(); "
                "open('/workspace/e2e_output.txt','wb').write(d.upper()); "
                "print(d.decode().strip())",
            ],
            opts=RunCommandOpts(working_directory="/workspace", timeout=__import__("datetime").timedelta(seconds=120)),
        )
        stdout = "\n".join(getattr(line, "text", "") for line in execution.logs.stdout)
        stderr = "\n".join(getattr(line, "text", "") for line in execution.logs.stderr)
        exit_code = getattr(execution, "exit_code", None)
        print(f"      exit_code={exit_code} stdout={stdout!r} stderr={stderr!r}", flush=True)

        print("[4/6] reading back /workspace/e2e_output.txt ...", flush=True)
        output = await sandbox.files.read_bytes("/workspace/e2e_output.txt")
        print(f"      output bytes={output!r}", flush=True)

        print("[5/6] listing /workspace ...", flush=True)
        entries = await sandbox.files.list_directory(DirectoryListEntry(path="/workspace"))
        names = sorted(f"{getattr(e, 'path', '?')}[{getattr(e, 'entry_type', '?')}]" for e in entries)
        print(f"      entries={names}", flush=True)

        ok = (
            exit_code == 0
            and stdout.strip() == "hello from super-agent"
            and output == b"HELLO FROM SUPER-AGENT\n"
        )
        print("[6/6] assertions:", "PASS" if ok else "FAIL", flush=True)
        return 0 if ok else 1
    finally:
        print("      destroying sandbox ...", flush=True)
        await sandbox.destroy()
        elapsed = time.monotonic() - started
        print(f"      done in {elapsed:.1f}s", flush=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
