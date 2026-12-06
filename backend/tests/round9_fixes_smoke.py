"""Round 9 fixes (audit/round9/AUDIT_REPORT_ROUND9.md, fix-plan order). Grows with each fix.

Run from backend/:  python tests/round9_fixes_smoke.py
"""

import os
import secrets
import sys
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
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


import auth  # noqa: E402
import database_config  # noqa: E402
from models_new import Base, RevokedSession, User  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, RevokedSession.__table__])
S = sessionmaker(bind=engine, expire_on_commit=False)
with S() as s:
    s.add(User(id=1, email="a@example.com", name="A", hashed_password="x", is_active=True, is_deleted=False))
    s.commit()


def _test_db():
    db = S()
    try:
        yield db
    finally:
        db.close()


database_config.get_operational_db = _test_db  # persist_session_revocation imports it at call time

# ======================= #1 SEC-B1-11: anonymous logout can't grow the revocation stores ===========
from routers import auth_router  # noqa: E402

app = FastAPI()
app.include_router(auth_router.router)
client = TestClient(app)


def revoked_rows():
    with S() as s:
        return s.query(RevokedSession).count()


auth.REVOKED_SESSION_STORE.clear()
for _ in range(200):
    r = client.post("/api/auth/logout", headers={"X-Session-Id": secrets.token_urlsafe(48)})
    assert r.status_code == 200, r.text
check(len(auth.REVOKED_SESSION_STORE) == 0, "200 anonymous logouts with random tokens add nothing to the in-memory store")
check(revoked_rows() == 0, "... and no revoked_sessions rows")
forged = auth.create_session_token(1)[:-6] + "AAAAAA"
client.post("/api/auth/logout", headers={"X-Session-Id": forged})
check(revoked_rows() == 0 and not auth.REVOKED_SESSION_STORE, "a token with a broken signature is not stored either")
r = client.post("/api/auth/logout", headers={"X-Session-Id": "x" * 9000})
check(r.status_code in (200, 431) and revoked_rows() == 0, "an oversized header value is not stored")

real = auth.create_session_token(1)
with S() as s:
    check(auth.resolve_session_user(real, s).id == 1, "a real session works before logout")
r = client.post("/api/auth/logout", headers={"X-Session-Id": real})
check(r.status_code == 200 and revoked_rows() == 1, "logging out a real session still writes the durable revocation (SEC-041)")
auth.SESSION_STORE.clear()
auth.REVOKED_SESSION_STORE.clear()
with S() as s:
    try:
        auth.resolve_session_user(real, s)
        refused = False
    except Exception as exc:  # HTTPException 401
        refused = getattr(exc, "status_code", None) == 401
check(refused, "... and that session stays refused after a restart")
check(auth.is_genuine_session_token(auth.create_session_token(1)) and not auth.is_genuine_session_token("abc")
      and not auth.is_genuine_session_token(None), "is_genuine_session_token accepts only server-signed tokens")

# ======================= #2 CHK-ALL-01: media capture routes take a concurrency slot ==============
import asyncio  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import httpx  # noqa: E402
from fastapi import Request  # noqa: E402

from utils import capture_guard as G  # noqa: E402

state = {"now": 0, "peak": 0}
lock = threading.Lock()


def media_app(seconds):
    a = FastAPI()

    @a.post("/api/providers/envato/capture/download-media")
    def media(payload: dict):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(seconds)
        with lock:
            state["now"] -= 1
        return {"success": True}

    @a.post("/api/providers/envato/capture/events")
    def events(payload: dict):
        return {"success": True}

    @a.post("/api/providers/envato/capture/health")
    def health():
        return {"success": True}

    a.add_middleware(G.CaptureRequestGuard)
    return a


GOOD_TOKEN = auth.create_session_token(1)


async def burst(a, n, extra=(), anon=0, session=True):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url="http://t") as ac:
        hdr = {"X-Session-Id": GOOD_TOKEN} if session else {}
        reqs = [ac.post("/api/providers/envato/capture/download-media", json={"media_base64": "QQ=="}, headers=hdr) for _ in range(n)]
        reqs += [ac.post("/api/providers/envato/capture/download-media", json={"media_base64": "QQ=="}) for _ in range(anon)]
        reqs += [ac.post(p, json={"events": []}) for p in extra]
        return await asyncio.gather(*reqs)


check(G.is_media_path("/api/providers/envato/capture/download-media") and G.is_media_path("/api/providers/flow/capture/assets/x1")
      and not G.is_media_path("/api/providers/flow/capture/assets/needed") and not G.is_media_path("/api/providers/envato/capture/events"),
      "media routes are recognised (download-media, audio, attachments, Flow assets) - events and assets/needed are not")
os.environ["CAPTURE_MEDIA_MAX_CONCURRENT"] = "2"
os.environ["CAPTURE_MEDIA_QUEUE_SECONDS"] = "5"
state.update(now=0, peak=0)
res = asyncio.run(burst(media_app(0.3), 6))
check(all(r.status_code == 200 for r in res) and state["peak"] == 2,
      f"6 parallel media pushes with 2 slots: all succeed (they queue), never more than 2 at once (peak {state['peak']})")
os.environ["CAPTURE_MEDIA_QUEUE_SECONDS"] = "1"
state.update(now=0, peak=0)
res = asyncio.run(burst(media_app(2.5), 4, extra=["/api/providers/envato/capture/events", "/api/providers/envato/capture/health"]))
codes = [r.status_code for r in res[:4]]
check(codes.count(200) == 2 and codes.count(503) == 2, f"pushes that wait too long get 503 + Retry-After (codes {codes})")
check(res[4].status_code == 200 and res[5].status_code == 200,
      "event batches (own gate) and health calls are not blocked by busy media slots")
