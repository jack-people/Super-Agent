"""Portable interaction metadata. All writes join the caller's transaction."""
import json
import uuid

from ..domain.clock import now


# Dependency order also used by the offline SQLite -> PostgreSQL copier.
INTERACTION_TABLES = (
    "interaction_events", "interaction_contents", "event_relations",
    "model_calls", "model_call_attempts", "tool_calls", "consumer_offsets",
    "consumer_results", "interaction_counters", "interaction_versions",
    "memory_heads", "memory_evidence", "memory_reviews", "interaction_bodies", "model_usage",
    "interaction_access_audit", "memory_log_sources", "memory_publishers", "memory_transfers",
    "memory_log_batches", "memory_log_items",
)

DDL = (
    """CREATE TABLE IF NOT EXISTS memory_publishers (
        repository TEXT PRIMARY KEY, publisher TEXT NOT NULL, generation BIGINT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS memory_transfers (
        repository TEXT NOT NULL, generation BIGINT NOT NULL, publisher TEXT NOT NULL, created_at TEXT NOT NULL,
        inventory_json TEXT NOT NULL, PRIMARY KEY(repository,generation))""",
    """CREATE TABLE IF NOT EXISTS interaction_access_audit (
        id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, actor TEXT NOT NULL, channel TEXT NOT NULL,
        operation TEXT NOT NULL, scope_kind TEXT NOT NULL, scope_digest TEXT NOT NULL,
        outcome TEXT NOT NULL, item_count INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS access_by_time ON interaction_access_audit(recorded_at)",
    """CREATE TABLE IF NOT EXISTS interaction_events (
        interaction_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, kind TEXT NOT NULL,
        schema_version INTEGER NOT NULL DEFAULT 1, occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
        source TEXT NOT NULL, source_key TEXT NOT NULL, source_revision BIGINT NOT NULL DEFAULT 1,
        source_epoch TEXT NOT NULL DEFAULT 'live', principal_id TEXT, owner_id TEXT, repository TEXT,
        project_id TEXT, thread_id TEXT, receipt_id TEXT, task_id TEXT, assignment_id TEXT, generation BIGINT,
        UNIQUE(source,source_key,source_revision))""",
    *(f"CREATE INDEX IF NOT EXISTS interaction_by_{field} ON interaction_events({field},recorded_at)"
      for field in ("trace_id", "receipt_id", "thread_id", "task_id", "principal_id", "owner_id")),
    """CREATE TABLE IF NOT EXISTS interaction_contents (
        content_ref TEXT NOT NULL, version BIGINT NOT NULL, interaction_id TEXT NOT NULL
        REFERENCES interaction_events(interaction_id), digest TEXT NOT NULL, size_bytes BIGINT NOT NULL,
        visibility TEXT NOT NULL, retention_class TEXT NOT NULL, expires_at TEXT, redaction_state TEXT NOT NULL,
        PRIMARY KEY(content_ref,version), CHECK(size_bytes>=0))""",
    """CREATE TABLE IF NOT EXISTS event_relations (
        origin_id TEXT NOT NULL REFERENCES interaction_events(interaction_id),
        target_id TEXT NOT NULL REFERENCES interaction_events(interaction_id),
        relation TEXT NOT NULL, fragment TEXT NOT NULL DEFAULT '', version BIGINT NOT NULL DEFAULT 1,
        PRIMARY KEY(origin_id,target_id,relation,fragment,version), CHECK(origin_id<>target_id))""",
    "CREATE INDEX IF NOT EXISTS relations_target ON event_relations(target_id,relation)",
    "CREATE INDEX IF NOT EXISTS interaction_content_event ON interaction_contents(interaction_id)",
    "CREATE INDEX IF NOT EXISTS interaction_source_lookup ON interaction_events(source_key,kind)",
    "CREATE INDEX IF NOT EXISTS interaction_feed ON interaction_events(recorded_at,interaction_id)",
    "CREATE INDEX IF NOT EXISTS interaction_expiry ON interaction_contents(expires_at)",
    """CREATE TABLE IF NOT EXISTS interaction_bodies (
        content_ref TEXT NOT NULL, version BIGINT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(content_ref,version),
        FOREIGN KEY(content_ref,version) REFERENCES interaction_contents(content_ref,version))""",
    """CREATE TABLE IF NOT EXISTS model_calls (
        call_id TEXT PRIMARY KEY, interaction_id TEXT NOT NULL REFERENCES interaction_events(interaction_id),
        model_role TEXT NOT NULL, operation TEXT NOT NULL, legacy_role TEXT, template_version TEXT,
        input_manifest_ref TEXT, output_ref TEXT, status TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS model_call_attempts (
        attempt_id TEXT PRIMARY KEY, call_id TEXT NOT NULL REFERENCES model_calls(call_id),
        attempt_no INTEGER NOT NULL, provider TEXT NOT NULL, model_version TEXT,
        status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, elapsed_ms BIGINT,
        input_manifest_ref TEXT, output_ref TEXT, usage_ref TEXT, UNIQUE(call_id,attempt_no))""",
    "CREATE INDEX IF NOT EXISTS attempt_recovery ON model_call_attempts(status,started_at)",
    """CREATE TABLE IF NOT EXISTS model_usage (
        attempt_id TEXT PRIMARY KEY REFERENCES model_call_attempts(attempt_id),
        input_tokens BIGINT, output_tokens BIGINT, ledger TEXT, reconciliation TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS tool_calls (
        tool_call_id TEXT PRIMARY KEY, interaction_id TEXT NOT NULL REFERENCES interaction_events(interaction_id),
        call_id TEXT REFERENCES model_calls(call_id), tool_name TEXT NOT NULL, args_ref TEXT,
        intent_ref TEXT, permission_version TEXT, step_id TEXT, status TEXT NOT NULL,
        result_ref TEXT, snapshot_ref TEXT, artifact_ref TEXT)""",
    "CREATE INDEX IF NOT EXISTS tool_recovery ON tool_calls(status,interaction_id)",
    "CREATE INDEX IF NOT EXISTS model_recovery ON model_calls(status,interaction_id)",
    "CREATE INDEX IF NOT EXISTS model_by_interaction ON model_calls(interaction_id)",
    "CREATE INDEX IF NOT EXISTS tools_by_interaction ON tool_calls(interaction_id)",
    """CREATE TABLE IF NOT EXISTS consumer_offsets (
        consumer TEXT NOT NULL, mode TEXT NOT NULL, policy_version TEXT NOT NULL, partition_key TEXT NOT NULL,
        cursor BIGINT NOT NULL DEFAULT 0, lease_owner TEXT, lease_generation BIGINT NOT NULL DEFAULT 0,
        lease_until TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(consumer,mode,policy_version,partition_key))""",
    """CREATE TABLE IF NOT EXISTS consumer_results (
        consumer TEXT NOT NULL, mode TEXT NOT NULL, policy_version TEXT NOT NULL, partition_key TEXT NOT NULL,
        object_key TEXT NOT NULL, lease_generation BIGINT NOT NULL, outcome TEXT NOT NULL,
        result_ref TEXT, next_attempt_at TEXT, updated_at TEXT NOT NULL,
        PRIMARY KEY(consumer,mode,policy_version,partition_key,object_key))""",
    """CREATE TABLE IF NOT EXISTS interaction_counters (
        scope_id TEXT PRIMARY KEY, last_version BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS interaction_versions (
        interaction_id TEXT NOT NULL REFERENCES interaction_events(interaction_id),
        scope_id TEXT NOT NULL, source_version BIGINT NOT NULL CHECK(source_version>0),
        PRIMARY KEY(interaction_id,scope_id), UNIQUE(scope_id,source_version))""",
    """CREATE TABLE IF NOT EXISTS memory_heads (
        scope_id TEXT NOT NULL, memory_key TEXT NOT NULL, entry_id TEXT, interaction_id TEXT,
        source_version BIGINT NOT NULL DEFAULT 0, direct_seq BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY(scope_id,memory_key))""",
    """CREATE TABLE IF NOT EXISTS memory_evidence (
        entry_id TEXT NOT NULL, revision BIGINT NOT NULL, scope_id TEXT NOT NULL, memory_key TEXT NOT NULL,
        interaction_id TEXT NOT NULL REFERENCES interaction_events(interaction_id),
        source_version BIGINT NOT NULL, fragment TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
        PRIMARY KEY(entry_id,interaction_id))""",
    "CREATE INDEX IF NOT EXISTS evidence_origin ON memory_evidence(interaction_id)",
    """CREATE TABLE IF NOT EXISTS memory_reviews (
        scope_id TEXT NOT NULL, memory_key TEXT NOT NULL, source_key TEXT NOT NULL, reason TEXT NOT NULL,
        created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending_review',
        PRIMARY KEY(scope_id,memory_key,source_key,reason))""",
    """CREATE TABLE IF NOT EXISTS memory_log_sources (
        root_id TEXT PRIMARY KEY REFERENCES interaction_events(interaction_id),
        interaction_id TEXT NOT NULL UNIQUE REFERENCES interaction_events(interaction_id),
        partition_key TEXT NOT NULL, binding_version BIGINT, grant_version BIGINT,
        thread_revision BIGINT, source_digest TEXT NOT NULL, recorded_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS memory_log_partition ON memory_log_sources(partition_key,recorded_at)",
    """CREATE TABLE IF NOT EXISTS memory_log_batches (
        batch_id TEXT PRIMARY KEY, repository TEXT NOT NULL, generation BIGINT NOT NULL,
        mode TEXT NOT NULL, policy TEXT NOT NULL, partition_key TEXT NOT NULL, roots_json TEXT NOT NULL,
        state TEXT NOT NULL, lease_until TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        elapsed_ms BIGINT, reserved_tokens BIGINT NOT NULL, reason TEXT, resolution TEXT)""",
    "CREATE INDEX IF NOT EXISTS memory_log_expiry ON memory_log_batches(repository,state,lease_until)",
    """CREATE TABLE IF NOT EXISTS memory_log_items (
        root_id TEXT NOT NULL REFERENCES memory_log_sources(root_id), mode TEXT NOT NULL, policy TEXT NOT NULL,
        batch_id TEXT NOT NULL REFERENCES memory_log_batches(batch_id), attempts INTEGER NOT NULL,
        outcome TEXT NOT NULL, reason TEXT, candidate_digest TEXT, key_digest TEXT, entry_id TEXT,
        markdown_pending INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(root_id,mode,policy))""",
    "CREATE INDEX IF NOT EXISTS memory_log_batch ON memory_log_items(batch_id)",
    "CREATE INDEX IF NOT EXISTS memory_log_entry ON memory_log_items(entry_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS memory_log_once ON memory_log_items(root_id) WHERE mode='publish'",
)


def scope_id(repository, scope, subject, owner):
    # An encoded tuple avoids delimiters, SQL NULL equality and cross-repository collisions.
    return json.dumps([repository, scope, subject or "", owner or ""], separators=(",", ":"))


def record(db, *, source, key, kind, scopes=(), repository=None, owner=None, project=None,
           task=None, thread=None, occurred_at=None, epoch="live", trace_id=None, revision=1,
           principal=None, receipt=None, recorded_at=None):
    """Return the original ID on replay, without ever minting a newer version."""
    identity = uuid.uuid4().hex
    stamp = recorded_at or now()
    inserted = db.execute(
        "INSERT INTO interaction_events(interaction_id,trace_id,kind,occurred_at,recorded_at,"
        "source,source_key,source_revision,source_epoch,repository,owner_id,project_id,task_id,thread_id,"
        "principal_id,receipt_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source,source_key,source_revision) DO NOTHING",
        (identity, trace_id or task or identity, kind, occurred_at or stamp, stamp, source, key,
         revision, epoch, repository, owner, project, task, thread, principal, receipt),
    ).rowcount
    if not inserted:
        old = db.execute(
            "SELECT * FROM interaction_events WHERE source=? AND source_key=? AND source_revision=?",
            (source, key, revision)).fetchone()
        if (old["kind"], old["repository"], old["owner_id"], old["project_id"], old["task_id"],
                old["source_epoch"], old["thread_id"], old["principal_id"], old["receipt_id"]) != (
                kind, repository, owner, project, task, epoch, thread, principal, receipt):
            raise ValueError("interaction source reused with different identity")
        return old["interaction_id"]
    if epoch == "live":
        allocate_versions(db, identity, scopes)
    return identity


def allocate_versions(db, identity, scopes, *, postgres=False):
    if postgres and scopes:
        # Preserve Python's scope lock order even on a database with a different collation.
        db.execute(
            "WITH versions AS (INSERT INTO interaction_counters(scope_id,last_version) "
            "SELECT scope,1 FROM unnest(?::text[]) WITH ORDINALITY AS s(scope,ord) ORDER BY ord "
            "ON CONFLICT(scope_id) DO UPDATE SET last_version=interaction_counters.last_version+1 "
            "RETURNING scope_id,last_version) "
            "INSERT INTO interaction_versions(interaction_id,scope_id,source_version) "
            "SELECT ?,scope_id,last_version FROM versions", (sorted(set(scopes)), identity))
        return
    if scopes:
        # PostgreSQL holds each counter lock to commit. Consistent ordering avoids
        # deadlocks between overlapping sets of scopes. SQLite uses BEGIN IMMEDIATE.
        for scope in sorted(set(scopes)):
            version = db.execute(
                "INSERT INTO interaction_counters(scope_id,last_version) VALUES(?,1) "
                "ON CONFLICT(scope_id) DO UPDATE SET last_version=interaction_counters.last_version+1 "
                "RETURNING last_version", (scope,)).fetchone()["last_version"]
            db.execute("INSERT INTO interaction_versions(interaction_id,scope_id,source_version) VALUES(?,?,?)",
                       (identity, scope, version))


def task_identity(db, task, *, standalone=False, lock=""):
    if standalone:
        return {}
    row = db.execute("SELECT repository,actor,project_id FROM tasks WHERE id=?" + lock, (task,)).fetchone()
    return dict(row) if row else {}


def record_context(db, *, task, source, key, kind, created, standalone, historical=False,
                   initial_prompt=False, followup=None):
    binding = task_identity(db, task, standalone=standalone)
    repo, owner, project = (binding.get(k) or None for k in ("repository", "actor", "project_id"))
    scopes = []
    received = None
    if repo and owner:
        if source == "ctx_candidate":
            # Human-reviewed lessons are shared within the task's project.
            scopes.append(scope_id(repo, "project", project, None))
        elif followup and not historical and not standalone:
            received = db.execute(
                "SELECT m.interaction_id FROM task_directives d JOIN message_inbox m ON m.receipt_id=d.receipt_id "
                "WHERE d.instruction_key=? AND d.task_id=? AND d.kind='preference' AND m.status='completed'",
                (followup, task)).fetchone()
        elif initial_prompt and not historical:
            # Admission precedes worker scheduling. Starting an old task late
            # must never turn the original request into a newer preference.
            received = db.execute(
                "SELECT m.interaction_id FROM tasks t JOIN message_inbox m ON m.event_id=t.event_id "
                "WHERE t.id=? AND m.task_id=t.id AND m.status='completed'", (task,)).fetchone()
        if not received and initial_prompt and not historical and not standalone:
            received = db.execute(
                "SELECT s.root_id AS interaction_id FROM memory_log_sources s "
                "JOIN interaction_events j ON j.interaction_id=s.interaction_id JOIN tasks t ON t.id=j.task_id "
                "WHERE j.task_id=? AND j.kind='router.input' AND j.source_key='router.input:' || t.event_id "
                "AND j.owner_id=t.actor AND j.repository=t.repository", (task,)).fetchone()
        if received:
            scopes.append(scope_id(repo, "task", task, owner))
        elif source != "ctx_candidate":
            scopes.extend(scope_id(repo, scope, subject, owner) for scope, subject in
                          (("resident", owner), ("preference", owner), ("task", task), ("project", project))
                          if subject)
    identity = record(db, source=source, key=key, kind=kind, scopes=scopes, repository=repo,
                      owner=owner, project=project, task=task, occurred_at=created,
                      epoch="historical" if historical else "live")
    if received:
        db.execute("INSERT INTO event_relations(origin_id,target_id,relation) VALUES(?,?,?) "
                   "ON CONFLICT DO NOTHING", (identity, received["interaction_id"],
                                              "followup" if followup else "initial_prompt"))
    return identity
