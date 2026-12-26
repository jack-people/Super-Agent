"""Local reconciliation for jobs whose external process exit was independently verified."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
from uuid import UUID

from .config import Config
from .domain.clock import now
from .domain.errors import UserError


def confirm_stopped(store, job_id, generation, evidence_id):
    """Only close an uncertain job. Never execute commands or synthesize a success."""
    reference = str(UUID(evidence_id))
    with store.tx() as db:
        lock = " FOR UPDATE" if store.backend == "postgresql" else ""
        row = db.execute("SELECT * FROM background_jobs WHERE id=?" + lock, (job_id,)).fetchone()
        if not row or generation != row["generation"]:
            raise UserError("Missing job or changed generation")
        if row["status"] != "needs_review" and not (
                row["status"] == "running" and generation == 0 and row["owner_id"] is None):
            raise UserError("Only unowned historical jobs or uncertain executions can be reconciled")
        stamp = now()
        changed = db.execute(
            "UPDATE background_jobs SET status='interrupted',updated_at=?,finished_at=?,error=?,"
            "callback_state='off',lease_until_ms=NULL WHERE id=? AND generation=? AND status=?",
            (stamp, stamp, "Stop verified by operator. Evidence " + reference, job_id, generation, row["status"]))
        if changed.rowcount != 1:
            raise UserError("Job changed during reconciliation")
        store.write_realtime_event(db, row["thread_id"], "job.interrupted", "job-admin",
                                   dict(job_id=job_id, generation=generation, status="interrupted"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("log"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--evidence-id", required=True, help="UUID of the external verification record")
    parser.add_argument("--confirm-stopped", action="store_true", required=True)
    args = parser.parse_args(argv)
    url = os.environ.get("SUPER_AGENT_DATABASE_URL")
    try:
        cfg = Config(**json.loads(args.config.read_text(encoding="utf-8-sig"))) if args.config else Config()
        if url:
            from .infrastructure.postgres_store import PostgresStore
            if not url.startswith(("postgresql://", "postgres://")):
                raise UserError("Expected PostgreSQL URL")
            store = PostgresStore(url, config=cfg, migrate=False)
        else:
            if cfg.postgres_ha_system_id:
                raise UserError("PostgreSQL HA requires a database URL")
            from .infrastructure.sqlite_store import Store
            path = args.state_dir / "super-agent.sqlite"
            if not path.is_file():
                raise UserError("Missing SQLite file")
            store = Store(path)
        with closing(store):
            confirm_stopped(store, args.job_id, args.generation, args.evidence_id)
    except Exception:
        parser.exit(1, "No confirmation available. Check database, evidence UUID, job status and generation.\n")
    print("Job recorded as interrupted.")


if __name__ == "__main__":
    main()
