"""Standalone Playwright observations. Included in the isolated browser command."""
import ast
import json
import re
from pathlib import Path

_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")

# The alternate collector returns exactly the same ordered native resource
# names. Do not normalize arbitrary JS or turn requests into successful loads.
_RESOURCE_READ = re.compile(
    r"""(?:\(\s*\)\s*=>\s*)?(?:window\.)?performance\.getEntriesByType\(\s*['"]resource['"]\s*\)"""
    r"""\s*\.map\(\s*\(?\s*([a-zA-Z_]\w*)\s*\)?\s*=>\s*\1\.name\s*\)\s*;?""")


def resource_reads(source):
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "evaluate" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "page" and len(node.args) == 1 and not node.keywords
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                and _RESOURCE_READ.fullmatch(node.args[0].value.strip())):
            yield node


def native_resources(page):
    session = page.context.new_cdp_session(page)
    try:
        frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        world = session.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "resource-timing"})
        result = session.send("Runtime.evaluate", {
            "expression": "performance.getEntriesByType('resource').map(e => e.name)",
            "contextId": world["executionContextId"], "returnByValue": True,
        })
        return result["result"]["value"]
    finally:
        session.detach()


def resource_channel_unavailable(context, origin):
    """Calibrate on a known document. A product hiding its own evidence is not a tool fault."""
    control = context.new_page()
    try:
        url = origin + "/calibration/"
        control.route(url + "index.html", lambda route: route.fulfill(
            content_type="text/html", body='<link rel="stylesheet" href="check.css">'))
        control.route(url + "check.css", lambda route: route.fulfill(
            content_type="text/css", body="body { color: black }"))
        control.goto(url + "index.html", wait_until="load")
        return (control.evaluate("performance.getEntriesByType('resource').length") == 0
                and url + "check.css" in native_resources(control))
    finally:
        control.close()


def _bindings(source):
    # A read-only observation. Never infer an input target, a nested scope,
    # an ordinal, or a new expected value from a Playwright suggestion.
    tree = ast.parse(source)
    for node in ast.walk(tree):
        direct = isinstance(node, ast.Attribute) and node.attr == "inner_text"
        if not (direct or (isinstance(node, ast.Assign) and len(node.targets) == 1
                           and isinstance(node.targets[0], ast.Name))):
            continue
        call = node.value
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr == "get_by_role" and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "page" and not call.keywords and len(call.args) == 1
                and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
                and _ID.fullmatch(call.args[0].value)):
            continue
        if direct:
            yield call.args[0].value, call.args[0].value, [node.lineno], call
            continue
        name = node.targets[0].id
        uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == name]
        receivers = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                     and n.value in uses and n.attr in ("inner_text", "get_by_text")]
        if len(uses) != len(receivers) + 1:
            continue
        reads = [r.lineno for r in receivers if r.attr == "inner_text"]
        if reads:
            yield name, call.args[0].value, reads, call


def _candidates(page, role):
    group = page.get_by_role(role, include_hidden=True)
    data = group.evaluate_all("""els => els.map(e => [e.id, e.localName,
        e.getAttribute('role'), e.innerText])""")
    if not 2 <= len(data) <= 12 or len({r[0] for r in data}) != len(data):
        return {}
    for i, (name, *_) in enumerate(data):
        if (not _ID.fullmatch(name) or page.locator('#' + name).count() != 1
                or not group.nth(i).is_visible()):
            return {}
    return {name: fields for name, *fields in data}


def _unique_change(before, after, role, name):
    return (name in before and before.keys() == after.keys()
            and [key for key in before if before[key][1] == role] == [name]
            and all(before[k][:2] == after[k][:2] for k in before)
            and [k for k in before if before[k][2] != after[k][2]] == [name])


