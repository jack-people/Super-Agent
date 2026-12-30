"""Only a locally approved, frozen L1 template can enter the isolated worker queue."""
from uuid import uuid4

from ..infrastructure.consumer_leases import clock
from ..infrastructure.rsi_store import audit, encode
from ..rsi import bundles, policy
from ..rsi.impact import PERMISSIONS, REPOSITORY
from ..runtime.workspace_binding import read_repo_head
from . import requirements
from .task_creation import issue


def dispatch(engine, revision):
    store, cfg = engine.store, engine.config
    with store.tx(write=False) as db:
        _, manifest, bundle = policy.load(db, revision)
    bundles.verify(bundle, manifest["plan"])
    policy.require(read_repo_head(cfg.workspace_root) == manifest["commit"], "实验基线已变化")
    with store.tx() as db:
        row, _, _ = policy.load(db, revision, lock=True)
        existing = db.execute("SELECT task_id FROM rsi_task_link WHERE revision=?", (revision,)).fetchone()
        if existing:
            policy.authorized(db, cfg, revision, task=existing["task_id"], states=("queued", "evaluating", "review"))
            return existing["task_id"]
        manifest, _, grant = policy.authorized(db, cfg, revision)
        tid, eid, thread = (uuid4().hex for _ in range(3))
        event = dict(actor=grant["actor"], text=grant["reply"], kind="issue", addressed=True,
                     source="rsi", repository=REPOSITORY, external_id=revision, thread_key=revision)
        plan = manifest["plan"]
        state = requirements.route(cfg, event, {"status": "draft", "plan": plan}, eid, "execute").requirements
        policy.require(requirements.approved(state) == plan, "执行书确认无效")
        stamp = clock(db)
        db.execute("INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at)"
                   " VALUES(?,?,?,?,?,'accepted','rsi',?,?)",
                   (eid, "rsi", revision, REPOSITORY, encode(event), tid, stamp))
        db.execute("INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   (thread, revision, plan["goal"], "queued", stamp, stamp))
        db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                   (thread, eid, event["kind"], stamp))
        _, permissions = issue(db, cfg, task_id=tid, event_id=eid, thread_id=thread, event=event,
                               text=plan["goal"], stamp=stamp, project_id=None, base_commit=manifest["commit"],
                               work_id=None, requested=PERMISSIONS)
        policy.require(set(permissions) == set(PERMISSIONS), "权限不足")
        db.execute("INSERT INTO evaluations(id,trigger_id,thread_id,decision,reason,model,created_at,plan_json)"
                   " VALUES(?,?,?,'accepted','rsi','rsi_planner',?,?)",
                   (uuid4().hex, eid, thread, stamp, encode({"requirements": state, "rsi": revision})))
        db.execute("INSERT INTO rsi_task_link VALUES(?,?,?)", (tid, revision, row["digest"]))
        policy.require(db.execute("UPDATE rsi_grants SET consumed_by=? WHERE revision=? AND consumed_by IS NULL",
                                  (tid, revision)).rowcount == 1, "单次许可已使用")
        db.execute("UPDATE rsi_revisions SET state='queued' WHERE id=?", (revision,))
        audit(db, revision, "G1", grant["actor"], task=tid, digest=row["digest"])
        store.log(db, tid, "RSI isolated experiment. Execution only.")
    engine.wake.set()
    return tid


def claim_allowed(db, config, task):
    link = db.execute("SELECT revision FROM rsi_task_link WHERE task_id=?", (task["id"],)).fetchone()
    if not link:
        return task["repository"] != REPOSITORY
    from ..domain.errors import UserError
    try:
        manifest, _, _ = policy.authorized(db, config, link["revision"], task=task["id"], states=("queued",))
        return (task["actor"] == manifest["actor"] and task["base_commit"] == manifest["commit"]
                and not task["cancel_requested"])
    except UserError:
        return False
