"""Public commands and projections. No transport, dashboard or raw task responses."""
from ..infrastructure.traffic import bind_project, count_event
import json
import re
import uuid

from ..domain.events import validate_event
from ..infrastructure import inbox_store as receipts, journal, service_accounts as accounts
from . import directives
from .context_builder import redact_sensitive_text
from .intent import local_intent


class Failure(Exception):
    def __init__(self, status):
        self.status = status


def authorize(db, config, digest, scope=None):
    account = accounts.principal(db, digest)
    if not account:
        raise Failure(401)
    actor = accounts.PREFIX + account["client_id"]
    if actor not in config.allowed_actors or config.workspace_mode != "isolated":
        raise Failure(403)
    if scope and scope not in account["scopes"].split():
        raise Failure(403)
    return actor, account


def _config(runtime):
    return runtime.config if hasattr(runtime, "config") else runtime.engine.config


def authenticate(runtime, digest):
    with runtime.store.tx(write=False) as db:
        actor, _ = authorize(db, _config(runtime), digest)
        return receipts.digest(actor)[:12]


def _proposal(event):
    intent, _ = local_intent(event)
    text = event["text"].strip()
    restriction, _ = directives.restriction(event)
    if (intent not in (None, "work", "fresh", "inspect", "question")
            or restriction in ("cancel", "pause", "hold", "revoke")
            or re.match(r"^(?:@super-agent\s+)?(?:请)?(?:取消|暂停|恢复任务|停止任务|确认需求|撤销授权|"
                        r"通过[。！!]*$|确认[。！!]*$|同意[。！!]*$|(?:cancel|pause|resume|approve|stop)\b)", text, re.I)):
        raise Failure(403)
    if restriction == "readonly":
        event["read_only"] = True
    return event


def submit(runtime, digest, key, project_id, instruction):
    """Admission and the client-to-receipt mapping have one durable commit point."""
    store, config, inbox = runtime.store, _config(runtime), runtime.inbox
    with store.tx() as db:
        actor, account = authorize(db, config, digest, "tasks:submit")
        client = account["client_id"]
        key_hash = receipts.digest(key)
        external = accounts.PREFIX + receipts.digest(receipts.encode([client, project_id, key_hash]))
        store.lock_event_key(db, "manual", external)
        # A concurrent retry might have waited for another transaction or a grant change.
        actor, account = authorize(db, config, digest, "tasks:submit")
        project = accounts.project(db, actor, project_id, config.repository)
        if not project or account["client_id"] != client:
            raise Failure(404)
        bind_project(project_id)
        prior = db.execute(
            "SELECT m.*,r.binding_version FROM api_v1_requests r JOIN message_inbox m ON m.receipt_id=r.receipt_id "
            "WHERE r.client_id=? AND r.project_id=? AND r.key_digest=?", (client, project_id, key_hash)).fetchone()
        if prior:
            if (prior["actor"] != actor or prior["repository"] != project["repository"]
                    or prior["project_id"] != project_id or prior["binding_version"] != project["binding_version"]
                    or prior["source"] != "manual" or prior["external_id"] != external):
                raise Failure(404)
            if json.loads(prior["payload"])["text"] != instruction:
                raise Failure(409)
            row = prior
            count_event(store, "duplicate_hits")
        else:
            event = _proposal(validate_event({
                "source": "manual", "kind": "issue", "addressed": True, "external_id": external,
                "actor": actor, "project_id": project_id, "repository": project["repository"],
                "thread_key": accounts.PREFIX + uuid.uuid4().hex, "text": instruction,
            }))
            row = inbox.insert_service_request(db, event)
            db.execute(
                "INSERT INTO api_v1_requests(client_id,project_id,key_digest,receipt_id,binding_version,generation) "
                "VALUES(?,?,?,?,?,?)", (client, project_id, key_hash, row["receipt_id"],
                                        project["binding_version"], account["generation"]))
        status = row["status"]
        identity = row["receipt_id"]
    if status in ("queued", "processing"):
        inbox.wake()
    # Submission alone does not grant access to receipt contents or task IDs.
    return (202 if status in ("queued", "processing") else 200), {
        "receipt_id": identity, "status": status, "location": "/api/v1/receipts/" + identity}


