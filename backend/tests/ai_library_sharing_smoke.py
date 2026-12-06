"""AI Library file manager + sharing single files.

Run from backend/:  python tests/ai_library_sharing_smoke.py

Covers: /files scope=mine (own uploads; admin sees all; only complete files;
share counts; canShare), who may share (owner or admin, not a recipient or a
stranger), share targets (only people with AI Library access), setting and
removing recipients, scope=shared showing exactly the shared files (never the
sharer's other uploads), previewing a shared file, and that the existing
history list is unchanged (a recipient doesn't see shared files there).
In-memory SQLite + dependency overrides; Drive is not touched.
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
from models_new import (  # noqa: E402
    AiLibraryActivity, AiLibraryFolderShare, AiLibraryShare, AiLibraryUpload, Base, GenerationClient, User,
    UserFeatureAccess, UserRole,
)
from utils.permissions import require_ai_library_access  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine, tables=[
    User.__table__, UserRole.__table__, UserFeatureAccess.__table__, GenerationClient.__table__,
    AiLibraryUpload.__table__, AiLibraryShare.__table__, AiLibraryFolderShare.__table__,
    AiLibraryActivity.__table__,
])

db = SessionLocal()
admin = User(email="admin@x.test", name="Admin", hashed_password="x", is_active=True, is_admin=True, is_deleted=False)
alice = User(email="alice@x.test", name="Alice", hashed_password="x", is_active=True, is_deleted=False)
bob = User(email="bob@x.test", name="Bob", hashed_password="x", is_active=True, is_deleted=False)
carol = User(email="carol@x.test", name="Carol", hashed_password="x", is_active=True, is_deleted=False)  # no AI Library
gone = User(email="gone@x.test", name="Gone", hashed_password="x", is_active=False, is_deleted=False)
db.add_all([admin, alice, bob, carol, gone])
db.flush()
db.add(UserRole(user_id=admin.id, role="admin"))
for u in (alice, bob, gone):
    db.add(UserFeatureAccess(user_id=u.id, feature="ai_library"))
IDS = {}
for owner, name, status in [
    (alice, "alice-a.mp4", "complete"), (alice, "alice-b.jpg", "complete"), (alice, "alice-pending.mp4", "pending"),
    (bob, "bob-a.pdf", "complete"), (admin, "admin-a.png", "complete"),
]:
    row = AiLibraryUpload(
        user_id=owner.id, user_name=owner.name, client_name="Buffer", upload_date=date(2026, 11, 20),
        file_name=name, size_bytes=1000, status=status, drive_file_id=f"d-{name}" if status == "complete" else None,
        folder_path=f"AI Library / 2026-11-20 / {owner.name} / Buffer / Videos", created_at=datetime(2026, 11, 20, 6, 0),
    )
    db.add(row)
    db.flush()
    IDS[name] = row.id
db.commit()
U = {"admin": admin.id, "alice": alice.id, "bob": bob.id, "carol": carol.id, "gone": gone.id}
db.close()

current = {"user_id": U["alice"]}


def override_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def override_access(db: Session = Depends(get_operational_db)):
    return db.query(User).filter(User.id == current["user_id"]).one()


app = FastAPI()
app.include_router(R.router)
app.dependency_overrides[get_operational_db] = override_db
app.dependency_overrides[require_ai_library_access] = override_access
client = TestClient(app)


def as_user(name):
    current["user_id"] = U[name]


def files(scope):
    res = client.get("/api/ai-library/files", params={"scope": scope})
    assert res.status_code == 200, res.text
    return {i["fileName"]: i for i in res.json()["items"]}


def share(name, *people):
    return client.put(f"/api/ai-library/uploads/{IDS[name]}/shares", json={"userIds": [U[p] for p in people]})


# ── file manager: mine ──
as_user("alice")
mine = files("mine")
check(set(mine) == {"alice-a.mp4", "alice-b.jpg"}, "mine: own complete files only (no pending, no others')")
check(mine["alice-a.mp4"]["folderPath"].endswith("/ Videos") and mine["alice-a.mp4"]["canShare"], "folder path + canShare")
check(files("shared") == {}, "nothing shared with Alice yet")
as_user("admin")
check(set(files("mine")) == {"alice-a.mp4", "alice-b.jpg", "bob-a.pdf", "admin-a.png"}, "admin sees everyone's files")

# ── share targets ──
as_user("alice")
targets = {u["name"] for u in client.get("/api/ai-library/share-targets").json()["users"]}
check(targets == {"Admin", "Bob"}, f"share targets: people with AI Library access, not self/inactive/no-access ({targets})")

# ── sharing ──
res = share("alice-a.mp4", "bob")
check(res.status_code == 200 and [s["name"] for s in res.json()["shares"]] == ["Bob"], "Alice shares one file with Bob")
check(share("alice-a.mp4", "carol").status_code == 400, "can't share with someone without AI Library access")
check(files("mine")["alice-a.mp4"]["shareCount"] == 1, "share count shown on the owner's file")
check(client.put(f"/api/ai-library/uploads/{IDS['alice-pending.mp4']}/shares", json={"userIds": [U['bob']]}).status_code == 400,
      "a file that isn't uploaded yet can't be shared")

as_user("bob")
shared = files("shared")
check(set(shared) == {"alice-a.mp4"}, "Bob sees exactly the shared file - not Alice's other upload")
check(shared["alice-a.mp4"]["sharedBy"]["name"] == "Alice" and shared["alice-a.mp4"]["canShare"] is False,
      "shared-by shown; recipient can't re-share")
check(share("alice-a.mp4", "admin").status_code == 404, "recipient can't change who it's shared with")
check(client.get(f"/api/ai-library/uploads/{IDS['alice-a.mp4']}/preview-link").status_code == 200, "recipient can preview the shared file")
check(client.get(f"/api/ai-library/uploads/{IDS['alice-b.jpg']}/preview-link").status_code == 404, "but not Alice's unshared file")
history = {i["fileName"] for i in client.get("/api/ai-library/uploads", params={"pageSize": 200}).json()["items"]}
check(history == {"bob-a.pdf"}, "upload history unchanged: Bob still sees only his own uploads there")

as_user("admin")
check(share("alice-b.jpg", "bob").status_code == 200, "an admin can share anyone's file")
as_user("bob")
check(set(files("shared")) == {"alice-a.mp4", "alice-b.jpg"}, "Bob now sees both shared files")

as_user("alice")
res = share("alice-a.mp4")  # empty list = un-share everyone
check(res.status_code == 200 and res.json()["shares"] == [], "un-share by saving an empty list")
as_user("bob")
check(set(files("shared")) == {"alice-b.jpg"}, "un-shared file disappears for the recipient")
check(client.get(f"/api/ai-library/uploads/{IDS['alice-a.mp4']}/preview-link").status_code == 404, "and can't be previewed any more")

as_user("carol")
check(client.get(f"/api/ai-library/uploads/{IDS['alice-b.jpg']}/shares").status_code == 404, "strangers can't see a file's share list")

# ── recipients: no Drive link, names right ──
as_user("bob")
item = files("shared")["alice-b.jpg"]
check(item["driveLink"] is None and item["sharedVia"] == {"type": "file"}, "recipient gets no Drive link; shared as a file")
check(item["sharedBy"]["name"] == "Admin" and item["userName"] == "Alice", "names: shared by Admin, uploaded by Alice")

# ── folder sharing ──
# More files: Alice has two in her 2026-11-20 folder; Bob has one filed under
# the same path (odd on purpose) and must never leak through Alice's share.
db = SessionLocal()
for owner_id, owner_name, name, path in [
    (U["alice"], "Alice", "alice-c.mp4", "AI Library / 2026-11-20 / Alice / Buffer / Videos"),
    (U["alice"], "Alice", "alice-other.png", "AI Library / 2026-11-21 / Alice / Other / Images"),
    (U["bob"], "Bob", "bob-same-folder.mp4", "AI Library / 2026-11-20 / Alice / Buffer / Videos"),
]:
    row = AiLibraryUpload(user_id=owner_id, user_name=owner_name, upload_date=date(2026, 11, 20), file_name=name,
                          size_bytes=10, status="complete", drive_file_id=f"d-{name}", folder_path=path,
                          created_at=datetime(2026, 11, 21, 6, 0))
    db.add(row)
    db.flush()
    IDS[name] = row.id
db.commit()
db.close()

ALICE_DAY = "AI Library / 2026-11-20 / Alice"
as_user("alice")
res = client.put("/api/ai-library/folder-shares", json={"path": ALICE_DAY, "userIds": [U["admin"]]})
check(res.status_code == 200 and [s["name"] for s in res.json()["shares"]] == ["Admin"], "Alice shares her 2026-11-20 folder with Admin")
info = client.get("/api/ai-library/folder-shares", params={"path": ALICE_DAY}).json()
check(info["fileCount"] == 3 and info["everyonesFiles"] is False, "a user's folder share covers only their own files (3, not Bob's)")
check(client.put("/api/ai-library/folder-shares", json={"path": "AI Library / 2026-11-20 / Bob", "userIds": [U["admin"]]}).status_code == 404,
      "can't share a folder holding none of your files")
check(any(f["path"] == ALICE_DAY and f["count"] == 1 for f in client.get("/api/ai-library/files").json()["folderShares"]),
      "the shared folder is marked in Alice's file manager")

as_user("admin")
admin_shared = files("shared")
check(set(admin_shared) == {"alice-a.mp4", "alice-b.jpg", "alice-c.mp4"},
      f"admin sees exactly the folder's files of Alice - not Bob's file in the same path, not her other folders ({sorted(admin_shared)})")
check(admin_shared["alice-c.mp4"]["sharedVia"] == {"type": "folder", "folder": "Alice"}, "shown as shared via the folder")

# Files added later to a shared folder show up too.
db = SessionLocal()
late = AiLibraryUpload(user_id=U["alice"], user_name="Alice", upload_date=date(2026, 11, 20), file_name="alice-late.jpg",
                       size_bytes=10, status="complete", drive_file_id="d-late",
                       folder_path="AI Library / 2026-11-20 / Alice / Buffer / Images", created_at=datetime(2026, 11, 22))
db.add(late)
db.commit()
IDS["alice-late.jpg"] = late.id
db.close()
check("alice-late.jpg" in files("shared"), "a file added later to the shared folder appears for the recipient")

# A folder recipient can preview/download files in it, nothing outside it.
as_user("alice")
client.put("/api/ai-library/folder-shares", json={"path": ALICE_DAY, "userIds": [U["admin"], U["bob"]]})
as_user("bob")
check(client.get(f"/api/ai-library/uploads/{IDS['alice-late.jpg']}/preview-link").status_code == 200, "folder recipient can preview a file in it")
check(client.get(f"/api/ai-library/uploads/{IDS['alice-other.png']}/download-link").status_code == 404,
      "but not download a file outside the shared folder")
dl = client.get(f"/api/ai-library/uploads/{IDS['alice-c.mp4']}/download-link")
check(dl.status_code == 200 and dl.json()["url"].startswith("/api/ai-library/preview/"), "folder recipient gets a download link")

# An admin's folder share covers everyone's files in it.
as_user("admin")
res = client.put("/api/ai-library/folder-shares", json={"path": "AI Library / 2026-11-20", "userIds": [U["bob"]]})
check(res.status_code == 200, "admin shares a whole day folder")
as_user("bob")
check({"alice-c.mp4", "alice-late.jpg"} <= set(files("shared")), "admin's folder share reaches everyone's files in it")

as_user("alice")
client.put("/api/ai-library/folder-shares", json={"path": ALICE_DAY, "userIds": []})
as_user("admin")
check("alice-c.mp4" not in files("shared"), "un-sharing the folder removes its files for the recipient")

# ── download link + stream (Drive faked) ──
R.drive.connected_access_token = lambda _db: ("tok", {})
R.drive.open_media = lambda token, file_id, rng=None: (200, {"content-length": "3"}, iter([b"abc"]))
as_user("alice")
link_url = client.get(f"/api/ai-library/uploads/{IDS['alice-a.mp4']}/download-link").json()["url"]
got = client.get(link_url)
check(got.status_code == 200 and got.content == b"abc", "download streams the file")
check(got.headers["content-disposition"].startswith('attachment; filename="alice-a.mp4"'), "download is an attachment with the file name")
check(got.headers["content-type"] == "application/octet-stream", "downloads are never rendered inline")

# ── activity record (admin only) ──
as_user("bob")
check(client.get("/api/ai-library/activity").status_code == 403, "non-admins can't read the activity record")
as_user("admin")
act = client.get("/api/ai-library/activity", params={"pageSize": 200}).json()
kinds = {}
for row in act["items"]:
    kinds.setdefault(row["action"], []).append(row)
check(len(kinds.get("share_file", [])) >= 2 and len(kinds.get("unshare_file", [])) >= 1, "file shares and un-shares recorded")
check(len(kinds.get("share_folder", [])) >= 1 and len(kinds.get("unshare_folder", [])) >= 1, "folder shares and un-shares recorded")
first_share = next(r for r in kinds["share_file"] if r["fileName"] == "alice-a.mp4")
check(first_share["actor"]["name"] == "Alice" and first_share["target"]["name"] == "Bob" and first_share["ownerName"] == "Alice",
      "record names who shared, with whom, and whose file")
downloads = kinds.get("download", [])
check(any(r["actor"]["name"] == "Bob" and r["fileName"] == "alice-c.mp4" for r in downloads), "Bob's download recorded")
check(any(r["actor"]["name"] == "Alice" and r["fileName"] == "alice-a.mp4" for r in downloads), "Alice's download recorded")
previews = [r for r in kinds.get("preview", []) if r["actor"]["name"] == "Bob" and r["fileName"] == "alice-late.jpg"]
check(len(previews) == 1, "previews recorded")
as_user("bob")
client.get(f"/api/ai-library/uploads/{IDS['alice-late.jpg']}/preview-link")
as_user("admin")
again = [r for r in client.get("/api/ai-library/activity", params={"action": "preview", "pageSize": 200}).json()["items"]
         if r["actor"]["name"] == "Bob" and r["fileName"] == "alice-late.jpg"]
check(len(again) == 1, "repeat previews within 10 minutes aren't logged twice")
filtered = client.get("/api/ai-library/activity", params={"userId": U["bob"], "action": "download"}).json()
check(filtered["total"] >= 1 and all(r["action"] == "download" for r in filtered["items"]), "activity filters by person and action")
check(any(p["name"] == "Bob" for p in act["people"]), "people list for the filter")
searched = client.get("/api/ai-library/activity", params={"q": "alice-late"}).json()
check(searched["total"] >= 1 and all("alice-late" in (r["fileName"] or "") for r in searched["items"]), "activity search by file name")

# ── someone already shared with loses AI Library access ──
as_user("alice")
check(share("alice-a.mp4", "bob").status_code == 200, "Alice shares a file with Bob again")
check(client.put("/api/ai-library/folder-shares",
                 json={"path": "AI Library / 2026-11-20 / Alice", "userIds": [U["bob"]]}).status_code == 200,
      "…and her folder with Bob")
db = SessionLocal()
db.query(UserFeatureAccess).filter(UserFeatureAccess.user_id == U["bob"], UserFeatureAccess.feature == "ai_library").delete()
db.commit()
db.close()
listed = client.get(f"/api/ai-library/uploads/{IDS['alice-a.mp4']}/shares").json()["shares"]
check([(x["name"], x["hasAccess"]) for x in listed] == [("Bob", False)], "the share list marks Bob as having lost access")
check(share("alice-a.mp4", "bob", "admin").status_code == 200,
      "saving with Bob still on the list works (it used to fail with 'can't open AI Library')")
check(share("alice-a.mp4", "admin").status_code == 200
      and [x["name"] for x in client.get(f"/api/ai-library/uploads/{IDS['alice-a.mp4']}/shares").json()["shares"]] == ["Admin"],
      "…and Bob can be removed")
check(share("alice-a.mp4", "admin", "bob").status_code == 400, "but he can't be newly added while he has no access")
check(client.put("/api/ai-library/folder-shares",
                 json={"path": "AI Library / 2026-11-20 / Alice", "userIds": [U["bob"], U["admin"]]}).status_code == 200,
      "the same for a folder share")

print("\nall AI Library sharing checks passed")
