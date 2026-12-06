"""Round 11 - fixes from the round 11 re-audit (audit/round11/AUDIT_REPORT_ROUND11.md).
Grows with each fix.  Run from backend/:  python tests/round11_fixes_smoke.py
"""

import asyncio
import base64
import io
import os
import sys
import time
from datetime import datetime, timedelta, timezone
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
import anyio  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import database_config as _dbc  # noqa: E402
from models_new import Base  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
import providers.higgsfield.models  # noqa: E402,F401  (registers the capture tables on Base)
Base.metadata.create_all(bind=engine)
S = sessionmaker(bind=engine, expire_on_commit=False)

# ======================= SEC-R11-B1-02: profile-photo pixel bomb =====================================
from PIL import Image  # noqa: E402

from utils import avatar_urls as AV  # noqa: E402
from routers import auth_router as AUR  # noqa: E402


def _data_url(img, fmt, **save):
    buf = io.BytesIO()
    img.save(buf, format=fmt, **save)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(buf.getvalue()).decode("ascii")


bomb = _data_url(Image.new("1", (13000, 13000)), "PNG", optimize=True)
check(len(bomb) < 100_000, f"a 13000x13000 1-bit PNG is tiny on the wire ({len(bomb)} bytes as a data URL)")
started = time.perf_counter()
try:
    AV.shrink_avatar(bomb)
    bomb_result = "accepted"
except AV.AvatarTooLarge:
    bomb_result = "refused"
check(bomb_result == "refused" and time.perf_counter() - started < 2,
      "SEC-R11-B1-02: a 169 M px profile photo is refused from the header, before any pixel is decoded")
try:
    AUR._shrunk_avatar_or_400(bomb)
    code = 200
except HTTPException as exc:
    code = exc.status_code
check(code == 400, "... the avatar routes answer 400 (the original is never stored and served)")
normal = _data_url(Image.new("RGB", (900, 600), (20, 120, 200)), "JPEG", quality=90)
shrunk = AV.shrink_avatar(normal)
with Image.open(io.BytesIO(base64.b64decode(shrunk.split(",", 1)[1]))) as out:
    check(shrunk.startswith("data:image/webp") and max(out.size) == AV.AVATAR_MAX_SIDE,
          f"... a normal 900x600 photo still shrinks to {out.size} WebP")
check(AV.shrink_avatar("https://example.com/pic.png") == "https://example.com/pic.png", "... links pass through as before")

# ======================= SEC-R11-B1-09: login path no longer deadlocks the thread pool ================
from utils import cache as _cache_utils  # noqa: E402
from utils import db_counters as _dbcnt  # noqa: E402

_src_auth = read("backend/routers/auth_router.py")
check("await run_in_threadpool(db_counters" not in _src_auth and _src_auth.count("_counter_call(db_counters") >= 3
      and "limiter=_COUNTER_LIMITER" in _src_auth,
      "SEC-R11-B1-09: the database rate-limit counters run on their own CapacityLimiter, never on the handlers' pool")

_saved_bump, _saved_redis = _dbcnt.bump, _cache_utils.redis_client


def _slow_bump(key, window_seconds):
    time.sleep(0.05)
    return 1


_dbcnt.bump, _cache_utils.redis_client = _slow_bump, None
try:
    async def _storm():
        # 48 "login handlers": each is a plain def on the default limiter (40 tokens) that hops
        # back to the loop and awaits the rate-limit helper - the exact shape of the deadlock.
        def handler():
            anyio.from_thread.run(_check)

        async def _check():
            await AUR._check_simple_rate_limit("auth:r11-storm", attempts_limit=10 ** 6, window_seconds=60,
                                               local_cache={}, message="slow down")

        with anyio.fail_after(30):
            async with anyio.create_task_group() as tg:
                for _ in range(48):
                    tg.start_soon(anyio.to_thread.run_sync, handler)
        return True

    storm_ok = anyio.run(_storm)
finally:
    _dbcnt.bump, _cache_utils.redis_client = _saved_bump, _saved_redis
check(storm_ok, "... 48 simultaneous logins without Redis all finish (this hung for good before)")

# ======================= BUG-R11-B4-03: NaN / Infinity credits ========================================
from providers.safe_values import clean_text, finite_float, finite_int  # noqa: E402
from providers.envato import normalization as _ENV  # noqa: E402
from providers.freepik import normalization as _FPN  # noqa: E402
from providers.heygen import normalization as _HGN  # noqa: E402
from providers.higgsfield import normalization as _HFN  # noqa: E402
from providers.epidemicsound import normalization as _EPN  # noqa: E402

check([finite_float(v) for v in ("nan", "Infinity", float("-inf"), 1e12, "x", None, "", "2.5", 3)] == [None] * 7 + [2.5, 3.0],
      "BUG-R11-B4-03: finite_float() refuses NaN / Infinity / absurd values and keeps real numbers")
check(all(mod._f(float("nan")) is None and mod._f("Infinity") is None and mod._f("12.5") == 12.5
          for mod in (_ENV, _FPN, _HGN, _HFN)),
      "... Envato / Freepik / HeyGen / Higgsfield credit parsers use it")
check(all(mod._i(float("inf")) is None and mod._i("7") == 7 for mod in (_ENV, _FPN, _HGN, _HFN, _EPN))
      and finite_int(float("nan")) is None,
      "... and the integer parsers no longer raise OverflowError on inf (was a 500 on capture)")

# ======================= BUG-R11-B4-08: NUL bytes in prompts ==========================================
from providers.claude_code import otlp as _OTLP  # noqa: E402

check(clean_text("a\x00b\x00") == "ab" and clean_text(None) is None and clean_text("plain") == "plain",
      "BUG-R11-B4-08: clean_text() drops NUL characters")
check(_OTLP._str("x\x00y", 10) == "xy" and _OTLP._str("\x00", 10) is None, "... Claude Code OTLP strings are cleaned")
_src_cur = read("backend/providers/cursor/router.py")
check("clean_text(item.text)" in _src_cur and "except DataError:" in _src_cur and "db.begin_nested()" in _src_cur,
      "... Cursor prompt batches strip NUL and, if the database still refuses a row, skip only that row (savepoints)")

# ======================= SEC-R11-B3-05 / SEC-R11-B6-02: body limits for ticket / secret JSON routes =====
from utils import capture_guard as G  # noqa: E402

MB = 1024 * 1024
check(G.other_body_limit("/api/it-tools/extension/usage-event") == 1 * MB
      and G.other_body_limit("/api/it-tools/extension/flow/balance") == 1 * MB
      and G.other_body_limit("/api/sheet-activity") == 2 * MB and G.other_body_limit("/api/sheet-activity/") == 2 * MB
      and G.other_body_limit("/api/sheets/ranking-results") == 8 * MB
      and G.other_body_limit("/api/auth/login") == 6 * MB
      and G.other_body_limit("/api/it-tools/tools") is None and G.other_body_limit("/api/providers/kling/capture/events") is None,
      "SEC-R11-B3-05 / B6-02: the extension's ticket routes, both Apps Script webhooks and /api/auth/* have body limits")


async def _guard_post(path, declared, body=b"{}"):
    reached = []

    async def app(scope, receive, send):
        reached.append(scope["path"])
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    status = []

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    chunks = [body]

    async def receive():
        return {"type": "http.request", "body": chunks.pop() if chunks else b"", "more_body": False}

    headers = [(b"content-length", str(declared).encode())] if declared is not None else []
    try:
        await G.CaptureRequestGuard(app)({"type": "http", "method": "POST", "path": path, "headers": headers}, receive, send)
    except HTTPException as exc:  # a streamed body over the limit: FastAPI's handler turns this into the 413 response
        return exc.status_code, bool(reached)
    return status[0], bool(reached)


check(asyncio.run(_guard_post("/api/it-tools/extension/usage-event", 100 * MB)) == (413, False),
      "... a 100 MB usage-event body is refused from Content-Length, before the route (and pydantic) see it")
check(asyncio.run(_guard_post("/api/sheet-activity", None, b"x" * (3 * MB)))[0] == 413,
      "... a chunked 3 MB sheet-activity body is cut off while streaming")
check(asyncio.run(_guard_post("/api/it-tools/extension/usage-event", 2048)) == (200, True),
      "... a normal 2 KB usage event passes")
from routers import it_tools_router as ITR  # noqa: E402

try:
    ITR.ExtensionUsageEventPayload(tool_slug="kling", prompt_text="p" * 50_001)
    too_long = False
except Exception:  # noqa: BLE001 - pydantic ValidationError
    too_long = True
check(too_long, "... usage-event prompt_text has a maximum length")

# ======================= PERF-R11-B4-04: Higgsfield sibling ledger rows ================================
from providers.higgsfield.models import HiggsfieldCaptureEvent  # noqa: E402

_ledger = {"tx_id": "t1", "total_credits": -200, "action": "charge", "display_name": "Nano Banana Pro", "created_at": "2026-11-30T10:00:00Z"}
with S() as s:
    rows = [
        HiggsfieldCaptureEvent(event_date=datetime.utcnow().date(), tool_id=1, user_id=1, provider="higgsfield", event_type="credit_ledger_row", client_event_id="a",
                               payload_json=_ledger),
        HiggsfieldCaptureEvent(event_date=datetime.utcnow().date(), tool_id=1, user_id=1, provider="higgsfield", event_type="credit_ledger_row", client_event_id="b",
                               payload_json={**_ledger, "tx_id": "t2"}),
        HiggsfieldCaptureEvent(event_date=datetime.utcnow().date(), tool_id=1, user_id=1, provider="higgsfield", event_type="credit_ledger_row", client_event_id="c",
                               payload_json={**_ledger, "tx_id": "t3", "display_name": "Other feature"}),
        HiggsfieldCaptureEvent(event_date=datetime.utcnow().date(), tool_id=1, user_id=1, provider="higgsfield", event_type="network_generation", client_event_id="d",
                               payload_json={"id": "gen-1", "display_name": "Nano Banana Pro", "status": "completed"}),
        HiggsfieldCaptureEvent(event_date=datetime.utcnow().date(), tool_id=2, user_id=1, provider="higgsfield", event_type="credit_ledger_row", client_event_id="e",
                               payload_json={**_ledger, "tx_id": "t9"}),
    ]
    s.add_all(rows)
    s.commit()
    siblings = _HFN._find_sibling_credit_ledger_events(s, rows[0], "Nano Banana Pro")
    old_only = _HFN._find_sibling_credit_ledger_events(s, rows[0], "Nano Banana Pro",
                                                       captured_after=datetime.utcnow() + timedelta(hours=1))
check(sorted(p["tx_id"] for p in siblings) == ["t1", "t2"] and old_only == [],
      "PERF-R11-B4-04: sibling ledger rows are selected in SQL by display_name (+ capture time), not every event of the tool")
_src_hf = read("backend/providers/higgsfield/normalization.py")
check('payload_json["display_name"].as_string()' in _src_hf and "db.query(HiggsfieldCaptureEvent.payload_json)" in _src_hf
      and _src_hf.count("sibling_cache") >= 6,
      "... only payload_json is read, once per ledger event (shared by the tight and the wide pass)")

# ======================= PERF-R11-B3-04: AI Library history export ======================================
_src_ai = read("backend/routers/ai_library_router.py")
_export_fn = _src_ai.split("def export_ai_library_uploads")[1].split("\n@router")[0]
check("stream_workbook()" in _export_fn and "with _export_slot():" in _export_fn and "copy_sheet_into(summary" in _export_fn
      and "AiLibraryUpload.id.in_(ids[start:start + 1000])" in _export_fn and "discard(wb)" in _export_fn
      and "ws.append(headers)" not in _export_fn,
      "PERF-R11-B3-04: the AI Library export streams its 50,000 rows, takes an export slot and looks up kinds for the exported ids only")

# ======================= Frontend crash / loop fixes (source checks) ===================================
_FE = "my-dashboard/src/components/leftsidebar/compofleftsidebar/"
_uh = read(_FE + "workspace/usageHelpers.js")
check(".map(asSettingLabel).filter(Boolean)" in _uh and "typeof value === 'string' || typeof value === 'number'" in _uh,
      "BUG-R11-F2-03: usage-event settings render only text / numbers (an object no longer crashes the Credits view)")
_tp = read(_FE + "tracking/TrackingPanel.jsx")
check("task.status.replace(" not in _tp and "title={formatTaskStatus(task.status).toUpperCase()}" in _tp,
      "BUG-R11-F4-05: the Tracking panel tolerates a task with no status")
_kg = read(_FE + "trending/kling/KlingGenerationGrid.jsx")
_kt = read(_FE + "trending/kling/KlingTab.jsx")
check("if (!hasMore || loadingMore || loadMoreError) return;" in _kg and "onClick={onRetryLoadMore}" in _kg
      and "setLoadMoreError(true)" in _kt and "|| loadMoreError) return;" in _kt and "loadMoreError={loadMoreError}" in _kt,
      "BUG-R11-F4-09: the Kling grid stops after a failed 'next page' and offers Retry")
_tr = read(_FE + "trending/TrendingsPanel.jsx")
check(_tr.count("|| loadMoreError) return;") == 2 and "setLoadMoreError(true)" in _tr
      and "setDirectoryFilesLoadMoreError(true)" in _tr and _tr.count("onRetryLoadMore") >= 4,
      "... so do the Databank references grid and the Directory file list")
check("[cacheKey]: { error: true, at: Date.now() }" in _tr and "loadFailed: Boolean(cached && !Array.isArray(cached) && cached.error)" in _tr
      and "retryDirectoryGroups(level.criterionKey, level.pathFilters)" in _tr
      and "nodes: Array.isArray(cached) ? cached : []" in _tr,
      "BUG-R11-F4-03: a failed Directory folder request is remembered (no refetch loop) and shows Retry")

# ======================= PERF-R11-A-02: Cursor extension history scan ==================================
_col = read("cursor-extension/lib/collector.js")
_ext = read("cursor-extension/extension.js")
check("lastUpdatedAt < sinceMs) continue;" in _col and "key IN (${chunk.map(() => '?').join(',')})" in _col
      and "LIKE 'bubbleId:%'" not in _col and "SQLJS_MAX_DB_BYTES" in _col and "worker_threads" in _col
      and "collectLocal(" in _ext and "readPrompts(" not in _ext and (ROOT / "cursor-extension/lib/collectorWorker.js").exists(),
      "PERF-R11-A-02: the Cursor extension reads only recent conversations, by key, on a worker thread; the sql.js fallback is capped "
      "(node test: cursor-extension/test/collector.test.js)")

# ======================= Round 11, part 2 - backend fixes one by one ===============================
# ----- Auth & Sessions -----
from starlette.requests import Request as _Req  # noqa: E402


def _req(ip="198.51.100.7"):
    return _Req({"type": "http", "method": "POST", "path": "/api/auth/login", "headers": [],
                 "client": (ip, 1234), "query_string": b""})


class _FakeRedis:
    """Enough of redis.asyncio for the counters: the two Lua scripts, with real TTL semantics."""

    def __init__(self):
        self.values, self.ttl = {}, {}

    async def eval(self, script, numkeys, key, window):
        if "INCR" in script:
            self.values[key] = int(self.values.get(key, 0)) + 1
            if self.ttl.get(key, -1) < 0:
                self.ttl[key] = int(window)
            return self.values[key]
        value = self.values.get(key)
        if value is not None and self.ttl.get(key, -1) == -1:
            self.ttl[key] = int(window)
        return value

    async def delete(self, *keys):
        for k in keys:
            self.values.pop(k, None)
            self.ttl.pop(k, None)


_fr = _FakeRedis()
_fr.values["auth:stuck"], _fr.ttl["auth:stuck"] = 7, -1          # a key whose EXPIRE was lost earlier
_saved_redis = _cache_utils.redis_client
_cache_utils.redis_client = _fr
try:
    _n1 = anyio.run(AUR._redis_incr, _fr, "auth:new", 60)
    _healed = anyio.run(AUR._read_counter, "auth:stuck", 900)
finally:
    _cache_utils.redis_client = _saved_redis
check(_n1 == 1 and _fr.ttl["auth:new"] == 60 and _healed == 7 and _fr.ttl["auth:stuck"] == 900,
      "REL-R11-A-01: Redis counters increment and get their TTL in one atomic script; a key stuck without TTL is repaired")
_src_auth = read("backend/routers/auth_router.py")
_counter_src = _src_auth.split("async def _check_simple_rate_limit(")[1].split("def _login_ip_failure_limits(")[0]
check("redis_client.incr(" not in _counter_src and "redis_client.expire(" not in _counter_src and "redis_client.get(" not in _counter_src,
      "... no separate INCR / EXPIRE / GET round trips are left")

# One DB session per login check and per failure record; a correct login clears the DB counters.
_opened = [0]


def _counting_session():
    _opened[0] += 1
    return S()


_saved_session, _saved_redis = _dbc.OperationalSessionLocal, _cache_utils.redis_client
_dbc.OperationalSessionLocal, _cache_utils.redis_client = _counting_session, None
try:
    _email, _ip = "r11-login@ritzmediaworld.com", "198.51.100.7"
    _opened[0] = 0
    _state = anyio.run(AUR._check_login_rate_limit, _email, _req(_ip))
    _check_sessions = _opened[0]
    _opened[0] = 0
    anyio.run(AUR._record_login_failure, _email, _req(_ip))
    _fail_sessions = _opened[0]
    with S() as _s:
        _rows = dict(_s.execute(__import__("sqlalchemy").text("SELECT key, count FROM rate_limit_counters")).all())
    _acct_key = AUR._login_email_rate_limit_key(_email)
    _attempt_key = AUR._login_rate_limit_key(_email, _req(_ip))
    _had = _rows.get(_acct_key) == 1 and _rows.get(_attempt_key) == 1
    anyio.run(AUR._clear_login_rate_limit, _email, _req(_ip))
    with S() as _s:
        _left = {k for (k,) in _s.execute(__import__("sqlalchemy").text("SELECT key FROM rate_limit_counters")).all()}
finally:
    _dbc.OperationalSessionLocal, _cache_utils.redis_client = _saved_session, _saved_redis
check(_check_sessions == 1 and _fail_sessions == 1 and not _state.ip_blocked and _state.slowdown == 0,
      f"PERF-R11-B1-07: a login check uses ONE DB session (was 3) and a failure record ONE (was 2): {_check_sessions}, {_fail_sessions}")
check(_had and _acct_key not in _left and _attempt_key not in _left,
      "SEC-R11-B1-04: a correct login clears this account's DB counters (failure slowdown and the 5/min attempts)")

_saved_timeout = AUR._COUNTER_TIMEOUT_SECONDS
AUR._COUNTER_TIMEOUT_SECONDS = 0.3
_t0 = time.perf_counter()
try:
    anyio.run(AUR._counter_call, time.sleep, 2)
    _timed_out = False
except TimeoutError:
    _timed_out = True
finally:
    AUR._COUNTER_TIMEOUT_SECONDS = _saved_timeout
check(_timed_out and time.perf_counter() - _t0 < 1.5,
      "... a counter call that can't get the database in time is abandoned quickly (the request falls back to memory)")