# fix-check: anonymous media pushes have their own single slot - they can't block signed-in pushes
os.environ["CAPTURE_MEDIA_QUEUE_SECONDS"] = "1"
state.update(now=0, peak=0)
res = asyncio.run(burst(media_app(1.5), 2, anon=3))
signed, anon_codes = [r.status_code for r in res[:2]], [r.status_code for r in res[2:]]
check(signed == [200, 200], f"signed-in pushes still get their slots while anonymous ones pile up ({signed})")
check(anon_codes.count(200) == 1 and anon_codes.count(503) == 2, f"anonymous pushes share ONE slot ({anon_codes})")
check(not G._has_session_hint({"headers": [(b"authorization", b"x"), (b"x-session-id", b"made-up")]})
      and G._has_session_hint({"headers": [(b"cookie", f"theme=dark; session_id={GOOD_TOKEN}".encode())]}),
      "only a server-signed session counts as signed in (a made-up header goes to the anonymous lane)")


# fix-check: a slow (stalled) upload is cut off and frees its slot
async def slow_then_fast():
    os.environ["CAPTURE_MEDIA_IDLE_SECONDS"] = "5"
    os.environ["CAPTURE_MEDIA_QUEUE_SECONDS"] = "20"
    os.environ["CAPTURE_MEDIA_MAX_CONCURRENT"] = "1"
    a = media_app(0)

    async def stalled_body():
        yield b'{"media_base64": "'
        await asyncio.sleep(30)  # never finishes in time
        yield b'QQ=="}'

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url="http://t", timeout=60) as ac:
        hdr = {"X-Session-Id": GOOD_TOKEN, "content-type": "application/json"}
        slow = asyncio.create_task(ac.post("/api/providers/envato/capture/download-media", content=stalled_body(), headers=hdr))
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        fast = await ac.post("/api/providers/envato/capture/download-media", json={"media_base64": "QQ=="}, headers={"X-Session-Id": GOOD_TOKEN})
        waited = time.monotonic() - t0
        slow_resp = await slow
        return slow_resp.status_code, fast.status_code, waited


slow_code, fast_code, waited = asyncio.run(slow_then_fast())
check(slow_code == 408, f"a stalled upload is stopped with 408 instead of holding the slot forever ({slow_code})")
check(fast_code == 200 and waited < 15, f"the next real push gets the freed slot ({fast_code}, waited {waited:.1f}s)")
for k in ("CAPTURE_MEDIA_IDLE_SECONDS", "CAPTURE_MEDIA_QUEUE_SECONDS", "CAPTURE_MEDIA_MAX_CONCURRENT"):
    os.environ.pop(k, None)

# ======================= #3 SEC-B1-01: password-reset links are single-use everywhere =============
with S() as s:
    u = s.get(User, 1)
    u.hashed_password = auth.get_password_hash("Old-pass-123")
    s.commit()
    old_hash = u.hashed_password
link = auth.create_reset_token("a@example.com", old_hash)
r = client.post("/api/auth/reset-password", json={"token": link, "new_password": "New-pass-456"})
check(r.status_code == 200, f"a fresh reset link works ({r.status_code})")
r = client.post("/api/auth/reset-password", json={"token": link, "new_password": "Attacker-789"})
check(r.status_code == 400, f"the SAME link used again on the same worker is refused ({r.status_code})")
auth.RESET_TOKEN_STORE.clear()
auth.RESET_EMAIL_LATEST_DIGEST.clear()
r = client.post("/api/auth/reset-password", json={"token": link, "new_password": "Attacker-789"})
check(r.status_code == 400, "... and after a restart / on another worker (memory stores empty, no Redis)")
with S() as s:
    check(auth.verify_password("New-pass-456", s.get(User, 1).hashed_password), "the password set by the first use is kept")
older = auth.create_reset_token("a@example.com", old_hash)  # issued for the previous password
auth.RESET_TOKEN_STORE.clear()
auth.RESET_EMAIL_LATEST_DIGEST.clear()
r = client.post("/api/auth/reset-password", json={"token": older, "new_password": "Attacker-789"})
check(r.status_code == 400, "a link issued before the password changed is refused too")

# ======================= #4 PERF-B1-09: register is rate-limited before bcrypt / DB ===============
calls = {"hash": 0}
real_hash = auth_router.get_password_hash
auth_router.get_password_hash = lambda p: (calls.__setitem__("hash", calls["hash"] + 1), real_hash(p))[1]
auth_router._LOGIN_RATE_LIMIT_CACHE.clear()
body = {"email": "x@notcompany-mail.com", "password": "Pass-12345", "name": "XX", "position": "Exec", "department": "IT"}
codes = [client.post("/api/auth/register", json=body).status_code for _ in range(auth_router._REGISTER_RATE_LIMIT_ATTEMPTS)]
before = calls["hash"]
r = client.post("/api/auth/register", json=body)
check(r.status_code == 429, f"sign-up number {auth_router._REGISTER_RATE_LIMIT_ATTEMPTS + 1} from one IP gets 429 (earlier: {set(codes)})")
check(calls["hash"] == before, "... and the refused call never ran bcrypt")
auth_router.get_password_hash = real_hash
auth_router._LOGIN_RATE_LIMIT_CACHE.clear()

# ======================= #5 PERF-B1-06: login holds no DB transaction while checking the password ==
seen = {}
captured = {}


def _capturing_db():
    db = S()
    captured["db"] = db
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[auth_router.get_operational_db] = _capturing_db
real_verify = auth_router.verify_password


def spy_verify(plain, hashed):
    seen.setdefault("in_tx", []).append(captured["db"].in_transaction())
    return real_verify(plain, hashed)


auth_router.verify_password = spy_verify
r_bad = client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"})
r_ok = client.post("/api/auth/login", json={"email": "a@example.com", "password": "New-pass-456"})
auth_router.verify_password = real_verify
app.dependency_overrides.clear()
check(r_bad.status_code == 401, f"a wrong password still gets 401 ({r_bad.status_code})")
check(r_ok.status_code in (200, 403), f"the right password passes the check ({r_ok.status_code}; 403 = test email is not a company domain)")
check(seen.get("in_tx") == [False, False], f"no DB transaction (pooled connection) is held while bcrypt runs ({seen.get('in_tx')})")
auth_router._LOGIN_RATE_LIMIT_CACHE.clear()

