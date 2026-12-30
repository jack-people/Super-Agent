"""Operator-owned change ledger, separate from task credentials and migrations."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import secrets
import sqlite3

from .manifest import MAX_AGE, canonical, digest, proposal, require, validate_policy, validate_value
from .workflow import record


class Ledger:
    """One authoritative database per environment. Event validation and append share a lock."""

    def __init__(self, policy, *, path=None, postgres=None):
        require((path is None) != (postgres is None), "须选择唯一的治理库")
        validate_policy(policy)
        self.policy = json.loads(canonical(policy))
        self.path = Path(path).resolve() if path is not None else None
        self._postgres = postgres

    @contextmanager
    def _transaction(self, *, initialize=False):
        if self.path:
            uri = self.path.as_uri() + ("?mode=rwc" if initialize else "?mode=rw")
            with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn, conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        else:
            import psycopg
            from psycopg.rows import dict_row
            from ..infrastructure.postgres_pool import Transaction
            with psycopg.connect(self._postgres, row_factory=dict_row, connect_timeout=5) as conn:
                conn.execute("SET LOCAL lock_timeout='10s'")
                yield Transaction(conn, True, None)

    def _time(self, db):
        query = ("SELECT CAST(strftime('%s','now') AS INTEGER) AS t" if self.path else
                 "SELECT floor(extract(epoch FROM clock_timestamp()))::bigint AS t")
        return db.execute(query).fetchone()["t"]

    def initialize(self, values):
        """Provision once under administrator control, never implicitly on first use."""
        require(isinstance(values, dict) and values)
        for key, value in values.items():
            validate_value(key, value)
        initial = dict(authority=secrets.token_hex(16), policy=digest(self.policy),
                       environment=self.policy["environment"], nodes=self.policy["nodes"],
                       values=values, version=0, active=None, changes={})
        with self._transaction(initialize=True) as db:
            occupied = ("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1" if self.path else
                        "SELECT 1 FROM pg_tables WHERE schemaname=current_schema() LIMIT 1")
            require(not db.execute(occupied).fetchone(), "必须使用独立的空治理库或专用空架构")
            db.execute("CREATE TABLE p4_control (id INTEGER PRIMARY KEY CHECK(id=1), initial TEXT NOT NULL, "
                       "sequence BIGINT NOT NULL, tip TEXT NOT NULL)")
            db.execute("CREATE TABLE p4_events (position BIGINT PRIMARY KEY, entry TEXT NOT NULL, "
                       "signature TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL UNIQUE)")
            db.execute("INSERT INTO p4_control VALUES(1,?,0,?)", (canonical(initial), digest(initial)))
        return initial["authority"]

    def _load(self, db):
        # The UPDATE locks the single control row on PostgreSQL. SQLite already owns the writer lock.
        require(db.execute("UPDATE p4_control SET sequence=sequence WHERE id=1").rowcount == 1)
        head = db.execute("SELECT * FROM p4_control WHERE id=1").fetchone()
        state = json.loads(head["initial"])
        require(state["policy"] == digest(self.policy), "审批策略不一致，操作已暂停")
        previous, journal, stamp = digest(state), [], 0
        for row in db.execute("SELECT * FROM p4_events ORDER BY position").fetchall():
            entry = json.loads(row["entry"])
            require(row["position"] == len(journal) + 1 and entry["previous"] == previous
                    and entry["time"] >= stamp and row["fingerprint"] == digest(entry)
                    and row["signature"] == entry["envelope"]["signature"], "审计链不完整")
            record(state, self.policy, entry)
            previous, stamp = row["fingerprint"], entry["time"]
            journal.append(entry)
        require(previous == head["tip"] and len(journal) == head["sequence"], "治理记录缺失")
        now = self._time(db)
        require(now >= stamp, "治理库时钟异常")
        return state, journal, previous, now

    def view(self, *, audit=False):
        with self._transaction() as db:
            state, journal, tip, now = self._load(db)
            if audit:
                return dict(events=journal, tip=tip)
            for change in state["changes"].values():
                if change["status"] in ("pending", "approved"):
                    if change["plan"]["expires"] <= now:
                        change["status"] = "expired"
                    elif change["plan"]["version"] != state["version"]:
                        change["status"] = "superseded"
            return dict(state, tip=tip, as_of=now)

    def draft(self, field, target, tests, ticket, ttl=MAX_AGE, *, channel="external"):
        with self._transaction() as db:
            state, _, _, now = self._load(db)
            require(state["active"] is None and type(ttl) is int, "存在未核验的高风险操作或有效期不合法")
            return proposal(state, field, target, tests, ticket, now, now + ttl, channel)

    def submit(self, envelope, *, local_limit=False):
        """The durable claim doubles as the human operations order. Never auto-dispatch it."""
        envelope = json.loads(canonical(envelope))
        with self._transaction() as db:
            state, journal, previous, now = self._load(db)
            require(isinstance(envelope, dict) and isinstance(envelope.get("signature"), str)
                    and len(canonical(envelope)) <= 32768)
            require(not db.execute("SELECT 1 FROM p4_events WHERE signature=?",
                                   (envelope.get("signature"),)).fetchone(), "签名已消费，请查询原操作")
            entry = dict(previous=previous, id=secrets.token_hex(16), time=now, envelope=envelope)
            record(state, self.policy, entry)
            if envelope["action"] in ("claim", "rollback"):
                require((envelope["plan"]["channel"] == "local-limit") == local_limit,
                        "操作通道与已批准方案不匹配")
            else:
                require(not local_limit)
            fingerprint = digest(entry)
            db.execute("INSERT INTO p4_events VALUES(?,?,?,?)",
                       (len(journal) + 1, canonical(entry), envelope["signature"], fingerprint))
            require(db.execute("UPDATE p4_control SET sequence=sequence+1,tip=? WHERE id=1 AND tip=?",
                               (fingerprint, previous)).rowcount == 1, "并发操作冲突")
            change_id = digest(envelope["plan"])
            change = state["changes"][change_id]
            receipt = dict(change=change_id, status=change["status"], tip=fingerprint)
            if envelope["action"] in ("claim", "rollback"):
                receipt.update(operation=change["operation"], fence=change["fence"], plan=change["plan"])
        return receipt