# Office NAT: a blocked network still lets a correct password in; trusted office IPs get a higher limit.
os.environ["LOGIN_TRUSTED_IPS"] = "203.0.113.0/24, 2001:db8::/32"
try:
    _trusted = AUR._login_ip_failure_limits(_req("203.0.113.40"))[0]
    _other = AUR._login_ip_failure_limits(_req("198.51.100.9"))[0]
finally:
    os.environ.pop("LOGIN_TRUSTED_IPS", None)
check(_trusted == 300 and _other == 30, f"ARCH-R11-02: LOGIN_TRUSTED_IPS (the office's public IPs) get a higher failed-login limit ({_trusted} vs {_other})")
_blocked = AUR.LoginRateState(slowdown=3, ip_blocked=True)
check(AUR._login_refusal(_blocked).status_code == 429 and AUR._login_refusal(AUR.LoginRateState()).status_code == 401,
      "... a blocked network gets 429 only for a wrong password (the correct-password path never raises it)")

_ws = read("backend/routers/tasks_router.py").split("async def ws_ticket(")[1].split("async def notifications_ws")[0]
check("await run_in_threadpool(\n        create_ws_ticket," in _ws and "ticket = create_ws_ticket(" not in _ws,
      "SEC-R11-B1-03: the socket ticket's Redis lookups run on a thread, not on the event loop")

# ----- Mail service (OTP / magic link) -----
import email.utils as _eu  # noqa: E402
from email.message import EmailMessage as _EM  # noqa: E402

from services import otp_mail_service as OMS  # noqa: E402


def _mail_bytes(uid, minutes_ago, *, sender="login@tool.example", to="team@ritzmediaworld.com", subject="Your sign-in link",
                link="https://tool.example/magic?token=abc", body_kb=60):
    m = _EM()
    m["From"], m["To"], m["Subject"] = sender, to, subject
    m["Date"] = _eu.format_datetime(datetime.now(OMS.timezone.utc) - timedelta(minutes=minutes_ago))
    m.set_content(f"Sign in: {link}\n" + "x" * (body_kb * 1024))
    return m.as_bytes()


class _FakeIMAP:
    """A Gmail inbox: UID SEARCH / FETCH (headers or body), counting full-body downloads and logins."""
    logins = 0
    instances = []

    def __init__(self, *a, **k):
        self.body_fetches, self.header_fetches = 0, 0
        _FakeIMAP.instances.append(self)

    def login(self, *a):
        _FakeIMAP.logins += 1

    def select(self, *a):
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [" ".join(str(u) for u in sorted(_INBOX)).encode()]
        uid, query = int(args[0]), args[1]
        raw = _INBOX[uid]
        date = email.message_from_bytes(raw)["Date"]
        meta = f'{uid} (INTERNALDATE "{_eu.format_datetime(_eu.parsedate_to_datetime(date)).replace(",", "")}")'.encode()
        if "HEADER.FIELDS" in query:
            self.header_fetches += 1
            head = raw.split(b"\n\n", 1)[0] + b"\n\n"
            return "OK", [(meta, head)]
        self.body_fetches += 1
        return "OK", [(meta, raw)]

    def logout(self):
        pass


import email  # noqa: E402

# 300 messages since yesterday from other senders (60 KB each), plus the newest one: the magic link.
_INBOX = {uid: _mail_bytes(uid, minutes_ago=600 - uid, sender="news@other.example", link="https://other.example/x")
          for uid in range(1, 301)}
_INBOX[301] = _mail_bytes(301, minutes_ago=1)
_saved_imap = OMS.imaplib.IMAP4_SSL
OMS.imaplib.IMAP4_SSL = _FakeIMAP
try:
    _FakeIMAP.instances.clear()
    _FakeIMAP.logins = 0
    _link = OMS.fetch_auth_link_from_gmail("box@x.in", "pw", None, "tool.example", None, None, 300,
                                           "team@ritzmediaworld.com", None, poll_timeout_seconds=0)
    _box = _FakeIMAP.instances[-1]
    # Nothing matching yet: one session polls twice, and never re-reads a message it already checked.
    _INBOX.pop(301)
    _FakeIMAP.instances.clear()
    _FakeIMAP.logins = 0
    _t0 = time.perf_counter()
    _none = OMS.fetch_auth_link_from_gmail("box@x.in", "pw", None, "tool.example", "login@tool.example", None, 300,
                                           None, None, poll_timeout_seconds=1, poll_interval_seconds=1)
    _poll_box = _FakeIMAP.instances[-1]
finally:
    OMS.imaplib.IMAP4_SSL = _saved_imap
check(_link == "https://tool.example/magic?token=abc" and _box.body_fetches == 1 and _box.header_fetches <= 2,
      f"SEC-R11-B1-05: the magic link is found by reading headers first - 1 body downloaded, not 300 "
      f"({_box.body_fetches} bodies, {_box.header_fetches} header reads)")
check(_none is None and _FakeIMAP.logins == 1 and _poll_box.body_fetches == 0 and _poll_box.header_fetches == 1,
      f"... one login for the whole wait, at most 25 header reads, stops at the first message older than the cutoff, "
      f"no body downloads ({_FakeIMAP.logins} logins, {_poll_box.header_fetches} header reads)")

# Per-mailbox session cap.
_saved_env = {k: os.environ.get(k) for k in ("IMAP_MAX_SESSIONS_PER_MAILBOX", "IMAP_MAILBOX_WAIT_SECONDS")}
os.environ["IMAP_MAX_SESSIONS_PER_MAILBOX"], os.environ["IMAP_MAILBOX_WAIT_SECONDS"] = "2", "1"
OMS._MAILBOX_SLOTS.clear()
try:
    _a, _b = OMS._MailboxSession("Shared@x.in").__enter__(), OMS._MailboxSession("shared@x.in").__enter__()
    try:
        OMS._MailboxSession("SHARED@x.in").__enter__()
        _third = "entered"
    except OMS.MailboxBusy:
        _third = "busy"
    _other = OMS._MailboxSession("other@x.in").__enter__()
    _other.__exit__(None, None, None)
    _a.__exit__(None, None, None)
    _again = OMS._MailboxSession("shared@x.in").__enter__()
    _again.__exit__(None, None, None)
    _b.__exit__(None, None, None)
finally:
    for k, v in _saved_env.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    OMS._MAILBOX_SLOTS.clear()
check(_third == "busy", "CHK-R11-A-01: at most IMAP_MAX_SESSIONS_PER_MAILBOX sessions per mailbox (the next one gets 'busy', not a Gmail lockout)")
check(OMS.is_too_many_connections(Exception("[ALERT] Too many simultaneous connections. (Failure)"))
      and not OMS.is_too_many_connections(Exception("[AUTHENTICATIONFAILED] Invalid credentials")),
      "... Gmail's own connection limit is told apart from a wrong app password")
_itr = read("backend/routers/it_tools_router.py")
check("asyncio.to_thread(\n            fetch_" not in _itr and "asyncio.to_thread(\n            latest_otp" not in _itr
      and _itr.count("await run_imap(") == 3 and _itr.count("raise _mailbox_busy() from exc") >= 4,
      "... all mailbox waits run on the dedicated IMAP pool (not the default executor) and 'busy' answers 503 + Retry-After")
_oms = read("backend/services/otp_mail_service.py")
check("checked_uids.add(_uid_int(msg_id))" in _oms and "_uint(uid) not in checked_uids" not in _oms
      and "_uid_int(uid) not in checked_uids" in _oms,
      "... the OTP wait downloads each email once (it re-fetched up to 75 full emails every 2 s)")

# ----- File Upload & Storage -----
from utils.http_headers import content_disposition as _cd  # noqa: E402

_h1 = _cd("Client’s brief.pdf")
_h2 = _cd("रिपोर्ट.pdf")
_h3 = _cd('evil"name\r\nSet-Cookie: x=1.csv')
_h4 = _cd("report.xlsx")
for _h in (_h1, _h2, _h3, _h4):
    _h.encode("latin-1")                       # would raise for the old f'filename="{name}"' headers
check(_h1 == "attachment; filename=\"Clients brief.pdf\"; filename*=UTF-8''Client%E2%80%99s%20brief.pdf",
      f"SEC-R11-B1-01: a curly-apostrophe name gets an ASCII fallback plus the real UTF-8 name ({_h1})")
check(_h2.startswith('attachment; filename="download.pdf"; filename*=UTF-8\'\'%E0%A4') and _h4 == 'attachment; filename="report.xlsx"',
      "... a Hindi name falls back to download.pdf for old clients; plain names are unchanged")
check("\r" not in _h3 and "\n" not in _h3 and _h3.count('"') == 2 and ";" not in _h3.split('filename="')[1],
      f"... quotes, semicolons and line breaks in a name can't break or extend the header ({_h3})")
import re as _re  # noqa: E402

_raw_headers = []
for _path in sorted(p for d in ("routers", "providers", "services", "utils") for p in (ROOT / "backend" / d).rglob("*.py")):
    if _path.name == "http_headers.py":
        continue
    _txt = _path.read_text(encoding="utf-8", errors="ignore")
    if _re.search(r"""filename="\{[^{}]+\}\"'""", _txt):
        _raw_headers.append(str(_path.relative_to(ROOT)))
check(not _raw_headers, f"BUG-R11-B6-09 / SEC-R11-B1-01: no download route builds filename=\"{{name}}\" by hand any more {_raw_headers}")

from routers import upload as _UP  # noqa: E402


class _Body:
    closed = False

    def iter_chunks(self, chunk_size):
        yield b"data"

    def close(self):
        _Body.closed = True


class _R2:
    def get_object(self, **_k):
        return {"Body": _Body(), "ContentType": "application/pdf", "ContentLength": 4}


_saved_up = (_UP._is_r2_configured, _UP._require_file_access, _UP._build_r2_client)
_UP._is_r2_configured, _UP._require_file_access, _UP._build_r2_client = (lambda: True), (lambda *a, **k: None), (lambda: _R2())
try:
    _resp = _UP.download_file(request=None, filename="Client’s brief.pdf", url=None,
                              path="task-attachments/x/brief.pdf", sig=None, _current_user=None)
finally:
    _UP._is_r2_configured, _UP._require_file_access, _UP._build_r2_client = _saved_up
check(_resp.status_code == 200 and "filename*=UTF-8''Client%E2%80%99s" in _resp.headers["content-disposition"],
      "... /api/files/download answers a non-Latin-1 file name (was a 500 that leaked the open R2 stream)")
_up_src = read("backend/routers/upload.py")
_dl = _up_src.split("def download_file(")[1].split("class FolderDownloadItem")[0]
check(_dl.index("content_disposition(download_name)") < _dl.index("client.get_object(") and "body.close()" in _dl,
      "... the header is built before the object is opened, and an opened body is always closed")

# SEC-R11-V1-01: a photo too big for Pillow itself (>179 M px) is refused, never stored as uploaded.
_huge = _data_url(Image.new("1", (20000, 20000)), "PNG", optimize=True)
try:
    AUR._shrunk_avatar_or_400(_huge)
    _huge_code = 200
except HTTPException as exc:
    _huge_code = exc.status_code
check(len(_huge) < 200_000 and _huge_code == 400,
      f"SEC-R11-V1-01: a {len(_huge) // 1024} KB 20000x20000 photo (Pillow's own DecompressionBombError) gets 400, not stored")

# BUG-R11-B1-06 / SEC-R11-B1-10: photos are found by users.avatar_key - no table rescans, no 404s.
from models_new import User as _User  # noqa: E402

_photo = "data:image/png;base64," + base64.b64encode(b"r11-photo").decode()
with S() as _s:
    _u = _User(email="r11-avatar@ritzmediaworld.com", name="Avatar", hashed_password="x", is_active=True,
               is_deleted=False, avatar=_photo)
    _s.add(_u)
    _s.commit()
    _key = AV._key_of(_photo)
    check(_u.avatar_key == _key, "... saving a photo stores its link key in users.avatar_key (model listener)")
    AV._photos.clear()
    AV._misses.clear()
    _found = AV.avatar_image(_s, _key)
    _queries = []
    def _record_query(*a):
        _queries.append(a[2])

    __import__("sqlalchemy").event.listen(engine, "before_cursor_execute", _record_query)
    _random = "0123456789abcdef0123456789abcdef"
    _first, _second = AV.avatar_image(_s, _random), AV.avatar_image(_s, _random)
    _cached = AV.avatar_image(_s, _key)
    __import__("sqlalchemy").event.remove(engine, "before_cursor_execute", _record_query)
    _u.avatar = None
    _s.commit()
    check(_u.avatar_key is None, "... removing the photo clears the key")
check(_found is not None and _found[0] == "image/png" and _found[1] == b"r11-photo",
      "BUG-R11-B1-06: a cold worker finds any photo by its key at once (was 404 for up to a minute after another worker made the link)")
_avatar_selects = [q for q in _queries if "avatar" in q.lower() and q.lstrip().upper().startswith("SELECT")]
check(_first is None and _second is None and len(_avatar_selects) == 1 and "avatar_key" in _avatar_selects[0]
      and "LIKE" not in _avatar_selects[0].upper(),
      f"SEC-R11-B1-10: a random key costs one indexed lookup (then remembered as missing) - never a scan of every photo ({len(_avatar_selects)} queries)")
with engine.begin() as _conn:
    _conn.execute(__import__("sqlalchemy").text(
        "INSERT INTO users (email, name, hashed_password, is_active, is_deleted, enforce_active_task_policy, avatar) "
        "VALUES ('r11-old@ritzmediaworld.com', 'Old', 'x', 1, 0, 0, :a)"), {"a": _photo})
    from db_migrations import ensure_user_avatar_keys as _backfill  # noqa: E402

    _filled = _backfill(_conn)
    _old_key = _conn.execute(__import__("sqlalchemy").text("SELECT avatar_key FROM users WHERE email = 'r11-old@ritzmediaworld.com'")).scalar()
    _again = _backfill(_conn)
check(_filled >= 1 and _old_key == _key and _again == 0, "... the migration fills the key for photos stored before, once")
check('_pg_add_column_if_missing(conn, "users", "avatar_key", "VARCHAR(32)")' in read("backend/db_migrations.py")
      and "ix_users_avatar_key" in read("backend/db_migrations.py"), "... and adds the indexed column on Postgres")

# SEC-R11-B1-08: one locked, cached storage client.
from utils import r2_storage as _R2S  # noqa: E402

_saved_env = {k: os.environ.get(k) for k in ("R2_ENDPOINT", "R2_ACCESS_KEY", "R2_SECRET_KEY")}
os.environ.update({"R2_ENDPOINT": "https://example.r2.cloudflarestorage.com", "R2_ACCESS_KEY": "k", "R2_SECRET_KEY": "s"})
try:
    _c1, _c2, _c3 = _R2S.build_client(), _R2S.build_client(), _R2S.shared_client()
finally:
    for _k, _v in _saved_env.items():
        os.environ.pop(_k, None) if _v is None else os.environ.__setitem__(_k, _v)
    _R2S._CLIENTS.clear()
check(_c1 is _c2 is _c3 and "return boto3.client(" not in read("backend/utils/r2_storage.py"),
      "SEC-R11-B1-08: every r2_storage helper uses one cached client built from its own Session under a lock")

# BUG-R11-B1-03 / CHK-R11-A-03 / PERF-R11-B1-04 (source checks; behaviour in file_access_smoke / round9 tests)
_thumb = _up_src.split("def thumbnail_file(")[1].split("def _release_thumb_flight(")[0]
check("in_flight.wait(timeout=_THUMB_WAIT_SECONDS)" in _thumb and "_THUMB_SLOTS.acquire(timeout=_THUMB_SLOT_WAIT_SECONDS)" in _thumb
      and _UP._THUMB_WAIT_SECONDS <= 2 and _UP._THUMB_SLOT_WAIT_SECONDS <= 1
      and "maxRetries = 5" in read("my-dashboard/src/utils/fileLinks.js"),
      "BUG-R11-B1-03: thumbnails wait at most ~2 s on a thread (was 60 s / 20 s), then 503; the dashboard retries 5 times")
_upl = _up_src.split("async def upload_files(")[1].split("def _store_uploaded_files(")[0]
check(_upl.index("db.close()") < _upl.index("await request.form()"),
      "CHK-R11-A-03: POST /api/upload gives its DB connection back before the body streams in")
_fa = read("backend/utils/file_access.py")
check("stage_query = stage_query.filter(TaskStage.task_id.in_(own_tasks))" in _fa
      and "comment_query = comment_query.filter(TaskComment.task_id.in_(own_tasks))" in _fa
      and "SET LOCAL statement_timeout" in _fa,
      "PERF-R11-B1-04: submission / comment scans only search the user's own tasks; full scans have a statement timeout")

# ----- Messaging & Notifications -----
from models_new import ChatMessageReadReceipt as _RR, DirectMessage as _DM  # noqa: E402
from models_new import GroupChat as _GC, GroupChatMember as _GCM, GroupChatMessage as _GCMsg  # noqa: E402
from routers import groups_router as _GRP  # noqa: E402
from routers import direct_messages_router as _DMR  # noqa: E402
from utils.receipts import insert_receipts_safely as _insert_receipts  # noqa: E402

with S() as _s:
    _a = _User(email="r11-ga@ritzmediaworld.com", name="Group Owner", hashed_password="x", is_active=True, is_deleted=False)
    _b = _User(email="r11-gb@ritzmediaworld.com", name="Co Admin", hashed_password="x", is_active=True, is_deleted=False)
    _c = _User(email="r11-gc@ritzmediaworld.com", name="New Member", hashed_password="x", is_active=True, is_deleted=False)
    _s.add_all([_a, _b, _c])
    _s.commit()
    _g = _GC(name="R11 group", created_by=_a.id)
    _s.add(_g)
    _s.commit()
    _t0 = datetime.utcnow() - timedelta(days=2)
    _s.add_all([_GCM(group_id=_g.id, user_id=_a.id, role="admin", joined_at=_t0, is_active=True),
                _GCM(group_id=_g.id, user_id=_b.id, role="admin", joined_at=_t0, is_active=True)])
    for _i in range(40):                                   # history before C joins
        _s.add(_GCMsg(group_id=_g.id, sender_id=_a.id, message=f"old {_i}", created_at=_t0 + timedelta(minutes=_i)))
    _joined = datetime.utcnow() - timedelta(hours=1)
    _s.add(_GCM(group_id=_g.id, user_id=_c.id, role="member", joined_at=_joined, is_active=True))
    for _i in range(3):
        _s.add(_GCMsg(group_id=_g.id, sender_id=_a.id, message=f"new {_i}", created_at=_joined + timedelta(minutes=5 + _i)))
    _s.commit()
    _A, _B, _C, _gid = _s.get(_User, _a.id), _s.get(_User, _b.id), _s.get(_User, _c.id), _g.id

    # SEC-R11-B2-07: removed admin re-added -> plain member
    _GRP.remove_group_member(_gid, _B.id, db=_s, current_user=_A)
    _GRP.add_group_members(_gid, _GRP.GroupMembersPayload(member_ids=[_B.id]), db=_s, current_user=_A)
    _brow = _s.query(_GCM).filter_by(group_id=_gid, user_id=_B.id).one()
    check(_brow.is_active and _brow.role == "member",
          "SEC-R11-B2-07: a removed group admin who is re-added comes back as a plain member (kept admin rights before)")

    # PERF-R11-B2-06: a new member's first open receipts only messages since joining
    _need = _GRP._group_messages_needing_receipt(_s, _gid, _C.id, mark_seen=True)
    check(len(_need) == 3, f"PERF-R11-B2-06: a new member's first open receipts the 3 messages since joining, not all 43 ({len(_need)})")
    _rows = [{"message_scope": "group", "message_id": r.id, "user_id": _C.id, "delivered_at": datetime.utcnow(), "seen_at": None}
             for r in _need]
    _insert_receipts(_s, _rows, scope="group", user_id=_C.id, now=datetime.utcnow(), mark_seen=False)   # "delivered"
    _seen = [{**r, "seen_at": datetime.utcnow()} for r in _rows]
    _insert_receipts(_s, _seen, scope="group", user_id=_C.id, now=datetime.utcnow(), mark_seen=True)     # the racing "read"
    _s.commit()
    _rc = _s.query(_RR).filter_by(message_scope="group", user_id=_C.id).all()
    check(len(_rc) == 3 and all(r.delivered_at and r.seen_at for r in _rc),
          "... the racing delivered / read calls merge into one receipt per message (one upsert, no per-row retry loop)")
    _unread = _GRP.get_group_unread_counts(db=_s, current_user=_C)["data"]["countsByGroupId"]
    check(_unread.get(str(_gid)) is None, f"... and the unread badge agrees: history from before joining isn't unread ({_unread})")

    # PERF-R11-B2-07: DM conversation list ranks ids only and returns each partner's latest message
    _now = datetime.utcnow()
    _s.add_all([_DM(sender_id=_A.id, recipient_id=_B.id, message="first to B", created_at=_now - timedelta(minutes=9)),
                _DM(sender_id=_B.id, recipient_id=_A.id, message="latest from B", created_at=_now - timedelta(minutes=3)),
                _DM(sender_id=_A.id, recipient_id=_C.id, message="latest to C", created_at=_now - timedelta(minutes=1)),
                _DM(sender_id=_C.id, recipient_id=_A.id, message="older from C", created_at=_now - timedelta(minutes=7))])
    _s.commit()
    _conv = _DMR.list_direct_conversations(db=_s, current_user=_A)["data"]
