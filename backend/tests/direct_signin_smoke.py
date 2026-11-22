"""Direct sign-in exceptions (routers/direct_signin_router.py).

Run from backend/:  python tests/direct_signin_smoke.py

Uses an in-memory SQLite DB and FastAPI dependency overrides; nothing real is
touched. Checks: admin listing shows assigned users, a grant needs an
assignment, check/launch refuse without an active grant, launch mints the
same ticket kinds as the dashboard Launch, expiry and revoke take effect,
single-seat lock is respected.
"""

import os
import sys
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from database_config import get_operational_db  # noqa: E402
from models_new import Base, ITPortalTool, ITPortalToolCredential, User  # noqa: E402
from routers import direct_signin_router as R  # noqa: E402
from routers.it_tools_router import _decode_ticket  # noqa: E402
from services.workplace_access_service import (  # noqa: E402
    get_current_user_with_workplace_tools_access,
    require_admin_with_workplace_tools_access,
)
from utils.credential_crypto import encrypt_secret  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, ITPortalTool.__table__, ITPortalToolCredential.__table__,
                                              Base.metadata.tables["it_portal_tool_audit"]])
SessionLocal = sessionmaker(bind=engine)

db = SessionLocal()
admin = User(id=1, email="admin@example.test", name="Admin", is_active=True, is_admin=True)
alice = User(id=2, email="alice@example.test", name="Alice", is_active=True, is_admin=False)
bob = User(id=3, email="bob@example.test", name="Bob", is_active=True, is_admin=False)
for user in (admin, alice, bob):
    user.hashed_password = "x" if hasattr(User, "hashed_password") else None
db.add_all([admin, alice, bob])
freepik = ITPortalTool(id=10, name="Freepik", slug="freepik", website_url="https://www.freepik.com",
                       launch_mode="extension_autofill", is_active=True, single_seat=False)
semrush = ITPortalTool(id=11, name="Semrush", slug="semrush", website_url="https://www.semrush.com",
                       launch_mode="extension_autofill", is_active=True, single_seat=True)
db.add_all([freepik, semrush])
for tool_id in (10, 11):
    db.add(ITPortalToolCredential(tool_id=tool_id, scope="user", user_id=2, is_active=True,
                                  login_method="email_password",
                                  login_identifier_encrypted=encrypt_secret("shared@example.test"),
                                  password_encrypted=encrypt_secret("pw")))
db.commit()
db.close()

current = {"user_id": 2}


def override_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def override_user():
    session = SessionLocal()
    try:
        return session.get(User, current["user_id"])
    finally:
        session.close()


def override_admin():
    session = SessionLocal()
    try:
        return session.get(User, 1)
    finally:
        session.close()


app = FastAPI()
app.include_router(R.router)
app.dependency_overrides[get_operational_db] = override_db
app.dependency_overrides[get_current_user_with_workplace_tools_access] = override_user
app.dependency_overrides[require_admin_with_workplace_tools_access] = override_admin
client = TestClient(app)

PAGE = {"tool_slug": "freepik", "hostname": "www.freepik.com", "page_url": "https://www.freepik.com/"}

# ── admin listing ──
res = client.get("/api/it-tools/direct-signin/grants")
check(res.status_code == 200, "admin can list grants")
tools = {tool["id"]: tool for tool in res.json()["tools"]}
check([u["id"] for u in tools[10]["assignedUsers"]] == [2], "listing shows Alice assigned to Freepik")

# ── no grant yet ──
check(client.post("/api/it-tools/direct-signin/extension/check", json=PAGE).json()["allowed"] is False,
      "check: not allowed without a grant")
check(client.post("/api/it-tools/direct-signin/extension/launch", json=PAGE).status_code == 403,
      "launch: refused without a grant")

# ── grant needs an assignment ──
res = client.put("/api/it-tools/direct-signin/grants", json={"tool_id": 10, "user_id": 3, "enabled": True})
check(res.status_code == 400, "cannot grant Bob, who isn't assigned to Freepik")

# ── grant Alice ──
res = client.put("/api/it-tools/direct-signin/grants", json={"tool_id": 10, "user_id": 2, "enabled": True, "note": "WFH"})
check(res.status_code == 200 and res.json()["grant"]["active"], "grant Alice Freepik")
grant_id = res.json()["grant"]["id"]
check(client.post("/api/it-tools/direct-signin/extension/check", json=PAGE).json()["allowed"] is True,
      "check: allowed with a grant")
