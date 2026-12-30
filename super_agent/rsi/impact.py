"""Conservative impact floors. Only the finite, data-only L1 template is executable in R6."""
from pathlib import PurePosixPath

from ..domain.errors import UserError
from ..governance.boundary import PROTECTED as GOVERNED_SETTINGS

TARGET = "examples/rsi/batching-candidate.json"
REPOSITORY = "rsi/isolated"
POLICY = "offline-v1"
PERMISSIONS = ("workspace.read", "workspace.write", "checks.run")
PROTECTED = ("rsi/", "governance/", "mandates", "permissions", "auth", "verif", "review", "approval", "probe",
             "execution_book", "budget", "ledger", "migrat", "sandbox", "audit", "credential", "secret",
             "lease", "publish", "release", "schema", "dispatch", "execution_binding", "evidence")
DEPENDENTS = {
    "batching_wait_ms": ("batch_collector",),
    "batch_collector": ("router",),
    "router": ("shared_tasks", "watchdog"),
    "model_roles": ("router", "worker", "verifier"),
    "verifier": ("delivery",),
    "delivery": ("shared_tasks",),
}


def assess(paths=(), *, keys=(), isolated=False, predicted=0, previous=0, local=False, irreversible=False):
    if any(type(n) is not int or not 0 <= n <= 4 for n in (predicted, previous)):
        raise UserError("无效影响等级")
    paths, keys = tuple(paths), tuple(keys)
    reasons, unknown, chains = [], [], []
    level = max(predicted, previous)
    for path in paths:
        if not isinstance(path, str):
            raise UserError("无效目标路径")
        parts = PurePosixPath(path).parts
        if (not parts or PurePosixPath(path).is_absolute() or ".." in parts or ":" in path
                or "\\" in path or str(PurePosixPath(path)) != path or any(p.endswith((" ", ".")) for p in parts)):
            raise UserError("无效目标路径")
        if path == TARGET and isolated:
            floor = 1
        elif any(term in path.casefold() for term in PROTECTED):
            floor = 4
        elif path.startswith("skills/") and local:
            floor = 2
        elif path.startswith(("super_agent/", "web/")):
            floor = 3
        else:
            unknown.append(path)
            floor = 3
        level = max(level, floor)
        reasons.append([path, floor])
    for key in keys:
        if key not in DEPENDENTS:
            unknown.append(key)
        governed = key.casefold() in GOVERNED_SETTINGS or any(term in key.casefold() for term in PROTECTED)
        level = max(level, 4 if governed else 3)
        queue = [[key]]
        seen = set()
        while queue:
            chain = queue.pop(0)
            if chain[-1] in seen:
                continue
            seen.add(chain[-1])
            chains.append(chain)
            queue.extend(chain + [child] for child in DEPENDENTS.get(chain[-1], ()))
    if irreversible:
        level = 4
    action = "deny" if unknown or level == 4 else ("observe" if not level else "require_review")
    return dict(level=level, reasons=reasons, chains=chains, unknown=unknown, action=action,
                rollback="discard_copy" if isolated else "review_required", policy=POLICY)


def scope(files, baseline):
    changed = sorted(p for p in set(files) | set(baseline) if files.get(p) != baseline.get(p))
    actual = assess(changed, isolated=True)
    if TARGET in baseline or changed != [TARGET] or TARGET not in files or actual["level"] != 1:
        raise UserError("G2 拒绝未授权差异")
    return actual
