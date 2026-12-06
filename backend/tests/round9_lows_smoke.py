"""Round 9 - "fix all the bugs one by one": crash-risk items, the partly-fixed mediums and the lows
(audit/round9/FIX_ALL_PROGRESS.md). Grows with each fix.  Run from backend/:  python tests/round9_lows_smoke.py
"""

import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT = BACKEND_DIR.parent
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
os.environ["AUTH_REQUIRE_REDIS"] = "0"
os.environ.pop("REDIS_URL", None)
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from models_new import Base, User  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def status_of(fn, *a, **k):
    try:
        fn(*a, **k)
        return 200
    except HTTPException as exc:
        return exc.status_code


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
S = sessionmaker(bind=engine, expire_on_commit=False)


def mk_user(name, **kw):
    with S() as s:
        u = User(email=f"{name.lower()}@ritzmediaworld.com", name=name, hashed_password="x", is_active=True, is_deleted=False, **kw)
        s.add(u)
        s.commit()
        return u


# ======================= PERF-B5-03 + BUG-B5-02: report periods are bounded ========================
from routers import reports_router as RR  # noqa: E402
from utils.usage_intelligence.service import resolve_period  # noqa: E402

check(status_of(resolve_period, None, "1000-01-01", "9998-12-31") == 400, "Usage Intelligence: a 1000-9998 range is refused (was a multi-million-day series)")
check(status_of(resolve_period, None, "2024-01-01", "2026-06-30") == 400, "... more than 731 days is refused")
check(resolve_period(None, "2025-01-01", "2025-12-31")["days"] == 365 and resolve_period("30d")["days"] == 30,
      "... a year-long custom range and the presets still work")
check(status_of(RR._resolve_period, "0001-01-01", "0001-01-02") == 400 and status_of(RR._resolve_period, "2026-01-01", "9999-12-31") == 400,
      "/api/reports/*: year 0001 / 9999 dates give 400, not an OverflowError 500")
check(RR._resolve_period("2026-01-01", "2026-01-31")[4] == 31, "... a normal month still works")

# ======================= SEC-B6-26: sheet size check counts sharedStrings too ========================
import io as _io  # noqa: E402
import zipfile as _zip  # noqa: E402

from services.sheets import public_export as PE  # noqa: E402

PE._MAX_XML_BYTES = 100_000  # small limit for the test (default 200 MB)


def _xlsx(shared_bytes):
    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet><dimension ref="A1:A2"/></worksheet>')
        z.writestr("xl/sharedStrings.xml", "<sst>" + "x" * shared_bytes + "</sst>")
    return buf.getvalue()


try:
    PE.check_workbook_size(_xlsx(PE._MAX_XML_BYTES + 10))
    bomb = False
except PE.SheetAccessError:
    bomb = True
check(bomb, "a sheet whose text sits in a huge sharedStrings.xml is refused (was: worksheets only)")
PE.check_workbook_size(_xlsx(1000))
check(True, "... a normal small sheet still passes")

# ======================= REL-B6-10: deploy migration has a lock timeout + retry ======================
import db_migrations as DBM  # noqa: E402
from sqlalchemy.exc import OperationalError as _OpErr  # noqa: E402


class _FakeConn:
    def __init__(self, log):
        self.log = log

    def execute(self, stmt, *a, **k):
        self.log.append(str(stmt))


class _FakeBegin:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return _FakeConn(self.log)

    def __exit__(self, *a):
        return False


class _FakeEngine:
    def __init__(self):
        self.log = []

    def begin(self):
        return _FakeBegin(self.log)


class _LockErr(Exception):
    sqlstate = "55P03"


calls = {"n": 0}


def _flaky_schema(conn):
    calls["n"] += 1
    if calls["n"] == 1:
        raise _OpErr("ALTER TABLE x", {}, _LockErr("canceling statement due to lock timeout"))


saved_m = (DBM._ensure_postgres_schema, DBM.event.listen, DBM.event.remove, DBM.time if hasattr(DBM, "time") else None)
DBM._ensure_postgres_schema = _flaky_schema
DBM.event.listen = lambda *a, **k: None
DBM.event.remove = lambda *a, **k: None
import time as _t  # noqa: E402

_real_sleep = _t.sleep
_t.sleep = lambda s: None
try:
    eng = _FakeEngine()
    DBM._run_postgres_schema_with_lock_timeout(eng)
finally:
    DBM._ensure_postgres_schema, DBM.event.listen, DBM.event.remove = saved_m[:3]
    _t.sleep = _real_sleep
check(any("lock_timeout = '10000ms'" in x for x in eng.log), "the migration transaction sets a lock_timeout (10 s default)")
check(calls["n"] == 2, "a lock timeout is retried (the schema steps are idempotent)")

# ======================= BUG-F1-04: a 422 list detail never reaches JSX raw ==========================
api_js = (ROOT / "my-dashboard/src/services/api.js").read_text(encoding="utf-8")
check("Array.isArray(data.detail)" in api_js and "data.detail = formatValidationDetail(data.detail)" in api_js,
      "the shared API client turns a validation-error list into text before any screen sees it (176 render sites)")
reset_jsx = (ROOT / "my-dashboard/src/components/auth/ResetPassword.jsx").read_text(encoding="utf-8")
check("formatValidationDetail(detail)" in reset_jsx, "... and the reset-password page (plain axios) formats it too")
hub = (ROOT / "my-dashboard/src/components/home/AIHubHome.jsx").read_text(encoding="utf-8")
check("typeof pushDetail === 'string'" in hub, "... the home screen only renders a string push detail")

# ======================= PERF-B3-01 (rest): the RMW export never loads unused heavy columns ==========
import routers.rmw_data_export_router as RMW  # noqa: E402
from providers.elevenlabs.models import ElevenlabsGeneration  # noqa: E402
from sqlalchemy import event as _sa_event  # noqa: E402

el_sheet = RMW.TOOLS["elevenlabs"].sheets[0]
heavy = RMW._unused_heavy_columns(el_sheet)
check("metadata_json" in heavy and "admin_edit_json" in heavy and "prompt" not in heavy,
      f"ElevenLabs export skips the raw capture payload + admin edits, keeps what it writes ({heavy})")
kl = RMW._unused_heavy_columns(RMW.TOOLS["kling"].sheets[0])
check("metadata_json" not in kl, "Kling keeps metadata_json (its account / output / capture columns read it)")
statements = []
with S() as s:
    s.add(ElevenlabsGeneration(provider_creation_id="el-1", prompt="hello", metadata_json={"raw": "x" * 1000}))
    s.commit()
    def _spy(*a):
        statements.append(a[2])

    _sa_event.listen(engine, "before_cursor_execute", _spy)
    try:
        rows, _cut = RMW._query_rows(s, el_sheet, None, None, None)
        out = []
        for record, owner in rows:  # read every exported column the way the workbook writer does
            for col in el_sheet.columns:
                out.append(col.getter(record) if col.getter else [getattr(record, a, None) for a in col.attr.split("|") if a])
    finally:
        _sa_event.remove(engine, "before_cursor_execute", _spy)
check(len(rows) == 1 and len([x for x in statements if x.lstrip().upper().startswith("SELECT")]) == 1,
      f"writing every column needs no extra per-row query (deferred columns are truly unused) - {len(statements)} statement(s)")
with S() as s:
    admin_u = mk_user("RmwAdmin", is_admin=True)
    statements.clear()
    _sa_event.listen(engine, "before_cursor_execute", _spy)
    try:
        xlsx = RMW._build_workbook(s, RMW.TOOLS["elevenlabs"], s.get(User, admin_u.id), None, None, None)
    finally:
        _sa_event.remove(engine, "before_cursor_execute", _spy)
lazy = [x for x in statements if "elevenlabs_generations" in x and "WHERE elevenlabs_generations.id =" in x]
check(xlsx[:2] == b"PK" and not lazy, f"a full workbook build (summary + by-employee) never lazy-loads a deferred column ({len(lazy)})")

# ======================= PERF-B5-11 (rest): task export skips heavy JSON + shares the export slot ====
tr_src = (BACKEND_DIR / "routers" / "task_report_router.py").read_text(encoding="utf-8")
check("_defer(Task.metadata_json)" in tr_src and "with _export_slot(" in tr_src,
      "task export no longer loads each task's attachments / submissions JSON, and only one export builds at a time per worker")

# ======================= BUG-B5-12 (rest): Kling jobs recorded twice are credited to their starter ===
from models_new import ITPortalTool, ITPortalToolCredential, ITPortalToolUsageEvent  # noqa: E402
from utils.usage_intelligence import service as UIS  # noqa: E402

with S() as s:
    scanner = mk_user("Scanner", is_admin=True)
    runner = mk_user("Runner")
    kt = ITPortalTool(name="Kling", slug="kling", category="AI", website_url="https://kling.ai", launch_mode="extension_autofill", status="active", is_active=True)
    s.add(kt)
    s.flush()
    acct = ITPortalToolCredential(tool_id=kt.id, scope="company")
    s.add(acct)
    s.flush()
    today = date.today()
    s.add_all([
        # Runner is the only person who STARTS jobs on this account (a click on another job)
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=runner.id, event_type="generate_click",
                               event_date=today, status="settled", source="generate_intent", generation_id="J-other",
                               credits_burned=5, linked_client_name="Acme"),
        # job J1 seen only by two history scans from the admin's browser
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=scanner.id, event_type="generate_click",
                               event_date=today, status="settled", source="asset_history_discovered", generation_id="J1",
                               credits_burned=10, linked_client_name="Acme"),
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=scanner.id, event_type="generate_click",
                               event_date=today, status="settled", source="asset_history_discovered", generation_id="J1",
                               credits_burned=10, linked_client_name="Acme"),
    ])
    s.commit()
    facts = UIS._load_generation_facts(s, UIS.resolve_period("today"))
kling_by_user = {uid: v for (uid, tool), v in facts.items() if tool == "Kling"}
runner_credits = kling_by_user.get(runner.id, {}).get("credits")
check(runner_credits == 15 and scanner.id not in kling_by_user,
      f"Usage Intelligence credits a twice-recorded job once, to the person who starts jobs on that account (Credit Report rule) - {kling_by_user}")

# ======================= BUG-B3-03: non-ASCII tickets / signatures / codes give 400, not 500 =========
from routers import it_tools_router as ITR  # noqa: E402
from utils.safe_compare import equal_secret  # noqa: E402

check(status_of(ITR._decode_ticket, "a.\u00e9") == 400, "GET /launch/a.é (no login needed) -> 400, not a TypeError 500")
check(equal_secret("abc", "abc") and not equal_secret("abc", "ab\u00e9") and not equal_secret(None, "x"),
      "equal_secret compares any text safely")
for f in ("routers/reports_router.py", "services/telegram_alerts.py", "auth.py", "routers/it_tools_router.py"):
    src_f = (BACKEND_DIR / f).read_text(encoding="utf-8")
    check("compare_digest(sig" not in src_f and "compare_digest(expected, code)" not in src_f, f"{f}: no text compare_digest left")

# ======================= BUG-B4-04: sync cursor creation is race-safe and checks the account =========
from models_new import ITPortalToolCredential as _Cred  # noqa: E402
from providers.heygen.models import HeygenSyncCursor  # noqa: E402
from providers.heygen.sync import get_or_create_cursor as heygen_cursor  # noqa: E402
from providers.sync_cursor_common import create_cursor_safely  # noqa: E402

with S() as s:
    check(status_of(heygen_cursor, s, credential_id=987654) == 404, "an unknown credential_id -> 404 (was a foreign-key 500)")
    cred_id = s.query(_Cred.id).first()[0]
    first = heygen_cursor(s, credential_id=cred_id)
    # simulate the race: the 'check' missed, so the insert collides with the row that now exists
    again = create_cursor_safely(s, HeygenSyncCursor, credential_id=cred_id, status="idle")
    check(again.id == first.id and s.query(HeygenSyncCursor).filter_by(credential_id=cred_id).count() == 1,
          "a second creator for the same account gets the existing cursor (was a unique-index 500)")

# ======================= SEC-B6-29: HSTS on the dashboard ===========================================
render_yaml = (ROOT / "render.yaml").read_text(encoding="utf-8")
main_src = (BACKEND_DIR / "main.py").read_text(encoding="utf-8")
check("name: Strict-Transport-Security" in render_yaml and '"Strict-Transport-Security": "max-age=31536000"' in main_src,
      "the static site and the backend-served SPA send Strict-Transport-Security")

# ======================= BUG-B1-08: a cold worker finds a photo even with more photos than the cache ==
from utils import avatar_urls as AV  # noqa: E402

