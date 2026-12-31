"""Select checks from Git's complete change list, including both sides of moves."""
import argparse
import ast
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit


def git(*args):
    return subprocess.check_output(["git", *args])


def changed_paths():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    # PRs check out the proposed merge. Its diff against the base is the PR effect.
    base = event.get("pull_request", {}).get("base", {}).get("sha") or event.get("before", "")
    if not re.fullmatch(r"[0-9a-f]{40}", base) or base == "0" * 40:
        return None
    try:
        paths = git("diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--")
    except subprocess.CalledProcessError:
        return None  # e.g. old tip is unavailable after a force-push
    return [os.fsdecode(p) for p in paths.split(b"\0") if p]


ROOT = Path(__file__).resolve().parents[1]
QUICK = ("test_ci_changes", "test_project_layout", "test_limits", "test_super_agent", "test_tool_permissions")
# Indirect dependencies and integration tests which exercise a feature through the application.
# Patterns are project-relative. Values are test module names without the test_ prefix.
FEATURES = (
    ("*/infrastructure/postgres_ha.py */postgres_ha.py */infrastructure/postgres_pool.py "
     "*/infrastructure/coordinator.py */runtime/cross_node.py",
     "postgres_ha postgres_failover postgres_pool cross_node service_roles"),
    ("*/infrastructure/consumer_leases.py */runtime/background_consumers.py */journal_export.py "
     "*/infrastructure/journal_consumer.py */runtime/journal_memory.py */infrastructure/memory_feed.py "
     "*/infrastructure/operational_metrics.py */bootstrap/application.py */application/outbox.py",
     "consumer_recovery journal_memory service_roles interaction_capture operations"),
    ("*/web_api/* */application/event_bus.py */infrastructure/store_queries.py */application/timeline.py "
     "*/application/service_api.py */infrastructure/job_leases.py */server.py web/index.html",
     "realtime_recovery web_compatibility service_roles"),
    ("*/runtime/jobs.py */job_admin.py */infrastructure/job_leases.py */infrastructure/coordinator.py "
     "*/bootstrap/application.py */application/outbox.py */application/event_bus.py",
     "job_leases service_roles compute_state_env_separation full_duplex github_and_notifications"),
    ("*/roles.py */bootstrap/api.py */bootstrap/application.py */infrastructure/coordinator.py "
     "*/application/inbox.py */application/service_api.py */web_api/v1.py */__main__.py run.ps1 compose.roles.yaml",
     "service_roles api_v1 compute_state_env_separation windows_startup operations"),
    ("*/infrastructure/memory_feed.py */runtime/journal_memory.py */runtime/memory_worker.py "
     "*/infrastructure/memory_versions.py */infrastructure/interactions.py */memory_admin.py "
     "*/application/memory.py */infrastructure/journal.py", "journal_memory memory_sources memory_trials"),
    ("super_agent/application/health.py super_agent/infrastructure/operational_metrics.py "
     "super_agent/infrastructure/traffic.py super_agent/web_api/* super_agent/server.py "
     "super_agent/application/inbox.py super_agent/infrastructure/capture.py", "operations"),
    (".github/workflows/* .github/actions/* scripts/ci_*.py", "ci_changes ci_tests push_guard"),
    ("scripts/*push* scripts/check_secrets.py", "push_guard"),
    ("scripts/backup/*", "backup_sqlite"),
    ("web/* tests/test_dashboard.cjs super_agent/server.py super_agent/web_api/*",
     "launch sidebar_api delivery direct_answers fastapi"),
    ("super_agent/web_api/*", "async_intake channel_scope full_duplex feishu github_and_notifications"),
    ("super_agent/web_api/* super_agent/application/service_api.py super_agent/infrastructure/service_accounts.py "
     "super_agent/v1_admin.py super_agent/application/inbox.py super_agent/application/router.py "
     "super_agent/application/projects.py super_agent/infrastructure/inbox_store.py super_agent/runtime/workers.py "
     "super_agent/application/ticket_manager.py super_agent/application/dispatcher.py "
     "super_agent/config.py super_agent/__main__.py", "api_v1"),
    ("super_agent/web_api/* super_agent/application/timeline.py super_agent/infrastructure/interactions.py",
     "web_compatibility interaction_capture memory_sources model_library"),
    ("config/* super_agent/config.py super_agent/core.py super_agent/bootstrap/* super_agent/__*.py",
     "launch storage_layout model_gateways worker_controls repository_contract"),
    ("super_agent/domain/* super_agent/ports/*", "authorization_chain channel_scope repository_contract"),
    ("*/adapters/github* */adapters/channels.py", "github_and_notifications channel_scope"),
    ("*/adapters/feishu.py", "feishu channel_scope"),
    ("*/adapters/cli_*.py */adapters/vendor_cli.py */adapters/codex_cli.py */model_management.py */model_library.py",
     "cli_adapters model_library model_management agent_flows"),
    ("*/adapters/models.py */adapters/codex_cli.py */model_management.py */model_library.py */runtime/model_worker.py",
     "model_management model_library model_gateways direct_model_executor worker_controls context_window"),
    ("*/runtime/worker_budget.py", "worker_controls model_management sidebar_api"),
    ("*/infrastructure/*budget* scripts/migrate_worker_budget.py",
     "budget_migration postgres_budget worker_controls p3_cross_node"),
    ("*/application/*batch* */application/evaluation.py", "batching batching_wiring model_gateways"),
    ("*/application/*recall* */application/context_builder.py", "chain_recall chain_recall_wiring"),
    ("*/application/router.py */application/intent.py */application/decision.py */application/engine.py",
     "direct_answers route_trace_integration recovery_routing tool_planning authorization_chain"),
    ("*/application/dispatcher.py */runtime/workers.py", "worker_claim_retry p1_assignment_ownership p1_concurrency"),
    ("*/infrastructure/execution_lease.py */runtime/workers.py */application/dispatcher.py "
     "*/application/ticket_manager.py */infrastructure/store_queries.py */watchdog/service.py "
     "*/runtime/context/storage.py */infrastructure/postgres_budget.py */runtime/output_store.py",
     "worker_scaling worker_claim_retry p1_assignment_ownership recovery_policy service_roles delivery"),
    ("*/application/*recovery* */application/inbox.py", "recovery_policy recovery_routing resume_safety"),
    ("*/application/step_resume.py */application/recheck.py */application/dispatcher.py "
     "*/runtime/direct_model_executor.py */runtime/context/manager.py",
     "step_continuation snapshot_recheck"),
    ("*/application/*manager.py */application/*subscription* */application/event_bus.py",
     "subscription_policy subscription_wiring full_duplex"),
    ("*/application/*delivery* */application/outbox.py */application/reporting.py",
     "delivery github_and_notifications escalation_reporting"),
    ("*/application/*project* */infrastructure/projects.py", "project_scope project_migration local_project_registration"),
    ("*/application/requirements.py */application/planning.py */application/execution_book.py",
     "execution_book execution_book_context execution_book_scenario direct_model_executor"),
    ("*/application/memory.py */runtime/memory_worker.py", "memory_scheme memory_stage3 memory_s1_s7"),
    ("*/application/tool_session.py", "tool_planning tool_registry"),
    ("*/infrastructure/*store* */infrastructure/process_lock.py scripts/migrate_sqlite_to_postgres.py",
     "repository_contract project_migration storage_layout cross_node"),
    ("*/runtime/context/*", "jit_context jit_pressure context_window context_organization p2_restore"),
    ("*/runtime/context/session_log.py", "p2_session_log p2_retention"),
    ("*/runtime/context/manager.py */runtime/context/checkpoint.py", "p1_concurrency p2_breakpoints takeover"),
    ("*/runtime/direct_model_executor.py */runtime/worker_checks.py",
     "direct_model_executor worker_controls p1_controls p1_concurrency sandbox_start"),
    ("*/runtime/acceptance.py */runtime/*review* */runtime/step_verifier.py",
     "acceptance_review step_evidence direct_model_executor"),
    ("*/runtime/probe_*.py */runtime/dashboard_dom.py */runtime/browser_runner.py "
     "*/runtime/browser_targets.py */runtime/contract_runner.py */application/acceptance_contract.py "
     "*/runtime/step_verifier.py */runtime/*review*.py */application/scene.py */runtime/scene_planner.py",
     "probe_recovery dashboard_dom step_evidence review_loop snapshot_recheck acceptance_contract "
     "verifier_evidence verifier_methods"),
    ("*/runtime/*sandbox* scripts/opensandbox* scripts/verify_opensandbox*",
     "sandbox_start sandbox_session sandbox_replacement sandbox_pipe_recovery"),
    ("*/runtime/*workspace* */runtime/executors.py", "workspace_binding agy_executor p1_assignment_ownership"),
    ("*/runtime/cross_node.py scripts/verify_cross_node* */runtime/shared_storage.py */runtime/workspace_snapshot.py "
     "*/runtime/output_store.py */runtime/tool_artifacts.py",
     "shared_storage storage_layout cross_node p3_cross_node delivery authorization_chain workspace_binding tool_planning"),
    ("*/watchdog/*", "watchdog_semantic_nudge escalation_reporting"),
    ("*/tools/* tests/tool_test_support.py", "tool_registry tool_batches_06_07"),
    ("*/tools/analysis/* */tools/mcp/*", "navigation_mcp"),
    ("*/tools/cli/*", "tool_command"),
    ("*/tools/builtin/patch.py", "tool_diff tool_editor"),
    ("*/evaluation/*", "baseline"),
    ("tests/p1_*", "p1_concurrency p1_recovery"),
    ("tests/p2_*", "p2_longtask p2_restore"),
    ("tests/p3_*", "p3_cross_node"),
)
FALLBACK = {"test_launch", "test_sidebar_api", "test_worker_controls", "test_model_management",
            "test_repository_contract", "test_context_window", "test_tool_registry"}


