"""Manual P3 drill with two container nodes, a disposable PG and shared storage.

Use a local image with Python, Git, psycopg and opensandbox installed.
Only synthetic test files are mounted. The network and private node volumes
are unique to this run and removed afterward.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from uuid import uuid4


PROJECT = Path(__file__).resolve().parents[1]
TEST_FILES = (
    "__init__.py", "p3_cross_node_worker.py", "p2_a11_chain_worker.py",
    "p2_interrupt_worker.py", "p2_long_task_worker.py", "p1_interrupt_worker.py",
    "test_direct_model_executor.py", "p1_test_paths.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--postgres-image", default="postgres:19")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = output / "source"
    for name in ("super_agent", "web"):
        shutil.copytree(PROJECT / name, source / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (source / "tests").mkdir()
    for name in TEST_FILES:
        file = PROJECT / "tests" / name
        if file.exists():
            shutil.copy2(file, source / "tests" / name)
    shared_root = output / "shared-run"
    shared_root.mkdir()
    prefix = "sa-p3-" + uuid4().hex[:12]
    net = prefix + "-net"
    a_volume, b_volume = prefix + "-a", prefix + "-b"
    pg_name, a_name, b_name = prefix + "-pg", prefix + "-node-a", prefix + "-node-b"
    password = secrets.token_urlsafe(32)
    ledger_id = str(uuid4())
    pg_env, worker_env = output / "pg.env", output / "worker.env"
    pg_env.write_text(f"POSTGRES_USER=sa_p3\nPOSTGRES_PASSWORD={password}\n"
                      "POSTGRES_DB=super_agent_p3_test\n", encoding="ascii")
    worker_env.write_text(f"PGPASSWORD={password}\nSUPER_AGENT_P3_LEDGER_ID={ledger_id}\n"
                          "SUPER_AGENT_P3_TEST_DATABASE_URL=postgresql://sa_p3@pg:5432/super_agent_p3_test\n"
                          "PYTHONUTF8=1\nPYTHONPATH=/src\n", encoding="ascii")
    containers = []
    volumes = []
    network_created = False

    def docker(*parts, check=True, timeout=60):
        result = subprocess.run(["docker", *map(str, parts)], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
        if check and result.returncode:
            detail = (result.stderr or result.stdout).replace(password, "[REDACTED]")[-1500:]
            raise RuntimeError(f"Docker {parts[0]} failed: {detail}")
        return result

    def save_logs(name):
        result = docker("logs", name, check=False)
        (output / (name + ".log")).write_text(
            (result.stdout + result.stderr).replace(password, "[REDACTED]"),
            encoding="utf-8")

    def run_python(code, *, volume=None, extra_mounts=()):
        mounts = ["--mount", f"type=bind,source={source},target=/src,readonly",
                  "--mount", f"type=bind,source={shared_root},target=/p3"]
        if volume:
            mounts += ["--mount", f"type=volume,source={volume},target=/private,readonly"]
        for mount in extra_mounts:
            mounts += ["--mount", mount]
        return docker("run", "--rm", "--network", net, "--env-file", worker_env,
                      *mounts, "--workdir", "/src", "--entrypoint", "python",
                      args.image, "-B", "-c", code, timeout=120).stdout

    def launch_node(name, volume, mode):
        node_directory = "node-a" if mode == "pre" else "node-b"
        containers.append(name)
        container = docker(
            "run", "-d", "--no-healthcheck", "--name", name, "--network", net, "--env-file", worker_env,
            "--mount", f"type=bind,source={source},target=/src,readonly",
            "--mount", f"type=bind,source={shared_root},target=/p3",
            "--mount", f"type=volume,source={volume},target=/p3/{node_directory}",
            "--workdir", "/src", "--entrypoint", "python", args.image,
            "-B", "/src/tests/p3_cross_node_worker.py", "--root", "/p3", "--mode", mode
        ).stdout.strip()
        return container

    def sql(statement):
        return docker("exec", pg_name, "psql", "-XAt", "-U", "sa_p3", "-d", "super_agent_p3_test",
                      "-v", "ON_ERROR_STOP=1", "-c", statement).stdout.strip()

    def budget(task_id):
        if not task_id.isalnum():
            raise ValueError("invalid drill task")
        row = sql("SELECT count(*),coalesce(sum(tokens),0),coalesce(sum(nano_usd),0) "
                  "FROM budget_entries WHERE kind='charge' AND status='settled' AND role='executor' "
                  f"AND task_id='{task_id}' AND ledger_id='{ledger_id}'")
        return list(map(int, row.split("|")))

    def verify_block(reason, *, extra_mounts=()):
        code = """import os, pathlib, sys
