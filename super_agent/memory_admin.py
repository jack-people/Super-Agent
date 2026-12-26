"""Local memory administration. Reports never invoke models or return user content."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from .config import Config
from .domain.clock import now
from .domain.errors import UserError
from .infrastructure import consumer_leases as leases, memory_feed as feed
from .infrastructure.store_factory import create_store
from .runtime.journal_memory import recover


def _lock(store):
    return " FOR UPDATE" if store.backend == "postgresql" else ""


def inventory(db, repo):
    rows = db.execute(
        "SELECT id,revision,status,repository,scope,owner_id,subject_id,project_id,memory_key,title,content "
        "FROM memory_entries WHERE repository=? ORDER BY id", (repo,)).fetchall()
    entries = [{"entry_id": r["id"], "status": r["status"], "revision": r["revision"],
                "digest": feed.digest(dict(r))} for r in rows]
    partitions = db.execute(
        "SELECT s.partition_key,count(*) AS n,max(s.recorded_at) AS latest FROM memory_log_sources s "
        "JOIN interaction_events e ON s.interaction_id=e.interaction_id WHERE e.repository=? "
        "GROUP BY s.partition_key ORDER BY s.partition_key", (repo,)).fetchall()
    progress = db.execute(
        "SELECT p.task_id,p.cursor,p.lease_owner FROM ctx_memory_progress p JOIN tasks t ON t.id=p.task_id "
        "WHERE t.repository=? ORDER BY p.task_id", (repo,)).fetchall()
    candidates = db.execute("SELECT status,count(*) AS n FROM ctx_candidates c WHERE EXISTS "
                            "(SELECT 1 FROM tasks t WHERE t.id=c.task_id AND t.repository=?) GROUP BY status",
                            (repo,)).fetchall()
    sources = db.execute(
        "SELECT a.entry_id,a.interaction_id,a.source_version,a.revision,a.status,s.root_id "
        "FROM memory_evidence a JOIN memory_entries m ON m.id=a.entry_id "
        "LEFT JOIN memory_log_sources s ON s.root_id=a.interaction_id OR s.interaction_id=a.interaction_id "
        "WHERE m.repository=? ORDER BY a.entry_id,a.interaction_id", (repo,)).fetchall()
    batches = db.execute(
        "SELECT batch_id,state,mode,policy,partition_key FROM memory_log_batches WHERE repository=? "
        "AND state IN ('review','retry','calling','claimed') ORDER BY batch_id", (repo,)).fetchall()
    return {"entries": entries, "entries_digest": feed.digest(entries),
            "evidence": [dict(r) for r in sources], "outstanding": [dict(r) for r in batches],
            "context_progress": [{"task": feed.digest(r["task_id"]), "cursor": r["cursor"],
                                  "outstanding": bool(r["lease_owner"])} for r in progress],
            "context_candidates": {r["status"]: r["n"] for r in candidates},
            "partitions": [dict(p) for p in partitions], "policy": feed.POLICY}


def _context(db, root):
    return db.execute(
        "SELECT c.task_id,c.seq,c.status,j.owner_id,j.project_id,j.repository FROM event_relations r "
        "JOIN interaction_events j ON j.interaction_id=r.origin_id AND j.source='ctx_info' "
        "JOIN ctx_memory_events c ON c.info_id=j.source_key AND c.task_id=j.task_id "
        "WHERE r.target_id=? AND r.relation IN ('initial_prompt','followup') ORDER BY c.seq",
        (root,)).fetchall()


def _old_candidates(db, context):
    results = set()
    for row in context:
        trials = db.execute("SELECT details_json FROM ctx_memory_trial_results "
                            "WHERE task_id=? AND last_seq>=? AND outcome='candidate'",
                            (row["task_id"], row["seq"])).fetchall()
        for trial in trials:
            details = json.loads(trial["details_json"])
            if row["seq"] in details.get("candidate_seqs", []):
                results.add(details.get("candidate_digests", {}).get(str(row["seq"]), "unknown"))
    return results


def _legacy_decisions(db, root):
    rows = db.execute(
        "SELECT m.kind,m.scope,m.title,m.content,m.memory_key FROM memory_evidence a "
        "JOIN memory_entries m ON m.id=a.entry_id WHERE (a.interaction_id=? OR a.interaction_id IN "
        "(SELECT origin_id FROM event_relations WHERE target_id=? AND relation IN ('initial_prompt','followup'))) "
        "AND NOT EXISTS (SELECT 1 FROM memory_log_items i WHERE i.entry_id=a.entry_id)", (root, root)).fetchall()
    return {feed.digest(dict(row)) for row in rows}


def compare(store, cfg, *, since="", project=None, limit=200):
    """Match immutable origins only. Never join on text or the order in which tasks ran."""
    with store.tx(write=False) as db:
        auth = db.execute("SELECT publisher,generation FROM memory_publishers WHERE repository=?",
                          (cfg.repository,)).fetchone()
        result = {"authority": dict(auth) if auth else None, "policy": feed.POLICY}
        where = "WHERE e.repository=? AND e.recorded_at>=? "
        args = [cfg.repository, since]
        if project:
            where += "AND e.project_id=? "
            args.append(project)
        rows = db.execute(feed.SOURCE + where + "ORDER BY e.recorded_at DESC,e.interaction_id LIMIT ?",
                          (*args, limit + 1)).fetchall()
        result["truncated"] = len(rows) > limit
        summary = Counter()
        items = []
        for row in rows[:limit]:
            root = row["root_id"]
            old = _context(db, root)
            old_digest = _legacy_decisions(db, root) or _old_candidates(db, old)
            _, reason = feed.evidence(db, row, cfg)
            if not reason and feed.suppressed(db, root):
                reason = "suppressed"
            summary["filtered" if reason else "available"] += 1
            data = {"root_id": root, "interaction_id": row["interaction_id"], "filter": reason,
                    "context": [r["status"] for r in old]}
            attempts = db.execute(
                "SELECT i.mode,i.reason,i.outcome,i.candidate_digest,i.entry_id,i.attempts,i.batch_id "
                "FROM memory_log_items i WHERE i.root_id=? AND i.policy=?", (root, feed.POLICY)).fetchall()
            for a in attempts:
                data[a["mode"]] = dict(a)
            shadow = data.get("shadow", {}).get("candidate_digest")
            if any((r["owner_id"], r["project_id"], r["repository"]) !=
                   (row["owner_id"], row["project_id"], row["repository"]) for r in old):
                diff = "wrong_owner_or_project"
            elif reason:
                diff = "unavailable"
            elif "shadow" not in data or data["shadow"]["outcome"] != "done":
                diff = "pending"
            elif old and not old_digest and not any(r["status"] == "done" for r in old) and not db.execute(
                    "SELECT 1 FROM ctx_memory_trial_progress WHERE task_id=? AND cursor>=?",
                    (old[0]["task_id"], old[0]["seq"])).fetchone():
                diff = "context_pending"
            elif old_digest and not shadow:
                diff = "omitted"
            elif shadow and not old_digest:
                diff = "added"
            elif old_digest and "unknown" in old_digest:
                diff = "not_comparable"
            elif old_digest and shadow not in old_digest:
                diff = "conflict"
            else:
                diff = "matched" if old else "journal_only"
            data["difference"] = diff
            summary[diff] += 1
            items.append(data)
        result["items"] = items
        result["summary"] = dict(summary)
        result["availability"] = summary["available"] / len(items) if items else None
        gaps = db.execute(
            "SELECT e.interaction_id FROM interaction_events e LEFT JOIN memory_log_sources s "
            "ON e.interaction_id=s.interaction_id " + where +
            "AND e.kind='router.input' AND s.root_id IS NULL ORDER BY e.recorded_at DESC LIMIT ?",
            (*args, limit)).fetchall()
        result["unmapped_inputs"] = [r["interaction_id"] for r in gaps]
        legacy = db.execute(
            "SELECT e.interaction_id FROM interaction_events e JOIN ctx_memory_events c ON c.info_id=e.source_key "
            "AND c.task_id=e.task_id " + where + "AND e.source='ctx_info' AND NOT EXISTS "
            "(SELECT 1 FROM event_relations r JOIN memory_log_sources s ON s.root_id=r.target_id "
            "WHERE r.origin_id=e.interaction_id AND r.relation IN ('followup','initial_prompt')) "
            "ORDER BY e.recorded_at DESC LIMIT ?", (*args, limit)).fetchall()
        result["unmapped_context"] = [r["interaction_id"] for r in legacy]
        # Count physical attempts once, also after explicit reconciliation and retry.
        totals = {}
        for mode in ("shadow", "publish", "context"):
            is_journal = mode != "context"
            constraint = ("AND b.mode=? AND e.source='journal:memory'" if is_journal
                          else "AND c.legacy_role='memory' AND e.source<>'journal:memory'")
            stats = db.execute(
                "SELECT count(*) AS attempts,sum(u.input_tokens) AS inputs,sum(u.output_tokens) AS outputs,"
                "sum(a.elapsed_ms) AS elapsed_ms,count(CASE WHEN u.input_tokens IS NULL OR u.output_tokens "
                "IS NULL THEN 1 END) AS unknown_usage FROM interaction_events e JOIN model_calls c "
                "ON c.interaction_id=e.interaction_id JOIN model_call_attempts a ON a.call_id=c.call_id "
                "LEFT JOIN model_usage u ON u.attempt_id=a.attempt_id LEFT JOIN memory_log_batches b "
                "ON b.batch_id=e.trace_id " + where + constraint, (*args, mode) if is_journal else args).fetchone()
            totals[mode] = {k: int(value) if value is not None else None for k, value in dict(stats).items()}
        result["usage"] = totals
        result["review"] = [dict(r) for r in db.execute(
            "SELECT b.batch_id,b.mode,b.reason,b.updated_at FROM memory_log_batches b WHERE b.state='review' "
            "AND EXISTS (SELECT 1 FROM memory_log_items i JOIN memory_log_sources s ON i.root_id=s.root_id "
            "JOIN interaction_events e ON s.interaction_id=e.interaction_id " + where +
            "AND i.batch_id=b.batch_id) ORDER BY b.updated_at LIMIT ?", (*args, limit)).fetchall()]
        return result


def switch(store, repo, target, expected):
    if target not in ("context", "journal", "paused"):
        raise UserError("invalid memory publisher")
    with store.tx() as db:
        prior = feed.authority(db, repo, _lock(store), initial="context")
        if prior["generation"] != expected:
            raise UserError("memory publisher generation changed")
        if prior["publisher"] == target:
            return dict(prior)
        recover(db, repo)
        if db.execute("SELECT 1 FROM memory_log_batches WHERE repository=? AND state IN ('claimed','calling') "
                      "LIMIT 1", (repo,)).fetchone():
            raise UserError("drain in-flight journal batches first")
        if db.execute("SELECT 1 FROM ctx_memory_progress p JOIN tasks t ON t.id=p.task_id WHERE t.repository=? "
                      "AND p.lease_owner<>'' AND p.lease_until>? LIMIT 1", (repo, now())).fetchone():
            raise UserError("drain in-flight context batches first")
        if db.execute("SELECT 1 FROM ctx_memory_trial_progress p JOIN tasks t ON t.id=p.task_id "
                      "WHERE t.repository=? AND p.state IN ('claimed','calling') AND p.lease_until>? LIMIT 1",
                      (repo, now())).fetchone():
            raise UserError("drain in-flight context trials first")
        if target == "context" and db.execute(
                "SELECT 1 FROM memory_log_batches WHERE repository=? AND mode='publish' LIMIT 1", (repo,)).fetchone():
            raise UserError("journal production work exists; pause instead of replaying context")
        snapshot = inventory(db, repo)
        generation = expected + 1
        stamp = now()
        db.execute("INSERT INTO memory_transfers VALUES(?,?,?,?,?)",
                   (repo, generation, target, stamp, json.dumps(snapshot, sort_keys=True)))
        db.execute("UPDATE memory_publishers SET publisher=?,generation=?,updated_at=? WHERE repository=?",
                   (target, generation, stamp, repo))
        return {"publisher": target, "generation": generation, "entries_digest": snapshot["entries_digest"]}


def resolve(store, repo, batch, action):
    if action not in ("confirmed-not-sent", "close"):
        raise UserError("review requires explicit resolution")
    with store.tx() as db:
        feed.authority(db, repo, _lock(store))
        if action == "confirmed-not-sent" and feed.send_recorded(db, batch):
            raise UserError("physical send recorded; automatic replay prohibited")
        stamp = leases.clock(db)
        resolved = db.execute("UPDATE memory_log_batches SET state='resolved',resolution=?,updated_at=?,lease_until=? "
                              "WHERE repository=? AND batch_id=? AND state='review' "
                              "RETURNING mode,policy,partition_key", (action, stamp, stamp, repo, batch)).fetchone()
        if not resolved:
            raise UserError("batch not awaiting review")
        outcome = "retry" if action == "confirmed-not-sent" else "done"
        count = db.execute("UPDATE memory_log_items SET outcome=?,reason=? WHERE batch_id=? AND outcome='review'",
                           (outcome, action, batch)).rowcount
        key = ("memory", resolved["mode"], resolved["policy"], resolved["partition_key"])
        # A manual close consumes the reviewed roots once. It must never release
        # or renew a new owner's lease. Pre-upgrade batches may lack receipts.
        receipt = db.execute("UPDATE consumer_results SET outcome=?,updated_at=? WHERE " + leases.KEY +
                             " AND object_key=? AND outcome IN ('review','expired')", (outcome, stamp, *key, batch))
        if receipt.rowcount and outcome == "done":
            db.execute("UPDATE consumer_offsets SET cursor=cursor+?,updated_at=? WHERE " + leases.KEY,
                       (count, stamp, *key))
        return {"batch_id": batch, "outcome": outcome}


def map_history(store, repo, since, limit):
    """Explicit bounded registration of legacy web inputs. Never allocate retroactive versions."""
    with store.tx() as db:
        feed.authority(db, repo, _lock(store), initial="context")
        rows = db.execute(
            "SELECT e.interaction_id FROM interaction_events e JOIN message_inbox m ON m.receipt_id=e.receipt_id "
            "AND m.event_id=substr(e.source_key,14) AND m.status='completed' AND m.actor=e.owner_id "
            "AND m.repository=e.repository WHERE e.kind='router.input' AND e.repository=? AND e.recorded_at>=? "
            "AND e.project_id IS NULL AND m.project_id IS NULL AND e.source_epoch='live' AND NOT EXISTS "
            "(SELECT 1 FROM memory_log_sources s WHERE s.root_id=m.interaction_id) "
            "ORDER BY e.recorded_at,e.interaction_id LIMIT ?", (repo, since, limit)).fetchall()
        return {"mapped": sum(feed.index_source(db, row["interaction_id"], historical=True) for row in rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect or hand over journal memory extraction")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=Path("log"))
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("inventory")
    report = commands.add_parser("compare")
    report.add_argument("--project")
    report.add_argument("--since", default="")
    history = commands.add_parser("map-history")
    history.add_argument("--since", required=True)
    for command in (report, history):
        command.add_argument("--limit", type=int, default=200)
    change = commands.add_parser("switch")
    change.add_argument("target", choices=("journal", "context", "paused"))
    change.add_argument("--generation", type=int, required=True)
    review = commands.add_parser("resolve")
    review.add_argument("batch")
    review.add_argument("resolution", choices=("confirmed-not-sent", "close"))
    args = parser.parse_args(argv)
    url = os.environ.get("SUPER_AGENT_DATABASE_URL")
    if not url and not (args.state_dir / "super-agent.sqlite").is_file():
        parser.error("select initialized storage")
    try:
        cfg = Config(**json.loads(args.config.read_text(encoding="utf-8-sig")))
        if args.action == "map-history" and not args.since:
            parser.error("a bounded mapping window is required")
        if getattr(args, "since", ""):
            start = datetime.fromisoformat(args.since)
            if start.tzinfo is None:
                parser.error("provide an ISO timestamp including the timezone")
            args.since = start.astimezone(timezone.utc).isoformat(timespec="microseconds")
        if not 1 <= getattr(args, "limit", 1) <= 1000:
            parser.error("limit must be between 1 and 1000")
        store = create_store(args.state_dir, url, config=cfg)
        try:
            if args.action == "inventory":
                with store.tx(write=False) as db:
                    result = inventory(db, cfg.repository)
                    state = db.execute("SELECT * FROM memory_publishers WHERE repository=?",
                                       (cfg.repository,)).fetchone()
                    result["authority"] = dict(state) if state else None
                result["generated_markdown"] = (args.state_dir / "PROJECT_MEMORY.md").is_file()
            elif args.action == "compare":
                result = compare(store, cfg, since=args.since, project=args.project, limit=args.limit)
            elif args.action == "map-history":
                result = map_history(store, cfg.repository, args.since, args.limit)
            elif args.action == "switch":
                result = switch(store, cfg.repository, args.target, args.generation)
            else:
                result = resolve(store, cfg.repository, args.batch, args.resolution)
        finally:
            store.close()
    except Exception:
        parser.exit(1, "Memory operation failed. Check configuration, authority generation, leases and review state.\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