check([(c["user"]["name"], c["lastMessagePreview"], c["lastMessageSenderId"]) for c in _conv]
      == [("New Member", "latest to C", _A.id), ("Co Admin", "latest from B", _B.id)],
      f"PERF-R11-B2-07: the DM list still shows each partner's latest message, newest first ({_conv})")
_dm_src = read("backend/routers/direct_messages_router.py").split("def list_direct_conversations(")[1].split("@router.get")[0]
check("conversation_rows.c.message," not in _dm_src and "DirectMessage.message.label" not in _dm_src,
      "... ranking no longer carries every message text / attachments JSON")

# PERF-R11-B2-05 / PERF-R11-B2-04: no user photos in chat rows or whole-directory lists
import re as _re2  # noqa: E402

_grp_src, _dmr_src = read("backend/routers/groups_router.py"), read("backend/routers/direct_messages_router.py")
check(not _re2.search(r"db\.query\((GroupChatMessage|GroupChatMember), User\)(?!\.options\(defer\(User\.avatar\)\))", _grp_src)
      and not _re2.search(r"db\.query\(User\)(?!\.options\(defer\(User\.avatar\)\))", _dmr_src)
      and not _re2.search(r"db\.query\(DirectMessage, User\)(?!\.options\(defer\(User\.avatar\)\))", _dmr_src)
      and "users_query = db.query(User).options(defer(User.avatar))" in read("backend/routers/tasks_router.py"),
      "PERF-R11-B2-05 / B2-04: chat threads, group lists, the DM directory and forward targets never load users' photos")

# BUG-R11-B2-02
_lmg = _grp_src.split('@router.get("")')[1].split("def list_my_groups(")[0]
check("cache_response" not in _lmg, "BUG-R11-B2-02: the group list isn't served from a stale 30 s per-user cache any more")

# BUG-R11-B2-01: push tasks only for users with a subscription
from routers import tasks_router as _TR  # noqa: E402

_ps = _TR._PushSubscribers()
check(_ps.may_have(5), "BUG-R11-B2-01: before the subscriber list is loaded nobody is skipped")
_ps.user_ids, _ps.loaded_at = {5}, time.monotonic()
check(_ps.may_have(5) and not _ps.may_have(6), "... once loaded, users without an active subscription are skipped")
_ps.added(6)
check(_ps.may_have(6), "... a new subscription in this worker counts at once")


async def _push_fanout():
    _disp = _TR.NotificationDispatcher()
    saved = (_TR.web_push_enabled, _TR._push_subscribers, _TR.deliver_web_push_notifications)
    sent = []

    async def _fake_deliver(uid, payload):
        sent.append(uid)

    _TR.web_push_enabled = lambda: True
    _TR._push_subscribers = _TR._PushSubscribers()
    _TR._push_subscribers.user_ids, _TR._push_subscribers.loaded_at = {7, 8}, time.monotonic()
    _TR.deliver_web_push_notifications = _fake_deliver
    try:
        for uid in range(1, 301):                          # a 300-member group
            _disp._schedule_web_push(uid, {"eventType": "group_message"})
        scheduled = len(_disp._web_push_tasks)
        await asyncio.gather(*list(_disp._web_push_tasks))
        _TR.web_push_enabled = lambda: False
        _disp._schedule_web_push(7, {"eventType": "group_message"})
        off = len(_disp._web_push_tasks)
    finally:
        _TR.web_push_enabled, _TR._push_subscribers, _TR.deliver_web_push_notifications = saved
    return scheduled, sorted(sent), off


_scheduled, _sent, _off = asyncio.run(_push_fanout())
check(_scheduled == 2 and _sent == [7, 8] and _off == 0,
      f"... a 300-member group message starts 2 push tasks (the 2 subscribers), not 300; none when push is off ({_scheduled})")

# REL-R11-B2-05: company-wide notices are one batched hand-off
from services import feature_access_service as _FAS  # noqa: E402

_batches = []


class _FakeDispatcher:
    def enqueue_many(self, items):
        _batches.append(list(items))

    def enqueue(self, *a):
        raise AssertionError("per-user enqueue")


_saved_disp = _TR.notification_dispatcher
_TR.notification_dispatcher = _FakeDispatcher()
try:
    _FAS.notify_feature_access_changed((uid for uid in (1, 2, 3)), "ai_library", True)
finally:
    _TR.notification_dispatcher = _saved_disp
check(len(_batches) == 1 and [u for u, _p in _batches[0]] == [1, 2, 3],
      "REL-R11-B2-05: a section-access notice to many users is one batched hand-off (also from a generator)")
check("notification_dispatcher.enqueue_many([(uid, payload) for uid in user_ids])" in read("backend/routers/extension_release_router.py"),
      "... and so is the extension-release announcement to every active user")

# BUG-R11-B2-03s
from routers import buffer_router as _BR  # noqa: E402

for _bad in ("#abc", "zzzzzz", "#12345"):
    try:
        _BR.BufferSheetPurposeUpdate(color=_bad)
        _accepted = True
    except Exception:  # noqa: BLE001 - pydantic ValidationError
        _accepted = False
    check(not _accepted, f"BUG-R11-B2-03s: purpose colour {_bad!r} is refused")
check(_BR.BufferSheetPurposeUpdate(color="#22d3ee").color == "#22d3ee" and _BR._excel_fill_color("#abc") == "AABBCC"
      and _BR._excel_fill_color("zzzz") == "D9D9D9" and _BR._excel_fill_color("#22D3EE") == "22D3EE",
      "... a valid colour is kept, and an old bad stored colour falls back to grey in the export instead of a 500")

# ----- Reports & Credit Reports (part 1) -----
import threading as _thr  # noqa: E402

from openpyxl import Workbook as _WB  # noqa: E402
from openpyxl.cell import WriteOnlyCell as _WOC  # noqa: E402

import utils.xlsx_safe  # noqa: E402,F401
from utils import xlsx_stream as _XS  # noqa: E402

_wb = _WB()
_ws = _wb.active
_ws.append(["Pasted\x01title\x0bwith\x1fcontrols", 3])
_ws.cell(row=2, column=1, value="cell\x08value")
_wo = _WB(write_only=True)
_wos = _wo.create_sheet("s")
_woc = _XS.cell(_wos, "stream\x02ed")
_wos.append([_woc, _WOC(_wos, value="raw\x03cell")])
_buf = io.BytesIO()
_wo.save(_buf)
check(_ws["A1"].value == "Pastedtitlewithcontrols" and _ws["A2"].value == "cellvalue" and _woc.value == "streamed",
      "SEC-R11-B5-01 / B5-05: XML-illegal control characters are dropped by every workbook (normal and streamed) instead of a 500")
check("import utils.xlsx_safe" in read("backend/main.py"), "... the guard is installed at startup for every exporter")

from utils.credit_report import facts as _FACTS  # noqa: E402

check(_FACTS._MONEY.precision is None and _FACTS._MONEY.scale is None,
      "BUG-R11-B5-01: the Credit Report's rupee arithmetic uses unconstrained NUMERIC (one huge captured value no longer overflows NUMERIC(24,10))")

from routers import credit_report_router as _CRR  # noqa: E402


def _status(fn, *a, **k):
    try:
        fn(*a, **k)
        return 200
    except HTTPException as exc:
        return exc.status_code


check(_status(_CRR.credit_report_tool_purchases, start=None, end="0001-01-05", tool=None, account=None, db=None, _=None) == 400
      and _status(_CRR.credit_report_tool_purchases, start="2000-01-01", end="2099-12-31", tool=None, account=None, db=None, _=None) == 400,
      "SEC-R11-B5-06: /credit/purchases refuses year-0001 dates (was an OverflowError 500) and absurd periods")
check(_status(_CRR._parse_account_ids, ",".join(str(i) for i in range(1, 52))) == 400
      and _status(_CRR._parse_account_ids, "3000000000") == 400 and _CRR._parse_account_ids("5,7") == [5, 7],
      "... account filters take at most 50 ids that fit the INTEGER column")
_crr_src = read("backend/routers/credit_report_router.py")
check(_crr_src.count("with _export_slot():") >= 3,
      "PERF-R11-B5-07: Credit Report workbook / dashboard / PDF builds take the shared per-worker export slot")

from utils.credit_report import live_cache as _LC  # noqa: E402

_saved_lc = (_LC._build_slots, _LC._BUILD_WAIT_SECONDS)
_LC._build_slots, _LC._BUILD_WAIT_SECONDS = _thr.BoundedSemaphore(1), 0.2
_LC._finished.clear()
_LC._running.clear()
_gate = _thr.Event()
_results = {}


def _slow_build():
    _gate.wait(5)
    return {"built": "A"}


_t = _thr.Thread(target=lambda: _results.__setitem__("A", _LC.shared_build("A", _slow_build)))
_t.start()
time.sleep(0.1)
try:
    _LC.shared_build("B", lambda: {"built": "B"})
    _busy = False
except _LC.BuildBusy:
    _busy = True
_joiner = _thr.Thread(target=lambda: _results.__setitem__("A2", _LC.shared_build("A", lambda: {"built": "other"})))
_joiner.start()
time.sleep(0.05)
_gate.set()
_t.join(5)
_joiner.join(5)
_after = _LC.shared_build("C", lambda: {"built": "C"})
_LC._build_slots, _LC._BUILD_WAIT_SECONDS = _saved_lc
_LC._finished.clear()
check(_busy and _results.get("A") == {"built": "A"} and _results.get("A2") == {"built": "A"} and _after == {"built": "C"},
      "PERF-R11-B5-05: a different live-sheet build waits briefly for a free slot, then BuildBusy (503); "
      "a caller asking for the build already running joins it without a slot")
check("except BuildBusy:" in _crr_src and '"Retry-After": "5"' in _crr_src, "... the endpoint answers BuildBusy with 503 + Retry-After")

from utils.credit_report import output_media as _OM  # noqa: E402


class _DripResp:
    closed = False

    def iter_bytes(self, n):
        for _ in range(10):
            yield b"x" * (600 * 1024)

    def close(self):
        _DripResp.closed = True


class _Cli:
    closed = False

    def close(self):
        _Cli.closed = True


_released = []
os.environ["OUTPUT_DOWNLOAD_MAX_MB"] = "1"
try:
    _sent = sum(len(c) for c in _OM.iter_and_close(_DripResp(), _Cli(), release=lambda: _released.append(1)))
finally:
    os.environ.pop("OUTPUT_DOWNLOAD_MAX_MB", None)
check(_sent == 600 * 1024 and _DripResp.closed and _Cli.closed and _released == [1],
      "SEC-R11-B5-07: a proxied output download stops at the byte cap (and deadline), closes the source and frees its slot")
check("read=_env_number(\"OUTPUT_READ_TIMEOUT_SECONDS\", 20)" in read("backend/utils/credit_report/output_media.py")
      and "if not output_download_slot.acquire(timeout=1):" in _crr_src,
      "... a stalled read gives up after 20 s (was 120 s) and at most OUTPUT_DOWNLOAD_MAX_CONCURRENT downloads run per worker")

from routers import reports_router as _RPT  # noqa: E402

check(_status(_RPT.ai_workbook_xlsx, start="0001-01-01", end=None, ref=None, db=None, current_user=None) == 400
      and _status(_RPT.ai_workbook_xlsx, start=None, end=None, ref="9999-12-31", db=None, current_user=None) == 400,
      "BUG-R11-B5-06: the AI workbook refuses year 0001 / 9999 dates (was an OverflowError 500)")
check("or (datetime.utcnow() + timedelta(minutes=330)).date()" in read("backend/routers/reports_router.py"),
      "... and its default cycle ends on today in India, not the server's UTC date")

# BUG-R11-B5-08: task bottlenecks - counted in SQL, bounded by the period end
from models_new import Task as _Task, TaskStatusHistory as _TSH, TaskStatus as _TS  # noqa: E402

with S() as _s:
    _owner = _User(email="r11-bn@ritzmediaworld.com", name="Bottleneck", hashed_password="x", is_active=True, is_deleted=False)
    _s.add(_owner)
    _s.commit()
    _now = datetime.utcnow()
    for _age_days, _n in ((0.5, 3), (2, 2), (5, 1), (10, 4), (30, 5)):
        for _ in range(_n):
            _s.add(_Task(title="open", creator_id=_owner.id, status=_TS.IN_PROGRESS, to_department="R11Dept",
                         created_at=_now - timedelta(days=_age_days)))
    _s.add(_Task(title="other dept", creator_id=_owner.id, status=_TS.IN_PROGRESS, to_department="Elsewhere",
                 created_at=_now - timedelta(days=1)))
    _s.commit()
    _t1 = _s.query(_Task).filter_by(to_department="R11Dept").first()
    _t2 = _s.query(_Task).filter_by(to_department="Elsewhere").first()
    _day = _now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=20)
    _s.add_all([
        _TSH(task_id=_t1.id, status_to="pending", action="created", timestamp=_day),
        _TSH(task_id=_t1.id, status_to="in_progress", action="started", timestamp=_day + timedelta(hours=10)),
        _TSH(task_id=_t1.id, status_to="submitted", action="submitted", timestamp=_day + timedelta(days=15)),   # after the period
        _TSH(task_id=_t2.id, status_to="pending", action="created", timestamp=_day),
        _TSH(task_id=_t2.id, status_to="in_progress", action="started", timestamp=_day + timedelta(hours=1)),
    ])
    _s.commit()
    _end = (_day + timedelta(days=2)).date().isoformat()
    _bn = _RPT.tasks_bottlenecks(start=_day.date().isoformat(), end=_end, department="R11Dept", db=_s, current_user=None)
_buckets = {b["bucket"]: b["count"] for b in _bn["agingBacklog"]}
check(_bn["openTotal"] == 15 and _buckets == {"0-1d": 3, "1-3d": 2, "3-7d": 1, "7-14d": 4, "14d+": 5},
      f"BUG-R11-B5-08: the ageing backlog and open total are counted in SQL with no row cap ({_bn['openTotal']}, {_buckets})")
check(_bn["dwellByStatus"] == [{"status": "pending", "avgHours": 10.0, "transitions": 1}],
      f"... dwell times use only the period's history of this department's tasks ({_bn['dwellByStatus']})")

# ----- Reports: one Kling definition (ARCH-R11-01 / ARCH-R11-05 / BUG-R11-B5-02 / B5-03 / B5-04) -----
from datetime import date as _date  # noqa: E402

from models_new import ITPortalTool as _Tool, ITPortalToolUsageEvent as _UE  # noqa: E402
from utils import kling_metrics as _KM  # noqa: E402

with S() as _s:
    _kt = _Tool(name="Kling R11", slug="kling", website_url="https://klingai.com")
    _s.add(_kt)
    _s.commit()
    _ku = _User(email="r11-kling@ritzmediaworld.com", name="Kling User", hashed_password="x", is_active=True, is_deleted=False)
    _s.add(_ku)
    _s.commit()
    _cases = [  # (credits_burned, expected_credits, source) -> expected safe credits
        (50, None, "xhr_response", 50.0),
        (5000, None, "xhr_response", 0.0),            # absurd burn, no plausible expected
        (5000, 40, "xhr_response", 40.0),             # absurd burn, plausible expected
        (20, None, "dom_balance_fallback", 0.0),      # balance guess with no expected cost
        (20, 20, "dom_balance_fallback", 20.0),
        (400, None, "expected_credit_lock", 0.0),     # lock estimate above 300
        (100, None, "expected_credit_lock", 100.0),
        (None, 35, "generate_intent", 35.0),          # click with a plausible expected cost, no burn
        (None, 35, "xhr_response", 0.0),
        (-5, None, None, 0.0),
        (3000, None, None, 3000.0),
    ]
    _rows = []
    for _i, (_cb, _ex, _src, _want) in enumerate(_cases):
        _r = _UE(tool_id=_kt.id, user_id=_ku.id, event_type="network_generation", event_date=_date(2026, 11, 20),
                 credits_burned=_cb, expected_credits=_ex, source=_src, generation_id=f"case-{_i}")
        _s.add(_r)
        _rows.append((_r, _want))
    _s.commit()
    _sql = dict(_s.query(_UE.id, _KM.safe_credits_expr(_UE)).filter(_UE.tool_id == _kt.id).all())
    _mismatch = [(r.credits_burned, r.expected_credits, r.source, _sql[r.id], _KM.safe_credits_value(r.credits_burned, r.expected_credits, r.source), want)
                 for r, want in _rows
                 if not (float(_sql[r.id] or 0) == want == _KM.safe_credits_value(r.credits_burned, r.expected_credits, r.source))]
check(not _mismatch, f"ARCH-R11-05: one Kling credit rule - SQL and Python agree on every edge case {_mismatch}")