sys.path.insert(0, '/src/tests')
from dataclasses import replace
from p3_cross_node_worker import node_config
from super_agent.bootstrap.application import Application
from super_agent.domain.errors import UserError
root = pathlib.Path('/p3/shared')
cfg = replace(node_config(root / 'repo'), cross_node_enabled=True,
              shared_storage_id=os.environ['SUPER_AGENT_P3_STORAGE_ID'],
              postgres_budget_ledger_id=os.environ['SUPER_AGENT_P3_LEDGER_ID'],
              shared_state_dir=str(root), artifact_store_dir=str(root / 'snapshots'))
try:
    app = Application(pathlib.Path('/p3/fault-probe-node'), cfg,
                      database_url=os.environ['SUPER_AGENT_P3_TEST_DATABASE_URL'])
except UserError as exc:
    assert EXPECTED in str(exc), str(exc)
    assert not pathlib.Path('/p3/fault-probe-node').exists()
else:
    app.close()
    raise AssertionError('faulty dependency granted startup')
"""
        run_python(code.replace("EXPECTED", repr(reason)), extra_mounts=extra_mounts)

    def hide_dependency(relative, reason):
        original = (shared_root / "shared" / relative).resolve()
        if not original.is_relative_to(shared_root.resolve()) or not original.exists():
            raise RuntimeError("invalid isolated fault target")
        hidden = original.with_name(original.name + ".offline")
        if hidden.exists() or not hidden.is_relative_to(shared_root.resolve()):
            raise RuntimeError("fault target destination is not free")
        original.rename(hidden)
        try:
            verify_block(reason)
            if original.exists():
                raise RuntimeError("missing dependency was silently recreated")
        finally:
            hidden.rename(original)
        return True

    try:
        docker("network", "create", "--internal", net)
        network_created = True
        for volume in (a_volume, b_volume):
            docker("volume", "create", volume)
            volumes.append(volume)
        containers.append(pg_name)
        docker("run", "-d", "--name", pg_name, "--network", net, "--network-alias", "pg",
               "--env-file", pg_env, args.postgres_image)
        deadline = time.monotonic() + 90
        while docker("exec", pg_name, "pg_isready", "-U", "sa_p3", "-d", "super_agent_p3_test",
                     check=False).returncode:
            if time.monotonic() > deadline:
                raise RuntimeError("isolated PostgreSQL did not become ready")
            time.sleep(1)
        identity = run_python("""import os, pathlib, sys, psycopg
sys.path.insert(0, '/src/tests')
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.infrastructure.postgres_budget import policy
from super_agent.runtime.shared_storage import initialize_storage
from super_agent.runtime.workspace_binding import read_repo_head
from p2_long_task_worker import ensure_repo
from p3_cross_node_worker import node_config
root = pathlib.Path('/p3/shared')
(root/'snapshots').mkdir(parents=True)
repo = ensure_repo(root, line_ending='lf')
PostgresStore(os.environ['SUPER_AGENT_P3_TEST_DATABASE_URL']).close()
cfg = node_config(repo)
with psycopg.connect(os.environ['SUPER_AGENT_P3_TEST_DATABASE_URL']) as db:
    db.execute("INSERT INTO budget_ledgers VALUES(%s,1,'active','UTC',%s,now())",
               (os.environ['SUPER_AGENT_P3_LEDGER_ID'], policy(cfg, cfg.executor_task_tokens)))
