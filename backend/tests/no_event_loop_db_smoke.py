"""Guard for BUG-003 (AUDIT_REPORT.md): no `async def` route may run database
work directly on the event loop.

Run from backend/:  python tests/no_event_loop_db_smoke.py

While an async handler waits on a pooled connection (or a slow query), every
other request in that uvicorn worker is frozen - the cause of the "server
busy" / pool-exhaustion incidents. Database work in an async route must go
through run_in_threadpool / asyncio.to_thread (or a nested def that is run
that way), or the route should be a plain `def` (FastAPI runs those in its
threadpool). This test parses every router and fails on any direct call.
"""

import ast
import glob
import os
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.chdir(BACKEND_DIR)
OFFLOADERS = {"run_in_threadpool", "asyncio.to_thread", "anyio.to_thread.run_sync"}
DB_DEPS = ("get_operational_db", "get_archive_db")


def offending_calls(fn):
    """DB calls in `fn` that are not inside an offloader call or a nested def."""
    skip = set()
    for node in ast.walk(fn):
        if node is not fn and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            skip.update(id(x) for x in ast.walk(node))
        if isinstance(node, ast.Call) and ast.unparse(node.func) in OFFLOADERS:
            skip.update(id(x) for x in ast.walk(node))
    found = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call) or id(node) in skip:
            continue
        func = ast.unparse(node.func)
        if func in ("db.close",):  # returning the connection is cheap and non-blocking
            continue
        if func.startswith("db.") or "db" in [ast.unparse(a) for a in node.args]:
            found.append(f"{node.lineno}: {ast.unparse(node)[:80]}")
    return found


problems = []
checked = 0
for path in sorted(glob.glob("routers/**/*.py", recursive=True) + glob.glob("providers/**/*.py", recursive=True)):
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        defaults = [ast.unparse(d) for d in fn.args.defaults + fn.args.kw_defaults if d is not None]
        if not any(dep in d for d in defaults for dep in DB_DEPS):
            continue
        checked += 1
        for call in offending_calls(fn):
            problems.append(f"{path}:{fn.name} line {call}")

print(f"checked {checked} async routes that take a database session")
if problems:
    print("database work on the event loop:")
    for p in problems:
        print("  ", p)
    raise SystemExit(1)
print("ok - no async route runs database work on the event loop")
