"""Conservative structural checks on edits to verifier-owned Python tests.

The approved book stays outside the patch format. These checks supplement the
sandbox and the independent verdict, and do not decide whether a test passed.
"""
import ast
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field


def script_id(source):
    return hashlib.sha256(ast.dump(ast.parse(source)).encode()).hexdigest()


_INPUTS = frozenset("click dblclick tap fill press type check uncheck select_option drag_to "
                    "hover insert_text press_sequentially down up move wheel".split())
_INDIRECT = frozenset("eval exec compile setattr delattr __import__ patch Mock MagicMock "
                      "skipTest expectedFailure dispatch_event set_content add_init_script".split())


def _name(node):
    return getattr(node, "attr", getattr(node, "id", ""))


def observed_repair(record):
    """The host constructs this single replacement. No model code is spliced in."""
    from .browser_targets import _bindings, resource_reads
    proof = record.get("target_evidence")
    source = record["test_code"]
    if (not isinstance(proof, dict) or proof.get("kind") not in ("role", "resource_names")
            or proof.get("source") != hashlib.sha256(source.encode()).hexdigest()):
        return None
    if proof["kind"] == "resource_names":
        reads = list(resource_reads(source))
        if len(reads) == 1:
            original = ast.get_source_segment(source, reads[0])
            if original and source.count(original) == 1:
                return source.replace(original, "self.resource_names()", 1)
        return None
    for name, role, _, call in _bindings(source):
        if name != proof.get("name") or role != proof.get("role"):
            continue
        original = ast.get_source_segment(source, call)
        target = proof.get("target", name)
        if original and source.count(original) == 1 and target in (name, role):
            return source.replace(original, f"self.observed_role({role!r}, {target!r})", 1)
    return None


def missing_target_repair(record, revised):
    """Permit only a failed, absent ID and a corroborating, live script target."""
    proof = record.get("target_evidence")
    src = record["test_code"]
    if (not isinstance(proof, dict) or proof.get("kind") != "missing"
            or not isinstance(proof.get("name"), str) or not isinstance(proof.get("visible"), list)
            or not all(isinstance(k, str) for k in proof["visible"])
            or proof["name"] in proof["visible"]
            or proof.get("source") != hashlib.sha256(src.encode()).hexdigest()):
        return False
    tree = ast.parse(src)

    def references(target):
        return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute) and n.func.attr == "locator"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "page"
                and len(n.args) == 1 and isinstance(n.args[0], ast.Constant)
                and n.args[0].value == "#" + target and not n.keywords]
    failed = references(proof["name"])
    if len(failed) != 1:
        return False
    call = failed[0]

    def purpose(node):
        for attr in ast.walk(tree):
            if isinstance(attr, ast.Attribute) and attr.value is node:
                if attr.attr in ("bounding_box", "click", "tap", "hover"):
                    return "pointer"
                return attr.attr
        return None

    usage = purpose(call)
    valid = [name for name in proof["visible"] if usage and
             any(purpose(node) == usage for node in references(name))]
    if len(valid) != 1:
        return False
    call.args[0].value = "#" + valid[0]
    return ast.dump(tree) == ast.dump(ast.parse(revised))


def fixture_edit_only(original, revised):
    """For V2 Python cases only allow literal setup arguments to change in place.

    Existing checks, control flow and reads are separately locked by preserves_checks.
    New code, patched helpers, masked returns and changed data flow are never setup.
    """
    def shape(source):
        tree = ast.parse(source)
        for stmt in ast.walk(tree):
            if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                continue
            call = stmt.value
            # A setup lookup on an inline literal container cannot consult or
            # change the product. Its return value must be discarded.
            if (isinstance(call.func, ast.Attribute) and call.func.attr == "index"
                    and isinstance(call.func.value, (ast.List, ast.Tuple))
                    and all(isinstance(v, ast.Constant) for v in call.func.value.elts)
                    and len(call.args) == 1 and isinstance(call.args[0], ast.Constant)
                    and not call.keywords):
                call.args[0].value = "<fixture lookup>"
                continue
            if not isinstance(call.func, ast.Name) or call.func.id in _INDIRECT | _INPUTS:
                continue
            for arg in [*call.args, *(kw.value for kw in call.keywords)]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    arg.value = "<fixture>"
        return ast.dump(tree)

    return shape(original) == shape(revised)


