"""Prepare a fixed snapshot and Playwright unittest for a V2 dashboard_dom case."""
import ast
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import re

from .acceptance import excerpt
from .browser_runner import static_path
from .probe_repair import repair_probe

BROWSER_IMAGE = "super-agent-web-checks:browser-1"
PROMPT = """
This is a dashboard_dom case. The host starts Playwright Chromium in a fresh offline sandbox.
Write one unittest.TestCase class with exactly one test_ method. self.page is a ready synchronous
Playwright Page on the delivered entry at https://project.invalid/<entry>, touch enabled, 1280x800.
Use page = self.page, real locators and Playwright user input (click, fill, press, tap, etc.).
Use page.set_viewport_size and reload for other viewports. Use locator.bounding_box() and real
pointer input for canvas or SVG. Assert the approved observable results with self.assert* methods.
Wait for asynchronous changes via locators, not sleeps. Print concise observed values, no source,
secrets or image bytes. The runner records loaded modules. Check module requests via performance
resource entries or response.status after load, never call response.finished() on routed resources.
Do not launch or close browsers, start servers, navigate off origin, patch
handlers, change DOM to simulate success, read source or skip assertions. Only if the case requires
an API fixture, use page.route for that precise same-origin endpoint before reload. The delivered
UI must always execute. External network is disabled. Do not require unspecified text or styling.
"""


def entry_for(files, artifacts=()):
    pages = {p for p in files if static_path(p) and p.lower().endswith((".html", ".htm"))}
    explicit = [p for p in artifacts if p.lower().endswith((".html", ".htm"))]
    if explicit:
        # Never silently run the wrong page when an approved entry is missing.
        for path in explicit:
            if path not in pages:
                return None
        pages = set(explicit)
    for preferred in ("index.html", "web/index.html"):
        if preferred in pages:
            return preferred
    indexes = [p for p in pages if p.endswith("/index.html")]
    if len(indexes) == 1:
        return indexes[0]
    return next(iter(pages)) if len(pages) == 1 else None


def case_entry(files, plan, step, case_id):
    # Final and repair steps have synthetic artifact lists. Retain the original entry.
    original = next((s for s in plan.get("steps", []) if case_id in s["case_ids"]), None)
    source = original if original and (step.get("id") == "FINAL" or step.get("repair")) else step
    return entry_for(files, source.get("artifacts", ()))


def page_previews(files, entry):
    result = {}
    remaining = 20000
    folder = PurePosixPath(entry).parent
    paths = sorted((p for p in files if static_path(p) and p.endswith((".js", ".mjs", ".css"))),
                   key=lambda p: (PurePosixPath(p).parent != folder, p.endswith(".css"), p))
    for path in [entry, *paths[:16]]:
        if remaining <= 0:
            break
        if b"\0" in files[path][:8192]:
            continue
        text = excerpt(files[path].decode("utf-8", "replace"), 0)
        limit = min(remaining, 10000 if path == entry else 5000)
        if len(text) > limit:
            marker = "\n...[truncated]...\n"
            half = (limit - len(marker)) // 2
            text = text[:half] + marker + text[-half:] if half > 0 else text[:limit]
        result[path] = text
        remaining -= len(text)
    return result


def interaction(case):
    return bool(re.search(r"点击|单击|双击|轻触|点按|按下|键入|输入框中输入|拖动|拖拽|敲击|"
                          r"\b(click|tap|fill|type into|drag|press)\b", " ".join(case.get("actions", [])), re.I))


def command(entry, mode):
    # Isolated Python excludes the submitted working tree from module resolution.
    source = Path(__file__).with_name("browser_runner.py").read_text(encoding="utf-8")
    return ["python", "-I", "-B", "-c", source, entry, mode]


def validate_probe(code):
    """Apply the same evidence requirements to new, repaired and replayed probes."""
    if not isinstance(code, str) or len(code) > 12000:
        raise ValueError("invalid browser test")
    tree = ast.parse(code)
    methods = [node for cls in tree.body if isinstance(cls, ast.ClassDef)
               for node in cls.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test")]
    if len(methods) != 1:
        raise ValueError("expected one browser test")
    nodes = list(ast.walk(methods[0]))
    if not any(isinstance(node, ast.Attribute) and node.attr == "page"
               and isinstance(node.value, ast.Name) and node.value.id == "self" for node in nodes):
        raise ValueError("browser test must exercise self.page")
    if not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr.startswith("assert") and any(isinstance(v, (ast.Name, ast.Call))
               for a in node.args for v in ast.walk(a)) for node in nodes):
        raise ValueError("browser test requires an observable assertion")


@dataclass
class StepProbes:
    """Verifier-owned scripts for one approved task. No page state or verdicts cross runs."""

    scripts: dict = field(default_factory=dict)
    diagnosed: set = field(default_factory=set)

    def run(self, execute, code, generator, plan, case, criterion, files, entry, cancelled):
        key = "case:" + case["id"]
        self.scripts[key] = code
        row = execute(code)
        if cancelled() or row.get("cleanup_failed"):
            return row
        if row["status"] in ("error", "timeout"):
            row = execute(code)
            row["sandbox_retry"] = True
        if (cancelled() or key in self.diagnosed or row["status"] not in ("failed", "zero_tests")
                or row.get("cleanup_failed") or "pageerror:" in row["output"]):
            return row
        self.diagnosed.add(key)
        try:
            patch = repair_probe(generator(), plan, dict(criterion, case=case), page_previews(files, entry),
                                 row, row["actual"])
            if not patch or cancelled():
                return row
            fixed, reason = patch
            validate_probe(fixed)
        except Exception:
            return row
        self.scripts[key] = fixed
        revised = execute(fixed)
        revised["correction"] = reason
        revised["previous_status"] = row["status"]
        return revised


def blocked_reason(transitions):
    """Stop resubmissions that the worker cannot resolve by repeating an identical step."""
    current = transitions[-1]["evidence"]
    rows = [r for r in current.get("case_results", []) if r.get("profile") == "dashboard_dom"]
    if any(r.get("cleanup_failed") or r["status"] in ("denied", "dependency_missing") for r in rows):
        return "网页验收缺少授权、依赖或未完成沙箱清理"
    if not rows or len(transitions) < 2 or not current.get("snapshot_sha256"):
        return ""
    prior = transitions[-2]
    if prior["finalized"].get("ok"):
        return ""
    previous = prior["evidence"]
    if any(current.get(k) != previous.get(k) for k in ("step_id", "instruction_version", "snapshot_sha256")):
        return ""
    def failures(evidence):
        return {r["case_id"]: r["status"] for r in evidence.get("case_results", [])
                if r.get("profile") == "dashboard_dom" and r["status"] != "passed"}

    failed = failures(current)
    if failed and failed == failures(previous):
        return "网页用例 " + "、".join(sorted(failed)) + " 在相同快照上连续两次未通过，已停止重复提交"
    return ""
