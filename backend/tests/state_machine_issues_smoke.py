"""Saved lifecycle-issue log (state_machines/persist.py + /api/state-machines/issues).

Run from backend/:  python tests/state_machine_issues_smoke.py

1. A disallowed status write is NOT written to the DB inside the write (memory
   only), then saved by flush: one row per distinct problem, with count,
   first/last seen, sample row ids and the file:line in OUR code that did it.
2. Repeats merge into the same row; a resolved issue that happens again is
   reopened automatically.
3. The background thread saves on its own (no API call needed).
4. Database down: nothing raises, items are kept and saved once it is back;
   the buffer is bounded.
5. API: admin-only; list / filter / resolve (with note) / reopen.
In-memory SQLite; nothing real is touched.
"""

import os
import sys
import time
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
os.environ["STATE_MACHINE_FLUSH_SECONDS"] = "0.3"
# This test checks persistence itself, against its own in-memory database (set up
# below), so it turns saving on; every other test script has it off by default.
os.environ["STATE_MACHINE_PERSIST"] = "on"
os.environ.pop("STATE_MACHINE_ENFORCE", None)
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import database_config  # noqa: E402
import state_machines  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from models_new import AiLibraryUpload, Base, User, UserRole  # noqa: E402
from routers import state_machines_router as R  # noqa: E402
from state_machines import persist  # noqa: E402
from utils.permissions import get_current_user  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(bind=engine)
Base.metadata.create_all(bind=engine, tables=[User.__table__, UserRole.__table__, AiLibraryUpload.__table__])
database_config.OperationalSessionLocal = SessionLocal
state_machines.install()
Issue = persist.StateMachineIssue


def issue_rows():
    with SessionLocal() as db:
        persist.ensure_table(db.get_bind())
        return db.query(Issue).order_by(Issue.id).all()


def make_upload(db, status):
    upload = AiLibraryUpload(user_id=1, user_name="A", upload_date=date(2026, 11, 18), file_name="f.mp4",
                             size_bytes=1, status=status)
    db.add(upload)
    db.flush()
    return upload


# ── 1. disallowed writes: memory first, then saved with where-in-code ──
persist._flusher = persist._flusher  # (started lazily on the first problem)
with SessionLocal() as db:
    up = make_upload(db, "complete")          # starts in 'complete' (expected 'pending') -> problem 1
    up.status = "failed"                      # complete -> failed is not declared       -> problem 2
    db.commit()
    upload_id = up.id
check(persist.pending_count() == 2, "two distinct problems buffered in memory")
check(issue_rows() == [], "nothing written to the DB inside the status write itself")
check(persist.flush_now() == 2, "flush saves both")
rows = {(r.problem, r.from_state, r.to_state): r for r in issue_rows()}
start = rows.get(("illegal_transition", "(new)", "complete"))
change = rows.get(("illegal_transition", "complete", "failed"))
check(start is not None and change is not None, "one saved row per distinct problem")
check(change.column_name == "AiLibraryUpload.status" and change.count == 1 and change.status == "open",
      "row has column, count and starts open")
check(change.sample_row_ids == [str(upload_id)], f"sample row id recorded ({change.sample_row_ids})")
check(start.sample_row_ids == ["new"], "a row that was not inserted yet is recorded as 'new'")
check(any(loc.startswith("tests/state_machine_issues_smoke.py:") and "<module>" in loc for loc in change.code_locations),
      f"where in OUR code the write happened is recorded ({change.code_locations})")
check(change.first_seen_at and change.last_seen_at and "not declared" in change.detail, "times + readable detail saved")

# ── 2. repeats merge; resolved + happens again -> reopened ──
with SessionLocal() as db:
    for _ in range(3):
        u = make_upload(db, "pending")
        u.status = "complete"
        u.status = "failed"                   # same illegal change, 3 more times on 3 rows
    db.commit()
persist.flush_now()
change = next(r for r in issue_rows() if (r.from_state, r.to_state) == ("complete", "failed"))
check(change.count == 4 and len(change.sample_row_ids) == 4, f"repeats merged into the same row (count {change.count})")
check(len(issue_rows()) == 2, "still exactly 2 rows (no duplicates)")

# ── 5a. API: admin-only, list, resolve ──
with SessionLocal() as db:
    admin = User(email="admin@example.test", name="Admin", hashed_password="x", is_active=True, is_admin=True)
    staff = User(email="staff@example.test", name="Staff", hashed_password="x", is_active=True, is_admin=False)
    db.add_all([admin, staff])
    db.commit()
    ids = {"admin": admin.id, "staff": staff.id}
who = {"id": ids["admin"]}