# BUG-R11-B5-04: a kept generate_click whose network copy the dedupe dropped still counts.
with S() as _s:
    _click = _UE(tool_id=_kt.id, user_id=_ku.id, event_type="generate_click", event_date=_date(2026, 11, 21),
                 credits_burned=30, source="generate_intent", generation_id="job-dup")
    _net = _UE(tool_id=_kt.id, user_id=_ku.id, event_type="network_generation", event_date=_date(2026, 11, 21),
               credits_burned=30, source="asset_history_discovered", generation_id="job-dup")
    _bare = _UE(tool_id=_kt.id, user_id=_ku.id, event_type="generate_click", event_date=_date(2026, 11, 21),
                credits_burned=0, source="generate_intent", generation_id=None)
    _s.add_all([_click, _net, _bare])
    _s.commit()

    def _gens(drop):
        return dict(_s.query(_UE.id, _KM.is_generation_expr(_UE, drop)).filter(_UE.id.in_([_click.id, _net.id, _bare.id])).all())

    _before, _after = _gens(()), _gens({_net.id})
check(not _before[_click.id] and _before[_net.id] and not _before[_bare.id],
      "BUG-R11-B5-04: with both copies kept, the network row is the job's generation (the click is not counted twice)")
check(_after[_click.id] and not _after[_bare.id],
      "... and when the dedupe drops the network copy, the kept click still counts as the job's generation (it counted 0)")

# ARCH-R11-01: the Kling report uses the same day and generation rule as everything else
_rr = read("backend/routers/reports_router.py")
_kq = _rr.split("def _kling_usage_query(")[1].split("def _kling_account_label_map(")[0]
check("ITPortalToolUsageEvent.event_date >= start_dt.date()" in _kq and "created_at >=" not in _kq,
      "ARCH-R11-01: the Kling report dates events by their IST event_date (was the ingest time)")
check(_rr.count("_kling_generation_expr(ITPortalToolUsageEvent") >= 3 and "== KLING_GENERATION_EVENT\n" not in _rr
      and "person = _kling_owner_expr(owners, ITPortalToolUsageEvent)" in _rr,
      "... its accounts / timing / funnel views count generations by the shared rule, and 'by person' credits the job starter")
_uis = read("backend/utils/usage_intelligence/service.py")
check("MAX_SANE_KLING_CREDITS = 3000" not in _uis and "MAX_SANE_KLING_CREDITS = 3000" not in read("backend/utils/ai_report/dataset.py")
      and "MAX_REASONABLE_KLING_CREDIT_BURN = 3000" not in read("backend/routers/it_tools_router.py")
      and "MAX_SANE_KLING_CREDITS = 3000" not in _rr
      and "safe_credits_expr" in read("backend/utils/credit_report/facts.py"),
      "ARCH-R11-05: the four copies of the 3000-credit limit are gone; every report imports utils/kling_metrics")

# BUG-R11-B5-02: client rows and the per-person log use the dedupe + owner like the facts query
_client_src = _uis.split("def _load_client_tool_usage(")[1].split("def _provider_rows(")[0]
_log_src = _uis.split("def _load_person_generation_log(")[1].split("def _provider(")[0]
check("k_drop, k_owners = _kling_dedup_rules(db, start, end)" in _client_src and "~ITPortalToolUsageEvent.id.in_(k_drop or {0})" in _client_src
      and "_kling_owner(k_owners) == user_id" in _log_src and "~ITPortalToolUsageEvent.id.in_(k_drop or {0})" in _log_src,
      "BUG-R11-B5-02: Usage Intelligence client rows and the per-person log drop duplicate jobs and credit the starter")

# BUG-R11-B5-03: per-day credits are the day's own
from collections import defaultdict as _dd  # noqa: E402
from utils.usage_intelligence import service as _UIS  # noqa: E402

_facts = _dd(_UIS._empty_tool)
_UIS._push_fact(_facts, 9, "Kling", "Video", "2026-11-20", 2, 2, 0, 60.0, "2026-11-20", 75.0)
_UIS._push_fact(_facts, 9, "Kling", "Video", "2026-11-21", 0, 0, 0, 40.0, "2026-11-21", 50.0)   # credits, no counted generation
_saved_daily = _UIS._daily_activity
_UIS._daily_activity = lambda *a, **k: []
try:
    _trend = _UIS._assemble_trends(None, {"start": _date(2026, 11, 20), "end": _date(2026, 11, 21)}, _facts)
finally:
    _UIS._daily_activity = _saved_daily
_by = {d["date"]: (d["generations"], d["credits"]) for d in _trend["daily"]}
_tl = {r["date"]: r["credits"] for r in _UIS._assemble_timeline(_facts, [{"userId": 9, "name": "K", "department": "D"}])}
check(_by == {"2026-11-20": (2, 60.0), "2026-11-21": (0, 40.0)} and _tl == {"2026-11-20": 60.0, "2026-11-21": 40.0},
      f"BUG-R11-B5-03: daily trend and timeline show each day's own credits (a day with credits but no generation kept them) {_by} {_tl}")

# ----- Provider capture: normalization retry + sweep (REL-R11-B4-05 / BUG-R11-B4-01) -----
import types as _types  # noqa: E402

from sqlalchemy.exc import OperationalError as _OpErr  # noqa: E402

from models_new import CaptureNormalizeRetry as _CNR  # noqa: E402
from providers.higgsfield.models import HiggsfieldCaptureEvent as _HCE  # noqa: E402
from providers import normalize_retry as _NR  # noqa: E402
from services import capture_retry_sweep as _SWEEP  # noqa: E402

_fake_mod = _types.ModuleType("providers.r11_fake_normalizer")
sys.modules["providers.r11_fake_normalizer"] = _fake_mod
_calls = {"n": 0, "mode": "transient-once"}


def _fake_normalize(db, event):
    _calls["n"] += 1
    if _calls["mode"] == "transient-once" and _calls["n"] == 1:
        raise _OpErr("UPDATE ...", {}, Exception("deadlock detected"))
    if _calls["mode"] == "always-fail":
        raise ValueError("bad payload shape")
    return "projected"


_fake_normalize.__module__ = "providers.r11_fake_normalizer"
_fake_mod.normalize = _fake_normalize
_fake_normalize.__qualname__ = "normalize"

_saved_session = _dbc.OperationalSessionLocal
_dbc.OperationalSessionLocal = S
try:
    with S() as _s:
        _ev = _s.query(_HCE).first()
        _res = _NR.normalize_with_race_retry(_s, _fake_normalize, _ev)
        _transient_ok = _res == "projected" and _calls["n"] == 2
        _calls.update(n=0, mode="always-fail")
        try:
            _NR.normalize_with_race_retry(_s, _fake_normalize, _ev)
            _raised = False
        except ValueError:
            _raised = True
        _ev_id = _ev.id
    with S() as _s:
        _rec = _s.query(_CNR).filter_by(event_id=_ev_id).one()
        _recorded = (_rec.normalizer == "providers.r11_fake_normalizer:normalize"
                     and _rec.event_model == "providers.higgsfield.models:HiggsfieldCaptureEvent" and _rec.attempts == 0)
        _rec.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
        _s.commit()
    _first = _SWEEP.run_sweep()                     # still failing -> attempts 1, backed off
    with S() as _s:
        _rec = _s.query(_CNR).filter_by(event_id=_ev_id).one()
        _backed_off = _rec.attempts == 1 and _rec.next_attempt_at > datetime.utcnow() + timedelta(minutes=9)
        _rec.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
        _s.commit()
    _calls.update(n=0, mode="ok")
    _second = _SWEEP.run_sweep()                    # now it works -> projected, record removed
    with S() as _s:
        _left = _s.query(_CNR).filter_by(event_id=_ev_id).count()
finally:
    _dbc.OperationalSessionLocal = _saved_session
check(_transient_ok, "REL-R11-B4-05: a transient DB error (deadlock / timeout) gets the same one retry as the insert race")
check(_raised and _recorded, "... an event that still fails is recorded (normalizer + event) for the retry sweep, and the error still surfaces")
check(_first["failed"] == 1 and _backed_off and _second["projected"] == 1 and _left == 0,
      f"... the sweep re-runs it with back-off and removes the record once it is projected ({_first}, {_second})")
try:
    _SWEEP._resolve("os:system")
    _refused = False
except ValueError:
    _refused = True
check(_refused, "... the sweep only ever loads the app's own provider normalizers / models")
_main = read("backend/main.py")
check("_periodic_capture_retry_sweep(" in _main and "capture_retry_task.cancel()" in _main,
      "... and runs in the background on one worker")
check("record = normalize_with_race_retry(db, normalize_capture_event, event)" in read("backend/providers/chatgpt/normalization.py"),
      "BUG-R11-B4-01: ChatGPT normalization gets the BUG-014 race retry (a new conversation's first prompt was lost)")

# ----- Provider capture: one owner guard for every provider (SEC-R11-B4-01 / BUG-R11-B4-02 / SEC-R11-B4-06) -----
from types import SimpleNamespace as _NS  # noqa: E402

from providers import owner_guard as _OG  # noqa: E402

_gen = _NS(ownership_status="resolved", owner_user_id=1, prompt="owner prompt", output_url="https://cdn.x.com/a/clip.mp4?sig=1",
           status="processing", metadata_json={"prompt": "owner prompt", "duration": 8}, credential_id=11,
           linked_task_id=5, linked_task_name="Owner task", linked_client_id=None, linked_client_name=None, tool_id=3)
_ev = _NS(user_id=2, tool_id=3, credential_id=22, linked_task_id=9, linked_task_name="Mate task",
          linked_client_id=7, linked_client_name="Mate client")
_other = _OG.is_other_owners_row(_gen, _ev, is_new=False)
_OG.guarded_merge(_gen, {"prompt": "teammate prompt", "output_url": "https://cdn.x.com/b/other.mp4?sig=2", "status": "completed",
                         "metadata_json": {"prompt": "", "duration": None, "resolution": "1080p"}},
                  is_new=False, other_owners_row=_other)
check(_other and _gen.prompt == "owner prompt" and _gen.status == "completed",
      "SEC-R11-B4-01: on someone else's generation a teammate's event refreshes state but never replaces the prompt")
check(_gen.output_url == "https://cdn.x.com/a/clip.mp4?sig=1"
      and _OG.may_write(_gen, "output_url", "https://cdn.x.com/a/clip.mp4?sig=9", other_owners_row=True, prompt_fields={"prompt"}, url_fields={"output_url"}),
      "SEC-R11-B4-06: an output link may only be refreshed to the SAME file (new signature), not another path on the same host")
check(_gen.metadata_json == {"prompt": "owner prompt", "duration": 8, "resolution": "1080p"},
      f"BUG-R11-B4-02: a teammate's metadata snapshot only adds keys - the owner's prompt / duration survive {_gen.metadata_json}")
_OG.apply_attribution(_gen, _ev, other_owners_row=_other)
check(_gen.credential_id == 11 and _gen.linked_task_id == 5 and _gen.linked_client_id == 7,
      "SEC-R11-B4-01: account and task stay the owner's; an empty client link may be filled")
_own = _NS(metadata_json={"prompt": "p", "duration": 8})
_OG.merge_metadata(_own, "metadata_json", {"status": "done"}, is_new=False, other_owners_row=False)
check(_own.metadata_json == {"prompt": "p", "duration": 8, "status": "done"},
      "BUG-R11-B4-02: on the owner's own row a thinner snapshot no longer wipes metadata keys (Freepik / HeyGen / Higgsfield)")
for _p in ("flow", "suno", "elevenlabs", "envato", "higgsfield"):
    _src = read(f"backend/providers/{_p}/normalization.py")
    check("guarded_merge(generation, fields" in _src and "apply_attribution(generation, event, other_owners_row=other_owners_row)" in _src
          and "generation.credential_id = event.credential_id" not in _src,
          f"SEC-R11-B4-01: {_p} uses the shared owner guard + sticky attribution")

# ----- Provider capture: one Content-Type sanitiser for every R2 write (SEC-R11-B4-02 / SEC-R11-B4-03) -----
from routers.upload import _safe_stored_content_type as _sct  # noqa: E402
from utils import r2_storage as _r2  # noqa: E402

_ct = {v: _sct(v) for v in ("video/mp4,text/html", "image/png;a=1,text/html", "Video/MP4", "image/png; x=1",
                             "text/html", "image/svg+xml", "audio/mpeg\r\nX-A: b", "application/x-unknown")}
check(_ct["video/mp4,text/html"] == _ct["image/png;a=1,text/html"] == "application/octet-stream"
      and _ct["Video/MP4"] == "video/mp4" and _ct["image/png; x=1"] == "image/png",
      f"SEC-R11-B4-02: a list of types is stored as a download; an inert type is stored as ONE clean token {_ct}")
check(_ct["text/html"] == _ct["image/svg+xml"] == _ct["audio/mpeg\r\nX-A: b"] == _ct["application/x-unknown"] == "application/octet-stream",
      "... active, unknown and header-injection values are stored as a plain download")


class _FakeR2:
    def __init__(self):
        self.calls = []

    def put_object(self, **kw):
        self.calls.append(kw["ContentType"])

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs=None):
        self.calls.append(ExtraArgs["ContentType"])


_fake_r2 = _FakeR2()
_r2.put_object("k", b"<script>", content_type="text/html", client=_fake_r2)
_r2.put_fileobj("k", io.BytesIO(b"x"), content_type="image/svg+xml", client=_fake_r2)
_r2.put_object("k", b"ID3", content_type="audio/mpeg", client=_fake_r2)
check(_fake_r2.calls == ["application/octet-stream", "application/octet-stream", "audio/mpeg"],
      f"SEC-R11-B4-03: r2_storage.put_object / put_fileobj sanitise every client type (Envato, Splice, Epidemic, ElevenLabs, Suno pushes) {_fake_r2.calls}")

# ----- Provider capture: download / search normalizers are idempotent (BUG-R11-B4-07) -----
from providers.freepik import normalization as _FPN  # noqa: E402
from providers.freepik.models import FreepikCaptureEvent as _FCE, FreepikDownload as _FD, FreepikSearchQuery as _FSQ  # noqa: E402
from providers.envato import normalization as _ENN  # noqa: E402
from providers.envato.models import EnvatoCaptureEvent as _ECE, EnvatoDownload as _ED  # noqa: E402
from providers.epidemicsound import normalization as _EPN  # noqa: E402
from providers.epidemicsound.models import EpidemicCaptureEvent as _PCE, EpidemicDownload as _PD  # noqa: E402
from providers.splice import normalization as _SPN  # noqa: E402
from providers.splice.models import SpliceCaptureEvent as _SCE, SpliceDownload as _SD  # noqa: E402

Base.metadata.create_all(bind=engine)   # the provider tables registered by the imports above


def _cap_event(model, provider, event_type, n, **extra):
    return model(created_at=datetime.utcnow(), tool_id=1, user_id=1, provider=provider, event_type=event_type,
                 client_event_id=f"{provider}:r11:{event_type}:{n}", payload_json={"assetTitle": "x", "searchTerm": "cats"},
                 capture_version=1, event_date=datetime.utcnow().date(), ownership_confidence="ticket", **extra)


_idem = {}
with S() as _s:
    for _label, _mod, _ev_model, _row_model, _prov, _etype in (
        ("freepik search", _FPN, _FCE, _FSQ, "freepik", _FPN.EVENT_TYPE_SEARCH_QUERY),
        ("freepik download", _FPN, _FCE, _FD, "freepik", _FPN.EVENT_TYPE_DOWNLOAD_CLICK),
        ("envato download", _ENN, _ECE, _ED, "envato", _ENN.EVENT_TYPE_DOWNLOAD_CLICK),
        ("epidemic download", _EPN, _PCE, _PD, "epidemicsound", "download_click"),
        ("splice download", _SPN, _SCE, _SD, "splice", "download_click"),
    ):
        _e = _cap_event(_ev_model, _prov, _etype, len(_idem))
        _s.add(_e)
        _s.flush()
        _first = _mod.normalize_capture_event(_s, _e)
        _again = _mod.normalize_capture_event(_s, _e)       # backfill_all / the retry sweep replays it
        _s.flush()
        _idem[_label] = (_first is not None and _again is not None and _first.id == _again.id,
                         _s.query(_row_model).filter(_row_model.source_capture_event_id == _e.id).count())
    _s.rollback()
check(all(same and count == 1 for same, count in _idem.values()),
      f"BUG-R11-B4-07: replaying a download / search event returns its row - no duplicates {_idem}")
check("CREATE INDEX IF NOT EXISTS ix_{_table}_source_capture_event_id" in read("backend/db_migrations.py")
      and all(_m.__table__.c.source_capture_event_id.index for _m in (_FSQ, _FD, _ED, _PD, _SD)),
      "... and the lookup is indexed (migration for existing databases, index=True for new ones)")

# ----- Provider capture: HeyGen / Freepik mirror retries fetch only what is missing (PERF-R11-B4-06) -----
import httpx as _httpx  # noqa: E402

from providers.heygen import asset_mirror as _HAM  # noqa: E402
from providers.freepik import asset_mirror as _FAM  # noqa: E402

_mirror_results = {}
for _name, _mod in (("heygen", _HAM), ("freepik", _FAM)):
    _uploads = []

    def _fake_one(http_client, r2_client, *, source_urls, key_prefix, _u=_uploads):
        if key_prefix.endswith("-thumb"):
            raise RuntimeError("HTTP 503") from _httpx.ReadTimeout("slow")
        _u.append(key_prefix)
        return key_prefix + ".mp4"

    _saved = (_mod._mirror_one_asset, _mod._asset_url_candidates, _mod._thumbnail_url_candidates, _mod.still_retryable)
    _mod._mirror_one_asset = _fake_one
    _mod._asset_url_candidates = lambda g: ["https://cdn.example.com/v.mp4"]
    _mod._thumbnail_url_candidates = lambda g: ["https://cdn.example.com/t.jpg"]
    try:
        _g = _NS(id=7, mirrored_asset_key=None, mirrored_thumbnail_key=None, asset_mirror_status="pending",
                 asset_mirror_attempted_at=None, asset_mirror_error=None, media_type="video", metadata_json={},
                 download_url="https://cdn.example.com/v.mp4", raw_url=None, preview_url=None, thumbnail_url=None,
                 file_type_id=4, tool="video")
        _mod.still_retryable = lambda g: True
        _outs = [_mod._mirror_generation(None, _g, http_client=None, r2_client=None) for _ in range(3)]
        _mod.still_retryable = lambda g: False        # the retry window is over
        _last = _mod._mirror_generation(None, _g, http_client=None, r2_client=None)
    finally:
        _mod._mirror_one_asset, _mod._asset_url_candidates, _mod._thumbnail_url_candidates, _mod.still_retryable = _saved
    _mirror_results[_name] = (_outs, _last, len(_uploads), _g.asset_mirror_status)
check(all(r[0] == ["retry"] * 3 and r[1] == "mirrored" and r[2] == 1 and r[3] == "mirrored" for r in _mirror_results.values()),
      f"PERF-R11-B4-06: after the video is stored, thumbnail retries never re-download it (1 upload, not 1 per sweep), "
      f"and a stored video with no thumbnail ends 'mirrored' {_mirror_results}")
for _name in ("heygen", "freepik"):
    _src = read(f"backend/providers/{_name}/asset_mirror.py")
    check('outcome = "superseded"\n                    _discard_objects(uploaded, r2_client)' in _src.replace("\r\n", "\n"),
          f"... {_name}: objects uploaded by an attempt that was superseded are deleted, not orphaned")

