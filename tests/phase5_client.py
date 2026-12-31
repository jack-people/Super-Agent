"""Container-only fixtures for phase5_drill. Never run against a configured DSN."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import time
from unittest.mock import patch
from uuid import uuid4
import zipfile

import psycopg

from ingress_drill import api_client, step, wait
from p1_interrupt_worker import PersistentSandbox, revision_from
import p3_cross_node_worker as p3
from super_agent import postgres_ha
from super_agent.bootstrap.application import Application
from super_agent.infrastructure import service_accounts
from super_agent.infrastructure.execution_lease import Execution
from super_agent.infrastructure.postgres_budget import policy
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.runtime import direct_model_executor
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.cross_node import cross_node_preflight
from super_agent.runtime.shared_storage import initialize_storage, read_report
from super_agent.runtime.workspace_binding import read_repo_head

DSN = "postgresql://postgres@db,peer/postgres"
ROOT = Path("/var/lib/super-agent")
SNAP = ROOT / "snapshots"
DEPLOYMENT = ROOT / "deployment.json"
PAUSE = ROOT / "checkpoint.json"
CREDENTIALS = Path("/tmp/lab.json")
REPO = ROOT / "repo"
TASKS = "/api/v1/tasks"
FINAL = "ready_for_review"


def config(role="worker"):
    return replace(p3.node_config(REPO), runtime_role=role, **json.loads(DEPLOYMENT.read_bytes()),
                   executor_review_enabled=False, evaluator_mode="rules", consumer_jobs=("monitor",),
                   mandate_permissions=("workspace.read", "workspace.write", "checks.run"),
                   context_required_checks=("python_compile",),
                   managed_workspace_root="/tmp/projects", cross_node_enabled=True,
                   shared_state_dir=str(ROOT), artifact_store_dir=str(SNAP),
                   watchdog_interval=1, task_timeout=400)


def connect(node=None):
    if node is None:
        return psycopg.connect(DSN, target_session_attrs="read-write", connect_timeout=3)
    return psycopg.connect(f"postgresql://postgres@{node}/postgres", connect_timeout=3)


def seed():
    SNAP.mkdir()
    p3.long_task.ensure_repo(ROOT, line_ending="lf")
    with closing(PostgresStore(DSN)) as store, store.tx() as db:
        api = dict(repository="example/demo", allowed_actors=["alice", "v1:demo"],
                   postgres_ha_system_id=db.execute("SELECT system_identifier::text AS id FROM pg_control_system()"
                                                    ).fetchone()["id"],
                   postgres_ha_standby="sa_peer", postgres_budget_ledger_id=str(uuid4()),
                   postgres_pool_timeout_seconds=2)
        DEPLOYMENT.write_text(json.dumps(dict(api, shared_storage_id=initialize_storage(
            ROOT, SNAP, read_repo_head(REPO)))))
        cfg = config("coordinator")
        db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,now())",
                   (cfg.postgres_budget_ledger_id, policy(cfg, cfg.executor_task_tokens)))
    token = secrets.token_urlsafe(32)
    with closing(Application(Path("/tmp/bootstrap"), cfg, DSN)) as app:
        project = app.projects.register_project(project_id="lab", repository=cfg.repository, owner="alice",
                                                source="manual", display_name="lab", root_ref=str(REPO))["id"]
        service_accounts.configure(app.store, "demo", token, [project], service_accounts.SCOPES,
                                   (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
    CREDENTIALS.write_text(json.dumps([token, project]))
    print(json.dumps(api))


def coordinate():
    with closing(Application(Path("/tmp/control"), config("coordinator"), DSN)) as app:
        # No external sandbox or model network exists in this lab.
        app.watchdog.dependency_probe = lambda category: app.store.check_database(2) is None
        app.start()
        while True:
            time.sleep(1)


def finish_step(messages):
    # The v1 client cannot approve a requirements plan. In explicit step mode
    # request a real compile and submit the current revision with its file refs.
    last, _, _ = p3.long_task._last_assistant_call(messages)
    if not last:
        # Successful step completion clears the working conversation and
        # requests a tool-free summary. Never restart the synthetic sequence.
        return p3.long_task.dm._reply_text("Compiled the restored v2 workspace.")
    if last == "c47":
        return p3.fixture._reply_tool("c48", "run_check", {"profile": "python_compile"})
    if last == "c48":
        return p3.fixture._reply_tool("c49", "step_complete", {
            "step": "S1", "revision": revision_from(messages),
            "artifact_refs": ["app.py", "notes.txt"], "pending_checks": ["python_compile"]})
    return original_reply(messages)


original_reply = p3.long_task.round_reply


def worker(first):
    name = "node-a" if first else "node-b"
    assert not Path("/tmp/node-a").exists()
    with closing(Application(Path("/tmp") / name, config(), DSN)) as app:
        with connect() as db:
            [(task,)] = db.execute("SELECT id FROM tasks").fetchall()
        engine = app.workers.executor
        assert isinstance(engine.client, PersistentSandbox)
        engine.chat_client = chat = p3.long_task.LongScriptChat()
        if not first:
            # A non-empty Git tree must not activate the approved-plan branch.
            with patch.object(p3.long_task, "round_reply", finish_step), patch.object(
                    direct_model_executor.verifier, "verify", wraps=direct_model_executor.verifier.verify) as checks:
                p3.execute_managed(app, task)
                checks.assert_not_called()
            assert len(chat.main_requests) == 16
            (ROOT / "finished").touch()
            return

        save = JITContextManager.save_progress_checkpoint

        def checkpoint(manager, **kw):
            result = save(manager, **kw)
            if result.get("ok") and len(chat.main_requests) == 34:
                # No send occurs after this reservation. This is the only
                # evidence that authorizes the later audited release.
                key = app.ledger.worker(task, config(), provider="deepseek").reserve(100, 20)
                p3.fixture.write_json_atomic(PAUSE, dict(task=task, key=key))
                time.sleep(120)
                raise AssertionError("worker A was not terminated")
            return result

        with patch.object(JITContextManager, "save_progress_checkpoint", checkpoint):
            p3.execute_managed(app, task)
            raise AssertionError("worker A completed before fault")


def read_bundle():
    with closing(Application(Path("/tmp/reader"), config(), DSN)) as app:
        task = json.loads(PAUSE.read_bytes())["task"]
        meta = json.loads(app.store.task(task)["task"]["result"])
        digest = meta["snapshot_sha256"]
        package = app.delivery.handle(task, {"action": "zip", "digest": digest})
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            assert archive.testzip() is None
            assert archive.read("app.py") == b"def run():\n    return 'v2'\n"
            assert archive.read("notes.txt") == b"note round 40\n"
        for _ in range(2):
            path = Path(app.delivery.handle(task, {"action": "export", "digest": digest})["path"])
            assert (path / "delivery.zip").read_bytes() == package
        assert len(list((ROOT / "out").glob("*/v*/delivery.zip"))) == 1
        report = read_report(SNAP, config().shared_storage_id, meta["artifact"], meta["sha256"], task)
        assert report["context_restore"]["status"] == "restored"
        assert report["final_gate"]["ok"] and report["verification"]["status"] == "passed"
        assert report["snapshot_id"] == meta["snapshot_id"]
        print("PASS isolated ZIP, report, workspace and idempotent export")


# Exact row sets, including content and provenance; do not print the payloads.
TABLES = ("api_v1_requests", "message_inbox", "tasks", "tickets", "events", "interaction_events",
          "interaction_contents", "interaction_versions", "model_calls", "model_call_attempts",
          "model_usage", "ctx_checkpoints", "ctx_session_entries", "budget_ledgers", "budget_entries",
          "budget_audit", "artifacts", "realtime_events", "super_agent_schema_migrations", "ctx_schema_version")


def evidence(node=None):
    with connect(node) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if node == "archive":
            assert db.execute("SHOW default_transaction_read_only").fetchone() == ("on",)
        return {table: db.execute(f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY 1").fetchall()
                for table in TABLES}


def compare(expected, node=None):
    current = evidence(node)
    changed = [name for name in expected if current[name] != expected[name]]
    assert not changed, changed


def inventory(root):
    return {str(item.relative_to(root)): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in root.rglob("*") if item.is_file()}


def checkpoint(db):
    [row] = db.execute("SELECT assignment,epoch,budget_ref FROM ctx_checkpoints").fetchall()
    assert row[2] == "pg-budget:v1:" + config().postgres_budget_ledger_id
    return row[:2]


def totals(db):
    return db.execute("SELECT assignment_id,count(*),sum(tokens),sum(nano_usd) FROM budget_entries "
                      "WHERE role='executor' AND kind='charge' AND status='settled' "
                      "GROUP BY assignment_id ORDER BY count(*) DESC").fetchall()


def audit(prior, epoch, key, task):
    with connect() as db:
        latest, current = checkpoint(db)
        assert current > epoch and latest != prior
        owners = db.execute("SELECT id,status,worker_id FROM assignments ORDER BY attempt_no").fetchall()
        assert [(r[0], r[1]) for r in owners] == [(prior, "interrupted"), (latest, "succeeded")]
        assert owners[0][2] != owners[1][2]
        assert totals(db) == [(prior, 34, 4080, 4760000), (latest, 16, 1920, 2240000)]
        assert db.execute("SELECT attempt_id FROM budget_entries WHERE status='released'").fetchall() == [(key,)]
        assert db.execute("SELECT attempt_id FROM budget_audit WHERE action='release' "
                          "AND evidence_ref='fixture.no-send'").fetchall() == [(key,)]
        assert not db.execute("""
            SELECT 1 FROM budget_entries b FULL JOIN model_usage u USING(attempt_id)
            WHERE b.attempt_id IS DISTINCT FROM %s AND
              (b.status IS DISTINCT FROM 'settled' OR b.disputed OR u.reconciliation IS DISTINCT FROM 'matched'
               OR b.ledger_id IS DISTINCT FROM u.budget_ledger_id OR b.inputs IS DISTINCT FROM u.input_tokens
               OR b.outputs IS DISTINCT FROM u.output_tokens)""", (key,)).fetchall()
        assert db.execute("SELECT 1 FROM model_usage WHERE attempt_id=%s", (key,)).fetchone() is None
        for table in ("api_v1_requests", "message_inbox", "tasks"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,), table
        assert db.execute("SELECT id,status FROM tasks").fetchall() == [(task, FINAL)]
        assert db.execute("SELECT payload::jsonb->>'status' FROM outbox WHERE topic='ticket.status_changed' "
                          "AND aggregate_id=%s", (task,)).fetchall() == [(FINAL,)]
        assert db.execute("SELECT assignment_id,kind FROM artifacts WHERE kind IN "
                          "('workspace-snapshot','execution-report') ORDER BY kind").fetchall() == [
                              (latest, "execution-report"), (latest, "workspace-snapshot")]
        print("PASS one receipt, task, delivery, outbox event. Settled by role:",
              db.execute("SELECT role,count(*),sum(tokens),sum(nano_usd) FROM budget_entries "
                         "WHERE status='settled' GROUP BY role ORDER BY role").fetchall())


def reconcile(key):
    with closing(Application(Path("/tmp/audit"), config(), DSN)) as app:
        wait(lambda: app.store.task(json.loads(PAUSE.read_bytes())["task"])["task"]["status"] == "queued", 40)
        owner = app.workers.identity(1)
        for state in ("pending", "unknown"):
            assert app.ledger.lookup(key)["status"] == state
            with Execution(app.store, owner, 8, app.workers._pulse).lifetime():
                assert app.engine.claim(owner) is None
            if state == "pending":
                app.ledger.reconcile(grace=0)
        with connect() as db:
            assert db.execute("SELECT count(*) FROM assignments").fetchone() == (1,)
        app.ledger.resolve(key, operator="lab", evidence="fixture.no-send", not_sent=True)
        assert app.ledger.lookup(key)["status"] == "released"


def coordinator_generation(target):
    with connect() as db:
        return db.execute("SELECT generation FROM runtime_coordinator WHERE ready AND generation=%s "
                          "AND deadline>clock_timestamp()", (target,)).fetchone()


def verify():
    request, health, stream = api_client(*json.loads(CREDENTIALS.read_bytes()))
    health("ready", 200)
    wait(lambda: coordinator_generation(1), 35)
    proposal = dict(key="same", instruction="Update app.py so run() returns v2 and verify it")
    first = request(TASKS, expected=202, **proposal)
    loc = first["location"]
    task = wait(lambda: request(loc).get("task_id"))
    url = TASKS + "/" + task

    def replay():
        assert request(loc)["task_id"] == task
        reply = request(TASKS, **proposal)
        assert reply["receipt_id"] == first["receipt_id"] and reply["location"] == loc

    def event(cursor=None):
        conn, response, name, data = stream(url, cursor)
        response.close()
        conn.close()
        assert data["task_id"] == task
        return name, data

    name, before = event()
    assert name == b"event: snapshot" and before["status"] == "queued"
    step("worker-a")
    wait(PAUSE.exists, 170)
    info = json.loads(PAUSE.read_bytes())
    assert info["task"] == task
    with connect() as db:
        prior, epoch = checkpoint(db)
        assert totals(db) == [(prior, 34, 4080, 4760000)]
        assert db.execute("SELECT id FROM assignments WHERE status='running' AND "
                          "lease_until_ms>extract(epoch FROM clock_timestamp())*1000").fetchall() == [(prior,)]
    cfg = config()
    frozen = inventory(SNAP)
    assert any(name.startswith("snap-v2-") for name in frozen)
    print("PASS active lease, 34 settled calls and unsubmitted reservation")

    def transition(restore):
        expected = evidence()
        marker = postgres_ha.probe(cfg)
        assert marker["ok"]
        target = "db" if restore else "peer"
        start = time.monotonic()

        def elapsed():
            return round(time.monotonic() - start, 3)

        step("return" if restore else "loss")
        with connect(target) as db:
            assert postgres_ha.candidate(db, cfg, marker["timeline"], marker["min_lsn"])["ok"]
            assert db.execute("SELECT pg_last_wal_receive_lsn()=pg_last_wal_replay_lsn()").fetchone() == (True,)
        compare(expected, target)
        step("promote-" + target)
        unprotected = postgres_ha.probe(cfg)
        assert not unprotected["ok"] and unprotected["reason"] == "standby_unavailable"
        compare(expected)
        read = elapsed()
        # Even the existing API connection pool must not accept a new key here.
        try:
            assert request(TASKS, key="unsafe", expected=None) in (502, 503, 504)
        except (HTTPException, OSError):
            pass
        step("rebuild-" + ("peer" if restore else "db"))
        assert postgres_ha.probe(cfg)["ok"]
        sync = elapsed()
        health("ready", 200)
        if restore:
            wait(lambda: coordinator_generation(3), 40)
        replay()
        for _ in range(10):
            assert request(loc)["task_id"] == task
        compare(expected)
        print(f"PASS {target}: {len(expected)} tables, replay gap 0, read {read}s, sync {sync}s, HTTPS {elapsed()}s")
        assert read <= 30 and elapsed() <= 90
        return start

    started = transition(False)
    assert not SNAP.exists()
    assert "artifact_snapshot_store" in cross_node_preflight(cfg, dsn=DSN)["blocked"]
    assert not SNAP.exists()
    (ROOT / "offline").rename(SNAP)
    assert inventory(SNAP) == frozen
    step("coord-b")
    wait(lambda: coordinator_generation(2), 40)
    reconcile(info["key"])
    print("PASS storage blocked, pending and unknown blocked, non-dispatch release audited")
    step("worker-b")

    def delivered():
        if (ROOT / "finished").exists():
            return True
        with connect() as db:
            status, = db.execute("SELECT status FROM tasks").fetchone()
            assert status in ("queued", "running", FINAL), status
        time.sleep(0.7)
    wait(delivered, 175)
    seconds = round(time.monotonic() - started, 3)
    assert seconds <= 220
    print(f"PASS fault to completed Worker B {seconds}s")
    audit(prior, epoch, info["key"], task)
    step("reader")
    cursor = before["cursor"]
    conn, response, name, data = stream(url, cursor)
    statuses = []
    try:
        for _ in range(1000):
            assert name in (b"event: task.status", b"event: worker.progress"), name
            assert data["task_id"] == task and int(data["cursor"]) > int(cursor)
            cursor = data["cursor"]
            if name == b"event: task.status":
                statuses.append(data["status"])
                if statuses[-1] == FINAL:
                    break
            assert response.readline().strip() == b""
            name = response.readline().strip()
            data = json.loads(response.readline()[6:])
            assert response.readline().strip() == f"id: {data['cursor']}".encode()
    finally:
        response.close()
        conn.close()
    assert statuses == ["running", "queued", "running", FINAL], statuses
    assert request(url)["status"] == event()[1]["status"] == FINAL
    print("PASS resumed SSE, snapshot and task query converge", statuses)
    transition(True)
    audit(prior, epoch, info["key"], task)
    for gateway in ("gateway-a", "gateway-b"):
        assert request(loc, gateway=gateway)["task_id"] == task
    final = evidence()
    step("archive")
    compare(final, "archive")
    copy = Path("/tmp/restore")
    shutil.copytree(ROOT, copy)
    assert inventory(copy) == inventory(ROOT)
    with connect("archive") as db:
        meta = json.loads(db.execute("SELECT result FROM tasks").fetchone()[0])
        assert read_report(copy / "snapshots", cfg.shared_storage_id, meta["artifact"], meta["sha256"],
                           task)["snapshot_id"] == meta["snapshot_id"]
    print("PASS failback and isolated read-only archive + shared file inventory")


if __name__ == "__main__":
    if not __debug__ or os.getenv("PHASE5_LAB") != "1" or os.getenv("SUPER_AGENT_DATABASE_URL") != DSN:
        raise SystemExit("Use phase5_drill.py")
    role, = sys.argv[1:]
    with patch("super_agent.runtime.opensandbox_executor.OpenSandboxSdkClient",
               return_value=PersistentSandbox(Path("/tmp/sandbox"))):
        if role in ("worker-a", "worker-b"):
            worker(role == "worker-a")
        elif role in ("coord-a", "coord-b"):
            coordinate()
        else:
            {"seed": seed, "verify": verify, "reader": read_bundle}[role]()
