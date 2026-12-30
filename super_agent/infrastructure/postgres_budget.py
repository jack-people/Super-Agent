"""Transactional PostgreSQL accounting. No provider I/O or request bodies here."""
from decimal import Decimal
from hashlib import sha256
import json
import logging
import re
import uuid

from .budget_schema import VERSION
from . import consumer_leases, execution_lease
from .capture import attempt_id as current_attempt
from ..domain.clock import now
from ..domain.errors import UserError
from ..runtime.worker_budget import (
    BudgetExceeded, WorkerBudget, nano_price, save_task_token_limit, split_usage,
    summarize_usage, task_token_limit, validate_estimate,
)

_LOG = logging.getLogger(__name__)


def policy(config, limit):
    """Stable, non-secret policy used by provisioning and all runtime roles."""
    return json.dumps([
        limit, round(config.executor_task_usd * 1e9), round(config.executor_daily_usd * 1e9),
        str(Decimal(str(config.executor_input_usd_per_million)).normalize()),
        str(Decimal(str(config.executor_output_usd_per_million)).normalize()),
        config.memory_shadow_daily_calls, config.memory_shadow_daily_tokens,
        config.memory_background_max_workers,
    ], separators=(",", ":"))


def _lock(db, ledger, scope, key):
    args = (ledger, scope, str(key))
    db.execute("INSERT INTO budget_quota_locks VALUES(?,?,?) ON CONFLICT DO NOTHING", args)
    db.execute("SELECT key FROM budget_quota_locks WHERE ledger_id=? AND scope=? AND key=? FOR UPDATE", args)


def _quota(db, ledger, day, task):
    # Always day first, then task (including reservations spanning midnight).
    _lock(db, ledger, "day", day)
    _lock(db, ledger, "task", task)


def _totals(db, ledger, day, task):
    # One snapshot. Pending and indeterminate attempts consume the original estimate.
    row = db.execute("""
        SELECT COALESCE(sum(COALESCE(tokens,reserved_tokens)) FILTER(WHERE task_id=?),0) AS tokens,
               COALESCE(sum(COALESCE(nano_usd,reserved_nano_usd)) FILTER(WHERE task_id=?),0) AS cost,
               COALESCE(sum(COALESCE(nano_usd,reserved_nano_usd)) FILTER(WHERE billing_day=?),0) AS daily,
               count(*) FILTER(WHERE task_id=? AND status IN ('pending','unknown')) AS pending,
               count(*) FILTER(WHERE task_id=? AND (status='unknown' OR disputed)) AS unresolved
        FROM budget_entries WHERE ledger_id=? AND kind='charge' AND status<>'released'
          AND (task_id=? OR billing_day=?)""", (task, task, day, task, task, ledger, task, day)).fetchone()
    return {key: int(value) for key, value in row.items()}


