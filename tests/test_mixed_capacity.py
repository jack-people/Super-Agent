"""Fast checks of mixed workload accounting, isolation and safety boundaries."""
import base64
from copy import deepcopy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.config import Config
from super_agent.runtime.executors import ConfiguredProcessExecutor
from super_agent.runtime.tool_artifacts import ToolArtifacts
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore
from tests.capacity_drill import COUNTERS, verify
from tests.capacity_report import table
from tests.mixed_capacity import breakdown, history, reject_counts
from tests.p1_test_paths import cleanup_temporary_directory
from tests.test_capacity_drill import fixture


class Accounting(unittest.TestCase):
    def test_expected_terminal_is_per_receipt(self):
        rows = [fixture(1), dict(fixture(2), state="inspection_completed")]
        verify(rows, ["2", "1"], True, {"1": "ready_for_review", "2": "inspection_completed"})
        with self.assertRaises(AssertionError):
            verify(rows, ["1", "2"], True)
        self.assertEqual(breakdown(rows, {"1": "edit", "2": "read"})["edit"]["execution"]["p95"], 250)

    def test_every_rejection_has_one_reason(self):
        metric = dict.fromkeys(COUNTERS, 0)
        metric["rejections"] = dict(concurrency_rejections_client=1)
        self.assertEqual(reject_counts({"api": metric}, [(429,), (202,)]), metric["rejections"])
        with self.assertRaises(AssertionError):
            reject_counts({"api": metric}, [(202,)])
        metric["lock_timeouts"] = 1
        with self.assertRaises(AssertionError):
            reject_counts({"api": metric}, [(429,)])

    def test_report_rejects_partial_windows_or_retention_drift(self):
        groups = breakdown([dict(fixture(1))], {"1": "edit"})
        query = dict(scenario="reads", reasons={}, latency_ms={"p95": 30}, status={"200": 32})
        records = [dict(scenario="environment"), dict(scenario="history", seconds=1, rate=1,
                   slots=1, projects=1, spikes=False),
                   dict(scenario="mixed", seconds=1, rate=1, workers=1, status={"202": 1},
                        depth=[dict(queued=0, active_projects=1)], latency_ms={"p95": 30}, kinds=groups,
                        projects=groups, processes={"worker1": dict(requests_num=1, statements=4,
                        worktree_ms={"n": 1, "p95": 2}, cpu_s=1, peak_mib=45, requests_queued=0,
                        acquire_ms={"p95": 2})}, reasons={}, drain_s=1, export_wait_s=0, delivered_per_s=0.5),
                   dict(query, same=True), dict(query, same=False),
                   dict(scenario="retention", counts={"protected": 1}, logical_bytes={"snapshots": 100},
                        linked=1, branches=1, per_retained_bytes=30, tail_s=1),
                   dict(scenario="passed", tasks=1)]
        self.assertIn("kind-edit 1", "\n".join(table(records)))
        self.assertIn("protected reclaimed", "\n".join(table(records)))
        for marker in ("failed", "passed"):
            with self.assertRaises(ValueError):
                list(table(records[:-1] + [dict(scenario=marker), records[-1]]))
        archived = deepcopy(records)
        archived[1]["archive"] = True
        archived[5].update(counts={"retained": 1}, logical_bytes={"unique_files": 40, "snapshots": 12})
        archived.insert(-1, dict(scenario="recovery", restored=1, projects_with_edits=1,
                                 restore_ms={"p95": 5}, copy_bytes=100))
        self.assertIn("restored restore_p95_ms", "\n".join(table(archived)))
        self.assertIn("retained reclaimed", "\n".join(table(archived)))
        for fault in ("no-project", "extra-tree", "partial-series", "negative-usage", "wrong-size"):
            with self.subTest(fault=fault):
                broken = deepcopy(archived)
                if fault == "no-project":
                    broken[-2]["projects_with_edits"] = 0
                    broken[5].update(linked=0, branches=0, counts={"reclaimed": 1})
                elif fault == "extra-tree":
                    broken[5]["counts"]["removing"] = 1
                else:
                    broken[1]["storage_sampling"] = True
                    if fault != "partial-series":
                        broken.insert(2, dict(scenario="checkpoint", second=1,
                                              archive_bytes=-1 if fault == "negative-usage" else 53,
                                              manifests=1))
                with self.assertRaises(ValueError):
                    list(table(broken))
        sampled = deepcopy(archived)
        sampled[1]["storage_sampling"] = True
        sampled.insert(2, dict(scenario="checkpoint", second=1, archive_bytes=52, manifests=1))
        self.assertIn("archive_samples", "\n".join(table(sampled)))
        archived[-2]["restored"] = 0
        with self.assertRaises(ValueError):
            list(table(archived))
        for index, change in ((1, dict(spikes=True)), (2, dict(depth=[])), (2, dict(kinds={})),
                              (3, dict(status={"200": 31, "429": 1})), (5, dict(linked=0)), (6, dict(tasks=2))):
            broken = deepcopy(records)
            broken[index].update(change)
            with self.assertRaises(ValueError):
                list(table(broken))

    def test_history_rejects_nonrepository_or_link_entries(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            with self.assertRaises(AssertionError):
                history(root)
            (root / ".git").mkdir()
            for entry in (b"120000 blob object 123\tlinked.py\0", b"160000 commit hash -\tlib.py\0",
                          b"100644 blob object 9\tcapacity_example.py\0"):
                with patch("tests.mixed_capacity.git", side_effect=[b"a" * 40, b"9", entry]), self.assertRaises(
                        AssertionError):
                    history(root)


class CostControls(unittest.TestCase):
    def test_manifest_path_and_actual_bytes_are_always_checked(self):
        with TemporaryDirectory() as d:
            artifacts = ToolArtifacts(d, lambda: None)
            data = dict(format=2, owner={"project_id": "sample"}, files={"a.py": base64.b64encode(b"pass")})
            with patch("super_agent.runtime.tool_artifacts.redact_sensitive_text", side_effect=lambda t, **kw: t) as screen:
                self.assertEqual(artifacts.entries(data), {"a.py": b"pass"})
                self.assertEqual(artifacts.entries(data), {"a.py": b"pass"})
                self.assertEqual(screen.call_count, 1)
                data["owner"]["project_id"] = "second"
                self.assertEqual(artifacts.entries(data), {"a.py": b"pass"})
                self.assertEqual(screen.call_count, 2)
                screen.side_effect = lambda t, **kw: "blocked"
                data["files"] = {"a.py": base64.b64encode(b"changed"), ".hidden.py": base64.b64encode(b"pass")}
                self.assertEqual(artifacts.entries(data), {})
                self.assertEqual(screen.call_count, 3)

    def test_clean_tree_skips_diff_and_untracked_setting_does_not_hide_changes(self):
        tmp = TemporaryDirectory()
        self.addCleanup(cleanup_temporary_directory, tmp)
        with self.subTest("git status respects explicit untracked inventory"):
            root = Path(tmp.name)
            repo = root / "src"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)

            def git(*args):
                subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
            git("config", "status.showUntrackedFiles", "no")
            executor = ConfiguredProcessExecutor(Config(workspace_root=str(repo), executor_command=("git",)))
            with patch("super_agent.runtime.executors.subprocess.run", wraps=subprocess.run) as run:
                self.assertEqual(executor._collect_git_changes(repo),
                                 {"changed_files": [], "diff_stat": "", "diff_preview": ""})
                self.assertEqual(run.call_count, 1)
            (repo / "new.py").write_bytes(b"pass")
            self.assertTrue(executor._collect_git_changes(repo)["changed_files"])
            store = WorkspaceSnapshotStore(root / "snapshots")
            with patch("super_agent.runtime.workspace_snapshot.subprocess.run", wraps=subprocess.run) as run:
                snapshot = store.capture(repo, "git", ticket_id="t", attempt=1)
                self.assertEqual(sum("status" in c.args[0] for c in run.call_args_list), 1)
            self.assertIn("new.py", store.manifest(snapshot["snapshot_id"])["files"])