# ======================= #7 REL-B6-02: the shared Redis client gives up instead of hanging ========
import socket  # noqa: E402

from utils import cache as cache_utils  # noqa: E402

hung = socket.socket()
hung.bind(("127.0.0.1", 0))
hung.listen(5)  # accepts the TCP connection, never answers - a "hung" Redis
port = hung.getsockname()[1]
os.environ["REDIS_SOCKET_TIMEOUT_SECONDS"] = "1"
t0 = time.monotonic()
result = asyncio.run(asyncio.wait_for(cache_utils.init_redis(f"redis://127.0.0.1:{port}/0"), timeout=20))
took = time.monotonic() - t0
check(result is None and cache_utils.redis_client is None and took < 10,
      f"a hung Redis makes init give up after the socket timeout ({took:.1f}s), caching disabled - no endless hang")
del os.environ["REDIS_SOCKET_TIMEOUT_SECONDS"]
hung.close()
cache_src = (BACKEND_DIR / "utils" / "cache.py").read_text(encoding="utf-8")
check("socket_timeout=timeout" in cache_src and "socket_connect_timeout=timeout" in cache_src,
      "the client is built with connect and read timeouts")

# ======================= #8 SEC-B1-09: reject-user can't switch off the super admin ==============
from models_new import NotificationOutbox, UserApprovalRequest, UserFeatureAccess, UserRole  # noqa: E402
from routers import admin_router  # noqa: E402
from services.role_service import SUPER_ADMIN_ROLE  # noqa: E402
from utils import permissions  # noqa: E402

Base.metadata.create_all(bind=engine, tables=[UserRole.__table__, UserApprovalRequest.__table__, UserFeatureAccess.__table__, NotificationOutbox.__table__])
with S() as s:
    s.add_all([User(id=10, email="boss@ritzmediaworld.com", name="Boss", hashed_password="x", is_active=True, is_deleted=False),
               User(id=11, email="emp@ritzmediaworld.com", name="Emp", hashed_password="x", is_active=True, is_deleted=False),
               User(id=12, email="admin2@ritzmediaworld.com", name="Admin2", hashed_password="x", is_active=True, is_deleted=False, is_admin=True)])
    s.add(UserRole(user_id=10, role=SUPER_ADMIN_ROLE))
    s.commit()
admin_app = FastAPI()
admin_app.include_router(admin_router.router)
admin_app.dependency_overrides[permissions.require_admin] = lambda: S().get(User, 12)
admin_app.dependency_overrides[admin_router.get_operational_db] = _test_db
ac = TestClient(admin_app)
prefix = admin_router.router.prefix
emp_token = auth.create_session_token(11)
r = ac.post(f"{prefix}/reject-user/10", json={"reason": "test reason"})
with S() as s:
    boss_active = s.get(User, 10).is_active
check(r.status_code == 403 and boss_active, f"rejecting the super admin is refused ({r.status_code}) and the account stays active")
r = ac.post(f"{prefix}/reject-user/11", json={"reason": "not needed"})
with S() as s:
    emp = s.get(User, 11)
    check(r.status_code == 200 and emp.is_active is False, "rejecting a normal user still works")
    try:
        auth.resolve_session_user(emp_token, s)
        still_valid = True
    except Exception:
        still_valid = False
check(not still_valid, "... and the rejected user's existing sessions stop working")
# fix-check: the second path - rejecting a stale signup request of the super admin
with S() as s:
    s.add(UserApprovalRequest(user_id=10, request_type="signup", status="pending"))
    s.commit()
    boss_req = s.query(UserApprovalRequest).filter_by(user_id=10, status="pending").one().id
r = ac.post(f"{prefix}/requests/{boss_req}/review", json={"approve": False, "notes": "stale"})
with S() as s:
    check(r.status_code == 403 and s.get(User, 10).is_active, f"rejecting the super admin's stale signup request is refused too ({r.status_code})")
# restoring access closes the pending signup request
with S() as s:
    s.add(UserApprovalRequest(user_id=11, request_type="signup", status="pending"))
    s.commit()
r = ac.post(f"{prefix}/activate-user/11")
with S() as s:
    check(r.status_code == 200 and s.query(UserApprovalRequest).filter_by(user_id=11, status="pending").count() == 0,
          "restoring login access closes the user's pending signup request (can't be rejected later)")

# ======================= #11 SEC-B2-06: push-endpoint allow-list can't be tricked ================
from urllib3.util import parse_url  # noqa: E402

from routers import tasks_router as T  # noqa: E402

bs = chr(92)
tricks = [
    "https://evil.com" + bs + "@fcm.googleapis.com/fcm/send/abc",
    "https://evil.com@fcm.googleapis.com/fcm/send/abc",
    "https://fcm.googleapis.com@evil.com/x",
    "https://user:pw@fcm.googleapis.com/fcm/send/abc",
    "https://fcm.googleapis.com /x",
    "https://fcm.googleapis.com\t.evil.com/x",
    "http://fcm.googleapis.com/fcm/send/abc",
    "https://evil.com/fcm.googleapis.com",
    "https://fcm.googleapis.com.evil.com/x",
]
check(parse_url(tricks[0]).host == "evil.com", "(the original bypass really targets evil.com for the HTTP stack)")
for bad in tricks:
    check(not T._is_allowed_push_endpoint(bad), f"refused: {bad!r}")
for good in ["https://fcm.googleapis.com/fcm/send/dXk:APA91b-abc_DEF",
             "https://updates.push.services.mozilla.com/wpush/v2/gAAAAAB",
             "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB%2bx",
             "https://web.push.apple.com/QH0_abc-123"]:
    check(T._is_allowed_push_endpoint(good), f"real push endpoint still accepted: {good.split('/')[2]}")
