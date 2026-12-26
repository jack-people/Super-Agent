"""Read-only diagnostics for an external PostgreSQL failover controller."""
import argparse
import json
import os
from pathlib import Path
import re

from .config import Config
from .infrastructure.postgres_ha import inspect_primary


def check_ledger(conn, cfg):
    return bool(conn.execute(
        "SELECT 1 FROM budget_ledgers WHERE ledger_id=%s AND state='active' AND verified_at IS NOT NULL "
        "AND schema_version=1 AND (SELECT max(version) FROM super_agent_schema_migrations)=13 "
        "AND (SELECT max(version) FROM ctx_schema_version)=6", (cfg.postgres_budget_ledger_id,)).fetchone())


def primary(conn, cfg):
    status = inspect_primary(conn, cfg, require_sync=False)
    point = conn.execute(
        "SELECT pg_current_wal_flush_lsn()::text, (pg_control_checkpoint()).timeline_id").fetchone()
    return dict(status, timeline=point[1], min_lsn=point[0], ok=status["protected"] and check_ledger(conn, cfg))


def candidate(conn, cfg, timeline, min_lsn):
    # This is a lower bound and local consistency check. Only the external
    # authority can prove isolation, last-primary lineage and the correct target.
    if (not timeline or timeline < 1 or not re.fullmatch(r"[0-9a-fA-F]{1,8}/[0-9a-fA-F]{1,8}", min_lsn or "")
            or not int(min_lsn.replace("/", ""), 16)):
        raise ValueError("require timeline and minimum WAL position")
    row = conn.execute("""
        SELECT (pg_control_system()).system_identifier::text=%s,
               (pg_control_checkpoint()).timeline_id=%s,
               pg_is_in_recovery() AND pg_get_wal_replay_pause_state()='not paused',
               NOT EXISTS (SELECT 1 FROM pg_stat_wal_receiver),
               pg_last_wal_replay_lsn()>=%s::pg_lsn AND pg_last_wal_replay_lsn()>=pg_last_wal_receive_lsn(),
               current_setting('fsync')='on' AND current_setting('primary_slot_name')=%s
        """, (cfg.postgres_ha_system_id, timeline, min_lsn, cfg.postgres_ha_standby)).fetchone()
    checks = dict(zip(("cluster", "timeline", "replaying", "disconnected", "caught_up", "slot"), map(bool, row)))
    return dict(checks, ok=all(checks.values()) and check_ledger(conn, cfg))


def probe(cfg, *, standby=False, timeline=None, min_lsn=None):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    if not cfg.postgres_ha_system_id:
        raise ValueError("HA disabled")
    url = os.environ["SUPER_AGENT_HA_CANDIDATE_URL" if standby else "SUPER_AGENT_DATABASE_URL"]
    if not url.startswith(("postgresql://", "postgres://")):
        raise ValueError("explicit PostgreSQL URI required")
    if standby:
        params = conninfo_to_dict(url)
        if (not params.get("host") or "service" in params or "hostaddr" in params
                or "," in params["host"] or not params.get("dbname")):
            raise ValueError("require one direct standby address")
    with psycopg.connect(url, target_session_attrs="standby" if standby else "read-write",
                         connect_timeout=3, options="-c statement_timeout=5000 -c search_path=pg_catalog,public") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        return candidate(conn, cfg, timeline, min_lsn) if standby else primary(conn, cfg)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("primary", "candidate"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--timeline", type=int)
    parser.add_argument("--min-lsn")
    args = parser.parse_args(argv)
    try:
        cfg = Config(**json.loads(args.config.read_text(encoding="utf-8-sig")))
        result = probe(cfg, standby=args.action == "candidate", timeline=args.timeline, min_lsn=args.min_lsn)
    except Exception:
        result = {"ok": False, "reason": "check_unavailable"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
