"""Credential vault access rules (SEC-009, SEC-003, SEC-014 from AUDIT_REPORT.md).

Run from backend/:  python tests/credential_access_smoke.py

In-memory SQLite + dependency overrides; nothing real is touched. Checks:
- /extension/credential needs a valid launch ticket for the same user + tool,
- it only ever decrypts the credential assigned to the caller (a foreign
  credential_id is refused, the caller's own id is still accepted),
- the dashboard launch response carries no backup codes, API key or notes,
  and no login/password for extension auto-fill tools.
"""

import os
import sys
import time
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
from routers import it_tools_router as IT  # noqa: E402
from services.workplace_access_service import get_current_user_with_workplace_tools_access  # noqa: E402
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
alice = User(id=2, email="alice@example.test", name="Alice", is_active=True, is_admin=False)
bob = User(id=3, email="bob@example.test", name="Bob", is_active=True, is_admin=False)
for user in (alice, bob):
    user.hashed_password = "x" if hasattr(User, "hashed_password") else None
db.add_all([alice, bob])
db.add(ITPortalTool(id=10, name="Freepik", slug="freepik", website_url="https://www.freepik.com",
                    launch_mode="extension_autofill", is_active=True, single_seat=False))
alice_cred = ITPortalToolCredential(tool_id=10, scope="user", user_id=2, is_active=True, login_method="email_password",
                                    login_identifier_encrypted=encrypt_secret("alice-shared@example.test"),
                                    password_encrypted=encrypt_secret("alice-pw"),
                                    backup_codes_encrypted=encrypt_secret("11111111\n22222222"),
                                    api_key_encrypted=encrypt_secret("sk-alice"))
bob_cred = ITPortalToolCredential(tool_id=10, scope="user", user_id=3, is_active=True, login_method="email_password",
                                  login_identifier_encrypted=encrypt_secret("bob@example.test"),
                                  password_encrypted=encrypt_secret("bob-pw"))
db.add_all([alice_cred, bob_cred])
db.commit()
ALICE_CRED_ID, BOB_CRED_ID = alice_cred.id, bob_cred.id
db.close()

current = {"user_id": 3}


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


app = FastAPI()
app.include_router(IT.router)
app.dependency_overrides[get_operational_db] = override_db
app.dependency_overrides[get_current_user_with_workplace_tools_access] = override_user
client = TestClient(app)
PAGE = {"tool_slug": "freepik", "hostname": "www.freepik.com", "page_url": "https://www.freepik.com/log-in"}


def ticket(user_id, tool_id=10, kind="extension_autofill"):
    now = int(time.time())
    return IT._sign_ticket({"kind": kind, "toolId": tool_id, "userId": user_id, "iat": now, "exp": now + 600})


def credential(**body):
    return client.post("/api/it-tools/extension/credential", json={**PAGE, **body})


# SEC-003: the ticket is mandatory and must belong to this user + tool.
r = credential()
check(r.status_code == 403, "no launch ticket -> 403 (was: decrypted password returned)")
r = credential(extension_ticket=ticket(user_id=2))
check(r.status_code == 403, "Alice's ticket used by Bob -> 403")
r = credential(extension_ticket=ticket(user_id=3, tool_id=11))
check(r.status_code == 403, "ticket for another tool -> 403")
r = credential(extension_ticket=ticket(user_id=3, kind="tool_usage_tracking"))
check(r.status_code == 403, "usage-tracking ticket cannot fetch credentials -> 403")

# SEC-009: never another user's credential, whatever credential_id says.
r = credential(extension_ticket=ticket(user_id=3), credential_id=ALICE_CRED_ID)
check(r.status_code == 403 and "alice" not in r.text, "Bob asking for Alice's credential_id -> 403, nothing decrypted")
r = credential(extension_ticket=ticket(user_id=3))
check(r.status_code == 200 and r.json()["credential"]["loginIdentifier"] == "bob@example.test",
      "Bob with his own ticket gets his own credential")
r = credential(extension_ticket=ticket(user_id=3), credential_id=BOB_CRED_ID)
check(r.status_code == 200 and r.json()["credential"]["id"] == BOB_CRED_ID,
      "Bob naming his own credential_id (continuation launch) still works")

# SEC-014: the dashboard launch response carries no secrets for an auto-fill tool.
current["user_id"] = 2
launch = client.post("/api/it-tools/tools/10/launch")
check(launch.status_code == 200, f"Alice can launch Freepik (status {launch.status_code})")
body = launch.json()
cred = body.get("credential") or {}
check(body.get("extensionTicket"), "launch still returns the extension ticket")
check(not any(k in cred for k in ("backupCodes", "apiKey", "notes")), "launch response has no backupCodes / apiKey / notes keys")
check(cred.get("loginIdentifier") is None and cred.get("password") is None,
      "auto-fill tool: no login or password sent to the dashboard")
check("alice-pw" not in launch.text and "11111111" not in launch.text and "sk-alice" not in launch.text,
      "no decrypted secret anywhere in the launch response")
check(cred.get("scope") == "user" and cred.get("loginMethod"), "scope + loginMethod still present for the UI")

# The extension, holding that ticket, still gets Alice's credential.
r = credential(extension_ticket=body["extensionTicket"])
check(r.status_code == 200 and r.json()["credential"]["password"] == "alice-pw",
      "extension with the launch ticket still receives the credential (auto-fill keeps working)")

print("\nall credential access checks passed")