@dataclass
class _Contract:
    tests: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    reads: set = field(default_factory=set)
    bindings: list = field(default_factory=list)
    sensitive: Counter = field(default_factory=Counter)


def _contract(source):
    tree = ast.parse(source)
    result = _Contract()

    def protect(node, context):
        result.checks.append((context, ast.dump(node)))
        result.reads.update(_name(n) for n in ast.walk(node)
                            if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(n.ctx, ast.Load))

    def visit(node, context=(), in_test=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if isinstance(node, ast.ClassDef):
                result.tests.append((node.name, tuple(map(ast.dump, node.bases + node.decorator_list))))
            if node.name.startswith("test") or node.name in ("setUp", "tearDown"):
                result.tests.append((node.name, tuple(map(ast.dump, node.decorator_list))))
                in_test = True
            else:
                in_test = False
            if node.name.startswith("assert") or node.name in ("run", "fail", "__getattribute__"):
                result.sensitive[ast.dump(node)] += 1
            context += (node.name,)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {_name(t) for target in targets for t in ast.walk(target)
                     if isinstance(t, (ast.Attribute, ast.Name)) and isinstance(t.ctx, ast.Store)}
            result.bindings.append((names, context, node))
        if isinstance(node, ast.Call):
            name = _name(node.func)
            if name.startswith("assert") or name in _INPUTS or name in (
                    "fail", "run_for", "resume", "pause_at", "advance", "send"):
                protect(node, context)
            if name in _INDIRECT or name in ("evaluate", "evaluate_handle", "route", "add_script_tag"):
                result.sensitive[ast.dump(node)] += 1
        if isinstance(node, ast.Assert):
            protect(node, context)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.search(
                r"\b(?:assert\w*|expect)\b", node.value):
            protect(node, context)
        if in_test and isinstance(node, (ast.Return, ast.Continue, ast.Break, ast.Raise, ast.Yield, ast.YieldFrom)):
            result.sensitive[(context, ast.dump(node))] += 1
        if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.For, ast.AsyncFor, ast.Try, ast.With, ast.AsyncWith,
                             ast.BoolOp, ast.Lambda, ast.ListComp, ast.GeneratorExp, ast.Match)):
            # Bind each check to its controlling conditions, iteration count and
            # branch, so moving an assertion into dead code cannot preserve it.
            controls = [v for v in (getattr(node, "test", None), getattr(node, "iter", None),
                                     getattr(node, "target", None)) if v]
            header = tuple(map(ast.dump, controls))
            count = len(result.checks)
            for field, children in ast.iter_fields(node):
                for child in children if isinstance(children, list) else [children]:
                    if isinstance(child, ast.AST):
                        visit(child, context + ((type(node).__name__, header, field),), in_test)
            if len(result.checks) > count:
                result.reads.update(_name(n) for v in controls for n in ast.walk(v)
                                    if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(n.ctx, ast.Load))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, context, in_test)

    visit(tree)
    return result


def preserves_checks(original, revised):
    """Allow setup, selectors, waits and additional checks, never a weaker oracle."""
    old = _contract(original)
    new = _contract(revised)
    if not old.tests or not old.checks or old.tests != new.tests or new.sensitive - old.sensitive:
        return False
    remaining = iter(new.checks)
    if not all(item in remaining for item in old.checks):
        return False
    # Lock assignments feeding an existing check, including indirect constants.
    names = old.reads
    while True:
        prior = len(names)
        for written, _, node in old.bindings:
            if names & written:
                names.update(_name(n) for n in ast.walk(node)
                             if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(n.ctx, ast.Load))
        if len(names) == prior:
            break

    def protected_bindings(bindings):
        return [(scope, ast.dump(node)) for written, scope, node in bindings
                if names & written or any(name.startswith("assert") for name in written)]

    return protected_bindings(old.bindings) == protected_bindings(new.bindings)
