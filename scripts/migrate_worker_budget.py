"""Offline migration for an existing Super-Agent deployment. See docs/budget-migration.md."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager, ExitStack
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from uuid import UUID

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.backup.backup_sqlite import sha256_file
from super_agent.config import Config
from super_agent.infrastructure.budget_import import (
    FIELDS, TABLES, MigrationError, digest, histories, original_digest, read_source, require, row_digest, totals,
)
from super_agent.infrastructure.budget_schema import VERSION
from super_agent.infrastructure.postgres_budget import PostgresLedger, policy
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.infrastructure.process_lock import StateLock
from super_agent.runtime.worker_budget import task_token_limit, task_token_usage

ACTIONS = ("preflight", "import", "verify", "activate", "status", "audit", "freeze", "rollback", "resume", "abort")
# Runs in the very same transaction as reservations, auxiliary calls and corrections.
# A rolled-back startup probe cannot trip the irreversible boundary.
GUARD = """
CREATE OR REPLACE FUNCTION super_agent_budget_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    target text;
    phase text;
BEGIN
    target := CASE WHEN TG_OP='DELETE' THEN OLD.ledger_id ELSE NEW.ledger_id END;
    IF TG_OP='UPDATE' AND OLD.ledger_id <> NEW.ledger_id THEN
        RAISE EXCEPTION 'budget identity change';
    END IF;
    SELECT state INTO phase FROM budget_ledgers WHERE ledger_id=target FOR SHARE;
    IF phase = 'frozen' OR EXISTS (SELECT 1 FROM budget_imports
            WHERE ledger_id=target AND retired_at IS NOT NULL) THEN
        RAISE EXCEPTION 'budget ledger frozen';
    END IF;
    IF phase = 'active' THEN
        UPDATE budget_imports SET first_write_at=clock_timestamp()
            WHERE ledger_id=target AND first_write_at IS NULL;
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$"""
TRIGGER = """CREATE OR REPLACE TRIGGER budget_cutover_guard
BEFORE INSERT OR UPDATE OR DELETE ON budget_entries
FOR EACH ROW EXECUTE FUNCTION super_agent_budget_guard()"""


class Maintenance:
    """One advisory-locked connection. Runtime ledger probes use nested savepoints."""

    def __init__(self, conn):
        self.conn = conn

    def sample(self, *_):
        pass

    @contextmanager
    def tx(self, *, write=True):
        from super_agent.infrastructure.postgres_pool import Transaction
        with self.conn.transaction():
            yield Transaction(self.conn, write, self)

    independent_tx = tx


def exists(db, table):
    return db.execute("SELECT to_regclass(?) AS name", (table,)).fetchone()["name"] is not None


def idle(db):
    for table, states in (
        ("tasks", ["running", "queued", "pausing", "executing"]),
        ("assignments", ["running", "claimed", "assigned", "executing"]),
        ("background_jobs", ["running", "pending", "starting", "needs_review"]),
        ("message_inbox", ["queued", "processing"]),
        ("model_call_attempts", ["started"]),
    ):
        if exists(db, table):
            require(not db.execute(f"SELECT 1 FROM {table} WHERE status=ANY(?) LIMIT 1",
                                   (states,)).fetchone(), "unfinished work in " + table)


def references(db, source, records, current=None):
    tasks = {r["task_id"] for r in records.values()}
    found = db.execute("SELECT id FROM tasks WHERE id=ANY(?)", (list(tasks),)).fetchall()
    require(tasks == {r["id"] for r in found}, "unrelated or missing business tasks")
    charges = {r["task_id"] for r in records.values() if r["kind"] == "charge"}
    refs = db.execute("SELECT task_id,budget_ref,FALSE AS before_execution FROM ctx_checkpoints UNION ALL "
                      "SELECT s.task_id,s.state_json::jsonb->>'budget_ref',"
                      "t.status='failed' AND s.state_json::jsonb->'completed_steps'='[]'::jsonb AND "
                      "NOT EXISTS (SELECT 1 FROM ctx_checkpoints c WHERE c.task_id=s.task_id) "
                      "FROM ctx_task_states s LEFT JOIN tasks t ON t.id=s.task_id").fetchall()
    for row in refs:
        ref = row["budget_ref"]
        if not ref or (current and ref == current):
            continue
        # A failed initialization may have auxiliary calls but no execution or checkpoint.
        matched = row["task_id"] in charges or (row["before_execution"] and row["task_id"] in tasks)
        require(ref == source and matched, "unmapped checkpoint or missing task charges")
    if exists(db, "model_usage"):
        attempts = {r["attempt_id"]: r for r in records.values()}
        for item in db.execute("SELECT attempt_id,ledger,input_tokens,output_tokens FROM model_usage "
                               "WHERE attempt_id=ANY(?)", (list(attempts),)).fetchall():
            r = attempts[item["attempt_id"]]
            require(item["ledger"] == r["kind"] and all(
                item[k] is None or r[field] is None or item[k] == r[field]
                for k, field in (("input_tokens", "inputs"), ("output_tokens", "outputs"))),
                "journal and source disagree")
    return sum(bool(r["budget_ref"]) for r in refs)


def fence(db, ref, *, action):
    """Stop stale SQLite clients even when an old binary has no PostgreSQL checks."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if action == "install" and "model_activity" not in tables:
        db.execute("CREATE TABLE model_activity(task TEXT,role TEXT,provider TEXT,inputs INTEGER,outputs INTEGER)")
        tables.add("model_activity")
    expected = {}
    for table in TABLES.keys() & tables:
        for verb in ("INSERT", "UPDATE", "DELETE"):
            name = f"budget_frozen_{ref[:16]}_{table}_{verb}"
            expected[name] = (f"CREATE TRIGGER {name} BEFORE {verb} ON {table} "
                              "BEGIN SELECT RAISE(ABORT,'budget ledger migrated'); END")
    actual = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    if not actual and action == "install":
        for sql in expected.values():
            db.execute(sql)
    elif actual or action == "check":
        require(actual == expected and "model_activity" in tables, "SQLite write barrier mismatch")
        if action == "remove":
            for name in expected:
                db.execute(f"DROP TRIGGER {name}")
    return bool(actual)


