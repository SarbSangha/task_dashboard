"""Third round: the remaining high findings (AUDIT_REPORT.md).

Run from backend/:  python tests/round3_fixes_smoke.py

SEC-013   notifications WebSocket: no cookie / query-string token fallback
CHK-001   DB/Redis errors in session lookup are no longer turned into 401
ARCH-002  background jobs: one lease holder across workers; report schedules claimed before sending
LEAK-001  NullPool connection limiter never releases a slot it did not take
SEC-028 / LEAK-002  asset fetches: public hosts only (every hop), size-capped, streamed
SEC-029   media-push endpoints need a login and ownership / tool assignment
SEC-003   single-seat tool: only the seat holder gets the password
BUG-004   mutating task handlers lock the task row
(BUG-003 has its own guard: tests/no_event_loop_db_smoke.py)
"""

import io
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
import httpx  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool, StaticPool  # noqa: E402

import database_config  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from models_new import (Base, BackgroundJobLease, ITPortalTool, ITPortalToolAudit,  # noqa: E402
                        ITPortalToolCredential, User)
from utils.credential_crypto import encrypt_secret  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


# ---- SEC-013 ------------------------------------------------------------------------
from routers import tasks_router as T  # noqa: E402


class FakeWS:
    def __init__(self, headers=None, cookies=None, query=None):
        self.headers, self.cookies, self.query_params = headers or {}, cookies or {}, query or {}


check(T._extract_websocket_session_token(FakeWS(cookies={"session_id": "victim"})) == (None, None),
      "cross-site WebSocket with only the session cookie gets no token (was: authenticated as the victim)")
check(T._extract_websocket_session_token(FakeWS(query={"session_token": "x"})) == (None, None),
      "query-string token no longer accepted (it ended up in access logs)")
check(T._extract_websocket_session_token(FakeWS(headers={"sec-websocket-protocol": "rmw-session, rmw-token.abc"}))
      == ("abc", "rmw-session"), "the dashboard/extension subprotocol token still works")

# ---- CHK-001 ------------------------------------------------------------------------
from utils import session_user as SU  # noqa: E402


class Req:
    headers = {"user-agent": "test"}


def run_dep(side_effect):
    SU.resolve_session_user = side_effect
    return SU.get_optional_session_user(Req(), session_id="tok", x_session_id=None, db=None)


def raise_401(*a, **k):
    raise HTTPException(status_code=401, detail="Session expired")


def raise_pool(*a, **k):
    raise database_config.ConnectionPoolSaturatedError("pool full")


check(run_dep(raise_401) is None, "a real auth failure still means 'no user'")
try:
    run_dep(raise_pool)
    propagated = False
except database_config.ConnectionPoolSaturatedError:
    propagated = True
check(propagated, "a pool/Redis error propagates to the 503 handler instead of becoming a 401 mass logout")
for name in ("tasks_router", "drafts_router", "archive_router", "activity_router"):
    mod = __import__(f"routers.{name}", fromlist=["x"])
    check(mod.get_current_user_from_session is SU.get_optional_session_user, f"{name} uses the shared dependency")

# ---- shared SQLite for the DB-backed checks ----------------------------------------------
engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, ITPortalTool.__table__, ITPortalToolCredential.__table__,
                                              ITPortalToolAudit.__table__, BackgroundJobLease.__table__])
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

# ---- ARCH-002: job leases ------------------------------------------------------------------
from services import job_lease  # noqa: E402

job_lease.OperationalSessionLocal = SessionLocal
check(job_lease.try_acquire("demo", 60), "worker A takes the lease")
real_owner = job_lease.OWNER
job_lease.OWNER = "worker-B"
check(not job_lease.try_acquire("demo", 60), "worker B is refused while A's lease is live (no double run)")
with SessionLocal() as s:
    s.get(BackgroundJobLease, "demo").lease_until = datetime.utcnow() - timedelta(seconds=1)
    s.commit()
check(job_lease.try_acquire("demo", 60), "B takes over once A's lease expires (A died)")
job_lease.OWNER = real_owner
runs = []


@job_lease.singleton_job("demo", ttl_seconds=60, skipped={})
def cycle():
    runs.append(1)
    return {"processed": 1}


check(cycle() == {} and not runs, "a decorated cycle is skipped in the non-owner worker and returns an empty result")
import main  # noqa: E402

for fn in ("_run_report_schedule_cycle", "_run_notification_outbox_cycle", "_run_freepik_asset_mirror_cycle",
           "_run_flow_asset_mirror_cycle", "_run_heygen_asset_mirror_cycle", "_run_elevenlabs_content_mirror_cycle",
           "_run_sheets_poll_cycle", "_run_telegram_alerts_cycle"):
    check(getattr(getattr(main, fn), "job_lease_name", None), f"main.{fn} runs under a job lease")

# report schedules: claimed (next_run_at advanced) before sending
from routers import report_distribution_router as RD  # noqa: E402

src = Path("routers/report_distribution_router.py").read_text(encoding="utf-8")
check(src.index("claimed = db.query(ReportSchedule)") < src.index("_run_one_schedule(db, sch, now))"),
      "report schedules are claimed before the export/email runs (no re-send after a crash)")

# ---- LEAK-001: connection limiter ----------------------------------------------------------
lim_engine = create_engine("sqlite:///:memory:", poolclass=NullPool)
database_config._install_connection_limiter(lim_engine, max_concurrent=1, timeout_seconds=0)
sem = lim_engine._rmw_connection_limiter
held = lim_engine.connect()
failures = 0
for _ in range(3):
    try:
        lim_engine.connect().close()
    except database_config.ConnectionPoolSaturatedError:
        failures += 1