res = client.post("/api/it-tools/direct-signin/extension/launch", json=PAGE)
check(res.status_code == 200, "launch: tickets minted")
body = res.json()
ext = _decode_ticket(body["extensionTicket"])
usage = _decode_ticket(body["usageTrackingTicket"])
check(ext["kind"] == "extension_autofill" and ext["userId"] == 2 and ext["toolId"] == 10,
      "extension ticket identical in shape to a dashboard launch")
check(usage["kind"] == "tool_usage_tracking" and usage["userId"] == 2 and usage["toolId"] == 10,
      "usage-tracking ticket identical in shape to a dashboard launch (capture unaffected)")
check(body["toolSlug"] == "freepik", "launch reports the canonical slug")

# The backend's OWN capture/credential validators (the ones the usage-event,
# balance and capture endpoints call) accept the minted tickets as-is.
from routers.it_tools_router import (  # noqa: E402
    _resolve_user_from_extension_ticket,
    _resolve_user_from_usage_ticket,
    _validate_usage_ticket_for_tool,
)
s = SessionLocal()
fp_tool, alice_row = s.get(ITPortalTool, 10), s.get(User, 2)
_validate_usage_ticket_for_tool(tool=fp_tool, current_user=alice_row, usage_ticket=body["usageTrackingTicket"])
check(True, "capture validator accepts the direct sign-in usage ticket for Alice + Freepik")
ticket_user, _ = _resolve_user_from_usage_ticket(tool=fp_tool, usage_ticket=body["usageTrackingTicket"], db=s)
check(ticket_user.id == 2, "capture events are attributed to Alice (usage ticket -> user)")
ticket_user, _ = _resolve_user_from_extension_ticket(tool=fp_tool, extension_ticket=body["extensionTicket"], db=s)
check(ticket_user.id == 2, "extension ticket resolves to Alice (credential + capture fallback)")
s.close()

# The real credential endpoint returns Alice's credential with the direct sign-in ticket.
from routers import it_tools_router as IT  # noqa: E402
cred_app = FastAPI()
cred_app.include_router(IT.router)
cred_app.dependency_overrides[get_operational_db] = override_db
cred_app.dependency_overrides[get_current_user_with_workplace_tools_access] = override_user
cred = TestClient(cred_app).post("/api/it-tools/extension/credential", json={**PAGE, "extension_ticket": body["extensionTicket"]})
check(cred.status_code == 200 and cred.json()["credential"]["loginIdentifier"] == "shared@example.test"
      and cred.json()["credential"]["password"] == "pw",
      "real /extension/credential returns the login + password for the direct sign-in ticket (credentials get filled)")

# ── other user is not covered by Alice's grant ──
current["user_id"] = 3
check(client.post("/api/it-tools/direct-signin/extension/launch", json=PAGE).status_code == 403,
      "launch: Bob refused (grant is per user)")
current["user_id"] = 2

# ── expiry ──
yesterday = (R._today_ist() - timedelta(days=1)).isoformat()
client.put("/api/it-tools/direct-signin/grants", json={"tool_id": 10, "user_id": 2, "enabled": True, "expires_on": yesterday})
check(client.post("/api/it-tools/direct-signin/extension/launch", json=PAGE).status_code == 403,
      "launch: refused once the grant has expired")
today = R._today_ist().isoformat()
client.put("/api/it-tools/direct-signin/grants", json={"tool_id": 10, "user_id": 2, "enabled": True, "expires_on": today})
check(client.post("/api/it-tools/direct-signin/extension/launch", json=PAGE).status_code == 200,
      "launch: still allowed on the expiry date itself")

# ── disable / revoke ──
client.put("/api/it-tools/direct-signin/grants", json={"tool_id": 10, "user_id": 2, "enabled": False})
check(client.post("/api/it-tools/direct-signin/extension/launch", json=PAGE).status_code == 403,
      "launch: refused when the grant is disabled")
check(client.delete(f"/api/it-tools/direct-signin/grants/{grant_id}").status_code == 200, "revoke grant")
check(client.get("/api/it-tools/direct-signin/grants").json()["grants"] == [], "grant gone after revoke")

# ── single-seat ──
SEM = {"tool_slug": "semrush", "hostname": "www.semrush.com", "page_url": "https://www.semrush.com/"}
client.put("/api/it-tools/direct-signin/grants", json={"tool_id": 11, "user_id": 2, "enabled": True})
s = SessionLocal()
from datetime import datetime  # noqa: E402
tool = s.get(ITPortalTool, 11)
tool.active_session_user_id = 1
tool.active_session_started_at = datetime.utcnow()
tool.active_session_heartbeat_at = datetime.utcnow()
s.commit()
s.close()
res = client.post("/api/it-tools/direct-signin/extension/launch", json=SEM)
check(res.status_code == 409, "single-seat: refused while another user holds the seat")

print("\nall direct sign-in checks passed")