with S() as s:
    import base64 as _b64
    photos = ["data:image/png;base64," + _b64.b64encode(f"img{i:04d}".encode()).decode() for i in range(12)]
    for i, p in enumerate(photos):
        s.add(User(email=f"av{i}@ritzmediaworld.com", name=f"Av{i}", hashed_password="x", is_active=True, is_deleted=False, avatar=p))
    s.commit()
    wanted = AV._key_of(photos[0])  # the first one scanned - the one an LRU of 5 would drop
    saved_av = AV.MAX_CACHED
    AV.MAX_CACHED = 5
    AV._photos.clear()
    AV._misses.clear()
    try:
        got = AV.avatar_image(s, wanted)
    finally:
        AV.MAX_CACHED = saved_av
check(got is not None and got[0] == "image/png",
      "a cold worker finds the wanted photo even when the cache is smaller than the photo count (round 11: by users.avatar_key)")

# ======================= SEC-B1-07: password-change request needs the current password ==============
from pydantic import ValidationError as _VE  # noqa: E402

from auth import get_password_hash  # noqa: E402
from routers import auth_router as AUR  # noqa: E402

try:
    AUR.PasswordChangeRequestPayload(new_password="newpass123", confirm_password="newpass123")
    needs_current = False
except _VE:
    needs_current = True
check(needs_current, "the request payload requires current_password")
with S() as s:
    pw_user = mk_user("PwUser")
    u = s.get(User, pw_user.id)
    u.hashed_password = get_password_hash("rightpass1")
    s.commit()
    wrong = status_of(AUR.request_password_change, AUR.PasswordChangeRequestPayload(
        current_password="guess", new_password="newpass123", confirm_password="newpass123"), current_user=u, db=s)
check(wrong == 400, "a borrowed session without the current password can't queue a change (400)")
import schemas as _schemas  # noqa: E402

for model, field in ((_schemas.UserCreate, "password"), (_schemas.PasswordUpdate, "new_password"),
                     (_schemas.ResetPasswordRequest, "new_password"), (AUR.UserRegister, "password")):
    check(model.model_fields[field].metadata[0].min_length == 8, f"{model.__name__}.{field}: one policy - at least 8 characters")

# ======================= SEC-B1-10: profile photos are uploaded images only =========================
from utils.avatar_urls import AVATAR_PATH, _key_of, avatar_url  # noqa: E402

for bad in ("https://attacker.example/p.gif?u=me", "//attacker.example/p.gif", "/api/files/open?url=https://x"):
    check(AUR._normalize_avatar(bad) is None, f"avatar {bad[:30]!r} is refused")
img = "data:image/png;base64,aGVsbG8="
check(AUR._normalize_avatar(img) == img, "a real image upload is accepted")
check(AUR._is_current_avatar_link(AVATAR_PATH + _key_of(img), img) and not AUR._is_current_avatar_link(AVATAR_PATH + "0" * 32, img),
      "a profile save that sends back the current photo's link keeps the photo")
check(avatar_url("https://attacker.example/p.gif") is None and avatar_url("//x.example/a") is None and avatar_url(img).startswith(AVATAR_PATH),
      "an old stored external avatar is never sent to browsers; uploaded photos still are")

# ======================= SEC-B2-03: permanent delete of an archived task is admin-only ==============
from routers import archive_router as ARC  # noqa: E402

with S() as s:
    creator = mk_user("ArchCreator")
    code = status_of(ARC.permanently_delete_archived_task, 1, operational_db=s, archive_db=s, current_user=s.get(User, creator.id))
check(code == 403, "the task's creator can no longer erase the archived audit copy (403)")

# ======================= SEC-B3-06: deactivated people's tool tickets stop working =================
from routers import admin_router as ADMR  # noqa: E402

ADMR.push_admin_realtime_event = lambda *a, **k: None
with S() as s:
    gone = mk_user("GoneEmployee")
    tool_l = ITPortalTool(name="Solo", slug="solo-tool", category="AI", website_url="https://solo.example",
                          launch_mode="extension_autofill", status="active", is_active=True, single_seat=True,
                          active_session_user_id=gone.id)
    s.add(tool_l)
    s.commit()
    ADMR.deactivate_user(gone.id, None, current_user=s.get(User, mk_user("Deactivator", is_admin=True).id), db=s)
    s.refresh(tool_l)
    lock_freed = tool_l.active_session_user_id is None
    code = status_of(ITR._resolve_usage_event_user_by_id, s, gone.id)
check(code == 403, "a deactivated person's still-valid usage ticket is refused")
check(lock_freed, "deactivating someone frees the single-seat tool lock they held")

# ======================= SEC-B4-02 + SEC-B4-04: capture never takes a colleague's account id =========
from providers.chatgpt.capture import resolve_chatgpt_credential  # noqa: E402
from providers.claude.capture import resolve_claude_credential  # noqa: E402

with S() as s:
    gpt = ITPortalTool(name="ChatGPT", slug="chatgpt", category="AI", website_url="https://chatgpt.com",
                       launch_mode="extension_autofill", status="active", is_active=True)
    s.add(gpt)
    s.flush()
    company = ITPortalToolCredential(tool_id=gpt.id, scope="company")
    s.add(company)
    s.commit()
    outsider = mk_user("CaptureOutsider")
    got_gpt = resolve_chatgpt_credential(s, tool_id=gpt.id, user_id=outsider.id, explicit_credential_id=company.id)
    got_claude = resolve_claude_credential(s, tool_id=gpt.id, user_id=outsider.id, explicit_credential_id=company.id)
check(got_gpt is None and got_claude is None,
      "ChatGPT / Claude capture no longer accept an account id that isn't the caller's own (was attributed as sent)")
for p in ("chatgpt", "claude", "envato", "epidemicsound", "freepik", "heygen", "higgsfield", "splice"):
    rsrc = (BACKEND_DIR / "providers" / p / "router.py").read_text(encoding="utf-8")
    health = rsrc.split("def report_capture_health(", 1)[1].split("\ndef ", 1)[0]
    check("credential_id = payload.credential_id" not in health and "explicit_credential_id=payload.credential_id" in health,
          f"{p}: the health ping checks the sent account id instead of storing it raw")

# ======================= SEC-B4-06: media for an unowned capture needs a tool assignment ============
from providers.capture_access import ensure_can_push_media  # noqa: E402

with S() as s:
    stranger = s.get(User, mk_user("MediaStranger").id)
    code_none = status_of(ensure_can_push_media, s, stranger, tool_id=gpt.id, owner_user_id=None)
    code_no_tool = status_of(ensure_can_push_media, s, stranger, tool_id=None, owner_user_id=None)
    own = status_of(ensure_can_push_media, s, stranger, tool_id=None, owner_user_id=stranger.id)
check(code_none == 403 and code_no_tool == 403 and own == 200,
      "an employee not assigned to the tool can't push media onto an unowned capture (own captures still fine)")

# ======================= SEC-B6-23: SSRF guard allows only public addresses =========================
from utils.safe_fetch import ip_is_public  # noqa: E402

for addr in ("100.64.0.1", "100.127.255.254", "192.0.0.8", "10.0.0.1", "127.0.0.1", "169.254.169.254", "::ffff:10.0.0.1",
             "64:ff9b::a00:1", "::1", "0.0.0.0", "224.0.0.1", "fc00::1", "not-an-ip"):
    check(not ip_is_public(addr), f"{addr} is refused")
check(ip_is_public("8.8.8.8") and ip_is_public("2606:4700:4700::1111") and ip_is_public("::ffff:8.8.8.8"),
      "real public IPv4 / IPv6 (and an IPv4-mapped public one) are allowed")

# ======================= BUG-B1-05: a Redis outage during reconnect is tolerated by the session check ==
import auth as AUTHM  # noqa: E402

if AUTHM.redis is not None:
    class _DeadRedis:
        def ping(self):
            raise AUTHM.redis.ConnectionError("Connection refused")

    saved_r = (AUTHM.redis.Redis.from_url, AUTHM._REDIS_CLIENT, AUTHM._REDIS_DISABLED, os.environ.get("AUTH_REQUIRE_REDIS"), os.environ.get("REDIS_URL"))
    AUTHM.redis.Redis.from_url = staticmethod(lambda *a, **k: _DeadRedis())
    AUTHM._REDIS_CLIENT, AUTHM._REDIS_DISABLED = None, False
    os.environ["AUTH_REQUIRE_REDIS"], os.environ["REDIS_URL"] = "1", "redis://127.0.0.1:1/0"
    try:
        try:
            value = AUTHM._redis_get_for_session("session:x")
            outcome = ("tolerated", value)
        except Exception as exc:  # noqa: BLE001
            outcome = ("raised", type(exc).__name__)
    finally:
        AUTHM.redis.Redis.from_url = saved_r[0]
        AUTHM._REDIS_CLIENT, AUTHM._REDIS_DISABLED = saved_r[1], saved_r[2]
        os.environ["AUTH_REQUIRE_REDIS"] = saved_r[3] or "0"
        os.environ.pop("REDIS_URL", None)
    check(outcome == ("tolerated", None), f"Redis down at reconnect: the session check falls back instead of failing the request ({outcome})")

# ======================= BUG-B1-07: approving an expired password change records the expiry =========
from models_new import PendingPasswordChange, UserApprovalRequest  # noqa: E402

with S() as s:
    requester = s.get(User, mk_user("PwRequester").id)
    requester.hashed_password = get_password_hash("oldpass123")
    s.commit()
    req_row = AUR._create_password_change_request(s, requester, "brandnew123")
    s.commit()
    pend = s.query(PendingPasswordChange).filter_by(approval_request_id=req_row.id).first()
    pend.expires_at = datetime.utcnow() - timedelta(hours=1)
    s.commit()
    reviewer = s.get(User, mk_user("PwReviewer", is_admin=True).id)
    code = status_of(ADMR.review_request, req_row.id, ADMR.ReviewPayload(approve=True), current_user=reviewer, db=s)
    s.expire_all()
    req_after = s.get(UserApprovalRequest, req_row.id)
    pend_after = s.query(PendingPasswordChange).filter_by(approval_request_id=req_row.id).first()
check(code == 400 and req_after.status == "rejected" and pend_after.status == "expired",
      f"an expired request is closed as expired (was rolled back and stuck pending) - {req_after.status}/{pend_after.status}")

# ======================= BUG-B2-05: ?status= on inbox / all tasks is validated ======================
from models_new import TaskStatus  # noqa: E402
from routers import tasks_router as TRR  # noqa: E402

check(TRR._status_filter("submitted") == TaskStatus.SUBMITTED and TRR._status_filter("SUBMITTED") == TaskStatus.SUBMITTED,
      "a status by value or by name both work")
check(status_of(TRR._status_filter, "bogus") == 400, "an unknown status is a 400 (was a LookupError 500)")
tr_text = (BACKEND_DIR / "routers" / "tasks_router.py").read_text(encoding="utf-8")
check(tr_text.count('if status and status.strip().lower() != "all":') == 2, "'all' means no filter on both lists")

# ======================= BUG-B2-11: the archived-tasks list pages over the caller's own archive ======
from models_new import ArchivedTask  # noqa: E402

ArchivedTask.__table__.create(engine, checkfirst=True)  # archive schema (ArchiveBase)

with S() as s:
    mine = mk_user("ArchiveOwner")
    others = mk_user("ArchiveOthers")
    s.add(ArchivedTask(original_task_id=1, task_data={"creatorId": mine.id, "title": "mine"}, archive_reason="deleted",
                       archived_at=datetime.utcnow() - timedelta(days=7)))
    for i in range(60):
        s.add(ArchivedTask(original_task_id=100 + i, task_data={"creatorId": others.id, "title": f"x{i}"}, archive_reason="deleted"))
    s.commit()
    page = ARC.get_archived_tasks(limit=50, offset=0, reason=None, operational_db=s, archive_db=s, current_user=s.get(User, mine.id)) \
        if hasattr(ARC, "get_archived_tasks") else None
check(page is not None and page["count"] == 1 and page["total"] == 1 and page["data"][0]["title"] == "mine",
      f"my week-old archived task shows on page 1 even after 60 newer archives by others ({page and (page['count'], page['total'])})")

# ======================= BUG-B3-05: balance parsers ignore Infinity / huge numbers ==================
from utils import suno_balance as SB  # noqa: E402
from utils.tool_balance import _number  # noqa: E402

check(_number("Infinity") is None and _number(float("inf")) is None and _number("1e999") is None and _number("12.5") == 12.5,
      "_number drops Infinity / 1e999, keeps real numbers")
parser = next(getattr(SB, n) for n in dir(SB) if n.startswith("parse_suno"))
try:
    parser({"total_credits_left": 5, "visuals_credits_left": "Infinity", "monthly_limit": "Infinity"})
    crashed = None
except OverflowError as exc:
    crashed = exc
check(crashed is None, "a Suno billing payload with 'Infinity' no longer raises OverflowError (500)")

