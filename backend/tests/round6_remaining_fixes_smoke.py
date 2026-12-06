"""Round 6 (AUDIT_REPORT.md): the remaining low findings outside the tools area.

Run from backend/:  python tests/round6_remaining_fixes_smoke.py

SEC-041 durable logout   ARCH-008 shared session deps (see also route_auth_guard_smoke.py)
SEC-043 deploy workflow  MNT-006 dashboard dependencies   SEC-047 Content-Security-Policy
"""

import json
import os
import re
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT = BACKEND_DIR.parent
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def status_of(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        return 200
    except HTTPException as exc:
        return exc.status_code


# ---- SEC-041: logout survives a restart / another worker / Redis eviction -------------------
import auth  # noqa: E402
from models_new import Base, RevokedSession, User  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, RevokedSession.__table__])
S = sessionmaker(bind=engine, expire_on_commit=False)
db = S()
db.add(User(id=1, email="a@example.com", name="A", hashed_password="x", is_active=True, is_deleted=False))
db.commit()

token = auth.create_session_token(1)
other = auth.create_session_token(1)
check(auth.resolve_session_user(token, db).id == 1, "a fresh session resolves")
check(auth.verify_session_token(token, db) == 1, "verify_session_token accepts it")

auth.invalidate_session(token)
check(auth.persist_session_revocation(token, db) is True, "logout is written to revoked_sessions")
row = db.get(RevokedSession, auth._token_digest(token))
check(row is not None and row.user_id == 1 and token not in (row.token_digest or ""), "the row holds a digest, never the token")
check(auth.persist_session_revocation(token, db) is True, "a second logout of the same token is harmless")

# Simulate a restart / another worker: in-process stores empty, no Redis.
auth.SESSION_STORE.clear()
auth.REVOKED_SESSION_STORE.clear()
check(status_of(auth.resolve_session_user, token, db) == 401, "after a restart the logged-out token is still refused (resolve_session_user)")
check(status_of(auth.verify_session_token, token, db) == 401, "... and by verify_session_token")
check(auth.resolve_session_user(other, db).id == 1, "the user's other sessions keep working")

# Expired rows are purged as new logouts arrive.
from datetime import datetime, timedelta  # noqa: E402

db.add(RevokedSession(token_digest="0" * 64, user_id=1, revoked_at=datetime.utcnow() - timedelta(days=40),
                      expires_at=datetime.utcnow() - timedelta(days=10)))
db.commit()
auth.persist_session_revocation(auth.create_session_token(1), db)
check(db.get(RevokedSession, "0" * 64) is None, "expired revocations are purged")
db.close()

router_src = (BACKEND_DIR / "routers" / "auth_router.py").read_text(encoding="utf-8")
check("await run_in_threadpool(persist_session_revocation, resolved_session_id)" in router_src,
      "/api/auth/logout persists the revocation off the event loop")

# ---- ARCH-008 ---------------------------------------------------------------------------------
approvals_src = (BACKEND_DIR / "routers" / "approvals.py").read_text(encoding="utf-8")
check("except:" not in approvals_src, "approvals no longer swallows database errors into 'not logged in'")

# ---- SEC-043 ----------------------------------------------------------------------------------
wf_path = ROOT / ".github" / "workflows" / "deploy.yml"
if wf_path.exists():
    wf = wf_path.read_text(encoding="utf-8")
    uses = re.findall(r"uses:\s*(\S+)", wf)
    check(uses and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u) for u in uses),
          f"all {len(uses)} actions are pinned to full commit SHAs")
    check("debug: true" not in wf, "ssh-action debug output is off")
    check(re.search(r"^permissions:\s*\n\s+contents: read", wf, re.M) is not None, "the workflow token is read-only")
else:
    # A copy of the project without the .github folder (e.g. a zip moved to another PC).
    print("skip - .github/workflows/deploy.yml is not in this copy; deploy workflow checks not run")
reqs = (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8")
check("python-jose" not in reqs, "unused python-jose (CVE-2024-33663/33664) removed")

# ---- MNT-006 ----------------------------------------------------------------------------------
lock = json.loads((ROOT / "my-dashboard" / "package-lock.json").read_text(encoding="utf-8"))
pkgs = lock["packages"]


def version(name):
    return tuple(int(x) for x in re.findall(r"\d+", pkgs[f"node_modules/{name}"]["version"])[:3])


check(version("axios") >= (1, 20, 0), f"axios {pkgs['node_modules/axios']['version']} (advisories fixed in 1.20+)")
check(version("react-router-dom") >= (7, 14, 2), f"react-router-dom {pkgs['node_modules/react-router-dom']['version']}")
check(version("vite") >= (6, 4, 4), f"vite {pkgs['node_modules/vite']['version']}")
check(version("esbuild") >= (0, 25, 0), f"esbuild {pkgs['node_modules/esbuild']['version']}")

# ---- SEC-047 ----------------------------------------------------------------------------------
dash = ROOT / "my-dashboard"
index = (dash / "index.html").read_text(encoding="utf-8")
check(re.search(r"<script>(?!\s*</script>)", index) is None, "index.html has no inline scripts")
check("<!--rmw-csp" in index, "index.html carries the CSP placeholder")
check((dash / "public" / "theme-init.js").exists() and (dash / "public" / "theme-body.js").exists(),
      "the theme scripts are files")
vite_cfg = (dash / "vite.config.js").read_text(encoding="utf-8")
for directive in ("script-src 'self'", "object-src 'none'", "base-uri 'self'", "form-action 'self'"):
    check(directive in vite_cfg, f"the build CSP has {directive}")
check("apply: 'build'" in vite_cfg, "the CSP is added to builds only (dev keeps hot reload)")
render = (ROOT / "render.yaml").read_text(encoding="utf-8")
check("frame-ancestors 'none'" in render and "X-Frame-Options" in render, "the Render static site refuses framing")
main_src = (BACKEND_DIR / "main.py").read_text(encoding="utf-8")
check('"Content-Security-Policy": "frame-ancestors \'none\'"' in main_src, "the API's dist/ fallback refuses framing")
check("candidate.startswith(dist_root + os.sep)" in main_src, "dist/ root files are served as themselves, inside dist/ only")

print("\nall round 6 checks passed")