os.environ.setdefault("WEB_PUSH_VAPID_PUBLIC_KEY", "x")
sent = []
real_webpush = T.webpush
T.webpush = lambda **kw: sent.append(kw)
real_enabled = T.web_push_enabled
T.web_push_enabled = lambda: True
ok, status, _reason = T._send_single_web_push(tricks[0], "k", "a", "{}")
T.webpush, T.web_push_enabled = real_webpush, real_enabled
check(not ok and status == 410 and not sent, "a bad endpoint stored before the fix is refused at send time (410 -> the row is deleted)")

# ======================= #10 SEC-B2-04: a stage approver can't give the FINAL approval ============
from datetime import datetime, timedelta  # noqa: E402

from fastapi import HTTPException  # noqa: E402

from models_new import Task, TaskStage, TaskStageAssignee, TaskStageStatus, TaskStatus  # noqa: E402

wf_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=wf_engine)
wdb = sessionmaker(bind=wf_engine)()


async def _no_cache(*_a, **_k):
    return None


T.invalidate_task_lane_b_cache = _no_cache
T.notification_dispatcher.enqueue = lambda *_a, **_k: True


def wf_user(name, position="Employee"):
    u = User(email=f"{name.lower()}@ritzmediaworld.com", name=name, hashed_password="x", is_active=True,
             is_deleted=False, is_admin=False, position=position, department="Content")
    wdb.add(u)
    wdb.commit()
    return u


w_creator, w_worker, w_stage_approver = wf_user("WCreator"), wf_user("WWorker"), wf_user("WApprover")


def final_pending_task():
    task = Task(title="Final", creator_id=w_creator.id, status=TaskStatus.SUBMITTED, to_department="Content",
                task_number=f"W-F-{secrets.token_hex(3)}", workflow_enabled=True, final_approval_required=True,
                metadata_json={T.WORKFLOW_FINAL_PENDING_META_KEY: True})
    wdb.add(task)
    wdb.flush()
    stage = TaskStage(task_id=task.id, stage_order=1, title="Draft", status=TaskStageStatus.COMPLETED.value,
                      approval_required=True, approval_mode="all", is_final_stage=True,
                      started_at=datetime.utcnow() - timedelta(hours=2), submitted_at=datetime.utcnow() - timedelta(hours=1))
    wdb.add(stage)
    wdb.flush()
    wdb.add(TaskStageAssignee(stage_id=stage.id, user_id=w_worker.id, role="assignee", is_active=True))
    wdb.add(TaskStageAssignee(stage_id=stage.id, user_id=w_stage_approver.id, role="approver", is_active=True))
    task.current_stage_id = stage.id  # still points at the last stage while final approval is pending
    task.current_stage_order = 1
    wdb.commit()
    return task


def approve_as(task, who):
    try:
        T.approve_task(task.id, T.TaskActionPayload(comments="ok"), db=wdb, current_user=who)
        return 200
    except HTTPException as exc:
        wdb.rollback()
        return exc.status_code


t1 = final_pending_task()
check(T.task_is_ready_for_approval(t1), "(scenario: all stages done, final approval pending, current_stage_id still on the last stage)")
check(approve_as(t1, w_stage_approver) == 403, "the last stage's designated approver is refused the FINAL approval")
check(approve_as(final_pending_task(), w_creator) != 403, "the task creator can still give the final approval")
t3 = final_pending_task()
stage3 = wdb.query(TaskStage).filter_by(task_id=t3.id).one()
try:
    T.request_stage_improvement(t3.id, stage3.id, T.TaskActionPayload(comments="redo"), db=wdb, current_user=w_stage_approver)
    imp_code = 200
except HTTPException as exc:
    wdb.rollback()
    imp_code = exc.status_code
check(imp_code == 403, f"... and can't send it back for revision at the final step either (fix-check) ({imp_code})")

# ======================= SEC-B2-01 + BUG-B2-12: HOD/SPOC act only on their own department's tasks ==
def dept_user(name, department, position="HOD"):
    u = User(email=f"{name.lower()}@ritzmediaworld.com", name=name, hashed_password="x", is_active=True,
             is_deleted=False, is_admin=False, position=position, department=department)
    wdb.add(u)
    wdb.commit()
    return u


hod_other, hod_own = dept_user("HodDesign", "Design"), dept_user("HodContent", "Content")
check("hod" in T.role_set(hod_other), "(scenario: 'HOD' in the position gives the hod role)")


def content_workflow_task():
    task = Task(title="Dept", creator_id=w_creator.id, status=TaskStatus.SUBMITTED, to_department="Content",
                from_department="Content", task_number=f"W-D-{secrets.token_hex(3)}", workflow_enabled=True, metadata_json={})
    wdb.add(task)
    wdb.flush()
    stage = TaskStage(task_id=task.id, stage_order=1, title="Draft", status=TaskStageStatus.ACTIVE.value,
                      approval_required=True, approval_mode="all", is_final_stage=True)
    wdb.add(stage)
    wdb.flush()
    wdb.add(TaskStageAssignee(stage_id=stage.id, user_id=w_worker.id, role="assignee", is_active=True))
    wdb.commit()
    return task, stage


def status_of_call(fn, *args, **kw):
    try:
        fn(*args, **kw)
        return 200
    except HTTPException as exc:
        wdb.rollback()
        return exc.status_code


task_d, stage_d = content_workflow_task()
upd = T.TaskStageUpdatePayload(title="Hijacked", assignee_ids=[hod_other.id])
check(status_of_call(T.update_task_stage, task_d.id, stage_d.id, upd, db=wdb, current_user=hod_other) == 403,
      "an HOD of another department can't rewrite this department's workflow stages (SEC-B2-01)")
