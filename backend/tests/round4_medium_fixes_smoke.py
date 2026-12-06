"""Medium findings fixed in round 4 (AUDIT_REPORT.md).

Run from backend/:  python tests/round4_medium_fixes_smoke.py

REL-003 health/liveness   SEC-016 production CORS   CHK-002 Redis outage    SEC-017 inactive users
SEC-018 client IP / email limit   PERF-003 receipts   BUG-016 completed_at   BUG-017 terminal tasks
BUG-018 realtime after commit   SEC-035 shared cache   REL-009 AI chat slots   PERF-011 sheet export cap
SEC-031 xlsx formulas   BUG-015 report days in IST
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


# ---- REL-003 / SEC-016 ----------------------------------------------------------------
import main  # noqa: E402

paths = set(main.app.openapi()["paths"])
check("/api/health/live" in paths, "a liveness endpoint exists for Render's health check")
check("healthCheckPath: /api/health/live" in Path("../render.yaml").read_text(encoding="utf-8"),
      "render.yaml health-checks liveness, so a busy DB / Redis no longer restarts the service")
src = Path("main.py").read_text(encoding="utf-8")
check("if op_status != \"healthy\":" in src, "/api/health answers 503 only when the operational DB is down")
os.environ["ENVIRONMENT"] = "production"
saved_env = {k: os.environ.pop(k, None) for k in ("CORS_ORIGINS", "FRONTEND_URL")}  # local .env adds dev origins
prod = main._allowed_origins()
for k, v in saved_env.items():
    if v is not None:
        os.environ[k] = v
check(not any(o.startswith("http://") for o in prod) and not any("192.168" in o or "localhost" in o for o in prod),
      f"production CORS has no http:// or dev origins ({len(prod)} origins)")
check(main._allowed_origin_regex() is None, "no *.onrender.com wildcard with credentials")
os.environ.pop("ENVIRONMENT")
check(any("localhost" in o for o in main._allowed_origins()), "local development origins still allowed outside production")

# ---- CHK-002 / SEC-017 ---------------------------------------------------------------------
import auth  # noqa: E402

real_get = auth._redis_get


def redis_down(key):
    raise RuntimeError("Redis authentication state is disabled after a connection failure.")


auth._redis_get = redis_down
check(auth._redis_get_for_session("k") is None, "a Redis outage no longer fails every session check (falls back to the signed token)")
auth._redis_get = real_get
asrc = Path("auth.py").read_text(encoding="utf-8")
check("user.is_active is False" in asrc and 'detail="Account is not active"' in asrc,
      "sessions of deactivated users are refused on every request, not only at login")

# ---- SEC-018 ---------------------------------------------------------------------------------
from routers import auth_router as AR  # noqa: E402


class Req:
    def __init__(self, xff, peer="10.0.0.1"):
        self.headers = {"x-forwarded-for": xff} if xff else {}
        self.client = type("c", (), {"host": peer})()


check(AR._request_ip(Req("6.6.6.6, 203.0.113.9")) == "203.0.113.9",
      "client IP is the proxy-appended right-most entry, not the spoofable left-most one")
check(AR._request_ip(Req("")) == "10.0.0.1", "no header: the socket peer")
check(AR._login_email_rate_limit_key("A@x.test ") == AR._login_email_rate_limit_key("a@x.test"),
      "a per-account login limit exists that IP rotation can't reset")

# ---- shared SQLite ---------------------------------------------------------------------------
from models_new import (Base, ChatMessageReadReceipt, GroupChat, GroupChatMessage, Task, TaskStatus,  # noqa: E402
                        User)

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, GroupChat.__table__, GroupChatMessage.__table__,
                                              ChatMessageReadReceipt.__table__,
                                              __import__('models_new').GroupChatMember.__table__])  # round 11: receipts read joined_at
S = sessionmaker(bind=engine, expire_on_commit=False)

# ---- PERF-003 ----------------------------------------------------------------------------------
from routers import groups_router as G  # noqa: E402

db = S()
db.add_all([User(id=1, email="a@x", name="A", hashed_password="x"), User(id=2, email="b@x", name="B", hashed_password="x")])
grp = GroupChat(id=1, name="g", created_by=1)
db.add(grp)
db.flush()
for i in range(1, 6):
    db.add(GroupChatMessage(id=i, group_id=1, sender_id=1, message=f"m{i}"))
db.flush()
now = datetime.utcnow()
for i in (1, 2, 3):
    db.add(ChatMessageReadReceipt(message_scope="group", message_id=i, user_id=2, delivered_at=now, seen_at=now if i < 3 else None))
db.commit()
pending_delivery = sorted(r.id for r in G._group_messages_needing_receipt(db, 1, 2, mark_seen=False))
pending_seen = sorted(r.id for r in G._group_messages_needing_receipt(db, 1, 2, mark_seen=True))
check(pending_delivery == [4, 5], f"mark-delivered only touches messages without a delivered receipt ({pending_delivery})")
check(pending_seen == [3, 4, 5], f"mark-read only touches unseen messages ({pending_seen}), not the whole history")

# ---- BUG-016 / BUG-017 / BUG-018 ----------------------------------------------------------------
t = Task()
t.status = TaskStatus.COMPLETED
check(t.completed_at is not None, "any path that completes a task stamps completed_at")
from routers import tasks_router as T  # noqa: E402

tsrc = Path("routers/tasks_router.py").read_text(encoding="utf-8")
check(tsrc.count("if task.status in TASK_TERMINAL_STATUSES:") >= 2 and "can't be assigned" in tsrc and "can't be forwarded" in tsrc,
      "assign and forward refuse completed / cancelled / rejected tasks")
sent = []
real_enqueue = T.notification_dispatcher.enqueue
T.notification_dispatcher.enqueue = lambda uid, payload: sent.append(uid)
real_enqueue_many = T.notification_dispatcher.enqueue_many  # round 9 (PERF-B2-03): fan-out is batched
T.notification_dispatcher.enqueue_many = lambda items: sent.extend(uid for uid, _p in items)
s2 = S()
s2.query(User).first()
T._enqueue_after_commit(s2, 7, {"eventType": "assigned"})
check(sent == [], "no realtime push before the commit")
s2.commit()
check(sent == [7], "the push goes out after the commit")
s2.query(User).first()  # like a real handler: the task was loaded, a transaction is open
T._enqueue_after_commit(s2, 8, {"eventType": "assigned"})
s2.rollback()
s2.commit()
check(sent == [7], "a rolled-back change sends nothing")
T.notification_dispatcher.enqueue = real_enqueue
T.notification_dispatcher.enqueue_many = real_enqueue_many

# ---- SEC-035 ----------------------------------------------------------------------------------------
from starlette.requests import Request  # noqa: E402
from utils import cache  # noqa: E402

calls = []


@cache.cache_response(ttl=60, vary_by_user=False, namespace="probe")
async def endpoint(request: Request, current_user=None):
    calls.append(current_user)
    if not current_user:
        raise HTTPException(status_code=401)
    return {"secret": "data"}


scope = {"type": "http", "method": "GET", "path": "/probe", "query_string": b"", "headers": []}
cache.memory_cache.clear() if hasattr(cache, "memory_cache") else None
asyncio.run(endpoint(request=Request(scope), current_user=object()))
try:
    asyncio.run(endpoint(request=Request(scope), current_user=None))
    leaked = True
except HTTPException:
    leaked = False
check(not leaked and len(calls) == 2, "an anonymous caller skips the shared cache and gets the handler's 401")

# ---- REL-009 ---------------------------------------------------------------------------------------------
from routers import assistant_router as AI  # noqa: E402

os.environ["ASSISTANT_MAX_INFLIGHT_PER_USER"] = "1"
with AI._chat_slot(5):
    try:
        with AI._chat_slot(5):
            pass
        blocked = False
    except HTTPException as exc:
        blocked = exc.status_code == 429
check(blocked, "a second simultaneous RMW AI chat from the same person is refused (429)")
with AI._chat_slot(5):
    pass
check(True, "the slot is released when a chat ends")

# ---- PERF-011 ----------------------------------------------------------------------------------------------
from services.sheets import public_export as PE  # noqa: E402

PE.MAX_BYTES = 1000
big = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=iter([PE.XLSX_MAGIC + b"x" * 600, b"x" * 600]))))
try:
    PE.fetch_workbook_bytes("a" * 30, client=big)
    capped = False
except PE.SheetAccessError as exc:
    capped = "too large" in str(exc)
check(capped, "an oversized sheet export is cut off while streaming, not after loading it all")
ok = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=PE.XLSX_MAGIC + b"abc")))
check(PE.fetch_workbook_bytes("a" * 30, client=ok) == PE.XLSX_MAGIC + b"abc", "a normal export still downloads")

# ---- SEC-031 / BUG-015 ---------------------------------------------------------------------------------------------
from utils.xlsx_safe import xlsx_safe  # noqa: E402

check(xlsx_safe("=HYPERLINK(\"http://evil\")") == "'=HYPERLINK(\"http://evil\")" and xlsx_safe("@SUM(A1)").startswith("'"),
      "formula-looking text is stored as plain text in XLSX exports")
check(xlsx_safe(42) == 42 and xlsx_safe("Report") == "Report", "numbers and normal text unchanged")
from routers import reports_router as RR  # noqa: E402

check(RR._REPORT_TZ_MINUTES == 330, "reports use India time by default")
start, end_ex, *_ = RR._resolve_period("2026-11-01", "2026-11-01")
check(RR._utc_bound(start) == datetime(2026, 10, 31, 18, 30), "1 Nov (IST) starts at 31 Oct 18:30 UTC in the DB filter")
check(str(start.date()) == "2026-11-01", "period labels stay the local date")
rsrc = Path("routers/reports_router.py").read_text(encoding="utf-8")
check("GenerationRecord.created_at >= start_dt" not in rsrc and "func.date(GenerationRecord.created_at)" not in rsrc,
      "no report filter or day bucket left on raw UTC")

print("\nall round-4 checks passed")
