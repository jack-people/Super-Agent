"""Database-clock fencing shared by background consumers. No lock spans remote I/O."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import sqlite3
import threading
from uuid import uuid4

from ..domain.errors import UserError
from .execution_lease import database_ms, timestamp


class LeaseLost(UserError):
    def __init__(self):
        super().__init__("background consumer lease lost")


def clock(db):
    backend = "sqlite" if isinstance(db, sqlite3.Connection) else "postgresql"
    return timestamp(database_ms(db, backend))


def shift(stamp, seconds):
    return (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def instance(store):
    # A store belongs to a single process lifetime. Different startup directories
    # and recycled PIDs must not inherit one another's publication rights.
    return store.__dict__.setdefault("_consumer_instance", uuid4().hex)


KEY = "consumer=? AND mode=? AND policy_version=? AND partition_key=?"
CLEANUP_KEY = ("cleanup", "retention", "v1", "database")
MONITOR_KEY = ("monitor", "journal", "v1", "database")


def budget_key(ledger_id):
    return "reconcile", "budget", "v1", ledger_id


def _lock(db, key):
    suffix = "" if isinstance(db, sqlite3.Connection) else " FOR UPDATE"
    return db.execute("SELECT * FROM consumer_offsets WHERE " + KEY + suffix, key).fetchone()


@dataclass(frozen=True)
class Lease:
    key: tuple[str, str, str, str]
    owner: str
    generation: int

    def check_scope(self, store, key):
        if self.owner != instance(store) or self.key != key:
            raise LeaseLost()

    def require(self, db):
        row = _lock(db, self.key)
        if (not row or row["lease_owner"] != self.owner or row["lease_generation"] != self.generation
                or not row["lease_until"] or row["lease_until"] <= clock(db)):
            raise LeaseLost()
        return row["cursor"]

    def renew(self, db, seconds):
        self.require(db)
        when = clock(db)
        until = shift(when, seconds)
        if not db.execute("UPDATE consumer_offsets SET lease_until=?,updated_at=? WHERE " + KEY +
                          " AND lease_owner=? AND lease_generation=? AND lease_until>?",
                          (until, when, *self.key, self.owner, self.generation, when)).rowcount:
            raise LeaseLost()
        return until

    def complete(self, db, count=1, *, keep=False):
        """Fence the final write after applying local effects. Raise to roll back all of them."""
        self.require(db)
        when = clock(db)
        clear = "" if keep else ",lease_owner=NULL,lease_until=NULL"
        if not db.execute("UPDATE consumer_offsets SET cursor=cursor+?,updated_at=?" + clear +
                          " WHERE " + KEY + " AND lease_owner=? AND lease_generation=? AND lease_until>?",
                          (count, when, *self.key, self.owner, self.generation, when)).rowcount:
            raise LeaseLost()


def acquire(db, key, owner, seconds, *, interval=0, share=False):
    """Serialize acquisition and sample time *after* waiting for the previous writer."""
    created = db.execute(
        "INSERT INTO consumer_offsets(consumer,mode,policy_version,partition_key,updated_at) "
        "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING", (*key, clock(db))).rowcount
    row = _lock(db, key)
    when = clock(db)
    live = row["lease_owner"] and row["lease_until"] > when
    if live and (not share or row["lease_owner"] != owner):
        return None
    if not created and not row["lease_owner"] and interval and shift(row["updated_at"], interval) > when:
        return None
    generation = row["lease_generation"] + (0 if live else 1)
    db.execute("UPDATE consumer_offsets SET lease_owner=?,lease_generation=?,lease_until=?,updated_at=? WHERE " +
               KEY, (owner, generation, shift(when, seconds), when, *key))
    return Lease(key, owner, generation)


@contextmanager
def heartbeat(seconds, renew):
    """Only active remote work needs a continuing heartbeat. A failed renewal stops further renewals."""
    stop = threading.Event()

    def pulse():
        while not stop.wait(max(0.1, seconds / 3)):
            try:
                renew()
            except Exception:
                # Never revive a possibly expired generation. The publication
                # transaction independently verifies its owner and both deadlines.
                return

    thread = threading.Thread(target=pulse, daemon=True, name="consumer-heartbeat")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