def select(paths, prefix=""):
    """Extra checks only. Only the event type can select the full matrix."""
    checks, docs = set(), []
    if paths is None:
        return {"frontend", "fallback"}, docs
    for path in paths:
        if path.startswith((".github/workflows/", ".github/actions/")):
            checks.add("related")
            continue
        if not path.startswith(prefix):
            if path.lower().endswith(".md") and "/" not in path:
                docs.append(path)
            continue
        name = path[len(prefix):]
        if name == "Pending.md" or name.startswith(".plan/"):
            continue
        if name.lower().endswith(".md"):
            docs.append(path)
            if name == "docs/internal-http-routes.md":
                checks.add("related")
        elif name.startswith(("web/", "super_agent/web_api/")) or name in {"tests/test_dashboard.cjs", "super_agent/server.py"}:
            checks.update({"frontend", "related"})
        elif name.startswith(("docker/", "compose.", "Dockerfile")) or name == ".dockerignore":
            checks.add("docker")
        elif name in {"install.ps1", "install.sh", "MANIFEST.in", "scripts/runtime-python.ps1",
                      "scripts/smoke_installed.py", "pyproject.toml"}:
            checks.update({"install", "docker", "services", "related"})
        elif name in {"run.ps1", "scripts/start-services.ps1", "tests/test_start_services.ps1",
                      "scripts/opensandbox_server_guard.py"}:
            checks.update({"services", "related"})
        elif name.startswith(("super_agent/", "tests/", "scripts/", "config/")):
            checks.add("related")
        else:
            checks.add("fallback")
    if docs:
        checks.add("docs")
    return checks, docs


