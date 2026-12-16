"""Select checks from Git's complete change list, including both sides of moves."""
import argparse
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


def select(paths, prefix=""):
    checks, docs = set(), []
    if paths is None:
        return {"full", "docker"}, docs
    for path in paths:
        if path.startswith(".github/workflows/") or path.startswith(".github/actions/"):
            checks.add("full")
            continue
        if not path.startswith(prefix):
            # Other projects share the private repository.
            if path.lower().endswith(".md") and "/" not in path:
                docs.append(path)
            continue
        name = path[len(prefix):]
        if name == "Pending.md" or name.startswith(".plan/"):
            continue
        if name.lower().endswith(".md"):
            docs.append(path)
        elif name.startswith("web/") or name == "tests/test_dashboard.cjs":
            checks.add("frontend")
        elif name.startswith(("docker/", "compose.", "Dockerfile")) or name == ".dockerignore":
            checks.add("docker")
        elif name in {"install.ps1", "install.sh", "MANIFEST.in", "scripts/runtime-python.ps1"}:
            checks.update({"install", "docker"})
        else:
            checks.add("full")
    if "full" in checks:
        checks = {"full", "docker"}
    if docs:
        checks.add("docs")
    return checks, docs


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
    checks, docs = select(changed_paths(), prefix)
    if args.links:
        root = Path(os.fsdecode(git("rev-parse", "--show-toplevel")).strip()).resolve()
        errors = check_links(root, docs)
        for name, link in errors:
            print("Broken local link", ascii(name), ascii(link), file=sys.stderr)
        return int(bool(errors))
    print("Selected checks:", ", ".join(sorted(checks)) or "secrets only")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for check in ("full", "frontend", "docker", "install", "docs"):
            print(f"{check}={str(check in checks).lower()}", file=output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