def load_backup(path, source, ref):
    require(path and path.is_file() and not path.samefile(source), "separate online backup required")
    manifest = json.loads(path.with_suffix(path.suffix + ".manifest.json").read_text("utf-8"))
    checksum = sha256_file(path)
    require(manifest.get("format") == "sqlite-online-backup-v1" and manifest.get("sha256") == checksum
            and manifest.get("quick_check") == "ok" and Path(manifest["source"]).resolve() == source.resolve(),
            "backup identity or checksum mismatch")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as backup:
        backup.execute("BEGIN")
        records = read_source(backup, ref)
    require(sha256_file(path) == checksum, "backup changed")
    return records, checksum


def collect(db, key, records, *, partial=False, live=False):
    """Compare every imported column, including missing values, independently of the insert path."""
    rows = db.execute("""
        SELECT b.*,m.source_id,m.kind AS original_kind,m.task_id AS original_task,m.row_digest
        FROM budget_entries b LEFT JOIN budget_import_rows m USING(ledger_id,attempt_id)
        WHERE b.ledger_id=?""", (key,)).fetchall()
    seen = {}
    for row in rows:
        if live and row["source_id"] is None and row["started_at"] is not None:
            continue
        ident = row["original_kind"], row["source_id"]
        expected = records.get(ident)
        require(expected and row["original_task"] == expected["task_id"]
                and row["row_digest"] == row_digest(expected), "unmatched entry or provenance")
        if live:
            original_digest(db, key, row, row["row_digest"])
        else:
            require(all(row[k] == expected[k] for k in FIELDS), "entry field mismatch")
        seen[ident] = row
    if not partial:
        require(seen.keys() == records.keys(), "missing historical entries")
        if not live:
            require(totals(seen) == totals(records), "group totals mismatch")
    return seen


