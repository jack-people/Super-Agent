"""Optional real-PostgreSQL, independent-root cross-node takeover acceptance."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.runtime.cross_node import _ownership_source_ok
from super_agent.runtime.shared_storage import initialize_storage
from super_agent.runtime.workspace_binding import read_repo_head

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from p1_test_paths import cleanup_temporary_directory, short_temporary_directory
from p2_long_task_worker import ensure_repo
from p3_cross_node_worker import node_config


class P3CrossNodeTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("SUPER_AGENT_P3_TEST_DATABASE_URL"),
                         "requires a new dedicated PostgreSQL *_test database")
    def test_two_independent_worker_roots_restore_and_deliver(self):
        self._takeover(os.environ["SUPER_AGENT_P3_TEST_DATABASE_URL"])

    @unittest.skipUnless(os.getenv("SUPER_AGENT_P3_BUDGET_TEST_DATABASE_URL"),
                         "requires a separate empty PostgreSQL budget takeover *_test database")
    def test_postgres_budget_survives_independent_worker_takeover(self):
        self._takeover(os.environ["SUPER_AGENT_P3_BUDGET_TEST_DATABASE_URL"], pending=True)

    def _takeover(self, dsn, *, pending=False):
        ledger_id = str(uuid4())
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as connection:
            name = connection.execute("SELECT current_database()").fetchone()[0]
            self.assertTrue(name.endswith("_test"), "dedicated test database is required")
            existing = connection.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'"
            ).fetchone()[0]
            self.assertEqual(existing, 0, "refusing to modify an existing schema")
        self.assertEqual(_ownership_source_ok(dsn)["reason"], "postgres_ownership_schema_unavailable")
        store = PostgresStore(dsn)
        store.close()
        temporary = short_temporary_directory("sa-p3-node-")
        self.addCleanup(cleanup_temporary_directory, temporary)
        root = Path(temporary.name).resolve()
        shared = root / "shared"
        (shared / "snapshots").mkdir(parents=True)
        repo = ensure_repo(shared, line_ending="lf")
        cfg = node_config(repo)
        from super_agent.infrastructure.postgres_budget import policy
        with psycopg.connect(dsn) as connection:
            connection.execute("INSERT INTO budget_ledgers VALUES(%s,1,'active','UTC',%s,now())",
                               (ledger_id, policy(cfg, cfg.executor_task_tokens)))
        env = dict(os.environ, PYTHONUTF8="1", SUPER_AGENT_P3_TEST_DATABASE_URL=dsn,
                   SUPER_AGENT_P3_STORAGE_ID=initialize_storage(shared, shared / "snapshots", read_repo_head(repo)),
                   SUPER_AGENT_P3_LEDGER_ID=ledger_id, SUPER_AGENT_P3_PENDING=str(int(pending)))
        worker = HERE / "p3_cross_node_worker.py"

        def diagnostic(stderr):
            safe = stderr or ""
            for secret in (dsn, os.getenv("PGPASSWORD", ""), unquote(urlsplit(dsn).password or "")):
                if secret:
                    safe = safe.replace(secret, "[REDACTED]")
            return safe[-1800:]

        def spawn(mode):
            return subprocess.Popen([sys.executable, "-B", str(worker), "--root", str(root), "--mode", mode],
                                    cwd=HERE.parent, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8")

        pre = spawn("pre")
        ready = root / "ready.json"
        try:
            deadline = time.monotonic() + 150
            while not ready.exists() and pre.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            if pre.poll() is not None:
                _, err = pre.communicate(timeout=5)
                self.fail(f"pre node exited before checkpoint ({pre.returncode}): {diagnostic(err)}")
            self.assertTrue(ready.is_file(), "node A checkpoint not persisted")
            self.assertEqual(json.loads(ready.read_text(encoding="utf-8"))["main_requests"], 34)
            with psycopg.connect(dsn) as connection:
                prior, epoch, owner = connection.execute(
                    "SELECT c.assignment,c.epoch,a.worker_id FROM ctx_checkpoints c "
                    "JOIN assignments a ON a.id=c.assignment WHERE a.lease_until_ms > "
                    "extract(epoch FROM clock_timestamp())*1000 AND a.status='running'").fetchone()
                self.assertTrue(owner.startswith("worker:"))
            pre.kill()
            pre.wait(timeout=15)
        finally:
            if pre.poll() is None:
                pre.kill()
                pre.wait(timeout=15)
            for stream in (pre.stdout, pre.stderr):
                if stream:
                    stream.close()

        # Make A's entire private root inaccessible at its original path.
        # B can only reuse the shared stable Git baseline, ledger, snapshots,
        # and the common PostgreSQL store. The sandbox is also private.
        a = root / "node-a"
        offline = root / "node-a-offline"
        a.rename(offline)
        with psycopg.connect(dsn) as connection:
            task_id, ref = connection.execute("SELECT task_id,snapshot_ref FROM ctx_checkpoints").fetchone()
            self.assertTrue(ref.startswith("workspace_snapshot:snap-v2-"), ref)
            from super_agent.runtime.tool_artifacts import ToolArtifacts
            snapshots = ToolArtifacts(shared / "snapshots", None, storage_id=env["SUPER_AGENT_P3_STORAGE_ID"])
            bundle = snapshots.load(task_id, ref.split(":")[1], ref.split("snap-v2-")[1])
            self.assertEqual(bundle["notes.txt"], b"note round 30\n")
        start = time.monotonic()
        post = spawn("post")
        try:
            _, err = post.communicate(timeout=220)
        finally:
            if post.poll() is None:
                post.kill()
                post.wait(timeout=15)
            for stream in (post.stdout, post.stderr):
                if stream:
                    stream.close()
        self.assertEqual(post.returncode, 0, diagnostic(err))
        print(f"P3 to delivery and process exit: {time.monotonic() - start:.3f}s, pending={pending}")
        self.assertFalse(a.exists(), "node B used node A's private state path")
        wiring_a = json.loads((offline / "wiring.json").read_text(encoding="utf-8"))
        wiring_b = json.loads((root / "node-b" / "wiring.json").read_text(encoding="utf-8"))
        self.assertEqual(wiring_a["budget_path"], wiring_b["budget_path"])
        self.assertEqual(wiring_a["output_path"], wiring_b["output_path"])
        self.assertNotEqual(wiring_a["state_dir"], wiring_b["state_dir"])
        report = json.loads((root / "post_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["task_status"], "ready_for_review", report.get("task_error"))
        self.assertEqual(report["execute_error"], "")
        self.assertEqual(report["restore"]["status"], "restored")
        self.assertTrue(report["restore"]["restore_allowed"])
        self.assertEqual(report["main_requests"], 16)
        self.assertEqual(report["outbox_statuses"], ["ready_for_review"])
        self.assertEqual(report["worktree_app"], "def run():\n    return 'v2'\n")
        self.assertEqual(report["shadow"]["diff"], 0)
        operations = (root / "node-b/sandbox/ops.jsonl").read_text(encoding="utf-8").splitlines()
        upload = next(json.loads(op) for op in operations if json.loads(op)["op"] == "upload")
        self.assertEqual(upload["files"]["notes.txt"]["sha256"], hashlib.sha256(bundle["notes.txt"]).hexdigest())
        (root / "node-b").rename(root / "node-b-offline")
        from p3_cross_node_worker import read_delivery
        from super_agent.domain.errors import UserError
        path = read_delivery(root, task_id, env)
        original = (path / "delivery.zip").read_bytes()
        path.rename(root / "offline-export")
        self.assertEqual(read_delivery(root, task_id, env), path)
        self.assertEqual((path / "delivery.zip").read_bytes(), original)
        self.assertEqual(len(list((shared / "out").glob("*/v*/delivery.zip"))), 1)
        with psycopg.connect(dsn) as connection:
            result = json.loads(connection.execute("SELECT result FROM tasks WHERE id=%s", (task_id,)).fetchone()[0])
        snapshot = shared / "snapshots" / (result["snapshot_id"] + ".json")
        backup = snapshot.read_bytes()
        snapshot.write_bytes(backup[:32])
        with self.assertRaisesRegex(UserError, "完整性"):
            read_delivery(root, task_id, env)
        snapshot.write_bytes(backup)
        self.assertEqual(read_delivery(root, task_id, env), path)
        self.assertFalse(a.exists() or (root / "node-b").exists())
        self.assertFalse((shared / "worker-budget.sqlite").exists())
        self.assertEqual(wiring_b["budget_path"], "pg-budget:v1:" + ledger_id)
        with psycopg.connect(dsn) as connection:
            charges = connection.execute(
                "SELECT role,count(*),count(DISTINCT b.attempt_id),count(*) FILTER(WHERE "
                "b.status='settled' AND u.reconciliation='matched') FROM budget_entries b "
                "LEFT JOIN model_usage u USING(attempt_id) WHERE kind='charge' AND task_id=%s "
                "AND ledger_id=%s AND b.status<>'released' GROUP BY role", (report["task_id"], ledger_id)).fetchall()
            by_role = {role: (count, distinct, matched) for role, count, distinct, matched in charges}
            self.assertEqual(by_role["executor"], (50, 50, 50))
            self.assertGreater(by_role["context_review"][0], 0)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM budget_entries b FULL JOIN model_usage u USING(attempt_id) "
                "WHERE b.status IS DISTINCT FROM 'released' AND (b.status IS DISTINCT FROM 'settled' "
                "OR b.disputed OR u.reconciliation IS DISTINCT FROM 'matched' "
                "OR b.ledger_id IS DISTINCT FROM u.budget_ledger_id)").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT budget_ref FROM ctx_checkpoints WHERE task_id=%s",
                                                (report["task_id"],)).fetchone()[0], wiring_b["budget_path"])
            assignments = connection.execute(
                "SELECT id,worker_id,status FROM assignments WHERE ticket_id=%s "
                "AND lease_until_ms IS NOT NULL ORDER BY attempt_no", (task_id,)).fetchall()
            self.assertEqual([row[2] for row in assignments], ["interrupted", "succeeded"])
            self.assertEqual(assignments[0][:2], (prior, owner))
            self.assertNotEqual(assignments[1][1], owner)
            latest, new_epoch = connection.execute(
                "SELECT assignment,epoch FROM ctx_checkpoints WHERE task_id=%s", (task_id,)).fetchone()
            self.assertEqual(latest, assignments[1][0])
            self.assertGreater(new_epoch, epoch)
            charged = connection.execute(
                "SELECT assignment_id,count(*),sum(tokens),sum(nano_usd) FROM budget_entries "
                "WHERE task_id=%s AND kind='charge' AND role='executor' AND status='settled' "
                "GROUP BY assignment_id", (task_id,)).fetchall()
            self.assertCountEqual(charged, [(prior, 34, 4080, 4760000), (latest, 16, 1920, 2240000)])
            released = connection.execute(
                "SELECT count(*) FROM budget_entries b JOIN budget_audit a USING(ledger_id,attempt_id) "
                "WHERE b.assignment_id=%s AND b.status='released' AND a.action='release' "
                "AND a.evidence_ref='fixture.no-send'", (prior,)).fetchone()[0]
            self.assertEqual(released, int(pending))
