"""Incremental persistence for context state, dependencies and checkpoints.

The same SQL is used for SQLite and PostgreSQL.  A worker can either reuse the
control-plane Store (``ContextStore(store)``) or open a dedicated SQLite file
(``ContextStore.sqlite(path)``); both expose the same transactional surface.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import uuid
from typing import Any, Iterator

from ...domain.clock import now
from ...infrastructure import interactions
from ...infrastructure.memory_versions import seed_baseline
from .memory_trials import TRIAL_DDL, seed_trial_history
from .models import (
    Checkpoint,
    Dependency,
    InfoObject,
    MemoryCandidate,
    TaskState,
    WorkItem,
    compact_json,
)

SCHEMA_VERSION = 6


class InstructionLeaseLost(RuntimeError):
    """The context owner or execution epoch changed before application."""


class SessionLogConflict(RuntimeError):
    """A durable session event id was reused with a different payload digest."""

_DDL = (
    "CREATE TABLE IF NOT EXISTS ctx_schema_version ("
    "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS ctx_task_states ("
    "task_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, instruction_version INTEGER NOT NULL,"
    " state_json TEXT NOT NULL, lease_owner TEXT NOT NULL DEFAULT '',"
    " lease_until TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS ctx_instructions ("
    "task_id TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE,"
    " text TEXT NOT NULL, author TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL,"
    " applied INTEGER NOT NULL DEFAULT 0, supersedes TEXT NOT NULL DEFAULT '',"
    " kind TEXT NOT NULL DEFAULT 'text', delta_json TEXT NOT NULL DEFAULT '',"
    " PRIMARY KEY(task_id,seq))",
    "CREATE INDEX IF NOT EXISTS ctx_instructions_pending ON ctx_instructions(task_id,applied,seq)",
    "CREATE TABLE IF NOT EXISTS ctx_info ("
    "object_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, source_step TEXT NOT NULL DEFAULT '',"
    " info_type TEXT NOT NULL DEFAULT '', content_ref TEXT NOT NULL DEFAULT '',"
    " source_version TEXT NOT NULL DEFAULT '', content_sha256 TEXT NOT NULL DEFAULT '',"
    " summary TEXT NOT NULL DEFAULT '', recoverable INTEGER NOT NULL DEFAULT 1,"
    " est_tokens INTEGER NOT NULL DEFAULT 0, last_access TEXT NOT NULL DEFAULT '',"
    " retention TEXT NOT NULL DEFAULT 'temporary', status TEXT NOT NULL DEFAULT 'valid',"
    " content TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS ctx_info_task ON ctx_info(task_id,info_type,status)",
    "CREATE INDEX IF NOT EXISTS ctx_info_hash ON ctx_info(task_id,content_sha256)",
    "CREATE TABLE IF NOT EXISTS ctx_dependencies ("
    "task_id TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, dst_version TEXT NOT NULL DEFAULT '',"
    " relation TEXT NOT NULL, strength TEXT NOT NULL DEFAULT 'soft',"
    " origin TEXT NOT NULL DEFAULT 'model', reason TEXT NOT NULL DEFAULT '',"
    " status TEXT NOT NULL DEFAULT 'active', PRIMARY KEY(task_id,src,dst,relation))",
    "CREATE INDEX IF NOT EXISTS ctx_dependencies_dst ON ctx_dependencies(task_id,dst)",
    "CREATE TABLE IF NOT EXISTS ctx_workset ("
    "task_id TEXT NOT NULL, step_id TEXT NOT NULL, info_id TEXT NOT NULL,"
    " level TEXT NOT NULL DEFAULT 'L0', loaded_turn INTEGER NOT NULL DEFAULT 0,"
    " est_tokens INTEGER NOT NULL DEFAULT 0, expires_step TEXT NOT NULL DEFAULT '',"
    " PRIMARY KEY(task_id,step_id,info_id))",
    "CREATE TABLE IF NOT EXISTS ctx_pins ("
    "task_id TEXT NOT NULL, info_id TEXT NOT NULL, pin_step TEXT NOT NULL DEFAULT '',"
    " expires_step TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',"
    " est_tokens INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',"
    " created_at TEXT NOT NULL, PRIMARY KEY(task_id,info_id))",
    "CREATE INDEX IF NOT EXISTS ctx_pins_task ON ctx_pins(task_id,status)",
    "CREATE TABLE IF NOT EXISTS ctx_checkpoints ("
    "task_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,"
    " lease_owner TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',"
    " snapshot_sha256 TEXT NOT NULL DEFAULT '', snapshot_ref TEXT NOT NULL DEFAULT '',"
    " pending_json TEXT NOT NULL DEFAULT '[]', evidence_json TEXT NOT NULL DEFAULT '[]',"
    " budget_ref TEXT NOT NULL DEFAULT '', next_action TEXT NOT NULL DEFAULT '',"
    " last_seq INTEGER NOT NULL DEFAULT 0, assignment TEXT NOT NULL DEFAULT '',"
    " epoch INTEGER NOT NULL DEFAULT 0, tools_version TEXT NOT NULL DEFAULT '',"
    " prompt_version TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,"
    " project TEXT NOT NULL DEFAULT '', state_revision INTEGER NOT NULL DEFAULT 0,"
    " workset_ref TEXT NOT NULL DEFAULT '', base_ref TEXT NOT NULL DEFAULT '',"
    " tools_ref TEXT NOT NULL DEFAULT '', history_ref TEXT NOT NULL DEFAULT '',"
    " pressure_json TEXT NOT NULL DEFAULT '{}',"
    " checkpoint_version INTEGER NOT NULL DEFAULT 4)",
    "CREATE TABLE IF NOT EXISTS ctx_artifacts ("
    "artifact_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, project TEXT NOT NULL DEFAULT '',"
    " kind TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL DEFAULT '',"
    " content TEXT NOT NULL DEFAULT '', replayable INTEGER NOT NULL DEFAULT 1,"
    " created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS ctx_artifacts_task ON ctx_artifacts(task_id,kind)",
    "CREATE TABLE IF NOT EXISTS ctx_session_entries ("
    "task_id TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT NOT NULL,"
    " version INTEGER NOT NULL DEFAULT 2, task_revision INTEGER NOT NULL DEFAULT 0,"
    " assignment TEXT NOT NULL DEFAULT '', epoch INTEGER NOT NULL DEFAULT 0,"
    " round INTEGER NOT NULL DEFAULT 0, step_id TEXT NOT NULL DEFAULT '',"
    " kind TEXT NOT NULL, correlation_id TEXT NOT NULL DEFAULT '',"
    " project TEXT NOT NULL DEFAULT '', payload_sha256 TEXT NOT NULL DEFAULT '',"
    " payload_json TEXT NOT NULL DEFAULT '{}', replayable INTEGER NOT NULL DEFAULT 1,"
    " created_at TEXT NOT NULL, PRIMARY KEY(task_id,seq), UNIQUE(task_id,event_id))",
    "CREATE INDEX IF NOT EXISTS ctx_session_entries_cursor ON ctx_session_entries(task_id,seq)",
    "CREATE TABLE IF NOT EXISTS ctx_events ("
    "event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '',"
    " payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS ctx_events_task ON ctx_events(task_id,created_at)",
    "CREATE TABLE IF NOT EXISTS ctx_memory_progress ("
    " task_id TEXT PRIMARY KEY, cursor INTEGER NOT NULL DEFAULT 0,"
    " next_seq INTEGER NOT NULL DEFAULT 1,"
    " lease_owner TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',"
    " lease_token TEXT NOT NULL DEFAULT '', lease_max_seq INTEGER NOT NULL DEFAULT 0,"
    " updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS ctx_memory_events ("
    " task_id TEXT NOT NULL, seq INTEGER NOT NULL, event_id TEXT NOT NULL,"
    " info_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT '',"
    " status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,"
    " PRIMARY KEY(task_id,seq), UNIQUE(task_id,event_id))",
    "CREATE INDEX IF NOT EXISTS ctx_memory_events_pending ON ctx_memory_events(task_id,status,seq)",
    *TRIAL_DDL,
    "CREATE TABLE IF NOT EXISTS ctx_candidates ("
    "candidate_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, project TEXT NOT NULL,"
    " title TEXT NOT NULL, content TEXT NOT NULL, source_version TEXT NOT NULL DEFAULT '',"
    " evidence_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'pending_review',"
    " created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS ctx_candidates_status ON ctx_candidates(status,project)",
    "CREATE TABLE IF NOT EXISTS ctx_intents ("
    "task_id TEXT NOT NULL, intent_key TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}',"
    " status TEXT NOT NULL DEFAULT 'pending', result_json TEXT NOT NULL DEFAULT '{}',"
    " created_at TEXT NOT NULL, PRIMARY KEY(task_id,intent_key))",
)


def migrate_context_schema(db: Any, backend: str = "sqlite") -> int:
    """Idempotent incremental migration; safe to call on every startup."""
    for statement in (*_DDL, *interactions.DDL):
        db.execute(statement)
    _ensure_columns(db, backend)
    for version in (5, SCHEMA_VERSION):
        inserted = db.execute(
            "INSERT INTO ctx_schema_version(version,applied_at) VALUES(?,?) "
            "ON CONFLICT(version) DO NOTHING", (version, now())).rowcount
        if inserted and version == 5:
            seed_trial_history(db)
        if inserted and version == 6:
            seed_baseline(db, backend)
    return SCHEMA_VERSION


def _ensure_columns(db: Any, backend: str) -> None:
    """Add round-2 columns/tables to pre-existing databases without data loss."""
    try:
        if backend in ("postgresql", "postgres"):
            rows = db.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='ctx_instructions'"
            ).fetchall()
            existing = {_row_dict(row).get("column_name") for row in rows}
        else:
            rows = db.execute("PRAGMA table_info(ctx_instructions)").fetchall()
            existing = {_row_dict(row).get("name") for row in rows}
    except Exception:
        return
    for name, ddl in (
        ("kind", "ALTER TABLE ctx_instructions ADD COLUMN kind TEXT NOT NULL DEFAULT 'text'"),
        ("delta_json", "ALTER TABLE ctx_instructions ADD COLUMN delta_json TEXT NOT NULL DEFAULT ''"),
    ):
        if existing and name not in existing:
            try:
                db.execute(ddl)
            except Exception:
                pass
    try:
        table = "ctx_memory_progress"
        if backend in ("postgresql", "postgres"):
            rows = db.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='ctx_memory_progress'").fetchall()
            progress_existing = {_row_dict(row).get("column_name") for row in rows}
        else:
            rows = db.execute("PRAGMA table_info(ctx_memory_progress)").fetchall()
            progress_existing = {_row_dict(row).get("name") for row in rows}
        for name, ddl in (("next_seq", "ALTER TABLE ctx_memory_progress ADD COLUMN next_seq INTEGER NOT NULL DEFAULT 1"),
                          ("lease_token", "ALTER TABLE ctx_memory_progress ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''"),
                          ("lease_max_seq", "ALTER TABLE ctx_memory_progress ADD COLUMN lease_max_seq INTEGER NOT NULL DEFAULT 0")):
            if progress_existing and name not in progress_existing:
                db.execute(ddl)
    except Exception:
        pass
    try:
        if backend in ("postgresql", "postgres"):
            rows = db.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='ctx_workset' AND column_name='expires_step'"
            ).fetchall()
            if rows and str(_row_dict(rows[0]).get("data_type") or "").lower() not in ("text", "character varying"):
                db.execute("ALTER TABLE ctx_workset ALTER COLUMN expires_step TYPE TEXT USING expires_step::text")
        else:
            rows = db.execute("PRAGMA table_info(ctx_workset)").fetchall()
            info = [_row_dict(row) for row in rows]
            if info and str(info[0].get("type") or "").upper().startswith("INT") and False:
                pass
    except Exception:
        pass
    # S3: extend checkpoints with a durable session cursor and execution identity.
    checkpoint_columns = (
        ("last_seq", "INTEGER NOT NULL DEFAULT 0"),
        ("assignment", "TEXT NOT NULL DEFAULT ''"),
        ("epoch", "INTEGER NOT NULL DEFAULT 0"),
        ("tools_version", "TEXT NOT NULL DEFAULT ''"),
        ("prompt_version", "TEXT NOT NULL DEFAULT ''"),
        ("project", "TEXT NOT NULL DEFAULT ''"),
        ("state_revision", "INTEGER NOT NULL DEFAULT 0"),
        ("workset_ref", "TEXT NOT NULL DEFAULT ''"),
        ("base_ref", "TEXT NOT NULL DEFAULT ''"),
        ("tools_ref", "TEXT NOT NULL DEFAULT ''"),
        ("history_ref", "TEXT NOT NULL DEFAULT ''"),
        ("pressure_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("checkpoint_version", "INTEGER NOT NULL DEFAULT 4"),
    )
    try:
        if backend in ("postgresql", "postgres"):
            rows = db.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='ctx_checkpoints'"
            ).fetchall()
            existing = {_row_dict(row).get("column_name") for row in rows}
        else:
            rows = db.execute("PRAGMA table_info(ctx_checkpoints)").fetchall()
            existing = {_row_dict(row).get("name") for row in rows}
        for name, column_type in checkpoint_columns:
            if existing and name not in existing:
                db.execute(f"ALTER TABLE ctx_checkpoints ADD COLUMN {name} {column_type}")
    except Exception:
        pass


def _first(row: Any) -> Any:
    values = _row_dict(row)
    return next(iter(values.values()), None)


def _row_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    raise TypeError(f"unsupported context row type: {type(row)!r}")


class _SQLiteBackend:
    """Minimal transactional adapter for a dedicated worker-side context DB."""

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=5000")
        with self.tx() as db:
            migrate_context_schema(db, "sqlite")

    @contextmanager
    def tx(self, *, write: bool = True) -> Iterator[Any]:
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self.lock:
            self.db.close()


class ContextStore:
    """CRUD over the context tables; every write is revision- or key-guarded."""

    def __init__(self, store: Any | None = None, *, backend: str = ""):
        if store is None:
            raise ValueError("ContextStore requires a store or a path")
        self.store = store
        self.backend = backend or getattr(store, "backend", "sqlite")
        self._instruction = threading.local()

    @classmethod
    def sqlite(cls, path: Path) -> "ContextStore":
        return cls(_SQLiteBackend(path), backend="sqlite")

    def close(self) -> None:
        close = getattr(self.store, "close", None)
        if callable(close):
            close()

    def import_legacy_sqlite(self, path: Path) -> dict[str, int]:
        """One-way import from the old dedicated `jit-context.sqlite`; never overwrites newer rows."""
        import sqlite3

        imported = {name: 0 for name in ("states", "instructions", "info", "dependencies",
                                         "workset", "checkpoints", "events", "candidates", "intents")}
        if not Path(path).is_file():
            return imported
        legacy = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        legacy.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in legacy.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ctx_%'"
            )}
            if "ctx_task_states" not in tables:
                return imported
            for row in legacy.execute("SELECT * FROM ctx_task_states"):
                state = TaskState.from_dict(json.loads(row["state_json"]))
                if self.create_state(state):
                    imported["states"] += 1
            for row in legacy.execute("SELECT * FROM ctx_instructions ORDER BY seq"):
                keys = set(row.keys())
                kind = row["kind"] if "kind" in keys else "text"
                delta_json = row["delta_json"] if "delta_json" in keys else ""
                try:
                    delta = json.loads(delta_json) if delta_json else None
                except ValueError:
                    delta = None
                if self.append_instruction(row["task_id"], row["event_id"], row["text"],
                                           row["author"], row["supersedes"],
                                           kind=kind, delta=delta):
                    imported["instructions"] += 1
                if row["applied"]:
                    self.mark_instruction(row["task_id"], int(row["seq"]))
            for row in legacy.execute("SELECT * FROM ctx_info"):
                self.upsert_info(InfoObject.from_row(_row_dict(row)), historical=True)
                imported["info"] += 1
            for row in legacy.execute("SELECT * FROM ctx_dependencies"):
                self.upsert_dependency(Dependency(**_row_dict(row)))
                imported["dependencies"] += 1
            grouped: dict[tuple[str, str], list[WorkItem]] = {}
            for row in legacy.execute("SELECT * FROM ctx_workset"):
                raw_item = _row_dict(row)
                raw_item["expires_step"] = str(raw_item.get("expires_step") or "")
                grouped.setdefault((row["task_id"], row["step_id"]), []).append(WorkItem(**raw_item))
            for (task_id, step_id), items in grouped.items():
                if not self.workset(task_id, step_id):
                    self.replace_workset(task_id, step_id, items)
                    imported["workset"] += len(items)
            for row in legacy.execute("SELECT * FROM ctx_checkpoints"):
                if self.get_checkpoint(row["task_id"]) is None:
                    self.save_checkpoint(Checkpoint.from_row(_row_dict(row)))
                    imported["checkpoints"] += 1
            for row in legacy.execute("SELECT * FROM ctx_events"):
                if self.record_event(row["event_id"], row["task_id"], row["kind"],
                                     json.loads(row["payload_json"])):
                    imported["events"] += 1
            for row in legacy.execute("SELECT * FROM ctx_candidates"):
                raw = _row_dict(row)
                raw.pop("evidence_json", None)
                candidate = MemoryCandidate(**{**raw, "evidence_refs": json.loads(row["evidence_json"])})
                if not any(item["candidate_id"] == candidate.candidate_id for item in
                           self.candidates(project=candidate.project)):
                    self.save_candidate(candidate, historical=True)
                    imported["candidates"] += 1
            for row in legacy.execute("SELECT * FROM ctx_intents"):
                if self.record_intent(row["task_id"], row["intent_key"], json.loads(row["payload_json"])):
                    imported["intents"] += 1
                    if row["status"] == "confirmed":
                        self.confirm_intent(row["task_id"], row["intent_key"], json.loads(row["result_json"]))
        finally:
            legacy.close()
        return imported

    @contextmanager
    def tx(self, *, write: bool = True) -> Iterator[Any]:
        active = getattr(self._instruction, "db", None)
        if active is not None:
            yield active
            return
        with self.store.tx(write=write) as db:
            if write:
                from ...infrastructure import execution_lease
                execution_lease.require(db, allow_cancel=True)
            yield db

    @contextmanager
    def applying(self, task_id, owner):
        """One short transaction for state CAS, evidence, audit and acknowledgement."""
        with self.tx() as db:
            lock = " FOR UPDATE" if self.backend == "postgresql" else ""
            row = db.execute("SELECT lease_owner,lease_until FROM ctx_task_states WHERE task_id=?" + lock,
                             (task_id,)).fetchone()
            if not row or (row["lease_owner"] and (row["lease_owner"] != owner or row["lease_until"] <= now())):
                raise InstructionLeaseLost("instruction lease lost")
            self._instruction.db = db
            try:
                yield
            finally:
                del self._instruction.db

    # -- task state -------------------------------------------------------
    def create_state(self, state: TaskState) -> bool:
        with self.tx() as db:
            if db.execute("SELECT 1 FROM ctx_task_states WHERE task_id=?", (state.task_id,)).fetchone():
                return False
            db.execute(
                "INSERT INTO ctx_task_states(task_id,revision,instruction_version,state_json,"
                "lease_owner,lease_until,updated_at) VALUES(?,?,?,?,?,?,?)",
                (state.task_id, state.revision, state.instruction_version,
                 compact_json(state.to_dict()), "", "", state.updated_at or now()),
            )
            return True

    def get_state(self, task_id: str) -> TaskState | None:
        with self.tx(write=False) as db:
            row = db.execute("SELECT state_json FROM ctx_task_states WHERE task_id=?", (task_id,)).fetchone()
        return TaskState.from_dict(__import__("json").loads(row["state_json"])) if row else None

    def update_state(self, state: TaskState, expected_revision: int) -> bool:
        """Compare-and-swap; a stale writer must re-read and retry."""
        with self.tx() as db:
            lease = db.execute(
                "SELECT lease_owner,lease_until FROM ctx_task_states WHERE task_id=?", (state.task_id,)
            ).fetchone()
            row = db.execute(
                "UPDATE ctx_task_states SET revision=?,instruction_version=?,state_json=?,"
                "lease_owner=?,lease_until=?,updated_at=? WHERE task_id=? AND revision=?",
                (state.revision, state.instruction_version, compact_json(state.to_dict()),
                 lease["lease_owner"] if lease else "",
                 lease["lease_until"] if lease else "",
                 state.updated_at or now(), state.task_id, expected_revision),
            )
            return bool(getattr(row, "rowcount", 0))

    def acquire_lease(self, task_id: str, owner: str, until: str) -> bool:
        """Backward-compatible lease claim; delegates to :meth:`claim_lease`."""
        return bool(self.claim_lease(task_id, owner, until).get("ok"))

    def claim_lease(self, task_id: str, owner: str, until: str, *,
                    assignment: str = "", expected_epoch: int | None = None) -> dict[str, Any]:
        """Atomically claim the lease and grant a new epoch (S5).

        A claim succeeds only when the current lease is expired/unowned or already
        belongs to this owner. On success it returns ``{"ok", "epoch", "revision"}``
        with an incremented, durable epoch; on failure ``{"ok": False, "reason"}``.
        ``expected_epoch`` lets a same-owner re-claim refuse a stale caller.
        Every write is a conditional update inside one transaction: no read-once
        lease check is trusted for the actual mutation.
        """
        with self.tx() as db:
            row = db.execute(
                "SELECT revision,state_json,lease_owner,lease_until FROM ctx_task_states WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                return {"ok": False, "reason": "no_state"}
            current_owner = str(row["lease_owner"] or "")
            current_until = str(row["lease_until"] or "")
            if current_until and current_until > now() and current_owner not in ("", owner):
                return {"ok": False, "reason": "lease_held", "lease_owner": current_owner}
            state = TaskState.from_dict(json.loads(row["state_json"]))
            epoch = int(getattr(state, "epoch", 0) or 0)
            if expected_epoch is not None and int(expected_epoch) != epoch:
                return {"ok": False, "reason": "epoch_mismatch", "epoch": epoch}
            new_epoch = epoch + 1
            revision = int(row["revision"]) + 1
            payload = state.to_dict()
            payload["revision"] = revision
            payload["epoch"] = new_epoch
            payload["assignment"] = str(assignment or "")
            result = db.execute(
                "UPDATE ctx_task_states SET revision=?,state_json=?,lease_owner=?,lease_until=?,updated_at=? "
                "WHERE task_id=? AND revision=? AND NOT (lease_until>? AND lease_owner NOT IN ('',?))",
                (revision, compact_json(payload), owner, until, now(), task_id,
                 int(row["revision"]), now(), owner),
            )
            if not getattr(result, "rowcount", 0):
                return {"ok": False, "reason": "claim_conflict"}
            return {"ok": True, "epoch": new_epoch, "revision": revision}

    def renew_lease(self, task_id: str, owner: str, until: str, *, expected_epoch: int,
                    assignment: str = "") -> dict[str, Any]:
        """Conditionally extend a live lease; every guard is part of the UPDATE (S5)."""
        with self.tx() as db:
            row = db.execute(
                "SELECT revision,state_json FROM ctx_task_states WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                return {"ok": False, "reason": "no_state"}
            state = TaskState.from_dict(json.loads(row["state_json"]))
            epoch = int(getattr(state, "epoch", 0) or 0)
            if epoch != int(expected_epoch) or (assignment and state.assignment != assignment):
                return {"ok": False, "reason": "epoch_mismatch", "epoch": epoch}
            revision = int(row["revision"])
            result = db.execute(
                "UPDATE ctx_task_states SET lease_until=?,updated_at=? "
                "WHERE task_id=? AND revision=? AND lease_owner=? AND lease_until>?",
                (until, now(), task_id, revision, owner, now()),
            )
            if not getattr(result, "rowcount", 0):
                return {"ok": False, "reason": "lease_lost"}
            return {"ok": True, "epoch": epoch, "revision": revision}

    # -- instructions -----------------------------------------------------
    def append_instruction(self, task_id: str, event_id: str, text: str,
                           author: str = "user", supersedes: str = "",
                           *, kind: str = "text",
                           delta: dict[str, Any] | None = None) -> dict[str, Any] | None:
        with self.tx() as db:
            if self.backend == "postgresql":
                db.execute("SELECT task_id FROM ctx_task_states WHERE task_id=? FOR UPDATE", (task_id,))
            if db.execute("SELECT 1 FROM ctx_instructions WHERE event_id=?", (event_id,)).fetchone():
                return None
            seq = int(_first(db.execute(
                "SELECT COALESCE(MAX(seq),0) AS max_seq FROM ctx_instructions WHERE task_id=?", (task_id,)
            ).fetchone())) + 1
            db.execute(
                "INSERT INTO ctx_instructions(task_id,seq,event_id,text,author,created_at,applied,"
                "supersedes,kind,delta_json) VALUES(?,?,?,?,?,?,0,?,?,?)",
                (task_id, seq, event_id, text, author, now(), supersedes, kind,
                 compact_json(delta) if delta else ""),
            )
            return {"seq": seq, "event_id": event_id, "text": text, "version": seq + 1,
                    "kind": kind, "delta": dict(delta) if delta else {}}

    def pending_instructions(self, task_id: str, cursor: int) -> list[dict[str, Any]]:
        with self.tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM ctx_instructions WHERE task_id=? AND applied=0 AND seq>? ORDER BY seq",
                (task_id, cursor),
            ).fetchall()
        out = []
        for row in rows:
            item = _row_dict(row)
            try:
                item["delta"] = json.loads(item.get("delta_json") or "{}") if item.get("delta_json") else {}
            except ValueError:
                item["delta"] = {}
            out.append(item)
        return out

    def instructions(self, task_id: str) -> list[dict[str, Any]]:
        with self.tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM ctx_instructions WHERE task_id=? ORDER BY seq", (task_id,)
            ).fetchall()
        out = []
        for row in rows:
            item = _row_dict(row)
            try:
                item["delta"] = json.loads(item.get("delta_json") or "{}") if item.get("delta_json") else {}
            except ValueError:
                item["delta"] = {}
            out.append(item)
        return out

    def get_instruction(self, task_id: str, *, event_id: str = "", seq: int | None = None) -> dict[str, Any] | None:
        with self.tx(write=False) as db:
            if event_id:
                row = db.execute(
                    "SELECT * FROM ctx_instructions WHERE task_id=? AND event_id=?", (task_id, event_id)
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM ctx_instructions WHERE task_id=? AND seq=?", (task_id, int(seq or 0))
                ).fetchone()
        if row is None:
            return None
        item = _row_dict(row)
        try:
            item["delta"] = json.loads(item.get("delta_json") or "{}") if item.get("delta_json") else {}
        except ValueError:
            item["delta"] = {}
        return item

    def mark_instruction(self, task_id: str, seq: int) -> None:
        with self.tx() as db:
            db.execute("UPDATE ctx_instructions SET applied=1 WHERE task_id=? AND seq=?", (task_id, seq))
            if not isinstance(self.store, _SQLiteBackend):
                db.execute(
                    "UPDATE task_directives SET applied_at=?,state_revision=(SELECT revision FROM ctx_task_states "
                    "WHERE task_id=?) WHERE task_id=? AND applied_at IS NULL AND instruction_key="
                    "(SELECT event_id FROM ctx_instructions WHERE task_id=? AND seq=?)",
                    (now(), task_id, task_id, task_id, seq))

    def lease_state(self, task_id: str) -> dict[str, str]:
        with self.tx(write=False) as db:
            row = db.execute(
                "SELECT lease_owner,lease_until FROM ctx_task_states WHERE task_id=?", (task_id,)
            ).fetchone()
        if row is None:
            return {"lease_owner": "", "lease_until": ""}
        data = _row_dict(row)
        return {"lease_owner": str(data.get("lease_owner") or ""),
                "lease_until": str(data.get("lease_until") or "")}

    # -- information objects ---------------------------------------------
    def upsert_info(self, info: InfoObject, *, historical: bool = False) -> None:
        with self.tx() as db:
            inserted = db.execute(
                "INSERT INTO ctx_info(object_id,task_id,source_step,info_type,content_ref,source_version,"
                "content_sha256,summary,recoverable,est_tokens,last_access,retention,status,content,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(object_id) DO NOTHING",
                (info.object_id, info.task_id, info.source_step, info.info_type, info.content_ref,
                 info.source_version, info.content_sha256, info.summary, int(info.recoverable),
                 info.est_tokens, info.last_access, info.retention, info.status, info.content,
                 info.created_at or now()),
            ).rowcount
            if not inserted:
                # Compaction, touch and replay must never refresh an old fact.
                db.execute(
                    "UPDATE ctx_info SET summary=?,status=?,last_access=?,retention=?,est_tokens=?,content=? "
                    "WHERE object_id=? AND task_id=?",
                    (info.summary, info.status, info.last_access, info.retention, info.est_tokens,
                     info.content, info.object_id, info.task_id))
            elif info.info_type not in {"private_reasoning", "system_notice", "memory_injected"}:
                identity = interactions.record_context(
                    db, task=info.task_id, source="ctx_info", key=info.object_id, kind=info.info_type,
                    created=info.created_at, standalone=isinstance(self.store, _SQLiteBackend),
                    initial_prompt=(info.info_type == "user_context" and info.source_step == "instruction"
                                    and info.content_ref == "user_prompt"),
                    followup=info.source_version if info.content_ref == "user_preference" else None,
                    historical=historical)
                db.execute(
                    "INSERT INTO interaction_contents(content_ref,version,interaction_id,digest,size_bytes,"
                    "visibility,retention_class,redaction_state) VALUES(?,1,?,?,?,'task',?,'reference_only')",
                    ("info:" + info.object_id, identity, info.content_sha256,
                     len(info.content.encode("utf-8")), info.retention))

    def get_info(self, object_id: str) -> InfoObject | None:
        with self.tx(write=False) as db:
            row = db.execute("SELECT * FROM ctx_info WHERE object_id=?", (object_id,)).fetchone()
        return InfoObject.from_row(_row_dict(row)) if row else None

    def active_previews(self, task_id: str, keys: list[str], limit: int) -> dict[str, str]:
        """Fetch only live material in bounded batches, never entire archived logs."""
        previews = {}
        with self.tx(write=False) as db:
            for pos in range(0, len(keys), 400):
                batch = keys[pos:pos + 400]
                marks = ",".join("?" for _ in batch)
                rows = db.execute(
                    "SELECT object_id, substr(content,1,?) AS preview FROM ctx_info "
                    "WHERE task_id=? AND status='valid' AND recoverable=1 "
                    f"AND object_id IN ({marks})", (limit, task_id, *batch),
                ).fetchall()
                for row in rows:
                    entry = _row_dict(row)
                    previews[entry["object_id"]] = entry["preview"]
        return previews

    def list_info(self, task_id: str, *, info_type: str = "", status: str = "") -> list[InfoObject]:
        sql = "SELECT * FROM ctx_info WHERE task_id=?"
        params: list[Any] = [task_id]
        if info_type:
            sql += " AND info_type=?"
            params.append(info_type)
        if status:
            sql += " AND status=?"
            params.append(status)
        with self.tx(write=False) as db:
            rows = db.execute(sql + " ORDER BY created_at,object_id", params).fetchall()
        return [InfoObject.from_row(_row_dict(row)) for row in rows]

    def find_hash(self, task_id: str, digest: str, version: str = "",
                  *, info_type: str = "", content_ref: str = "") -> InfoObject | None:
        sql = "SELECT * FROM ctx_info WHERE task_id=? AND content_sha256=?"
        params: list[Any] = [task_id, digest]
        if version:
            sql += " AND source_version=?"
            params.append(version)
        if info_type:
            sql += " AND info_type=?"
            params.append(info_type)
        if content_ref:
            sql += " AND content_ref=?"
            params.append(content_ref)
        with self.tx(write=False) as db:
            row = db.execute(sql + " ORDER BY created_at LIMIT 1", params).fetchone()
        return InfoObject.from_row(_row_dict(row)) if row else None

    def touch_info(self, object_id: str, at: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE ctx_info SET last_access=? WHERE object_id=?", (at, object_id))

    def set_info_status(self, object_id: str, status: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE ctx_info SET status=? WHERE object_id=?", (status, object_id))

    def set_info_statuses(self, object_ids: list[str], status: str) -> None:
        if not object_ids:
            return
        marks = ",".join("?" for _ in object_ids)
        with self.tx() as db:
            db.execute(f"UPDATE ctx_info SET status=? WHERE object_id IN ({marks})", [status, *object_ids])

    # -- dependencies -----------------------------------------------------
    def upsert_dependency(self, dep: Dependency) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO ctx_dependencies(task_id,src,dst,dst_version,relation,strength,origin,reason,status) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id,src,dst,relation) DO UPDATE SET "
                "dst_version=excluded.dst_version,strength=excluded.strength,"
                "origin=excluded.origin,reason=excluded.reason,status=excluded.status",
                (dep.task_id, dep.src, dep.dst, dep.dst_version, dep.relation,
                 dep.strength, dep.origin, dep.reason, dep.status),
            )

    def remove_dependency(self, task_id: str, src: str, dst: str, relation: str) -> None:
        with self.tx() as db:
            db.execute(
                "DELETE FROM ctx_dependencies WHERE task_id=? AND src=? AND dst=? AND relation=?",
                (task_id, src, dst, relation),
            )

    def dependencies(self, task_id: str, *, dst: str = "") -> list[Dependency]:
        sql = "SELECT * FROM ctx_dependencies WHERE task_id=?"
        params: list[Any] = [task_id]
        if dst:
            sql += " AND dst=?"
            params.append(dst)
        with self.tx(write=False) as db:
            rows = db.execute(sql, params).fetchall()
        return [Dependency(**_row_dict(row)) for row in rows]

    def reverse_dependencies(self, task_id: str, src: str) -> list[Dependency]:
        with self.tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM ctx_dependencies WHERE task_id=? AND dst=?", (task_id, src)
            ).fetchall()
        return [Dependency(**_row_dict(row)) for row in rows]

    # -- work set ---------------------------------------------------------
    def replace_workset(self, task_id: str, step_id: str, items: list[WorkItem]) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM ctx_workset WHERE task_id=? AND step_id=?", (task_id, step_id))
            for item in items:
                db.execute(
                    "INSERT INTO ctx_workset(task_id,step_id,info_id,level,loaded_turn,est_tokens,expires_step) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (task_id, step_id, item.info_id, item.level, item.loaded_turn,
                     item.est_tokens, item.expires_step),
                )

    def workset(self, task_id: str, step_id: str) -> list[WorkItem]:
        with self.tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM ctx_workset WHERE task_id=? AND step_id=? ORDER BY loaded_turn,info_id",
                (task_id, step_id),
            ).fetchall()
        return [WorkItem(**_row_dict(row)) for row in rows]

    def release_workset(self, task_id: str, info_id: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM ctx_workset WHERE task_id=? AND info_id=?", (task_id, info_id))

    # -- cross-step pins --------------------------------------------------
    def add_pin(self, task_id: str, info_id: str, *, pin_step: str, expires_step: str,
                reason: str, est_tokens: int) -> dict[str, Any]:
        with self.tx() as db:
            db.execute(
                "INSERT INTO ctx_pins(task_id,info_id,pin_step,expires_step,reason,est_tokens,status,created_at) "
                "VALUES(?,?,?,?,?,?,'active',?) ON CONFLICT(task_id,info_id) DO UPDATE SET "
                "pin_step=excluded.pin_step,expires_step=excluded.expires_step,reason=excluded.reason,"
                "est_tokens=excluded.est_tokens,status='active',created_at=excluded.created_at",
                (task_id, info_id, pin_step, str(expires_step or ""), reason, int(est_tokens), now()),
            )
        return {"task_id": task_id, "info_id": info_id, "pin_step": pin_step,
                "expires_step": str(expires_step or ""), "reason": reason,
                "est_tokens": int(est_tokens), "status": "active"}

    def pins(self, task_id: str, *, status: str = "") -> list[dict[str, Any]]:
        sql = "SELECT * FROM ctx_pins WHERE task_id=?"
        params: list[Any] = [task_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        with self.tx(write=False) as db:
            rows = db.execute(sql + " ORDER BY created_at,info_id", params).fetchall()
        return [_row_dict(row) for row in rows]

    def release_pin(self, task_id: str, info_id: str, *, status: str = "released") -> bool:
        with self.tx() as db:
            cursor = db.execute(
                "UPDATE ctx_pins SET status=? WHERE task_id=? AND info_id=? AND status='active'",
                (status, task_id, info_id),
            )
            return bool(getattr(cursor, "rowcount", 0))

    def set_pin_status(self, task_id: str, info_id: str, status: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE ctx_pins SET status=? WHERE task_id=? AND info_id=?",
                       (status, task_id, info_id))

    # -- checkpoints ------------------------------------------------------
    def save_checkpoint(self, checkpoint: Checkpoint) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO ctx_checkpoints(task_id,revision,cursor,lease_owner,lease_until,"
                "snapshot_sha256,snapshot_ref,pending_json,evidence_json,budget_ref,next_action,"
                "last_seq,assignment,epoch,tools_version,prompt_version,created_at,"
                "project,state_revision,workset_ref,base_ref,tools_ref,history_ref,"
                "pressure_json,checkpoint_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                "revision=excluded.revision,cursor=excluded.cursor,lease_owner=excluded.lease_owner,"
                "lease_until=excluded.lease_until,snapshot_sha256=excluded.snapshot_sha256,"
                "snapshot_ref=excluded.snapshot_ref,pending_json=excluded.pending_json,"
                "evidence_json=excluded.evidence_json,budget_ref=excluded.budget_ref,"
                "next_action=excluded.next_action,last_seq=excluded.last_seq,"
                "assignment=excluded.assignment,epoch=excluded.epoch,"
                "tools_version=excluded.tools_version,prompt_version=excluded.prompt_version,"
                "created_at=excluded.created_at,project=excluded.project,"
                "state_revision=excluded.state_revision,workset_ref=excluded.workset_ref,"
                "base_ref=excluded.base_ref,tools_ref=excluded.tools_ref,"
                "history_ref=excluded.history_ref,pressure_json=excluded.pressure_json,"
                "checkpoint_version=excluded.checkpoint_version",
                (checkpoint.task_id, checkpoint.revision, checkpoint.cursor,
                 checkpoint.lease_owner, checkpoint.lease_until, checkpoint.snapshot_sha256,
                 checkpoint.snapshot_ref, compact_json(checkpoint.pending),
                 compact_json(checkpoint.evidence), checkpoint.budget_ref,
                 checkpoint.next_action, checkpoint.last_seq, checkpoint.assignment,
                 checkpoint.epoch, checkpoint.tools_version, checkpoint.prompt_version,
                 checkpoint.created_at or now(), checkpoint.project,
                 int(checkpoint.state_revision or 0), checkpoint.workset_ref,
                 checkpoint.base_ref, checkpoint.tools_ref, checkpoint.history_ref,
                 checkpoint.pressure_json or "{}",
                 int(checkpoint.checkpoint_version or 4)),
            )

    def get_checkpoint(self, task_id: str) -> Checkpoint | None:
        with self.tx(write=False) as db:
            row = db.execute("SELECT * FROM ctx_checkpoints WHERE task_id=?", (task_id,)).fetchone()
        return Checkpoint.from_row(_row_dict(row)) if row else None

    # -- events, intents and candidates -----------------------------------
    def record_event(self, event_id: str, task_id: str, kind: str, payload: dict[str, Any]) -> bool:
        with self.tx() as db:
            if db.execute("SELECT 1 FROM ctx_events WHERE event_id=?", (event_id,)).fetchone():
                return False
            db.execute(
                "INSERT INTO ctx_events(event_id,task_id,kind,payload_json,created_at) VALUES(?,?,?,?,?)",
                (event_id, task_id, kind, compact_json(payload), now()),
            )
            return True

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        import json

        with self.tx(write=False) as db:
            row = db.execute("SELECT * FROM ctx_events WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return None
        return {**_row_dict(row), "payload": json.loads(row["payload_json"])}

    def events(self, task_id: str, *, kind: str = "") -> list[dict[str, Any]]:
        import json

        with self.tx(write=False) as db:
            sql = "SELECT * FROM ctx_events WHERE task_id=?"
            if kind:
                sql += " AND kind=?"
            rows = db.execute(sql + " ORDER BY created_at,event_id",
                              (task_id, kind) if kind else (task_id,)).fetchall()
        return [
            {**_row_dict(row), "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def append_memory_event(self, task_id: str, event_id: str, *, info_id: str = "",
                            kind: str = "information") -> int:
        with self.tx() as db:
            lock = " FOR UPDATE" if self.backend in ("postgres", "postgresql") else ""
            db.execute(
                "INSERT INTO ctx_memory_progress(task_id,cursor,next_seq,updated_at) VALUES(?,0,1,?) "
                "ON CONFLICT(task_id) DO NOTHING", (task_id, now()))
            progress = db.execute("SELECT next_seq FROM ctx_memory_progress WHERE task_id=?" + lock,
                                  (task_id,)).fetchone()
            existing = db.execute(
                "SELECT seq,info_id,kind FROM ctx_memory_events WHERE task_id=? AND event_id=?",
                (task_id, event_id)).fetchone()
            if existing is not None:
                if (existing["info_id"], existing["kind"]) != (info_id, kind):
                    raise ValueError("memory event reused with different evidence")
                return int(existing["seq"])
            row = db.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM ctx_memory_events WHERE task_id=?",
                             (task_id,)).fetchone()
            seq = max(int(progress["next_seq"] or 0), int(row["n"]))
            db.execute("UPDATE ctx_memory_progress SET next_seq=?,updated_at=? WHERE task_id=?",
                       (seq + 1, now(), task_id))
            db.execute(
                "INSERT INTO ctx_memory_events(task_id,seq,event_id,info_id,kind,status,created_at)"
                " VALUES(?,?,?,?,?,'pending',?)",
                (task_id, seq, event_id, info_id, kind, now()),
            )
            return seq

    def claim_memory_events(self, task_id: str, owner: str, *, limit: int = 50,
                            lease_seconds: float = 60.0, exclusive: bool = False) -> list[dict[str, Any]]:
        import datetime as _dt
        until = (_dt.datetime.now(_dt.timezone.utc) +
                 _dt.timedelta(seconds=max(1.0, float(lease_seconds)))).isoformat()
        with self.tx() as db:
            lock = " FOR UPDATE" if self.backend in ("postgresql", "postgres") else ""
            row = db.execute("SELECT * FROM ctx_memory_progress WHERE task_id=?" + lock, (task_id,)).fetchone()
            if row is None:
                max_row = db.execute("SELECT COALESCE(MAX(seq),0)+1 AS next_seq FROM ctx_memory_events WHERE task_id=?",
                                     (task_id,)).fetchone()
                next_seq = int(_row_dict(max_row).get("next_seq") or 1)
                db.execute(
                    "INSERT INTO ctx_memory_progress(task_id,cursor,next_seq,updated_at) VALUES(?,?,?,?)",
                    (task_id, 0, next_seq, now()),
                )
                cursor, lease_owner, lease_until = 0, "", ""
            else:
                data = _row_dict(row)
                cursor = int(data.get("cursor") or 0)
                lease_owner = str(data.get("lease_owner") or "")
                lease_until = str(data.get("lease_until") or "")
            if lease_owner and (exclusive or lease_owner != owner) and lease_until > now():
                return []
            if lease_owner and lease_until <= now():
                db.execute("UPDATE ctx_memory_events SET status='pending' WHERE task_id=? AND seq>? AND status='processing'",
                           (task_id, cursor))
            rows = db.execute(
                "SELECT * FROM ctx_memory_events WHERE task_id=? AND seq>? "
                "AND status IN ('pending','processing') ORDER BY seq LIMIT ?",
                (task_id, cursor, max(1, min(int(limit), 500))),
            ).fetchall()
            if not rows:
                return []
            lease_token = uuid.uuid4().hex
            max_seq = int(_row_dict(rows[-1])["seq"])
            db.execute(
                "UPDATE ctx_memory_progress SET lease_owner=?,lease_until=?,lease_token=?,lease_max_seq=?,updated_at=? WHERE task_id=?",
                (owner, until, lease_token, max_seq, now(), task_id),
            )
            db.execute(
                "UPDATE ctx_memory_events SET status='processing' WHERE task_id=? AND seq>? "
                "AND status='pending' AND seq<=?",
                (task_id, cursor, max_seq),
            )
            result = [_row_dict(item) for item in rows]
            for item in result:
                item["lease_token"] = lease_token
            return result

    def complete_memory_events(self, task_id: str, owner: str, last_seq: int, lease_token: str = "") -> bool:
        with self.tx() as db:
            lock = " FOR UPDATE" if self.backend in ("postgresql", "postgres") else ""
            row = db.execute(
                "SELECT * FROM ctx_memory_progress WHERE task_id=? AND lease_owner=?" + lock,
                (task_id, owner),
            ).fetchone()
            if row is None:
                return False
            data = _row_dict(row)
            from datetime import datetime, timezone
            until = str(data.get("lease_until") or "")
            try:
                expired = datetime.fromisoformat(until).timestamp() <= datetime.now(timezone.utc).timestamp()
            except ValueError:
                expired = True
            if expired or (lease_token and lease_token != str(data.get("lease_token") or "")):
                return False
            current = int(data.get("cursor") or 0)
            max_seq = int(data.get("lease_max_seq") or current)
            target = int(last_seq)
            if target < current or target > max_seq:
                return False
            db.execute(
                "UPDATE ctx_memory_events SET status='done' WHERE task_id=? AND seq>? AND seq<=?",
                (task_id, current, target),
            )
            if target < max_seq:
                db.execute("UPDATE ctx_memory_events SET status='pending' WHERE task_id=? AND seq>? AND seq<=? AND status='processing'",
                           (task_id, target, max_seq))
            db.execute(
                "UPDATE ctx_memory_progress SET cursor=?,lease_owner='',lease_until='',lease_token='',lease_max_seq=0,updated_at=? WHERE task_id=?",
                (target, now(), task_id),
            )
            return True

    def record_intent(self, task_id: str, intent_key: str, payload: dict[str, Any]) -> bool:
        with self.tx() as db:
            if db.execute("SELECT 1 FROM ctx_intents WHERE task_id=? AND intent_key=?",
                          (task_id, intent_key)).fetchone():
                return False
            db.execute(
                "INSERT INTO ctx_intents(task_id,intent_key,payload_json,status,result_json,created_at) "
                "VALUES(?,?,?,'pending','{}',?)",
                (task_id, intent_key, compact_json(payload), now()),
            )
            return True

    def confirm_intent(self, task_id: str, intent_key: str, result: dict[str, Any]) -> None:
        with self.tx() as db:
            db.execute(
                "UPDATE ctx_intents SET status='confirmed',result_json=? WHERE task_id=? AND intent_key=?",
                (compact_json(result), task_id, intent_key),
            )

    def intents(self, task_id: str) -> list[dict[str, Any]]:
        import json

        with self.tx(write=False) as db:
            rows = db.execute(
                "SELECT * FROM ctx_intents WHERE task_id=? ORDER BY created_at,intent_key", (task_id,)
            ).fetchall()
        return [
            {**_row_dict(row), "payload": json.loads(row["payload_json"]),
             "result": json.loads(row["result_json"])}
            for row in rows
        ]

    def save_candidate(self, candidate: MemoryCandidate, *, historical: bool = False) -> None:
        with self.tx() as db:
            inserted = db.execute(
                "INSERT INTO ctx_candidates(candidate_id,task_id,project,title,content,source_version,"
                "evidence_json,status,created_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(candidate_id) DO NOTHING",
                (candidate.candidate_id, candidate.task_id, candidate.project, candidate.title,
                 candidate.content, candidate.source_version, compact_json(candidate.evidence_refs),
                 candidate.status, candidate.created_at),
            ).rowcount
            if inserted:
                interactions.record_context(
                    db, task=candidate.task_id, source="ctx_candidate", key=candidate.candidate_id,
                    kind="proposal", created=candidate.created_at, historical=historical,
                    standalone=isinstance(self.store, _SQLiteBackend))

    def candidates(self, *, status: str = "", project: str = "") -> list[dict[str, Any]]:
        import json

        sql = "SELECT * FROM ctx_candidates WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if project:
            sql += " AND project=?"
            params.append(project)
        with self.tx(write=False) as db:
            rows = db.execute(sql + " ORDER BY created_at,candidate_id", params).fetchall()
        return [{**_row_dict(row), "evidence_refs": json.loads(row["evidence_json"])} for row in rows]

    def update_candidate_status(self, candidate_id: str, status: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE ctx_candidates SET status=? WHERE candidate_id=?", (status, candidate_id))

    # -- content-addressed protocol artifacts (P2) -----------------------
    def save_artifact(self, task_id: str, *, artifact_id: str, kind: str, content: str,
                      project: str = "", replayable: bool = True) -> dict[str, Any]:
        """Store a bounded, task/project-scoped protocol artifact with a verifiable digest."""
        raw = str(content if content is not None else "")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self.tx() as db:
            existing = db.execute(
                "SELECT task_id,project,kind,sha256,replayable FROM ctx_artifacts WHERE artifact_id=?",
                (artifact_id,),
            ).fetchone()
            if existing is not None:
                row = _row_dict(existing)
                if (row.get("task_id") != task_id or row.get("project") != project
                        or row.get("kind") != kind or row.get("sha256") != digest):
                    raise SessionLogConflict(
                        f"artifact {artifact_id} reused with different content or scope")
                return {"artifact_id": artifact_id, "sha256": digest, "duplicate": True,
                        "replayable": bool(row.get("replayable"))}
            db.execute(
                "INSERT INTO ctx_artifacts(artifact_id,task_id,project,kind,sha256,content,"
                "replayable,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (artifact_id, task_id, project, kind, digest, raw,
                 1 if replayable else 0, now()),
            )
            return {"artifact_id": artifact_id, "sha256": digest, "duplicate": False,
                    "replayable": bool(replayable)}

    def get_artifact(self, artifact_id: str, *, task_id: str = "",
                     expected_project: str = "") -> dict[str, Any]:
        with self.tx(write=False) as db:
            row = db.execute("SELECT * FROM ctx_artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "artifact_missing"}
        item = _row_dict(row)
        if task_id and str(item.get("task_id") or "") != task_id:
            return {"ok": False, "reason": "artifact_foreign_task"}
        if expected_project and str(item.get("project") or "") != expected_project:
            return {"ok": False, "reason": "artifact_foreign_project"}
        raw = str(item.get("content") or "")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if digest != str(item.get("sha256") or ""):
            return {"ok": False, "reason": "artifact_corrupt"}
        return {"ok": True, "artifact_id": artifact_id, "kind": item.get("kind") or "",
                "content": raw, "sha256": digest, "replayable": bool(item.get("replayable")),
                "project": item.get("project") or "", "task_id": item.get("task_id") or ""}

    # -- durable session entries (S3) ------------------------------------
    def append_session_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Allocate a per-task sequence and insert in one transaction.

        Duplicate event ids are idempotent only when the payload digest matches;
        the task-state row lock makes sequence allocation safe on PostgreSQL,
        while SQLite's BEGIN IMMEDIATE serializes the whole transaction.
        """
        with self.tx() as db:
            if self.backend in ("postgresql", "postgres"):
                db.execute(
                    "SELECT revision FROM ctx_task_states WHERE task_id=? FOR UPDATE",
                    (entry["task_id"],),
                )
            existing = db.execute(
                "SELECT seq,payload_sha256 FROM ctx_session_entries "
                "WHERE task_id=? AND event_id=?",
                (entry["task_id"], entry["event_id"]),
            ).fetchone()
            if existing is not None:
                if str(existing["payload_sha256"]) != str(entry["payload_sha256"]):
                    raise SessionLogConflict(
                        f"session event {entry['event_id']} reused with a different digest")
                return {"seq": int(existing["seq"]), "duplicate": True}
            row = db.execute(
                "SELECT COALESCE(MAX(seq),0) AS max_seq FROM ctx_session_entries WHERE task_id=?",
                (entry["task_id"],),
            ).fetchone()
            seq = int(_first(row) or 0) + 1
            db.execute(
                "INSERT INTO ctx_session_entries(task_id,seq,event_id,version,task_revision,"
                "assignment,epoch,round,step_id,kind,correlation_id,project,payload_sha256,"
                "payload_json,replayable,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (entry["task_id"], seq, entry["event_id"], int(entry.get("version") or 2),
                 int(entry.get("task_revision") or 0), str(entry.get("assignment") or ""),
                 int(entry.get("epoch") or 0), int(entry.get("round") or 0),
                 str(entry.get("step_id") or ""), str(entry["kind"]),
                 str(entry.get("correlation_id") or ""), str(entry.get("project") or ""),
                 str(entry["payload_sha256"]), compact_json(entry.get("payload") or {}),
                 1 if entry.get("replayable", True) else 0, entry.get("created_at") or now()),
            )
            return {"seq": seq, "duplicate": False}

    def session_entries(self, task_id: str, *, after_seq: int = 0, limit: int = 0,
                        expected_project: str = "") -> list[dict[str, Any]]:
        import json

        sql = "SELECT * FROM ctx_session_entries WHERE task_id=? AND seq>?"
        params: list[Any] = [task_id, int(after_seq)]
        if limit > 0:
            sql += " ORDER BY seq LIMIT ?"
            params.append(int(limit))
        else:
            sql += " ORDER BY seq"
        with self.tx(write=False) as db:
            rows = db.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = _row_dict(row)
            if expected_project and str(item.get("project") or "") != expected_project:
                raise SessionLogConflict(
                    f"session entry {item['seq']} belongs to another project")
            try:
                item["payload"] = json.loads(item.get("payload_json") or "{}")
                item["payload_corrupt"] = False
            except ValueError:
                item["payload"] = {}
                item["payload_corrupt"] = True
            item["replayable"] = bool(item.get("replayable"))
            out.append(item)
        return out

    def last_session_seq(self, task_id: str) -> int:
        with self.tx(write=False) as db:
            row = db.execute(
                "SELECT COALESCE(MAX(seq),0) AS last_seq FROM ctx_session_entries WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return int(_first(row) or 0)

    def prune_session_entries(self, task_id: str, *, before_seq: int,
                              older_than: str) -> int:
        with self.tx() as db:
            cursor = db.execute(
                "DELETE FROM ctx_session_entries WHERE task_id=? AND seq<? AND created_at<?",
                (task_id, int(before_seq), older_than),
            )
            return int(getattr(cursor, "rowcount", 0))
