"""Admin realtime notifications + the admin_workflow_service import cycle.

Run from backend/:  python tests/admin_notification_smoke.py

1. services.admin_workflow_service can be imported FIRST, on its own. It used
   to crash: it imported routers.tasks_router at load, loading routers/ runs
   routers/__init__ -> auth_router -> admin_workflow_service (half-loaded).
2. push_admin_realtime_event still delivers through the SAME shared
   notification_dispatcher (now imported at call time): every active admin
   gets it, nobody else; a full queue still falls back to the outbox.
In-memory SQLite; nothing real is touched.
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


# ── 1. imported first, nothing before it ──
import services.admin_workflow_service as A  # noqa: E402

check(callable(A.pending_password_change_for_request) and callable(A.push_admin_realtime_event),
      "services.admin_workflow_service imports on its own (import cycle fixed)")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import routers.tasks_router as T  # noqa: E402
from models_new import Base, User, UserRole  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, UserRole.__table__])
db = sessionmaker(bind=engine)()
admins = [User(email=f"admin{i}@example.test", name=f"Admin {i}", hashed_password="x",
               is_active=True, is_deleted=False, is_admin=True) for i in (1, 2)]
staff = User(email="staff@example.test", name="Staff", hashed_password="x", is_active=True, is_deleted=False, is_admin=False)
gone = User(email="gone@example.test", name="Gone", hashed_password="x", is_active=False, is_deleted=False, is_admin=True)
db.add_all(admins + [staff, gone])
db.commit()
admin_ids = {u.id for u in admins}
A._ADMIN_IDS_CACHE["exp"] = 0   # no cached admin list from elsewhere

# ── 2. delivery through the shared dispatcher ──
sent = []
real_enqueue = T.notification_dispatcher.enqueue
T.notification_dispatcher.enqueue = lambda user_id, payload: sent.append((user_id, payload)) or True
try:
    A.push_admin_realtime_event(db, "USER_SIGNUP", "New signup", "Someone signed up", {"userId": staff.id})
finally:
    T.notification_dispatcher.enqueue = real_enqueue
check({uid for uid, _ in sent} == admin_ids and len(sent) == 2,
      "every active admin notified exactly once (not staff, not the inactive admin)")
check(all(p["eventType"] == "USER_SIGNUP" and p["title"] == "New signup" and p["metadata"] == {"userId": staff.id}
          for _, p in sent), "payload delivered intact")

# ── 3. full queue -> outbox fallback still wired ──
outbox = []
real_record = A.record_notification_outbox_failure
T.notification_dispatcher.enqueue = lambda user_id, payload: False
A.record_notification_outbox_failure = lambda db_, **kw: outbox.append(kw)
try:
    A.push_admin_realtime_event(db, "USER_SIGNUP", "New signup", "Again", None)
finally:
    T.notification_dispatcher.enqueue = real_enqueue
    A.record_notification_outbox_failure = real_record
check({kw["user_id"] for kw in outbox} == admin_ids, "queue full: each admin's notification goes to the outbox")

db.close()
print("\nall admin notification checks passed")
