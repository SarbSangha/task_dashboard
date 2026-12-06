"""Flow files uploaded by the extension (providers/flow/asset_upload.py).

Run from backend/:  python tests/flow_asset_upload_smoke.py

Flow's file links need a Google sign-in, so the server can't copy them; the
extension downloads them in the browser and uploads them here.
"""

import os
import sys
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, Numeric, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401
from models_new import Base, ITPortalTool, User  # noqa: E402
from providers.flow import asset_upload as AU  # noqa: E402
from providers.flow.models import FlowGeneration  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def make_row(db, model, n, **values):
    for column in model.__table__.columns:
        if column.primary_key or column.name in values or column.foreign_keys:
            continue
        is_identity = column.name.endswith(("_id", "_uuid")) or column.name in {"identifier", "reference"}
        if is_identity and column.type.python_type is str:
            values[column.name] = f"{column.name}-{n}"
        elif not (column.nullable or column.default is not None or column.server_default is not None):
            t = column.type
            values[column.name] = (False if isinstance(t, Boolean) else n if isinstance(t, (Integer, Numeric, Float))
                                   else datetime.utcnow() if isinstance(t, DateTime) else date.today()
                                   if isinstance(t, Date) else f"{column.name}-{n}")
    row = model(**values)
    db.add(row)
    db.flush()
    return row


VIDEO = "8213eeef-4046-44a1-8f10-dc9f8030908d"
BROKEN = "e5fb55b2-a64d-4279-bdf3-e0c598db76f2"
DONE = "2329a04d-c59f-44ad-8f20-2ac95f36d81c"
IMAGE = "aaaaaaaa-1111-2222-3333-444444444444"
with SessionLocal() as db:
    person = User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")
    db.add(person)
    db.flush()
    tool = make_row(db, ITPortalTool, 1, name="Flow", slug="flow")
    # Round 10 (SEC-027): uploads need the capture's owner (or an admin / someone
    # assigned to Flow), so the uploading person owns these captures.
    own = {"owner_user_id": person.id}
    rows = {
        VIDEO: make_row(db, FlowGeneration, 1, provider="flow", tool_id=tool.id, primary_media_id=VIDEO, media_type="video",
                        metadata_json={"rmwSettings": {"type": "video"}}, **own),
        BROKEN: make_row(db, FlowGeneration, 2, provider="flow", tool_id=tool.id, primary_media_id=BROKEN, media_type="video",
                         mirrored_asset_key="flow-mirror/44/0175b4d9-asset.html", asset_mirror_status="mirrored", **own),
        DONE: make_row(db, FlowGeneration, 3, provider="flow", tool_id=tool.id, primary_media_id=DONE, media_type=None,
                       mirrored_asset_key="flow-mirror/43/x-asset.jpg", **own),
        IMAGE: make_row(db, FlowGeneration, 4, provider="flow", tool_id=tool.id, primary_media_id=IMAGE, media_type=None, **own),
    }
    db.commit()
    IDS = {k: v.id for k, v in rows.items()}

stored = {}
AU.r2_storage.is_configured = lambda: True
AU.r2_storage.put_object = lambda key, data, content_type=None, client=None: stored.__setitem__(key, (len(data), content_type))
AU.resolve_flow_tool = lambda db: db.query(ITPortalTool).filter(ITPortalTool.slug == "flow").one()
AU.resolve_flow_actor = lambda **kw: kw["db"].query(User).first()

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from database_config import get_operational_db  # noqa: E402


def override_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


main.app.dependency_overrides[get_operational_db] = override_db
api = TestClient(main.app)
BASE = "/api/providers/flow/capture/assets"

r = api.post(f"{BASE}/needed", json={"media_ids": [VIDEO, BROKEN, DONE, IMAGE, "not-captured"], "usage_ticket": "t"})
needed = {n["mediaId"]: n["kinds"] for n in r.json()["needed"]}
check(r.status_code == 200 and needed.get(VIDEO) == ["video", "thumbnail"], "a captured video with no file needs its video and thumbnail")
check(needed.get(BROKEN) == ["video", "thumbnail"], "row 44's stored HTML page counts as missing, so it gets replaced")
check(DONE not in needed and "not-captured" not in needed, "files already stored, and uncaptured media, are not asked for")
check(needed.get(IMAGE) == ["image"], "an image generation needs just the image")

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000
r = api.post(f"{BASE}/{VIDEO}", data={"kind": "video", "usage_ticket": "t"}, files={"file": ("v.mp4", MP4, "video/mp4")})
check(r.status_code == 200 and r.json()["bytes"] == len(MP4), "the video uploads")
r = api.post(f"{BASE}/{VIDEO}", data={"kind": "thumbnail"}, files={"file": ("t.jpg", b"\xff\xd8\xff" + b"0" * 500, "image/jpeg")})
check(r.status_code == 200, "the thumbnail uploads")
with SessionLocal() as db:
    row = db.get(FlowGeneration, IDS[VIDEO])
    check(row.mirrored_asset_key.startswith(f"flow-mirror/{row.id}/") and row.mirrored_asset_key.endswith("-asset.mp4")
          and row.mirrored_thumbnail_key.endswith("-thumb.jpg") and row.asset_mirror_status == "mirrored",
          "stored under the same keys the copy step uses, so the card shows them")
    check(stored[row.mirrored_asset_key] == (len(MP4), "video/mp4"), "the bytes went to storage as video/mp4")

