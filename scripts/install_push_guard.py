"""Install a managed pre-push guard without replacing unrelated hooks."""
import argparse
from pathlib import Path
import subprocess
import sys


def install(repo, secrets_dir=None):
    repo = repo.resolve(strict=True)
    command = ["git", "-C", str(repo)]
    configured = subprocess.run(command + ["config", "--get", "core.hooksPath"], capture_output=True, text=True)
    if configured.returncode not in (0, 1) or configured.stdout.strip():
        raise RuntimeError("Existing core.hooksPath requires manual integration.")
    path = subprocess.check_output(command + ["rev-parse", "--git-path", "hooks/pre-push"], text=True).strip()
    hook = Path(path)
    if not hook.is_absolute():
        hook = repo / hook
    project = Path(__file__).resolve().parent.parent
    source = (project / ".githooks/pre-push").read_bytes()
    marker = b"# Super-Agent managed secret guard"
    if hook.exists() and marker not in hook.read_bytes():
        raise RuntimeError("An existing pre-push hook requires manual integration.")
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_bytes(source)
    hook.chmod(hook.stat().st_mode | 0o111)
    subprocess.run(command + ["config", "superagent.python", sys.executable], check=True)
    if secrets_dir is not None:
        path = secrets_dir.resolve(strict=True)
        subprocess.run(command + ["config", "superagent.secretsDir", str(path)], check=True)
    print("Installed pre-push secret guard.")


def auto_install(project, secrets_dir=None):
    project = project.resolve(strict=True)
    if not any((directory / ".git").exists() for directory in (project, *project.parents)):
        print("Source archive detected. No Git checkout, so no push hook is needed.")
        return
    command = ["git", "-C", str(project)]
    root = Path(subprocess.check_output(command + ["rev-parse", "--show-toplevel"], text=True).strip())
    relative = project.relative_to(root)
    tracked = subprocess.run(["git", "-C", str(root),
        "ls-files", "--error-unmatch", "--",
        (relative / "scripts/check_secrets.py").as_posix(), (relative / ".githooks/pre-push").as_posix(),
    ], capture_output=True)
    if tracked.returncode:
        print("Source archive inside another checkout detected. Parent Git hooks were preserved.")
        return
    install(root, secrets_dir)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--secrets-dir", type=Path)
    parser.add_argument("--auto", action="store_true", help="detect the project checkout; skip source archives")
    args = parser.parse_args()
    try:
        if args.auto:
            auto_install(args.repo, args.secrets_dir)
        else:
            install(args.repo, args.secrets_dir)
    except Exception:
        print("Guard installation blocked. Check repository access and existing Git hook configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
