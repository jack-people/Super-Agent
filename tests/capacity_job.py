"""Fixed isolated subprocess for the historical checkout drill. Never imports the checkout."""
import ast
import json
from pathlib import Path
import sys
import time

TARGET = "capacity_example.py"
INITIAL = b"def total(items):\n    return sum(price for price, quantity in items)\n"
CORRECTED = INITIAL.replace(b"sum(price for", b"sum(price * quantity for")
READ = "Check the report"
WRITE = "Implement quantity totals in the report"
LONG = "Implement quantity totals in the report with extended validation"


def main():
    prompt = sys.stdin.buffer.read().decode("utf-8").replace("\r\n", "\n")
    request = prompt.split("\n\n", 3)
    title = request[1] if len(request) > 1 else ""
    inspect = READ in title
    slow = LONG in title
    target = Path(TARGET)
    if not Path(".git").is_file() or target.is_symlink():
        raise ValueError("invalid checkout")
    if target.read_bytes().replace(b"\r\n", b"\n") != INITIAL:
        raise ValueError("unexpected fixture")
    if inspect == (WRITE in title):
        raise ValueError("unexpected instruction")
    if inspect != ("READ-ONLY task" in request[0]):
        raise ValueError("unexpected mandate")

    start = time.process_time()
    files = sorted(p for p in Path(".").rglob("*.py") if p != target)
    if not files:
        raise ValueError("expected Python sources")
    sample = files if slow else files[:12]
    functions = sum(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    for p in sample for n in ast.walk(ast.parse(p.read_bytes())))
    if not inspect:
        target.write_bytes(CORRECTED)
    # Only exercise the fixed, known fixture, never execute repository code.
    namespace = {}
    exec(compile(INITIAL if inspect else CORRECTED, TARGET, "exec"), namespace)
    for n in range(1, 101):
        if namespace["total"]([(n, 4), (1, 2)]) != (n + 1 if inspect else n * 4 + 2):
            raise ValueError("wrong totals")
    if slow:
        time.sleep(24)  # Hold a real subprocess across the default lease interval.
    print(json.dumps(dict(kind="read" if inspect else "long" if slow else "edit",
                          files=len(sample), functions=functions, checks=100, cpu_s=time.process_time() - start)))


if __name__ == "__main__":
    main()