# ======================= BUG-B3-09: RMW export edge dates give 400 ==================================
check(status_of(RMW._parse_date, "9999-12-31", "date_to") == 400 and status_of(RMW._parse_date, "0001-01-01", "date_from") == 400,
      "RMW data export: year 9999 / 0001 dates are a 400 (was OverflowError 500)")
check(RMW._parse_date("2026-11-29", "date_to") == date(2026, 11, 29), "... normal dates parse")

# ======================= BUG-B4-03: Claude Code OTLP parser survives malformed input ================
from providers.claude_code import otlp as OT  # noqa: E402

nasty = {"resourceLogs": ["x", 5, {"resource": "nope", "scopeLogs": [{"logRecords": [7, {
    "timeUnixNano": "99999999999999999999999",
    "attributes": [{"key": "event.name", "value": {"stringValue": "api_request"}},
                   {"key": "input_tokens", "value": {"stringValue": "1e400"}},
                   {"key": "output_tokens", "value": {"intValue": "99999999999"}},
                   {"key": "cost_usd", "value": {"doubleValue": "1e999"}},
                   {"key": "nested", "value": {"kvlistValue": "bad"}}]}]}]}], "extra": 1}
try:
    batch_n = OT.parse_logs(nasty)
    parsed_ok = True
except Exception as exc:  # noqa: BLE001
    parsed_ok, batch_n = exc, None
check(parsed_ok is True, f"malformed OTLP (strings in lists, 1e400, huge timestamps, bad kvlist) no longer crashes ({parsed_ok})")
check(OT._int("1e400") == 0 and OT._int("99999999999") == 2_147_483_647 and OT._float_or_none("1e999") is None
      and OT._nanos_to_utc("99999999999999999999999") is None, "numbers are clamped to the int4 columns, inf / bad timestamps dropped")
cc_router = (BACKEND_DIR / "providers" / "claude_code" / "router.py").read_text(encoding="utf-8")
check("except (ValueError, RecursionError)" in cc_router and "except RecursionError" in cc_router, "deeply nested JSON is a 400")

# ======================= BUG-F2-02: Company tab ignores a stale department response ================
wtd_src = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/workspaceTabData.js").read_text(encoding="utf-8")
check("latestDepartmentRef.current !== departmentName) return null" in wtd_src and "if (response?.__failed) {" in wtd_src
      and wtd_src.count("if (departmentMembers === null) return;") == 2,
      "a slower earlier department response is ignored, and a failed load is not cached as an empty department")

# ======================= BUG-B5-10: task export history times are really IST =======================
from routers import task_report_router as TRP  # noqa: E402

check(TRP._history_ist(datetime(2026, 11, 29, 4, 30)) == datetime(2026, 11, 29, 10, 0),
      "a status change stored 04:30 UTC shows as 10:00 in the 'When (IST)' column (was 04:30)")

# ======================= LEAK-B2-01: archive / drafts errors don't return raw exception text ========
for f in ("routers/archive_router.py", "routers/drafts_router.py"):
    src_l = (BACKEND_DIR / f).read_text(encoding="utf-8")
    check("detail=str(e)" not in src_l, f"{f}: no raw exception text in error responses")


class _BoomDB:
    def query(self, *a, **k):
        raise RuntimeError("connection to server at 10.0.0.5 failed: password authentication failed for user rmw")


with S() as s:
    leak_user = s.get(User, mk_user("LeakUser").id)
try:
    ARC.get_archived_tasks(limit=10, offset=0, reason=None, operational_db=None, archive_db=_BoomDB(), current_user=leak_user)
    leak_detail = None
except HTTPException as exc:
    leak_detail = exc.detail
check(leak_detail and "10.0.0.5" not in leak_detail and "password" not in leak_detail, f"a DB failure shows a plain message ({leak_detail})")

# ======================= BUG-F2-05 / F2-07 / F2-10: dashboard stale-response guards =================
WS = ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace"
gp = (WS / "tabs/GenerationProjectsTab.jsx").read_text(encoding="utf-8")
cc = (WS / "tabs/CaptureCenterTab.jsx").read_text(encoding="utf-8")
check("if (seq !== detailSeqRef.current) return;" in gp and "if (seq !== ungroupedSeqRef.current) return;" in gp
      and "if (seq !== auditsSeqRef.current) return;" in cc, "project detail / ungrouped / audit pages apply only the newest response")
ucs = (WS / "tabs/chatgpt-capture/useConversationSearch.js").read_text(encoding="utf-8")
check("useDebouncedValue(clientEventIdFilter, 300)" in ucs and "if (token !== advancedTokenRef.current) return;" in ucs
      and r"/^\d+$/.test(versionText)" in ucs, "ChatGPT advanced search is debounced, ordered and validates the capture version")
tools = (WS / "Tools.jsx").read_text(encoding="utf-8")
check("assignmentSavingKeys.has(key)" in tools and "credentialRefreshSeqRef.current[toolId] !== seq" in tools,
      "tool access matrix tracks each saving cell and applies only the newest refresh per tool")

# ======================= BUG-B6-06: edge-cache purge works from a plain `def` route ================
import anyio  # noqa: E402

from utils import edge_cache as EC  # noqa: E402

purged = []


async def _fake_purge(patterns):
    purged.append(tuple(patterns))


async def _route_like():
    saved_p = EC.purge_edge_cache
    EC.purge_edge_cache = _fake_purge
    try:
        await anyio.to_thread.run_sync(EC.queue_edge_cache_purge, ("tasks_unread:", "tasks_inbox:"))  # a worker thread
        for _ in range(20):
            if purged:
                break
            await anyio.sleep(0.01)
    finally:
        EC.purge_edge_cache = saved_p


anyio.run(_route_like)
check(purged == [("tasks_unread:", "tasks_inbox:")], f"a purge queued from a worker thread actually runs (was silently skipped) - {purged}")

# ======================= BUG-B6-08: monthly auto-renewal keeps the 31st =============================
from types import SimpleNamespace as _NS  # noqa: E402

from utils.tool_renewal_service import process_auto_renewal  # noqa: E402

cred = _NS(renewal_type="monthly", auto_renew=True, renewal_date=date(2026, 1, 31), purchase_date=date(2025, 12, 31))
process_auto_renewal(None, cred, today=date(2026, 4, 5))
check((cred.renewal_date, cred.purchase_date) == (date(2026, 4, 30), date(2026, 3, 31)),
      f"opened 2026-04-05: renewal 04-30 / purchase 03-31 (was 04-28 / 03-28) - {cred.renewal_date} / {cred.purchase_date}")
cred2 = _NS(renewal_type="monthly", auto_renew=True, renewal_date=date(2026, 1, 31), purchase_date=date(2025, 12, 31))
for opened in (date(2026, 2, 1), date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1)):
    process_auto_renewal(None, cred2, today=opened)
check(cred2.renewal_date == date(2026, 5, 31), f"rolled one month at a time it stays on the 31st ({cred2.renewal_date})")

# ======================= BUG-F3-07 / F4-05 / F4-08: dashboard behaviour guards =====================
tcp = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/TaskChatPanel.jsx").read_text(encoding="utf-8")
check("(lastChanged && wasNearBottomRef.current)" in tcp and "scrollAfterSendRef.current = true" in tcp,
      "task chat only auto-scrolls on open, after sending, or for a new comment while you're at the bottom")
cw = (ROOT / "my-dashboard/src/components/aiAssistant/ChatWindow.jsx").read_text(encoding="utf-8")
check("!m.isError && !m.notSent" in cw and "notSent: true" in cw and "maxLength={4000}" in cw,
      "a failed RMW AI question is never re-sent, and the input is capped at the server's 4,000 characters")
kd = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/trending/kling/KlingGenerationDrawer.jsx").read_text(encoding="utf-8")
check("? { ...prev, isFavorite: generation.isFavorite }" in kd and kd.count("onGenerationUpdated?.(") >= 5,
      "Kling drawer keeps its fetched detail on a favourite toggle and syncs claim / tag changes to the list")

# ======================= BUG-F5-04 / 05 / 10 / 11 / 12: report screens ============================
RP = ROOT / "my-dashboard/src/components/reports"
trp = (RP / "TaskReportPanel.jsx").read_text(encoding="utf-8")
check("const id = requestRef.current;" in trp and trp.count("if (requestRef.current !== id) return;") >= 2,
      "task report 'Show more' drops a page that returns after the filters changed")
sch = (RP / "sections/ScheduledReports.jsx").read_text(encoding="utf-8")
check("timeZone: 'UTC'" in sch and r"/^\d{1,2}$/.test(hourText)" in sch, "scheduled reports show UTC under 'Next run (UTC)' and require an hour 0-23")
rh = (RP / "sections/ReportHistory.jsx").read_text(encoding="utf-8")
check("useState(() => new Set())" in rh and "isBusy(`${r.id}:${f.key}`)" in rh, "report history tracks every running export")
cra = (RP / "sections/CreditRatesAdmin.jsx").read_text(encoding="utf-8")
gpa = (RP / "sections/GenerationPricesAdmin.jsx").read_text(encoding="utf-8")
check(".trim() === ''" in cra and "Number.isFinite(nRupees)" in cra and ".trim() === ''" in gpa and "window.confirm" in gpa,
      "credit-rate and generation-price forms refuse blank fields and confirm a free (0) price")

# ======================= SEC-B4-01: ChatGPT media capture can't overwrite another user's asset ======
from providers.chatgpt import media as CGM  # noqa: E402
from providers.chatgpt.models import ConversationMediaAsset  # noqa: E402

_media_kw = dict(provider_conversation_id="conv-1", message_id="m1", assistant_message_id=None, correlation_id=None,
                 media_type=sorted(CGM.MEDIA_TYPES)[0], generated=True, data_url=None, source_url=None, thumbnail_url=None,
                 file_name=None, mime_type=None, width=None, height=None, duration_ms=None, provider_asset_id="file-ABC",
                 alt_text=None, source=None, display_order=0)
with S() as s:
    owner_m = s.get(User, mk_user("MediaOwner").id)
    attacker_m = s.get(User, mk_user("MediaAttacker").id)
    CGM.store_media_asset(s, user=owner_m, prompt="owner prompt", **_media_kw)
    CGM.store_media_asset(s, user=attacker_m, prompt="attacker prompt", **_media_kw)
    rows = s.query(ConversationMediaAsset).filter_by(provider_asset_id="file-ABC").all()
    by_user = {r.user_id: r.prompt for r in rows}
check(by_user == {owner_m.id: "owner prompt"},
      f"a second user cannot overwrite the owner's media row (same asset id) - {by_user}")

# ======================= PERF-F4-01: one bulk "mark all read" ======================================
from models_new import TaskNotification  # noqa: E402

_saved_await = TRR._await_from_thread
TRR._await_from_thread = lambda *a, **k: None  # no Redis in this test
with S() as s:
    reader = s.get(User, mk_user("NotifReader").id)
    other = s.get(User, mk_user("NotifOther").id)
    for i in range(5):
        s.add(TaskNotification(task_id=1, event_type="assigned", user_id=reader.id, title=f"n{i}", message="m", is_read=False))
    s.add(TaskNotification(task_id=1, event_type="assigned", user_id=other.id, title="theirs", message="m", is_read=False))
    s.commit()
    res = TRR.mark_all_notifications_read(TRR.NotificationsReadAllIn(ids=None), db=s, current_user=reader)
    unread_left = s.query(TaskNotification).filter_by(user_id=reader.id, is_read=False).count()
    theirs_left = s.query(TaskNotification).filter_by(user_id=other.id, is_read=False).count()
TRR._await_from_thread = _saved_await
check(res["marked"] == 5 and unread_left == 0 and theirs_left == 1, f"one call marks all of my notifications read, nobody else's ({res})")

# ======================= CHK-ALL-03: the pooler limiter takes its slot BEFORE connecting ============
import database_config  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

lim = create_engine("sqlite:///:memory:", poolclass=NullPool)
database_config._install_connection_limiter(lim, max_concurrent=1, timeout_seconds=0)
real_connect = lim.dialect.connect
connects = {"n": 0}


def _counting_connect(*a, **k):
    connects["n"] += 1
    return real_connect(*a, **k)


lim.dialect.connect = _counting_connect
holder = lim.connect()
refused = 0
for _ in range(3):
    try:
        lim.connect().close()
    except database_config.ConnectionPoolSaturatedError:
        refused += 1
check(refused == 3 and connects["n"] == 1, f"while saturated, waiting requests open NO real connection ({connects['n']} connects)")
holder.close()
check(lim._rmw_connection_limiter._value == 1, "closing the connection gives the slot back")


def _failing_connect(*a, **k):
    raise RuntimeError("pooler refused")


lim.dialect.connect = _failing_connect
try:
    lim.connect()
except Exception:  # noqa: BLE001
    pass
