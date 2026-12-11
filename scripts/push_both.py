"""Audit both repositories before pushing either configured upstream."""
import argparse
from pathlib import Path
import subprocess
import sys

from check_secrets import git, scan
from install_push_guard import install


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, required=True, dest="private_repo")
    parser.add_argument("--public", type=Path, required=True, dest="public_repo")
    parser.add_argument("--secrets-dir", type=Path, required=True)
    args = parser.parse_args()
    repositories = (
        (args.private_repo, "https://github.com/jack-people/Agent.git"),
        (args.public_repo, "https://github.com/jack-people/Super-Agent.git"),
    )
    try:
        branches = []
        for repo, expected in repositories:
            if git(repo, "remote", "get-url", "--push", "--all", "origin").decode().splitlines() != [expected]:
                raise RuntimeError("Unexpected upstream.")
            branch = git(repo, "branch", "--show-current").decode().strip()
            if not branch:
                raise RuntimeError("Detached HEAD.")
            branches.append(branch)
            install(repo, args.secrets_dir)
            findings = scan(repo.resolve(), ["HEAD"], staged=True, secrets_dir=args.secrets_dir)
            if findings:
                # Use the common CLI to print redacted locations.
                subprocess.run([
                    sys.executable, str(Path(__file__).with_name("check_secrets.py")),
                    "--repo", str(repo), "--secrets-dir", str(args.secrets_dir),
                ], check=False)
                raise RuntimeError("Secret check blocked publication.")
        if branches[0] != branches[1]:
            raise RuntimeError("Branches differ.")
        for repo, _ in repositories:
            subprocess.run(["git", "-C", str(repo), "push", "origin", f"HEAD:refs/heads/{branches[0]}"], check=True)
        print("Both repository pushes completed.")
        return 0
    except Exception:
        print("Dual-repository push stopped. Notify the user and resolve the guard, branch or upstream failure before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