def _request(db, config, digest, identity, *, task=False):
    actor, account = authorize(db, config, digest, "tasks:read" if task else "receipts:read")
    column = "m.task_id" if task else "m.receipt_id"
    result_field = "" if task else ",m.result_json"
    row = db.execute(
        f"SELECT m.receipt_id,m.project_id,m.status,m.event_id,m.task_id,m.thread_id,r.binding_version{result_field} "
        "FROM api_v1_requests r JOIN message_inbox m ON m.receipt_id=r.receipt_id AND m.project_id=r.project_id "
        "WHERE r.client_id=? AND m.actor=? AND m.principal_id=m.actor AND m.repository=? AND m.source='manual' "
        f"AND {column}=?", (account["client_id"], actor, config.repository, identity)).fetchone()
    if not row:
        raise Failure(404)
    grant = accounts.project(db, actor, row["project_id"], config.repository)
    if not grant or grant["binding_version"] != row["binding_version"]:
        raise Failure(404)
    bind_project(row["project_id"])
    return row, actor


def _task(db, row, actor, repository, *, include_result=False):
    result_field = ",t.result" if include_result else ""
    task = db.execute(
        f"SELECT t.id,t.status,t.created_at,t.updated_at{result_field} FROM tasks t JOIN tickets k ON k.id=t.id "
        "JOIN thread_bindings b ON b.thread_id=k.thread_id JOIN events e ON e.id=t.event_id "
        "WHERE t.id=? AND t.event_id=? AND t.project_id=? AND t.binding_version=? AND t.actor=? "
        "AND t.repository=? AND k.thread_id=? AND b.owner=t.actor AND b.project_id=t.project_id "
        "AND b.source='manual' AND b.scope_status='bound' AND e.source='manual' AND e.task_id=t.id",
        (row["task_id"], row["event_id"], row["project_id"], row["binding_version"],
         actor, repository, row["thread_id"])).fetchone()
    if not task or row["status"] != "completed":
        raise Failure(404)
    return task


def _public_text(text):
    # Only the user-facing answer/question is eligible. Drop internal paths and thought blocks.
    text = re.sub(r"(?is)<(think|thinking|analysis)>.*?(?:</\1>|$)", "", str(text or ""))
    text = journal.label(redact_sensitive_text(text.strip(), max_chars=0), limit=2000)
    return re.sub(r"(?i)(?:[a-z]:[\\/]|\\\\|(?<!\w)/)[^\s]+", "[path]", text)


def receipt(runtime, digest, identity):
    config = _config(runtime)
    with runtime.store.tx(write=False) as db:
        row, actor = _request(db, config, digest, identity)
        result = {"receipt_id": identity, "status": row["status"]}
        if row["status"] != "completed":
            return {**result, "decision": {"failed": "failed", "needs_review": "manual_intervention"}.get(
                row["status"], "received")}
        payload = json.loads(row["result_json"])
        decision = payload.get("decision")
        if row["task_id"] and decision in ("accepted", "inspect"):
            task = _task(db, row, actor, config.repository)
            return {**result, "decision": decision, "task_id": task["id"]}
        if decision == "answered":
            return {**result, "decision": decision, "answer": _public_text(payload.get("final_answer"))}
        if decision == "clarify":
            evaluation = db.execute("SELECT plan_json FROM evaluations WHERE trigger_id=?", (row["event_id"],)).fetchone()
            plan = json.loads(evaluation["plan_json"] or "{}") if evaluation else {}
            state = plan.get("requirements") or {}
            if state.get("status") == "draft":
                questions = (state.get("plan") or {}).get("questions")
                if not questions:
                    # No delegated approver relationship exists for v1 service accounts.
                    return {**result, "decision": "pending_approval", "next_action": "manual_intervention"}
                prompt = "\n".join(q for q in questions if isinstance(q, str))
            elif state:
                return {**result, "decision": "manual_intervention"}
            else:
                prompt = payload.get("clarification_prompt")
            return {**result, "decision": decision, "question": _public_text(prompt) or "请补充需求。"}
        return {**result, "decision": "rejected"}


def authorized_task(runtime, db, digest, identity, *, include_result=False):
    """Use the caller's same read snapshot for access, association and state."""
    config = _config(runtime)
    row, actor = _request(db, config, digest, identity, task=True)
    return row["thread_id"], _task(db, row, actor, config.repository, include_result=include_result)


def task(runtime, digest, identity):
    with runtime.store.tx(write=False) as db:
        _, current = authorized_task(runtime, db, digest, identity, include_result=True)
        result = {"task_id": identity, "status": current["status"],
                  "created_at": current["created_at"], "updated_at": current["updated_at"]}
        if current["status"] in ("ready_for_review", "accepted", "inspection_completed"):
            raw = json.loads(current["result"] or "{}")
            files = raw.get("changed_files") if isinstance(raw, dict) else None
            result["summary"] = {"changed_files": len(files) if isinstance(files, list) else None,
                                 "simulation": isinstance(raw, dict) and raw.get("mode") == "simulation"}
        return result