check(api.post(f"{BASE}/{BROKEN}", data={"kind": "video"}, files={"file": ("x.html", b"<html>sign in</html>", "text/html")}).status_code == 400,
      "an HTML page is refused")
check(api.post(f"{BASE}/{BROKEN}", data={"kind": "thumbnail"}, files={"file": ("v.mp4", MP4, "video/mp4")}).status_code == 400,
      "a video sent as a thumbnail is refused")
check(api.post(f"{BASE}/not-captured", data={"kind": "video"}, files={"file": ("v.mp4", MP4, "video/mp4")}).status_code == 404,
      "media the dashboard never captured is refused (nothing is created)")
check(api.post(f"{BASE}/{BROKEN}", data={"kind": "video"}, files={"file": ("v.mp4", b"", "video/mp4")}).status_code == 400,
      "an empty file is refused")
r = api.post(f"{BASE}/{BROKEN}", data={"kind": "video"}, files={"file": ("v.mp4", MP4, "video/mp4")})
with SessionLocal() as db:
    check(r.status_code == 200 and db.get(FlowGeneration, IDS[BROKEN]).mirrored_asset_key.endswith(".mp4"),
          "row 44's HTML is replaced by the real video")

# Round 10 (SEC-027): no overwriting, no SVG, bytes must match, only the owner / assigned.
JPG = b"\xff\xd8\xff" + b"0" * 500
check(api.post(f"{BASE}/{DONE}", data={"kind": "image"}, files={"file": ("x.jpg", JPG, "image/jpeg")}).status_code == 409,
      "SEC-027: a generation's good stored file can't be replaced")
check(api.post(f"{BASE}/{IMAGE}", data={"kind": "image"}, files={"file": ("x.svg", b"<svg onload=alert(1)>", "image/svg+xml")}).status_code == 400,
      "... SVG is refused")
check(api.post(f"{BASE}/{IMAGE}", data={"kind": "image"}, files={"file": ("x.jpg", b"<html>not a jpeg</html>", "image/jpeg")}).status_code == 400,
      "... a file whose bytes aren't what its label says is refused")
with SessionLocal() as db:
    stranger = User(email="s@example.com", name="Stranger", hashed_password="x", is_admin=False, position="user")
    db.add(stranger)
    db.commit()
    stranger_id = stranger.id
AU.resolve_flow_actor = lambda **kw: kw["db"].get(User, stranger_id)  # the stranger has no Flow assignment
check(api.post(f"{BASE}/{IMAGE}", data={"kind": "image"}, files={"file": ("x.jpg", JPG, "image/jpeg")}).status_code == 403,
      "... someone who neither owns the capture nor is assigned to Flow can't upload its file")

# Round 11 (SEC-R11-B4-07): a good file stored by a concurrent upload during ours is kept,
# and our just-uploaded object is deleted (not orphaned).
AU.resolve_flow_actor = lambda **kw: kw["db"].query(User).first()
deleted = []
AU.r2_storage.delete_object = lambda key, client=None: deleted.append(key)


def racing_put(key, data, content_type=None, client=None):
    stored[key] = (len(data), content_type)
    with SessionLocal() as other:          # the other upload finishes while ours is in flight
        other.get(FlowGeneration, IDS[IMAGE]).mirrored_asset_key = "flow-mirror/x/other-asset.jpg"
        other.commit()


AU.r2_storage.put_object = racing_put
r = api.post(f"{BASE}/{IMAGE}", data={"kind": "image"}, files={"file": ("x.jpg", JPG, "image/jpeg")})
with SessionLocal() as db:
    kept = db.get(FlowGeneration, IDS[IMAGE]).mirrored_asset_key
check(r.status_code == 409 and kept == "flow-mirror/x/other-asset.jpg" and len(deleted) == 1 and deleted[0] in stored,
      "SEC-R11-B4-07: a good file that landed during the upload is kept; the just-uploaded object is deleted")
main.app.dependency_overrides.clear()
print("\nAll Flow asset upload checks passed.")
