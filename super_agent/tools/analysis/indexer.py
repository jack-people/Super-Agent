"""Runs inside the task sandbox via python -c. Never imports the user's project."""
import ast
import hashlib
import json
import os
from pathlib import Path
import sys

SKIP = {".git", "node_modules", "venv", ".venv", "__pycache__", ".tox", "dist", "build",
        ".idea", ".pytest_cache", ".mypy_cache", ".next", ".svn", ".hg"}
EXTENSIONS = {".py", ".pyi", ".js", ".jsx", ".ts", ".tsx"}


def python_symbols(raw):
    tree = ast.parse(raw)
    items = []
    owners = {child: parent.name for parent in ast.walk(tree) if isinstance(parent, ast.ClassDef)
              for child in parent.body}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(base) for base in node.bases)
            items.append((node.name, node.lineno, ("class " + node.name + ("(" + bases + ")" if bases else ""))[:180]))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            if node in owners:
                prefix += owners[node] + "."
            signature = prefix + node.name + "(" + ast.unparse(node.args) + ")"
            if node.returns:
                signature += " -> " + ast.unparse(node.returns)
            items.append((node.name, node.lineno, signature[:180]))
    return sorted(items, key=lambda item: item[1])


def js_symbols(raw, suffix):
    from tree_sitter import Language, Parser
    if suffix in (".js", ".jsx"):
        from tree_sitter_javascript import language
    elif suffix == ".tsx":
        from tree_sitter_typescript import language_tsx as language
    else:
        from tree_sitter_typescript import language_typescript as language
    root = Parser(Language(language())).parse(raw).root_node
    if root.has_error:
        raise SyntaxError()
    pending, items = [root], []
    while pending:
        node = pending.pop()
        pending.extend(reversed(node.named_children))
        if node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            if not value or value.type not in ("arrow_function", "function_expression"):
                continue
        elif node.type not in ("function_declaration", "class_declaration", "method_definition",
                               "interface_declaration", "type_alias_declaration"):
            continue
        name = node.child_by_field_name("name")
        if name:
            body = node.child_by_field_name("body")
            end = min(node.start_byte + 180, body.start_byte if body else node.end_byte)
            signature = raw[node.start_byte:end].decode("utf8", "replace").split("=>")[0].strip()
            items.append((name.text.decode(), node.start_point.row + 1, signature))
    return items


def scan(target, known):
    root = Path.cwd().resolve()
    base = root / target
    if (not base.is_relative_to(root) or base.resolve() != base or
            any(p.casefold() in SKIP for p in Path(target).parts)):
        raise ValueError("Invalid source path")
    if not base.exists():
        raise ValueError("Source path not found")
    def candidates():
        if base.is_file():
            yield base
            return
        for parent, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d.casefold() not in SKIP and not (Path(parent)/d).is_symlink())
            for name in sorted(names):
                if Path(name).suffix in EXTENSIONS:
                    yield Path(parent) / name

    files, skipped, count, total = {}, [], 0, 0
    for path in candidates():
        rel = path.relative_to(root).as_posix()
        if len(files) + len(skipped) >= 256 or count >= 1500 or total >= 12000000:
            skipped.append(["*", "scan limit"])
            break
        try:
            if path.suffix not in EXTENSIONS or path.is_symlink() or not path.is_file():
                skipped.append([rel, "unsupported or linked file"])
                continue
            if path.stat().st_size > 500000:
                skipped.append([rel, "file too large"])
                continue
            raw = path.read_bytes()
            total += len(raw)
            key = path.suffix + ":" + hashlib.sha256(raw).hexdigest()
            rows = None
            if key not in known:
                rows = python_symbols(raw) if path.suffix in (".py", ".pyi") else js_symbols(raw, path.suffix)
                if len(rows) > 300:
                    skipped.append([rel, "symbol limit"])
                rows = rows[:300]
                count += len(rows)
            files[rel] = [key, rows]
        except ImportError:
            skipped.append([rel, "Tree-sitter or language grammar unavailable"])
        except Exception as exc:
            skipped.append([rel, type(exc).__name__])
    return {"files": files, "skipped": skipped}


if __name__ == "__main__":
    try:
        print(json.dumps(scan(sys.argv[1], set(json.loads(sys.argv[2])))))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
