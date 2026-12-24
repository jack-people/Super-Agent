"""Persistent direct-model quotas. No prompts, responses or API keys are stored."""
from contextlib import closing
from datetime import date
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
import sqlite3
import time
import uuid

from ..domain.errors import UserError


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


def task_token_usage(path, task_ids):
    """Read a dashboard page in one query. Reservations are never consumption."""
    if not task_ids or not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        # Older ledgers retained only the combined amount for settled requests.
        has_split = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='charge_usage'").fetchone()
        split = "sum(u.prompt_tokens), sum(u.completion_tokens)" if has_split else "NULL, NULL"
        join = "LEFT JOIN charge_usage u ON u.id=c.id AND c.pending=0" if has_split else ""
        rows = db.execute(f"""
            SELECT c.task, sum(CASE WHEN c.pending=0 THEN c.tokens END), sum(c.pending), {split}
            FROM charges c {join}
            WHERE c.task IN ({','.join('?' for _ in task_ids)}) GROUP BY c.task
        """, task_ids)
        usage = {}
        for task_id, total, pending, inputs, outputs in rows:
            if inputs is None or inputs + outputs != total:
                inputs = outputs = None
            usage[task_id] = dict(total_tokens=total, prompt_tokens=inputs,
                                  completion_tokens=outputs, unconfirmed_requests=pending)
        return usage


class BudgetExceeded(Exception):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


class WorkerBudget:
    INPUT_MARGIN = 256

    def __init__(self, path, task_id, config):
        self.path = Path(path)
        self.task_id = task_id
        self.config = config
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
        c = self.config
        cost = (Decimal(str(c.executor_input_usd_per_million)) * inputs
                + Decimal(str(c.executor_output_usd_per_million)) * outputs)
        return int((cost * 1000).to_integral_value(rounding=ROUND_CEILING))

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

    def reserve(self, request_bytes, max_output):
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
            return db.execute("INSERT INTO charges(task,day,tokens,nano_usd,pending) VALUES(?,?,?,?,1)",
                              (self.task_id, day, inputs + max_output, charge)).lastrowid

    def settle(self, reservation, usage):
        # Unknown charges (lost response, missing usage or crash) retain the reservation.
        if not isinstance(usage, dict):
            return
        inputs, outputs = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if type(inputs) is not int or inputs <= 0 or type(outputs) is not int or outputs < 0:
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
