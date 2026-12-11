"""Exercise the actual pre-push hook against disposable local repositories."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from scripts.check_secrets import inspect_content, safe_path


ROOT = Path(__file__).resolve().parent.parent


class PushGuardTests(unittest.TestCase):
    def run_git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)

    def commit(self, repo, name):
        self.assertEqual(self.run_git(repo, "add", ".").returncode, 0)
        self.assertEqual(self.run_git(repo, "commit", "-m", name).returncode, 0)

    def prepare(self, directory):
        repo = directory / "repo"
        repo.mkdir()
        self.assertEqual(self.run_git(repo, "init", "-b", "main").returncode, 0)
        self.run_git(repo, "config", "user.name", "Guard Test")
        self.run_git(repo, "config", "user.email", "guard@example.invalid")
        (repo / "scripts").mkdir()
        shutil.copy2(ROOT / "scripts/check_secrets.py", repo / "scripts/check_secrets.py")
        (repo / "README.md").write_text("Clean publication\n")
        self.commit(repo, "initial")
        remote = directory / "remote.git"
        self.assertEqual(subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True).returncode, 0)
        self.run_git(repo, "remote", "add", "origin", str(remote))
        secrets = directory / "local"
        secrets.mkdir()
        result = subprocess.run([
            sys.executable, str(ROOT / "scripts/install_push_guard.py"),
            "--repo", str(repo), "--secrets-dir", str(secrets),
        ], capture_output=True)
        self.assertEqual(result.returncode, 0)
        return repo, remote, secrets

    def test_actual_hook_blocks_removed_historical_secret_without_printing_it(self):
        with TemporaryDirectory(prefix="sa-push-guard-") as tmp:
            repo, remote, _ = self.prepare(Path(tmp))
            self.assertEqual(self.run_git(repo, "push", "origin", "main").returncode, 0)
            before = self.run_git(remote, "rev-parse", "refs/heads/main").stdout
            secret = "sk-" + "aB9" * 12
            path = repo / "settings.txt"
            path.write_text(secret)
            self.commit(repo, "accidental secret")
            path.unlink()
            self.commit(repo, "remove file")
            result = self.run_git(repo, "push", "origin", "main")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"SECRET CHECK BLOCKED", result.stderr)
            self.assertNotIn(secret.encode(), result.stderr + result.stdout)
            self.assertEqual(self.run_git(remote, "rev-parse", "refs/heads/main").stdout, before)

    def test_known_local_value_and_staged_local_config_block(self):
        with TemporaryDirectory(prefix="sa-push-known-") as tmp:
            repo, _, secrets = self.prepare(Path(tmp))
            secret = "custom-" + "B7z" * 10
            (secrets / ".env.local").write_text("SERVICE_API_KEY=" + secret)
            (repo / "notes.txt").write_text(secret)
            self.run_git(repo, "add", "notes.txt")
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/check_secrets.py"), "--repo", str(repo),
            ], capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"known-local-credential", result.stderr)
            self.assertNotIn(secret.encode(), result.stderr + result.stdout)
            (repo / "notes.txt").write_text("clean")
            (repo / "config.local.json").write_text("{}")
            self.run_git(repo, "add", ".")
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/check_secrets.py"), "--repo", str(repo),
            ], capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"local-credential-file", result.stderr)

    def test_fixture_exception_is_scoped_and_never_overrides_known_values(self):
        fixture = b"ghp_" + b"1234567890abcdefghij1234567890"
        self.assertEqual(inspect_content("tests/test_context_organization.py", fixture, set()), [])
        self.assertTrue(inspect_content("notes.txt", fixture, set()))
        self.assertTrue(inspect_content("tests/test_context_organization.py", fixture, {fixture}))
        self.assertNotIn(fixture.decode(), safe_path("notes/" + fixture.decode(), set()))
        self.assertNotIn(fixture.decode(), safe_path("notes/" + fixture.decode(), {fixture}))

    def test_both_preflight_stops_before_any_network_push(self):
        with TemporaryDirectory(prefix="sa-dual-guard-") as tmp:
            directory = Path(tmp)
            private = directory / "private"
            public = directory / "public"
            private.mkdir()
            public.mkdir()
            repo1, _, secrets = self.prepare(private)
            repo2, _, _ = self.prepare(public)
            self.run_git(repo1, "remote", "set-url", "origin", "https://github.com/jack-people/Agent.git")
            self.run_git(repo2, "remote", "set-url", "origin", "https://github.com/jack-people/Super-Agent.git")
            (repo2 / "blocked.txt").write_text("sk-" + "B9q" * 12)
            self.commit(repo2, "blocked publication")
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/push_both.py"),
                "--private", str(repo1), "--public", str(repo2), "--secrets-dir", str(secrets),
            ], capture_output=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"SECRET CHECK BLOCKED", result.stderr)
            self.assertNotIn(b"To https://", result.stderr)

    def test_inspection_failure_is_closed_and_does_not_echo_local_values(self):
        with TemporaryDirectory(prefix="sa-guard-failure-") as tmp:
            repo, _, secrets = self.prepare(Path(tmp))
            secret = "private-" + "F9x" * 12
            (secrets / "config.local.json").write_text('{"api_key":"' + secret)
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/check_secrets.py"), "--repo", str(repo),
            ], capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(secret.encode(), result.stderr + result.stdout)

    def test_commit_message_and_filename_are_checked_and_redacted(self):
        with TemporaryDirectory(prefix="sa-guard-metadata-") as tmp:
            repo, _, _ = self.prepare(Path(tmp))
            secret = "sk-" + "T8v" * 12
            self.run_git(repo, "commit", "--allow-empty", "-m", secret)
            (repo / (secret + ".txt")).write_text("empty credential content")
            self.run_git(repo, "add", ".")
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/check_secrets.py"), "--repo", str(repo),
            ], capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"<commit-metadata>", result.stderr)
            self.assertIn(b"path-api-key", result.stderr)
            self.assertNotIn(secret.encode(), result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