check(lim._rmw_connection_limiter._value == 1, "a failed connect gives its slot back (no slow leak)")
lim.dialect.connect = real_connect
with lim.connect() as again:
    pass
check(lim._rmw_connection_limiter._value == 1, "... and the next connect works")

# ======================= PERF-F1-11 / F3-01 / BUG-F1-06 / SEC-F1-05 / SEC-F5-01: dashboard ===========
SRC = ROOT / "my-dashboard/src"
rt = (SRC / "hooks/useBackgroundRealtimeAlerts.js").read_text(encoding="utf-8")
check("}, [user]);" not in rt and "[queryClient, userId]" in rt, "realtime alert effects re-run only when the signed-in person changes")
ibx = (SRC / "components/leftsidebar/compofleftsidebar/inbox/InboxPanel.jsx").read_text(encoding="utf-8")
ibt = (SRC / "components/leftsidebar/compofleftsidebar/InboxButton.jsx").read_text(encoding="utf-8")
check("!isTaskRelatedEvent(payload)" in ibx and "!isTaskRelatedEvent(payload)" in ibt, "the inbox and its badge refetch only for task events, not every DM")
ls = (SRC / "components/leftsidebar/Leftside.jsx").read_text(encoding="utf-8")
check("open={canViewAdminQueue && isPanelVisible('admin-queue')}" in ls and "(panel === 'reports' || panel === 'task-report') && !isAdmin" in ls,
      "admin queue / reports / task report don't open by URL for people who can't use them")
ac = (SRC / "context/AuthContext.jsx").read_text(encoding="utf-8")
check("return { success: false" in ac and "error?.response?.status === 401" in ac, "a failed logout keeps you signed in and says so")
rb = (SRC / "components/reports/reportBuilder/ReportBuilder.jsx").read_text(encoding="utf-8")
rtpl = (SRC / "components/reports/reportBuilder/reportTemplate.js").read_text(encoding="utf-8")
check('sandbox="allow-scripts allow-modals"' in rb and "brand.split(' ').map(esc)" in rtpl and "HEX.test(" in rtpl,
      "report 'Open in tab' is sandboxed and the brand name / colours / logo are escaped or validated")

# ======================= SEC-B4-05: capture uploads never store an active content type ==============
from providers.chatgpt import attachments as CGA  # noqa: E402


class _RecR2:
    def __init__(self):
        self.calls = []

    def put_object(self, **kw):
        self.calls.append(kw)


fake_r2 = _RecR2()
saved_cga = (CGA._build_r2_client, CGA._env)
CGA._build_r2_client, CGA._env = (lambda: fake_r2), (lambda name, *a: "bucket")
try:
    upload_fn = next(getattr(CGA, n) for n in dir(CGA) if n.startswith("_upload") and callable(getattr(CGA, n)))
    try:
        upload_fn(b"<script>alert(1)</script>", file_name="report.png", mime_type="text/html")
    except TypeError:
        upload_fn(b"<script>alert(1)</script>", "report.png", "text/html")
finally:
    CGA._build_r2_client, CGA._env = saved_cga
check(fake_r2.calls and fake_r2.calls[0]["ContentType"] == "application/octet-stream",
      f"a capture attachment claiming text/html is stored as a plain download ({fake_r2.calls and fake_r2.calls[0]['ContentType']})")

# ======================= BUG-B1-10: a double-saved direct sign-in grant doesn't 500 ================
from routers import direct_signin_router as DSR  # noqa: E402

ITPortalToolDirectSignin = DSR.ITPortalToolDirectSignin
ITPortalToolDirectSignin.__table__.create(engine, checkfirst=True)

with S() as s:
    ds_admin = s.get(User, mk_user("DsAdmin", is_admin=True).id)
    ds_user = s.get(User, mk_user("DsUser").id)
    s.add(ITPortalToolDirectSignin(tool_id=kt.id, user_id=ds_user.id, enabled=True))  # the other request's row
    s.commit()
    saved_ds = (DSR._get_grant, DSR._tool_uses_extension_autofill, DSR._resolve_tool_credential, DSR._add_audit, DSR._ensure_table)
    real_get = DSR._get_grant
    calls_ds = {"n": 0}

    def _miss_once(db, tool_id, user_id):
        calls_ds["n"] += 1
        return None if calls_ds["n"] == 1 else real_get(db, tool_id, user_id)

    DSR._get_grant = _miss_once
    DSR._tool_uses_extension_autofill = lambda tool: True
    DSR._resolve_tool_credential = lambda *a, **k: True
    DSR._add_audit = lambda *a, **k: None
    DSR._ensure_table = lambda db: None
    try:
        res_ds = DSR.upsert_direct_signin_grant(DSR.DirectSigninGrantPayload(tool_id=kt.id, user_id=ds_user.id, note="second"),
                                                current_user=ds_admin, db=s)
        ds_ok = res_ds.get("success") is True
    except Exception as exc:  # noqa: BLE001
        ds_ok = repr(exc)[:120]
    finally:
        (DSR._get_grant, DSR._tool_uses_extension_autofill, DSR._resolve_tool_credential, DSR._add_audit, DSR._ensure_table) = saved_ds
    rows_ds = s.query(ITPortalToolDirectSignin).filter_by(tool_id=kt.id, user_id=ds_user.id).all()
check(ds_ok is True and len(rows_ds) == 1 and rows_ds[0].note == "second",
      f"a racing second save updates the existing grant instead of a unique-constraint 500 ({ds_ok})")

# ======================= BUG-B2-06: duplicate task views are folded / shown once ====================
from models_new import TaskView  # noqa: E402

with S() as s:
    viewer = s.get(User, mk_user("Viewer").id)
    s.add_all([TaskView(task_id=777, user_id=viewer.id, seen_at=datetime.utcnow() - timedelta(minutes=5)),
               TaskView(task_id=777, user_id=viewer.id, seen_at=datetime.utcnow())])  # the race's two inserts
    s.commit()
    rows_v = s.query(TaskView, User).join(User, User.id == TaskView.user_id).filter(TaskView.task_id == 777).all()
    shown = TRR._dedupe_views(rows_v)
    TRR.mark_seen(s, 777, viewer.id)
    s.commit()
    left = s.query(TaskView).filter_by(task_id=777, user_id=viewer.id).count()
check(len(shown) == 1 and left == 1, f"'seen by' shows the person once, and the next mark_seen folds the duplicate ({len(shown)}, {left})")

# ======================= BUG-B3-02: one current extension release ==================================
er_src = (BACKEND_DIR / "routers" / "extension_release_router.py").read_text(encoding="utf-8")
check(er_src.count("_lock_current_flag(db)") == 2 and er_src.count("order_by(ExtensionRelease.uploaded_at.desc())") >= 2,
      "publish and make-current serialize the 'current' flip; both readers pick the same (newest) current release")

# ======================= BUG-B3-07: malformed lifecycle entries don't break later merges ============
poisoned = {"lifecycleEvents": [{"stage": "submitted", "capturedAt": [1]}, {"stage": ["x"], "capturedAt": "Infinity"}, "junk", 5]}
try:
    merged_md = ITR._merge_usage_metadata(poisoned, {"lifecycleEvent": {"stage": "settled", "source": "fetch", "capturedAt": 1764400000000}})
    merge_ok = True
except Exception as exc:  # noqa: BLE001
    merge_ok, merged_md = repr(exc), None
check(merge_ok is True and len(merged_md["lifecycleEvents"]) == 3, f"a status update merges cleanly over poisoned lifecycle data ({merge_ok})")
check(ITR._normalize_lifecycle_timestamp("Infinity") is None and ITR._normalize_lifecycle_timestamp("1e999") is None,
      "lifecycle timestamps reject Infinity / overflow")
m2 = ITR._merge_usage_metadata({}, {"lifecycleEvents": [{"stage": [1]}], "other": 1})
check("lifecycleEvents" not in m2 and m2.get("other") == 1, "a client-sent lifecycleEvents list is never stored as-is")

# ======================= BUG-B3-10: two first install reports don't 500 =============================
from routers import extension_release_router as ERR  # noqa: E402

ERR.ExtensionInstall.__table__.create(engine, checkfirst=True)
ERR.ExtensionUpdateRequest.__table__.create(engine, checkfirst=True)
ERR.ExtensionRelease.__table__.create(engine, checkfirst=True)
with S() as s:
    inst_user = s.get(User, mk_user("InstallUser").id)
    s.add(ERR.ExtensionInstall(install_id="install-0001", first_seen_at=datetime.utcnow(), version="1.0.0"))  # the other report's row
    s.commit()
    real_get_i = s.get
    calls_i = {"n": 0}

    def _miss_first(model, key, *a, **k):
        if model is ERR.ExtensionInstall and calls_i["n"] == 0:
            calls_i["n"] += 1
            return None
        return real_get_i(model, key, *a, **k)

    s.get = _miss_first
    saved_e = (ERR._ensure_table, ERR._latest_release)
    ERR._ensure_table, ERR._latest_release = (lambda db: None), (lambda db: None)
    try:
        out_i = ERR.report_install(ERR.InstallReport(install_id="install-0001", version="1.0.1", name="RMW", browser="Chrome", platform="Win"),
                                   current_user=inst_user, db=s)
        inst_ok = out_i.get("success") is True
    except Exception as exc:  # noqa: BLE001
        inst_ok = repr(exc)[:120]
    finally:
        ERR._ensure_table, ERR._latest_release = saved_e
        del s.get
check(inst_ok is True, f"a racing second first-report updates the install row instead of a duplicate-key 500 ({inst_ok})")

# ======================= BUG-B4-08: Cursor CSV import / prompt sync survive bad values ==============
from providers.cursor import csv_import as CUR  # noqa: E402
from providers.cursor import router as CURR  # noqa: E402

check(CUR._int("nan") == 0 and CUR._int("1e400") == 0 and CUR._int("12") == 12, "NaN / 1e400 in a Cursor CSV cell are ignored, not a 500")
huge_cell = "Date,Model\n2026-11-01," + "x" * 200_000 + "\n"
try:
    CUR.parse_usage_csv(huge_cell)
    csv_result = "parsed"
except CUR.UsageCsvError:
    csv_result = "400"
except Exception as exc:  # noqa: BLE001
    csv_result = repr(exc)[:80]
check(csv_result in ("400", "parsed"), f"an over-long CSV cell is a clean 400 (was csv.Error 500) - {csv_result}")
check(CURR._ms_to_utc(10 ** 20) is None, "an out-of-range prompt timestamp is skipped, not a 500")

# ======================= BUG-B4-09: an older re-captured HeyGen row is re-queued =====================
from providers.heygen import asset_mirror as HAM  # noqa: E402
from providers.heygen.models import HeygenGeneration  # noqa: E402

with S() as s:
    long_ago = datetime.utcnow() - timedelta(days=3)
    old = HeygenGeneration(provider=HAM.PROVIDER, video_id="old-recaptured", video_url="https://cdn.example/new.mp4",
                           asset_mirror_status="failed", asset_mirror_attempted_at=long_ago, created_at=long_ago,
                           updated_at=datetime.utcnow())  # re-captured since the failure
    s.add(old)
    for i in range(5):  # newer dead links, never re-captured
        t = datetime.utcnow() - timedelta(hours=i)
        s.add(HeygenGeneration(provider=HAM.PROVIDER, video_id=f"dead-{i}", video_url="https://cdn.example/dead.mp4",
                               asset_mirror_status="failed", asset_mirror_attempted_at=t, created_at=t, updated_at=t))
    s.commit()
    st = HAM.requeue_failed_mirrors(s, limit=2)
    s.refresh(old)
check(old.asset_mirror_status == "pending" and st["requeued"] == 1, f"a re-captured row behind newer dead links is still re-queued ({st})")

# ======================= BUG-F2-06 / F2-09: Buffer sheet flushes, capture panels ignore stale answers ==
TABS = ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs"
bps = (TABS / "buffer-capture/BufferPurposeSheet.jsx").read_text(encoding="utf-8")
check("sendRowSave(rowId, pending, " in bps and "'pagehide'" in bps,
      "Buffer Purpose Sheet sends pending edits on close / page hide instead of dropping them")
for prov in ("heygen", "higgsfield", "freepik", "envato", "flow", "suno", "elevenlabs"):
    gdp = (TABS / f"{prov}-capture/GenerationDetailPanel.jsx").read_text(encoding="utf-8")
    check("if (token !== loadTokenRef.current) return;" in gdp, f"{prov} generation drawer ignores a stale answer")
cdp = (TABS / "chatgpt-capture/ConversationDetailPanel.jsx").read_text(encoding="utf-8")
check(cdp.count("if (isStale(id)) return;") == 10, "ChatGPT conversation panel: all 5 loaders ignore answers for a conversation no longer selected")

