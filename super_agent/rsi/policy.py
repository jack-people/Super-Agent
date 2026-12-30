"""Coordinator-only state transitions. Managed experiments cannot use the manual metric API."""
import json
from uuid import uuid4

from ..application import execution_book as book
from ..domain.errors import UserError
from ..domain.mandates import clamp_permissions
from ..infrastructure.consumer_leases import clock, shift
from ..infrastructure.rsi_store import audit, encode
from ..tools.cli.testing import snapshot
from . import bundles, planner
from .impact import POLICY, PERMISSIONS, REPOSITORY, TARGET, assess


def require(condition, reason):
    if not condition:
        raise UserError(reason)


def check_config(config, actor):
    require(config.repository == REPOSITORY and config.allowed_actors == (actor,)
            and config.executor_mode == "direct_model" and config.executor_review_enabled
            and config.context_management_enabled and config.opensandbox_network_policy == "deny_all"
            and config.opensandbox_image == bundles.IMAGE and config.planner_model and config.executor_task_tokens > 0
            and not config.auto_accept
            and set(clamp_permissions(PERMISSIONS, config)) == set(PERMISSIONS)
            and {"workspace.read", "checks.run"} <= set(config.verifier_permissions),
            "需要独立单人实验库、V2、只读验收与隔离执行环境")


def source_valid(db, actor, evidence):
    require(isinstance(evidence, dict) and evidence.get("category") == "sparse_wait"
            and evidence.get("synthetic") is True and evidence.get("baseline_ms") == 25,
            "只接受合批回放校准记录")
    row = db.execute("SELECT o.facts FROM rsi_observations o JOIN interaction_events e "
                     "ON e.interaction_id=o.event_id AND e.repository=o.repository "
                     "WHERE o.repository=? AND o.actor=? AND o.event_id=? AND o.kind='rsi.calibration' "
                     "AND e.kind=o.kind AND e.source='journal:rsi_lab' AND e.owner_id=o.actor",
                     (REPOSITORY, actor, evidence.get("ref"))).fetchone()
    require(row and book.digest(json.loads(row["facts"])) == evidence.get("digest"), "来源证据已失效")


def load(db, revision, *, lock=False):
    if lock:
        require(db.execute("UPDATE rsi_revisions SET state=state WHERE id=?", (revision,)).rowcount == 1,
                "未知修订")
    row = db.execute("SELECT r.*,b.content FROM rsi_revisions r JOIN rsi_bundles b ON r.bundle=b.digest "
                     "WHERE r.id=?", (revision,)).fetchone()
    require(row, "缺少冻结材料")
    manifest, bundle = json.loads(row["manifest"]), json.loads(row["content"])
    require(book.digest(manifest) == row["digest"] and book.digest(bundle) == row["bundle"] == manifest["bundle"]
            and row["repository"] == REPOSITORY and row["actor"] == manifest["actor"]
            and manifest["revision"] == revision and manifest["policy"] == POLICY
            and manifest["allowed"] == [TARGET] and manifest["impact"] == assess([TARGET], isolated=True)
            and manifest["baseline"] == snapshot(bundles.BASE), "提案或执行范围不一致")
    book.validate_plan(manifest["plan"])
    return dict(row), manifest, bundle


def prepare(store, config, actor, commit, evidence, parent=None, *, revision_id=None):
    check_config(config, actor)
    rid = revision_id or "rsi-" + uuid4().hex
    number = 1
    if parent:
        with store.tx(write=False) as db:
            prior, old, _ = load(db, parent)
            require(prior["actor"] == actor and prior["state"] in ("test_defect", "revoked", "rejected"),
                    "旧版须先退回或撤销")
            number = old["plan"]["number"] + 1
    proposal = planner.batching(evidence, number)
    bundle = bundles.freeze(proposal["plan"], rid)
    digest = book.digest(bundle)
    manifest = dict(proposal, revision=rid, parent=parent, actor=actor, repository=REPOSITORY, policy=POLICY,
                    bundle=digest, baseline=snapshot(bundles.BASE), commit=commit, permissions=list(PERMISSIONS),
                    max_steps=config.executor_max_steps, max_tokens=config.executor_task_tokens,
                    mode="isolated", automated_release=False)
    with store.tx() as db:
        source_valid(db, actor, evidence)
        now = clock(db)
        db.execute("INSERT INTO rsi_bundles VALUES(?,?,?)", (digest, encode(bundle), now))
        db.execute("INSERT INTO rsi_revisions VALUES(?,?,?,?,?,?,?,?,?)",
                   (rid, REPOSITORY, actor, parent, encode(manifest), book.digest(manifest), digest, "frozen", now))
        load(db, rid)
        audit(db, rid, "freeze", actor, bundle=digest, impact=manifest["impact"])
    return manifest


def approve(store, config, actor, revision, digest, reply):
    """Call only from a local operator session. No chat/webhook routes."""
    check_config(config, actor)
    with store.tx() as db:
        row, manifest, _ = load(db, revision, lock=True)
        require(row["actor"] == actor and row["digest"] == digest
                and row["state"] in ("frozen", "approved"), "批准已过期或版本冲突")
        require(book.approved(dict(status="approved", reply=reply, plan=manifest["plan"])), "须人工确认当前执行书")
        if row["state"] == "approved":
            return
        db.execute("INSERT INTO rsi_grants VALUES(?,?,?,?,?,NULL,NULL)",
                   (revision, digest, actor, reply, shift(clock(db), 1800)))
        db.execute("UPDATE rsi_revisions SET state='approved' WHERE id=?", (revision,))
        audit(db, revision, "approve_execution", actor, digest=digest)


def stop(store, actor, revision, reason="revoked"):
    require(reason in ("test_defect", "rejected", "revoked"), "未知停止原因")
    with store.tx() as db:
        row, _, _ = load(db, revision, lock=True)
        require(actor == row["actor"], "无权撤销")
        db.execute("UPDATE rsi_grants SET revoked_at=? WHERE revision=?", (clock(db), revision))
        db.execute("UPDATE rsi_revisions SET state=? WHERE id=?", (reason, revision))
        audit(db, revision, reason, actor)


def authorized(db, config, revision, *, task=None, states=("approved",), lock=False):
    row, manifest, bundle = load(db, revision, lock=lock)
    check_config(config, manifest["actor"])
    grant = db.execute("SELECT * FROM rsi_grants WHERE revision=?", (revision,)).fetchone()
    require(row["state"] in states and grant and not grant["revoked_at"] and grant["expires_at"] > clock(db)
            and grant["actor"] == row["actor"] and grant["digest"] == row["digest"]
            and grant["consumed_by"] == task and config.executor_max_steps == manifest["max_steps"]
            and config.executor_task_tokens == manifest["max_tokens"]
            and book.approved(dict(status="approved", reply=grant["reply"], plan=manifest["plan"])),
            "授权无效、已耗尽或已撤销")
    if task:
        link = db.execute("SELECT * FROM rsi_task_link WHERE task_id=?", (task,)).fetchone()
        require(link and link["revision"] == revision and link["digest"] == row["digest"], "任务关联不一致")
    source_valid(db, row["actor"], manifest["evidence"])
    return manifest, bundle, dict(grant)
