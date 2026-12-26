"""Local authorized metadata feed. Publish references atomically, recheck access on every page."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

from .application.timeline import Viewer
from .config import Config
from .domain.errors import UserError
from .infrastructure import consumer_leases as leases
from .infrastructure.journal import label


def destination(config):
    viewer = Viewer.from_config(config)
    if not (config.journal_export_enabled and config.timeline_export_access and viewer.actor):
        raise UserError("background journal export not authorized")
    partition = json.dumps([viewer.repository, viewer.actor, viewer.channel, config.journal_export_destination],
                           separators=(",", ":"))
    return viewer, ("export", "metadata", "v1", partition)


def _rows(db, viewer, key, limit, after=None):
    # Use the receipt set, not a recorded_at watermark. Late commits must remain visible.
    where = "r.object_key IS NULL" if after is None else "r.outcome='done' AND r.result_ref>?"
    order = "e.recorded_at,e.interaction_id" if after is None else "r.result_ref"
    args = [*key, viewer.repository, viewer.actor, viewer.actor, "journal:" + viewer.channel, viewer.channel]
    if after is not None:
        args.append(f"{after:020d}")
    rows = db.execute(
        "SELECT e.interaction_id,e.kind,e.recorded_at,e.project_id,r.result_ref FROM interaction_events e "
        "LEFT JOIN consumer_results r ON r.consumer=? AND r.mode=? AND r.policy_version=? AND r.partition_key=? "
        "AND r.object_key=e.interaction_id WHERE e.repository=? AND e.source_epoch='live' AND e.owner_id=? "
        "AND (e.principal_id IS NULL OR e.principal_id=?) AND e.source=? AND (e.project_id IS NULL OR EXISTS "
        "(SELECT 1 FROM projects p JOIN project_access a ON p.id=a.project_id WHERE p.id=e.project_id "
        "AND p.status='active' AND p.repository=e.repository AND a.principal=e.owner_id AND a.source=?)) "
        f"AND {where} ORDER BY {order} LIMIT ?", (*args, limit)).fetchall()
    return rows


def _check_projects(db, store, rows, viewer):
    lock = " FOR SHARE" if store.backend == "postgresql" else ""
    for project in sorted({r["project_id"] for r in rows if r["project_id"]}):
        if not db.execute(
                "SELECT p.id FROM projects p JOIN project_access a ON p.id=a.project_id "
                "WHERE p.id=? AND p.status='active' AND p.repository=? AND a.principal=? AND a.source=?" + lock,
                (project, viewer.repository, viewer.actor, viewer.channel)).fetchone():
            raise UserError("journal export access changed")


def _audit(db, viewer, key, operation, count):
    db.execute("INSERT INTO interaction_access_audit VALUES(?,?,?,?,?,?,?,?,?)",
               (uuid4().hex, leases.clock(db), viewer.actor, viewer.channel, operation, "destination",
                sha256(key[-1].encode()).hexdigest(), "allowed", count))


def publish(store, config, lease):
    viewer, key = destination(config)
    lease.check_scope(store, key)
    with store.tx() as db:
        start = lease.require(db)
        rows = _rows(db, viewer, key, config.consumer_batch_size)
        _check_projects(db, store, rows, viewer)
        when = leases.clock(db)
        for position, row in enumerate(rows, start + 1):
            db.execute("INSERT INTO consumer_results(consumer,mode,policy_version,partition_key,object_key,"
                       "lease_generation,outcome,result_ref,updated_at) VALUES(?,?,?,?,?,?,'done',?,?)",
                       (*key, row["interaction_id"], lease.generation, f"{position:020d}", when))
        if rows:
            _audit(db, viewer, key, "export.publish", len(rows))
        lease.complete(db, len(rows))
        return len(rows)


def page(store, config, *, after=0, limit=50):
    viewer, key = destination(config)
    if type(after) is not int or not 0 <= after < 2**63 or type(limit) is not int or not 1 <= limit <= 500:
        raise UserError("invalid export position or page size")
    with store.tx() as db:
        rows = _rows(db, viewer, key, limit, after)
        _check_projects(db, store, rows, viewer)
        items = [{"position": int(row["result_ref"]), "interaction_id": row["interaction_id"],
                  "at": row["recorded_at"], "kind": label(row["kind"])} for row in rows]
        _audit(db, viewer, key, "export.read", len(items))
        return {"items": items, "next": items[-1]["position"] if items else after}


def main():
    parser = argparse.ArgumentParser(description="Read a page of published local journal metadata")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=Path("log"))
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    try:
        cfg = Config(**json.loads(args.config.read_text(encoding="utf-8-sig")))
        destination(cfg)
        url = os.environ.get("SUPER_AGENT_DATABASE_URL")
        if url:
            from .infrastructure.postgres_store import PostgresStore
            store = PostgresStore(url, config=cfg, migrate=False)
        else:
            from .infrastructure.sqlite_store import Store
            path = args.state_dir / "super-agent.sqlite"
            if not path.is_file():
                raise UserError("select initialized storage")
            store = Store(path)
        with closing(store):
            result = page(store, cfg, after=args.after, limit=args.limit)
    except Exception:
        parser.error("cannot read journal export, check storage, authorization and page options")
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