check(status_of_call(T.update_task_stage, task_d.id, stage_d.id, T.TaskStageUpdatePayload(title="Renamed"), db=wdb,
                     current_user=hod_own) != 403, "the task's own-department HOD still can")
plain = Task(title="Plain", creator_id=w_creator.id, status=TaskStatus.SUBMITTED, to_department="Content",
             from_department="Content", task_number=f"P-{secrets.token_hex(3)}", metadata_json={})
wdb.add(plain)
wdb.commit()
check("forward" not in T.compute_available_actions(plain, hod_other, wdb),
      "... and doesn't get the Forward button")
check("forward" in T.compute_available_actions(plain, hod_own, wdb),
      "the own-department HOD keeps the Forward button")
check(status_of_call(T.forward_task, plain.id, T.TaskForwardPayload(to_user_ids=[hod_other.id]), db=wdb,
                     current_user=hod_other) == 403, "an HOD of another department can't forward this task out of review (BUG-B2-12)")
check(status_of_call(T.forward_task, plain.id, T.TaskForwardPayload(to_user_ids=[w_worker.id]), db=wdb,
                     current_user=hod_own) == 200, "... and the own-department HOD can forward it")
check(status_of_call(T.forward_task, task_d.id, T.TaskForwardPayload(to_user_ids=[w_worker.id]), db=wdb,
                     current_user=hod_own) == 400, "a workflow task can't be forwarded (its stages would stay active) - fix-check")
locked_task, locked_stage = content_workflow_task()
locked_task.task_edit_locked = True
wdb.commit()
check(status_of_call(T.update_task_stage, locked_task.id, locked_stage.id, T.TaskStageUpdatePayload(title="x"), db=wdb,
                     current_user=hod_own) == 400, "stage edits respect the task's edit lock - fix-check")

# ======================= #14 BUG-B1-02: huge images get a cached 413, not a 500 or a huge decode ===
import io  # noqa: E402
import struct  # noqa: E402
import zlib  # noqa: E402

from PIL import Image  # noqa: E402

from routers import upload as U  # noqa: E402


