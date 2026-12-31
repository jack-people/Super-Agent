"""Prepare a fixed snapshot and Playwright unittest for a V2 dashboard_dom case."""
from pathlib import Path, PurePosixPath
import re

from .acceptance import excerpt
from .browser_runner import static_path
from .verification_environment import toolkit
from .probe_session import StepProbes as StepProbes
from .probe_session import blocked_reason as blocked_reason

BROWSER_IMAGE = "super-agent-web-checks:browser-1"
PROMPT = """
The host starts Chromium on a fresh offline copy at https://project.invalid/<entry>.
Use verify(page) or unittest with self.page. A synchronous Playwright Page is already loaded
with touch enabled, 1280x800. You decide setup, selectors, measurements, timing, grouping,
helpers and assertions. Use real browser inputs whenever required. Respect all original
preconditions, identities, repetitions and evidence. Do not fabricate states or results.
Only require what the approved case and criterion specify. Raise on failure and log concise
observations. Do not print secrets, source or image bytes. External network is disabled.
The optional unittest helper self.use_virtual_time() reloads with time paused before inputs.
You may use the native Playwright clock or real time as appropriate to the approved standard.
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
    else:
        source = toolkit() + source
    if scene:
        source = "REQUIRED_SCENE = " + repr(scene) + "\n" + source
    return ["python", "-I", "-B", "-c", source, entry, mode]


def validate_probe(code):
    """Check loadability only. Execution supplies evidence for the original criteria."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("invalid browser test")
    compile(code, "<browser-test>", "exec")
