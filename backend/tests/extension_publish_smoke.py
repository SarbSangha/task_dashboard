"""Publishing extension releases from the dashboard (routers/extension_release_router.py).

Run from backend/:  python tests/extension_publish_smoke.py

Uses its own throwaway signing key (via EXTENSION_RELEASE_PUBLIC_KEY), real
zips built in memory, in-memory SQLite and a temp release folder.
"""

import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
RELEASE_DIR = tempfile.mkdtemp()
os.environ["EXTENSION_RELEASE_DIR"] = RELEASE_DIR
KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())
os.environ["EXTENSION_RELEASE_PUBLIC_KEY"] = base64.b64encode(KEY.public_key().public_bytes(
    serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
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
    admin = User(email="admin@example.test", name="Admin", hashed_password="x", is_active=True, is_admin=True)
    staff = User(email="staff@example.test", name="Staff", hashed_password="x", is_active=True, is_admin=False)
    db.add_all([admin, staff])
    db.commit()
    IDS = {"admin": admin.id, "staff": staff.id}
who = {"id": IDS["admin"]}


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
NAME = "RMW Tool Hub Auto Login"


def make_zip(version, extra=None, manifest_version=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"name": NAME, "version": manifest_version or version, "manifest_version": 3}))
        zf.writestr("background.js", f"// build {version}\n")
        for name, content in (extra or {}).items():
            zf.writestr(name, content)
    return buf.getvalue()


def sign(data, key=KEY):
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


def release(version, **kw):
    data = kw.pop("zip", None) or make_zip(version)
    info = {"version": version, "name": NAME, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "signature": sign(data, kw.pop("key", KEY)), "notes": f"notes {version}", "files": 2}
    info.update(kw)
    return json.dumps(info).encode(), data


def publish(info_bytes, data):
    return client.post("/api/extension-release/releases", files={
        "version_file": ("version.json", io.BytesIO(info_bytes), "application/json"),
        "zip_file": ("extension.zip", io.BytesIO(data), "application/zip")})


# ── before anything is uploaded: local files are served (dev fallback) ──
check(client.get("/api/extension-release/version.json").status_code == 404, "nothing anywhere -> 404")
fi, fz = release("0.1.0")
Path(RELEASE_DIR, "version.json").write_bytes(fi)
Path(RELEASE_DIR, "extension.zip").write_bytes(fz)
check(client.get("/api/extension-release/version.json").json()["version"] == "0.1.0", "local release folder served until a release is uploaded")

# Capture live notifications instead of sending them.
import routers.tasks_router as T  # noqa: E402
announced = []
T.notification_dispatcher.enqueue = lambda uid, payload: announced.append((uid, payload)) or True
# Round 11 (REL-R11-B2-05): the announcement is one batched hand-off now.
T.notification_dispatcher.enqueue_many = lambda items: announced.extend(items)
with SessionLocal() as db:
    db.add(User(email="gone@example.test", name="Gone", hashed_password="x", is_active=False, is_admin=False))
    db.commit()

# ── publish ──
who["id"] = IDS["staff"]
check(publish(*release("0.2.0")).status_code == 403, "a non-admin cannot publish")
who["id"] = IDS["admin"]
info_bytes, data = release("0.2.0")
r = publish(info_bytes, data)
check(r.status_code == 200 and r.json()["version"] == "0.2.0", "admin publishes a correctly signed 0.2.0")
check(r.json()["notified"] == 2 and {uid for uid, _ in announced} == {IDS["admin"], IDS["staff"]},
      "publishing notifies every active user live (2), not the inactive one")
payload = announced[0][1]
check(payload["eventType"] == "extension_release_published" and "0.2.0" in payload["title"]
      and payload["message"].startswith("notes 0.2.0") and payload["metadata"] == {"version": "0.2.0"},
      f"notification says what is new: \"{payload['title']}\" / \"{payload['message'][:60]}…\"")
announced.clear()
v = client.get("/api/extension-release/version.json").json()
z = client.get("/api/extension-release/extension.zip")
check(v["version"] == "0.2.0" and v["notes"] == "notes 0.2.0", "version.json now comes from the published release (beats the local folder)")
check(z.status_code == 200 and z.content == data and hashlib.sha256(z.content).hexdigest() == v["sha256"],
      "extension.zip served from the database, byte-identical to the upload")

# ── every bad upload is refused, nothing changes ──
def refused(resp, code, text, msg):
    check(resp.status_code == code and text.lower() in resp.json().get("detail", "").lower(), f"{msg} -> {resp.status_code}: {resp.json().get('detail')}")


