"""Work-conserving repository admission, held only for the claim transaction."""
from datetime import datetime, timedelta, timezone
import hashlib

from ..domain.clock import now


def queued(db, *, postgres, repository, repo_limit, ledger_id=None, peek=False):
    # Each managed project owns its own baseline. All unbound tasks of the
    # configured repository share one bucket. The file lock remains authoritative
    # for aliases, external repositories and metadata mutations.
    scoped = bool(repo_limit and repository)
    columns = "t.id" if peek else "t.*"
    sql = f"SELECT {columns} FROM tasks t "
    args = []
    if scoped:
        sql += ("LEFT JOIN (SELECT COALESCE(project_id,'') AS bucket,count(*) AS busy FROM tasks "
                "WHERE repository=? AND status IN ('running','pausing') GROUP BY COALESCE(project_id,'')) b "
                "ON b.bucket=COALESCE(t.project_id,'') ")
        args.append(repository)
    sql += "WHERE t.status='queued' "
    if repository:
        sql += "AND t.repository=? "
        args.append(repository)
    if ledger_id:
        sql += ("AND (t.next_retry_at IS NULL OR t.next_retry_at <= "
                "to_char(statement_timestamp() AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"+00:00\"')) "
                "AND NOT EXISTS (SELECT 1 FROM budget_entries b WHERE b.ledger_id=? "
                "AND b.task_id=t.id AND b.kind='charge' "
                "AND (b.status IN ('pending','unknown') OR b.disputed)) ")
        args.append(ledger_id)
    else:
        sql += "AND (t.next_retry_at IS NULL OR t.next_retry_at <= ?) "
        args.append(now())
    order = "ORDER BY "
    if scoped:
        sql += "AND COALESCE(b.busy,0) < ? "
        args.append(repo_limit)
        # Give idle projects a turn, but don't indefinitely bypass old work.
        age = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="milliseconds")
        order += "CASE WHEN t.created_at<=? THEN -1 ELSE COALESCE(b.busy,0) END,"
    order += "t.created_at,t.id LIMIT 1"
    if postgres and not peek:
        order += " FOR UPDATE OF t SKIP LOCKED"
    # SQLite already holds BEGIN IMMEDIATE. On PostgreSQL two different task
    # rows can win SKIP LOCKED from the same snapshot. Serialize the final
    # count per bucket, rechecking at READ COMMITTED before starting a lease.
    for _ in range(4):
        row = db.execute(sql + order, tuple(args + ([age] if scoped else []))).fetchone()
        if not row or not scoped or peek or not postgres:
            return row
        bucket = row["project_id"] or ""
        material = f"repo-slot\0{repository}\0{bucket}".encode()
        key = int.from_bytes(hashlib.sha256(material).digest()[:8], "big", signed=True)
        acquired = db.execute("SELECT pg_try_advisory_xact_lock(?) AS acquired", (key,)).fetchone()
        if acquired["acquired"]:
            current = db.execute(
                "SELECT count(*) AS n FROM tasks WHERE repository=? AND COALESCE(project_id,'')=? "
                "AND status IN ('running','pausing')", (repository, bucket)).fetchone()
            if current["n"] < repo_limit:
                return row
        sql += "AND COALESCE(t.project_id,'')<>? "
        args.append(bucket)
    return None
