"""ARCH-008: every endpoint either uses a shared session dependency or is on the
reviewed allowlist (tests/public_routes_allowlist.txt).

Run from backend/:  python tests/route_auth_guard_smoke.py
After a reviewed change:  python tests/route_auth_guard_smoke.py --write   (rewrites the list)

Shared dependencies: utils.permissions get_current_user / get_optional_user /
require_roles / RoleChecker / FeatureChecker, and the workplace-access ones.
A new router that hand-rolls its own session parsing (or forgets auth) fails here.
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
ALLOWLIST = BACKEND_DIR / "tests" / "public_routes_allowlist.txt"
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
import main  # noqa: E402
from services import workplace_access_service as W  # noqa: E402
from utils import permissions as P  # noqa: E402
from utils.session_user import get_optional_session_user  # noqa: E402

SHARED = {
    P.get_current_user,
    get_optional_session_user,
    W.get_current_user_with_workplace_tools_access,
    W.require_admin_with_workplace_tools_access,
}


def flatten(routes):
    # FastAPI wraps included routers; their effective routes carry the full path
    # and the router-level dependencies.
    for route in routes:
        if type(route).__name__ == "_IncludedRouter":
            yield from flatten(route.effective_candidates())
        else:
            yield route


def dependency_calls(dependant):
    for dep in dependant.dependencies:
        yield dep.call
        yield from dependency_calls(dep)


def uses_shared_auth(route) -> bool:
    dependant = getattr(route, "dependant", None) or getattr(getattr(route, "original_route", None), "dependant", None)
    if dependant is None:
        return False
    return any(c in SHARED or isinstance(c, (P.RoleChecker, P.FeatureChecker)) for c in dependency_calls(dependant))


def route_keys(route):
    path = getattr(route, "path", "") or getattr(getattr(route, "original_route", None), "path", "") or ""
    methods = getattr(route, "methods", None)
    if not methods:
        return [f"WS {path}"]
    return [f"{m} {path}" for m in sorted(methods) if m != "HEAD"]


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


all_routes = [r for r in flatten(main.app.routes) if hasattr(r, "path") or hasattr(r, "original_route")]
uncovered = sorted({key for r in all_routes if not uses_shared_auth(r) for key in route_keys(r)})

if "--write" in sys.argv:
    header = [line for line in ALLOWLIST.read_text(encoding="utf-8").splitlines() if line.startswith("#")] if ALLOWLIST.exists() else []
    ALLOWLIST.write_text("\n".join(header + uncovered) + "\n", encoding="utf-8")
    print(f"wrote {len(uncovered)} entries to {ALLOWLIST.name}")
    sys.exit(0)

allowed = {line.strip() for line in ALLOWLIST.read_text(encoding="utf-8").splitlines()
           if line.strip() and not line.startswith("#")}
new = [key for key in uncovered if key not in allowed]
stale = sorted(allowed - set(uncovered))
print(f"{len(all_routes)} routes, {len(uncovered)} without a shared session dependency (all reviewed)")
if stale:
    print("note - allowlist entries that now use shared auth or no longer exist:", ", ".join(stale))
check(not new, "every endpoint uses shared auth or is on the reviewed allowlist"
      + ("" if not new else ": NEW -> " + ", ".join(new)))

# The duplicate session dependencies are gone (one function, whatever the name).
from routers import approvals, auth_router, tasks_router  # noqa: E402

check(auth_router.get_current_user is P.get_current_user, "auth_router.get_current_user is the shared dependency")
check(approvals.get_current_user_from_session is get_optional_session_user, "approvals uses the shared optional-session dependency")
check(tasks_router.get_current_user_from_session is get_optional_session_user, "tasks uses the shared optional-session dependency")
check(P.get_optional_user is get_optional_session_user, "utils.permissions exports get_optional_user")
check(set(P.require_roles("admin", "HOD").allowed_roles) == {"admin", "hod"}, "require_roles builds a role checker")
print("\nroute auth guard passed")