i, d = release("0.3.0")
tampered = bytearray(d); tampered[-30] ^= 0xFF
refused(publish(i, bytes(tampered)), 400, "does not match", "a zip changed after signing")
i2 = json.loads(i); i2.pop("size"); i2.pop("sha256")
refused(publish(json.dumps(i2).encode(), bytes(tampered)), 400, "signature check failed", "a changed zip with no checksum to catch it -> the signature does")
refused(publish(*release("0.3.0", key=OTHER_KEY)), 400, "signature check failed", "a zip signed with someone else's key")
refused(publish(*release("0.3.0", zip=make_zip("0.3.0", manifest_version="0.2.5"))), 400, "holds version 0.2.5", "version.json says 0.3.0 but the zip holds 0.2.5")
refused(publish(*release("0.3.0", zip=make_zip("0.3.0", extra={"../evil.js": "x"}))), 400, "unsafe path", "a zip with a ../ path")
refused(publish(*release("0.1.9")), 409, "not newer", "an older version")
refused(publish(*release("0.2.0")), 409, "not newer", "the same version again")
refused(publish(b"{not json", d), 400, "not valid json", "a broken version.json")
refused(publish(json.dumps({"version": "0.3.0"}).encode(), d), 400, "missing its version or signature", "a version.json without a signature")
mismatch = release("0.3.0")
refused(publish(mismatch[0], make_zip("0.3.0") + b"x"), 400, "does not match", "the zip from a different build (size differs)")
check(client.get("/api/extension-release/version.json").json()["version"] == "0.2.0", "after all refusals the current release is unchanged (0.2.0)")

# ── history + make current ──
publish(*release("0.3.0"))
body = client.get("/api/extension-release/releases").json()
check([(r["version"], r["isCurrent"]) for r in body["releases"]] == [("0.3.0", True), ("0.2.0", False)],
      "history: newest first, only the latest is current")
check(body["releases"][0]["uploadedBy"] == "Admin" and body["releases"][0]["notes"] == "notes 0.3.0", "history shows who uploaded and the notes")
r = client.post("/api/extension-release/releases/0.2.0/make-current")
check(r.status_code == 200 and client.get("/api/extension-release/version.json").json()["version"] == "0.2.0",
      "make current: 0.2.0 is offered again (withdraws a bad 0.3.0)")
check(client.post("/api/extension-release/releases/9.9.9/make-current").status_code == 404, "unknown release -> 404")
who["id"] = IDS["staff"]
check(client.get("/api/extension-release/releases").status_code == 403, "a non-admin cannot see the release history")
who["id"] = IDS["admin"]

# ── install tracking follows the published release ──
client.post("/api/extension-release/releases/0.3.0/make-current")
r = client.post("/api/extension-release/installs/report", json={"install_id": "abcdef12-3456", "version": "0.2.0"})
check(r.json()["latestVersion"] == "0.3.0" and r.json()["outdated"] is True, "a browser on 0.2.0 is told 0.3.0 is out (outdated)")
check(client.post("/api/extension-release/installs/abcdef12-3456/force-update").json()["targetVersion"] == "0.3.0",
      "force update targets the published release")
r = client.post("/api/extension-release/installs/command/status",
                json={"install_id": "abcdef12-3456", "state": "scheduled", "message": "installs when the user is away"})
row = {i["installId"]: i for i in client.get("/api/extension-release/installs").json()["installs"]}["abcdef12-3456"]
check(r.status_code == 200 and row["forceUpdate"]["state"] == "scheduled",
      "the extension can report 'scheduled' (installs by itself when the user is away) and admins see it")
check(len(announced) == 2 and all(p["metadata"]["version"] == "0.3.0" for _, p in announced),
      "only the successful 0.3.0 publish notified people - none of the 10 refused uploads did")

# ── test release: "Notify everyone" switched off ──
before = len(announced)
info_bytes, data = release("0.4.0")
r = client.post("/api/extension-release/releases", data={"notify": "false"}, files={
    "version_file": ("version.json", io.BytesIO(info_bytes), "application/json"),
    "zip_file": ("extension.zip", io.BytesIO(data), "application/zip")})
check(r.status_code == 200 and r.json()["notified"] == 0 and len(announced) == before
      and client.get("/api/extension-release/version.json").json()["version"] == "0.4.0",
      "publish with 'Notify everyone' off: 0.4.0 is live, but nobody gets a notification or push")

print("\nall extension publishing checks passed")
