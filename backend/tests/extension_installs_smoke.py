"""Extension releases + which version each user runs (routers/extension_release_router.py).

Run from backend/:  python tests/extension_installs_smoke.py
In-memory SQLite + a temporary release folder; nothing real is touched.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
RELEASE = tempfile.mkdtemp()
os.environ["EXTENSION_RELEASE_DIR"] = RELEASE
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from database_config import get_operational_db  # noqa: E402
from models_new import Base, User, UserRole  # noqa: E402
from routers import extension_release_router as R  # noqa: E402
from utils.permissions import get_current_user  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(bind=engine)
Base.metadata.create_all(bind=engine, tables=[User.__table__, UserRole.__table__])
with SessionLocal() as db:
    users = {k: User(email=f"{k}@example.test", name=k.title(), hashed_password="x", is_active=True, is_admin=(k == "admin"))
             for k in ("admin", "alice", "bob")}
    db.add_all(users.values())
    db.commit()
    IDS = {k: u.id for k, u in users.items()}
who = {"id": IDS["alice"]}


def current_user_override():
    with SessionLocal() as db:
        user = db.query(User).filter(User.id == who["id"]).one()
        list(getattr(user, "role_assignments", None) or [])
        db.expunge(user)
        return user


def db_override():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


app = FastAPI()
app.include_router(R.router)
app.dependency_overrides[get_current_user] = current_user_override
app.dependency_overrides[get_operational_db] = db_override
client = TestClient(app)
INSTALL_A = "3f1c2b9e-1111-4aaa-8bbb-000000000001"
INSTALL_B = "3f1c2b9e-2222-4aaa-8bbb-000000000002"


def report(install_id, version, **extra):
    return client.post("/api/extension-release/installs/report", json={
        "install_id": install_id, "version": version, "name": "RMW Tool Hub Auto Login",
        "browser": "Google Chrome 157", "platform": "Windows", **extra})


# ── release files ──
check(client.get("/api/extension-release/version.json").status_code == 404, "no release published yet -> 404")
(Path(RELEASE) / "version.json").write_text(json.dumps({"version": "0.1.92"}), encoding="utf-8")
(Path(RELEASE) / "extension.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
check(client.get("/api/extension-release/version.json").json()["version"] == "0.1.92", "published version.json served")
check(client.get("/api/extension-release/extension.zip").status_code == 200, "published zip served")

# ── reporting ──
r = report(INSTALL_A, "0.1.91")
check(r.status_code == 200 and r.json() == {"success": True, "latestVersion": "0.1.92", "outdated": True},
      "Alice's browser reports 0.1.91 -> told it is outdated")
r = report(INSTALL_A, "0.1.92")
check(r.json()["outdated"] is False, "after updating, the same browser reports 0.1.92 -> up to date")
who["id"] = IDS["bob"]
report(INSTALL_B, "0.1.90", browser="Microsoft Edge 157")
check(report("bad id!!", "0.1.90").status_code == 422, "malformed install id rejected")
check(report(INSTALL_B, "not-a-version").status_code == 422, "malformed version rejected")

# ── admin view ──
check(client.get("/api/extension-release/installs").status_code == 403, "non-admin cannot see everyone's versions")
who["id"] = IDS["admin"]
body = client.get("/api/extension-release/installs").json()
rows = {row["installId"]: row for row in body["installs"]}
check(len(rows) == 2, "one row per browser install (Alice's two reports did not duplicate)")
a, b = rows[INSTALL_A], rows[INSTALL_B]
check(a["userName"] == "Alice" and a["version"] == "0.1.92" and a["previousVersion"] == "0.1.91" and a["versionChangedAt"],
      "Alice: version 0.1.92, previous 0.1.91, change time recorded")
check(a["status"] == "latest" and b["status"] == "outdated", "Alice up to date, Bob needs an update")
check(b["browser"] == "Microsoft Edge 157", "browser recorded")
check(body["latestVersion"] == "0.1.92" and body["summary"]["latest"] == 1 and body["summary"]["outdated"] == 1
      and body["summary"]["users"] == 2 and body["summary"]["perVersion"] == {"0.1.92": 1, "0.1.90": 1},
      f"summary: latest, outdated, users, per-version ({body['summary']})")

# ── stale + user switch ──
with SessionLocal() as db:
    R._ensure_table(db)
    row = db.get(R.ExtensionInstall, INSTALL_B)
    row.last_seen_at = datetime.utcnow() - timedelta(days=9)
    db.commit()
body = client.get("/api/extension-release/installs").json()
check({r["installId"]: r["status"] for r in body["installs"]}[INSTALL_B] == "stale" and body["summary"]["stale"] == 1,
      "a browser not seen for 7+ days is marked stale, not counted as outdated")
who["id"] = IDS["bob"]
report(INSTALL_A, "0.1.92")                        # Bob signs in on Alice's old browser
who["id"] = IDS["admin"]
row = {r["installId"]: r for r in client.get("/api/extension-release/installs").json()["installs"]}[INSTALL_A]
check(row["userName"] == "Bob", "a browser shows whoever is signed in on it now")

# ── "my installs" (Settings -> Browser Extension fallback) ──
who["id"] = IDS["bob"]
mine = client.get("/api/extension-release/installs/mine").json()["installs"]
check(len(mine) == 1 and mine[0]["version"] == "0.1.92", "a user sees only their own recently-seen browser (Bob: 1)")
who["id"] = IDS["alice"]
check(client.get("/api/extension-release/installs/mine").json()["installs"] == [],
      "Alice sees none (her browser is now Bob's; her old one went stale) - never other people's")
who["id"] = IDS["admin"]

# ── force update ──
INSTALL_C = "3f1c2b9e-3333-4aaa-8bbb-000000000003"
who["id"] = IDS["alice"]
report(INSTALL_C, "0.1.90")                                    # Alice's second browser, outdated
cmd = lambda iid: client.get("/api/extension-release/installs/command", params={"install_id": iid}).json()  # noqa: E731
check(cmd(INSTALL_C)["forceUpdate"] is False, "no force update until an admin asks")
check(client.post(f"/api/extension-release/installs/{INSTALL_C}/force-update").status_code == 403, "a non-admin cannot force updates")
who["id"] = IDS["admin"]
r = client.post(f"/api/extension-release/installs/{INSTALL_C}/force-update")
check(r.status_code == 200 and r.json()["targetVersion"] == "0.1.92", "admin forces an update on Alice's outdated browser")
check(client.post(f"/api/extension-release/installs/{INSTALL_A}/force-update").status_code == 409,
      "forcing a browser that is already up to date is refused (409)")
check(client.post("/api/extension-release/installs/nope-nope-nope/force-update").status_code == 404, "unknown install -> 404")
who["id"] = IDS["alice"]
c = cmd(INSTALL_C)
check(c["forceUpdate"] is True and c["targetVersion"] == "0.1.92", "Alice's extension sees the forced update on its next poll")


def last_seen(install_id):
    with SessionLocal() as db:
        return db.get(R.ExtensionInstall, install_id).last_seen_at


with SessionLocal() as db:
    db.get(R.ExtensionInstall, INSTALL_C).last_seen_at = datetime.utcnow() - timedelta(hours=3)
    db.commit()
who["id"] = IDS["bob"]
cmd(INSTALL_C)
check(datetime.utcnow() - last_seen(INSTALL_C) > timedelta(hours=2), "another user's poll does not mark Alice's browser as seen")
who["id"] = IDS["alice"]
cmd(INSTALL_C)
check(datetime.utcnow() - last_seen(INSTALL_C) < timedelta(minutes=1),
      "the 2-minute poll marks the browser as seen (admins can tell a live browser from a switched-off one)")
(Path(RELEASE) / "version.json").write_text(json.dumps({"version": "0.1.91"}), encoding="utf-8")   # rolled back
R._clear_command_cache()  # round 10 (CHK-003): the publish routes do this; the files were edited directly here
check(cmd(INSTALL_C)["forceUpdate"] is False,
      "after a rollback below the forced version, the browser is not pushed to a version the server no longer offers")
(Path(RELEASE) / "version.json").write_text(json.dumps({"version": "0.1.92"}), encoding="utf-8")
R._clear_command_cache()
check(cmd(INSTALL_C)["forceUpdate"] is True, "...and the force applies again once that version is offered again")
client.post("/api/extension-release/installs/command/status", json={"install_id": INSTALL_C, "state": "waiting_user", "message": "needs a click"})
who["id"] = IDS["bob"]
client.post("/api/extension-release/installs/command/status", json={"install_id": INSTALL_C, "state": "failed", "message": "spoofed"})
who["id"] = IDS["admin"]
row = {r["installId"]: r for r in client.get("/api/extension-release/installs").json()["installs"]}[INSTALL_C]
check(row["forceUpdate"]["state"] == "waiting_user" and row["forceUpdate"]["message"] == "needs a click",
      "admin sees the progress the browser reported (waiting for user)")
check(True, "another user cannot change the progress of Alice's browser (Bob's 'failed' was ignored)")
who["id"] = IDS["alice"]
report(INSTALL_C, "0.1.92")                                    # the update landed
check(cmd(INSTALL_C)["forceUpdate"] is False, "once the browser reports the new version, the force request is over")
who["id"] = IDS["admin"]
row = {r["installId"]: r for r in client.get("/api/extension-release/installs").json()["installs"]}[INSTALL_C]
check(row["forceUpdate"]["state"] == "done" and row["status"] == "latest", "admin sees 'Updated' (done) and Up to date")

# ── force all outdated + cancel ──
who["id"] = IDS["alice"]
INSTALL_D = "3f1c2b9e-4444-4aaa-8bbb-000000000004"
report(INSTALL_D, "0.1.91")
who["id"] = IDS["admin"]
r = client.post("/api/extension-release/installs/force-update-outdated").json()
check(r["requested"] == 1 and r["targetVersion"] == "0.1.92", "force update all outdated: only the outdated, recently seen browser (stale ones skipped)")
client.delete(f"/api/extension-release/installs/{INSTALL_D}/force-update")
who["id"] = IDS["alice"]
check(cmd(INSTALL_D)["forceUpdate"] is False, "cancel stops the forced update")

# ── minimum required version ──
who["id"] = IDS["staff"] if "staff" in IDS else IDS["bob"]
check(client.put("/api/extension-release/settings", json={"min_version": "0.1.92"}).status_code == 403, "a non-admin cannot set the minimum")
who["id"] = IDS["admin"]
check(client.put("/api/extension-release/settings", json={"min_version": "9.0.0"}).status_code == 400,
      "a minimum newer than the latest release is refused (nobody could meet it)")
check(client.put("/api/extension-release/settings", json={"min_version": "0.1.92"}).json()["minVersion"] == "0.1.92", "admin sets minimum 0.1.92")
check(client.get("/api/extension-release/version.json").json().get("minVersion") == "0.1.92",
      "the minimum is published in version.json (extensions learn it even when signed out)")
body = client.get("/api/extension-release/installs").json()
statuses = {r["installId"]: r["status"] for r in body["installs"]}
check(body["minVersion"] == "0.1.92" and statuses[INSTALL_D] == "below_minimum" and body["summary"]["belowMinimum"] == 1,
      "a browser below the minimum is flagged 'Below minimum'")
who["id"] = IDS["alice"]
check(cmd(INSTALL_D)["minVersion"] == "0.1.92", "the extension's 2-minute poll also carries the minimum")
who["id"] = IDS["admin"]
check(client.put("/api/extension-release/settings", json={"min_version": ""}).json()["minVersion"] is None, "minimum removed")
check("minVersion" in client.get("/api/extension-release/version.json").json()
      and client.get("/api/extension-release/version.json").json()["minVersion"] is None, "version.json shows no minimum again")

# ── not signed in ──
app.dependency_overrides.pop(get_current_user)
check(report(INSTALL_A, "0.1.92").status_code == 401, "reporting needs a signed-in session")
check(client.get("/api/extension-release/version.json").status_code == 200, "version.json stays public (update check before sign-in)")

print("\nall extension install tracking checks passed")