def stage(store, key, identity, zone, rules, records, batch):
    with store.tx() as db:
        db.execute("LOCK TABLE budget_ledgers IN SHARE ROW EXCLUSIVE MODE")
        require(not db.execute("SELECT 1 FROM budget_ledgers l LEFT JOIN budget_imports m USING(ledger_id) "
                               "WHERE l.ledger_id<>? AND m.retired_at IS NULL", (key,)).fetchone(),
                "other budget ledger exists")
        if not db.execute("SELECT 1 FROM budget_ledgers WHERE ledger_id=?", (key,)).fetchone():
            db.execute("INSERT INTO budget_ledgers VALUES(?,?,'staging',?,?,NULL)", (key, VERSION, zone, rules))
            db.execute("INSERT INTO budget_imports(ledger_id,reference_digest,snapshot_digest,content_digest) "
                       "VALUES(?,?,?,?)", (key, *identity))
        meta = metadata(db, key, identity, zone, rules)
        require(meta["state"] == "staging" and not meta["activated_at"], "ledger is not staging")
        seen = collect(db, key, records, partial=True)
        db.execute("UPDATE budget_ledgers SET verified_at=NULL WHERE ledger_id=?", (key,))
    todo = [(ident, row) for ident, row in records.items() if ident not in seen]
    for start in range(0, len(todo), batch):
        part = todo[start:start + batch]
        with store.tx() as db:
            require(db.execute("SELECT 1 FROM budget_ledgers WHERE ledger_id=? AND state='staging' FOR UPDATE",
                               (key,)).fetchone(), "staging interrupted")
            with store.conn.cursor() as cur:
                cur.executemany("INSERT INTO budget_entries(ledger_id," + ",".join(FIELDS) + ") VALUES(" +
                                ",".join(["%s"] * (1 + len(FIELDS))) + ")",
                                [(key, *(r[k] for k in FIELDS)) for _, r in part])
                cur.executemany("INSERT INTO budget_import_rows VALUES(%s,%s,%s,%s,%s,%s)",
                                [(key, *ident, r["attempt_id"], r["task_id"], row_digest(r)) for ident, r in part])
    return len(todo)


def metadata(db, key, identity, zone, rules, *, retired=False, readonly=False):
    row = db.execute("SELECT l.*,m.* FROM budget_ledgers l JOIN budget_imports m USING(ledger_id) "
                     "WHERE l.ledger_id=?" + ("" if readonly else " FOR UPDATE OF l"), (key,)).fetchone()
    require(row and (retired or not row["retired_at"]) and row["schema_version"] == VERSION
            and row["timezone"] == zone and row["policy"] == rules, "unknown ledger, timezone or policy mismatch")
    require(identity == (row["reference_digest"], row["snapshot_digest"], row["content_digest"]),
            "different migration source or snapshot")
    return row



def dashboard(ledger, snapshot, tasks):
    fields = ("total_tokens", "prompt_tokens", "completion_tokens", "unconfirmed_requests")
    for index in range(0, len(tasks), 400):
        page = tasks[index:index + 400]
        before = task_token_usage(snapshot, page)
        after = ledger.usage(page)
        require(before.keys() == after.keys() and all(
            before[t].get(k) == after[t].get(k) for t in before for k in fields), "dashboard mismatch")


def probe(db, ledger, snapshot, tasks, *, live):
    # Inspect staging and frozen ledgers through the real runtime without publishing the change.
    with db.connection.transaction(force_rollback=True):
        db.execute("UPDATE budget_ledgers SET state='active',verified_at=clock_timestamp() WHERE ledger_id=?",
                   (ledger.id,))
        if not live:
            dashboard(ledger, snapshot, tasks)
        ledger.verify(ledger.reference)


