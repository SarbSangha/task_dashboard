"""AI Library "Export to Excel" (GET /api/ai-library/uploads/export).

Run from backend/:  python tests/ai_library_export_smoke.py

1. The DB session is released BEFORE the workbook is streamed (the rule
   tests/db_session_hold_smoke.py enforces statically - this proves it at
   runtime: under the Supabase pooler every held session is a real client
   connection, so a slow download must not park one).
2. The workbook is still complete and correct after the early release:
   admin vs own-uploads visibility, filter description (which runs DB
   lookups), totals, every row, Drive hyperlinks, sizes.
In-memory SQLite + dependency overrides; nothing real is touched.
"""

import io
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
from openpyxl import load_workbook  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import routers.ai_library_router as R  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from models_new import AiLibraryUpload, Base, GenerationClient, User, UserFeatureAccess, UserRole  # noqa: E402
from utils.permissions import require_ai_library_access  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine, tables=[
    User.__table__, UserRole.__table__, UserFeatureAccess.__table__, GenerationClient.__table__,
    AiLibraryUpload.__table__,
])

db = SessionLocal()
admin = User(email="admin@example.test", name="Admin", hashed_password="x", is_active=True, is_admin=True)
alice = User(email="alice@example.test", name="Alice", hashed_password="x", is_active=True, is_admin=False)
db.add_all([admin, alice])
db.flush()
db.add(UserRole(user_id=admin.id, role="admin"))
acme = GenerationClient(name="Acme") if hasattr(GenerationClient, "name") else GenerationClient()
db.add(acme)
db.flush()
MB = 1024 * 1024
uploads = [
    # (owner, client, file, MB, status, link)
    (alice, acme, "alice-video.mp4", 10, "complete", "https://drive.google.com/file/d/a1"),
    (alice, None, "alice-photo.jpg", 2, "complete", "https://drive.google.com/file/d/a2"),
    (alice, acme, "alice-broken.mov", 5, "failed", None),
    (admin, acme, "admin-deck.pdf", 1, "complete", "https://drive.google.com/file/d/b1"),
]
for i, (owner, client, name, size_mb, status, link) in enumerate(uploads):
    db.add(AiLibraryUpload(
        user_id=owner.id, user_name=owner.name,
        client_id=client.id if client else None, client_name="Acme" if client else None,
        upload_date=date(2026, 11, 10 + i), file_name=name, size_bytes=size_mb * MB,
        status=status, drive_web_link=link, folder_path="AI Library/2026-11",
        created_at=datetime(2026, 11, 10 + i, 6, 0), completed_at=datetime(2026, 11, 10 + i, 6, 5),
    ))
db.commit()
IDS = {"admin": admin.id, "alice": alice.id, "acme": acme.id}
db.close()

# ── wiring: real router, one tracked session per request ──
request_sessions: list[Session] = []
current = {"user_id": IDS["admin"]}


def override_db():
    session = SessionLocal()
    request_sessions.append(session)
    try:
        yield session
    finally:
        session.close()


def override_access(db: Session = Depends(get_operational_db)):
    # Loaded through the request's own session, like the real dependency, so
    # _is_admin()'s lazy role lookup would really hit that session.
    return db.query(User).filter(User.id == current["user_id"]).one()


held_at_stream: list[bool] = []
_real_streaming_response = R.StreamingResponse


def recording_streaming_response(*args, **kwargs):
    # Is the request's session still holding a transaction/connection at the
    # moment the download starts?
    held_at_stream.append(request_sessions[-1].in_transaction())
    return _real_streaming_response(*args, **kwargs)


R.StreamingResponse = recording_streaming_response

app = FastAPI()
app.include_router(R.router)
app.dependency_overrides[get_operational_db] = override_db
app.dependency_overrides[require_ai_library_access] = override_access
client = TestClient(app)


def export(**params):
    res = client.get("/api/ai-library/uploads/export", params=params)
    assert res.status_code == 200, (res.status_code, res.text[:500])
    return res, load_workbook(io.BytesIO(res.content))


def summary_meta(wb):
    ws = wb["Summary"]
    return {ws.cell(row=r, column=1).value: ws.cell(row=r, column=2).value for r in range(3, 8)}


def upload_rows(wb):
    ws = wb["Uploads"]
    header = [c.value for c in ws[1]]
    return [dict(zip(header, [c.value for c in row])) for row in ws.iter_rows(min_row=2)], ws


# ── 1. admin, no filters ──
res, wb = export()
check(held_at_stream[-1] is False, "DB session released BEFORE the workbook is streamed (admin export)")
check(res.headers["content-type"].startswith("application/vnd.openxmlformats"), "response is an .xlsx file")
check("attachment" in res.headers.get("content-disposition", ""), "sent as a download")
meta = summary_meta(wb)
check(meta.get("Generated by") == "Admin (admin@example.test)", "Summary: 'Generated by' filled")
check(meta.get("Visibility") == "Everyone's uploads", "Summary: admin sees everyone's uploads (role check ran before release)")
check(meta.get("Filters") == "None (everything)", "Summary: no filters")
rows, ws = upload_rows(wb)
check(len(rows) == 4, "Uploads sheet: all 4 uploads listed")
check({r["File"] for r in rows} == {u[2] for u in uploads}, "Uploads sheet: every file name present")
video = next(r for r in rows if r["File"] == "alice-video.mp4")
check(video["Size (MB)"] == 10 and video["Client"] == "Acme" and video["Uploaded by"] == "Alice", "row values correct after release")
check(video["File type"] == "Video", "file type (computed before release) correct")
link_cells = [c for c in ws["J"][1:] if c.value == "Open in Drive"]
check(len(link_cells) == 3 and all(c.hyperlink for c in link_cells), "Drive links are clickable hyperlinks")
totals = {wb["Summary"].cell(row=r, column=1).value: wb["Summary"].cell(row=r, column=2).value for r in range(9, 20)}
check(totals.get("Uploads") == 4 and totals.get("Failed") == 1 and totals.get("Total size (MB)") == 18, "Summary totals correct")

# ── 2. admin with filters that need DB lookups in describe() ──
res, wb = export(clientId=IDS["acme"], userId=IDS["alice"])
check(held_at_stream[-1] is False, "DB session released before streaming (filtered export)")
filters_text = summary_meta(wb).get("Filters") or ""
check("Client: Acme" in filters_text and "Uploaded by: Alice" in filters_text,
      "filter description looked up client + user names before release")
rows, _ = upload_rows(wb)
check({r["File"] for r in rows} == {"alice-video.mp4", "alice-broken.mov"}, "filtered rows correct")

# ── 3. non-admin: only own uploads ──
current["user_id"] = IDS["alice"]
res, wb = export()
check(held_at_stream[-1] is False, "DB session released before streaming (non-admin export)")
check(summary_meta(wb).get("Visibility") == "Your uploads", "non-admin: 'Your uploads'")
rows, _ = upload_rows(wb)
check(len(rows) == 3 and all(r["Uploaded by"] == "Alice" for r in rows), "non-admin sees only their own 3 uploads")

# ── 4. empty result still produces a valid file ──
res, wb = export(q="does-not-exist")
rows, _ = upload_rows(wb)
check(rows == [] and held_at_stream[-1] is False, "empty export: valid workbook, session released")

print("\nall AI Library export checks passed")