# ----- Provider capture: another user can't rewrite the owner's ChatGPT / Claude conversation (SEC-R11-B4-04) -----
from providers.chatgpt import normalization as _CGN  # noqa: E402
from providers.chatgpt.models import (ConversationCaptureEvent as _CCE, ConversationPrompt as _CP,  # noqa: E402
                                      ConversationRecord as _CR)

Base.metadata.create_all(bind=engine)
_conv_n = [0]


def _conv_event(user_id, event_type, message_id, payload):
    _conv_n[0] += 1
    return _CCE(created_at=datetime.utcnow(), tool_id=1, user_id=user_id, provider="chatgpt", event_type=event_type,
                client_event_id=f"r11-conv-{_conv_n[0]}", provider_conversation_id="conv-r11-owned",
                provider_message_id=message_id, payload_json=payload, capture_version=1,
                event_date=datetime.utcnow().date())


with S() as _s:
    _rec = _CR(provider="chatgpt", provider_conversation_id="conv-r11-owned", ingestion_source="captured",
               owner_user_id=101, ownership_status="resolved", ownership_source="capture_event_user")
    _s.add(_rec)
    _s.flush()
    for _e in (_conv_event(101, "prompt_captured", "m-1", {"text": "owner's prompt"}),
               _conv_event(202, "message_edited", "m-1", {"originalMessageId": "m-1", "newMessageId": "m-1", "newText": "forged"}),
               _conv_event(202, "prompt_captured", "m-1", {"text": "replaced by teammate"}),
               _conv_event(202, "prompt_captured", "m-2", {"text": "teammate continues the thread"}),
               _conv_event(101, "message_edited", "m-1", {"originalMessageId": "m-1", "newMessageId": "m-1", "newText": "owner edit"})):
        _s.add(_e)
        _s.flush()
        _CGN.normalize_capture_event(_s, _e)
        _s.flush()
        if _e.event_type == "prompt_captured" and _e.user_id == 202 and _e.provider_message_id == "m-1":
            _after_foreign = _s.query(_CP).filter_by(conversation_id=_rec.id, provider_message_id="m-1").one().prompt_text
    _p1 = _s.query(_CP).filter_by(conversation_id=_rec.id, provider_message_id="m-1").one()
    _p2 = _s.query(_CP).filter_by(conversation_id=_rec.id, provider_message_id="m-2").one()
    _conv_state = (_after_foreign, _p1.prompt_text, _p2.prompt_text, (_p2.prompt_metadata_json or {}).get("capturedByUserId"))
    _s.rollback()
check(_conv_state[0] == "owner's prompt",
      f"SEC-R11-B4-04: another user's edit / re-capture can't rewrite the owner's stored prompt {_conv_state}")
check(_conv_state[1] == "owner edit" and _conv_state[2] == "teammate continues the thread" and _conv_state[3] == 202,
      "... the owner's own edit still applies; a teammate's new turn is kept, tagged with its real author")
check("is_foreign_event(record, event)" in read("backend/providers/claude/normalization.py"),
      "... the same guard covers Claude conversations")

# ----- Provider capture: session-only capture needs the tool assignment (SEC-R11-B4-08) -----
from routers import it_tools_router as _ITR  # noqa: E402

_saved_actor = (_ITR.get_request_session_token, _ITR.resolve_session_user, _ITR._resolve_tool_credential)
_assigned_ids = {7}
_ITR.get_request_session_token = lambda cookie, header: "sess"
_ITR._resolve_tool_credential = lambda db, tool_id, user_id: object() if user_id in _assigned_ids else None
_actor_results = {}
try:
    for _label, _user in (("assigned", _NS(id=7, is_admin=False)), ("admin", _NS(id=8, is_admin=True)),
                          ("unassigned", _NS(id=9, is_admin=False))):
        _ITR.resolve_session_user = lambda token, db, raise_on_missing=False, _u=_user: _u
        _req = _NS(cookies={"session_id": "sess"}, headers={})
        try:
            _who = _ITR._resolve_usage_event_actor(request=_req, db=None, tool=_NS(id=3), usage_ticket="", extension_ticket="")
            _actor_results[_label] = _who.id
        except HTTPException as _exc:
            _actor_results[_label] = _exc.status_code
finally:
    _ITR.get_request_session_token, _ITR.resolve_session_user, _ITR._resolve_tool_credential = _saved_actor
check(_actor_results == {"assigned": 7, "admin": 8, "unassigned": 403},
      f"SEC-R11-B4-08: capture with only a session needs the tool assignment (or admin), like the launch tickets {_actor_results}")

# ----- IT Tools vault & extension sessions (round 11, part 2) -----
from pydantic import ValidationError as _VErr  # noqa: E402

from utils.credit_report import dedupe as _DD  # noqa: E402

_itr_src = read("backend/routers/it_tools_router.py")
_otp_model = next(v for k, v in vars(_ITR).items() if isinstance(v, type) and "otp_not_before_epoch_ms" in getattr(v, "model_fields", {}))
try:
    _otp_model.model_validate({"extension_ticket": "t", "otp_not_before_epoch_ms": 10 ** 17})
    _otp_bounded = False
except _VErr:
    _otp_bounded = True
check(_otp_bounded, "BUG-R11-B3-01: otp_not_before_epoch_ms is bounded (a huge value is a 422, not a datetime overflow 500)")
check("math.isfinite(occurred_at_ms) and _KLING_OCCURRED_AT_MIN_MS <= occurred_at_ms <= time.time() * 1000" in _itr_src,
      "BUG-R11-B3-05: Kling occurredAt is range-checked as a number before utcfromtimestamp ('Infinity' / 1e20 were a 500)")
_otp_body = _itr_src.split("launch_ticket = _decode_ticket(extension_ticket)")[1].split("def _record_otp_audit")[0]
check("_decode_ticket(" not in _otp_body and 'otp_exp = int(launch_ticket.get("exp")' in _otp_body,
      "BUG-R11-B3-07: the OTP endpoint decodes the launch ticket once, before the poll (an expiry during the poll lost the code)")
check("ITPortalToolCredential.updated_at: ITPortalToolCredential.updated_at" in _itr_src
      and "credential.login_hash = login_hash(stored)" not in _itr_src,
      "BUG-R11-B3-02: the lazy login-hash repair no longer bumps the credential's updated_at")
check('xact_lock(db, "tool-subscription", credential.id)' in read("backend/utils/tool_subscription.py"),
      "BUG-R11-B3-03: subscription reports of one account are serialised (no duplicate 'renewed' / 'price_changed' events)")

# SEC-R11-B3-03: legacy keys only inside their window; a ticket can't outlive its kind
_env_keep = {k: os.environ.get(k) for k in ("TOOL_CREDENTIAL_LAUNCH_SECRET", "SECRET_KEY", "TICKET_LEGACY_ACCEPT_UNTIL")}
import hashlib as _hl, hmac as _hm, json as _js  # noqa: E402,E401