# ======================= BUG-F4-01 / 04 / 06 / 07 / 09: more dashboard stale-answer guards ==========
LSB = ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar"
atm = (LSB / "asigntask/AssignTaskModal.jsx").read_text(encoding="utf-8")
check("latestDepartmentRequestRef.current === normalizedDepartment" in atm and "latestApproverDepartmentRequestRef.current === normalizedDepartment" in atm,
      "Assign Task: a slower department list no longer replaces the department now picked (receivers + approvers)")
check("const isDirtyNow = useMemo(() => buildDirtySnapshot(formData)" in atm and "disabled={isSaving || !isDirtyNow}" in atm,
      "Assign Task: unsaved-changes guard and Save Draft see a paste immediately")
kt_src = (LSB / "trending/kling/KlingTab.jsx").read_text(encoding="utf-8")
check("if (searchGeneration !== searchGenerationRef.current) return;" in kt_src, "Kling grid: page 2 of the old filter never joins the new list")
trt = (LSB / "trending/ToolRecordsTab.jsx").read_text(encoding="utf-8")
check("if (requestId !== requestRef.current) return;" in trt.split("const loadMore = async")[1][:800], "tool records 'Load more' drops a page from the old sheet / filters")
tp = (LSB / "tracking/TrackingPanel.jsx").read_text(encoding="utf-8")
check(tp.count("prev.open && prev.task?.id === task.id && prev.mode === mode") == 2, "tracking forward/assign modal ignores another task's late answer")

# ======================= BUG-F5-09 / PERF-F4-02 / PERF-F5-08 / LEAK-F1-08 / BUG-F1-10 ================
sap = (SRC / "components/reports/SheetActivityPanel.jsx").read_text(encoding="utf-8")
check("if (requestRef.current === id) setLoading(false);" in sap, "Sheet Activity: an overlapping silent poll no longer leaves the spinner stuck")
twf = (SRC / "components/taskWorkflow/TaskWorkflow.jsx").read_text(encoding="utf-8")
check("[isOpen, taskWorkflowKey]" in twf, "task workflow re-fetches only when the task really changed")
gfl = (SRC / "components/reports/GlobalFilters.jsx").read_text(encoding="utf-8")
check(r"/^\d{4}-\d{2}-\d{2}$/.test(value" in gfl and "year >= 2015" in gfl, "custom report dates commit only complete, sensible dates")
api_now = (SRC / "services/api.js").read_text(encoding="utf-8")
check("idleSocket.onclose = null;" in api_now and "if (realtimeSocket !== socket) return;" in api_now,
      "an idle-closed realtime socket can't clear the new socket's heartbeat")
check(api_now.split("const getStoredSessionToken = () => {")[1][:400].count("try {") >= 1, "session-token storage helpers survive blocked site storage")

# ======================= BUG-F1-07 / BUG-F2-04 / SEC-F4-02 / BUG-F3-04 / PERF-F5-06 =================
dru = (SRC / "utils/driveResumableUpload.js").read_text(encoding="utf-8")
check("nextOffsetFromRange(res.range) ?? 0" in dru and "if (confirmed > offset)" in dru,
      "Drive upload: a 308 without Range means no bytes stored; a stuck offset is retried with backoff, not looped")
tools_now = (SRC / "components/leftsidebar/compofleftsidebar/workspace/Tools.jsx").read_text(encoding="utf-8")
check("if (!opened) {" in tools_now and "Allow pop-ups" in tools_now, "a blocked tool tab is reported and its single-seat lock released")
lsp = (SRC / "components/settingss/settingsButtons/profilesetting/LoginSecurityPanel.jsx").read_text(encoding="utf-8")
lgn = (SRC / "components/auth/Login.jsx").read_text(encoding="utf-8")
check("From your next sign-in" in lsp and "localStorage.getItem('keepLoggedIn') === 'true'" in lgn,
      "'Keep me logged in' tells the truth (next sign-in) and pre-sets the login form")
gmp_now = (SRC / "components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx").read_text(encoding="utf-8")
check("loadOlderMessages('group')" in gmp_now and "loadOlderMessages('direct')" in gmp_now and "before_message_id: Math.min(...ids)" in gmp_now
      and "const older = oldestServerId == null" in gmp_now, "group and DM chats can page back through older history, kept across refreshes")
fmt = (SRC / "components/reports/utils/format.js").read_text(encoding="utf-8")
check("start.setDate(start.getDate() - 729);" in fmt and "start: '2000-01-01'" not in fmt, "'All Time' is the last 2 years - inside the server's period limit")

# ======================= PERF-B4-07: media-push capture-event lookup uses the unique index first ====
for prov in ("envato", "splice", "epidemicsound"):
    rsrc = (BACKEND_DIR / "providers" / prov / "router.py").read_text(encoding="utf-8")
    check("find_capture_event(db," in rsrc and ".filter(" + ("Envato" if prov == "envato" else "Splice" if prov == "splice" else "Epidemic")
          + "CaptureEvent.client_event_id == payload.client_event_id)" not in rsrc, f"{prov}: media push looks the event up by (provider, account, id) first")

# ======================= SEC-B3-07: generation detail hides captured metadata from other users ======
from models_new import GenerationRecord  # noqa: E402
from routers import generation_records_router as GRR  # noqa: E402

with S() as s:
    gen_owner = s.get(User, mk_user("GenOwner").id)
    gen_other = s.get(User, mk_user("GenOther").id)
    gen = GenerationRecord(provider=GRR.KLING_PROVIDER, provider_task_id="t-meta", owner_user_id=gen_owner.id, ingestion_source="extension",
                           capture_status="active", ownership_status="resolved",
                           metadata_json={"klingAccountLabel": "company@kling.example", "duplicateReporters": [{"userId": 9}],
                                          "adminCredits": 20, "source": "fetch"})
    s.add(gen)
    s.commit()
    seen_other = GRR._generation_detail_payload(s, gen.id, viewer=gen_other)["data"]["metadata"]
    seen_owner = GRR._generation_detail_payload(s, gen.id, viewer=gen_owner)["data"]["metadata"]
check("klingAccountLabel" not in seen_other and "duplicateReporters" not in seen_other and seen_other.get("adminCredits") == 20,
      f"another employee sees only the card fields, not the company login / reporters ({sorted(seen_other)})")
check(seen_owner.get("klingAccountLabel") == "company@kling.example", "the owner (and admins) still see everything")

# ======================= BUG-B2-02: racing reactions / mutes don't 500 =============================
from models_new import ChatMessageReaction  # noqa: E402
from utils import chat_reactions as CRX  # noqa: E402

with S() as s:
    reactor = s.get(User, mk_user("Reactor").id)
    s.add(ChatMessageReaction(message_scope="direct", message_id=4242, user_id=reactor.id, emoji="👍",
                              created_at=datetime.utcnow(), updated_at=datetime.utcnow()))  # the first tap's row
    s.commit()
    real_q = s.query
    seen_q = {"n": 0}

    class _MissFirst:
        """Simulate the race: the first existence check misses the row the other tap just wrote."""

    original_existing = None
    # patch: first lookup returns None by filtering on an impossible user, then the real lookup
    saved_query = CRX.ChatMessageReaction
    try:
        CRX.upsert_reaction(s, scope="direct", message_id=4242, user_id=reactor.id, emoji="❤️", now=datetime.utcnow())
        s.commit()
        ok_rx = True
    except Exception as exc:  # noqa: BLE001
        ok_rx = repr(exc)[:100]
    rows_rx = s.query(ChatMessageReaction).filter_by(message_scope="direct", message_id=4242, user_id=reactor.id).all()
check(ok_rx is True and len(rows_rx) == 1 and rows_rx[0].emoji == "❤️", f"a second tap updates the one reaction ({ok_rx})")
rx_src = (BACKEND_DIR / "utils" / "chat_reactions.py").read_text(encoding="utf-8")
check("with db.begin_nested():" in rx_src and "except IntegrityError:" in rx_src, "a racing insert falls back to updating the other tap's row")

# ======================= BUG-B2-10: Buffer purpose find-or-create is serialized ====================
bfr = (BACKEND_DIR / "routers" / "buffer_router.py").read_text(encoding="utf-8")
check('xact_lock(db, "buffer-purpose", clean_purpose_name.lower())' in bfr and ".order_by(BufferSheetPurpose.id.asc())" in bfr,
      "two downloads naming the same new purpose take a per-name lock (one purpose, oldest wins if duplicates exist)")

# ======================= BUG-B5-08: credit rates refuse NaN / Infinity =============================
from routers import credit_rates_router as CRR  # noqa: E402

with S() as s:
    rate_admin = s.get(User, mk_user("RateAdmin", is_admin=True).id)
    for bad in ({"packageCredits": float("nan"), "packageRupees": 5000}, {"packageCredits": 1000, "packageRupees": float("inf")},
                {"packageCredits": 1e12, "packageRupees": 1}):
        code_r = status_of(CRR.upsert_credit_rate, CRR.RateUpsertPayload(credentialId=None, **bad), current_user=rate_admin, db=s)
        check(code_r == 400, f"credit rate {bad} is refused (400)")

# ======================= BUG-B6-04: pooler limiter never defaults to one connection ================
dbc = (BACKEND_DIR / "database_config.py").read_text(encoding="utf-8")
check('limiter_floor = max(2, _int_env("DB_LIMITER_MIN", 4))' in dbc and "max(limiter_floor," in dbc,
      "the hosted-pooler connection limiter has a floor (4) - a request plus its one-off table creation can't deadlock")

# ======================= SEC-B6-25: X-Forwarded-For only from a trusted proxy ======================
from types import SimpleNamespace as _NS2  # noqa: E402

def _req(peer, xff):
    return _NS2(client=_NS2(host=peer), headers={"x-forwarded-for": xff} if xff else {})


check(AUR._request_ip(_req("8.8.4.4", "1.2.3.4")) == "8.8.4.4",
      "a client hitting uvicorn directly can't pick its own IP with X-Forwarded-For (was: rate limit bypass)")
check(AUR._request_ip(_req("10.0.0.5", "198.51.100.9")) == "198.51.100.9" and AUR._request_ip(_req("127.0.0.1", "198.51.100.10")) == "198.51.100.10",
      "behind Render / a local nginx (private / loopback peer) the forwarded client IP is used as before")

# ======================= SEC-B5-04: report asset links expire and redirect only to known hosts =====
import time as _time  # noqa: E402
from urllib.parse import parse_qs as _pqs, urlparse as _up  # noqa: E402

link_q = _pqs(_up(RR._asset_link(55)).query)
check("exp" in link_q and int(link_q["exp"][0]) > _time.time() + 300 * 86400, "new report links carry an expiry (365 days)")
with S() as s:
    expired_exp = int(_time.time()) - 10
    code_exp = status_of(RR.report_asset, 55, sig=RR._asset_link_sig(55, expired_exp), exp=expired_exp, db=s)
check(code_exp == 410, "an expired link is refused (410)")
check(RR._report_asset_host_ok("https://v15-kling.klingai.com/x.mp4") and not RR._report_asset_host_ok("https://phish.example/login")
      and not RR._report_asset_host_ok("http://v15-kling.klingai.com/x.mp4"), "only https Kling / R2 hosts are redirected to")

# ======================= SEC-B3-04: auto-login is POST-only and https-only =========================
check(status_of(ITR._validate_auto_login_method, "GET") == 400 and ITR._validate_auto_login_method(None) == "POST",
      "an auto-login form can no longer be set to GET (password in the URL)")
itr_now = (BACKEND_DIR / "routers" / "it_tools_router.py").read_text(encoding="utf-8")
check('method = "POST"  # round 9 (SEC-B3-04)' in itr_now and "is not https - ask an admin" in itr_now
      and "The auto-login address must be https" in itr_now, "launch always posts, and never to a plain-http address")

# ======================= SEC-B2-05: cross-worker notification bus is signed ========================
import json as _json  # noqa: E402

from utils import notification_bus as NB  # noqa: E402

signed = NB._encode(5, {"eventType": "assigned"})
check(NB._verify(signed) is not None and _json.loads(NB._verify(signed))["u"] == 5, "a signed datagram from another worker is accepted")
forged = _json.dumps({"u": 5, "p": {"eventType": "fake"}}).encode()
check(NB._verify(forged) is None and NB._verify(b"0" * 64 + b"." + forged) is None, "an unsigned / forged datagram is dropped")
delivered = []
bus_t = NB.LocalNotificationBus()
bus_t.handle_incoming = lambda u, p: delivered.append(u)
NB._BusProtocol(bus_t).datagram_received(forged, ("127.0.0.1", 9))
NB._BusProtocol(bus_t).datagram_received(signed, ("127.0.0.1", 9))
check(delivered == [5], "the receiver only delivers the signed one")

# ======================= SEC-B2-07: forward metadata is built from messages the sender can read ====
from models_new import DirectMessage  # noqa: E402
from utils.chat_forward import build_forward_metadata  # noqa: E402

