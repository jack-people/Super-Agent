"""Opt-in one-primary, one named synchronous physical standby policy."""
from contextlib import contextmanager
import re

from ..domain.errors import DatabaseUnavailable


# One row even when the sender disappears. Require the physical slot to be
# active on this sender. A logical subscription with a matching name won't do.
_STATUS = """
SELECT (pg_catalog.pg_control_system()).system_identifier::text AS system_id,
       pg_catalog.pg_is_in_recovery() AS replica,
       EXISTS (SELECT 1 FROM budget_ledgers WHERE ledger_id=%s AND schema_version=1
               AND state='active' AND verified_at IS NOT NULL) AS ledger_ok,
       current_setting('fsync') AS fsync,
       current_setting('synchronous_commit') AS durability,
       current_setting('synchronous_standby_names') AS names,
       count(*) AS senders,
       bool_and(r.state='streaming' AND r.sync_state='sync'
                AND s.slot_type='physical' AND s.slot_name=r.application_name
                AND r.flush_lsn IS NOT NULL AND r.replay_lsn IS NOT NULL) AS synced,
       max(pg_catalog.pg_wal_lsn_diff(pg_catalog.pg_current_wal_flush_lsn(), r.flush_lsn))::bigint AS flush_bytes,
       max(pg_catalog.pg_wal_lsn_diff(pg_catalog.pg_current_wal_flush_lsn(), r.replay_lsn))::bigint AS replay_bytes
FROM pg_catalog.pg_stat_replication r
LEFT JOIN pg_catalog.pg_replication_slots s ON s.active_pid=r.pid
WHERE r.application_name=%s
"""


def evaluate(row, config):
    if row["system_id"] != config.postgres_ha_system_id or row["replica"] or not row["ledger_ok"]:
        # Even reads from another cluster could authorize the wrong principal.
        raise DatabaseUnavailable("PostgreSQL primary identity mismatch")
    name = config.postgres_ha_standby
    names = row["names"].strip()
    flush, replay = row["flush_bytes"], row["replay_bytes"]
    reason = "ok"
    if (row["fsync"] != "on" or row["durability"] != "remote_apply"
            or not (names == name or re.fullmatch(r"(?i:FIRST)\s+1\s*\(\s*" + re.escape(name) + r"\s*\)", names))):
        reason = "unsafe_policy"
    elif row["senders"] != 1 or not row["synced"] or flush is None or replay is None:
        reason = "standby_unavailable"
    elif max(flush, replay) > config.postgres_ha_max_lag_bytes:
        reason = "replication_lag"
    return {"protected": reason == "ok", "reason": reason,
            "flush_bytes": None if flush is None else max(0, flush),
            "replay_bytes": None if replay is None else max(0, replay)}


def inspect_primary(conn, config, *, require_sync=True, refresh=False):
    if not config.postgres_ha_system_id:
        return None
    from psycopg import Error
    from psycopg.rows import dict_row

    try:
        with conn.cursor(row_factory=dict_row) as cur:
            if refresh:
                cur.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
            args = (config.postgres_budget_ledger_id, config.postgres_ha_standby)
            status = evaluate(cur.execute(_STATUS, args).fetchone(), config)
    except Error:
        raise DatabaseUnavailable("PostgreSQL replication check unavailable") from None
    if require_sync and not status["protected"]:
        raise DatabaseUnavailable("PostgreSQL synchronous standby required")
    return status


@contextmanager
def confirmed_commit(conn, committing=lambda: True):
    """A canceled SyncRep wait can return COMMIT with a warning after local durability."""
    from psycopg import OperationalError
    warning = False

    def observe(diag):
        nonlocal warning
        if committing() and diag.sqlstate == "01000":
            warning = True

    conn.add_notice_handler(observe)
    try:
        yield
        if warning:
            raise OperationalError("PostgreSQL replication acknowledgement uncertain")
    finally:
        conn.remove_notice_handler(observe)