def _sign_with(key: bytes, payload: dict) -> str:
    body = base64.urlsafe_b64encode(_js.dumps(payload, separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(_hm.new(key, body.encode(), _hl.sha256).digest()).decode().rstrip("=")
    return f"{body}.{sig}"


def _accepted(ticket):
    try:
        _ITR._decode_ticket(ticket)
        return True
    except HTTPException:
        return False


try:
    os.environ["TOOL_CREDENTIAL_LAUNCH_SECRET"] = "dedicated-r11"
    os.environ["SECRET_KEY"] = "session-key-r11"
    _now = int(time.time())
    _derived = _hm.new(b"session-key-r11", b"rmw-tool-launch-ticket-v2", _hl.sha256).digest()
    _legacy_ticket = _sign_with(_derived, {"kind": "extension_autofill", "toolId": 1, "userId": 2, "iat": _now, "exp": _now + 600})
    os.environ["TICKET_LEGACY_ACCEPT_UNTIL"] = str(_now + 3600)
    _in_window = _accepted(_legacy_ticket)
    os.environ["TICKET_LEGACY_ACCEPT_UNTIL"] = "0"
    _after_window = _accepted(_legacy_ticket)
    _current_ok = _accepted(_ITR._sign_ticket({"kind": "extension_autofill", "toolId": 1, "userId": 2, "iat": _now, "exp": _now + 600}))
    _far_future = _accepted(_ITR._sign_ticket({"kind": "extension_autofill", "toolId": 1, "userId": 2, "iat": _now, "exp": _now + 30 * 86400}))
finally:
    for _k, _v in _env_keep.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
check(_in_window and not _after_window and _current_ok,
      "SEC-R11-B3-03: a SECRET_KEY-derived ticket is accepted only inside the legacy window once a dedicated secret is set")
check(not _far_future, "... and a ticket whose exp is beyond its kind's issued lifetime (20 min autofill) is refused")

# BUG-R11-B3-06 / SEC-R11-B3-02 / PERF-R11-B3-08: the history-owner rule
with S() as _s:
    _kt2 = _Tool(name="Kling R11 owner", slug="kling-r11-owner", website_url="https://klingai.com")
    _s.add(_kt2)
    _s.flush()
    _people = []
    for _i in range(3):
        _u = _User(email=f"r11-ko{_i}@ritzmediaworld.com", name=f"KO {_i}", hashed_password="x", is_active=True, is_deleted=False)
        _s.add(_u)
        _s.flush()
        _people.append(_u.id)
    _v, _a, _test = _people
    _t0 = datetime.utcnow() - timedelta(days=2)

    def _ev(uid, source, n):
        _s.add(_UE(tool_id=_kt2.id, credential_id=4242, user_id=uid, event_type="network_generation", event_date=_t0.date(),
                   created_at=_t0, source=source, generation_id=f"ko-{uid}-{source}-{n}"))

    for _n in range(2):
        _ev(_v, "generate_intent", _n)             # V started 2 jobs on the account
    _ev(_test, "generate_intent", 0)               # a test / admin account clicked once
    _s.flush()
    _o1 = _DD.history_job_owner(_s, tool_id=_kt2.id, credential_id=4242, at=_t0, ignore_users={_test})
    _o_no_ignore = _DD.history_job_owner(_s, tool_id=_kt2.id, credential_id=4242, at=_t0, ignore_users=set())
    _ev(_v, "asset_history_discovered", 0)          # two history-only jobs already credited to V
    _ev(_v, "asset_history_discovered", 1)
    _s.flush()
    _o2 = _DD.history_job_owner(_s, tool_id=_kt2.id, credential_id=4242, at=_t0, ignore_users={_test})
    _s.rollback()
check(_o1 == (_v, "sole_starter") and _o_no_ignore == (None, "no_single_starter"),
      f"BUG-R11-B3-06: a test / admin account's click doesn't count as a starter (the Credit Report's rule) {_o1} {_o_no_ignore}")
check(_o2 == (None, "history_cap"),
      f"SEC-R11-B3-02: history-only jobs credited to the sole starter are capped by the jobs they were seen starting {_o2}")
check("ix_tool_usage_events_credential_created" in read("backend/db_migrations.py") and ".group_by(e.user_id)" in read("backend/utils/credit_report/dedupe.py"),
      "PERF-R11-B3-08: one grouped query on a (credential_id, created_at) index instead of a DISTINCT scan per event")

# ----- Sheets & Sheet Activity (round 11, part 2) -----
from datetime import date as _sdate  # noqa: E402

from models_new import (Keyword as _Kw, RankingCheck as _RC, TrackedSheet as _TS,  # noqa: E402
                        TrackedSheetMember as _TSM)
from routers import sheet_activity_router as _SAR, sheets_router as _SHR  # noqa: E402
import services.sheets as _SS  # noqa: E402
from services.sheets import ranking_queries as _RQ, ranking_sync as _RSY  # noqa: E402

Base.metadata.create_all(bind=engine)

with S() as _s:
    _sheet = _TS(name="R11 ranking", sheet_type="keyword_ranking", spreadsheet_id="r11-ranking-sheet-0001",
                 url="https://docs.google.com/spreadsheets/d/r11-ranking-sheet-0001", tabs_json=[{"name": "Site", "tracked": True}],
                 mapping_json={}, statuses_json={}, config_json={})
    _s.add(_sheet)
    _s.commit()
    _report = _SHR.RankingReportIn(spreadsheetId=_sheet.spreadsheet_id, tab="Site", runDate=_sdate(2026, 11, 30), runId="run-r11",
                                   results=[{"keyword": "Best CRM", "position": 3, "raw": {"item": "x" * 50}},
                                            {"keyword": "best  crm", "position": 5},
                                            {"keyword": "seo tools", "position": 9}])
    try:
        _ing = _RSY.ingest_job_report(_s, _sheet, _report)
        _ing_ok = True
    except Exception as _exc:  # noqa: BLE001
        _ing, _ing_ok = repr(_exc), False
    _kws = _s.query(_Kw).filter(_Kw.sheet_id == _sheet.id).count()
    _rcs = _s.query(_RC).count()
    _again = _RSY.ingest_job_report(_s, _sheet, _report)          # the hourly resend of the same report
    _rcs_again = _s.query(_RC).count()
    _loaded = _RQ.load(_s, _sheet)
    _raw_unloaded = all("raw_response" not in vars(c) for lst in _loaded.checks.values() for c in lst)
    _rows = _RQ.keyword_rows(_s, _sheet, _RQ.KeywordFilters())
check(_ing_ok and _kws == 3 and _rcs == 3 and _rcs_again == 3,
      f"BUG-R11-B6-02: a job report with the same keyword twice is stored (each on its own keyword row), not a 500 ({_ing}, {_kws} kw, {_rcs}/{_rcs_again} checks)")
check(_raw_unloaded and _rows and all("rawResponse" not in (r.get("current") or {}) for r in _rows),
      "PERF-R11-B6-08: the ranking views' load() leaves raw_response unloaded and the keyword list doesn't ship it")
_rq_src = read("backend/services/sheets/ranking_queries.py")
check('if include_raw:\n        row["rawResponse"] = c.raw_response' in _rq_src.replace("\r\n", "\n")
      and "include_raw=True" in _rq_src.split("def keyword_detail(")[1],
      "... and the raw API response is only sent on the one-keyword detail")
_rs_src = read("backend/services/sheets/ranking_sync.py")
check(_rs_src.count("cache=activity") >= 5 and "class _ActivityCache" in _rs_src
      and "sheets_human_edit_rows" in read("backend/services/sheets/tracker.py"),
      "PERF-R11-B6-07: Sheet Activity rows are loaded once per sync / report, not once per changed keyword or cell")

for _bad in ("0001-01-01", "9999-12-31"):
    for _fn in (_SAR._parse_day, _SHR._parse_day):
        try:
            _fn(_bad, "start")
            _edge = "accepted"
        except HTTPException as _exc:
            _edge = _exc.status_code
        check(_edge == 400, f"BUG-R11-B6-11: {_fn.__module__} refuses {_bad} with a 400 (was an OverflowError 500)")

# SEC-R11-B6-04: a self-registered sheet's edit history needs an admin's approval
with S() as _s:
    _viewer = _User(email="r11-sheets@ritzmediaworld.com", name="Adder", hashed_password="x", is_active=True, is_deleted=False)
    _s.add(_viewer)
    _s.flush()
    _own = _TS(name="Self", sheet_type="content_workflow", spreadsheet_id="r11-self-added-0001", url="u", tabs_json=[],
               mapping_json={}, statuses_json={}, config_json={})
    _granted = _TS(name="Granted", sheet_type="content_workflow", spreadsheet_id="r11-granted-0001", url="u", tabs_json=[],
                   mapping_json={}, statuses_json={}, config_json={})
    _s.add_all([_own, _granted])
    _s.flush()
    _s.add_all([_TSM(sheet_id=_own.id, user_id=_viewer.id, added_by=_viewer.id, can_open=True),
                _TSM(sheet_id=_granted.id, user_id=_viewer.id, added_by=None, can_open=True)])
    _s.commit()
    _saved_perms = _SAR.__dict__.get("sheet_permissions_for")
    import services.sheets.queries as _SQ  # noqa: E402
    _saved_q = _SQ.sheet_permissions_for
    _SQ.sheet_permissions_for = lambda db, viewer: {_own.id: {"open": True}, _granted.id: {"open": True}}
    try:
        _scope_before = _SAR._scope(_s, _viewer)
        _SHR._set_members(_s, _own, [_viewer.id], _NS(id=999999))      # an admin keeps them on the sheet
        _s.commit()
        _scope_after = _SAR._scope(_s, _viewer)
    finally:
        _SQ.sheet_permissions_for = _saved_q
check(_scope_before == frozenset({"r11-granted-0001"}) and _scope_after == frozenset({"r11-granted-0001", "r11-self-added-0001"}),
      f"SEC-R11-B6-04: a self-registered sheet's Sheet Activity is hidden until an admin approves the member {_scope_before} {_scope_after}")
check("spreadsheet_id in _allowed_spreadsheets()" in read("backend/routers/sheets_router.py"),
      "... and a non-admin can't register a spreadsheet configured for edit-history capture")

# CHK-R11-A-02: an unchanged spreadsheet is not parsed / synced again
_saved_sheets = (_SS.fetch_workbook_bytes, _SS.parse_ranking_workbook, _SS.sync_ranking_sheet, _SS.claim_poll)
_syncs = []
_SS.fetch_workbook_bytes = lambda sid, client=None: b"same-bytes"
_SS.parse_ranking_workbook = lambda data, cfg: {}
_SS.claim_poll = lambda db, sid, now: True


def _fake_sync(db, sheet, tabs, now):
    _syncs.append(now)
    sheet.last_poll_status = "ok"
    return {"tabs": 0}


_SS.sync_ranking_sheet = _fake_sync
try:
    with S() as _s:
        _sh = _s.get(_TS, _sheet.id)
        _r1 = _SS.poll_sheet(_s, _sh)
        _r2 = _SS.poll_sheet(_s, _sh)
        _r3 = _SS.poll_sheet(_s, _sh, force=True)
        _SS.fetch_workbook_bytes = lambda sid, client=None: b"changed-bytes"
        _r4 = _SS.poll_sheet(_s, _sh)
finally:
    _SS.fetch_workbook_bytes, _SS.parse_ranking_workbook, _SS.sync_ranking_sheet, _SS.claim_poll = _saved_sheets
check(len(_syncs) == 3 and _r2 == {"unchanged": True} and _r3 == {"tabs": 0} and _r4 == {"tabs": 0},
      f"CHK-R11-A-02: an unchanged sheet skips the parse + sync; a change or 'Sync now' still syncs ({len(_syncs)} syncs)")

# SEC-R11-B6-03: the scripts check THIS spreadsheet's key
_env_sa = {k: os.environ.get(k) for k in ("SHEET_ACTIVITY_WEBHOOK_SECRET", "SHEET_ACTIVITY_SPREADSHEET_IDS")}
os.environ["SHEET_ACTIVITY_WEBHOOK_SECRET"] = "m" * 32
os.environ.pop("SHEET_ACTIVITY_SPREADSHEET_IDS", None)
try:
    _key_a = _SAR.spreadsheet_key("sheet-a-000001")
    _ok = _SAR.check_webhook_key(_SAR._KeyCheckIn(spreadsheetId="sheet-a-000001"), _key_a)
    try:
        _SAR.check_webhook_key(_SAR._KeyCheckIn(spreadsheetId="sheet-b-000001"), _key_a)
        _other = 200
    except HTTPException as _exc:
        _other = _exc.status_code
finally:
    for _k, _v in _env_sa.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
_code_gs, _rank_gs = read("apps-script/Code.gs"), read("apps-script/RankingLog.gs")
check(_ok["success"] and not _ok["sharedSecret"] and _other == 401 and "/key-check" in _code_gs
      and "SHARED secret" in _code_gs and "THIS spreadsheet's own key" in _rank_gs,
      "SEC-R11-B6-03: checkConfiguration verifies this spreadsheet's own key (another sheet's key is a 401), and the scripts say to use it")
check("rankingReportChunks_(report)" in _rank_gs and ".slice(0, 49000)" not in _rank_gs and "'unreadable'" in _rank_gs,
      "BUG-R11-B6-03: an oversized ranking report is saved as several parseable parts, never a cut JSON string")
check("fitGridJson_(event)" in _code_gs and "fillRequestIds_(sheet, event.row, numRows);\n  }" in _code_gs.replace("\r\n", "\n"),
      "BUG-R11-B6-04: a large paste fits one _AuditLog cell, and Request IDs are filled even if the backup fails")

# ----- Tasks API (round 11, part 2) -----
from routers import tasks_router as _TR  # noqa: E402
from routers import activity_router as _AR  # noqa: E402
from models_new import UserActivity as _UA  # noqa: E402


class _FakeSock:
    def __init__(self, fail=False):
        self.fail, self.sent, self.closed = fail, [], None

    async def send_text(self, text):
        if self.fail:
            raise RuntimeError("stalled link")
        self.sent.append(text)

    async def close(self, code=1000):
        self.closed = code


async def _hub_case():
    hub = _TR.NotificationHub()
    good, bad = _FakeSock(), _FakeSock(fail=True)
    hub.connections[5] = {good: None, bad: None}
    delivered = await hub.push_to_sockets(5, {"type": "x"})
    await asyncio.sleep(0.05)
    unserialisable = await hub.push_to_sockets(5, {"when": datetime(2026, 1, 1)})
    still_attached = good in hub.connections.get(5, {})
    return delivered, bad.closed, bad in hub.connections.get(5, {}), still_attached, unserialisable


_hub = asyncio.run(_hub_case())
check(_hub[0] == 1 and _hub[1] == 1011 and not _hub[2] and _hub[3] and _hub[4] == 1,
      f"BUG-R11-B2-03: a socket whose send fails is detached AND closed (so the tab reconnects); the others keep working {_hub}")

_tr_src = read("backend/routers/tasks_router.py")
_edit_src = _tr_src.split("def edit_task_details(")[1].split("update_fields = {")[0]
check("if not can_edit_task_details(current_user, task):" in _edit_src,
      "SEC-R11-B2-01: PUT /edit-task applies the same status rule as the UI (no edits once submitted / approved / completed)")
_comment_src = _tr_src.split("def add_comment(")[1].split("db.refresh(new_comment)")[0]
_seen_src = _tr_src.split("def mark_task_seen(")[1].split('return {"success": True, "taskId": task_id}')[0]
check(all("invalidate_pattern, TASK_NOTIFICATIONS_CACHE_PATTERN" in src and "invalidate_pattern, TASK_OUTBOX_UNREAD_CACHE_PATTERN" in src
          for src in (_comment_src, _seen_src)),
      "BUG-R11-B2-04: a new comment and opening a task invalidate the notifications / outbox-unread caches")
check(_tr_src.count("_task_row_batches(base_query, task_offset, chunk_size)") == 4
      and "base_query.offset(task_offset).limit(chunk_size).all()" not in _tr_src
      and "offset: int = Query(0, ge=0, le=5000)" in _tr_src,
      "PERF-R11-B2-06s: Databank scans stream one query instead of one sorted OFFSET query per 40 tasks; offset is capped")

# SEC-R11-B2-02: fake device ids can't multiply the day's clock
_today = _sdate(2026, 12, 2)
_at8 = int(datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc).timestamp())
_row = _UA(device_counters_json={}, active_time=0, idle_time=0, away_time=0)
for _dev in ("fakedev01", "fakedev02", "fakedev03"):
    _AR.apply_activity_counters(_row, active=28800, idle=0, away=0, device_id=_dev, counter_day=_today, today=_today,
                                now_ts=_at8, throttle=False)
check(_row.active_time <= 8 * 3600 + _AR.ELAPSED_SLACK_SECONDS,
      f"SEC-R11-B2-02: three made-up device ids at 08:00 UTC record at most 8 h (was 24 h): {_row.active_time / 3600:.2f} h")
_row2 = _UA(device_counters_json={}, active_time=0, idle_time=0, away_time=0)
_AR.apply_activity_counters(_row2, active=3600, idle=0, away=0, device_id="laptop0001", counter_day=_today, today=_today,
                            now_ts=_at8, throttle=False)
_AR.apply_activity_counters(_row2, active=1800, idle=0, away=0, device_id="phone00001", counter_day=_today, today=_today,
                            now_ts=_at8, throttle=False)
check(_row2.active_time == 5400, "... real devices within the day's elapsed time are still summed in full")

# ----- App core, exports, release, admin, generation records (round 11, part 2) -----
from utils import cache as _CU  # noqa: E402


class _SlowRedis:
    def __init__(self):
        self.calls = 0

    async def get(self, key):
        self.calls += 1
        raise TimeoutError("redis stalled")

    async def setex(self, *a):
        self.calls += 1
        raise TimeoutError("redis stalled")


async def _breaker_case():
    from starlette.requests import Request as _Req

    calls = {"n": 0}

    @_CU.cache_response(ttl=30, vary_by_user=True, namespace="r11_breaker")
    async def endpoint(request, current_user=None):
        calls["n"] += 1
        return {"ok": True}

    scope = {"type": "http", "method": "GET", "path": "/x", "query_string": b"", "headers": []}
    fake = _SlowRedis()
    saved = _CU.redis_client
    _CU.redis_client = fake
    _CU._breaker.update(failures=0, open_until=0.0)
    try:
        for _ in range(6):
            await endpoint(request=_Req(scope), current_user=_NS(id=1))
    finally:
        _CU.redis_client = saved
        _CU._breaker.update(failures=0, open_until=0.0)
    return calls["n"], fake.calls


_served, _redis_calls = asyncio.run(_breaker_case())
check(_served == 6 and _redis_calls <= 4,
      f"REL-R11-A-02: a stalled Redis opens the cache breaker after 3 errors - later requests skip it ({_redis_calls} Redis calls for 6 requests)")
from starlette.requests import Request as _Req2  # noqa: E402

_req_ab = _Req2({"type": "http", "method": "GET", "path": "/api/tasks/all", "query_string": b"",
                 "headers": [(b"x-session-id", b"token-A"), (b"cookie", b"session_id=token-B")]})
_k_header = _CU._build_cache_key(_req_ab, True, namespace="tasks_all")
_req_a = _Req2({"type": "http", "method": "GET", "path": "/api/tasks/all", "query_string": b"",
                "headers": [(b"x-session-id", b"token-A")]})
_k_a = _CU._build_cache_key(_req_a, True, namespace="tasks_all")
check(_k_header == _k_a and _CU._build_cache_key(_req_ab, True, namespace="t", user_id=7) != _CU._build_cache_key(_req_ab, True, namespace="t", user_id=8),
      "SEC-R11-B6-08: the per-user cache key follows the identity auth uses (header first / the resolved user), not the cookie")
check("await invalidate_patterns(*patterns)" in read("backend/routers/tasks_router.py"),
      "... and a task write bumps its cache versions in one pipelined round trip")

# BUG-R11-B3-07s: non-text client metadata can't break an export
from utils import xlsx_stream as _XS  # noqa: E402
from openpyxl import Workbook as _WB  # noqa: E402

_wb = _WB(write_only=True)
_ws = _wb.create_sheet("x")
_ws.append([_XS.cell(_ws, ["a"]), _XS.cell(_ws, {"k": 1}), _XS.cell(_ws, 5), _XS.cell(_ws, None)])
_buf = io.BytesIO()
_wb.save(_buf)
from routers import rmw_data_export_router as _RMW  # noqa: E402

check(_buf.tell() > 0 and _RMW._kling_account(_NS(metadata_json={"klingAccountLabel": ["a"]})) is None
      and _RMW._kling_account(_NS(metadata_json={"klingAccountLabel": " acc@x "})) == "acc@x",
      "BUG-R11-B3-07s: a list / dict in Kling metadata is written as text (no export 500); only a text account label counts")
check('_CONTROL_CHARS.sub("", body.error or "")' in read("backend/routers/ai_library_router.py"),
      "BUG-R11-B3-06s: AI Library upload errors / file names are stored without control characters")

from database_config import mask_db_url as _mask  # noqa: E402

check(_mask("postgresql://u:secret@h:5432/d") == "postgresql://u:***@h:5432/d"
      and "{OPERATIONAL_DB_URL}" not in read("backend/create_fresh_db.py"),
      "LEAK-R11-B6-06: create_fresh_db.py prints the database URLs with the password masked")

# PERF-R11-A-01: the request's connection is released while waiting for an export slot
_rolled = []
_saved_slots = _RMW._EXPORT_SLOTS
import threading as _th  # noqa: E402

_RMW._EXPORT_SLOTS = _th.BoundedSemaphore(1)
_RMW._EXPORT_SLOTS.acquire()
try:
    try:
        with _RMW._export_slot(wait_seconds=0.05, db=_NS(rollback=lambda: _rolled.append(1))):
            pass
        _slot = "entered"
    except HTTPException as _exc:
        _slot = _exc.status_code
finally:
    _RMW._EXPORT_SLOTS = _saved_slots
check(_slot == 503 and _rolled == [1], "PERF-R11-A-01: a request waiting for the export slot gives its DB connection back first")

# BUG-R11-B3-09 / PERF-R11-B3-04s: release caches
from routers import extension_release_router as _ERR  # noqa: E402

_saved_rel = _ERR._latest_release_checked, _ERR._min_version
try:
    _ERR._clear_command_cache()
    _ERR._latest_release_checked = lambda db: ({"version": "1.0.0"}, False)       # DB error -> file fallback
    _ERR._min_version = lambda db: None
    _ERR._cached_release_facts(None)
    _not_cached = _ERR._command_cache["at"] == 0.0

    def _racing(db):
        _ERR._clear_command_cache()                                                # a publish lands mid-refresh
        return {"version": "1.0.0"}, True

    _ERR._latest_release_checked = _racing
    _ERR._cached_release_facts(None)
    _race_not_cached = _ERR._command_cache["at"] == 0.0
finally:
    _ERR._latest_release_checked, _ERR._min_version = _saved_rel
    _ERR._clear_command_cache()
check(_not_cached and _race_not_cached,
      "BUG-R11-B3-09: the install-command cache keeps neither a DB-error fallback nor a refresh that raced a publish")
_er_src = read("backend/routers/extension_release_router.py")
check("_zip_cache[\"key\"] == key" in _er_src and "_zip_cache.update(key=None, data=None)" in _er_src,
      "PERF-R11-B3-04s: the public extension.zip is served from a per-process copy keyed by (version, sha256)")

check("invalidate_scan_cache()" in read("backend/routers/buffer_router.py") and "_cached_scan(db, client_id)" in read("backend/utils/buffer_feed.py"),
      "PERF-R11-B6-06: consecutive Buffer feed pages share one light scan; a self-upload change clears it")

# SEC-R11-B1-06
_adm = read("backend/routers/admin_router.py")
check("is_reserved_super_admin_email(email, user.id, db)" in _adm and "_is_allowed_company_email(email)" in _adm,
      "SEC-R11-B1-06: an admin's direct profile edit can't move an account onto the super-admin address or a non-company domain")

# SEC-R11-B1-07
for _mod in ("provider_card_admin_router", "generation_records_router"):
    _src = read(f"backend/routers/{_mod}.py")
    check("signature_matches(current_user.id, source_key, payload.uploaderSig)" in _src,
          f"SEC-R11-B1-07: {_mod} only attaches a file this admin uploaded (uploaderSig), never someone's task attachment")
check(read("my-dashboard/src/services/api.js").count("uploaderSig: attachment.uploaderSig") >= 2,
      "... and the dashboard sends the upload's signature")

# SEC-R11-B3-01
from utils.generation_visibility import generation_payload as _gp  # noqa: E402

_g = _NS(owner_user_id=1, to_dict=lambda: {"id": 9, "metadata": {"klingAccountLabel": "acc@x", "adminCredits": 5}})
check(_gp(_g, _NS(id=2, is_admin=False, roles=[], roles_json=[], position="user")) ["metadata"] == {"adminCredits": 5}
      and "klingAccountLabel" in _gp(_g, _NS(id=1, is_admin=False, roles=[], roles_json=[], position="user"))["metadata"],
      "SEC-R11-B3-01: someone else's generation shows only the public metadata keys; the owner sees all")
check(all("generation.to_dict()" not in read(f"backend/routers/{m}.py")
          for m in ("generation_collections_router", "generation_projects_router"))
      and read("backend/routers/generation_records_router.py").count("generation.to_dict()") == 1,   # _serialize_generation_row: its callers filter
      "... every collection / project / favourite / claim / ungrouped response goes through that serializer")

# ----- Extension capture scripts (round 11, part 3) -----
import glob as _glob  # noqa: E402
import shutil as _shutil  # noqa: E402
import json  # noqa: E402
import subprocess as _sp  # noqa: E402

_EXT = "browser-extension/tool-hub-autologin-updater-test"
_xmain = read(f"{_EXT}/background-main.js")
_x = lambda name: read(f"{_EXT}/{name}").replace("\r\n", "\n")  # noqa: E731

check("alarm?.name === FLOW_CAPTURE_RETRY_ALARM" in _xmain and "alarm?.name === HEYGEN_CAPTURE_RETRY_ALARM" in _xmain
      and _xmain.count("runSafeStartupTask(runFlowCaptureFlush);") >= 3 and _xmain.count("runSafeStartupTask(runHeygenCaptureFlush);") >= 3,
      "BUG-R11-E-01: Flow / HeyGen retry alarms are handled and their queues drain on browser start and install")
_queues = ("chatgpt", "claude", "elevenlabs", "envato", "epidemicsound", "figma", "flow", "freepik", "grammarly-docs",
           "heygen", "higgsfield", "splice", "suno")
check(all("armCaptureFlushBackstop();  // round 11 (BUG-R11-E-03)" in _x(f"background-{q}-capture.js") for q in _queues)
      and "alarm?.name === CAPTURE_FLUSH_BACKSTOP_ALARM" in _xmain,
      "BUG-R11-E-03: every capture queue arms the 1-minute flush backstop alarm, which drains all queues")
check("if (claudeCicIsOwnRequest(details)) return;" in _x("background-claude-cic-capture.js"),
      "BUG-R11-E-02: Claude-in-Chrome capture ignores the extension's own sync requests (no endless re-sync)")
_e04 = [q for q in _queues if q not in ("chatgpt", "claude")]
check(all("classifyCaptureUploadFailure(uploadError, batch.length)" in _x(f"background-{q}-capture.js")
          and "captureBatchOf(" in _x(f"background-{q}-capture.js") for q in _e04),
      "BUG-R11-E-04: the 11 best-effort queues no longer count 401 / a refused batch as failed attempts")
check("const nextCursor = nextSunoCursor(walked, lastSeenId);" in _x("content-suno-capture.js"),
      "BUG-R11-E-09: the Suno cursor stays below clips still being generated")
check("FLOW_ASSET_FAILURES_KEY" in _x("background-flow-capture.js") and "eligible.slice(0, 10)" in _x("background-flow-capture.js"),
      "PERF-R11-E-08: Flow asset downloads back off after failures, and stuck files don't block new ones")
_cflow = _x("content-flow.js")
check("url.hostname.includes('accounts.google.com')" not in _cflow and _cflow.count("url.hostname === 'accounts.google.com'") == 2,
      "SEC-R11-E-04: the Flow bridge only follows https://accounts.google.com exactly")
check(not any("attachShadow({ mode: 'open' })" in read(p.replace("\\", "/").split("task_dashboard/", 1)[-1])
              for p in _glob.glob(str(ROOT / _EXT / "content-*.js"))),
      "SEC-R11-E-05: the task / client pickers use closed shadow roots")
check(not any("tabId || senderTabId || 0;" in read(p.replace("\\", "/").split("task_dashboard/", 1)[-1])
              for p in _glob.glob(str(ROOT / _EXT / "background-*.js"))),
      "SEC-R11-E-06: every handler takes the real sender tab before message.tabId")

_node = _shutil.which("node")
if _node:
    _js = r"""
const fs = require('fs');
const ext = process.argv[1];
const main = fs.readFileSync(ext + '/background-main.js', 'utf8').replace(/\r\n/g, '\n');
const a = main.indexOf('const CAPTURE_AUTH_WAIT_MS'), b = main.indexOf('// Round 11 (BUG-R11-E-03): the 1-minute flush backstop');
const h = new Function(main.slice(a, b) + ';return {classifyCaptureUploadFailure, captureBatchOf};')();
const suno = fs.readFileSync(ext + '/content-suno-capture.js', 'utf8').replace(/\r\n/g, '\n');
const s0 = suno.indexOf('const SUNO_IN_PROGRESS_STATUSES'), s1 = suno.indexOf('\n}\n', suno.indexOf('function nextSunoCursor')) + 3;
const sc = new Function(suno.slice(s0, s1) + ';return {nextSunoCursor};')();
const c = h.classifyCaptureUploadFailure;
console.log(JSON.stringify({
  auth: c({status: 401}, 5).countsAsAttempt, batch422: c({status: 422}, 5).isolate, single422: c({status: 422}, 1).refused,
  net: c(new Error('x'), 5).countsAsAttempt,
  isolated: h.captureBatchOf([{k: 1, isolate: true}, {k: 2}], 50).length,
  cursor: sc.nextSunoCursor([{id: 'c', inProgress: true}, {id: 'b'}, {id: 'a'}], 'z'),
}));
"""
    _out = _sp.run([_node, "-e", _js, str(ROOT / _EXT)], capture_output=True, text=True, timeout=60)
    _res = json.loads(_out.stdout.strip() or "{}")
    check(_res == {"auth": False, "batch422": True, "single422": True, "net": True, "isolated": 1, "cursor": "b"},
          f"... the queue failure rule, isolated batches and the Suno cursor behave as intended (node) {_res or _out.stderr[-300:]}")
    _bad = [f for f in _glob.glob(str(ROOT / _EXT / "*.js"))
            if _sp.run([_node, "--check", f], capture_output=True, timeout=60).returncode != 0]
    check(not _bad, f"... and every extension script still parses {_bad}")

# ----- Extension core & sync (round 11, part 4) -----
from models_new import ITPortalTool as _ITool  # noqa: E402

_env_keep2 = {k: os.environ.get(k) for k in ("TOOL_CREDENTIAL_LAUNCH_SECRET", "TICKET_LEGACY_ACCEPT_UNTIL")}
os.environ["TOOL_CREDENTIAL_LAUNCH_SECRET"] = "r11-verify-secret"
os.environ["TICKET_LEGACY_ACCEPT_UNTIL"] = "0"
try:
    with S() as _s:
        _pt = _ITool(name="Pinterest R11", slug="pinterest", website_url="https://www.pinterest.com", is_active=True)
        _s.add(_pt)
        _s.commit()
        _now = int(time.time())
        _good = _ITR._sign_ticket({"kind": "extension_autofill", "toolId": _pt.id, "userId": 1, "iat": _now, "exp": _now + 600})
        _ok = _ITR.verify_extension_ticket(_ITR.ExtensionTicketVerifyPayload(extension_ticket=_good, tool_slug="pinterest"), db=_s)
        _forged = "eyJraW5kIjoiZXh0ZW5zaW9uX2F1dG9maWxsIiwiZXhwIjo5OTk5OTk5OTk5LCJpYXQiOjF9.x"
        _codes = []
        for _t, _slug in ((_forged, "pinterest"), (_good, "suno"),
                          (_ITR._sign_ticket({"kind": "tool_usage_tracking", "toolId": _pt.id, "userId": 1, "iat": _now, "exp": _now + 600}), "pinterest")):
            try:
                _ITR.verify_extension_ticket(_ITR.ExtensionTicketVerifyPayload(extension_ticket=_t, tool_slug=_slug), db=_s)
                _codes.append(200)
            except HTTPException as _exc:
                _codes.append(_exc.status_code)
finally:
    for _k, _v in _env_keep2.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
check(_ok.get("valid") is True and _codes == [400, 403, 403],
      f"SEC-R11-E-01: /extension/ticket/verify accepts a real launch ticket and refuses a forged one, another tool's, or another kind {_codes}")
_bm = read(f"{_EXT}/background-main.js").replace("\r\n", "\n")
_act = _bm.split("async function activateLaunchForTab(")[1].split("\nfunction getToolSessionDomains(")[0]
check(_act.index("verifyExtensionTicketWithBackend(extensionTicket, toolSlug)") < _act.index("await clearGoogleSessionForFreshLaunch(directTicketLaunch.toolSlug)"),
      "... and the extension asks it BEFORE it wipes any session for a ticket found in a tool URL")
check("function withLaunchStorageLock(" in _bm and _bm.count("return withLaunchStorageLock(() =>") == 13
      and "TOOL_HUB_SAVE_PENDING_LAUNCH" in read(f"{_EXT}/content-dashboard.js")
      and "chrome.storage.local.set({ pendingExtensionLaunches" not in read(f"{_EXT}/content-dashboard.js"),
      "BUG-R11-E-06: every launch-record writer runs under one lock; the dashboard page no longer writes them itself")
check("if (isForeignGoogleSignIn(toolSlug, pageUrl)) return null;" in _bm and "if (isForeignGoogleSignIn(message.toolSlug, message.pageUrl))" in _bm
      and "mayInherit && fallbackTabId" in _bm,
      "SEC-R11-E-02: no launch / credential for a Google sign-in that leads to another site; inheritance needs the tool's own pages")
check("DASHBOARD_LOCAL_PORTS.has(url.port)" in _bm and "DASHBOARD_LOCAL_PORTS.has(" in read(f"{_EXT}/content-dashboard.js")
      and "launch URL is not on" in _bm,
      "SEC-R11-E-03: a local dashboard is trusted only on its own ports; incognito launches only open the tool's own site")
if _node:
    _js2 = r"""
const src = require('fs').readFileSync(process.argv[1] + '/background-main.js', 'utf8').replace(/\r\n/g, '\n');
const grab = (start, end) => src.slice(src.indexOf(start), src.indexOf(end, src.indexOf(start)));
const lists = grab('const TOOL_SESSION_DOMAINS', '\n};\n') + '\n};\n' + grab('const TOOL_LOGIN_CONTINUATION_HOSTS', '\n};\n') + '\n};\n';
const helpers = ['function normalizeToolSlug', 'function normalizeHostname', 'function hostnameFromPageUrl']
  .map((name) => grab(name, '\n}\n') + '\n}\n').join('');
const f = new Function(lists + helpers + grab('function toolOwnHosts', 'async function getAuthorizedLaunchForTabs(')
  + ';return {googleSignInVerdict, openerInheritanceAllowed};')();
const dash = new Function(grab('const DASHBOARD_HOSTS', 'const FLOW_HOME_URL') + grab('function isAllowedDashboardUrl', '\n}\n') + '\n}\n;return isAllowedDashboardUrl;')();
const attack = 'https://accounts.google.com/o/oauth2/v2/auth?client_id=x&redirect_uri=' + encodeURIComponent('https://evil.example/pinterest.com/cb');
const legit = 'https://accounts.google.com/o/oauth2/v2/auth?client_id=x&redirect_uri=' + encodeURIComponent('https://www.pinterest.com/oauth/');
console.log(JSON.stringify({
  attack: f.googleSignInVerdict('pinterest', attack), legit: f.googleSignInVerdict('pinterest', legit),
  childEvil: f.openerInheritanceAllowed('pinterest', 'https://www.pinterest.com.evil.example/'),
  childOwn: f.openerInheritanceAllowed('pinterest', 'https://in.pinterest.com/pin/1'),
  dev: dash('http://localhost:5173/'), otherPort: dash('http://localhost:3000/'),
}));
"""
    _out2 = _sp.run([_node, "-e", _js2, str(ROOT / _EXT)], capture_output=True, text=True, timeout=60)
    _r2 = json.loads(_out2.stdout.strip() or "{}")
    check(_r2 == {"attack": "other", "legit": "tool", "childEvil": False, "childOwn": True, "dev": True, "otherPort": False},
          f"... sign-in verdicts, opener inheritance and the local dashboard ports behave as intended (node) {_r2 or _out2.stderr[-300:]}")

# ----- Messaging UI (round 11, part 5) -----
_MSG = "my-dashboard/src/components/leftsidebar/compofleftsidebar"
_gmp = read(f"{_MSG}/messagesystem/GroupMessagePanel.jsx").replace("\r\n", "\n")
_tcp = read(f"{_MSG}/messagesystem/TaskChatPanel.jsx").replace("\r\n", "\n")
_inb = read(f"{_MSG}/inbox/InboxPanel.jsx").replace("\r\n", "\n")

check(_gmp.count("patchSavedThreadMessages(cacheKeys.") >= 4 and "OPTIMISTIC_ROW_MAX_AGE_MS" in _gmp,
      "BUG-R11-F3-01: a send that settles while another chat is open fixes that chat's saved copy; stale 'sending' rows are dropped")
_reset_effect = _gmp.split("setAddMemberSelection([]);")[1].split("}, [isActive, selectedGroupId]);")[0]
check("setNewMessage('')" not in _reset_effect and "setPendingAttachments([])" not in _reset_effect,
      "BUG-R11-F3-02: switching groups no longer wipes the restored group draft")
check("if (isStale(requestedTaskId)) {" in _tcp and "signal: controller.signal" in _tcp and "uploadAbortRef.current?.abort()" in _tcp,
      "BUG-R11-F3-03: a task-chat comment / upload that finishes after switching tasks stays with its own task")
check(_inb.count("isCurrent(prev) ?") == 4 and "forwardTargetsRequestRef" in _inb and "assignTargetsRequestRef" in _inb,
      "BUG-R11-F3-05: only the latest Forward / Assign target list fills the open modal")
check("String(openThreadId) !== String(threadId)" in _gmp.split("const handleTogglePin")[1].split("const toggleThreadMute")[0],
      "BUG-R11-F3-06: a pin that finishes after switching chats doesn't land in the new chat's pinned bar")

if _node:
    _js3 = r"""
const src = require('fs').readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');
const grab = (start) => { const a = src.indexOf(start); const b = src.indexOf('\n};\n', a) + 4; return src.slice(a, b); };
const upToBlank = (start) => { const a = src.indexOf(start); return src.slice(a, src.indexOf('\n\n', a)) + '\n'; };
const code = 'const OPTIMISTIC_ROW_MAX_AGE_MS = 60 * 1000;\n' + upToBlank('const isRowOfThread') + grab('const mergeServerMessages');
const merge = new Function(code + ';return mergeServerMessages;')();
const now = new Date().toISOString();
const old = new Date(Date.now() - 5 * 60 * 1000).toISOString();
const server = [{ id: 10, senderId: 1, message: 'hello', recipientId: 2 }];
const a = merge([{ id: 'temp-1', isOptimistic: true, senderId: 1, recipientId: 2, message: 'hello', createdAt: now }], server, 2);
const b = merge([{ id: 'temp-2', isOptimistic: true, senderId: 1, recipientId: 2, message: 'other', createdAt: old }], server, 2);
const c = merge([{ id: 'temp-3', isOptimistic: true, senderId: 1, recipientId: 2, message: 'still going', createdAt: now }], server, 2);
const d = merge([{ id: 'failed-1', failed: true, failedThreadId: 2, senderId: 1, message: 'x', createdAt: old }], server, 2);
console.log(JSON.stringify([a.length, b.length, c.length, d.length]));
"""
    _out3 = _sp.run([_node, "-e", _js3, str(ROOT / _MSG / "messagesystem" / "GroupMessagePanel.jsx")],
                    capture_output=True, text=True, timeout=60)
    _r3 = (_out3.stdout or "").strip()
    check(_r3 == "[1,1,2,2]",
          f"... merge: a delivered or stale 'sending' copy is dropped; a fresh one and a failed one are kept (node) {_r3 or _out3.stderr[-300:]}")

# ----- Reports UI (round 11, part 6) -----
_RPT = "my-dashboard/src/components/reports"
_zs = read(f"{_RPT}/ZomatoExcelReportStudio.jsx").replace("\r\n", "\n")
check("const loadFailed = query.isError && (query.data === undefined || query.isPlaceholderData);" in _zs
      and "const data = loadFailed ? undefined : query.data;" in _zs and 'className="zrs-load-error"' in _zs,
      "BUG-R11-F5-01: a failed Usage & Spend load shows an error with the server's reason, never a row of zeros")
check("logTruncated" in _zs and "RMW_log_newest-" in _zs and 'className="zrs-log-partial"' in _zs
      and '"logTotal": log_total' in read("backend/utils/credit_report/live_sheet.py"),
      "BUG-R11-F5-05: the Activity tab, its count and its CSV say when they hold only the newest rows (server reports the total)")
_ui = read(f"{_RPT}/sections/UsageIntelligence.jsx").replace("\r\n", "\n")
check("(overviewQuery.isPlaceholderData ? undefined : data?.individual)" in _ui and "!showingPrevious && (" in _ui,
      "BUG-R11-F5-03: the Individual / Team panel never shows the previous selection's numbers under the new name")
_rb = read(f"{_RPT}/reportBuilder/ReportBuilder.jsx").replace("\r\n", "\n")
check("if (exportingRef.current) return;" in _rb and _rb.count("!!exporting") == 4,
      "BUG-R11-F5-04: Report Builder runs one export at a time and shows it is working")
_rb2 = read(f"{_RPT}/reportBuilderV2/ReportBuilderV2.jsx").replace("\r\n", "\n")
check("setParam({ search: searchInput }, { replace: true });" in _rb2 and "onChange={(e) => setSearchInput(e.target.value)}" in _rb2,
      "BUG-R11-F5-06: Analytics Library search no longer adds a Back step (or a navigation) per keystroke")
check("setDebouncedAccounts(accounts), 600" in _zs and "creditReportAPI.liveSheet({ ...params, feeMode, ...(fresh ? { fresh: true } : {}) }, { signal })" in _zs,
      "PERF-R11-F5-02: ticking accounts builds the report once after the pause; superseded requests are cancelled")

# ----- Workspace Tools launcher (round 11, part 7) -----
import tempfile as _tf  # noqa: E402

_WS = "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace"
_strip_scripts = ("behance", "canva", "chatgpt", "enhancor", "flow", "freepik", "genspark", "pinterest")
check(all("rmwUrlWithoutLaunchTickets()" in read(f"{_EXT}/content-{n}.js") and "${window.location.hash}`" not in read(f"{_EXT}/content-{n}.js")
          for n in _strip_scripts),
      "SEC-R11-F2-01: the 8 launch scripts remove the tickets from the #fragment too (no ticket left in the address bar)")
_cd = read(f"{_EXT}/content-dashboard.js")
check("url.searchParams.set('rmw_extension_ticket'" not in _cd and "url.searchParams.set('rmw_usage_ticket'" not in _cd
      and "url.searchParams.delete('rmw_extension_ticket');" in read(f"{_EXT}/background-main.js"),
      "SEC-R11-F2-04: incognito launches (ChatGPT, Flow) no longer send the tickets to the tool in the query string")
_uc = read(f"{_WS}/UsageCharts.jsx").replace("\r\n", "\n")
check("Math.max(28, Math.min(72," not in _uc and "const dateLabelEvery" in _uc,
      "BUG-R11-F2-02: the day-level bar chart fits every selected day")
_tj = read(f"{_WS}/Tools.jsx").replace("\r\n", "\n")
check("const copyCredential = async (field, value) =>" in _tj and "document.execCommand('copy')" in _tj and "credential-copy-status" in _tj,
      "BUG-R11-F2-05: Copy username / password never fails silently (fallback + a copied / not copied message)")
check("const totalCreditsBurned = allLoadedDays.reduce(" in read(f"{_WS}/usageHelpers.js")
      and "USAGE_DATE_RANGE_MAX_DAYS = 3700" in read(f"{_WS}/usageHelpers.js")
      and "() => buildUsageCharts(displayableUsageRows, usageFilters.dateFrom, usageFilters.dateTo)" in _tj,
      "BUG-R11-F2-06 / MNT-005: chart totals come from every loaded row; the aggregation lives in usageHelpers (Tools.jsx smaller)")
if _node:
    _mjs = r"""
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
const src = process.argv[2];
const dir = mkdtempSync(join(tmpdir(), 'usage-charts-'));
writeFileSync(join(dir, 'toolSlug.js'), readFileSync(join(src, 'toolSlug.js'), 'utf8'));
writeFileSync(join(dir, 'usageHelpers.js'), readFileSync(join(src, 'usageHelpers.js'), 'utf8').replace("from './toolSlug'", "from './toolSlug.js'"));
const m = await import(pathToFileURL(join(dir, 'usageHelpers.js')).href);
const rows = [{ date: '2023-01-02', creditsBurned: 10, userId: 1, userName: 'A' }, { date: '2026-11-30', creditsBurned: 50, userId: 2, userName: 'B' }];
const r = m.buildUsageCharts(rows, '2023-01-01', '2026-12-01');
console.log(JSON.stringify({ total: r.totalCreditsBurned, users: r.userSeries.reduce((s, x) => s + Number(x.creditsBurned || 0), 0), days: r.selectedDayCount }));
"""
    with _tf.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as _fh:
        _fh.write(_mjs)
    _out4 = _sp.run([_node, _fh.name, str(ROOT / _WS)], capture_output=True, text=True, timeout=60)
    os.unlink(_fh.name)
    _r4 = json.loads((_out4.stdout or "").strip() or "{}")
    check(_r4 == {"total": 60, "users": 60, "days": 1431},
          f"... a 4-year range: headline total = per-user total, every day listed (node) {_r4 or _out4.stderr[-300:]}")

# ----- Tasks UI (round 11, part 8) -----
_TU = "my-dashboard/src/components/leftsidebar/compofleftsidebar"
_att = read(f"{_TU}/asigntask/Attachments.jsx").replace("\r\n", "\n")
check("filesRef.current = files;" in _att and "const current = filesRef.current;" in _att
      and "files.filter((file) => !(file instanceof File))" not in _att,
      "BUG-R11-F4-01: an upload that finishes applies its results to the CURRENT file list (added files kept, removed stay removed)")
_tp = read(f"{_TU}/trending/TrendingsPanel.jsx").replace("\r\n", "\n")
check("const isCurrent = () => generation === directoryGenerationRef.current;" in _tp
      and _tp.count("directoryGenerationRef.current += 1;") == 2 and "if (!isCurrent()) return;" in _tp,
      "BUG-R11-F4-04: Databank folder lists for superseded filters are dropped (and can't clear the current loading flag)")
_trk = read(f"{_TU}/tracking/TrackingPanel.jsx").replace("\r\n", "\n")
check("holdUntil = buildHoldUntil(entered);" in _trk and "hold_until: holdUntil," in _trk
      and "error?.name !== 'AxiosError' ? error.message" in _trk,
      "BUG-R11-F4-06: a past / invalid auto-unhold time is explained and asked again (and client errors show their message)")
check("await refetch();" not in _trk and "['approve', 'need_improvement', 'start'].includes(action)" in _trk
      and "const invalidateTrackingCaches = () => Promise.all([" in _trk,
      "PERF-R11-F4-07: start / submit / forward refresh the task lists once, not 2-3 times")
if _node:
    _js5 = r"""
const src = require('fs').readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');
const a = src.indexOf('const uploadedByFile = new Map(');
const b = src.indexOf('setFiles(updatedFiles);', a);
const body = src.slice(a, b);
class FakeFile { constructor(n) { this.name = n; } }
global.File = FakeFile;
const mergeUniqueAttachments = (x, y) => [...x, ...y];
const run = new Function('filesToUpload', 'uploadedAttachments', 'filesRef', 'mergeUniqueAttachments',
  body + '; return updatedFiles;');
const big = new FakeFile('big.mp4'), small = new FakeFile('small.png'), added = new FakeFile('added.pdf');
const stored = { path: 'k/big.mp4' }, storedSmall = { path: 'k/small.png' };
// upload of [big, small]; meanwhile the user removed `small` and added `added`
const out = run([big, small], [stored, storedSmall], { current: [big, added] }, mergeUniqueAttachments);
console.log(JSON.stringify(out.map((f) => f instanceof FakeFile ? 'FILE:' + f.name : f.path)));
"""
    _out5 = _sp.run([_node, "-e", _js5, str(ROOT / _TU / "asigntask" / "Attachments.jsx")], capture_output=True, text=True, timeout=60)
    _r5 = (_out5.stdout or "").strip()
    check(_r5 == '["k/big.mp4","FILE:added.pdf"]',
          f"... uploaded file replaced in place, the file added meanwhile kept, the removed one not brought back (node) {_r5 or _out5.stderr[-300:]}")

# ----- AI Library & Settings UI (round 11, part 9) -----
_SC = "my-dashboard/src/components"
_alp = read(f"{_SC}/aiLibrary/AiLibraryPanel.jsx").replace("\r\n", "\n")
check("DRIVE_ERROR_MESSAGES[failed] || DRIVE_ERROR_MESSAGES.connect_failed" in _alp and "text: failed }" not in _alp
      and 'drive_error=f"' not in read("backend/routers/ai_library_router.py"),
      "SEC-R11-F4-10: ?drive_error= carries a code; the AI Library banner shows only its own fixed sentences")
_prv = read(f"{_SC}/aiLibrary/AiLibraryPreview.jsx").replace("\r\n", "\n")
check("const [currentId, setCurrentId] = useState(" in _prv and "setIndex(" not in _prv,
      "BUG-R11-F4-11: the AI Library preview keeps the file the user opened when the list reloads")
_nc = read(f"{_SC}/settingss/settingsButtons/NotificationCenter.jsx").replace("\r\n", "\n")
check("if (seq === loadSeqRef.current) {" in _nc and "pendingRef.current = true;" in _nc and "scheduleReload();" in _nc
      and _nc.count("supersedeLoads();") == 3,
      "BUG-R11-F4-02: Notification Center loads one at a time, coalesces bursts, and ignores answers older than a local change")
_nss = read(f"{_SC}/settingss/settingsButtons/NotificationSoundSettings.jsx").replace("\r\n", "\n")
check("onKeyUp=" not in _nss and "onPointerUp=" not in _nss and "if (seq !== saveSeqRef.current) return;" in _nss,
      "BUG-R11-F4-08: the volume slider saves once it settles, and only the newest save updates it")

# ----- Frontend auth & API client (round 11, part 10) -----
_apijs = read("my-dashboard/src/services/api.js").replace("\r\n", "\n")
_r4409 = _apijs.split("if (event?.code === 4409) {")[1].split("scheduleRealtimeReconnect();\n  };")[0]
check("document.visibilityState === 'visible' && now - realtimeLastReplacedReconnectAt > 60000" in _r4409
      and "document.removeEventListener('visibilitychange', realtimeVisibleWaiter);" in _r4409,
      "BUG-R11-F1-02: a VISIBLE tab whose socket was replaced reconnects (rate-limited); one waiting listener at most")
_authjs = read("my-dashboard/src/context/AuthContext.jsx").replace("\r\n", "\n")
check(_authjs.count("if (seq !== authCheckSeq) return;") == 2 and "if (authBootstrapPromise === request) authBootstrapPromise = null;" in _authjs,
      "BUG-R11-F1-03: only the newest checkAuth() applies its /me answer (an older one can't restore old permissions)")
check("'/reset-password', '/open-output'];" in _apijs,
      "BUG-R11-F1-04: a signed-out /open-output visit is not treated as a lost session (the page saves the link first)")

# ----- Admin queue & realtime (round 11, part 11) -----
from routers import admin_router as _ADM  # noqa: E402

with S() as _s:
    _a1 = _User(email="r11-admin1@ritzmediaworld.com", name="Admin One", hashed_password="x", is_active=True, is_deleted=False, is_admin=True)
    _a2 = _User(email="r11-admin2@ritzmediaworld.com", name="Admin Two", hashed_password="x", is_active=True, is_deleted=False, is_admin=True)
    _emp = _User(email="r11-emp@ritzmediaworld.com", name="Employee", hashed_password="x", is_active=True, is_deleted=False, is_admin=False)
    _s.add_all([_a1, _a2, _emp])
    _s.commit()
    _codes = {}
    _saved_push = _ADM.push_admin_realtime_event
    _ADM.push_admin_realtime_event = lambda *a, **k: None
    try:
        for _label, _target in (("self", _a1), ("other admin", _a2), ("employee", _emp)):
            try:
                _ADM.deactivate_user(_target.id, None, current_user=_a1, db=_s)
                _codes[_label] = 200
            except HTTPException as _exc:
                _codes[_label] = _exc.status_code
    finally:
        _ADM.push_admin_realtime_event = _saved_push
    _s.rollback()
check(_codes == {"self": 400, "other admin": 403, "employee": 200},
      f"BUG-R11-F3-04: an admin can't disable their own or another admin's login (server-side too) {_codes}")
_alt = read("my-dashboard/src/components/leftsidebar/compofleftsidebar/adminqueue/AdminLoginTab.jsx").replace("\r\n", "\n")
check("const eligible = (u) => u && !u.isDeleted && !u.isAdmin && u.id !== currentUser?.id;" in _alt and "will be skipped." in _alt,
      "... and the bulk 'Disable Login' skips admins, your own account and deleted users, and says so")
_ac = read("my-dashboard/src/context/AuthContext.jsx").replace("\r\n", "\n")
check("lost = await endSessionIfLost('401 on an activity call');" in _ac and "export const endSessionIfLost = async (reason) =>" in _apijs,
      "BUG-R11-F1-01: an activity-call 401 ends the session the full way (push subscription, draft, token) once it is confirmed gone")

# ----- Deploy & Edge Worker (round 11, part 12) -----
import auth as _AUTH  # noqa: E402

if _node:
    _wout = _sp.run([_node, str(ROOT / "my-dashboard" / "cloudflare" / "worker_session_check.test.mjs")],
                    capture_output=True, text=True, timeout=120)
    _wtxt = _wout.stdout or ""
    check(_wout.returncode == 0 and all(t in _wtxt for t in ("SEC-R11-B6-01", "SEC-R11-B6-07", "BUG-R11-B6-01", "BUG-R11-B6-05")),
          f"SEC-R11-B6-01 / B6-07, BUG-R11-B6-01 / B6-05: the edge worker tests pass (node) {_wtxt[-300:] or _wout.stderr[-300:]}")

_saved_env = {k: os.environ.get(k) for k in ("ENVIRONMENT", "SECRET_KEY")}
try:
    os.environ["ENVIRONMENT"] = "production"
    _problems = {k: _AUTH.secret_key_problem(k) for k in ("", "replace-with-a-long-random-secret", "short-key", "z" * 40)}
    os.environ["SECRET_KEY"] = "replace-with-a-long-random-secret"
    try:
        _AUTH.validate_production_secret_key()
        _refused = False
    except RuntimeError:
        _refused = True
finally:
    for _k, _v in _saved_env.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
check(_refused and _problems["z" * 40] is None and all(_problems[k] for k in ("", "replace-with-a-long-random-secret", "short-key"))
      and "validate_production_secret_key()" in read("backend/main.py"),
      f"SEC-R11-B6-05: production refuses to start with an empty, placeholder or short SECRET_KEY {_problems}")
check("preDeployCommand: python run_db_migrations.py" in read("render.yaml"),
      "REL-R11-B6-10: Render runs the database migrations before the new code starts")
if _node:
    _eco = _sp.run([_node, "-e", "const c=require(process.argv[1]);console.log(JSON.stringify(c.apps.map(a=>[a.name,a.kill_timeout,a.args.includes('--timeout-graceful-shutdown')])))",
                    str(ROOT / "backend" / "ecosystem.config.cjs")], capture_output=True, text=True, timeout=30)
    check((_eco.stdout or "").strip() == '[["backend",70000,true]]',
          f"REL-R11-A-03: pm2 lets in-flight requests finish (graceful shutdown 60 s, kill after 70 s); rolling copy is opt-in {_eco.stdout.strip() or _eco.stderr[-200:]}")

# ----- ARCH-R11-04: a query deadline on the request path (round 11, part 13) -----
_dbc_src = read("backend/database_config.py")
_main_src = read("backend/main.py")
check('REQUEST_STATEMENT_TIMEOUT_MS = _int_env("REQUEST_STATEMENT_TIMEOUT_MS", 30_000)' in _dbc_src
      and '@event.listens_for(OperationalSessionLocal, "after_begin")' in _dbc_src
      and 'SET LOCAL statement_timeout' in _dbc_src,
      "ARCH-R11-04: every request transaction gets SET LOCAL statement_timeout (30 s default, pooler-safe)")
check("_LONG_QUERY_PATH = re.compile(" in _main_src and "request_statement_timeout_override.set(" in _main_src
      and "request_statement_timeout_override.reset(timeout_token)" in _main_src,
      "... exports / workbooks / CSV / live sheet get the long deadline (120 s)")
check("@app.exception_handler(SQLAlchemyOperationalError)" in _main_src and "if is_statement_timeout(exc):" in _main_src,
      "... a cancelled query answers 503 'took too long - narrow the range', not a 500")


class QueryCanceled(Exception):   # same name as psycopg.errors.QueryCanceled
    pass


class _Wrapped(Exception):
    def __init__(self, orig):
        super().__init__(str(orig))
        self.orig = orig


check(_dbc.is_statement_timeout(_Wrapped(QueryCanceled("x")))
      and _dbc.is_statement_timeout(_Wrapped(Exception("canceling statement due to statement timeout")))
      and not _dbc.is_statement_timeout(_Wrapped(Exception("deadlock detected"))),
      "... only a statement timeout is turned into that 503")

# ----- ARCH-R11-06: a bulkhead for slow work on the request pool (round 11, part 13) -----
import threading as _thr06  # noqa: E402

import routers.assistant_router as _AR06  # noqa: E402
import utils.bulkhead as _BH  # noqa: E402
import utils.credit_report.live_cache as _LC06  # noqa: E402

_saved_bh_env = os.environ.get("SLOW_WORK_MAX_THREADS")
os.environ["SLOW_WORK_MAX_THREADS"] = "2"
_bh = {}
try:
    _hold, _go = _thr06.Event(), _thr06.Event()
    _entered = []

    def _holder():
        with _BH.slow_work("export"):
            _entered.append(1)
            _hold.wait(5)

    _holders = [_thr06.Thread(target=_holder, name=f"AnyIO worker thread {i}") for i in range(2)]
    for _t in _holders:
        _t.start()
    for _ in range(100):
        if len(_entered) == 2:
            break
        time.sleep(0.02)

    def _third():
        try:
            with _BH.slow_work("thumbnail"):
                _bh["third"] = "ran"
        except _BH.SlowWorkBusy as exc:
            _bh["third"] = (exc.status_code, (exc.headers or {}).get("Retry-After"))
        _AR06_before = (_AR06._inflight_total[0], dict(_AR06._inflight_by_user))
        try:
            with _AR06._chat_slot(424242):
                _bh["chat"] = "ran"
        except _BH.SlowWorkBusy:
            _bh["chat"] = "busy"
        _bh["chat_counts_restored"] = (_AR06._inflight_total[0], dict(_AR06._inflight_by_user)) == _AR06_before
        _LC06._finished["arch06-hit"] = (time.monotonic(), {"ok": 1}, 60)
        _bh["live_hit"] = _LC06.shared_build("arch06-hit", lambda: {"ok": 2})
        try:
            _LC06.shared_build("arch06-miss", lambda: {"ok": 3})
            _bh["live_miss"] = "ran"
        except _LC06.BuildBusy:
            _bh["live_miss"] = "busy"
        _bh["live_not_stuck"] = "arch06-miss" not in _LC06._running

    _t3 = _thr06.Thread(target=_third, name="AnyIO worker thread 3")
    _t3.start()
    _t3.join(10)

    def _background():
        with _BH.slow_work("export"):
            _bh["background"] = "ran"

    _t4 = _thr06.Thread(target=_background, name="rmw-bg_0")
    _t4.start()
    _t4.join(5)
    _hold.set()
    for _t in _holders:
        _t.join(5)

    def _nested():
        with _BH.slow_work("ai"):
            with _BH.slow_work("live-sheet"):
                _bh["nested_in_use"] = _BH.snapshot()["in_use"]

    _t5 = _thr06.Thread(target=_nested, name="AnyIO worker thread 5")
    _t5.start()
    _t5.join(5)
    _bh["after"] = _BH.snapshot()["in_use"]
finally:
    _LC06._finished.pop("arch06-hit", None)
    if _saved_bh_env is None:
        os.environ.pop("SLOW_WORK_MAX_THREADS", None)
    else:
        os.environ["SLOW_WORK_MAX_THREADS"] = _saved_bh_env

check(_bh.get("third") == (503, "5") and _bh.get("background") == "ran" and _bh.get("after") == 0,
      f"ARCH-R11-06: when SLOW_WORK_MAX_THREADS pool threads are in slow work the next one gets 503 at once; background threads are never refused {_bh}")
check(_bh.get("chat") == "busy" and _bh.get("chat_counts_restored"),
      "... an AI chat refused by the bulkhead gives its per-user / total in-flight counts back")
check(_bh.get("live_hit") == {"ok": 1} and _bh.get("live_miss") == "busy" and _bh.get("live_not_stuck"),
      "... a cached live sheet is still served; a new build is refused as BuildBusy (503) without leaving a stuck flight")
check(_bh.get("nested_in_use") == 1, "... nested slow sections on one thread (AI chat -> live sheet) take one slot, not two")
_upl06 = read("backend/routers/upload.py")
_rde06 = read("backend/routers/rmw_data_export_router.py")
check('with slow_work("thumbnail"):' in _upl06 and 'with slow_work("export"):' in _rde06
      and "configure_threadpool()" in read("backend/main.py"),
      "... thumbnails, exports (incl. PDF renders) take the bulkhead; THREADPOOL_SIZE is applied at startup")

# ----- ARCH-R11-03: realtime is host-local - a second host is detected and logged (round 11, part 13) -----
import asyncio as _aio03  # noqa: E402
import logging as _log03  # noqa: E402

import utils.cache as _UC03  # noqa: E402
import utils.notification_bus as _NB03  # noqa: E402


class _FakeRedis03:
    def __init__(self, others):
        self.keys = {k: "1" for k in others}

    async def set(self, key, value, ex=None):
        self.keys[key] = value

    async def scan_iter(self, match=None, count=None):
        prefix = (match or "*").rstrip("*")
        for key in list(self.keys):
            if key.startswith(prefix):
                yield key.encode("utf-8")


class _Grab03(_log03.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


_grab03 = _Grab03()
_NB03.logger.addHandler(_grab03)
_saved03 = (_UC03._client, os.environ.get("BACKEND_HOST_COUNT"))
_r03 = {}
try:
    _prefix03 = f"rmw:realtime-hosts:{_NB03._scope_digest()}:"
    _bus03 = _NB03.LocalNotificationBus()
    _UC03._client = lambda: _FakeRedis03([])
    _r03["alone"] = _aio03.run(_bus03.check_other_hosts())
    _UC03._client = lambda: _FakeRedis03([_prefix03 + "other-droplet"])
    _r03["two"] = _aio03.run(_bus03.check_other_hosts())
    _r03["status"] = _bus03.status().get("otherHosts")
    _r03["again"] = _aio03.run(_bus03.check_other_hosts())       # rate-limited: still one log line
    _r03["lines"] = sum("REALTIME IS HOST-LOCAL" in line for line in _grab03.lines)
    _UC03._client = lambda: None
    _r03["no_redis"] = _aio03.run(_bus03.check_other_hosts())

    class _Boom03:
        async def set(self, *a, **k):
            raise ConnectionError("redis down")

    _UC03._client = lambda: _Boom03()
    _r03["redis_down"] = _aio03.run(_bus03.check_other_hosts())
    os.environ["BACKEND_HOST_COUNT"] = "2"
    _r03["declared"] = _NB03.declared_host_count()
finally:
    _NB03.logger.removeHandler(_grab03)
    _UC03._client = _saved03[0]
    if _saved03[1] is None:
        os.environ.pop("BACKEND_HOST_COUNT", None)
    else:
        os.environ["BACKEND_HOST_COUNT"] = _saved03[1]

check(_r03.get("alone") == 0 and _r03.get("two") == 1 and _r03.get("status") == 1 and _r03.get("lines") == 1,
      f"ARCH-R11-03: a second backend host announcing itself in Redis is detected and logged once (REALTIME IS HOST-LOCAL) {_r03}")
check(_r03.get("no_redis") == 0 and _r03.get("redis_down") == 0 and _r03.get("declared") == 2,
      "... without Redis (or with Redis down) the check is a quiet no-op; BACKEND_HOST_COUNT > 1 is honoured")
_nb03 = read("backend/utils/notification_bus.py")
check("await self.check_other_hosts()" in _nb03 and _nb03.count("await self.check_other_hosts()") == 2
      and "One backend host only (round 11, ARCH-R11-03)" in read("SETUP.md"),
      "... checked at start and on every heartbeat; the single-host limit is documented in SETUP.md")

# ----- Regression (2026-12-02, Admin Queue ERR-JA9TW4 / ERR-PKU4PE): mark-delivered / mark-read 500 -----
import routers.groups_router as _GR_tz  # noqa: E402
from datetime import datetime as _dt_tz, timedelta as _td_tz, timezone as _tz_tz  # noqa: E402


class _FakeQueryTz:
    def __init__(self, joined):
        self.joined = joined
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    def filter(self, *args, **kwargs):
        return self

    def outerjoin(self, *args, **kwargs):
        return self

    def scalar(self):
        return self.joined

    def all(self):
        return []

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self


class _FakeDbTz:
    def __init__(self, joined):
        self.query = _FakeQueryTz(joined)


_tz_ok = {}
for _label, _joined in (("aware", _dt_tz.now(_tz_tz.utc) - _td_tz(days=1)),
                        ("naive", _dt_tz.utcnow() - _td_tz(days=1)), ("none", None)):
    try:
        _GR_tz._group_messages_needing_receipt(_FakeDbTz(_joined), 1, 2, mark_seen=True)
        _tz_ok[_label] = True
    except TypeError as exc:
        _tz_ok[_label] = str(exc)
check(all(v is True for v in _tz_ok.values()),
      f"Regression: a timestamptz joined_at (aware) no longer crashes mark-delivered / mark-read with TypeError {_tz_ok}")

# ----- Slow requests from the Admin Queue (2026-12-02): all-users, it-tools/tools -----
import models_new as _M_slow  # noqa: E402
from sqlalchemy import select as _select_slow  # noqa: E402
from sqlalchemy.dialects import postgresql as _pg_slow  # noqa: E402
import utils.avatar_urls as _AV_slow  # noqa: E402
import utils.tool_renewal_service as _TRS_slow  # noqa: E402

_user_sql = str(_select_slow(_M_slow.User).compile(dialect=_pg_slow.dialect()))
check("users.avatar_key" in _user_sql and "users.avatar," not in _user_sql and "users.avatar \n" not in _user_sql
      and not _user_sql.rstrip().endswith("users.avatar"),
      "Slow all-users: query(User) no longer loads the base64 avatar column (deferred; 2.7 MB for two photos)")


class _U_slow:
    def __init__(self, key):
        self.avatar_key = key


_k_slow = "0123456789abcdef0123456789abcdef"
check(_AV_slow.user_avatar_url(_U_slow(_k_slow)) == "/api/avatars/" + _k_slow
      and _AV_slow.user_avatar_url(_U_slow(None)) is None and _AV_slow.user_avatar_url(None) is None
      and _AV_slow.user_avatar_url(_U_slow("../etc")) is None,
      "... photo links come from users.avatar_key (no load of the photo itself)")
_avatar_reads = [rel for rel in ("backend/routers/reports_router.py", "backend/routers/generation_records_router.py",
                                 "backend/routers/generation_projects_router.py", "backend/routers/generation_collections_router.py",
                                 "backend/providers/chatgpt/queries.py", "backend/providers/claude/queries.py")
                 if _re.search(r"avatar_url\((getattr\()?\w+(\.avatar|, \"avatar\")", read(rel))]
check(not _avatar_reads, f"... no list serializer reads user.avatar any more {_avatar_reads}")


class _C_slow:
    def __init__(self, cid, enabled):
        self.id, self.credit_enabled, self.renewal_type = cid, enabled, "monthly"


check(_TRS_slow.credit_usage_many(None, [_C_slow(1, False), _C_slow(2, True)], {}) == {1: None, 2: None},
      "Slow it-tools/tools: credit_usage_many - accounts without credits or a rate are None, no query")
check("credit_usage_many(" in read("backend/routers/it_tools_router.py")
      and "usage=usage_by_credential_id.get(credential.id)" in read("backend/routers/it_tools_router.py"),
      "... GET /tools sums every company account's credits in ONE grouped query (was one per account)")

# @@NEXT@@
print("\nround 11 checks passed")
