"""Persistent direct-model quotas. No prompts, responses or API keys are stored."""
from contextlib import closing
from datetime import date
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
import sqlite3
import logging
import time
import uuid

from ..domain.errors import UserError
from ..infrastructure.capture import attempt_id
from ..ports.repositories import BudgetLedger


def _link_attempt(db, table):
    # Called under the SQLite writer lock. Old rows deliberately retain NULL.
    if not any(row[1] == "attempt_id" for row in db.execute(f"PRAGMA table_info({table})")):
        db.execute(f"ALTER TABLE {table} ADD COLUMN attempt_id TEXT")
    db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_attempt ON {table}(attempt_id)")


def task_token_limit(directory, default):
    """Read the dashboard override once per execution, including on separate workers."""
    try:
        value = (Path(directory) / "task-token-limit").read_bytes().strip()
    except FileNotFoundError:
        return default
    if not value.isdigit() or len(value) > 16 or int(value) > 2**53 - 1:
        raise UserError("无法读取单任务 Token 上限，请在设置中重新保存。")
    return int(value)


def save_task_token_limit(directory, value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise UserError("单任务 Token 上限必须为非负安全整数。")
    path = Path(directory) / "task-token-limit"
    pending = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        pending.write_text(str(value), encoding="ascii")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return value


def record_model_usage(path, task_id, entries, config):
    """Record calls outside the execution quota without charging a reservation twice."""
    if not entries or not task_id:
        return
    try:
        ledger = WorkerBudget(path, task_id, config)
        with closing(ledger._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS model_activity (task TEXT, role TEXT, provider TEXT,"
                       " inputs INTEGER, outputs INTEGER)")
            db.execute("CREATE INDEX IF NOT EXISTS activity_task ON model_activity(task)")
            _link_attempt(db, "model_activity")
            db.executemany("INSERT INTO model_activity(task,role,provider,inputs,outputs,attempt_id) "
                           "VALUES(?,?,?,?,?,?) ON CONFLICT(attempt_id) DO NOTHING",
                           [(task_id, *entry[:4], entry[4] if len(entry) > 4 else None) for entry in entries])
    except (BudgetExceeded, sqlite3.Error, OSError):
        logging.getLogger(__name__).warning("Unable to record auxiliary model usage")


def task_token_usage(path, task_ids):
    """Read a dashboard page in one query. Reservations are never consumption."""
    if not task_ids or not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        # Older ledgers retained only the combined amount for settled requests.
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        has_split = "charge_usage" in tables
        split = "sum(u.prompt_tokens), sum(u.completion_tokens)" if has_split else "NULL, NULL"
        join = "LEFT JOIN charge_usage u ON u.id=c.id AND c.pending=0" if has_split else ""
        source = "s.provider, s.role" if "charge_source" in tables else "NULL, NULL"
        if "charge_source" in tables:
            join += " LEFT JOIN charge_source s ON s.id=c.id"
        placeholders = ','.join('?' for _ in task_ids)
        rows = db.execute(f"""
            SELECT c.task, sum(CASE WHEN c.pending=0 THEN c.tokens END), sum(c.pending), {split}, {source}
            FROM charges c {join}
            WHERE c.task IN ({placeholders}) GROUP BY c.task, 6, 7
        """, task_ids).fetchall()
        if 'model_activity' in tables:
            rows.extend(db.execute(f"""
                SELECT task, sum(inputs+outputs), count(*)-count(inputs), sum(inputs), sum(outputs), provider, role
                FROM model_activity WHERE task IN ({placeholders}) GROUP BY task, provider, role
            """, task_ids))
    return summarize_usage(rows)


def summarize_usage(rows):
    usage = {}
    for task_id, total, pending, inputs, outputs, provider, role in rows:
        item = usage.setdefault(task_id, dict(total_tokens=None, prompt_tokens=0,
                                               completion_tokens=0, unconfirmed_requests=0))
        item["unconfirmed_requests"] += pending
        if total is not None:
            item["total_tokens"] = (item["total_tokens"] or 0) + total
            item["prompt_tokens"] += inputs or 0
            item["completion_tokens"] += outputs or 0
        if provider:
            item.setdefault("breakdown", []).append(dict(provider=provider, role=role,
                total_tokens=total, prompt_tokens=inputs, completion_tokens=outputs, unconfirmed_requests=pending))
    for item in usage.values():
        if item["prompt_tokens"] + item["completion_tokens"] != item["total_tokens"]:
            item["prompt_tokens"] = item["completion_tokens"] = None
    return usage


class BudgetExceeded(Exception):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


def split_usage(usage):
    data = usage if isinstance(usage, dict) else {}
    inputs, outputs = data.get("prompt_tokens"), data.get("completion_tokens")
    if type(inputs) is not int or not 0 < inputs < 2**53 or type(outputs) is not int or not 0 <= outputs < 2**53:
        return None, None
    return inputs, outputs


def validate_estimate(request_bytes, max_output):
    if any(type(n) is not int or not 0 <= n < 2**53 for n in (request_bytes, max_output)):
        raise BudgetExceeded("invalid_estimate")


def nano_price(input_rate, output_rate, inputs, outputs):
    cost = Decimal(str(input_rate)) * inputs + Decimal(str(output_rate)) * outputs
    return int((cost * 1000).to_integral_value(rounding=ROUND_CEILING))


class WorkerBudget:
    INPUT_MARGIN = 256

    def __init__(self, path, task_id, config, *, provider=None, role="executor"):
        if getattr(config, "postgres_budget_ledger_id", ""):
            raise BudgetExceeded("refusing_sqlite_budget_fallback")
        self.path = Path(path)
        self.task_id = task_id
        self.config = config
        self.provider = provider
        self.role = role
        self.require_existing = bool(getattr(config, "cross_node_enabled", False))
        if self.require_existing:
            try:
                with closing(self._connect()) as db:
                    db.execute("SELECT id,task,day,tokens,nano_usd,pending FROM charges LIMIT 0")
            except sqlite3.Error as exc:
                raise BudgetExceeded("shared_budget_ledger_unavailable") from exc
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        schema = """
                CREATE TABLE IF NOT EXISTS charges (
                    id INTEGER PRIMARY KEY, task TEXT, day TEXT,
                    tokens INTEGER, nano_usd INTEGER, pending INTEGER
                );
                CREATE INDEX IF NOT EXISTS charges_task ON charges(task);
                CREATE INDEX IF NOT EXISTS charges_day ON charges(day);
            """
        # Concurrent workers can create the shared ledger file at the same
        # moment; SQLite may briefly report the new database as busy/readonly.
        for attempt in range(10):
            try:
                with closing(sqlite3.connect(path, timeout=10)) as db:
                    db.executescript(schema)
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if attempt == 9 or not any(word in message for word in ("locked", "busy", "readonly")):
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _connect(self):
        if not self.require_existing:
            return sqlite3.connect(self.path, timeout=10)
        try:
            return sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)
        except sqlite3.Error as exc:
            raise BudgetExceeded("shared_budget_ledger_unavailable") from exc

    def _price(self, inputs, outputs):
        if self.provider == "codex" or (self.provider or "").startswith("custom-"):
            return 0  # Other providers have no configured DeepSeek API price.
        return nano_price(self.config.executor_input_usd_per_million,
                          self.config.executor_output_usd_per_million, inputs, outputs)

    def _totals(self, db, day):
        tokens, cost, pending = db.execute(
            "SELECT coalesce(sum(tokens),0),coalesce(sum(nano_usd),0),coalesce(sum(pending),0)"
            " FROM charges WHERE task=?", (self.task_id,)
        ).fetchone()
        daily = db.execute("SELECT coalesce(sum(nano_usd),0) FROM charges WHERE day=?", (day,)).fetchone()[0]
        return tokens, cost, daily, pending

    def task_byte_limit(self, max_output):
        """Advisory only. reserve() rechecks all quotas in one write transaction."""
        if not self.config.executor_task_tokens:
            return None
        remaining = self.config.executor_task_tokens - self.snapshot()["task_tokens"]
        return max(0, remaining - self.INPUT_MARGIN - max_output)

    def _check_limits(self, request_bytes, max_output, charge, tokens, cost, daily):
        c = self.config
        inputs = request_bytes + self.INPUT_MARGIN
        if c.executor_task_tokens and tokens + inputs + max_output > c.executor_task_tokens:
            raise BudgetExceeded(
                "task_tokens", limit=c.executor_task_tokens, charged=tokens,
                remaining=max(0, c.executor_task_tokens - tokens),
                request_bytes=request_bytes, margin=self.INPUT_MARGIN,
                max_output=max_output, required=inputs + max_output,
            )
        if c.executor_task_usd and cost + charge > round(c.executor_task_usd * 1e9):
            raise BudgetExceeded("task_usd")
        if c.executor_daily_usd and daily + charge > round(c.executor_daily_usd * 1e9):
            raise BudgetExceeded("daily_usd")

    def reserve(self, request_bytes, max_output):
        validate_estimate(request_bytes, max_output)
        # A conservative UTF-8 estimate including the tool schemas and message envelope.
        inputs = request_bytes + self.INPUT_MARGIN
        charge = self._price(inputs, max_output)
        day = date.today().isoformat()
        c = self.config
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tokens = cost = daily = 0
            if c.executor_task_tokens or c.executor_task_usd or c.executor_daily_usd:
                tokens, cost, daily, _ = self._totals(db, day)
            self._check_limits(request_bytes, max_output, charge, tokens, cost, daily)
            _link_attempt(db, "charges")
            row = db.execute("INSERT INTO charges(task,day,tokens,nano_usd,pending,attempt_id) VALUES(?,?,?,?,1,?)",
                             (self.task_id, day, inputs + max_output, charge, attempt_id())).lastrowid
            if self.provider:
                db.execute("CREATE TABLE IF NOT EXISTS charge_source"
                           " (id INTEGER PRIMARY KEY, provider TEXT NOT NULL, role TEXT NOT NULL)")
                db.execute("INSERT INTO charge_source VALUES(?,?,?)", (row, self.provider, self.role))
            return row

    def settle(self, reservation, usage):
        # Unknown charges (lost response, missing usage or crash) retain the reservation.
        inputs, outputs = split_usage(usage)
        if inputs is None:
            return
        with closing(self._connect()) as db, db:
            updated = db.execute("UPDATE charges SET tokens=?,nano_usd=?,pending=0 WHERE id=? AND task=? AND pending=1",
                                 (inputs + outputs, self._price(inputs, outputs), reservation, self.task_id))
            if updated.rowcount:
                # The write lock also serializes the first upgrade of an existing ledger.
                db.execute("CREATE TABLE IF NOT EXISTS charge_usage (id INTEGER PRIMARY KEY,"
                           " prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL)")
                db.execute("INSERT INTO charge_usage VALUES(?,?,?)", (reservation, inputs, outputs))

    def snapshot(self):
        with closing(self._connect()) as db:
            tokens, cost, daily, pending = self._totals(db, date.today().isoformat())
        return {"task_tokens": tokens, "task_estimated_usd": cost / 1e9,
                "daily_estimated_usd": daily / 1e9, "unconfirmed_requests": pending}


class SQLiteLedger:
    """Legacy storage. Keep file creation lazy so restore can detect missing data."""
    postgres = False

    def __init__(self, path, store=None):
        self.path = Path(path)
        self.store = store
        self.reference = str(self.path)

    def worker(self, task, config, *, provider=None, role="executor"):
        return WorkerBudget(self.path, task, config, provider=provider, role=role)

    def usage(self, tasks):
        return task_token_usage(self.path, tasks)

    def record(self, task, entries, config):
        record_model_usage(self.path, task, entries, config)

    def reconcile(self, *, grace=300, lease=None):
        from ..infrastructure.journal_consumer import reconcile
        return reconcile(self.store, self.path, grace=grace, lease=lease)

    def verify(self, reference):
        if Path(reference).resolve() != self.path.resolve():
            raise BudgetExceeded("budget_reference_mismatch")
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
            db.execute("SELECT id,task,day,tokens,nano_usd,pending FROM charges LIMIT 0")


def budget_ledger(store, config, directory) -> BudgetLedger:
    selected = getattr(config, "postgres_budget_ledger_id", "")
    if selected:
        if store.backend != "postgresql":
            raise UserError("PostgreSQL budget requires a PostgreSQL store")
        from ..infrastructure.postgres_budget import PostgresLedger
        ledger = PostgresLedger(store, config, directory)
        ledger.verify(ledger.reference)
        return ledger
    if store.backend == "postgresql":
        with store.tx(write=False) as db:
            if db.execute("SELECT 1 FROM budget_ledgers WHERE state IN ('active','frozen') "
                          "UNION ALL SELECT 1 FROM budget_imports WHERE retired_at IS NULL").fetchone():
                raise UserError("Explicit PostgreSQL budget ledger identity required")
    return SQLiteLedger(Path(directory) / "worker-budget.sqlite", store)