def imports_changed_module(path, changed):
    """Parse imports without executing code from the proposed change."""
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except (SyntaxError, ValueError):
        return True  # let unittest surface a collection error
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base in changed or any(f"{base}.{item.name}" in changed for item in node.names):
                return True
        elif isinstance(node, ast.Import) and any(item.name in changed for item in node.names):
            return True
    return False


def related_tests(paths, prefix, checks):
    tests = ROOT / "tests"
    available = {p.stem: p for p in tests.glob("test*.py") if p.stem.isidentifier()}
    result = set(FALLBACK) if "fallback" in checks else set()
    if "frontend" in checks:
        result.update(("test_sidebar_api", "test_delivery", "test_launch", "test_direct_answers"))
    if checks & {"install", "services"}:
        result.update(("test_launch", "test_push_guard", "test_sandbox_pipe_recovery"))
    changed = set()
    for path in paths or ():
        if path.startswith(prefix):
            name = path[len(prefix):]
        elif path.startswith((".github/workflows/", ".github/actions/")):
            name = path
        else:
            continue
        if name == "docs/internal-http-routes.md":
            result.add("test_fastapi")
        if name.lower().endswith(".md") or name.startswith(".plan/"):
            continue
        for patterns, modules in FEATURES:
            if any(fnmatchcase(name, pattern) for pattern in patterns.split()):
                result.update("test_" + module for module in modules.split())
        if not name.endswith(".py"):
            continue
        stem = Path(name).stem
        if name.startswith("tests/") and stem.startswith("test"):
            result.add(stem)
            continue
        result.update(("test_" + stem, "test_tool_" + stem))
        # The shared entry points occur in most tests. Their coverage is explicit above.
        if name not in {"super_agent/core.py", "super_agent/config.py", "super_agent/bootstrap/application.py"}:
            changed.add(name.removesuffix(".py").replace("/", "."))
            if name.startswith("tests/"):
                changed.add(stem)
    if changed:
        result.update(module for module, path in available.items() if imports_changed_module(path, changed))
    if "related" in checks and not result.intersection(available):
        result.update(FALLBACK)
    return sorted(result.intersection(available).difference(QUICK))


