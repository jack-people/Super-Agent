"""Lossless legacy budget projection and per-task continuity proofs. No file discovery."""
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
import json
import sqlite3

from ..domain.errors import UserError

TABLES = {
    "charges": "id task day tokens nano_usd pending",
    "charge_usage": "id prompt_tokens completion_tokens",
    "charge_source": "id provider role",
    "model_activity": "task role provider inputs outputs",
}
FIELDS = ("attempt_id call_id kind task_id trace_id provider role billing_day status reserved_tokens "
          "reserved_output reserved_nano_usd input_price output_price tokens inputs outputs nano_usd "
          "shadow disputed started_at finished_at").split()


class MigrationError(UserError):
    """Only constant, non-sensitive messages may cross the command line boundary."""


def require(ok, reason):
    if not ok:
        raise MigrationError(reason)


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode()).hexdigest()


def row_digest(row):
    return digest([row[k] for k in FIELDS])


def _number(n):
    require(type(n) is int and 0 <= n < 2**63, "invalid integer or amount")
    return n


def _text(value):
    require(isinstance(value, str) and value.strip() and "\0" not in value, "invalid source field")
    return value


def _details(db, tables, name):
    if name not in tables:
        return {}
    result = {}
    for row in db.execute(f"SELECT * FROM {name}"):
        key = _number(row["id"])
        require(key not in result, "duplicate charge detail")
        result[key] = row
    return result


def read_source(db, reference_digest):
    db.row_factory = sqlite3.Row
    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity failure")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                       "AND name NOT LIKE 'sqlite_%'")}
    require("charges" in tables and tables <= TABLES.keys(), "unexpected ledger tables")
    for name in tables:
        actual = {r[1] for r in db.execute(f"PRAGMA table_xinfo({name})")}
        fields = set(TABLES[name].split())
        optional = {"attempt_id"} if name in ("charges", "model_activity") else set()
        require(fields <= actual <= fields | optional, "unknown ledger columns")
    usage = _details(db, tables, "charge_usage")
    sources = _details(db, tables, "charge_source")
    records = {}
    attempts = set()

    def append(kind, key, values, **fields):
        _number(key)
        require((kind, key) not in records, "duplicate source row")
        # rowid is stable within the frozen online backup, including identical activities.
        synthetic = "legacy-" + digest([reference_digest, kind, key])
        attempt = values.get("attempt_id")
        if attempt is None:
            attempt = synthetic
        require(_text(attempt) not in attempts, "duplicate physical attempt")
        attempts.add(attempt)
        row = dict.fromkeys(FIELDS)
        row.update(attempt_id=attempt, call_id=synthetic, kind=kind, task_id=_text(values["task"]),
                   shadow=False, disputed=False, **fields)
        records[kind, key] = row

    for r in db.execute("SELECT * FROM charges ORDER BY id"):
        key = r["id"]
        info, split = sources.pop(key, None), usage.pop(key, None)
        pending = _number(r["pending"])
        require(pending in (0, 1) and not (pending and split), "invalid reservation state")
        tokens, cost = _number(r["tokens"]), _number(r["nano_usd"])
        day = date.fromisoformat(_text(r["day"]))
        require(day.isoformat() == r["day"], "invalid billing date")
        fields = {"billing_day": day}
        if info:
            fields.update(provider=_text(info["provider"]), role=_text(info["role"]))
        if split:
            inputs, outputs = _number(split["prompt_tokens"]), _number(split["completion_tokens"])
            require(inputs + outputs == tokens, "inconsistent charge split")
            fields.update(inputs=inputs, outputs=outputs)
        if pending:
            fields.update(status="unknown", reserved_tokens=tokens, reserved_nano_usd=cost)
        else:
            fields.update(status="settled", tokens=tokens, nano_usd=cost)
        append("charge", key, dict(r), **fields)
    require(not usage and not sources, "orphaned charge detail")
    if "model_activity" in tables:
        for r in db.execute("SELECT rowid AS source_id,* FROM model_activity ORDER BY rowid"):
            inputs, outputs = r["inputs"], r["outputs"]
            require((inputs is None) == (outputs is None), "partial activity split")
            total = None if inputs is None else _number(_number(inputs) + _number(outputs))
            append("activity", r["source_id"], dict(r), provider=_text(r["provider"]), role=_text(r["role"]),
                   inputs=inputs, outputs=outputs, tokens=total, status="unknown" if total is None else "settled")
    return records


def histories(records):
    groups = defaultdict(list)
    for (kind, key), row in records.items():
        groups[row["task_id"]].append((kind, key, row_digest(row)))
    return {task: digest(sorted(rows)) for task, rows in groups.items()}


def totals(records):
    groups = defaultdict(Counter)
    for row in records.values():
        group = tuple(row[k] for k in ("task_id", "billing_day", "provider", "role", "kind"))
        counter = groups[group]
        counter[row["kind"]] += 1
        counter[row["kind"] + "_tokens"] += row["tokens"] or 0
        counter["unconfirmed"] += row["status"] == "unknown"
        for name in ("tokens", "inputs", "outputs", "nano_usd", "reserved_tokens", "reserved_nano_usd"):
            counter[name] += row[name] or 0
        for name in ("tokens", "inputs", "outputs", "provider", "role", "billing_day"):
            counter["unknown_" + name] += row[name] is None
    return groups


def original_digest(db, ledger_id, row, expected):
    """Allow only documented operator resolutions of historical unknowns after activation."""
    if row_digest(row) == expected:
        return expected
    original = dict(row, status="unknown", inputs=None, outputs=None, tokens=None,
                    nano_usd=None, finished_at=None)
    require(row_digest(original) == expected and row["status"] in ("settled", "released")
            and row["finished_at"] is not None and db.execute(
                "SELECT 1 FROM budget_audit WHERE ledger_id=? AND attempt_id=? AND action=? "
                "AND inputs IS NOT DISTINCT FROM ? AND outputs IS NOT DISTINCT FROM ? "
                "AND confirmed_nano_usd IS NOT DISTINCT FROM ?",
                (ledger_id, row["attempt_id"], "confirm" if row["status"] == "settled" else "release",
                 row["inputs"], row["outputs"], row["nano_usd"])).fetchone(), "historical row mismatch")
    return expected


def check_task(db, ledger, task):
    proof = db.execute("SELECT history_digest FROM budget_import_tasks WHERE ledger_id=? AND task_id=?",
                       (ledger, task)).fetchone()
    require(proof, "unverified checkpoint task")
    rows = db.execute("""
        SELECT b.*,m.kind AS source_kind,m.source_id,m.row_digest FROM budget_import_rows m
        JOIN budget_entries b USING(ledger_id,attempt_id)
        WHERE m.ledger_id=? AND m.task_id=?""", (ledger, task)).fetchall()
    evidence = [(r["source_kind"], r["source_id"], original_digest(db, ledger, r, r["row_digest"])) for r in rows]
    require(evidence and digest(sorted(evidence)) == proof["history_digest"], "checkpoint history mismatch")
