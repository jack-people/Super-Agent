"""Lease-fenced journal extraction. Keep every model call outside the claim and publication transactions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from time import monotonic
import uuid

from ..application.context_builder import redact_sensitive_text
from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure import capture, journal, memory_feed as feed
from ..infrastructure import consumer_leases as leases
from ..infrastructure.traffic import memory_mode, count_event
from .memory_worker import MemoryDecisionError
from .worker_budget import BudgetExceeded

MAX_BYTES = 12 * 1024
MAX_RETRIES = 3
_PREFERENCE = re.compile(r"^(?:请)?(?:以后|今后|从现在开始|长期偏好|更正偏好|我喜欢|我偏好|"
                         r"always\b|from now on\b|i prefer\b)", re.I)
_FACT = re.compile(r"已(?:经|完成|通过|部署|发布|切换|迁移)|通过验收|测试通过|验收通过|忘记|撤销|不再记住|"
                   r"\b(forgot|forget|revoke|passed|completed|verified|deployed|migrated)\b", re.I)


def _candidate(raw, event):
    if not isinstance(raw, dict) or set(raw) - {
        "source_event_seq", "evidence_refs", "scope", "kind", "memory_key", "action", "title", "content"
    }:
        raise MemoryDecisionError("invalid journal decision fields")
    if raw.get("evidence_refs") != [event["evidence_ref"]] or raw.get("action", "upsert") != "upsert":
        raise MemoryDecisionError("unproven or destructive journal decision")
    scope, kind = raw.get("scope", "resident"), raw.get("kind", "convention")
    if scope not in ("resident", "preference", "project", "task") or kind not in ("convention", "decision", "lesson"):
        raise MemoryDecisionError("invalid journal decision scope or kind")
    result = {"scope": scope, "kind": kind}
    for name, limit in (("title", 200), ("content", 4000), ("memory_key", 200)):
        field = raw.get(name)
        if not isinstance(field, str) or not field.strip() or len(field) > limit or "\x00" in field:
            raise MemoryDecisionError("invalid journal proposal")
        field = field.strip()
        if redact_sensitive_text(field, max_chars=limit) != field or journal._encode(field)[3] != "clean":
            raise MemoryDecisionError("unsafe journal proposal")
        result[name] = field
    return result


def _automatic(event, proposal):
    # Only an explicit, verbatim preference can be published without a reviewer.
    text = event["text"]
    return (event["type"] == "router.input" and proposal["kind"] == "convention"
            and _PREFERENCE.search(text) and not _FACT.search(text)
            and proposal["content"] == text and proposal["title"] in text)


def _decisions(raw, events):
    if not isinstance(raw, list) or len(raw) > len(events):
        raise MemoryDecisionError("invalid journal batch")
    result = {}
    for item in raw:
        seq = item.get("source_event_seq") if isinstance(item, dict) else None
        if type(seq) is not int or seq not in events or seq in result:
            raise MemoryDecisionError("missing, repeated or foreign source")
        result[seq] = _candidate(item, events[seq])
    return result


def _mark(db, batch, state, reason, *, wait=0, elapsed=None, lease=None):
    stamp = leases.clock(db)
    deadline = leases.shift(stamp, wait)
    db.execute("UPDATE memory_log_batches SET state=?,reason=?,lease_until=?,elapsed_ms=?,updated_at=? "
               "WHERE batch_id=?", (state, reason, deadline, elapsed, now(), batch))
    db.execute("UPDATE memory_log_items SET outcome=?,reason=? WHERE batch_id=? AND outcome='claimed'",
               (state, reason, batch))
    if lease:
        if not db.execute("UPDATE consumer_results SET outcome=?,updated_at=? WHERE " + leases.KEY +
                          " AND object_key=? AND lease_generation=? AND outcome='running'",
                          (state, stamp, *lease.key, batch, lease.generation)).rowcount:
            raise leases.LeaseLost()
        completed = db.execute("SELECT COUNT(*) AS n FROM memory_log_items WHERE batch_id=? AND outcome='done'",
                               (batch,)).fetchone()["n"]
        remaining = db.execute("SELECT 1 FROM consumer_results WHERE " + leases.KEY +
                               " AND lease_generation=? AND outcome='running' LIMIT 1",
                               (*lease.key, lease.generation)).fetchone()
        lease.complete(db, completed, keep=bool(remaining))


def recover(db, repo):
    # A crash before the send marker is retryable. Once a send was possible,
    # absence of a response is not evidence that the provider did not bill us.
    stamp = leases.clock(db)
    rows = db.execute(
        "SELECT b.* FROM memory_log_batches b LEFT JOIN consumer_results r ON r.consumer='memory' "
        "AND r.mode=b.mode AND r.policy_version=b.policy AND r.partition_key=b.partition_key "
        "AND r.object_key=b.batch_id LEFT JOIN consumer_offsets o ON o.consumer=r.consumer AND o.mode=r.mode "
        "AND o.policy_version=r.policy_version AND o.partition_key=r.partition_key "
        "WHERE b.repository=? AND b.state IN ('claimed','calling') AND (b.lease_until<=? OR "
        "(r.object_key IS NOT NULL AND (o.lease_owner IS NULL OR o.lease_owner<>r.result_ref "
        "OR o.lease_generation<>r.lease_generation OR o.lease_until<=?))) "
        "ORDER BY b.lease_until LIMIT 100", (repo, stamp, stamp)).fetchall()
    for row in rows:
        if row["state"] == "claimed":
            _mark(db, row["batch_id"], "retry", "claim_expired")
        else:
            _mark(db, row["batch_id"], "review", "send_unknown")
        db.execute("UPDATE consumer_results SET outcome='expired',updated_at=? WHERE consumer='memory' "
                   "AND mode=? AND policy_version=? AND partition_key=? AND object_key=? AND outcome='running'",
                   (stamp, row["mode"], row["policy"], row["partition_key"], row["batch_id"]))
        db.execute("UPDATE consumer_offsets SET lease_owner=NULL,lease_until=NULL,updated_at=? "
                   "WHERE consumer='memory' AND mode=? AND policy_version=? AND partition_key=? "
                   "AND NOT EXISTS (SELECT 1 FROM consumer_results r WHERE r.consumer='memory' "
                   "AND r.mode=consumer_offsets.mode AND r.policy_version=consumer_offsets.policy_version "
                   "AND r.partition_key=consumer_offsets.partition_key "
                   "AND r.lease_generation=consumer_offsets.lease_generation AND r.outcome='running')",
                   (stamp, row["mode"], row["policy"], row["partition_key"]))
    return len(rows)


class JournalMemoryWorker:
    source = "journal"

    def __init__(self, memory_service, *, decide, limit, lease_seconds, dry_run, publish_limit, publish_scopes,
                 policy=feed.POLICY):
        self.memory = memory_service
        self.store, self.cfg = memory_service.store, memory_service.config
        self.decide, self.limit = decide, max(1, min(limit, 50))
        self.lease = lease_seconds
        self.owner = leases.instance(self.store)
        self.dry_run = dry_run or not self.cfg.memory_auto_publish_enabled or self.cfg.memory_background_mode != "active"
        self.mode = "shadow" if self.dry_run else "publish"
        self.policy = policy if self.dry_run else feed.POLICY
        self.publish_limit, self.scopes = publish_limit, set(publish_scopes)
        self.repo = self.cfg.repository
        self.lock = " FOR UPDATE" if self.store.backend == "postgresql" else ""
        self.traffic = getattr(self.store, "traffic", None)
        self._initial = "journal"
        with self.store.tx() as db:
            if db.execute("SELECT 1 FROM ctx_memory_progress p JOIN tasks t ON t.id=p.task_id "
                          "WHERE t.repository=? AND (p.cursor>0 OR p.lease_owner<>'') LIMIT 1", (self.repo,)).fetchone():
                self._initial = "context"
            feed.authority(db, self.repo, initial=self._initial)

    def _active(self, authority):
        return (self.cfg.memory_enabled and authority["publisher"] != "paused" and
                (self.dry_run or authority["publisher"] == "journal"))

    def _query(self, db, partition=None):
        where = ("FROM memory_log_sources s JOIN interaction_events e ON e.interaction_id=s.interaction_id "
                 "LEFT JOIN memory_log_items i ON i.root_id=s.root_id AND i.mode=? AND i.policy=? "
                 "LEFT JOIN memory_log_batches b ON b.batch_id=i.batch_id WHERE e.repository=? "
                 "AND (i.root_id IS NULL OR (i.outcome='retry' AND b.lease_until<=?)) ")
        stamp = leases.clock(db)
        where += ("AND NOT EXISTS (SELECT 1 FROM consumer_offsets o WHERE o.consumer='memory' AND o.mode=? "
                  "AND o.policy_version=? AND o.partition_key=s.partition_key AND o.lease_owner<>? "
                  "AND o.lease_until>?) ")
        params = [self.mode, self.policy, self.repo, stamp, self.mode, self.policy, self.owner, stamp]
        if self.cfg.memory_background_project_id:
            where += "AND e.project_id=? "
            params.append(self.cfg.memory_background_project_id)
        if partition is not None:
            where += "AND s.partition_key=? "
            params.append(partition)
        return where, params

    def _sync(self):
        with self.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT i.root_id,m.project_id,m.owner_id FROM memory_log_items i "
                "JOIN memory_entries m ON m.id=i.entry_id WHERE i.markdown_pending=1 AND m.repository=? "
                "AND (?='' OR m.project_id=?) LIMIT 10",
                (self.repo, self.cfg.memory_background_project_id, self.cfg.memory_background_project_id)).fetchall()
        for row in rows:
            project, owner = row["project_id"], row["owner_id"]
            key = ("memory_markdown", "publish", self.policy, feed.digest([self.repo, project, owner]))
            with self.store.tx() as db:
                auth = feed.authority(db, self.repo, self.lock)
                if not self._active(auth):
                    return
                lease = leases.acquire(db, key, self.owner, self.lease)
                if not lease:
                    continue

            def publish(tmp, target, content):
                with self.store.tx() as db:
                    current = feed.authority(db, self.repo, self.lock)
                    if not self._active(current) or auth["generation"] != current["generation"]:
                        raise leases.LeaseLost()
                    lease.require(db)
                    if content != self.memory._render_project_memory(project, owner, self.repo):
                        raise leases.LeaseLost()
                    if not db.execute("UPDATE memory_log_items SET markdown_pending=0 WHERE root_id=? "
                                      "AND mode='publish' AND markdown_pending=1", (row["root_id"],)).rowcount:
                        raise leases.LeaseLost()
                    lease.require(db)
                    tmp.replace(target)
                    lease.complete(db)

            try:
                self.memory.sync_markdown_file(project, owner, self.repo, publish=publish)
            except OSError:
                count_event(self.store, "memory_markdown_failures")
                with self.store.tx() as db:
                    lease.complete(db, 0)

    def discover(self, limit):
        if not self.dry_run:
            self._sync()
        with self.store.tx() as db:
            authority = feed.authority(db, self.repo, self.lock)
            recover(db, self.repo)
            if not self._active(authority) or self.traffic and not self.traffic.model_allowed("memory"):
                return []
            where, args = self._query(db)
            rows = db.execute("SELECT s.partition_key,min(s.recorded_at) AS first_at " + where +
                              "GROUP BY s.partition_key ORDER BY first_at,s.partition_key LIMIT ?",
                              (*args, limit)).fetchall()
            return [r["partition_key"] for r in rows]

    def _claim(self, partition):
        with self.store.tx() as db:
            auth = feed.authority(db, self.repo, self.lock)
            if not self._active(auth):
                return None
            where, args = self._query(db, partition)
            found = db.execute("SELECT s.root_id,i.batch_id " + where + "ORDER BY s.recorded_at,s.root_id LIMIT ?",
                               (*args, self.limit)).fetchall()
            if not found:
                return None
            # Isolate an uncertain legacy call so it cannot strand or close unrelated evidence.
            for index, row in enumerate(found):
                if feed.legacy_uncertain(db, row["root_id"]):
                    found = found[:max(index, 1)]
                    break
            batch = uuid.uuid4().hex
            roots = [r["root_id"] for r in found]
            key = ("memory", self.mode, self.policy, partition)
            lease = leases.acquire(db, key, self.owner, self.lease, share=True)
            if lease is None:
                return None
            when = leases.clock(db)
            db.execute("INSERT INTO consumer_results(consumer,mode,policy_version,partition_key,object_key,"
                       "lease_generation,outcome,result_ref,updated_at) VALUES(?,?,?,?,?,?,'running',?,?)",
                       (*key, batch, lease.generation, self.owner, when))
            db.execute("INSERT INTO memory_log_batches(batch_id,repository,generation,mode,policy,partition_key,"
                       "roots_json,state,lease_until,created_at,updated_at,reserved_tokens) "
                       "VALUES(?,?,?,?,?,?,?,'claimed',?,?,?,0)",
                       (batch, self.repo, auth["generation"], self.mode, self.policy, partition, json.dumps(roots),
                        leases.shift(when, self.lease), when, when))
            for root in roots:
                if not db.execute(
                    "INSERT INTO memory_log_items(root_id,mode,policy,batch_id,attempts,outcome) "
                    "VALUES(?,?,?,?,1,'claimed') ON CONFLICT(root_id,mode,policy) DO UPDATE SET "
                    "batch_id=excluded.batch_id,attempts=memory_log_items.attempts+1,outcome='claimed',reason=NULL "
                    "WHERE memory_log_items.outcome='retry'", (root, self.mode, self.policy, batch)).rowcount:
                    raise UserError("memory claim changed")
            for old in {r["batch_id"] for r in found if r["batch_id"]}:
                if not db.execute("SELECT 1 FROM memory_log_items WHERE batch_id=? AND outcome='retry' LIMIT 1",
                                  (old,)).fetchone():
                    db.execute("UPDATE memory_log_batches SET state='retried',updated_at=? WHERE batch_id=? "
                               "AND state='retry'", (when, old))
                    db.execute("UPDATE consumer_results SET outcome='retried',updated_at=? WHERE " + leases.KEY +
                               " AND object_key=? AND outcome IN ('retry','expired')", (when, *key, old))
            return batch

    def _current(self, db, batch, state):
        auth = feed.authority(db, self.repo, self.lock)
        row = db.execute("SELECT * FROM memory_log_batches WHERE batch_id=?" + self.lock, (batch,)).fetchone()
        if (not row or row["state"] != state or row["generation"] != auth["generation"]
                or row["mode"] != self.mode or row["policy"] != self.policy or row["repository"] != self.repo
                or not self._active(auth)):
            raise UserError("journal memory lease lost")
        return row, feed.batch_lease(db, row, self.store)

    def _renew(self, batch):
        with self.store.tx() as db:
            _, lease = self._current(db, batch, "calling")
            until = lease.renew(db, self.lease)
            stamp = leases.clock(db)
            if not db.execute("UPDATE memory_log_batches SET lease_until=?,updated_at=? WHERE batch_id=? "
                              "AND state='calling' AND lease_until>?", (until, stamp, batch, stamp)).rowcount:
                raise leases.LeaseLost()

    def _reserve(self, db, size):
        # PostgreSQL accounting also enforces these ceilings at the physical send boundary.
        if not self.dry_run:
            return True
        day = now()[:10]
        used = db.execute(
            "SELECT count(*) AS n,COALESCE(sum(reserved_tokens),0) AS tokens FROM memory_log_batches "
            "WHERE repository=? AND mode='shadow' AND created_at>=? AND reserved_tokens>0",
            (self.repo, day)).fetchone()
        return (used["n"] < self.cfg.memory_shadow_daily_calls
                and used["tokens"] + size <= self.cfg.memory_shadow_daily_tokens)

    def _prepare(self, batch):
        with self.store.tx() as db:
            current, lease = self._current(db, batch, "claimed")
            events, origins = {}, {}
            total = 0
            for seq, root in enumerate(json.loads(current["roots_json"]), 1):
                row = db.execute(feed.SOURCE + "WHERE s.root_id=?", (root,)).fetchone()
                item, reason = feed.evidence(db, row, self.cfg)
                if not reason and feed.suppressed(db, root):
                    reason = "suppressed"
                if not reason and not self.dry_run and feed.already_consumed(db, root):
                    reason = "previously_consumed"
                if not reason and feed.legacy_uncertain(db, root):
                    _mark(db, batch, "review", "legacy_call_unresolved", lease=lease)
                    return None
                if not reason:
                    item["seq"] = seq
                    size = len(json.dumps(item, ensure_ascii=False).encode())
                    if size > MAX_BYTES:
                        reason = "input_limit"
                if reason:
                    db.execute("UPDATE memory_log_items SET outcome='done',reason=? WHERE batch_id=? AND root_id=?",
                               (reason, batch, root))
                    continue
                if total + size > MAX_BYTES:
                    # No attempt has been made for the unconsumed tail.
                    db.execute("UPDATE memory_log_items SET outcome='retry',reason='batch_limit',"
                               "attempts=attempts-1 WHERE batch_id=? AND root_id=?", (batch, root))
                    continue
                events[seq], origins[seq] = item, dict(row)
                total += size
            if not events:
                _mark(db, batch, "done", "filtered", lease=lease)
                return None
            estimate = total + 2048
            if not self._reserve(db, estimate):
                clock = datetime.now(timezone.utc)
                midnight = (clock + timedelta(days=1)).replace(hour=0, minute=0, second=0)
                _mark(db, batch, "retry", "shadow_limit", wait=(midnight-clock).total_seconds(), lease=lease)
                db.execute("UPDATE memory_log_items SET attempts=attempts-1 WHERE batch_id=? "
                           "AND reason='shadow_limit'", (batch,))
                return None
            db.execute("UPDATE memory_log_batches SET state='calling',reserved_tokens=?,updated_at=? WHERE batch_id=?",
                       (estimate, now(), batch))
            return events, origins

    def _finish(self, batch, events, origins, candidates, elapsed):
        with self.store.tx() as db:
            self._current(db, batch, "calling")
            published = 0
            outcomes = []
            for seq, origin in origins.items():
                root = origin["root_id"]
                live = db.execute(feed.SOURCE + "WHERE s.root_id=?", (root,)).fetchone()
                item, reason = feed.evidence(db, live, self.cfg, self.lock)
                if not reason and feed.suppressed(db, root):
                    reason = "suppressed"
                if not reason and ({**item, "seq": seq} != events[seq] or dict(live) != origin):
                    reason = "source_changed"
                proposal = candidates.get(seq)
                entry = fingerprint = key_digest = None
                if not reason and proposal:
                    fingerprint = feed.digest(proposal)
                    key_digest = feed.digest([proposal["scope"], proposal["memory_key"]])
                    if self.dry_run:
                        reason = "candidate"
                    else:
                        auto = (proposal["scope"] in self.scopes and published < self.publish_limit
                                and _automatic(item, proposal))
                        reason, entry = feed.publish(db, live, proposal, auto)
                        published += reason == "published"
                reason = reason or "no_candidate"
                db.execute("UPDATE memory_log_items SET outcome='done',reason=?,candidate_digest=?,key_digest=?,"
                           "entry_id=?,markdown_pending=? WHERE batch_id=? AND root_id=? AND outcome='claimed'",
                           (reason, fingerprint, key_digest, entry, int(reason == "published" and
                            proposal["scope"] == "project"), batch, root))
                outcomes.append(reason)
            _, lease = self._current(db, batch, "calling")
            _mark(db, batch, "done", "processed", elapsed=elapsed, lease=lease)
        if published:
            self.memory.invalidate_recall()
        for reason in outcomes:
            count_event(self.store, "memory_" + self.mode + "_" + reason)
        return outcomes

    def process_task(self, partition):
        if self.traffic and not self.traffic.model_allowed("memory"):
            return {"processed": 0}
        batch = self._claim(partition)
        if not batch:
            return {"processed": 0}
        prepared = self._prepare(batch)
        if not prepared:
            return {"processed": 0}
        events, origins = prepared
        first = next(iter(origins.values()))
        scope = journal.Scope(self.store, batch, "memory", self.repo, first["owner_id"], first["project_id"],
                              thread=first["thread_id"], task=first["task_id"])
        token = memory_mode.set(self.mode)
        started = monotonic()
        try:
            with leases.heartbeat(self.lease, lambda: self._renew(batch)), journal.bind(scope):
                scopes = ["project"] if first["project_id"] else ["resident", "preference"]
                if first["task_id"]:
                    scopes.append("task")
                raw = self.decide({"journal": True, "task_id": first["task_id"], "allowed_scopes": scopes,
                                   "events": list(events.values())})
            candidates = _decisions(raw, events)
        except Exception as exc:
            with self.store.tx() as db:
                _, lease = self._current(db, batch, "calling")
                tries = db.execute("SELECT max(attempts) AS n FROM memory_log_items WHERE batch_id=?",
                                   (batch,)).fetchone()["n"]
                safe = isinstance(exc, (capture.SendDeferred, BudgetExceeded)) and not feed.send_recorded(db, batch)
                reason = "not_sent" if safe else "invalid_decision" if isinstance(exc, MemoryDecisionError) else "send_unknown"
                state = "retry" if safe and tries < MAX_RETRIES else "review"
                _mark(db, batch, state, reason, lease=lease, wait=30 * 2 ** min(tries, 5),
                      elapsed=int((monotonic() - started) * 1000))
            count_event(self.store, "memory_" + self.mode + "_" + reason)
            return {"processed": 0, "outcome": reason}
        finally:
            memory_mode.reset(token)
        outcomes = self._finish(batch, events, origins, candidates, int((monotonic() - started) * 1000))
        if self.traffic:
            self.traffic.count("memory_" + self.mode + "_batches")
            self.traffic.count("memory_" + self.mode + "_evidence", len(events))
        if not self.dry_run:
            self._sync()
        return {"processed": 0 if self.dry_run else len(events), "outcomes": outcomes, "batch_id": batch}