def publish(db, key, ref, proofs):
    db.execute(GUARD)
    db.execute(TRIGGER)
    db.execute("INSERT INTO budget_reference_map VALUES(?,?,clock_timestamp())", (ref, key))
    with db.connection.cursor() as cur:
        cur.executemany("INSERT INTO budget_import_tasks VALUES(%s,%s,%s)",
                        [(key, task, stamp) for task, stamp in proofs.items()])
    db.execute("UPDATE budget_imports SET activated_at=clock_timestamp() WHERE ledger_id=?", (key,))
    db.execute("UPDATE budget_ledgers SET state='active' WHERE ledger_id=?", (key,))


def published(db, key, ref, proofs):
    require(db.execute("SELECT 1 FROM budget_reference_map WHERE ledger_id=? AND reference_digest=?",
                       (key, ref)).fetchone(), "checkpoint mapping mismatch")
    actual = db.execute("SELECT * FROM budget_import_tasks WHERE ledger_id=?", (key,)).fetchall()
    require({r["task_id"]: r["history_digest"] for r in actual} == proofs, "task history mismatch")
    require(db.execute("SELECT 1 FROM pg_trigger WHERE tgrelid='budget_entries'::regclass AND "
                       "tgname='budget_cutover_guard' AND tgenabled IN ('O','A')").fetchone(),
            "missing write guard")


def transition(store, source, args, ledger, identity, rules, records, proofs, report):
    key, action = ledger.id, args.action
    ref = identity[0]
    with store.tx() as db:
        meta = metadata(db, key, identity, args.timezone, rules, retired=action == "rollback")
        phase = meta["state"]
        live = bool(meta["first_write_at"])
        if action == "rollback":
            require(not live, "new business writes exist; keep PostgreSQL frozen and repair forward")
            require(phase != "active", "freeze before rollback")
        db.execute("LOCK TABLE budget_entries,budget_import_rows,budget_import_tasks,budget_reference_map,"
                   "ctx_checkpoints,ctx_task_states IN SHARE ROW EXCLUSIVE MODE")
        references(db, str(ledger.directory / "worker-budget.sqlite"), records, ledger.reference if meta["activated_at"]
                   and action != "rollback" else None)
        if meta["activated_at"] and not meta["retired_at"]:
            fence(source, key.replace("-", ""), action="check")
            published(db, key, ref, proofs)
        if action == "rollback" and not meta["activated_at"]:
            # Abandon a partial import without ever publishing or reusing its rows.
            require(phase == "staging", "unexpected ledger state")
        else:
            collect(db, key, records, live=live)
        if action == "rollback":
            require(not db.execute("SELECT 1 FROM model_usage WHERE budget_ledger_id=? LIMIT 1", (key,)).fetchone(),
                    "new journal references exist")
            db.execute("UPDATE budget_ledgers SET state='staging',verified_at=NULL WHERE ledger_id=?", (key,))
            db.execute("UPDATE budget_imports SET retired_at=coalesce(retired_at,clock_timestamp()) "
                       "WHERE ledger_id=?", (key,))
            db.execute("DELETE FROM budget_reference_map WHERE ledger_id=? AND reference_digest=?", (key, ref))
            report["state"] = "retired"
        else:
            if action == "activate":
                require(phase == "staging" and meta["verified_at"] and not meta["activated_at"],
                        "independent verification required before activation")
                publish(db, key, ref, proofs)
                published(db, key, ref, proofs)
                phase = "active"
            if action == "resume":
                require(phase == "frozen" and meta["activated_at"], "expected frozen ledger")
                db.execute("UPDATE budget_ledgers SET state='active' WHERE ledger_id=?", (key,))
                phase = "active"
            probe(db, ledger, args.snapshot, list(proofs), live=live)
            if phase == "staging":
                db.execute("UPDATE budget_ledgers SET verified_at=clock_timestamp() WHERE ledger_id=?", (key,))
            if action == "activate":
                # Commit the old-file barrier FIRST. A lost PG commit can only leave both sides closed.
                fence(source, key.replace("-", ""), action="install")
                source.commit()
            report.update(state=phase, verified_rows=len(records), live_writes=live,
                          dashboard="baseline" if not live else "new_business_excluded")
    if action == "rollback":
        # Only a confirmed PG retirement may reopen the file. Safe to repeat after a crash.
        fence(source, key.replace("-", ""), action="remove")
        source.commit()