def current_user_override():
    with SessionLocal() as db:
        user = db.query(User).filter(User.id == who["id"]).one()
        list(getattr(user, "role_assignments", None) or [])   # load roles before detaching (admin check reads them)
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

who["id"] = ids["staff"]
check(client.get("/api/state-machines/issues").status_code == 403, "non-admin cannot see the issue log (403)")
check(client.get("/api/state-machines").status_code == 403, "non-admin cannot see the lifecycle catalogue (403)")
check(client.post(f"/api/state-machines/issues/{change.id}/resolve", json={}).status_code == 403, "non-admin cannot resolve")
who["id"] = ids["admin"]
body = client.get("/api/state-machines/issues").json()
check(body["counts"] == {"open": 2, "resolved": 0, "all": 2} and len(body["issues"]) == 2, "admin lists open issues")
first = body["issues"][0]
check(first["problemLabel"] in ("Status change not allowed", "Unknown status value", "Changed after it was final")
      and first["machineDescription"], "issues carry a readable label + lifecycle description")
res = client.post(f"/api/state-machines/issues/{change.id}/resolve", json={"note": "fixed the retry path"})
check(res.status_code == 200 and res.json()["issue"]["status"] == "resolved"
      and res.json()["issue"]["resolutionNote"] == "fixed the retry path", "admin resolves with a note")
body = client.get("/api/state-machines/issues", params={"state": "resolved"}).json()
check([i["id"] for i in body["issues"]] == [change.id], "resolved filter shows it")
check(client.get("/api/state-machines/issues", params={"machine": "task"}).json()["issues"] == [], "machine filter")

# ── 2b. it happens again -> reopened automatically ──
with SessionLocal() as db:
    u = make_upload(db, "pending")
    u.status = "complete"
    u.status = "failed"
    db.commit()
body = client.get("/api/state-machines/issues").json()      # the API flushes first
again = next(i for i in body["issues"] if i["id"] == change.id)
check(again["status"] == "open" and again["reopenedCount"] == 1 and again["count"] == 5,
      "resolved issue that happens again is reopened automatically (reopenedCount 1)")
res = client.post(f"/api/state-machines/issues/{change.id}/reopen")
check(res.status_code == 200 and res.json()["issue"]["status"] == "open", "manual reopen works")
check(client.post("/api/state-machines/issues/999999/resolve", json={}).status_code == 404, "unknown issue -> 404")

# ── 3. background thread saves without any API call ──
with SessionLocal() as db:
    u = make_upload(db, "pending")
    u.status = "complete"
    u.status = "pending"                      # complete -> pending: a third distinct problem
    db.commit()
deadline = time.time() + 5
while time.time() < deadline and len(issue_rows()) < 3:
    time.sleep(0.1)
check(len(issue_rows()) == 3 and persist.pending_count() == 0, "background thread saved it on its own")

# ── 4. database down: no exception, kept, saved later; buffer bounded ──
real_factory = database_config.OperationalSessionLocal


def broken_factory():
    raise RuntimeError("database unreachable")


persist_thread = persist._flusher
database_config.OperationalSessionLocal = broken_factory
with SessionLocal() as db:
    u = make_upload(db, "complete")           # (new) -> complete again
    db.commit()
check(persist.flush_now() == 0 and persist.pending_count() == 1, "DB down: flush fails quietly, item kept")
check("database unreachable" in (persist.stats()["lastError"] or ""), "last error visible in logger stats")
database_config.OperationalSessionLocal = real_factory
persist.flush_now()
start = next(r for r in issue_rows() if (r.from_state, r.to_state) == ("(new)", "complete"))
check(start.count == 2, "after the DB is back the kept item is saved and merged (count 2)")

old_max = persist.MAX_PENDING_KEYS
persist.MAX_PENDING_KEYS = 3
database_config.OperationalSessionLocal = broken_factory
before = persist.stats()["dropped"]
for i in range(10):
    persist.record(("ai_library_upload", "unknown_state", "(new)", f"weird-{i}", "AiLibraryUpload.status"), "x", object())
check(persist.pending_count() == 3 and persist.stats()["dropped"] - before == 7, "buffer bounded during an outage (extra counted as dropped)")
database_config.OperationalSessionLocal = real_factory
persist.MAX_PENDING_KEYS = old_max
persist.flush_now()

# ── switch off ──
os.environ["STATE_MACHINE_PERSIST"] = "off"
with SessionLocal() as db:
    make_upload(db, "failed")
    db.commit()
check(persist.pending_count() == 0, "STATE_MACHINE_PERSIST=off: nothing buffered")
os.environ["STATE_MACHINE_PERSIST"] = "on"

print("\nall state machine issue log checks passed")