print(initialize_storage(root, root/'snapshots', read_repo_head(repo)))
""").strip()
        if len(identity) != 32 or not identity.isalnum():
            raise RuntimeError("invalid volume identity")
        with worker_env.open("a", encoding="ascii") as handle:
            handle.write(f"SUPER_AGENT_P3_STORAGE_ID={identity}\n")
        a_id = launch_node(a_name, a_volume, "pre")
        ready = shared_root / "ready.json"
        deadline = time.monotonic() + 150
        while not ready.exists():
            if docker("inspect", "--format", "{{.State.Running}}", a_name).stdout.strip() != "true":
                raise RuntimeError("node A exited before checkpoint")
            if time.monotonic() > deadline:
                raise RuntimeError("node A checkpoint not persisted")
            time.sleep(0.2)
        before = json.loads(ready.read_text(encoding="utf-8"))
        if before["main_requests"] != 34:
            raise RuntimeError("unexpected node A checkpoint")
        epoch = int(sql("SELECT epoch FROM ctx_checkpoints c JOIN assignments a ON c.assignment=a.id "
                        "WHERE a.status='running' AND a.lease_until_ms>extract(epoch FROM clock_timestamp())*1000"))
        docker("kill", a_name)
        pre_budget = budget(before["task_id"])
        wiring_a = json.loads(run_python("import pathlib; print(pathlib.Path('/private/wiring.json').read_text())",
                                       volume=a_volume))
        started = time.monotonic()
        b_id = launch_node(b_name, b_volume, "post")
        result = docker("wait", b_name, timeout=240).stdout.strip()
        if result != "0":
            raise RuntimeError(f"node B exit status {result}")
        wiring_b = json.loads(run_python("import pathlib; print(pathlib.Path('/private/wiring.json').read_text())",
                                       volume=b_volume))
        report = json.loads((shared_root / "post_report.json").read_text(encoding="utf-8"))
        takeover_seconds = round(time.monotonic() - started, 3)
        post_budget = budget(before["task_id"])
        checks = {
            "distinct_containers": a_id != b_id,
            "distinct_private_state": wiring_a["state_dir"] != wiring_b["state_dir"],
            "postgresql_on_both": wiring_a["backend"] == wiring_b["backend"] == "postgresql",
            "shared_budget": wiring_a["budget_path"] == wiring_b["budget_path"],
            "budget_not_reset": pre_budget[0] > 0 and all(y >= x for x, y in zip(pre_budget, post_budget)),
            "postgres_charges": pre_budget == [34, 4080, 4760000] and post_budget == [50, 6000, 7000000],
            "all_usage_matched": sql(
                "SELECT count(*) FROM budget_entries b FULL JOIN model_usage u USING(attempt_id) "
                "WHERE b.status IS DISTINCT FROM 'settled' OR u.reconciliation IS DISTINCT FROM 'matched' "
                "OR b.disputed OR b.ledger_id IS DISTINCT FROM u.budget_ledger_id") == "0",
            "managed_takeover": sql(
                "SELECT count(*),count(DISTINCT worker_id),count(lease_until_ms),"
                "string_agg(status,',' ORDER BY attempt_no) FROM assignments") == "2|2|2|interrupted,succeeded",
            "checkpoint_fence": int(sql(
                "SELECT epoch FROM ctx_checkpoints c JOIN assignments a ON a.id=c.assignment "
                "WHERE a.status='succeeded'")) > epoch,
            "charges_by_owner": sql(
                "SELECT a.status,count(*),count(DISTINCT b.attempt_id) FROM budget_entries b "
                "JOIN assignments a ON a.id=b.assignment_id JOIN model_usage u USING(attempt_id) "
                "WHERE b.kind='charge' AND b.role='executor' AND b.status='settled' "
                "AND u.reconciliation='matched' GROUP BY a.status ORDER BY a.status"
            ).splitlines() == ["interrupted|34|34", "succeeded|16|16"],
            "shared_output": wiring_a["output_path"] == wiring_b["output_path"],
            "node_b_restored": report.get("restore", {}).get("status") == "restored"
                               and report.get("restore", {}).get("restore_allowed") is True,
            "task_delivered": report.get("task_status") == "ready_for_review"
                              and not report.get("execute_error"),
            "remaining_16_calls": report.get("main_requests") == 16,
            "delivery_once": report.get("outbox_statuses") == ["ready_for_review"],
            "result_verified": report.get("worktree_app") == "def run():\n    return 'v2'\n",
            "shadow_equal": report.get("shadow", {}).get("diff") == 0,
        }
        run_python("""from pathlib import Path
from tests.p3_cross_node_worker import read_delivery
import json
root = Path('/p3')
read_delivery(root, json.loads((root / 'ready.json').read_bytes())['task_id'])
""")
        checks["independent_reader"] = True
        report_bytes = (shared_root / "post_report.json").read_bytes()
        checks["fault_missing_artifact_store"] = hide_dependency(
            "snapshots", "artifact_snapshot_store=unreachable")
        checks["fault_missing_marker"] = hide_dependency(
            "out/.super-agent-output-v1.json", "storage_identity=storage_identity_or_baseline_mismatch")
        # Restrict only a disposable role, never an existing application account.
        sql("CREATE ROLE p3_probe; GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA public TO p3_probe")
        probe = """import os, pathlib, sys