def png_header_only(w, h):
    """A tiny file whose header claims w x h pixels (what an attacker uploads)."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00")) + chunk(b"IEND", b"")


def thumb_status(data):
    try:
        U._generate_image_thumbnail_bytes(data, 320)
        return 200
    except HTTPException as exc:
        return exc.status_code
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__


check(thumb_status(png_header_only(30000, 30000)) == 413, "a decompression-bomb image (900 MP) answers 413, not 500")
check(thumb_status(png_header_only(9000, 9000)) == 413, "an image just under Pillow's own limit (81 MP) is refused from its header - no ~0.5 GB decode")
buf = io.BytesIO()
Image.new("RGB", (1600, 1200), (200, 30, 30)).save(buf, format="JPEG")
out = U._generate_image_thumbnail_bytes(buf.getvalue(), 320)
check(Image.open(io.BytesIO(out)).width <= 320, "a normal photo still gets its thumbnail")
buf = io.BytesIO()
Image.new("RGB", (8192, 5464), (20, 120, 200)).save(buf, format="JPEG", quality=60)  # 44.8 MP, e.g. Canon R5
out = U._generate_image_thumbnail_bytes(buf.getvalue(), 320)
check(Image.open(io.BytesIO(out)).width <= 320, "a full-size 45 MP camera JPEG still gets its thumbnail (fix-check regression)")
check("if exc.status_code in (413, 415):\n            _remember_thumbnail_failure(cache_key, exc)"
      in (BACKEND_DIR / "routers" / "upload.py").read_text(encoding="utf-8"),
      "413 is one of the cached thumbnail failures (not retried on every view)")

# ======================= #17 PERF-B1-01: downloads stream in 1 MB chunks, not 1 KB ==============
from botocore.response import StreamingBody  # noqa: E402

payload_bytes = os.urandom(50 * 1024 * 1024)
closed = {"v": False}


class _Body(StreamingBody):
    def close(self):
        closed["v"] = True
        super().close()


class _FakeR2:
    def get_object(self, Bucket, Key):
        return {"Body": _Body(io.BytesIO(payload_bytes), len(payload_bytes)), "ContentType": "video/mp4",
                "ContentLength": len(payload_bytes)}


saved = (U._build_r2_client, U._is_r2_configured, U._env)
U._build_r2_client, U._is_r2_configured, U._env = (lambda: _FakeR2()), (lambda: True), (lambda name, *a: "bucket")
dl_app = FastAPI()
dl_app.include_router(U.router)
dl_app.dependency_overrides[U.get_current_user] = lambda: S().get(User, 1)
t0 = time.monotonic()
r = TestClient(dl_app).get("/api/files/download", params={"path": "task-attachments/2026/clip.mp4", "filename": "clip.mp4"})
took = time.monotonic() - t0
U._build_r2_client, U._is_r2_configured, U._env = saved
check(r.status_code == 200 and r.content == payload_bytes, "a 50 MB download arrives complete and byte-identical")
check(r.headers.get("content-length") == str(len(payload_bytes)), "Content-Length is sent (browsers show progress)")
check(took < 8, f"50 MB streams in {took:.1f}s (the audit measured 22.8 s with 1 KB chunks)")
check(closed["v"], "the R2 body is closed after streaming")

# ======================= #21 BUG-V5-01 + LEAK-B6-20: 422 handler (real main.app handler) =========
import contextlib  # noqa: E402

from pydantic import BaseModel, field_validator  # noqa: E402

import main  # noqa: E402


class _Body(BaseModel):
    password: str

    @field_validator("password")
    @classmethod
    def _strong(cls, v):
        if v == "Secret-Pass-123":
            raise ValueError("passwords do not match")
        return v


v_app = FastAPI()
v_app.add_exception_handler(main.RequestValidationError, main.validation_exception_handler)


@v_app.post("/v")
def _v(body: _Body):
    return {"ok": True}


log = io.StringIO()
with contextlib.redirect_stdout(log):
    r = TestClient(v_app, raise_server_exceptions=False).post("/v", json={"password": "Secret-Pass-123"})
check(r.status_code == 422 and isinstance(r.json()["detail"], list), f"a custom-validator failure is a JSON 422, not a 500 ({r.status_code})")
check("passwords do not match" in r.text, "... with its message for the client")
check("Secret-Pass-123" not in log.getvalue() and "422 validation error" in log.getvalue(), "the rejected value is NOT written to the server log")
r = TestClient(v_app).post("/v", json={})
check(r.status_code == 422, "a missing field is still a normal 422")

# ======================= #6 REL-B4-02: one bad capture event no longer fails the whole batch ======
import importlib.util  # noqa: E402

from sqlalchemy import event as sa_event  # noqa: E402
from sqlalchemy.exc import DataError  # noqa: E402

from models_new import ITPortalTool  # noqa: E402
from providers.freepik.models import FreepikCaptureEvent, FreepikGeneration  # noqa: E402
from providers.freepik.schemas import CaptureEventIn, CaptureEventsRequest  # noqa: E402
import providers.freepik.router as freepik_router  # noqa: E402

cap_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=cap_engine)
CapS = sessionmaker(autocommit=False, autoflush=False, bind=cap_engine)
with CapS() as s:
    cap_user = User(email="cap@ritzmediaworld.com", name="Cap", hashed_password="x", is_active=True, is_deleted=False)
    cap_tool = ITPortalTool(name="Freepik", slug="freepik", website_url="https://www.freepik.com", is_active=True)
    s.add_all([cap_user, cap_tool])
    s.commit()
    s.refresh(cap_user)
    s.refresh(cap_tool)
    s.expunge_all()


@sa_event.listens_for(CapS, "before_flush")
def _poison(session, _ctx, _inst):
    # What Postgres does for an int4 overflow / a NUL byte in JSONB: the INSERT fails.
    for obj in session.new:
        if isinstance(obj, FreepikCaptureEvent) and obj.client_event_id.startswith("poison"):
            raise DataError("INSERT INTO freepik_capture_events ...", {}, Exception("integer out of range"))


def batch(prefix):
    evs = [CaptureEventIn(event_type="search_query", client_event_id=f"{prefix}-{i}", payload={"query": f"cat {i}"}) for i in range(3)]
    evs.append(CaptureEventIn(event_type="search_query", client_event_id=f"poison-{prefix}", payload={"query": "x"}))
    evs += [CaptureEventIn(event_type="search_query", client_event_id=f"{prefix}-{i}", payload={"query": f"dog {i}"}) for i in range(3, 6)]
    return CaptureEventsRequest(events=evs)


def run_capture(module, prefix):
    saved_fns = (module.resolve_freepik_tool, module.resolve_freepik_actor, module.resolve_freepik_credential)
    module.resolve_freepik_tool = lambda _db: cap_tool
    module.resolve_freepik_actor = lambda **_kw: cap_user
    module.resolve_freepik_credential = lambda *_a, **_kw: None
    try:
        with CapS() as s:
            return module.capture_events(batch(prefix), request=None, db=s)
    finally:
        module.resolve_freepik_tool, module.resolve_freepik_actor, module.resolve_freepik_credential = saved_fns


res = run_capture(freepik_router, "new")
by_id = {r.client_event_id: r.status for r in res.results}
check(by_id.get("poison-new") == "rejected", "the poison event is answered 'rejected' (the extension drops it - queue unblocked)")
check([by_id.get(f"new-{i}") for i in range(6)] == ["created"] * 6, f"all 6 other events in the batch are created ({by_id})")
with CapS() as s:
    stored = s.query(FreepikCaptureEvent).filter(FreepikCaptureEvent.client_event_id.like("new-%")).count()
check(stored == 6, f"... and durably stored, incl. the 3 BEFORE the poison event in the same uncommitted chunk ({stored})")

# fix-check: a TRANSIENT DB error must fail the whole batch (retried), never 'reject' (dropped)
from sqlalchemy.exc import OperationalError  # noqa: E402


@sa_event.listens_for(CapS, "before_flush")
def _transient(session, _ctx, _inst):
    for obj in session.new:
        if isinstance(obj, FreepikCaptureEvent) and obj.client_event_id.startswith("blip"):
            raise OperationalError("INSERT ...", {}, Exception("server closed the connection unexpectedly"))


blip_batch = CaptureEventsRequest(events=[
    CaptureEventIn(event_type="search_query", client_event_id="blip-1", payload={"query": "x"}),
    CaptureEventIn(event_type="search_query", client_event_id="after-blip", payload={"query": "y"}),
])
saved_fns = (freepik_router.resolve_freepik_tool, freepik_router.resolve_freepik_actor, freepik_router.resolve_freepik_credential)
freepik_router.resolve_freepik_tool = lambda _db: cap_tool
freepik_router.resolve_freepik_actor = lambda **_kw: cap_user
freepik_router.resolve_freepik_credential = lambda *_a, **_kw: None
try:
    with CapS() as s:
        freepik_router.capture_events(blip_batch, request=None, db=s)
    blip_raised = False
except OperationalError:
    blip_raised = True
finally:
    freepik_router.resolve_freepik_tool, freepik_router.resolve_freepik_actor, freepik_router.resolve_freepik_credential = saved_fns
check(blip_raised, "a lost DB connection fails the whole batch (500 -> the extension retries it), nothing answered 'rejected'")
from utils.db_errors import is_transient_db_error  # noqa: E402

check(is_transient_db_error(OperationalError("x", {}, Exception("timeout")))
      and not is_transient_db_error(DataError("x", {}, Exception("int out of range"))),
      "transient vs bad-data errors are told apart")

old_path = ROOT / "audit" / "baseline" / "files" / "backend" / "providers" / "freepik" / "router.py"
spec = importlib.util.spec_from_file_location("freepik_router_before_round9", old_path)
old_router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old_router)
try:
    run_capture(old_router, "old")
    old_failed = False
except Exception:
    old_failed = True
check(old_failed, "(negative check: the same batch through the pre-round-9 router fails as a whole)")
for p in ("elevenlabs", "envato", "epidemicsound", "flow", "freepik", "grammarly_docs", "heygen", "higgsfield", "splice", "suno"):
    src = (BACKEND_DIR / "providers" / p / "router.py").read_text(encoding="utf-8")
    check("with db.begin_nested():\n                outcome = ingest_capture_event(" in src and "rejecting this event only" in src,
          f"{p}: each capture event is isolated in its own savepoint")

# ======================= SEC-B3-08: Kling ledger sync only touches accounts the reporter uses =====
from datetime import date  # noqa: E402

from models_new import GenerationRecord, ITPortalToolAudit, ITPortalToolCredential, ITPortalToolUsageEvent  # noqa: E402
from routers import it_tools_router as ITR  # noqa: E402
from utils.credential_crypto import encrypt_secret  # noqa: E402
from utils.kling_trade_credits import apply_kling_trade_rows  # noqa: E402

with CapS() as s:
    kling = ITPortalTool(name="Kling", slug="kling", website_url="https://kling.ai", is_active=True)
    s.add(kling)
    s.flush()
    acct = ITPortalToolCredential(tool_id=kling.id, scope="company", login_identifier_encrypted=encrypt_secret("kling-a@company.test"))
    s.add(acct)
    s.flush()
    outsider = User(email="outsider@ritzmediaworld.com", name="Outsider", hashed_password="x", is_active=True, is_deleted=False)
    owner = User(email="owner@ritzmediaworld.com", name="Owner", hashed_password="x", is_active=True, is_deleted=False)
    s.add_all([outsider, owner])
    s.flush()
    ev = ITPortalToolUsageEvent(tool_id=kling.id, credential_id=acct.id, user_id=owner.id, event_type="generate_click",
                                event_date=date.today(), status="captured", credits_burned=25.0)
    s.add(ev)
    s.flush()
    rec = GenerationRecord(provider="kling", provider_task_id="325850000000001", owner_user_id=owner.id,
                           credits_burned=25.0, source_usage_event_id=ev.id)
    s.add(rec)
    s.commit()
    kling_id, acct_id, outsider_id, owner_id, rec_id = kling.id, acct.id, outsider.id, owner.id, rec.id
forged = [{"taskId": "325850000000001", "amount": -100, "type": "consume"}]  # claims 1 credit instead of 25
with CapS() as s:
    summary = apply_kling_trade_rows(s, forged, actor_id=outsider_id, tool_id=kling_id,
                                     may_update=ITR._kling_ledger_permission(s, s.get(ITPortalTool, kling_id), s.get(User, outsider_id)))
    s.commit()
    check(summary["notAllowed"] == 1 and summary["corrected"] == 0 and s.get(GenerationRecord, rec_id).credits_burned == 25.0,
          "a workplace-tools user who never launched that Kling account can't rewrite its generation's credits")
with CapS() as s:
    s.add(ITPortalToolAudit(action="tool_launched", tool_id=kling_id, actor_id=owner_id, credential_id=acct_id))
    s.commit()
    real = [{"taskId": "325850000000001", "amount": -2400, "type": "consume"}]
    summary = apply_kling_trade_rows(s, real, actor_id=owner_id, tool_id=kling_id,
                                     may_update=ITR._kling_ledger_permission(s, s.get(ITPortalTool, kling_id), s.get(User, owner_id)))
    s.commit()
    check(summary["corrected"] == 1 and s.get(GenerationRecord, rec_id).credits_burned == 24.0,
          "the person actually using that account (launched it) still syncs the real ledger value")
with CapS() as s:
    admin = User(email="adm@ritzmediaworld.com", name="Adm", hashed_password="x", is_active=True, is_deleted=False, is_admin=True)
    s.add(admin)
    s.flush()
    s.add(UserRole(user_id=admin.id, role="admin"))
    s.commit()
    s.refresh(admin)
    check(ITR._kling_ledger_permission(s, s.get(ITPortalTool, kling_id), admin) is None, "admins are not restricted (no filter)")
    check(ITR._kling_ledger_permission(s, s.get(ITPortalTool, kling_id), s.get(User, outsider_id)) is not None,
          "a normal user always gets the account filter")

# ======================= SEC-B3-02 (fix-check): the provider-account-id path needs the same proof ==
from types import SimpleNamespace  # noqa: E402

import utils.tool_balance as TB  # noqa: E402

saved_tb = (TB.resolve_balance_account, TB.record_tool_balance, ITR._resolve_usage_event_credential)
company_acct = SimpleNamespace(id=4242, linked_credential_id=None)
my_acct = SimpleNamespace(id=1111, linked_credential_id=None)
recorded = []
TB.resolve_balance_account = lambda db, **kw: (company_acct, "account")  # matched from a client-sent wallet/workspace id
TB.record_tool_balance = lambda db, **kw: (recorded.append(kw["credential"].id) or None, True)


class _NoCommitDB:
    def commit(self):
        pass


ITR._resolve_usage_event_credential = lambda db, **kw: my_acct  # the caller's own account is a different one
out = ITR._store_reported_balance(_NoCommitDB(), tool=SimpleNamespace(id=5), user=SimpleNamespace(id=7),
                                  explicit_credential_id=None, parsed={"externalAccountId": "victim-wallet"}, scope="ACCOUNT")
check(out.get("skipped") == ITR.BALANCE_ACCOUNT_SKIPPED and not recorded,
      "naming another company account by its provider id (wallet / workspace / Suno user id) is refused too")
ITR._resolve_usage_event_credential = lambda db, **kw: company_acct  # it IS their own / launched account
saved_ser = TB.serialize_snapshot
TB.serialize_snapshot = lambda s: None
out = ITR._store_reported_balance(_NoCommitDB(), tool=SimpleNamespace(id=5), user=SimpleNamespace(id=7),
                                  explicit_credential_id=None, parsed={"externalAccountId": "my-wallet"}, scope="ACCOUNT")
check(recorded == [4242] and out.get("credentialId") == 4242, "... while the owner's own account is still updated")
TB.resolve_balance_account, TB.record_tool_balance, ITR._resolve_usage_event_credential = saved_tb
TB.serialize_snapshot = saved_ser

# ======================= SEC-B3-01: OTP / magic-link / TOTP follow the seat holder and assignment ==
from types import SimpleNamespace  # noqa: E402

fake_tool = SimpleNamespace(id=77, name="SeatTool", slug="seattool", metadata_json={})
me = SimpleNamespace(id=500)
state_seat = {"holder": None, "assigned": True}
saved_itr = {k: getattr(ITR, k) for k in ("_find_extension_tool", "_tool_uses_extension_autofill", "_decode_ticket",
                                          "_single_seat_lock_holder_id", "_resolve_tool_credential")}
ITR._find_extension_tool = lambda db, payload: fake_tool
ITR._tool_uses_extension_autofill = lambda tool, **kw: True
ITR._decode_ticket = lambda t: {"kind": "extension_autofill", "userId": 500, "toolId": 77}
ITR._single_seat_lock_holder_id = lambda tool: state_seat["holder"]
ITR._resolve_tool_credential = lambda db, tool_id, user_id: (SimpleNamespace(id=1) if state_seat["assigned"] else None)


def code_of(fn):
    try:
        fn()
        return 200
    except HTTPException as exc:
        return exc.status_code
    except Exception:  # past the gate (no real mailbox / TOTP secret in this test) = allowed
        return "past-gate"


otp_call = lambda: ITR._resolve_extension_otp_mailbox(None, SimpleNamespace(extension_ticket="t", tool_slug="seattool"), me)  # noqa: E731
totp_call = lambda: ITR.get_extension_totp(SimpleNamespace(extension_ticket="t", tool_slug="seattool"), current_user=me, db=None)  # noqa: E731
state_seat.update(holder=999, assigned=True)
check(code_of(otp_call) == 409 and code_of(totp_call) == 409,
      "while someone else holds the single seat, OTP and TOTP are refused (409) even with a valid launch ticket")
state_seat.update(holder=None, assigned=False)
check(code_of(otp_call) == 403 and code_of(totp_call) == 403, "an unassigned user gets no OTP / TOTP (403)")
state_seat.update(holder=500, assigned=True)
check(code_of(otp_call) != 409 and code_of(otp_call) != 403, "the seat holder who is assigned still gets past the gate")
for k, v in saved_itr.items():
    setattr(ITR, k, v)
itr_src = (BACKEND_DIR / "routers" / "it_tools_router.py").read_text(encoding="utf-8")
check(itr_src.count("_ensure_seat_and_assignment(db, tool, current_user)") == 3,
      "OTP, magic-link and TOTP routes all use the same seat + assignment gate")

# ======================= dashboard fixes: guard checks (behaviour tested by npm run smoke:render
# and audit/round9/tmp_frontend_checks/presets.mjs) =================================================
import re  # noqa: E402

SRC = ROOT / "my-dashboard" / "src"
js_files = [p for p in SRC.rglob("*") if p.suffix in (".js", ".jsx")]
# #18 BUG-F4-02 (+ BUG-F3-05): Cancel on a prompt must never be turned into an empty answer
bad = [str(p.relative_to(SRC)) for p in js_files
       if re.search(r"showPrompt\([^;]*?\)\)\s*\?\?\s*''", p.read_text(encoding="utf-8"), re.S)]
check(not bad, f"no `(await showPrompt(...)) ?? ''` left - Cancel/Esc can't run the action ({bad})")
for rel in ("components/leftsidebar/compofleftsidebar/tracking/TrackingPanel.jsx",
            "components/leftsidebar/compofleftsidebar/inbox/InboxPanel.jsx",
            "components/leftsidebar/compofleftsidebar/adminqueue/AdminRequestPanel.jsx",
            "components/leftsidebar/compofleftsidebar/adminqueue/AdminPasswordTab.jsx",
            "components/leftsidebar/compofleftsidebar/adminqueue/AdminLoginTab.jsx"):
    check("=== null) return;" in (SRC / rel).read_text(encoding="utf-8"), f"{rel.rsplit('/', 1)[-1]} returns on a cancelled prompt")
# #16 BUG-F1-01: error boundaries are wired
main_jsx = (SRC / "main.jsx").read_text(encoding="utf-8")
app_jsx = (SRC / "App.jsx").read_text(encoding="utf-8")
check("<AppErrorBoundary>" in main_jsx and "<AppErrorBoundary compact resetKey=" in app_jsx and "<DashboardErrorBoundary>" in app_jsx,
      "an error boundary wraps the whole app and the dashboard route")
# #19 BUG-F5-02/03: no UTC date slicing left in the reports module
utc = [str(p.relative_to(SRC)) for p in (SRC / "components" / "reports").rglob("*.js*")
       if "toISOString().slice(0, 10)" in p.read_text(encoding="utf-8")]
check(not utc, f"report dates use the local calendar day, not UTC ({utc})")
# #20 BUG-F5-07: failed live sections are reported, and block save/export
rb = (SRC / "components" / "reports" / "reportBuilder" / "ReportBuilder.jsx").read_text(encoding="utf-8")
check("catch { failures.push(api); }" in rb and "Not saved:" in rb and "Not exported:" in rb,
      "Report Builder records failed sections, warns on generate, refuses to save/export them as 'No data'")

print("\nall round 9 checks passed")