class ObservedRole:
    """Revalidate the target on replay, including after a page reload."""

    def __init__(self, page, role, name, events, originals, pending):
        self.page, self.role, self.name, self.events = page, role, name, events
        self.originals, self.pending = originals, pending
        self.locator = page.get_by_role(role).and_(page.locator("#" + name))

    def get_by_text(self, *args, **kwargs):
        return self.locator.get_by_text(*args, **kwargs)

    def inner_text(self, *args, **kwargs):
        # A load callback can still be collecting the new baseline when
        # Playwright returns control to the test. Never reuse an earlier one.
        if self.role not in self.originals:
            raise RuntimeError("Unverified observation identity: document baseline unavailable")
        initial, inputs, document = self.originals[self.role]
        # A fixture can change the display before the first input. This read
        # stays provisional until the same binding is read after a trusted
        # input in this document. A reload must not clear a pending read.
        key = (self, document)
        self.pending.add(key)
        interacted = len(self.events) > inputs
        current = _candidates(self.page, self.role)
        if (not _unique_change(initial, current, self.role, self.name)
                or self.locator.count() != 1 or not self.locator.is_visible()):
            raise RuntimeError("Unverified observation identity")
        value = self.locator.inner_text(*args, **kwargs)
        if (self.role not in self.originals or self.originals[self.role][2] is not document
                or value != current[self.name][2]):
            raise RuntimeError("Unverified observation identity: target changed during read")
        if interacted:
            self.pending.discard(key)
        return value


def target_observer(page, events):
    import hashlib
    source = Path("_sa_independent_case.py").read_text(encoding="utf-8")
    identity = hashlib.sha256(source.encode()).hexdigest()
    targets = list(_bindings(source))
    roles = {role for _, role, _, _ in targets}
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "observed_role" and len(node.args) == 2
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            roles.add(node.args[0].value)
    originals = {}
    document = None
    pending = set()
    ids = re.findall(r"""page\.locator\(['"]#([A-Za-z_]\w*)['"]\)""", source)
    initial_ids = set()

    def sample():
        nonlocal document
        originals.clear()
        initial_ids.clear()
        document = loading = object()
        inputs = len(events)
        if ids:
            found = page.locator("[id]").evaluate_all("els => els.map(e => e.id)")
            if loading is not document:
                return
            initial_ids.update(found)
        for role in roles:
            try:
                candidates = _candidates(page, role)
            except Exception:
                candidates = {}
            if loading is not document:
                return
            originals[role] = candidates, inputs, document

    if roles or ids:
        sample()
        page.on("load", sample)

    def diagnose(result, *, resource_gap=False):
        if (resource_gap and result.failures and not result.errors and not result.skipped
                and len(list(resource_reads(source))) == 1 and native_resources(page)):
            return dict(kind="resource_names", source=identity)
        if result.failures or not result.errors or result.skipped:
            return None
        errors = [s for _, s in result.errors]
        for name, role, lines, _ in targets:
            if role not in originals:
                continue
            before, count, loaded = originals[role]
            if all("strict mode violation" in s and
                   'get_by_role("' + role + '") resolved to ' in s and
                   any(f'_sa_independent_case.py", line {line},' in s for line in lines)
                   for s in errors):
                current = _candidates(page, role)
                for candidate in (name, role):
                    if loaded is document and _unique_change(before, current, role, candidate):
                        return dict(kind="role", name=name, role=role, target=candidate, source=identity,
                                    before_input=len(events) == count)
        # A stale ID can be restored only to a target already independently
        # addressed by this same test. Never redirect an existing target.
        for name in ids:
            if (name not in initial_ids and ids.count(name) == 1
                    and all("Timeout" in s and f'locator("#{name}")' in s for s in errors)
                    and not page.locator("#" + name).count()):
                visible = sorted(k for k in set(ids) & initial_ids if page.locator("#" + k).count() == 1
                                 and page.locator("#" + k).is_visible())
                return dict(kind="missing", name=name, visible=visible, source=identity)
        return None

    def bind(role, name):
        return ObservedRole(page, role, name, events, originals, pending)

    return diagnose, bind, pending