def plan(event, paths, prefix=""):
    full = event in {"schedule", "workflow_dispatch"}
    if full:
        checks, docs = {"install", "docker", "frontend", "services"}, []
        matrix = [{"os": os_name, "python": version, "scope": "full"}
                  for os_name in ("ubuntu-latest", "windows-latest") for version in ("3.10", "3.12")]
        related = []
    else:
        checks, docs = select(paths, prefix)
        matrix = [{"os": "ubuntu-latest", "python": "3.12", "scope": "quick"}]
        if "services" in checks:
            matrix.append({"os": "windows-latest", "python": "3.12", "scope": "services"})
        related = related_tests(paths, prefix, checks)
    return checks, docs, {"include": matrix}, related


def check_links(root, docs):
    """Check repository-local Markdown links and images without external HTTP requests."""
    from markdown_it import MarkdownIt

    parser = MarkdownIt("commonmark").enable("table")
    errors = []
    for name in docs:
        source = root / name
        if not source.exists():  # deleted or renamed
            continue
        if not source.resolve().is_relative_to(root) or not source.is_file():
            errors.append((name, "invalid source"))
            continue
        for token in parser.parse(source.read_text(encoding="utf-8-sig")):
            for item in token.children or []:
                if item.type not in {"link_open", "image"}:
                    continue
                href = item.attrGet("href" if item.type == "link_open" else "src")
                url = urlsplit(href)
                if url.netloc or url.scheme or not url.path:
                    continue
                path = unquote(url.path)
                base = root if path.startswith("/") else source.parent
                target = (base / path.lstrip("/")).resolve()
                if not target.is_relative_to(root) or not target.exists():
                    errors.append((name, href))
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--links", action="store_true")
    args = parser.parse_args()
    prefix = os.fsdecode(git("rev-parse", "--show-prefix")).rstrip("\n")
    event = os.environ["GITHUB_EVENT_NAME"]
    paths = None if event in {"schedule", "workflow_dispatch"} else changed_paths()
    checks, docs, matrix, related = plan(event, paths, prefix)
    if args.links:
        root = Path(os.fsdecode(git("rev-parse", "--show-toplevel")).strip()).resolve()
        errors = check_links(root, docs)
        for name, link in errors:
            print("Broken local link", ascii(name), ascii(link), file=sys.stderr)
        return int(bool(errors))
    print("Regression jobs:", matrix["include"])
    if "fallback" in checks:
        print("No usable baseline or unknown path. Adding representative integration tests.")
    print("Related tests:", ", ".join(related) or "none")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("matrix=" + json.dumps(matrix), file=output)
        print("related=" + json.dumps(related), file=output)
        for check in ("frontend", "docker", "install", "docs"):
            print(f"{check}={str(check in checks).lower()}", file=output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