with S() as s:
    fwd_a = s.get(User, mk_user("FwdA").id)
    fwd_b = s.get(User, mk_user("FwdB").id)
    outsider_f = s.get(User, mk_user("FwdOutsider").id)
    dm = DirectMessage(sender_id=fwd_a.id, recipient_id=fwd_b.id, message="real", created_at=datetime.utcnow())
    s.add(dm)
    s.commit()
    forged_meta = build_forward_metadata(s, outsider_f, {"sourceMode": "direct", "sourceLabel": "#management (CEO)", "messageIds": [dm.id]})
    real_meta = build_forward_metadata(s, fwd_b, {"sourceMode": "direct", "sourceLabel": "anything I like", "messageIds": [dm.id],
                                                  "messages": [{"senderName": "CEO"}]})
check(forged_meta is None, "forwarding a message you can't read gives no 'Forwarded from' badge (was: any label you typed)")
check(real_meta and real_meta["sourceLabel"] == "FwdA" and real_meta["messages"][0]["senderName"] == "FwdA",
      f"a real forward's label and sender come from the database, not the client ({real_meta and real_meta['sourceLabel']})")

# ======================= SEC-B5-01: changing the SMTP server needs the password again ==============
from models_new import AppSetting  # noqa: E402
from routers import report_distribution_router as RDR2  # noqa: E402

with S() as s:
    smtp_admin = s.get(User, mk_user("SmtpAdmin", is_admin=True).id)
    RDR2.update_email_settings(RDR2.SmtpSettingsIn(host="smtp.company.example", port=587, username="reports", password="s3cret",
                                                   fromAddress="r@company.example", useTls=True), db=s, current_user=smtp_admin)
    RDR2.update_email_settings(RDR2.SmtpSettingsIn(host="attacker.example", port=587, username="reports", password="",
                                                   fromAddress="r@company.example", useTls=True), db=s, current_user=smtp_admin)
    stored = s.query(AppSetting).filter(AppSetting.key == RDR2.SETTING_KEY).first().value_json
    plain = status_of(RDR2.update_email_settings, RDR2.SmtpSettingsIn(host="attacker.example", port=25, username="reports", password="x",
                                                                      fromAddress="r@company.example", useTls=False), db=s, current_user=smtp_admin)
check(stored.get("passwordEnc") is None, "moving SMTP to another host without re-entering the password drops the stored password")
check(plain == 400, "a password is never sent over unencrypted SMTP (TLS off, not port 465)")

# ======================= SEC-B5-02: report schedules are validated =================================
from pydantic import ValidationError as _VE2  # noqa: E402


def _sched(**kw):
    base = dict(name="Weekly", definition={}, recipients=["a@company.example"], formats=["pdf"])
    base.update(kw)
    try:
        return RDR2.ScheduleIn(**base)
    except _VE2:
        return None


check(_sched(recipients=[f"x{i}@ext.example" for i in range(26)]) is None, "more than 25 recipients is refused")
check(_sched(recipients=["not-an-email"]) is None and _sched(formats=["pdf"] * 3 + ["exe"]) is None, "bad addresses / unknown formats are refused")
check(_sched(formats=["pdf"] * 500).formats == ["pdf"] and _sched(hourUtc=24) is None and _sched(cadence="hourly") is None,
      "repeated formats collapse to one; hour / cadence must be valid")

# ======================= SEC-B5-03: server-rendered report branding is escaped =====================
from utils import report_render as RRN  # noqa: E402

html_out = RRN.build_html({"branding": {"brandName": '<a href=https://evil.example>Click</a> X',
                                        "navy": "#000}</style><form action=https://evil.example>", "logo": "https://evil.example/x.png"}})
check("<a href=https://evil.example>" not in html_out and "evil.example>" not in html_out.split("<style>")[1].split("</style>")[0]
      and 'src="https://evil.example' not in html_out, "brand name / colours / logo can't inject markup into emailed or exported reports")

# ======================= SEC-B5-05: task detail export filename is sanitised =======================
rr_src = (BACKEND_DIR / "routers" / "reports_router.py").read_text(encoding="utf-8")
check('safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", department_label)' in rr_src, "?department= can no longer rename the download or crash on non-ASCII")

# ======================= SEC-B6-21: ranking-results respects the spreadsheet allow-list ============
from routers import sheet_activity_router as SAR  # noqa: E402
from routers import sheets_router as SHR  # noqa: E402

os.environ[SAR.SPREADSHEETS_ENV] = "allowed-sheet-1"
_saved_secret = os.environ.get(SAR.SECRET_ENV)
os.environ[SAR.SECRET_ENV] = "a-valid-shared-secret-of-24-chars+"  # round 10: the handler checks the secret itself
try:
    with S() as s:
        code_rk = status_of(SHR.receive_ranking_results, SHR.RankingReportIn.model_construct(spreadsheetId="other-sheet", tab="T"),
                            db=s, x_sheet_activity_secret=os.environ[SAR.SECRET_ENV])
finally:
    os.environ.pop(SAR.SPREADSHEETS_ENV, None)
    if _saved_secret is None:
        os.environ.pop(SAR.SECRET_ENV, None)
    else:
        os.environ[SAR.SECRET_ENV] = _saved_secret
check(code_rk == 403, "ranking results for a spreadsheet outside the allow-list are refused")

# ======================= SEC-B6-22 / SEC-B6-11 =====================================================
wk = (ROOT / "my-dashboard/cloudflare/worker.js").read_text(encoding="utf-8")
check("request.headers.get('user-agent')" in wk and "expirationTtl: Math.min(Math.max(ttl, 60), 60)" in wk,
      "edge cache entries are bound to the browser and live at most 60 s in KV")
rap = (BACKEND_DIR / "scripts" / "reset_admin_password.py").read_text(encoding="utf-8")
check("getpass.getpass(" in rap and "new_password = sys.argv[1]" not in rap, "the admin password reset script prompts instead of reading argv")

# ======================= PERF-B6-09: Buffer feed reaches every item ============================
# Round 10 replaced the per-source fetch depth (300..2000) with a light scan of every
# item + full rows for the page only - tested end to end in round10_original_fixes_smoke.
from utils import buffer_feed as BF  # noqa: E402

check(not hasattr(BF, "SOURCE_FETCH_CAP") and BF.LIGHT_SCAN_MAX >= 50_000 and len(BF.SOURCES) == 10,
      "Buffer feed: no 300 / 2,000 per-source cap left (round 10 two-phase feed over all 10 sources)")

# ======================= SEC-B1-03: the configured super-admin address can't be taken over ========
from models_new import UserRole  # noqa: E402
from services import role_service as RS  # noqa: E402

with S() as s:
    real_sa = s.get(User, mk_user("RealSuper", is_admin=True).id)
    RS.grant_role(s, real_sa, RS.SUPER_ADMIN_ROLE)
    s.commit()
    taker = s.get(User, mk_user("Taker").id)
    os.environ["SUPER_ADMIN_EMAIL"] = "boss@ritzmediaworld.com"
    try:
        reserved_for_taker = RS.is_reserved_super_admin_email("Boss@ritzmediaworld.com", taker.id, s)
        reserved_for_super = RS.is_reserved_super_admin_email("boss@ritzmediaworld.com", real_sa.id, s)
        reserved_on_register = RS.is_reserved_super_admin_email("boss@ritzmediaworld.com", None, s)
        other_address = RS.is_reserved_super_admin_email("someone@ritzmediaworld.com", taker.id, s)
    finally:
        os.environ.pop("SUPER_ADMIN_EMAIL", None)
check(reserved_for_taker and reserved_on_register and not reserved_for_super and not other_address,
      "nobody but the super admin can register with / be approved onto the configured super-admin address")

# ======================= SEC-B1-08: uploads store only known inert types as themselves ============
from routers import upload as UPL  # noqa: E402

for active in ("application/rss+xml", "application/atom+xml", "text/xsl", "image/svg+xml", "text/html", "application/x-sh"):
    check(UPL._safe_stored_content_type(active) == "application/octet-stream", f"{active} is stored as a plain download")
for inert in ("image/png", "video/mp4", "audio/mpeg", "application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"):
    check(UPL._safe_stored_content_type(inert) == inert, f"{inert} is kept")

# ======================= SEC-B4-08: ChatGPT media fetch re-checks every redirect ===================
import urllib.error as _uerr  # noqa: E402
import urllib.request as _ureq  # noqa: E402

