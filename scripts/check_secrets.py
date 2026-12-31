"""Fail-closed Git publication guard. Findings contain locations, never values."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


PATTERNS = {
    "api-key": re.compile(rb"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}"),
    "github-token": re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    "aws-access-id": re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "provider-token": re.compile(rb"\b(?:AIza[A-Za-z0-9_-]{35}|xox[baprs]-[A-Za-z0-9-]{20,}|sk_live_[A-Za-z0-9]{20,})"),
    "private-key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "feishu-webhook": re.compile(rb"https://open\.feishu\.cn/open-apis/bot/v2/hook/[a-fA-F0-9-]{25,}"),
    "credential-url": re.compile(rb"(?:postgres(?:ql)?|mysql|https?)://[^\s/@:]+:([^\s/@]{8,})@"),
    "literal-secret": re.compile(
        rb"(?i)[\"']?(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)[\"']?\s*[:=]\s*[\"']([A-Za-z0-9_+/=-]{24,})[\"']"
    ),
}
# Exact synthetic redaction fixtures, scoped to their existing test files.
# Any new exception requires explicit user review. Known local values always block.
FIXTURES = {
    "tests/test_context_organization.py": {"7e61d68fb9d949a5766d703d1bb2270985e67aa1cffe5a114d014a24c4d14360"},
    "tests/test_super_agent_v03.py": {"44eaa3ddb4d2b74745c8c8ead89ca1088593c08d401d64d134deece7f7f9d58f"},
}
SENSITIVE_NAME = re.compile(r"(?:key|token|secret|password)$", re.I)
PLACEHOLDER = re.compile(r"replace|example|placeholder|<[^>]+>", re.I)
BLOCKED_FILES = {"config.local.json", ".env", ".env.local", "id_rsa", "id_ed25519",
                 "model-library.json", "model-settings.json", "model-settings.pre-cli", "models_cache.json", "auth.json"}


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


def local_values(directory):
    environment = dict(os.environ)
    if os.name == "nt":
        import winreg
        for hive, path in (
            (winreg.HKEY_CURRENT_USER, "Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        ):
            try:
                with winreg.OpenKey(hive, path) as key:
                    for index in range(winreg.QueryInfoKey(key)[1]):
                        name, value, _ = winreg.EnumValue(key, index)
                        environment.setdefault(name, value)
            except FileNotFoundError:
                pass
    values = set()

    def add(name, value):
        if (SENSITIVE_NAME.search(name) and isinstance(value, str)
                and len(value) >= 8):
            values.add(value.encode("utf-8"))

    for name, value in environment.items():
        add(name, value)
    for name in (".env", ".env.local"):
        path = directory / name
        if path.exists():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if line.lstrip().startswith("#") or "=" not in line:
                    continue
                key, value = line.removeprefix("export ").split("=", 1)
                add(key.strip(), value.strip().strip("\"'"))

    def collect(data):
        if isinstance(data, dict):
            for key, value in data.items():
                add(key, value)
                collect(value)
        elif isinstance(data, list):
            for value in data:
                collect(value)

    path = directory / "config.local.json"
    if path.exists():
        collect(json.loads(path.read_text(encoding="utf-8-sig")))
    return values


def inspect_content(path, content, known):
    findings = []
    parts = path.replace("\\", "/").casefold().split("/")
    if (parts[-1] in BLOCKED_FILES or ".codex" in parts or "model-keys" in parts
            or (parts[-1].startswith(".env.") and not parts[-1].endswith(".example"))):
        findings.append((0, "local-credential-file"))
    for value in known:
        offset = content.find(value)
        if offset >= 0:
            findings.append((content[:offset].count(b"\n") + 1, "known-local-credential"))
    fixture_path = path.removeprefix("Super-Agent/")
    for kind, pattern in PATTERNS.items():
        for match in pattern.finditer(content):
            value = match.group(1) if match.lastindex else match.group()
            if kind in ("literal-secret", "credential-url") and PLACEHOLDER.search(value.decode("ascii", errors="ignore")):
                continue
            if hashlib.sha256(value).hexdigest() in FIXTURES.get(fixture_path, set()):
                continue
            findings.append((content[:match.start()].count(b"\n") + 1, kind))
    return sorted(set(findings))


def safe_path(path, known):
    value = path.encode("utf-8", errors="surrogateescape")
    for secret in sorted(known, key=len, reverse=True):
        value = value.replace(secret, b"[REDACTED]")
    for pattern in PATTERNS.values():
        value = pattern.sub(b"[REDACTED]", value)
    return value.decode("utf-8", errors="replace")


def scan(repo, revisions, staged=False, secrets_dir=None):
    if not revisions:
        return []
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise RuntimeError("Shallow history cannot be audited. Fetch complete history first.")
    if secrets_dir is None:
        settings = subprocess.run(
            ["git", "-C", str(repo), "config", "--get", "superagent.secretsDir"],
            capture_output=True, text=True, check=False,
        )
        if settings.returncode not in (0, 1):
            raise RuntimeError("Cannot read local guard configuration.")
        default_dir = repo / "Super-Agent" if (repo / "Super-Agent/scripts/check_secrets.py").is_file() else repo
        secrets_dir = Path(settings.stdout.strip()) if settings.returncode == 0 else default_dir
    secrets_dir = secrets_dir.resolve(strict=True)
    known = local_values(secrets_dir)
    objects = {}
    for revision in revisions:
        oid = git(repo, "rev-parse", "--verify", revision).decode().strip()
        objects.setdefault(oid, set()).add("<revision-metadata>")
    # Inspect every tree so reused blobs retain all historical filenames.
    for commit in git(repo, "rev-list", *revisions).splitlines():
        objects.setdefault(commit.decode(), set()).add("<commit-metadata>")
        for record in git(repo, "ls-tree", "-rz", "--full-tree", commit.decode()).split(b"\0"):
            if not record:
                continue
            metadata, name = record.split(b"\t", 1)
            _, kind, oid = metadata.split()
            if kind == b"blob":
                objects.setdefault(oid.decode(), set()).add(name.decode("utf-8", errors="surrogateescape"))
    if staged:
        for record in git(repo, "ls-files", "--stage", "-z").split(b"\0"):
            if not record:
                continue
            metadata, name = record.split(b"\t", 1)
            _, oid, stage = metadata.split()
            if stage != b"0":
                raise RuntimeError("Resolve index conflicts before publication.")
            objects.setdefault(oid.decode(), set()).add(name.decode("utf-8", errors="surrogateescape"))
    findings = []
    process = subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        for oid, paths in objects.items():
            process.stdin.write((oid + "\n").encode())
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[0].decode() != oid:
                raise RuntimeError("Cannot inspect a Git object.")
            size = int(header[2])
            content = process.stdout.read(size)
            if len(content) != size or process.stdout.read(1) != b"\n":
                raise RuntimeError("Incomplete Git object read.")
            if header[1] not in (b"blob", b"commit", b"tag"):
                continue
            for path in sorted(paths):
                for line, kind in inspect_content(path, content, known):
                    findings.append({"file": safe_path(path, known), "line": line, "kind": kind, "object": oid[:12]})
                for _, kind in inspect_content(path, path.encode("utf-8", errors="surrogateescape"), known):
                    findings.append({"file": safe_path(path, known), "line": 0, "kind": "path-" + kind, "object": oid[:12]})
    finally:
        process.stdin.close()
        process.stdout.close()
        process.wait()
    if process.returncode:
        raise RuntimeError("Git object inspection failed.")
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--secrets-dir", type=Path)
    parser.add_argument("--pre-push", action="store_true")
    args = parser.parse_args()
    try:
        repo = Path(git(args.repo, "rev-parse", "--show-toplevel").decode().strip())
        revisions = ["HEAD"]
        if args.pre_push:
            revisions = []
            for line in sys.stdin:
                fields = line.split()
                if len(fields) != 4:
                    raise RuntimeError("Invalid pre-push update input.")
                if set(fields[1]) != {"0"}:
                    revisions.append(fields[1])
        findings = scan(repo, revisions, staged=not args.pre_push, secrets_dir=args.secrets_dir)
        if findings:
            print("SECRET CHECK BLOCKED PUSH. Notify the user and remove the credential from outgoing history.", file=sys.stderr)
            for finding in findings:
                print(json.dumps(finding, ensure_ascii=True), file=sys.stderr)
            return 1
        print("PASS secret check: outgoing history and requested index inspected.")
        return 0
    except Exception:
        # Parsing and OS exceptions can embed credential values. Keep diagnostics generic.
        print("SECRET CHECK FAILED. Push blocked. Check complete history, local configuration and Git access.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
