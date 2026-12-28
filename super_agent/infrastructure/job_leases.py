"""Per-job ownership, checkpoints and callback handoff shared by both SQL backends."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
from uuid import uuid4

from ..domain.clock import now
from ..domain.errors import UserError
from .traffic import Overloaded
from .projects import active_for_admission


COLUMNS = {
    "owner_id": "TEXT", "generation": "BIGINT NOT NULL DEFAULT 0",
    "heartbeat_ms": "BIGINT", "lease_until_ms": "BIGINT", "cancel_requested_ms": "BIGINT",
    "completed_steps": "INTEGER NOT NULL DEFAULT 0", "total_steps": "INTEGER",
    "job_repository": "TEXT", "project_id": "TEXT", "callback_actor": "TEXT", "callback_thread": "TEXT",
    "callback_state": "TEXT NOT NULL DEFAULT 'off'", "callback_receipt_id": "TEXT",
    "callback_attempts": "INTEGER NOT NULL DEFAULT 0", "callback_due_ms": "BIGINT NOT NULL DEFAULT 0",
}


def migrate(db, backend):
    if backend == "sqlite":
        existing = {r["name"] for r in db.execute("PRAGMA table_info(background_jobs)")}
    else:
        existing = {r["column_name"] for r in db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='background_jobs'")}
    for name, definition in COLUMNS.items():
        if name not in existing:
            db.execute(f"ALTER TABLE background_jobs ADD COLUMN {name} {definition}")
    db.execute("CREATE INDEX IF NOT EXISTS job_expiry ON background_jobs(job_repository,lease_until_ms,id) "
               "WHERE status='running'")
    db.execute("CREATE INDEX IF NOT EXISTS job_callbacks ON background_jobs(job_repository,callback_due_ms,id) "
               "WHERE callback_state='pending'")
    db.execute("CREATE INDEX IF NOT EXISTS job_attention ON background_jobs(status,callback_state) "
               "WHERE status IN ('running','needs_review') OR callback_state='needs_review'")


def clock_sql(backend):
    if backend == "postgresql":
        return "CAST(EXTRACT(EPOCH FROM clock_timestamp()) * 1000 AS BIGINT)"
    return "CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)"


class LostJobLease(Exception):
    """The caller may clean up its own resources, but may no longer publish."""


@dataclass(frozen=True)
class Lease:
    job_id: str
    owner: str
    generation: int


class JobLeases:
    def __init__(self, store, config, bus):
        self.store = store
        self.repo = config.repository
        self.owner = uuid4().hex
        self.ttl = config.job_lease_seconds * 1000
        self.bus = bus
        self.clock = clock_sql(store.backend)
        self.lock = " FOR UPDATE" if store.backend == "postgresql" else ""
        self.skip = " FOR UPDATE SKIP LOCKED" if self.lock else ""

    def _time(self, db):
        return db.execute(f"SELECT {self.clock} AS ms").fetchone()["ms"]

    @contextmanager
    def _change(self):
        events = []
        deadlines = []
        with self.store.tx() as db:
            def emit(row, name, **fields):
                payload = dict(job_id=row["id"], generation=row["generation"], **fields)
                seq = self.store.write_realtime_event(db, row["thread_id"], name, self.bus.origin_id, payload)
                events.append((row["thread_id"], name, payload, seq))
                if name != "job.cancel_requested":
                    deadlines.append(row["lease_until_ms"])
            yield db, emit
            if deadlines and self._time(db) >= min(deadlines):
                raise LostJobLease()
        for event in events:
            self.bus.publish_local(*event)

    def create(self, job, total_limit, thread_limit):
        with self._change() as (db, emit):
            self.store.lock_event_key(db, "capacity", "background_jobs")
            if job.get("project_id") and not active_for_admission(db, self.store.backend, job["project_id"]):
                raise UserError("Background job project is not active")
            # Cleanup takes the same short admission lock before retiring a
            # checkout. A caller may have resolved cwd just before that commit.
            for directory in (Path(job["cwd"]), *Path(job["cwd"]).parents):
                if directory.name.lower() == "repo" and len(directory.parent.name) == 32:
                    if db.execute("SELECT 1 FROM worker_worktrees WHERE assignment_id=? "
                                  "AND state IN ('removing','ref_pending','reclaimed')",
                                  (directory.parent.name.lower(),)).fetchone():
                        raise UserError("Background job workspace has been retired")
            counts = db.execute(
                "SELECT count(*) AS total,count(CASE WHEN thread_id=? THEN 1 END) AS local_count "
                "FROM background_jobs WHERE status='running' AND generation>0", (job["thread_id"],)).fetchone()
            if counts["total"] >= total_limit:
                raise UserError("too many active background jobs")
            if counts["local_count"] >= thread_limit:
                raise UserError("too many active background jobs for this Thread")
            if job["task_id"]:
                ticket = db.execute("SELECT thread_id FROM tickets WHERE id=?", (job["task_id"],)).fetchone()
                if ticket and ticket["thread_id"] != job["thread_id"]:
                    raise UserError("Background job task does not belong to this Thread")
            binding = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?",
                                 (job["thread_id"],)).fetchone()
            if binding and binding["project_id"]:
                if job["project_id"] and binding["project_id"] != job["project_id"]:
                    raise UserError("Background job does not match the Thread project")
                job["project_id"] = binding["project_id"]
            ms = self._time(db)
            db.execute(
                "INSERT INTO background_jobs(id,thread_id,task_id,project_id,label,mode,command_json,cwd,"
                "status,started_at,updated_at,owner_id,generation,heartbeat_ms,lease_until_ms,total_steps,"
                "job_repository,callback_actor,callback_thread,callback_state) "
                "VALUES(?,?,?,?,?,?,?,?,'running',?,?,?,1,?,?,?,?,?,?,?)",
                (job["id"], job["thread_id"], job["task_id"], job["project_id"], job["label"], job["mode"],
                 json.dumps(job["command"]), job["cwd"], job["started_at"], job["started_at"], self.owner,
                 ms, ms + self.ttl, job["total_steps"], self.repo, job["callback_actor"],
                 job["callback_thread"], job["callback_state"]))
            row = db.execute("SELECT * FROM background_jobs WHERE id=?", (job["id"],)).fetchone()
            emit(row, "job.started", label=row["label"], status="running", mode=row["mode"],
                 started_at=row["started_at"])
        return Lease(row["id"], self.owner, 1), self.store._decode_job_row(row)

    def _current(self, db, lease):
        row = db.execute("SELECT * FROM background_jobs WHERE id=?" + self.lock, (lease.job_id,)).fetchone()
        if (not row or row["status"] != "running" or row["owner_id"] != lease.owner
                or self.owner != lease.owner or row["generation"] != lease.generation
                or row["job_repository"] != self.repo or (row["lease_until_ms"] or 0) <= self._time(db)):
            raise LostJobLease()
        return row

    def _update(self, db, row, changes, args):
        # The clock is sampled again after any row-lock wait. Expiry alone fences
        # the writer, even if the replacement has not yet claimed the job.
        updated = db.execute(
            f"UPDATE background_jobs SET {changes},updated_at=? WHERE id=? AND owner_id=? AND generation=? "
            f"AND status='running' AND lease_until_ms>{self.clock}",
            (*args, now(), row["id"], self.owner, row["generation"]))
        if updated.rowcount != 1:
            raise LostJobLease()

    def heartbeat(self, lease):
        with self.store.tx() as db:
            row = self._current(db, lease)
            ms = self._time(db)
            self._update(db, row, "heartbeat_ms=?,lease_until_ms=?", (ms, ms + self.ttl))
            return row["cancel_requested_ms"] is not None

    def output(self, lease, line, step=None):
        with self._change() as (db, emit):
            row = self._current(db, lease)
            if row["cancel_requested_ms"] is not None:
                return None
            if step is not None and (step != row["completed_steps"] + 1 or step > row["total_steps"]):
                raise LostJobLease()
            tail = json.loads(row["output_tail_json"])
            size = row["output_bytes"] + len(line.encode("utf-8", errors="replace"))
            self._update(db, row, "output_tail_json=?,output_bytes=?,completed_steps=?",
                         (json.dumps(tail[-99:] + [line]), size, step or row["completed_steps"]))
            emit(row, "job.output", line=line)
            return size

    def finish(self, lease, status, exit_code=None, error=None):
        with self._change() as (db, emit):
            row = self._current(db, lease)
            if row["cancel_requested_ms"] is not None and status != "needs_review":
                status, exit_code, error = "cancelled", None, None
            if status == "completed" and row["mode"] == "simulation" and row["completed_steps"] != row["total_steps"]:
                raise LostJobLease()
            notify = row["callback_state"] == "enabled" and status in ("completed", "failed", "timed_out")
            stamp = None if status == "needs_review" else now()
            self._update(db, row, "status=?,finished_at=?,exit_code=?,error=?,callback_state=?,lease_until_ms=NULL",
                         (status, stamp, exit_code, error, "pending" if notify else "off"))
            emit(row, "job." + status, label=row["label"], status=status, exit_code=exit_code,
                 error=error, finished_at=stamp)
        return notify

    def cancel(self, job_id):
        with self._change() as (db, emit):
            row = db.execute("SELECT * FROM background_jobs WHERE id=?" + self.lock, (job_id,)).fetchone()
            if not row or row["job_repository"] not in (None, self.repo):
                raise KeyError(job_id)
            if row["status"] == "running" and row["cancel_requested_ms"] is None:
                if not row["owner_id"] or not row["generation"]:
                    raise UserError("Unowned historical job requires manual verification")
                db.execute(f"UPDATE background_jobs SET cancel_requested_ms={self.clock},updated_at=? "
                           "WHERE id=? AND generation=? AND status='running'", (now(), job_id, row["generation"]))
                emit(row, "job.cancel_requested", cancel_requested=True)
        return self.store.get_background_job(job_id)

    def claim_expired(self):
        with self._change() as (db, emit):
            row = db.execute(
                "SELECT * FROM background_jobs WHERE status='running' AND job_repository=? "
                f"AND owner_id IS NOT NULL AND generation>0 AND lease_until_ms<={self.clock} "
                "ORDER BY lease_until_ms,id LIMIT 1" + self.skip, (self.repo,)).fetchone()
            if not row:
                return None
            ms = self._time(db)
            changed = db.execute(
                "UPDATE background_jobs SET owner_id=?,generation=generation+1,heartbeat_ms=?,lease_until_ms=?,"
                "updated_at=? WHERE id=? AND status='running' AND generation=? AND owner_id=? AND lease_until_ms<=?",
                (self.owner, ms, ms + self.ttl, now(), row["id"], row["generation"], row["owner_id"], ms))
            if changed.rowcount != 1:
                return None
            job = self.store._decode_job_row(db.execute(
                "SELECT * FROM background_jobs WHERE id=?", (row["id"],)).fetchone())
            emit(job, "job.recovered", status="running")
        return Lease(job["id"], self.owner, job["generation"]), job

    def relay_one(self, inbox):
        # The job row doubles as an outbox. No provider call or thread wake-up under this lock.
        with self.store.tx() as db:
            row = db.execute(
                "SELECT * FROM background_jobs WHERE job_repository=? AND callback_state='pending' "
                f"AND callback_due_ms<={self.clock} ORDER BY callback_due_ms,id LIMIT 1" + self.skip,
                (self.repo,)).fetchone()
            if not row:
                return False
            receipt = None
            attempts = row["callback_attempts"] + 1
            # A capacity refusal can follow a staged insert. Roll back the
            # receipt but keep the callback's retry accounting in this transaction.
            db.execute("SAVEPOINT callback_admission")
            try:
                receipt = inbox.insert_job_result(db, row)
                state = "queued"
            except Overloaded:
                db.execute("ROLLBACK TO SAVEPOINT callback_admission")
                state = "pending" if attempts < 12 else "needs_review"
            except UserError:
                db.execute("ROLLBACK TO SAVEPOINT callback_admission")
                state = "needs_review"
            db.execute("RELEASE SAVEPOINT callback_admission")
            db.execute(
                "UPDATE background_jobs SET callback_state=?,callback_receipt_id=?,callback_attempts=?,"
                "callback_due_ms=?,updated_at=? WHERE id=? AND generation=? AND callback_state='pending'",
                (state, receipt, attempts, self._time(db) + min(60, 2 ** min(attempts, 6)) * 1000,
                 now(), row["id"], row["generation"]))
        return True