def publish_config(path, original, key):
    """The database is authoritative. Failed publication is recoverable by repeating verify."""
    settings = json.loads(original.decode("utf-8-sig"))
    settings["postgres_budget_ledger_id"] = key
    Config(**settings)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        tmp = Path(pending.name)
        try:
            pending.write((json.dumps(settings, ensure_ascii=False, indent=2) + "\n").encode())
            pending.flush()
            os.fsync(pending.fileno())
            pending.close()
            require(path.read_bytes() == original, "configuration changed during migration")
            tmp.replace(path)
        finally:
            pending.close()
            tmp.unlink(missing_ok=True)


def run(args):
    import psycopg
    from psycopg.rows import dict_row

    action, key = args.action, args.ledger_id
    require(action in ACTIONS and 1 <= args.batch_size <= 5000, "invalid command or batch size")
    if action != "preflight":
        require(key and str(UUID(key)) == key, "canonical ledger UUID required")
    dsn = os.getenv("SUPER_AGENT_DATABASE_URL")
    require(dsn, "SUPER_AGENT_DATABASE_URL required")
    report = {"operation": action}
    with ExitStack() as stack:
        conn = stack.enter_context(psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=5,
                                                  target_session_attrs="read-write"))
        store = Maintenance(conn)
        conn.execute("SET lock_timeout='5s'")
        if action not in ("preflight", "status", "audit"):
            require(conn.execute("SELECT pg_try_advisory_lock(643139742841) AS ok").fetchone()["ok"],
                    "another migration is running")
        if action in ("status", "freeze"):
            with store.tx() as db:
                if action == "freeze":
                    require(db.execute("UPDATE budget_ledgers SET state='frozen' WHERE ledger_id=? "
                                       "AND state IN ('active','frozen') AND EXISTS "
                                       "(SELECT 1 FROM budget_imports WHERE ledger_id=? AND retired_at IS NULL) "
                                       "RETURNING ledger_id", (key, key)).fetchone(), "expected activated ledger")
                row = db.execute("SELECT state,retired_at IS NOT NULL AS retired,verified_at IS NOT NULL AS verified,"
                                 "first_write_at IS NOT NULL AS live_writes FROM budget_ledgers "
                                 "JOIN budget_imports USING(ledger_id) WHERE ledger_id=?", (key,)).fetchone()
                require(row, "unknown migration")
                return dict(report, **row)
        original = args.config.read_bytes() if args.config else None
        cfg = Config(**json.loads(original.decode("utf-8-sig"))) if original is not None else Config()
        require(cfg.postgres_budget_ledger_id in ("", key), "configured for a different ledger")
        publish_local = getattr(args, "publish_config", False)
        if publish_local:
            require(action in ("activate", "verify", "rollback", "resume") and args.config
                    and not args.config.is_symlink(), "require regular configuration and switch operation")
        directory = Path(cfg.shared_state_dir) if cfg.cross_node_enabled else args.state_dir.resolve()
        path = directory / "worker-budget.sqlite"
        require(path.is_file(), "configured source file missing")
        ref = sha256(str(path).encode()).hexdigest()
        readonly = action in ("preflight", "audit")
        if not readonly:
            require(args.writers_stopped and args.backups_verified, "confirm stopped writers and restored backups")
            require(args.state_dir.is_dir(), "state directory missing")
            for name in ("host.lock", "control-plane.lock"):
                stack.enter_context(closing(StateLock(args.state_dir, name)))
        mode = "ro" if readonly else "rw"
        source = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode,
                                                            uri=True, timeout=3)))
        source.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
        records = read_source(source, ref)
        with store.tx() as db:
            if readonly:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            require(db.execute("SELECT 1 FROM pg_timezone_names WHERE name=?", (args.timezone,)).fetchone(),
                    "unknown billing timezone")
            if exists(db, "budget_ledgers"):
                sql = "SELECT 1 FROM budget_ledgers WHERE state IN ('active','frozen')"
                if exists(db, "budget_imports"):
                    sql = ("SELECT 1 FROM budget_ledgers LEFT JOIN budget_imports USING(ledger_id) "
                           "WHERE retired_at IS NULL")
                require(not db.execute(sql + " AND ledger_id<>?", (key or "",)).fetchone(),
                        "target contains another ledger")
            if action != "audit":
                idle(db)
            report["references"] = references(db, str(path), records,
                f"pg-budget:v{VERSION}:{key}" if action in ("audit", "verify", "resume") else None)
        proofs = histories(records)
        groups = totals(records)
        summary = Counter()
        for counts in groups.values():
            summary.update(counts)
        report.update(rows=len(records), tasks=len(proofs), groups=len(groups), totals=dict(summary),
                      content_digest=digest(sorted(proofs.items())))
        if action == "preflight":
            require(not fence(source, "", action="inspect"), "source already fenced")
            return report
        if action == "abort":
            # The unfenced file is still authoritative even when a stale writer changed it.
            require(not fence(source, "", action="inspect") and not cfg.postgres_budget_ledger_id,
                    "cannot abandon fenced migration")
            with store.tx() as db:
                require(db.execute("UPDATE budget_imports m SET retired_at=clock_timestamp() "
                                   "FROM budget_ledgers l WHERE l.ledger_id=m.ledger_id AND l.state='staging' "
                                   "AND m.ledger_id=? AND m.reference_digest=? AND m.activated_at IS NULL "
                                   "AND m.first_write_at IS NULL AND m.retired_at IS NULL RETURNING m.ledger_id",
                                   (key, ref)).fetchone(), "expected unpublished staging import")
            return dict(report, state="retired")
        snapshot, checksum = load_backup(args.snapshot, path, ref)
        require(records == snapshot, "source changed since backup")
        identity = ref, checksum, report["content_digest"]
        rules = policy(cfg, task_token_limit(directory, cfg.executor_task_tokens))
        ledger = PostgresLedger(store, replace(cfg, postgres_budget_ledger_id=key), directory)
        if action == "audit":
            require(cfg.postgres_budget_ledger_id == key, "published configuration required")
            fence(source, key.replace("-", ""), action="check")
            with store.tx() as db:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                meta = metadata(db, key, identity, args.timezone, rules, readonly=True)
                require(meta["state"] == "active" and meta["activated_at"], "expected active ledger")
                live = bool(meta["first_write_at"])
                published(db, key, ref, proofs)
                collect(db, key, records, live=live)
                if not live:
                    dashboard(ledger, args.snapshot, list(proofs))
                report.update(verified_rows=len(records), live_writes=live, state="active")
            return report
        if action == "import":
            require(not cfg.postgres_budget_ledger_id, "configuration published too early")
            require(not fence(source, "", action="inspect"), "source already fenced")
            # Only this explicit operation upgrades the existing application schema.
            with closing(PostgresStore(dsn, config=cfg)):
                pass
            report["inserted"] = stage(store, key, identity, args.timezone, rules, snapshot, args.batch_size)
            report["state"] = "staging"
        else:
            transition(store, source, args, ledger, identity, rules, snapshot, proofs, report)
        if publish_local:
            require(report["state"] in ("active", "retired"), "cannot configure staging or frozen ledger")
            publish_config(args.config, original, key if report["state"] == "active" else "")
            report["configured"] = True
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--state-dir", type=Path, default=Path("log"))
    local = Path("config.local.json")
    parser.add_argument("--config", type=Path, default=local if local.is_file() else None)
    parser.add_argument("--timezone")
    parser.add_argument("--ledger-id")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--writers-stopped", action="store_true")
    parser.add_argument("--backups-verified", action="store_true")
    parser.add_argument("--publish-config", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = run(args)
    except Exception as exc:
        # Driver diagnostics may contain a connection string, task, path or parameter values.
        print(json.dumps({"ok": False, "error": str(exc) if isinstance(exc, MigrationError)
                          else type(exc).__name__}))
        return 1
    print(json.dumps(dict(report, ok=True), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