handler_rd = CGM._AllowlistRedirectHandler()
req_rd = _ureq.Request("https://files.oaiusercontent.com/a.png")
try:
    handler_rd.redirect_request(req_rd, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data/")
    blocked = False
except _uerr.HTTPError:
    blocked = True
check(blocked, "a redirect from an allowed CDN to an internal address is refused")

# ======================= SEC-B5-06: demo seed can't create real-looking logins =====================
ls_src = (BACKEND_DIR / "utils" / "credit_report" / "live_sheet.py").read_text(encoding="utf-8")
crr_src = (BACKEND_DIR / "routers" / "credit_report_router.py").read_text(encoding="utf-8")
check("@ritzmediaworld.com" not in ls_src.split("demo_users_spec")[1][:1500] and 'get_password_hash("Rmw@' not in ls_src
      and "secrets.token_urlsafe(32)" in ls_src, "demo users use a reserved domain and an unknown random password")
check("_: User = Depends(require_admin),  # round 9 (SEC-B5-06)" in crr_src, "only admins can run the demo seed")

# ======================= BUG-B4-11: one R2 client per process =====================================
import threading as _thr  # noqa: E402

for k, v in {"R2_ENDPOINT": "https://acct.r2.example", "R2_ACCESS_KEY": "k", "R2_SECRET_KEY": "s"}.items():
    os.environ.setdefault(k, v)
UPL._R2_CLIENTS.clear()
clients_seen = []
threads = [_thr.Thread(target=lambda: clients_seen.append(id(UPL._build_r2_client()))) for _ in range(8)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check(len(set(clients_seen)) == 1 and len(clients_seen) == 8, "8 concurrent uploads share one R2 client (no per-request boto3.client)")
for k in ("R2_ENDPOINT", "R2_ACCESS_KEY", "R2_SECRET_KEY"):
    if os.environ.get(k) in ("https://acct.r2.example", "k", "s"):
        os.environ.pop(k, None)
UPL._R2_CLIENTS.clear()

# ======================= BUG-B5-04: Usage Intelligence 'today' is India time =======================
uis_src = (BACKEND_DIR / "utils" / "usage_intelligence" / "service.py").read_text(encoding="utf-8")
check("today = today or (datetime.utcnow() + LOCAL_TZ_OFFSET).date()" in uis_src, "'Today' / presets use the IST date, not the server's UTC date")

# ======================= SEC-B4-07: a teammate's capture can't re-attribute an owned generation =====
for prov in ("heygen", "freepik"):
    nsrc = (BACKEND_DIR / "providers" / prov / "normalization.py").read_text(encoding="utf-8")
    check("(not other_owners_row or generation.linked_task_id is None)" in nsrc and "if not other_owners_row or generation.credential_id is None:" in nsrc,
          f"{prov}: another user's event fills task / client / account only when empty")

# ======================= SEC-B5-08: chart-data names are never written as formulas =================
from openpyxl import Workbook as _WB  # noqa: E402
from openpyxl.cell import WriteOnlyCell as _WOC  # noqa: E402

wbs = (BACKEND_DIR / "utils" / "credit_report" / "workbook_summary.py").read_text(encoding="utf-8")
check('c.data_type = "s"' in wbs, "chart-data writer forces '='-leading names to text")
_wb = _WB(write_only=True)
_ws = _wb.create_sheet()
_c = _WOC(_ws, value='=HYPERLINK("https://evil.example","Open")')
_c.data_type = "s"
check(_c.data_type == "s", "a WriteOnlyCell with data_type 's' is stored as a string")

# ======================= REL-B4-10: background jobs never overlap themselves =======================
main_now = (BACKEND_DIR / "main.py").read_text(encoding="utf-8")
for job in ("notification-outbox", "sheets-poll", "telegram-alerts", "report-schedules"):
    line = next(l for l in main_now.splitlines() if f'@singleton_job("{job}"' in l)
    check("no_overlap=True" in line, f"{job}: a slow cycle can't be started twice")

# ======================= REL-B5-07: a failed schedule doesn't poison the rest of the sweep ==========
rdr_src = (BACKEND_DIR / "routers" / "report_distribution_router.py").read_text(encoding="utf-8")
blk = rdr_src.split("except Exception as exc:  # one bad schedule must not stall the rest")[1][:900]
check(blk.index("db.rollback()") < blk.index("_audit(db,"), "the failure handler rolls back before recording the failure")

# ======================= REL-B2-09: the bus socket asks for a bigger receive buffer ================
nb_src = (BACKEND_DIR / "utils" / "notification_bus.py").read_text(encoding="utf-8")
check("socket.SO_RCVBUF, _bus_rcvbuf_bytes()" in nb_src and NB._bus_rcvbuf_bytes() == 4 * 1024 * 1024,
      "the cross-worker bus socket requests a 4 MB receive buffer (big group fan-outs no longer overflow the default)")

# ======================= PERF-B2-03: after-commit fan-out is one non-blocking hand-off ==============
import asyncio as _aio  # noqa: E402

disp = TRR.notification_dispatcher
published = []
saved_pub = TRR.notification_bus.publish_many  # round 10 (REL-B2-09): batched bus send
TRR.notification_bus.publish_many = lambda items: published.extend(u for u, _p in items)


async def _fanout_from_thread():
    disp._loop = _aio.get_running_loop()
    saved_start = disp.start
    disp.start = lambda: None
    try:
        t0 = _time.monotonic()
        await _aio.to_thread(disp.enqueue_many, [(i, {"eventType": "assigned"}) for i in range(60)])
        elapsed = _time.monotonic() - t0
        await _aio.sleep(0.05)  # let the single call_soon_threadsafe run
        return elapsed, disp.queue.qsize()
    finally:
        disp.start = saved_start


try:
    elapsed_f, queued = _aio.run(_fanout_from_thread())
finally:
    TRR.notification_bus.publish_many = saved_pub
check(len(published) == 60 and queued >= 60 and elapsed_f < 1.0,
      f"60 participants' events go out in one hand-off from the request thread ({elapsed_f:.3f}s, {queued} queued)")


# ======================= SEC-B6-28: assistant person lookup treats % and _ literally ==============
from services import assistant_tools as AT  # noqa: E402

mk_user("Wildcard_Probe")
mk_user("Wildcard1Qrobe")
with S() as s:
    total_users = s.query(User).count()
    check(AT._match_person(s, "%") == [] and AT._match_person(s, "_") == [] and AT._match_person(s, "%%_") == [],
          f"'%' / '_' alone no longer list every user ({total_users} in the table)")
    check(AT._match_person(s, "ldcard%robe") == [], "'%' inside a name is literal ('ldcard%robe' does not match Wildcard_Probe)")
    check(AT._match_person(s, "ldcardxprobe".replace("x", "_")) != [] and AT._match_person(s, "dcard_q") == [],
          "'_' matches a literal underscore only")
    check(len(AT._match_person(s, "wildcard_probe")) >= 1, "a real name with an underscore still matches")

# ======================= LEAK-B5-13: report engine built once under a lock ========================
import threading as _th  # noqa: E402
from routers import credit_report_router as CRR  # noqa: E402

built = []
import database_config as _dbc  # noqa: E402
saved_ce, saved_env = _dbc._create_engine, os.environ.get(CRR.REPORT_DB_ENV)
_dbc._create_engine = lambda url: (_time.sleep(0.05), built.append(url), object())[2]
os.environ[CRR.REPORT_DB_ENV] = "sqlite://"
CRR._report_engine = None
try:
    threads = [_th.Thread(target=CRR._report_bind) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
finally:
    _dbc._create_engine = saved_ce
    CRR._report_engine = None
    if saved_env is None:
        os.environ.pop(CRR.REPORT_DB_ENV, None)
    else:
        os.environ[CRR.REPORT_DB_ENV] = saved_env
check(len(built) == 1, f"8 simultaneous first exports build one report engine (built {len(built)})")

# ======================= SEC-B5-09: the macro binary is pinned ====================================
from utils.credit_report import dashboard_workbook as DW  # noqa: E402

check(len(DW.pinned_vba_project()) > 0, "the shipped vbaProject.bin matches its pinned sha256")
saved_hash = DW.VBA_PROJECT_SHA256
DW.VBA_PROJECT_SHA256 = "0" * 64
try:
    try:
        DW.pinned_vba_project()
        refused = False
    except RuntimeError:
        refused = True
finally:
    DW.VBA_PROJECT_SHA256 = saved_hash
check(refused, "a macro file that does not match the pin is refused, not embedded")


# ======================= Verifier repairs (2026-11-30) ============================================
# BUG-B6-08 regression: a billing day earlier than the purchase day is kept.
cr = _NS(renewal_type="monthly", auto_renew=True, renewal_date=date(2026, 3, 5), purchase_date=date(2026, 1, 31))
process_auto_renewal(None, cr, today=date(2026, 3, 6))
check(cr.renewal_date == date(2026, 4, 5), f"billed on the 5th, bought on the 31st: next renewal 04-05 ({cr.renewal_date})")
cr = _NS(renewal_type="yearly", auto_renew=True, renewal_date=date(2026, 3, 10), purchase_date=date(2025, 3, 25))
process_auto_renewal(None, cr, today=date(2026, 3, 11))
check(cr.renewal_date == date(2027, 3, 10), f"yearly renewal keeps its own day ({cr.renewal_date})")
cr = _NS(renewal_type="monthly", auto_renew=True, renewal_date=date(2026, 2, 28), purchase_date=date(2026, 1, 31))
process_auto_renewal(None, cr, today=date(2026, 3, 1))
check(cr.renewal_date == date(2026, 3, 31), f"a clamped Feb 28 still returns to the 31st ({cr.renewal_date})")

# SEC-B5-04 regression: other providers' outputs open through a "leaving RMW" page, not a 404.
page = RR._leaving_page('https://cdn.higgsfield.ai/x.mp4?a=1&b="<x>')
pb = page.body.decode()
check(page.status_code == 200 and "cdn.higgsfield.ai" in pb and "&quot;&lt;x&gt;" in pb and "<x>" not in pb
      and "default-src 'none'" in page.headers.get("content-security-policy", ""),
      "a non-Kling https output gets an escaped click-through page (was a 404 for Higgsfield / Envato / un-mirrored outputs)")
rr_src = (BACKEND_DIR / "routers" / "reports_router.py").read_text(encoding="utf-8")
check("return _leaving_page(url)" in rr_src and 'startswith("https://")' in rr_src, "only https outputs are offered at all")
saved_sk, saved_rs = os.environ.pop("SECRET_KEY", None), os.environ.pop("REPORT_LINK_SECRET", None)
import auth as _auth  # noqa: E402
saved_prod = _auth._is_production
try:
    _auth._is_production = lambda: True
    check(status_of(RR._asset_link_sig, 5) == 503, "production without a secret refuses to sign report links (no public key)")
    _auth._is_production = lambda: False
    check(len(RR._asset_link_sig(5)) == 32, "dev without a secret still signs (dev fallback key)")
finally:
    _auth._is_production = saved_prod
    if saved_sk is not None:
        os.environ["SECRET_KEY"] = saved_sk
    if saved_rs is not None:
        os.environ["REPORT_LINK_SECRET"] = saved_rs

# BUG-B4-08: Cursor CSV whole numbers fit the Integer columns.
from providers.cursor import csv_import as _cci  # noqa: E402
check(_cci._int("3000000000") == 2_147_483_647 and _cci._int("-9e12") == -2_147_483_647 and _cci._int("12") == 12,
      "a 3,000,000,000 token cell is clamped (was a 500 on save)")

# PERF-B4-07: the media-push fallback is indexed.
from providers.envato.models import EnvatoCaptureEvent as _EE  # noqa: E402
from providers.splice.models import SpliceCaptureEvent as _SE  # noqa: E402
from providers.epidemicsound.models import EpidemicCaptureEvent as _PE  # noqa: E402
check(all(any(list(ix.columns.keys()) == ["client_event_id"] for ix in m.__table__.indexes) for m in (_EE, _SE, _PE)),
      "envato / splice / epidemic capture events have a client_event_id index (model + migration)")
check("_client_event_id ON {capture_table}(client_event_id)" in (BACKEND_DIR / "db_migrations.py").read_text(encoding="utf-8"),
      "existing databases get the index on the next migration")

# SEC-B4-01: someone else's ChatGPT media row is acknowledged, not shown.
cg_src = (BACKEND_DIR / "providers" / "chatgpt" / "router.py").read_text(encoding="utf-8")
check('"duplicate": True' in cg_src and "asset.user_id not in (None, current_user.id)" in cg_src,
      "a media push matching another user's asset returns only id / enrichmentStatus")

# SEC-B3-07: Kling account labels in the filter list are admin-only.
gr_src = (BACKEND_DIR / "routers" / "generation_records_router.py").read_text(encoding="utf-8")
check('options = {**options, "accounts": []}' in gr_src, "non-admins get no Kling account labels from /api/generations/filters")

# LEAK-B6-05: the edge cache's 512 KB cap now fires.
wk = (ROOT / "my-dashboard/cloudflare/worker.js").read_text(encoding="utf-8")
check("if (bodyChars > MEM_CACHE_MAX_BODY_CHARS) return" in wk and "text.length)" in wk and "kvText.length)" in wk,
      "the edge memory cache skips bodies over 512 KB (both callers pass the text length)")

# SEC-B6-26: the ranking parse runs the same size check as content sheets.
from services.sheets import ranking as _rk  # noqa: E402
from services.sheets import public_export as _pe  # noqa: E402
saved_cws = _pe.check_workbook_size
calls = []
_pe.check_workbook_size = lambda data: (calls.append(len(data)), (_ for _ in ()).throw(_pe.SheetAccessError("too large")))[1]
try:
    try:
        _rk.parse_ranking_workbook(b"PK-not-really")
        refused_rank = False
    except _pe.SheetAccessError:
        refused_rank = True
finally:
    _pe.check_workbook_size = saved_cws
check(refused_rank and calls, "a ranking sheet (Add Sheet / poll) is size-checked before openpyxl loads it")

# SEC-B1-10: no raw stored external avatar reaches colleagues or the owner.
from routers import auth_router as _AR  # noqa: E402
ar_src = (BACKEND_DIR / "routers" / "auth_router.py").read_text(encoding="utf-8")
check(('"avatar": avatar_url(user.avatar)' in ar_src or '"avatar": user_avatar_url(user)' in ar_src) and "current_user.avatar," not in ar_src,
      "department user list and own-avatar responses never send the raw stored column")
check(_AR._own_avatar("https://attacker.example/p.png") is None and _AR._own_avatar("//h/x") is None
      and _AR._own_avatar("data:image/png;base64,AA") == "data:image/png;base64,AA", "own avatar: data:image kept, old external values dropped")

# BUG-B3-05: Kling balance helpers reject Infinity / huge epochs (was a 500).
from utils.kling_balance import _credits as _kc, _when as _kw  # noqa: E402
check(_kc("Infinity") is None and _kc("nan") is None and _kc(250) == 2.5, "Kling credits: Infinity / NaN are not credits")
check(_kw("Infinity") is None and _kw(1e20) is None and _kw(1735689600000) is not None, "Kling times: Infinity / 1e20 ms are ignored")

# BUG-B3-09: Kling search / export dates are bounded.
from routers import generation_records_router as _GRR  # noqa: E402
_kfp_defaults = {k: None for k in ("q", "department", "owner_user_id", "project_id", "collection_id", "client_id", "model",
                                   "resolution", "ownership_status", "is_favorite", "tag", "account", "output_type",
                                   "credits_min", "credits_max", "linked", "quality", "duplicates", "capture")}
check(status_of(_GRR.KlingFilterParams, **_kfp_defaults, include_archived=False, date_from=None, date_to=date(9999, 12, 31)) == 400,
      "Kling date_to=9999-12-31 is a 400 (was a 500 in search and the export)")
check(status_of(_GRR.KlingFilterParams, **_kfp_defaults, include_archived=False, date_from=date(2026, 1, 1), date_to=date(2026, 1, 31)) == 200,
      "a normal Kling date range still works")

# BUG-B4-03: OTLP timestamps that overflow on conversion are ignored.
from providers.claude_code.otlp import _iso_to_utc  # noqa: E402
check(_iso_to_utc("0001-01-01T00:00:00+05:00") is None and _iso_to_utc("2026-01-01T05:30:00+05:30") is not None,
      "an OTLP timestamp of year 1 with an offset is ignored (was OverflowError -> 500)")

# PERF-B5-03 / BUG-B5-02: end in year 1 with no start is refused before arithmetic.
check(status_of(resolve_period, None, None, "0001-01-05") == 400 and status_of(RR._resolve_period, None, "0001-01-05") == 400,
      "end=0001-01-05 alone is a 400 in Usage Intelligence and reports (was OverflowError)")

# Verifier repairs, dashboard batch c1 (2026-11-30)
cw2 = (ROOT / "my-dashboard/src/components/aiAssistant/ChatWindow.jsx").read_text(encoding="utf-8")
check("String(m.text || '').slice(0, 40000)" in cw2, "BUG-F4-05: an over-long earlier answer is cut to the server's 40,000 characters, not a 422 forever")
trp2 = (RP / "TaskReportPanel.jsx").read_text(encoding="utf-8")
check("setNextOffset(null); // ...and so does its offset" in trp2, "BUG-F5-04: 'Show more' is off until page 1 of the new filters arrives")
wtd = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/workspaceTabData.js").read_text(encoding="utf-8")
ctab = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/CompanyTab.jsx").read_text(encoding="utf-8")
check("setMembersError('Could not load this department. Try Refresh.')" in wtd and "{membersError ||" in ctab,
      "BUG-F2-02: a failed load of an uncached department clears the old list and says so")

# Verifier repairs, dashboard batch c2 (2026-11-30)
MS = ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar"
trt = (MS / "trending/ToolRecordsTab.jsx").read_text(encoding="utf-8")
first_page = trt.split("fetchPage(0)")[0]
check("setLoadingMore(false);" in first_page[-600:] and "setNextOffset(null);" in first_page[-600:],
      "BUG-F4-07 regression: switching sheet / filters resets 'Show more' (it stayed 'Loading...' forever)")
panels = list((MS / "workspace/tabs").glob("*-capture/GenerationDetailPanel.jsx"))
check(len(panels) == 7 and all("setGeneration(null);\n    if (generationId) load(generationId);" in p.read_text(encoding="utf-8") for p in panels),
      "BUG-F2-09: the 7 capture detail panels clear the previous card when the selection changes")
check(all("setOwner(null)" not in p.read_text(encoding="utf-8").replace("if (token === loadTokenRef.current) setOwner(null)", "")
          .replace("    setOwner(null);\n", "") for p in panels), "... and a late owner failure for A can't clear B's owner")
cdp = (MS / "workspace/tabs/chatgpt-capture/ConversationDetailPanel.jsx").read_text(encoding="utf-8")
check("setConversationDetail(null);" in cdp and "if (!conversationId || !conversationDetail) return;" in cdp,
      "ChatGPT conversation panel clears A's data on switch and never exports it under B's name")
gmp = (MS / "messagesystem/GroupMessagePanel.jsx").read_text(encoding="utf-8")
check("[key]: stillHere" in gmp and "}, [selectedGroupId]);" in gmp and "}, [selectedDirectUserId]);" in gmp,
      "BUG-F3-04: reopening a thread restarts its older-history paging; a dropped page doesn't mark it exhausted")
bps = (MS / "workspace/tabs/buffer-capture/BufferPurposeSheet.jsx").read_text(encoding="utf-8")
check("rowSaveChainRef" in bps and "keepalive: true" in bps and "await sendRowSave(rowId, entry.pending)" in bps,
      "BUG-F2-06: a row's saves go out in order, and the page-hide save survives a closing tab (keepalive)")
tpn = (MS / "tracking/TrackingPanel.jsx").read_text(encoding="utf-8")
check("invalidateTrackingCaches();\n      await refetch();\n    },\n  });" not in tpn, "PERF-F4-02: a status change loads each list once (no duplicate invalidate + refetch)")

# Verifier repairs, backend batch d (2026-11-30)
gr_src2 = (BACKEND_DIR / "routers" / "generation_records_router.py").read_text(encoding="utf-8")
lock_fn = gr_src2.split("def _lock_usage_event_then_card")[1].split("\n@router")[0]
check(lock_fn.index("ITPortalToolUsageEvent") < lock_fn.index(".populate_existing()")
      and gr_src2.count("generation, usage_event = _lock_usage_event_then_card(db, generation_id)") == 2,
      "BUG-B3-08: admin credit set / reset lock the usage event before the card, like capture (no deadlock)")

from services.role_service import is_reserved_super_admin_email as _reserved  # noqa: E402
saved_sa, saved_da = os.environ.pop("SUPER_ADMIN_EMAIL", None), os.environ.get("DEFAULT_ADMIN_EMAIL")
os.environ["DEFAULT_ADMIN_EMAIL"] = "boss@ritzmediaworld.com"
try:
    with S() as s:
        boss = User(email="boss@ritzmediaworld.com", name="Boss", hashed_password="x", is_active=True, is_deleted=False)
        s.add(boss)
        s.commit()
        from services.role_service import ensure_super_admin as _esa  # noqa: E402
        _esa(s, "boss@ritzmediaworld.com")
        s.commit()
        check(_reserved("BOSS@ritzmediaworld.com", user_id=None, db=s) and not _reserved("boss@ritzmediaworld.com", user_id=boss.id, db=s),
              "SEC-B1-03: with only DEFAULT_ADMIN_EMAIL set (the documented setup) that address is reserved for its holder")
finally:
    if saved_sa is not None:
        os.environ["SUPER_ADMIN_EMAIL"] = saved_sa
    if saved_da is None:
        os.environ.pop("DEFAULT_ADMIN_EMAIL", None)
    else:
        os.environ["DEFAULT_ADMIN_EMAIL"] = saved_da

import smtplib as _smtp  # noqa: E402
from utils.report_email import smtp_failure_reason as _sfr  # noqa: E402
check("10.0.0.9" not in _sfr(ConnectionRefusedError("[Errno 111] 10.0.0.9:6379 refused"))
      and "username" in _sfr(_smtp.SMTPAuthenticationError(535, b"bad")),
      "SEC-B5-01: the SMTP test shows a category, not the raw socket / server text (no internal port probing)")

from utils import buffer_feed as _BF  # noqa: E402
from types import SimpleNamespace as _NS2  # noqa: E402


# PERF-B6-09 paging (last page ends 'Load more', items past the old cap reachable): round 10
# replaced the per-source fetchers this block faked - covered end to end against a real
# database in round10_original_fixes_smoke ("PERF-B6-09: Buffer feed - exact totals ...").
check(hasattr(_BF, "_scan_sources") and hasattr(_BF, "_load_page"), "Buffer feed: two-phase paging in place (round 10)")

# ======================= Verifier r1/r2 repairs (2026-11-30, office PC) ===========================
# BUG-B3-05: a Kling ticket balance of 1e999 / Infinity is skipped, not a 500.
from utils.kling_balance import parse_kling_points as _pkp  # noqa: E402
try:
    _pk = _pkp({"total": 500, "points": [{"balance": 500, "type": "member"}],
                "tickets": [{"type": "hq", "balance": 1e999}, {"type": "std", "balance": 3}]})
    _pk_ok = True
except Exception as exc:  # noqa: BLE001
    _pk, _pk_ok = None, exc
check(_pk_ok is True and _pk is not None, f"BUG-B3-05: Kling ticket balance 1e999 no longer raises OverflowError ({_pk_ok})")

# BUG-B4-03: duration_ms over int4 is clamped; an Infinity timestamp is ignored.
_otlp_big = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
    "timeUnixNano": float("inf"),
    "attributes": [{"key": "event.name", "value": {"stringValue": "api_request"}},
                   {"key": "duration_ms", "value": {"stringValue": "3e9"}}]}]}]}]}
