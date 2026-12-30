"""Single-operator local experiment. No live service, client settings or network credentials."""
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from ..application.rsi_dispatch import dispatch
from ..bootstrap.application import Application
from ..config import Config
from ..application import execution_book as book
from ..infrastructure import journal
from ..infrastructure.consumer_leases import clock
from ..infrastructure.rsi_store import audit, encode
from ..runtime.workspace_binding import read_repo_head
from . import bundles, policy
from .impact import REPOSITORY, PERMISSIONS
from .sandbox import DataSandbox, TemplateWorker


def discover(app, actor):
    """Collect an isolated, repeatable latency finding before asking for an intervention."""
    from ..evaluation.batching_experiment import run_batching_wiring_experiment, _percentile
    from .observations import consume

    revision = "rsi-" + uuid4().hex
    cfg, store = app.engine.config, app.store
    policy.check_config(cfg, actor)
    records = []
    for n in range(3):
        result = run_batching_wiring_experiment(event_count=2, concurrency_limit=2,
                                                arrivals_ms=[0, 100 + n], baseline_ms=0, candidate_ms=25,
                                                topic=f"calibration-{n}")
        records.append(result.timelines)
    p95 = [_percentile([e["latency_ms"] for pair in records for e in pair[side]["events"]], .95)
           for side in ("A", "B")]
    policy.require(p95[1] > p95[0], "未复现稀疏等待开销，保留基线")
    trace = journal.Scope(store, revision, "rsi_lab", REPOSITORY, actor)
    with store.tx() as db:
        ref, _ = trace.event(db, "rsi.calibration", revision, {"p95_ms": p95})
        db.execute("INSERT INTO rsi_observations VALUES(?,?,?,?,?,?,?,?,?)",
                   (REPOSITORY, "", ref, actor, revision, "", "rsi.calibration", clock(db), encode(records)))
    consume(store, cfg)
    with store.tx(write=False) as db:
        source = db.execute("SELECT facts FROM rsi_observations WHERE event_id=? AND actor=? AND repository=?",
                            (ref, actor, REPOSITORY)).fetchone()
        evidence = dict(ref=ref, digest=book.digest(json.loads(source["facts"])), p95_ms=p95,
                        category="sparse_wait", baseline_ms=25, synthetic=True)
    return policy.prepare(store, cfg, actor, read_repo_head(cfg.workspace_root), evidence, revision_id=revision)


def decide(app, revision, actor, decision):
    policy.require(decision in ("retain", "recommend"), "只允许保留基线或建议后续人工评审")
    with app.store.tx() as db:
        row, manifest, _ = policy.load(db, revision, lock=True)
        report = db.execute("SELECT verdict FROM rsi_decisions WHERE revision=?", (revision,)).fetchone()
        policy.require(row["state"] == "review" and row["actor"] == actor and report
                       and (decision == "retain" or report["verdict"] == "passed"), "不能采纳未通过的候选")
        db.execute("UPDATE rsi_revisions SET state=? WHERE id=?", (decision, revision))
        audit(db, revision, decision, actor, released=False, source=manifest["evidence"]["ref"])


def initialize(repo):
    repo.mkdir(parents=True, exist_ok=False)

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=RSI lab", "-c", "user.email=lab@example.org",
                        "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)

    git("init")
    git("config", "core.autocrlf", "false")
    for path, data in bundles.BASE.items():
        (repo / path).write_bytes(data)
    git("add", "baseline.json")
    git("commit", "-m", "固定隔离合批实验基线")


@contextmanager
def laboratory(root, actor, *, database_url=None):
    repo = Path(root).resolve() / "baseline"
    if not repo.exists():
        initialize(repo)
    config = Config(repository=REPOSITORY, allowed_actors=(actor,), workspace_root=str(repo),
                    workers=1, executor_mode="direct_model", executor_review_enabled=True,
                    context_management_enabled=True, evaluator_mode="model_gateway",
                    evaluator_provider="openai_compatible", evaluator_endpoint="http://127.0.0.1:9/v1",
                    executor_endpoint="http://127.0.0.1:9/v1", evaluator_model="offline-review",
                    executor_model="offline-worker", planner_model="offline-planner", verifier_model="offline-review",
                    evaluator_api_key_env="RSI_LAB_DISABLED", executor_api_key_env="RSI_LAB_DISABLED",
                    opensandbox_domain="http://127.0.0.1:9", opensandbox_image=bundles.IMAGE,
                    opensandbox_network_policy="deny_all", mandate_permissions=PERMISSIONS,
                    verifier_permissions=("workspace.read", "checks.run"), executor_max_steps=8,
                    executor_task_tokens=50000, executor_max_tokens=2048, step_delay=0,
                    consumer_jobs=(), task_timeout=120, auto_accept=False)
    app = Application(repo.parent / "state", config, database_url=database_url)
    try:
        app.workers.executor.client = DataSandbox()
        app.workers.executor.chat_client = TemplateWorker()
        yield app
    finally:
        app.close()


def execute(app, revision):
    tid = dispatch(app.engine, revision)
    task = app.engine.claim(worker_id="rsi-isolated")
    if task:
        policy.require(task["id"] == tid, "实验队列混入其他任务")
        app.workers.execute(task)
    details = app.store.task(tid)["task"]
    policy.require(details["status"] == "ready_for_review",
                   f"Worker 未完成独立验收 {details['status']} {details.get('error')}")
    result = json.loads(details["result"])
    report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
    policy.require(report["verification"]["final_gate"]["ok"] and report["evaluator_review"]["approved"],
                   "交付证据缺失")
    return tid, Path(report["worktree"])
