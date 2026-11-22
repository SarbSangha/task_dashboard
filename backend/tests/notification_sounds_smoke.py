"""Notification sounds API (routers/notification_sounds_router.py).

Run from backend/:  python tests/notification_sounds_smoke.py

Defaults, per-user on/off + volume, admin-only upload/reset, audio content
check (a renamed non-audio file is rejected), size limit, versioned download.
In-memory SQLite; nothing real is touched.
"""

import io
import os
import struct
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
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
from routers import notification_sounds_router as R  # noqa: E402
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
    other = User(email="other@example.test", name="Other", hashed_password="x", is_active=True, is_admin=False)
    db.add_all([admin, staff, other])
    db.commit()
    IDS = {"admin": admin.id, "staff": staff.id, "other": other.id}
who = {"id": IDS["staff"]}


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


def wav_bytes(seconds=0.2, rate=8000):
    frames = int(seconds * rate)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(data)) + data


MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x00" * 400


def upload(category, content, name):
    return client.post(f"/api/notification-sounds/{category}", files={"file": (name, io.BytesIO(content), "audio/mpeg")})


# ── defaults ──
body = client.get("/api/notification-sounds").json()
check(body["enabled"] is True and body["volume"] == 80, "defaults: sound on, volume 80")
check(set(body["sounds"]) == {"messages", "tasks", "admin"} and not any(s["custom"] for s in body["sounds"].values()),
      "three sound types, all using the built-in chime")

# ── per-user preferences ──
r = client.put("/api/notification-sounds/preferences", json={"enabled": False, "volume": 35})
check(r.status_code == 200 and r.json()["enabled"] is False and r.json()["volume"] == 35, "user turns sound off, volume 35")
check(client.get("/api/notification-sounds").json()["enabled"] is False, "preference is saved")
who["id"] = IDS["other"]
check(client.get("/api/notification-sounds").json()["enabled"] is True, "another user's setting is unaffected (per user)")
check(client.put("/api/notification-sounds/preferences", json={"enabled": True, "volume": 150}).status_code == 422,
      "volume above 100 rejected")

# ── uploads: admin only ──
who["id"] = IDS["staff"]
check(upload("messages", MP3, "ding.mp3").status_code == 403, "non-admin cannot upload a sound")
check(client.delete("/api/notification-sounds/messages").status_code == 403, "non-admin cannot reset a sound")
who["id"] = IDS["admin"]
r = upload("messages", MP3, "brand-ding.mp3")
check(r.status_code == 200 and r.json()["sounds"]["messages"]["custom"] is True
      and r.json()["sounds"]["messages"]["mimeType"] == "audio/mpeg", "admin uploads an MP3 for chat messages")
r = upload("tasks", wav_bytes(), "task.wav")
check(r.status_code == 200 and r.json()["sounds"]["tasks"]["mimeType"] == "audio/wav", "admin uploads a WAV for tasks")
check(upload("admin", b"this is not audio at all", "fake.mp3").status_code == 400, "a renamed non-audio file is rejected")
check(upload("admin", b"", "empty.mp3").status_code == 400, "an empty file is rejected")
check(upload("admin", b"ID3" + b"\x00" * (1024 * 1024), "huge.mp3").status_code == 413, "a file over 1 MB is rejected")
check(upload("ringtones", MP3, "x.mp3").status_code == 404, "unknown sound type -> 404")

# ── everyone can fetch the sounds ──
who["id"] = IDS["staff"]
sounds = client.get("/api/notification-sounds").json()["sounds"]
r = client.get("/api/notification-sounds/messages/file", params={"v": sounds["messages"]["version"]})
check(r.status_code == 200 and r.content == MP3 and r.headers["content-type"].startswith("audio/mpeg"),
      "any user downloads the custom sound (exact bytes, audio/mpeg)")
check(client.get("/api/notification-sounds/admin/file").status_code == 404, "type without upload -> 404 (client uses the chime)")

# ── replace -> new version; reset -> back to chime ──
who["id"] = IDS["admin"]
old_version = sounds["tasks"]["version"]
time.sleep(1.1)
upload("tasks", MP3, "task-v2.mp3")
new = client.get("/api/notification-sounds").json()["sounds"]["tasks"]
check(new["version"] != old_version and new["fileName"] == "task-v2.mp3", "replacing a sound changes its version (no stale cache)")
r = client.delete("/api/notification-sounds/tasks")
check(r.status_code == 200 and r.json()["sounds"]["tasks"]["custom"] is False, "admin resets tasks to the built-in chime")
check(client.get("/api/notification-sounds/tasks/file").status_code == 404, "reset sound is gone")

# ── not logged in ──
app.dependency_overrides.pop(get_current_user)
check(client.get("/api/notification-sounds").status_code == 401, "not logged in -> 401")

print("\nall notification sound checks passed")
