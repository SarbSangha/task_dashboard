"""AI Library preview (GET /uploads/{id}/preview-link, GET /preview/{token}).

Run from backend/:  python tests/ai_library_preview_smoke.py

Drive is faked (connected_access_token / open_media), so nothing real is
touched. Covers: which files are previewable (and that the history list says
so), who may preview what (own uploads; admins everyone's), signed links
(tampered / expired / unknown), HTTP Range passed through to Drive for video
seeking, text capped and always served as plain text, safety headers, the DB
session released before streaming, and Drive errors surfacing cleanly.
"""

import os
import sys
from datetime import date, datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids the facts cycle)
from fastapi import Depends, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import routers.ai_library_router as R  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from models_new import AiLibraryShare, AiLibraryUpload, Base, GenerationClient, User, UserFeatureAccess, UserRole  # noqa: E402
from utils.permissions import require_ai_library_access  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine, tables=[
    User.__table__, UserRole.__table__, UserFeatureAccess.__table__, GenerationClient.__table__,
    AiLibraryUpload.__table__, AiLibraryShare.__table__,
])

db = SessionLocal()
admin = User(email="admin@example.test", name="Admin", hashed_password="x", is_active=True, is_admin=True)
alice = User(email="alice@example.test", name="Alice", hashed_password="x", is_active=True, is_admin=False)
bob = User(email="bob@example.test", name="Bob", hashed_password="x", is_active=True, is_admin=False)
db.add_all([admin, alice, bob])
db.flush()
db.add(UserRole(user_id=admin.id, role="admin"))
# Round 9 (SEC-B3-03): the stream re-checks the link holder's real AI Library grant.
db.add_all([UserFeatureAccess(user_id=alice.id, feature="ai_library"), UserFeatureAccess(user_id=bob.id, feature="ai_library")])
FILES = [
    # (owner, file, mime, status, expected preview kind)
    (alice, "clip.mp4", "video/mp4", "complete", "video"),
    (alice, "photo.JPG", "image/jpeg", "complete", "image"),
    (alice, "song.mp3", "audio/mpeg", "complete", "audio"),
    (alice, "deck.pdf", "application/pdf", "complete", "pdf"),
    (alice, "notes.txt", "text/html", "complete", "text"),        # stored type must not be trusted
    (alice, "Chroma.rar", "application/x-rar", "complete", None),
    (alice, "raw.mkv", "video/x-matroska", "complete", None),      # browsers can't play it
    (alice, "pic.heic", "image/heic", "complete", None),
    (alice, "vector.svg", "image/svg+xml", "complete", None),      # could carry script
    (alice, "page.html", "text/html", "complete", None),
    (alice, "half.mp4", "video/mp4", "pending", None),             # not uploaded yet
    (admin, "admin.png", "image/png", "complete", "image"),
]
IDS = {}
for i, (owner, name, mime, status, _kind) in enumerate(FILES):
    row = AiLibraryUpload(
        user_id=owner.id, user_name=owner.name, upload_date=date(2026, 11, 20), file_name=name, mime_type=mime,
        size_bytes=1000, status=status, drive_file_id=f"drive-{i}" if status == "complete" else None,
        drive_web_link="https://drive.google.com/x", created_at=datetime(2026, 11, 20, 6, i),
    )
    db.add(row)
    db.flush()
    IDS[name] = row.id
db.commit()
USERS = {"admin": admin.id, "alice": alice.id, "bob": bob.id}
db.close()

# ── wiring: real router, fake Drive ──
request_sessions: list[Session] = []
current = {"user_id": USERS["alice"]}


def override_db():
    session = SessionLocal()
    request_sessions.append(session)
    try:
        yield session
    finally:
        session.close()


def override_access(db: Session = Depends(get_operational_db)):
    return db.query(User).filter(User.id == current["user_id"]).one()


drive_calls = []
drive_failure = {"error": None}
held_at_stream = []


def fake_token(_db):
    return "access-token", {}


def fake_open_media(access_token, file_id, range_header=None):
    drive_calls.append({"file": file_id, "range": range_header})
    held_at_stream.append(request_sessions[-1].in_transaction())
    if drive_failure["error"]:
        raise drive_failure["error"]
    body = b"0123456789" * 10
    if range_header:
        start, _, end = range_header[len("bytes="):].partition("-")
        start = int(start or 0)
        end = min(int(end) if end else len(body) - 1, len(body) - 1)
        part = body[start:end + 1]
        return 206, {"content-length": str(len(part)), "content-range": f"bytes {start}-{end}/{len(body)}"}, iter([part])
    return 200, {"content-length": str(len(body))}, iter([body])