held.close()
check(failures == 3, "while the only slot is held, 3 more checkouts are refused")
check(sem._value == 1, f"after the holder returns, exactly 1 slot is free (was: the cap crept up to {1 + failures})")

# ---- SEC-028 / LEAK-002: safe_fetch ------------------------------------------------------------
from utils import safe_fetch  # noqa: E402

real_public = safe_fetch._public_host
safe_fetch._public_host = lambda url: "internal" not in url and "169.254" not in url


def handler(request):
    if request.url.host == "cdn.example.com" and request.url.path == "/redirect":
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
    if request.url.path == "/big":
        return httpx.Response(200, headers={"content-length": str(10 * 1024 * 1024)}, content=b"x")
    if request.url.path == "/chunked-big":
        return httpx.Response(200, content=iter([b"x" * 600_000, b"x" * 600_000]))
    return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"VIDEO" * 1000)


client = httpx.Client(transport=httpx.MockTransport(handler))
body, ctype, size = safe_fetch.fetch_to_spool(client, "https://cdn.example.com/ok.mp4", timeout=5, max_bytes=1_000_000)
check(size == 5000 and body.read() == b"VIDEO" * 1000 and ctype == "video/mp4", "a normal CDN file is fetched and streamed to a temp file")
body.close()
for url, why in (("http://internal.service/admin", "internal host"), ("https://cdn.example.com/redirect", "redirect to cloud metadata"),
                 ("file:///etc/passwd", "non-http scheme")):
    try:
        safe_fetch.fetch_to_spool(client, url, timeout=5, max_bytes=1_000_000)
        refused = False
    except safe_fetch.FetchRefused:
        refused = True
    check(refused, f"refused: {why}")
for path in ("/big", "/chunked-big"):
    try:
        safe_fetch.fetch_to_spool(client, f"https://cdn.example.com{path}", timeout=5, max_bytes=1_000_000)
        refused = False
    except safe_fetch.FetchRefused:
        refused = True
    check(refused, f"over the size cap refused ({path}: declared or streamed)")
safe_fetch._public_host = real_public
check(not real_public("http://127.0.0.1/x") and not real_public("http://10.0.0.5/x"), "the real host check refuses private addresses")

# ---- SEC-029: media push needs login + ownership / tool assignment ---------------------------
from providers.capture_access import ensure_can_push_media  # noqa: E402

db = SessionLocal()
owner = User(id=1, email="o@x.test", name="Owner", is_active=True, is_admin=False, hashed_password="x")
mate = User(id=2, email="m@x.test", name="Mate", is_active=True, is_admin=False, hashed_password="x")
stranger = User(id=3, email="s@x.test", name="Stranger", is_active=True, is_admin=False, hashed_password="x")
db.add_all([owner, mate, stranger])
db.add(ITPortalTool(id=5, name="Suno", slug="suno", website_url="https://suno.com", launch_mode="extension_autofill",
                    is_active=True, single_seat=True))
db.add(ITPortalToolCredential(tool_id=5, scope="user", user_id=2, is_active=True, login_method="email_password",
                              login_identifier_encrypted=encrypt_secret("mate@shared"), password_encrypted=encrypt_secret("pw")))
db.commit()
ensure_can_push_media(db, owner, tool_id=5, owner_user_id=1)
check(True, "the owner may push media for their capture")
ensure_can_push_media(db, mate, tool_id=5, owner_user_id=1)
check(True, "a teammate assigned to the same tool may push (shared accounts keep mirroring)")
try:
    ensure_can_push_media(db, stranger, tool_id=5, owner_user_id=1)
    blocked = False
except HTTPException as exc:
    blocked = exc.status_code == 403
check(blocked, "someone not assigned to the tool is refused")


def shared_db():
    yield db


from providers.suno import router as SR  # noqa: E402

anon_app = FastAPI()
anon_app.include_router(SR.router)
anon_app.dependency_overrides[get_operational_db] = shared_db
r = TestClient(anon_app).post("/api/providers/suno/capture/audio",
                              json={"clip_id": "c1", "content_type": "audio/mpeg", "audio_base64": "AA==",
                                    "audio_url": "https://cdn1.suno.ai/c1.mp3"})
check(r.status_code == 401, "anonymous POST /capture/audio -> 401 (was: anyone could replace the asset)")

# ---- SEC-003: single seat -------------------------------------------------------------------
from routers import it_tools_router as IT  # noqa: E402
from services.workplace_access_service import get_current_user_with_workplace_tools_access  # noqa: E402

tool = db.get(ITPortalTool, 5)
tool.active_session_user_id = 1
tool.active_session_started_at = datetime.utcnow()
tool.active_session_heartbeat_at = datetime.utcnow()
db.commit()
vault = FastAPI()
vault.include_router(IT.router)
vault.dependency_overrides[get_operational_db] = shared_db
vault.dependency_overrides[get_current_user_with_workplace_tools_access] = lambda: db.get(User, 2)
now = int(time.time())
ticket = IT._sign_ticket({"kind": "extension_autofill", "toolId": 5, "userId": 2, "iat": now, "exp": now + 600})
r = TestClient(vault).post("/api/it-tools/extension/credential",
                           json={"tool_slug": "suno", "hostname": "suno.com", "page_url": "https://suno.com/", "extension_ticket": ticket})
check(r.status_code == 409 and "pw" not in r.text, "single-seat tool held by someone else: no password for an older ticket")

# ---- BUG-004: row locks ------------------------------------------------------------------------
tsrc = Path("routers/tasks_router.py").read_text(encoding="utf-8")
check(tsrc.count(".with_for_update().first()  # BUG-004") == 15, "15 mutating task handlers lock the task row")

print("\nall round-3 checks passed")
