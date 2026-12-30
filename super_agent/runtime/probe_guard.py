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
_SELECTORS = frozenset("locator get_by_test_id query_selector".split())
_INDIRECT = frozenset("eval exec compile setattr delattr __import__ patch Mock MagicMock "
                      "skipTest expectedFailure dispatch_event set_content add_init_script".split())


def _name(node):
    return getattr(node, "attr", getattr(node, "id", ""))


class _Selectors(ast.NodeTransformer):
    """Permit locator fixes without permitting edits to the measured result."""
    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SELECTORS:
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    arg.value = "<selector>"
        return node


@dataclass
class _Contract:
    tests: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    reads: set = field(default_factory=set)
    bindings: list = field(default_factory=list)
    sensitive: Counter = field(default_factory=Counter)


def _contract(source):
    tree = _Selectors().visit(ast.parse(source))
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
            if name.startswith("assert") or name in _INPUTS or name == "fail":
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