R.drive.connected_access_token = fake_token
R.drive.open_media = fake_open_media

app = FastAPI()
app.include_router(R.router)
app.dependency_overrides[get_operational_db] = override_db
app.dependency_overrides[require_ai_library_access] = override_access
client = TestClient(app)


def as_user(name):
    current["user_id"] = USERS[name]


def link(name):
    return client.get(f"/api/ai-library/uploads/{IDS[name]}/preview-link")


# ── 1. which files are previewable, and the list says so ──
as_user("alice")
items = {i["fileName"]: i for i in client.get("/api/ai-library/uploads", params={"pageSize": 200}).json()["items"]}
for owner, name, _mime, _status, kind in FILES:
    if owner is alice:
        check(items[name]["previewKind"] == kind, f"{name}: previewKind {kind!r}")
        res = link(name)
        check((res.status_code == 200) == (kind is not None),
              f"{name}: preview link {'given' if kind else 'refused'} ({res.status_code})")

# ── 2. who may preview ──
as_user("bob")
check(link("clip.mp4").status_code == 404, "another user's upload: not found")
as_user("admin")
check(link("clip.mp4").status_code == 200, "admin can preview anyone's upload")
as_user("alice")
check(link("admin.png").status_code == 404, "a normal user can't preview the admin's upload")

# ── 3. streaming, Range, headers, session released ──
url = link("clip.mp4").json()["url"]
check(url.startswith("/api/ai-library/preview/"), "link points at the preview stream")
res = client.get(url)  # no session: the signed link is the permission
check(res.status_code == 200 and res.content == b"0123456789" * 10, "full file streams from Drive")
check(res.headers["content-type"].startswith("video/mp4"), "video served as video/mp4")
check(res.headers["accept-ranges"] == "bytes", "seeking advertised")
check("default-src 'none'" in res.headers["content-security-policy"] and res.headers["x-content-type-options"] == "nosniff",
      "safety headers set")
check(drive_calls[-1] == {"file": f"drive-{FILES.index(next(f for f in FILES if f[1] == 'clip.mp4'))}", "range": None},
      "asked Drive for the right file")
res = client.get(url, headers={"Range": "bytes=10-19"})
check(res.status_code == 206 and res.content == b"0123456789" and res.headers["content-range"] == "bytes 10-19/100",
      "Range passed through: 206 with the requested bytes")
client.get(url, headers={"Range": "bytes=0-5, 10-20"})
check(drive_calls[-1]["range"] is None, "an odd multi-range header is dropped, not forwarded")
check(not any(held_at_stream), "database session released before streaming")

text = client.get(link("notes.txt").json()["url"])
check(text.headers["content-type"].startswith("text/plain"), "text always served as plain text (stored text/html ignored)")
check(drive_calls[-1]["range"] == f"bytes=0-{R.TEXT_PREVIEW_MAX_BYTES - 1}", "text preview capped to the first 512 KB")
check(client.get(link("deck.pdf").json()["url"]).headers["content-type"] == "application/pdf", "pdf served as pdf")

# ── 4. links: tampered, expired ──
check(client.get(url[:-3] + "abc").status_code == 404, "tampered link refused")
real_loads = R.URLSafeTimedSerializer.loads
R.URLSafeTimedSerializer.loads = lambda self, *a, **k: (_ for _ in ()).throw(R.SignatureExpired("old"))
check(client.get(url).status_code == 410, "expired link: 410 with a 'open it again' message")
R.URLSafeTimedSerializer.loads = real_loads

# ── 5. Drive problems surface as clean errors ──
drive_failure["error"] = R.drive.DriveError(404, "File not found")
res = client.get(url)
check(res.status_code == 502 and "Google Drive" in res.json()["detail"], "Drive error -> 502 with Drive's message")
drive_failure["error"] = None

# ── Round 9 (SEC-B3-03): a link stops working once its holder loses access ──
as_user("alice")
live_url = link("clip.mp4").json()["url"]
check(client.get(live_url).status_code == 200, "a fresh link streams")
with SessionLocal() as s_rev:
    s_rev.query(UserFeatureAccess).filter_by(user_id=alice.id, feature="ai_library").delete()
    s_rev.commit()
check(client.get(live_url).status_code == 404, "after the AI Library grant is removed, the same link is refused")
with SessionLocal() as s_rev:
    s_rev.add(UserFeatureAccess(user_id=alice.id, feature="ai_library"))
    s_rev.query(User).filter_by(id=alice.id).update({"is_active": False})
    s_rev.commit()
check(client.get(live_url).status_code == 404, "... and once the person is deactivated")

print("\nall AI Library preview checks passed")