sys.path.insert(0, '/src/tests')
from dataclasses import replace
from p3_cross_node_worker import node_config
from super_agent.runtime.cross_node import cross_node_preflight
root = pathlib.Path('/p3/shared')
cfg = replace(node_config(root/'repo'), cross_node_enabled=True, shared_state_dir=str(root),
              artifact_store_dir=str(root/'snapshots'), shared_storage_id=os.environ['SUPER_AGENT_P3_STORAGE_ID'],
              postgres_budget_ledger_id=os.environ['SUPER_AGENT_P3_LEDGER_ID'])
dsn = os.environ['SUPER_AGENT_P3_TEST_DATABASE_URL'] + '?options=-crole%3Dp3_probe'
result = cross_node_preflight(cfg, dsn=dsn)
print(','.join(result['blocked']) or 'ready')
"""
        if run_python(probe).strip() != "ready":
            raise RuntimeError("restricted role failed initial verification")
        for table in ("budget_entries", "model_usage"):
            sql(f"REVOKE INSERT ON {table} FROM p3_probe")
            try:
                checks[f"fault_{table}_permission"] = run_python(probe).strip() == "budget_ledger"
            finally:
                sql(f"GRANT INSERT ON {table} TO p3_probe")
        checks["ledger_permission_restored"] = run_python(probe).strip() == "ready"
        sql("UPDATE budget_ledgers SET state='frozen'")
        try:
            verify_block("budget_ledger=postgres_budget_unavailable")
            checks["fault_frozen_budget"] = True
        finally:
            sql("UPDATE budget_ledgers SET state='active'")
        # Mask the baseline only in a fresh node's mount namespace. Moving a
        # Git directory on a Windows Docker bind mount can fail due to handles.
        empty_baseline = output / "empty-baseline"
        empty_baseline.mkdir()
        verify_block("fixed_baseline=baseline_git_unavailable", extra_mounts=(
            f"type=bind,source={empty_baseline},target=/p3/shared/repo,readonly",
        ))
        checks["fault_baseline_not_visible_as_git"] = True
        docker("network", "disconnect", net, pg_name)
        try:
            verify_block("ownership_source=postgres_unreachable")
            checks["fault_postgres_unreachable"] = True
        finally:
            docker("network", "connect", "--alias", "pg", net, pg_name)
        checks["fault_evidence_preserved"] = (
            budget(before["task_id"]) == post_budget
            and (shared_root / "post_report.json").read_bytes() == report_bytes)
        (output / "result.json").write_text(json.dumps({
            "passed": all(checks.values()), "checks": checks, "budget_before": pre_budget,
            "takeover_seconds": takeover_seconds,
            "budget_after": post_budget, "topology": "two containers; one Docker host"
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        for name, passed in checks.items():
            print(f"{name}: {'PASS' if passed else 'FAIL'}")
        return 0 if all(checks.values()) else 1
    finally:
        cleanup_errors = []
        for name in reversed(containers):
            try:
                save_logs(name)
            except Exception:
                cleanup_errors.append(f"log capture {name}")
            try:
                docker("rm", "-f", "-v", name, check=False)
                if docker("container", "inspect", name, check=False).returncode == 0:
                    cleanup_errors.append(f"container {name}")
            except Exception:
                cleanup_errors.append(f"container {name}")
        for volume in reversed(volumes):
            try:
                docker("volume", "rm", volume, check=False)
                if docker("volume", "inspect", volume, check=False).returncode == 0:
                    cleanup_errors.append(f"volume {volume}")
            except Exception:
                cleanup_errors.append(f"volume {volume}")
        if network_created:
            try:
                docker("network", "rm", net, check=False)
                if docker("network", "inspect", net, check=False).returncode == 0:
                    cleanup_errors.append(f"network {net}")
            except Exception:
                cleanup_errors.append(f"network {net}")
        pg_env.unlink(missing_ok=True)
        worker_env.unlink(missing_ok=True)
        if cleanup_errors:
            raise RuntimeError("P3 drill cleanup incomplete: " + ", ".join(cleanup_errors))


if __name__ == "__main__":
    raise SystemExit(main())