class PostgresLedger:
    postgres = True

    def __init__(self, store, config, directory):
        self.store = store
        self.config = config
        self.directory = directory
        self.id = config.postgres_budget_ledger_id
        self.reference = f"pg-budget:v{VERSION}:{self.id}"
        self._timezone = None

    def _identity(self, db, *, write=False, exclusive=False, limit=None):
        lock = " FOR UPDATE" if exclusive else " FOR SHARE" if write else ""
        row = db.execute(
            "SELECT policy, timezone, timezone(timezone,statement_timestamp())::date AS day,"
            "current_setting('transaction_isolation') AS isolation FROM budget_ledgers "
            "WHERE ledger_id=? AND schema_version=? AND state='active' AND verified_at IS NOT NULL" + lock,
            (self.id, VERSION)).fetchone()
        if not row or (write and row["isolation"] != "read committed"):
            raise UserError("PostgreSQL budget ledger unavailable or incompatible")
        if limit is not None and row["policy"] != policy(self.config, limit):
            raise UserError("PostgreSQL budget policy mismatch")
        if self.config.cross_node_enabled:
            if self._timezone is not None and row["timezone"] != self._timezone:
                raise UserError("PostgreSQL budget timezone changed during execution")
            self._timezone = row["timezone"]
        return row["day"]

    def check_policy(self, db):
        self._identity(db, write=True, limit=self.limit())

    def limit(self):
        return task_token_limit(self.directory, self.config.executor_task_tokens)

    def set_limit(self, value):
        if "rsi" in self.config.consumer_jobs:
            from ..governance.boundary import DENIED
            raise UserError(DENIED)
        # Shared settings remain authoritative. A crash between file replacement
        # and DB commit fails closed until the operator restores the matching limit.
        with self.store.independent_tx() as db:
            self._identity(db, write=True, exclusive=True, limit=self.limit())
            save_task_token_limit(self.directory, value)
            db.execute("UPDATE budget_ledgers SET policy=? WHERE ledger_id=?", (policy(self.config, value), self.id))
        return value

    def verify(self, reference, *, task=None):
        self._probe(reference, task)

    def verify_deployment(self):
        """Return the verified effective policy, never a local path or DSN."""
        return self._probe(self.reference, None)

    def _probe(self, reference, task):
        class RollbackProbe(Exception):
            pass

        try:
            with self.store.independent_tx() as db:
                limit = self.limit()
                day = self._identity(db, write=True, limit=limit)
                if self.config.cross_node_enabled:
                    db.execute("SELECT assignment_id FROM budget_entries LIMIT 0")
                    db.execute("SELECT budget_ledger_id FROM model_usage LIMIT 0")
                    if not db.execute("SELECT bool_and(has_table_privilege(rel,perm)) AS allowed "
                                      "FROM unnest(ARRAY['model_usage','model_call_attempts','model_calls']) r(rel) "
                                      "CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE']) p(perm)").fetchone()["allowed"]:
                        raise UserError("Model usage accounting permissions unavailable")
                if reference != self.reference:
                    digest = sha256(reference.encode()).hexdigest()
                    if not reference or reference.startswith("pg-budget:") or not db.execute(
                            "SELECT 1 FROM budget_reference_map WHERE ledger_id=? AND reference_digest=?",
                            (self.id, digest)).fetchone():
                        raise UserError("Unverified budget checkpoint reference")
                    if task is not None and not db.execute(
                            "SELECT 1 FROM budget_imports WHERE ledger_id=? AND reference_digest=? "
                            "AND activated_at IS NOT NULL AND retired_at IS NULL", (self.id, digest)).fetchone():
                        raise UserError("Unverified budget source")
                if task is not None and (reference != self.reference or db.execute(
                        "SELECT 1 FROM budget_import_rows WHERE ledger_id=? AND task_id=? LIMIT 1",
                        (self.id, task)).fetchone()):
                    from .budget_import import check_task
                    check_task(db, self.id, task)
                key = uuid.uuid4().hex
                _lock(db, self.id, "probe", key)
                db.execute("INSERT INTO budget_entries(ledger_id,attempt_id,call_id,kind,task_id,billing_day,"
                           "status,reserved_tokens,reserved_nano_usd) VALUES(?,?,?,'charge',?,?,'pending',0,0)",
                           (self.id, key, key, key, day))
                db.execute("UPDATE budget_entries SET status='released' WHERE ledger_id=? AND attempt_id=?",
                           (self.id, key))
                self._audit(db, key, "probe", "system", key)
                raise RollbackProbe()
        except RollbackProbe:
            return {"ledger": self.reference, "timezone": self._timezone,
                    "policy_sha256": sha256(policy(self.config, limit).encode()).hexdigest()}

    def worker(self, task, config, *, provider=None, role="executor"):
        return PostgresBudget(self, task, config, provider, role)

    def record(self, task, entries, config):
        # capture.send owns the physical attempt. ModelSession can report the
        # same usage later during approval. The verified journal link binds it.
        if any(len(entry) < 5 or not entry[4] for entry in entries):
            _LOG.warning("Auxiliary model usage without attempt id requires reconciliation")

    def begin_activity(self, db, key, call, role, provider, scope, estimate):
        day = self._identity(db, write=True)
        cfg = self.config
        shadow = role == "memory" and (cfg.memory_background_mode == "shadow" or not cfg.memory_auto_publish_enabled)
        if shadow:
            _lock(db, self.id, "shadow", "memory")
            used = db.execute("""
                SELECT count(*) FILTER(WHERE billing_day=?) AS calls,
                       COALESCE(sum(COALESCE(tokens,reserved_tokens)) FILTER(WHERE billing_day=?),0) AS tokens,
                       count(*) FILTER(WHERE status='pending') AS running
                FROM budget_entries WHERE ledger_id=? AND shadow AND status<>'released'
                    AND (billing_day=? OR status='pending')""", (day, day, self.id, day)).fetchone()
            if (used["running"] >= cfg.memory_background_max_workers
                    or used["calls"] >= cfg.memory_shadow_daily_calls
                    or used["tokens"] + estimate > cfg.memory_shadow_daily_tokens):
                raise BudgetExceeded("memory_shadow_limit")
        db.execute("INSERT INTO budget_entries(ledger_id,attempt_id,call_id,kind,task_id,trace_id,provider,"
                   "role,billing_day,status,reserved_tokens,shadow,assignment_id) "
                   "VALUES(?,?,?,'activity',?,?,?,?,?,'pending',?,?,?)",
                   (self.id, key, call, scope.task, scope.trace, provider, role, day, estimate, shadow,
                    getattr(scope, "assignment", None)))

    def finish_attempt(self, db, key, inputs, outputs, reported_total=None):
        # Written with the journal result. If result logging fails, the pending
        # attempt survives for the recovery scan. Execution settlement is separate.
        total = reported_total if type(reported_total) is int and 0 <= reported_total < 2**53 else None
        if inputs is not None and outputs is not None:
            total = inputs + outputs
        # An auxiliary response can arrive after the recovery scan has marked
        # the attempt unknown. Never overwrite an operator's final resolution.
        db.execute("UPDATE budget_entries SET status=?,tokens=?,inputs=?,outputs=?,finished_at=clock_timestamp() "
                   "WHERE ledger_id=? AND attempt_id=? AND kind='activity' AND status IN ('pending','unknown')",
                   ("settled" if total is not None else "unknown", total,
                    inputs, outputs, self.id, key))
        db.execute("UPDATE budget_entries SET status='unknown' WHERE ledger_id=? AND attempt_id=? "
                   "AND kind='charge' AND status='pending'", (self.id, key))
        self._compare(db, key)

    def _audit(self, db, key, action, operator, evidence, inputs=None, outputs=None, amount=None):
        db.execute("INSERT INTO budget_audit(ledger_id,attempt_id,action,operator_id,evidence_ref,inputs,outputs,"
                   "confirmed_nano_usd) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                   (self.id, key, action, operator, evidence, inputs, outputs, amount))

    def _compare(self, db, key):
        row = db.execute("""
            UPDATE model_usage u SET reconciliation=CASE
                WHEN b.disputed THEN 'mismatch'
                WHEN b.status='released' THEN 'not_sent'
                WHEN b.status<>'settled' THEN 'unknown'
                WHEN u.input_tokens IS NULL OR b.inputs IS NULL THEN 'ledger_only'
                WHEN b.inputs=u.input_tokens AND b.outputs=u.output_tokens AND b.kind=u.ledger THEN 'matched'
                ELSE 'mismatch' END
            FROM budget_entries b WHERE b.ledger_id=? AND b.attempt_id=? AND u.attempt_id=b.attempt_id
                AND u.budget_ledger_id=b.ledger_id
            RETURNING u.reconciliation""", (self.id, key)).fetchone()
        return row["reconciliation"] if row else "unlinked"

    def discrepancies(self, *, limit=200, db=None):
        """Compare both sides without overwriting previous evidence or fabricating missing usage."""
        if db is None:
            with self.store.tx(write=False) as tx:
                self._identity(tx)
                return self.discrepancies(limit=limit, db=tx)
        rows = db.execute("""
            WITH comparison AS (
                SELECT coalesce(b.attempt_id,u.attempt_id) AS attempt_id,
                  CASE WHEN b.attempt_id IS NULL THEN 'missing_ledger'
                       WHEN u.attempt_id IS NULL THEN 'missing_journal'
                       WHEN b.disputed OR b.kind<>u.ledger OR b.call_id<>a.call_id THEN 'mismatch'
                       WHEN b.status='unknown' THEN 'unknown'
                       WHEN b.status='settled' AND (b.inputs IS NULL OR u.input_tokens IS NULL) THEN 'ledger_only'
                       WHEN b.status='settled' AND (b.inputs IS DISTINCT FROM u.input_tokens
                             OR b.outputs IS DISTINCT FROM u.output_tokens) THEN 'mismatch'
                       WHEN b.status='released' AND u.input_tokens IS NOT NULL THEN 'mismatch'
                  END AS issue
                FROM (SELECT * FROM budget_entries WHERE ledger_id=? AND trace_id IS NOT NULL) b
                FULL JOIN (SELECT * FROM model_usage WHERE budget_ledger_id=?) u USING(attempt_id)
                LEFT JOIN model_call_attempts a ON a.attempt_id=u.attempt_id)
            SELECT * FROM comparison WHERE issue IS NOT NULL ORDER BY (issue='unknown'),attempt_id LIMIT ?""",
            (self.id, self.id, min(max(limit, 1), 1000))).fetchall()
        return {r["attempt_id"]: r["issue"] for r in rows}

    def reconcile(self, *, grace=300, lease=None):
        """Bounded scan, no model calls, refunds or automatic releases."""
        with self.store.independent_tx() as db:
            if lease:
                lease.check_scope(self.store, consumer_leases.budget_key(self.id))
                lease.require(db)
            self._identity(db, write=True)
            rows = db.execute("""
                SELECT b.attempt_id FROM budget_entries b WHERE ledger_id=? AND status='pending'
                AND started_at <= clock_timestamp()-make_interval(secs=>?)
                ORDER BY started_at LIMIT 200 FOR UPDATE SKIP LOCKED""",
                (self.id, max(grace, 0))).fetchall()
            report = {}
            for row in rows:
                key = row["attempt_id"]
                db.execute("UPDATE budget_entries SET status='unknown' WHERE ledger_id=? AND attempt_id=?",
                           (self.id, key))
                report[key] = self._compare(db, key)
            # Only attempts created by this ledger belong to the live reconciliation window.
            outstanding = db.execute("""
                SELECT b.attempt_id FROM budget_entries b JOIN model_usage u USING(attempt_id)
                WHERE b.ledger_id=? AND b.ledger_id=u.budget_ledger_id
                AND u.reconciliation='pending' AND b.status <> 'pending'
                ORDER BY b.started_at LIMIT 200""", (self.id,)).fetchall()
            for row in outstanding:
                key = row["attempt_id"]
                report[key] = self._compare(db, key)
            changed = len(report)
            report.update(self.discrepancies(db=db))
            if lease:
                lease.complete(db, changed)
        if report:
            _LOG.warning("Budget reconciliation scanned %d incomplete attempts", len(report))
        return report

    def lookup(self, key, *, db=None):
        if db is None:
            with self.store.tx(write=False) as transaction:
                return self.lookup(key, db=transaction)
        return db.execute("SELECT * FROM budget_entries WHERE ledger_id=? AND attempt_id=?",
                          (self.id, key)).fetchone()

    def resolve(self, key, *, operator, evidence, usage=None, not_sent=False, confirmed_nano_usd=None):
        """Internal operator action. Evidence and actor are identifiers, never free-form text."""
        if (not all(isinstance(x, str) and re.fullmatch(r"[\w.-]{1,96}", x) for x in (operator, evidence))
                or type(not_sent) is not bool or not_sent == (usage is not None)):
            raise UserError("Require an operator, evidence reference and one resolution")
        inputs, outputs = split_usage(usage)
        if not not_sent and inputs is None:
            raise UserError("Require confirmed token counts")
        if confirmed_nano_usd is not None and (not_sent or type(confirmed_nano_usd) is not int
                                               or not 0 <= confirmed_nano_usd < 2**63):
            raise UserError("Invalid historical amount")
        return self._settle(key, inputs, outputs, operator=operator, evidence=evidence, release=not_sent,
                            confirmed_nano_usd=confirmed_nano_usd)

    def _settle(self, key, inputs, outputs, *, task=None, assignment=None, operator=None, evidence=None, release=False,
                confirmed_nano_usd=None):
        conflict = False
        with self.store.independent_tx() as db:
            self._identity(db, write=True)
            old = self.lookup(key, db=db)
            if not old or (task is not None and (old["task_id"] != task or old["kind"] != "charge"
                                                or old["assignment_id"] != assignment)):
                raise BudgetExceeded("reservation_mismatch")
            if old["kind"] == "charge":
                _quota(db, self.id, old["billing_day"], old["task_id"])
            elif old["shadow"]:
                _lock(db, self.id, "shadow", "memory")
            row = db.execute("SELECT * FROM budget_entries WHERE ledger_id=? AND attempt_id=? FOR UPDATE",
                             (self.id, key)).fetchone()
            state = "released" if release else "settled"
            historical = row["kind"] == "charge" and row["started_at"] is None
            if confirmed_nano_usd is not None and not historical:
                raise UserError("Only imported charges accept historical amounts")
            if historical and not release and confirmed_nano_usd is None:
                raise UserError("Require documented historical cost in nano-USD")
            if row["status"] in ("settled", "released"):
                conflict = (row["status"], row["inputs"], row["outputs"]) != (state, inputs, outputs)
                if historical and not release:
                    conflict |= row["nano_usd"] != confirmed_nano_usd
                if conflict:
                    self._audit(db, key, "conflict", operator or "system",
                               evidence or f"{inputs}.{outputs}", inputs, outputs, confirmed_nano_usd)
                    db.execute("UPDATE budget_entries SET disputed=TRUE WHERE ledger_id=? AND attempt_id=?",
                               (self.id, key))
                    self._compare(db, key)
                elif not (operator and row["disputed"]):
                    return row
            if not conflict:
                if operator:
                    self._audit(db, key, "release" if release else "confirm", operator, evidence, inputs, outputs,
                                confirmed_nano_usd)
                amount = confirmed_nano_usd
                if not release and row["kind"] == "charge" and not historical:
                    amount = nano_price(row["input_price"], row["output_price"], inputs, outputs)
                if row["status"] in ("pending", "unknown"):
                    db.execute("UPDATE budget_entries SET status=?,inputs=?,outputs=?,tokens=?,nano_usd=?,"
                               "finished_at=clock_timestamp() WHERE ledger_id=? AND attempt_id=? "
                               "AND status IN ('pending','unknown')",
                               (state, inputs, outputs, None if release else inputs + outputs, amount, self.id, key))
                if operator:
                    db.execute("UPDATE budget_entries SET disputed=FALSE WHERE ledger_id=? AND attempt_id=?",
                               (self.id, key))
                # Persist the minimum completion fact even if subsequent body storage fails.
                db.execute("UPDATE model_call_attempts SET status=?,finished_at=? "
                           "WHERE attempt_id=? AND status IN ('started','unknown') AND EXISTS "
                           "(SELECT 1 FROM model_usage WHERE attempt_id=? AND budget_ledger_id=?)",
                           ("blocked" if release else "succeeded", now(), key, key, self.id))
                db.execute("UPDATE model_usage SET input_tokens=?,output_tokens=? "
                           "WHERE attempt_id=? AND budget_ledger_id=? AND input_tokens IS NULL",
                           (inputs, outputs, key, self.id))
                self._compare(db, key)
                return self.lookup(key, db=db)
        # Raise only after committing the conflict evidence.
        _LOG.warning("Conflicting budget settlement requires operator review")
        raise BudgetExceeded("settlement_conflict")

    def metrics(self):
        with self.store.tx(write=False) as db:
            self._identity(db)
            row = db.execute("""
                SELECT count(*) FILTER(WHERE status='pending') AS pending,
                    count(*) FILTER(WHERE status='unknown') AS unknown,
                    count(*) FILTER(WHERE disputed) AS disputed,
                    sum(tokens) FILTER(WHERE kind='charge') AS execution_tokens,
                    sum(tokens) FILTER(WHERE kind='activity') AS auxiliary_tokens,
                    sum(nano_usd) AS settled_nano_usd,
                    sum(reserved_nano_usd) FILTER(WHERE status IN ('unknown','pending')) AS held_nano_usd
                FROM budget_entries WHERE ledger_id=?""", (self.id,)).fetchone()
        return {"backend": "postgresql", **{k: int(v or 0) for k, v in row.items()}}

    def usage(self, tasks):
        if not tasks:
            return {}
        with self.store.tx(write=False) as db:
            self._identity(db)
            rows = db.execute("""
                SELECT task_id,kind,provider,role,sum(tokens) AS total,
                       CASE WHEN count(inputs)=count(tokens) THEN sum(inputs) END AS inputs,
                       CASE WHEN count(outputs)=count(tokens) THEN sum(outputs) END AS outputs,
                       count(*) FILTER(WHERE status<>'settled') AS pending,
                       count(*) FILTER(WHERE disputed) AS disputed,
                       sum(nano_usd) AS charged,
                       sum(reserved_nano_usd) FILTER(WHERE status<>'settled') AS held
                FROM budget_entries WHERE ledger_id=? AND task_id=ANY(?) AND status<>'released'
                GROUP BY task_id,kind,provider,role ORDER BY task_id,kind,provider,role""",
                (self.id, list(tasks))).fetchall()
            # Member events identify a shared request, not an allocation of its cost.
            batches = db.execute("""
                SELECT e.task_id,count(DISTINCT b.attempt_id) AS n FROM interaction_events e
                JOIN event_relations r ON r.origin_id=e.interaction_id AND r.relation='member'
                JOIN model_calls c ON c.interaction_id=r.target_id
                JOIN budget_entries b ON b.call_id=c.call_id AND b.ledger_id=?
                WHERE e.task_id=ANY(?) AND e.kind='batch.input' GROUP BY e.task_id""",
                (self.id, list(tasks))).fetchall()
        usage = summarize_usage(
            (r["task_id"], *[int(r[k]) if r[k] is not None else None for k in ("total","pending","inputs","outputs")],
             r["provider"] or "unknown", r["role"] or "unknown") for r in rows)
        indexes = {}
        for r in rows:
            task = r["task_id"]
            item = usage[task]
            index = indexes.get(task, 0)
            detail = item["breakdown"][index]
            indexes[task] = index + 1
            detail["kind"] = r["kind"]
            if (detail["prompt_tokens"] or 0) + (detail["completion_tokens"] or 0) != detail["total_tokens"]:
                detail["prompt_tokens"] = detail["completion_tokens"] = None
            field = "execution_tokens" if r["kind"] == "charge" else "auxiliary_tokens"
            if r["total"] is not None:
                item[field] = item.get(field, 0) + int(r["total"])
            for key, value in (("settled_nano_usd", r["charged"]),
                               ("held_nano_usd", r["held"]), ("disputed_requests", r["disputed"])):
                item[key] = item.get(key, 0) + int(value or 0)
        for row in batches:
            usage.setdefault(row["task_id"], {"total_tokens": None})["unallocated_requests"] = row["n"]
        return usage


class PostgresBudget(WorkerBudget):
    """Task-scoped facade. Each external send gets a fresh reservation."""
    postgres = True

    def __init__(self, ledger, task, config, provider, role):
        if not task:
            raise BudgetExceeded("missing_task")
        self.ledger = ledger
        self.task_id = task
        self.execution = execution_lease.current()
        self.assignment = self.execution.assignment if self.execution else None
        self.config = config
        self.provider = provider
        self.role = role

    def snapshot(self):
        with self.ledger.store.tx(write=False) as db:
            day = self.ledger._identity(db)
            totals = _totals(db, self.ledger.id, day, self.task_id)
        return dict(task_tokens=totals["tokens"], task_estimated_usd=totals["cost"] / 1e9,
                    daily_estimated_usd=totals["daily"] / 1e9, unconfirmed_requests=totals["pending"])

    def reserve(self, request_bytes, max_output, *, attempt_id=None, call_id=None):
        if current_attempt() and not attempt_id:
            # Injected model clients can use the old reserve/settle API. The
            # envelope was already funded before entering the client.
            validate_estimate(request_bytes, max_output)
            row = self.ledger.lookup(current_attempt())
            if (not row or row["task_id"] != self.task_id or row["kind"] != "charge"
                    or row["assignment_id"] != self.assignment
                    or row["status"] != "pending" or row["provider"] != self.provider or row["role"] != self.role
                    or row["reserved_output"] < max_output
                    or row["reserved_tokens"] - row["reserved_output"] < request_bytes + self.INPUT_MARGIN):
                raise BudgetExceeded("attempt_conflict")
            return current_attempt()
        key = attempt_id or uuid.uuid4().hex
        with self.ledger.store.independent_tx() as db:
            return self.reserve_in(db, request_bytes, max_output, key, call_id or key)

    def reserve_in(self, db, request_bytes, max_output, key, call, trace=None):
        validate_estimate(request_bytes, max_output)
        ledger = self.ledger
        if self.execution is not execution_lease.current():
            raise BudgetExceeded("execution_owner_mismatch")
        if ledger.config.cross_node_enabled and (not self.execution or not self.assignment
                                                 or self.assignment != self.execution.assignment):
            raise BudgetExceeded("missing_execution_owner")
        if self.execution:
            if self.execution.task != self.task_id or self.execution.store is not ledger.store:
                raise BudgetExceeded("execution_owner_mismatch")
            execution_lease.require(db)
        elif db.execute("SELECT 1 FROM assignments WHERE ticket_id=? AND lease_until_ms IS NOT NULL LIMIT 1",
                        (self.task_id,)).fetchone():
            raise BudgetExceeded("missing_execution_owner")
        if policy(self.config, self.config.executor_task_tokens) != policy(ledger.config, ledger.limit()):
            raise BudgetExceeded("budget_policy_mismatch")
        day = ledger._identity(db, write=True, limit=self.config.executor_task_tokens)
        _quota(db, ledger.id, day, self.task_id)
        # Waiting for a shared day quota can outlast this worker's lease.
        execution_lease.require(db)
        required = request_bytes + self.INPUT_MARGIN + max_output
        previous = ledger.lookup(key, db=db)
        if previous:
            if (previous["kind"], previous["task_id"], previous["assignment_id"], previous["call_id"], previous["provider"], previous["role"],
                    previous["reserved_tokens"], previous["reserved_output"]) != (
                    "charge", self.task_id, self.assignment, call, self.provider, self.role, required, max_output):
                raise BudgetExceeded("attempt_conflict")
            return key  # Database replay only. Transport always creates a new key.
        if db.execute("SELECT 1 FROM budget_entries WHERE ledger_id=? AND call_id=? "
                      "AND kind='charge' AND status<>'released'", (ledger.id, call)).fetchone():
            raise BudgetExceeded("execution_already_reserved")
        totals = _totals(db, ledger.id, day, self.task_id)
        if totals["unresolved"] or (ledger.config.cross_node_enabled and totals["pending"]):
            raise BudgetExceeded("budget_reconciliation_required")
        charge = self._price(request_bytes + self.INPUT_MARGIN, max_output)
        self._check_limits(request_bytes, max_output, charge, totals["tokens"], totals["cost"], totals["daily"])
        unpriced = self.provider == "codex" or (self.provider or "").startswith("custom-")
        db.execute("""
            INSERT INTO budget_entries(ledger_id,attempt_id,call_id,kind,task_id,trace_id,provider,role,billing_day,
                status,reserved_tokens,reserved_output,reserved_nano_usd,input_price,output_price,assignment_id)
            VALUES(?,?,?,'charge',?,?,?,?,?,'pending',?,?,?,?,?,?)""",
            (ledger.id, key, call, self.task_id, trace, self.provider, self.role, day, required, max_output, charge,
             0 if unpriced else Decimal(str(self.config.executor_input_usd_per_million)),
             0 if unpriced else Decimal(str(self.config.executor_output_usd_per_million)), self.assignment))
        return key

    def settle(self, reservation, usage):
        if current_attempt() and current_attempt() != reservation:
            raise BudgetExceeded("reservation_mismatch")
        inputs, outputs = split_usage(usage)
        if inputs is None:
            with self.ledger.store.independent_tx() as db:
                self.ledger._identity(db, write=True)
                db.execute("UPDATE budget_entries SET status='unknown' WHERE ledger_id=? AND task_id=? "
                           "AND attempt_id=? AND kind='charge' AND status='pending' "
                           "AND assignment_id IS NOT DISTINCT FROM ?",
                           (self.ledger.id, self.task_id, reservation, self.assignment))
            return None
        return self.ledger._settle(reservation, inputs, outputs, task=self.task_id, assignment=self.assignment)
