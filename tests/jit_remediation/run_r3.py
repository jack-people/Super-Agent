"""R3/T11-T12: injected main-store context and two-process takeover evidence."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw"
CASES = RUN / "cases"
RAW.mkdir(parents=True, exist_ok=True)
CASES.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import ContextSettings, ContextStore, JITContextManager, reply_tool, reply_text, run_full_path  # noqa: E402


def sqlite_ctx_counts(path: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ctx_%'"
        )]
        return {name: con.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in names}
    finally:
        con.close()


def pg_ctx_counts(dsn: str) -> dict[str, int]:
    import psycopg
    with psycopg.connect(dsn) as con:
        with con.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema='public' AND table_name ~ '^ctx_' ORDER BY table_name")
            names = [row[0] for row in cur.fetchall()]
            counts = {}
            for name in names:
                cur.execute(f'SELECT count(*) FROM "{name}"')
                counts[name] = int(cur.fetchone()[0])
            return counts


def write(name, payload):
    (RAW / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", name)


def main():
    turns = [lambda m, i: reply_tool(("list_files", {}), turn=i),
             lambda m, i: reply_text("store check", turn=i)]
    sqlite_root = CASES / "r3-sqlite"
    sqlite_flow = run_full_path(
        sqlite_root, enabled=True, turns=turns,
        external_id="jit-remediation-r3-sqlite",
        text="Update app.py so run() returns v2 and verify it",
    )
    sqlite_main = sqlite_root / "state" / "super-agent.sqlite"
    sqlite_local = list((sqlite_root / "state").rglob("jit-context.sqlite"))

    dsn = os.environ.get("ACCEPTANCE_PG_DSN")
    pg_result = {"main_store": "postgresql" if dsn else "sqlite", "ran": False}
    if dsn:
        pg_root = CASES / "r3-pg"
        pg_flow = run_full_path(
            pg_root, enabled=True, turns=turns,
            external_id=f"jit-remediation-r3-pg-{int(time.time())}",
            text="Update app.py so run() returns v2 and verify it",
            database_url=dsn,
        )
        pg_result = {
            "main_store": "postgresql", "ran": True, "worker_status": pg_flow["status"],
            "context_rows": pg_ctx_counts(dsn),
            "local_context_db_exists": bool(list((pg_root / "state").rglob("jit-context.sqlite"))),
        }

    # Legacy independent file import compatibility.
    legacy_root = CASES / "r3-legacy"
    legacy_path = legacy_root / "legacy.sqlite"
    legacy_store = ContextStore.sqlite(legacy_path)
    legacy = JITContextManager(legacy_store, ContextSettings(), task_id="LEGACY", owner="old")
    legacy.start_task(task_id="LEGACY", goal="legacy", constraints=[], acceptance=[],
                      user_prompt="legacy", instruction_event_id="legacy-1",
                      first_step={"id": "S1", "objective": "legacy", "checks": []})
    legacy_store.close()
    main_store = ContextStore.sqlite(legacy_root / "main.sqlite")
    imported = main_store.import_legacy_sqlite(legacy_path)
    legacy_ok = main_store.get_state("LEGACY") is not None
    main_store.close()

    write("t12-database.json", {
        "sqlite": {
            "worker_status": sqlite_flow["status"],
            "context_rows_in_main_store": sqlite_ctx_counts(sqlite_main),
            "local_jit_context_sqlite_exists": bool(sqlite_local),
            "context_injected": bool(sqlite_flow["report"].get("context")),
        },
        "postgresql": pg_result,
        "legacy_import": {"imported": imported, "state_readable": legacy_ok},
    })

    # Two real processes: A holds a 1s lease, B observes it and then takes over.
    db = CASES / "r3-takeover" / "context.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    a_out, b_live_out, b_take_out = RAW / "t11-worker-a.json", RAW / "t11-worker-b-live.json", RAW / "t11-worker-b.json"
    subprocess.run([sys.executable, "-B", str(HERE / "r3_worker_a.py"), str(db), str(a_out)], check=True)
    subprocess.run([sys.executable, "-B", str(HERE / "r3_worker_b.py"), str(db), str(b_live_out)], check=True)
    time.sleep(3.2)
    subprocess.run([sys.executable, "-B", str(HERE / "r3_worker_b.py"), str(db), str(b_take_out), "0"], check=True)
    a = json.loads(a_out.read_text(encoding="utf-8"))
    b_live = json.loads(b_live_out.read_text(encoding="utf-8"))
    b_take = json.loads(b_take_out.read_text(encoding="utf-8"))
    write("recovery-summary.json", {
        "worker_a_pid": a["pid"], "worker_b_pid": b_take["pid"],
        "live_lease_observation": b_live.get("first_resume"),
        "after_expiry_resume": b_take.get("first_resume"),
        "takeover_finalized": (b_take.get("finalized") or {}).get("status"),
        "takeover_state_finished": (b_take.get("state") or {}).get("finished"),
        "takeover_worker": b_take.get("owner"),
        # S5: every claim grants a strictly higher epoch; B's takeover epoch
        # must exceed A's, and a second claim must advance it again.
        "worker_a_epoch": a.get("epoch"),
        "worker_b_epoch": b_take.get("epoch"),
        "worker_b_claim_ok": (b_take.get("claim") or {}).get("ok"),
        "epoch_advanced": bool((b_take.get("epoch") or 0) > (a.get("epoch") or 0)),
    })


if __name__ == "__main__":
    main()
