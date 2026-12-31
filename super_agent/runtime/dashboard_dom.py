"""Prepare a fixed snapshot and Playwright unittest for a V2 dashboard_dom case."""
import ast
from pathlib import Path, PurePosixPath
import re

from .acceptance import excerpt
from .browser_runner import static_path
from .probe_repair import TIMING_GUIDANCE
from .probe_session import StepProbes as StepProbes
from .probe_session import blocked_reason as blocked_reason

BROWSER_IMAGE = "super-agent-web-checks:browser-1"
PROMPT = """
This is a dashboard_dom case. The host starts Playwright Chromium in a fresh offline sandbox.
Write one unittest.TestCase class with exactly one test_ method. self.page is a ready synchronous
Playwright Page on the delivered entry at https://project.invalid/<entry>, touch enabled, 1280x800.
Use page = self.page, real locators and Playwright user input (click, fill, press, tap, etc.).
Establish every stated precondition in this same page before checking its outcome. Use the
delivered test helpers when authorized. Confirm the actual rendered outcome independently.
Assertions must follow from the approved case, its criterion or a necessary precondition.
Log incidental implementation details as diagnostics. Never assert optional UI states,
exact labels, pixel equality, timings or intermediate transitions the book does not require.
Use the exact approved accessible identities at the stage where they are required.
When a case calls for consecutive rounds, exercise all of them within one test. Use Locator.click()
or Locator.tap() for every specified button action in each round.
Check explicit and implicit roles in the supplied markup. For a shared role use the intended
element's stable unique ID or accessible name. Never choose by ordinal or by the expected result.
Use page.set_viewport_size and reload for other viewports. Use locator.bounding_box() and real
pointer input for canvas or SVG. Assert the approved observable results with self.assert* methods.
Wait for asynchronous changes via locators, not sleeps. Print concise observed values, no source,
secrets or image bytes. The runner records loaded modules. Resource Timing entries come from
Chromium even under virtual time. Use them to inspect URLs, and response.status or observable
behavior to verify success. A request alone cannot prove success. Never compare resource timings
to the virtual clock or call response.finished() on routed resources.
Do not launch or close browsers, start servers, navigate off origin, patch
handlers, change DOM to simulate success, read source or skip assertions. Only if the case requires
an API fixture, use page.route for that precise same-origin endpoint before reload. The delivered
UI must always execute. External network is disabled. Do not require unspecified text or styling.
""" + TIMING_GUIDANCE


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
                          r"长按|按住|按\s*(?:[上下左右、，,]*方向键|回车|空格|[上下左右]键|"
                          r"(?:[a-z0-9]|F\d{1,2}|Enter|Esc(?:ape)?|Space|Tab|Arrow(?:Up|Down|Left|Right))(?![a-z0-9]))|"
                          r"\b(click|tap|fill|type into|drag|press)\b", " ".join(case.get("actions", [])), re.I))


def command(entry, mode, *, scene=None):
    # Isolated Python excludes the submitted working tree from module resolution.
    source = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
                       for name in ("browser_targets.py", "browser_runner.py"))
    if mode == "contract":
        # The isolated image has no import of the host package. Ship the same validator.
        validator = Path(__file__).parents[1] / "application" / "scene.py"
        source = validator.read_text(encoding="utf-8") + "\n" + source
    if scene:
        source = "REQUIRED_SCENE = " + repr(scene) + "\n" + source
    return ["python", "-I", "-B", "-c", source, entry, mode]


def validate_probe(code):
    """Apply the same evidence requirements to new, repaired and replayed probes."""
    if not isinstance(code, str) or not code.strip():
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