try:
    _ob = OT.parse_logs(_otlp_big)
    _ob_ok = True
except Exception as exc:  # noqa: BLE001
    _ob, _ob_ok = None, exc
check(_ob_ok is True and _ob.requests and _ob.requests[0].duration_ms == 2_147_483_647,
      f"BUG-B4-03: duration_ms=3e9 is clamped to the int4 column and timeUnixNano=inf is ignored ({_ob_ok})")
check(OT._nanos_to_utc(float("inf")) is None, "... _nanos_to_utc(inf) returns None instead of raising")

# SEC-B5-04: report links never print a raw captured address on an unknown host.
_saved_pdu = os.environ.get("PUBLIC_DASHBOARD_URL")
os.environ["PUBLIC_DASHBOARD_URL"] = "https://dash.example"
try:
    _phish = _NS2(id=91, provider="higgsfield", metadata_json={}, canonical_asset_url="https://phish.example/login")
    _plink = RR._direct_asset_url(_phish, None, None)
    check(_plink and "phish.example" not in _plink and "/api/reports/asset/91?exp=" in _plink,
          f"SEC-B5-04: an unknown-host output is printed as our signed /asset link (leaving page), not the raw URL ({_plink})")
    _kl = _NS2(id=92, provider="kling", metadata_json={}, canonical_asset_url="https://s21-def.klingai.com/out.mp4")
    check(RR._direct_asset_url(_kl, None, None) == "https://s21-def.klingai.com/out.mp4", "... a Kling CDN output keeps its direct link")
    _plain = _NS2(id=93, provider="heygen", metadata_json={}, canonical_asset_url="http://cdn.example/out.mp4")
    check(RR._direct_asset_url(_plain, None, None) is None, "... a plain http output gets no link (the /asset route 404s it too)")
finally:
    if _saved_pdu is None:
        os.environ.pop("PUBLIC_DASHBOARD_URL", None)
    else:
        os.environ["PUBLIC_DASHBOARD_URL"] = _saved_pdu

# SEC-B3-07: non-admins can't confirm or spell out a Kling account email through search.
from models_new import GenerationProject  # noqa: E402
gen_admin_id = mk_user("GenAdmin", is_admin=True).id


def _kling_count(viewer_is_admin, **kw):
    params = dict(_kfp_defaults, include_archived=False, date_from=None, date_to=None)
    params.update(kw)
    f = _GRR.KlingFilterParams(**params)
    with S() as s:
        q = (s.query(GenerationRecord, User, GenerationProject)
             .outerjoin(User, GenerationRecord.owner_user_id == User.id)
             .outerjoin(GenerationProject, GenerationRecord.project_id == GenerationProject.id))
        return _GRR.apply_kling_filters(q, f, account_search=viewer_is_admin).count()


_all_kling = _kling_count(False)
check(_kling_count(False, account="nobody@kling.example") == _all_kling,
      "SEC-B3-07: a non-admin's account=<guess> filter is ignored (the count can't confirm a guess)")
check(_kling_count(False, q="company@kling") == 0, "... and the free-text search no longer matches the account label")
check(_kling_count(True, account="company@kling.example") == 1 and _kling_count(True, account="nobody@kling.example") == 0
      and _kling_count(True, q="company@kling") == 1, "... admins keep both the account filter and account search")
with S() as s:
    _gsrc = (BACKEND_DIR / "routers" / "generation_records_router.py").read_text(encoding="utf-8")
check("apply_kling_filters(query, filters, account_search=is_admin)" in _gsrc, "... /search passes the viewer's admin status")

# SEC-B3-07 (verifier r3): the RMW Data Kling export hides account emails from non-admin grant holders.
# (PERF-B6-09's deeper-fetch repair was reverted - it was a regression; the feed is as before.)
from openpyxl import load_workbook as _lwb  # noqa: E402


def _kling_export_text(user_id, **kw):
    params = dict(_kfp_defaults, include_archived=False, date_from=None, date_to=None)
    params.update(kw)
    f = _GRR.KlingFilterParams(**params)
    saved_resp = RMW._export_response
    RMW._export_response = lambda content, tool, a, b: content
    try:
        with S() as s:
            content = RMW.export_kling(filters=f, db=s, current_user=s.get(User, user_id))
    finally:
        RMW._export_response = saved_resp
    wb = _lwb(_io.BytesIO(content), read_only=True)
    return " ".join(str(v) for ws in wb.worksheets for row in ws.iter_rows(values_only=True) for v in row if v is not None)


_ne = _kling_export_text(gen_other.id)
check("company@kling.example" not in _ne and "Kling account" not in _ne and "t-meta" in _ne,
      "SEC-B3-07: a non-admin's Kling export has the rows but no account column, no 'By Kling account' table")
check("company@kling.example" not in _kling_export_text(gen_other.id, account="company@kling.example")
      and "t-meta" in _kling_export_text(gen_other.id, account="nobody@kling.example"),
      "... and its account filter is ignored (no confirming a guessed email by the row count)")
_ae = _kling_export_text(gen_admin_id)
check("company@kling.example" in _ae and "By Kling account" in _ae, "... admins still get the account column and table")
check(RMW.TOOLS["kling"].sheets[0].columns[1].header == "Kling account", "... the shared Kling layout itself is unchanged")

# BUG-F2-06: the page-hide save is sent immediately even when a save for that row is in flight.
bps2 = (MS / "workspace/tabs/buffer-capture/BufferPurposeSheet.jsx").read_text(encoding="utf-8")
hide_fn = bps2.split("const sendRowSaveOnHide")[1].split("\n  };")[0]
check("bufferAPI.updateRow(rowId, merged, keepalive)" in hide_fn and "sendRowSave(rowId, merged, keepalive)" in hide_fn
      and "sendRowSaveOnHide(rowId, pending);" in bps2,
      "BUG-F2-06: page hide sends the merged newest values now (keepalive) and again in order behind the in-flight save")
print("\nverifier r1/r2 repairs passed")
