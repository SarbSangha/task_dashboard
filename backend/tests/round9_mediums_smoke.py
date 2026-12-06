"""Round 9 - the medium findings (audit/round9/AUDIT_REPORT_ROUND9.md fix plan, after the top 24).
Grows with each fix.  Run from backend/:  python tests/round9_mediums_smoke.py
"""

import os
import sys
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
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from models_new import Base, ChatMessageReadReceipt, DirectMessage, User  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
S = sessionmaker(bind=engine, expire_on_commit=False)


def mk_user(name, **kw):
    with S() as s:
        u = User(email=f"{name.lower()}@ritzmediaworld.com", name=name, hashed_password="x", is_active=True,
                 is_deleted=False, **kw)
        s.add(u)
        s.commit()
        return u


# ======================= PERF-B2-01: DM receipts only touch messages that still need one ============
from routers import direct_messages_router as DM  # noqa: E402

DM.notification_dispatcher.enqueue = lambda *_a, **_k: True
alice, bob = mk_user("Alice"), mk_user("Bob")
with S() as s:
    s.add_all([DirectMessage(sender_id=alice.id, recipient_id=bob.id, message=f"m{i}",
                             created_at=datetime.utcnow() - timedelta(minutes=50 - i)) for i in range(40)])
    s.commit()
with S() as s:
    r1 = DM.mark_direct_messages_delivered(alice.id, db=s, current_user=s.get(User, bob.id))
check(r1["markedCount"] == 40, f"first open marks all 40 delivered ({r1})")
with S() as s:
    pending = DM._direct_messages_needing_receipt(s, alice.id, bob.id, mark_seen=False)
    r2 = DM.mark_direct_messages_delivered(alice.id, db=s, current_user=s.get(User, bob.id))
check(pending == [] and r2["markedCount"] == 0, "re-opening the chat loads 0 message ids (was: the whole history every time)")
with S() as s:
    s.add(DirectMessage(sender_id=alice.id, recipient_id=bob.id, message="new one"))
    s.commit()
    check(DM._direct_messages_needing_receipt(s, alice.id, bob.id, mark_seen=False) != [], "a new message is picked up")
with S() as s:
    r3 = DM.mark_direct_messages_read(alice.id, db=s, current_user=s.get(User, bob.id))
check(r3["markedCount"] == 41, f"mark-read still marks every unseen message ({r3})")
with S() as s:
    check(DM._direct_messages_needing_receipt(s, alice.id, bob.id, mark_seen=True) == [], "... and then nothing is left to mark")
    check(s.query(ChatMessageReadReceipt).filter_by(message_scope="direct", user_id=bob.id).count() == 41,
          "one receipt per message, no duplicates")

# ======================= PERF-F3-02: typing events don't refetch the whole chat index =============
gmp = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx").read_text(encoding="utf-8")
typing_block = gmp.split("if (payload.eventType === 'chat_typing') {", 1)[1].split("return;", 1)[0]
check("IndexRefresh" not in typing_block and "updateRemoteTyping(" in typing_block,
      "a typing event updates the local typing state only - no group/DM index refetch per keystroke")

# ======================= SEC-B1-02: approved email changes are normalised and unique ================
from models_new import UserApprovalRequest  # noqa: E402
from routers import admin_router as ADM  # noqa: E402

ADM.push_admin_realtime_event = lambda *a, **k: None
admin = mk_user("Admin2", is_admin=True)


def approve_profile(user_id, email):
    with S() as s:  # one request row per user + type (unique) - reused like the app does
        req = s.query(UserApprovalRequest).filter_by(user_id=user_id, request_type="profile_update").first()
        if req is None:
            req = UserApprovalRequest(user_id=user_id, request_type="profile_update")
            s.add(req)
        req.status, req.payload_json = "pending", {"email": email, "name": "Renamed"}
        s.commit()
        rid = req.id
    with S() as s:
        try:
            ADM.review_request(rid, ADM.ReviewPayload(approve=True, notes=None), current_user=s.get(User, admin.id), db=s)
            return 200
        except HTTPException as exc:
            return exc.status_code


check(approve_profile(bob.id, "  Bob2@RitzMediaWorld.COM ") == 200, "a normal email change is approved")
with S() as s:
    check(s.get(User, bob.id).email == "bob2@ritzmediaworld.com", "... stored trimmed and lower-cased (login lower-cases too)")
check(approve_profile(bob.id, "ALICE@ritzmediaworld.com") == 409, "an email another account already uses (other case) is refused - no second account")
check(approve_profile(bob.id, "bob@gmail.com") == 400, "a non-company email is refused, as at signup")
with S() as s:
    check(s.get(User, bob.id).email == "bob2@ritzmediaworld.com", "refused changes leave the email as it was")

# ======================= SEC-B2-08 + SEC-B2-02: notification sockets are bounded and re-checked ======
import asyncio  # noqa: E402

from routers import tasks_router as T  # noqa: E402


class FakeWS:
    def __init__(self):
        self.closed_with = None

    async def accept(self, subprotocol=None):
        pass

    async def close(self, code=1000):
        self.closed_with = code


async def open_many(hub, user_id, n):
    socks = [FakeWS() for _ in range(n)]
    results = [await hub.connect(user_id, ws) for ws in socks]
    return socks, results


hub = T.NotificationHub()
socks, results = asyncio.run(open_many(hub, 42, 25))
check(all(results) and len(hub.connections[42]) == 20, "one user keeps at most 20 sockets (NOTIFICATION_WS_MAX_PER_USER)")
check([w.closed_with for w in socks[:5]] == [4409] * 5 and all(w.closed_with is None for w in socks[5:]),
      "a newer tab closes the OLDEST sockets (4409) - real new tabs always connect")
os.environ["NOTIFICATION_WS_MAX_TOTAL"] = "100"
hub2 = T.NotificationHub()
asyncio.run(open_many(hub2, 1, 20))
for uid in range(2, 7):
    asyncio.run(open_many(hub2, uid, 20))
extra = FakeWS()
ok_extra = asyncio.run(hub2.connect(99, extra))
check(not ok_extra and extra.closed_with == 1013 and hub2.connection_count() == 100,
      "the worker-wide cap refuses further sockets with 1013 (try again later)")
del os.environ["NOTIFICATION_WS_MAX_TOTAL"]
hub.disconnect(42, socks[-1])
check(socks[-1] not in hub.connections[42], "disconnect still removes a socket")

# SEC-B2-02: a revoked session is dropped from an OPEN socket
from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402

session_state = {"valid": True}
saved_verify, saved_keep, saved_env = T.verify_session_token, T.NOTIFICATION_WS_KEEPALIVE_SECONDS, T._ws_int_env


def fake_verify(token, db):
    if not session_state["valid"]:
        raise HTTPException(status_code=401, detail="Session revoked")
    return 7


T.verify_session_token = fake_verify
T.NOTIFICATION_WS_KEEPALIVE_SECONDS = 0.2
T._ws_int_env = lambda name, default, minimum: 0 if name == "NOTIFICATION_WS_RECHECK_SECONDS" else saved_env(name, default, minimum)
T.OperationalSessionLocal = lambda: type("D", (), {"close": lambda self: None})()
closed_code = None
try:
    with TestClient(main.app).websocket_connect("/api/tasks/ws/notifications", subprotocols=["rmw-session", "rmw-token.abc"]) as ws:
        ws.receive_text()  # a keepalive pong: the session is valid, the socket is open
        session_state["valid"] = False  # user logs out / is deactivated elsewhere
        for _ in range(20):
            ws.receive_text()
except WebSocketDisconnect as exc:
    closed_code = exc.code
finally:
    T.verify_session_token, T.NOTIFICATION_WS_KEEPALIVE_SECONDS, T._ws_int_env = saved_verify, saved_keep, saved_env
check(closed_code == 4401, f"after logout/revoke the open notification socket is closed with 4401 ({closed_code})")

# ======================= SEC-B6-24: the RMW AI chat body is capped before it is parsed ==============
from utils import capture_guard as G  # noqa: E402


def chunks(total, size=256 * 1024):
    sent = 0
    while sent < total:
        n = min(size, total - sent)
        sent += n
        yield b"x" * n


api = TestClient(main.app)
r = api.post("/api/assistant/chat", content=chunks(3 * 1024 * 1024), headers={"content-type": "application/json"})
check(r.status_code == 413, f"a 3 MB chat body is refused (413) before it is parsed ({r.status_code})")
r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "How many Kling credits are left?"}]})
check(r.status_code in (401, 403), f"a normal chat request passes the size guard (then needs login: {r.status_code})")
from routers import assistant_router as AR  # noqa: E402

try:
    AR.ChatRequest(messages=[{"role": "user", "content": "x"}] * 201)
    too_many = False
except Exception:
    too_many = True
check(too_many and G.other_body_limit("/api/assistant/chat") == 2 * 1024 * 1024, "at most 200 turns; 2 MB body limit on /api/assistant/")
chat_jsx = (ROOT / "my-dashboard/src/components/aiAssistant/ChatWindow.jsx").read_text(encoding="utf-8")
check(".slice(-20);" in chat_jsx, "the dashboard sends only the last 20 turns (all the server uses)")

# ======================= PERF-B2-07: web-push subscriptions per user are capped ====================
from types import SimpleNamespace  # noqa: E402

from models_new import WebPushSubscription  # noqa: E402

T.web_push_enabled = lambda: True
T.OperationalSessionLocal = S
pusher = mk_user("Pusher")
with S() as s:
    for i in range(30):  # e.g. a script registering endless subscriptions
        sub = T.WebPushSubscriptionUpsertPayload(subscription={
            "endpoint": f"https://fcm.googleapis.com/fcm/send/tok{i}", "keys": {"p256dh": "k", "auth": "a"}})
        T.subscribe_web_push(sub, request=SimpleNamespace(headers={}), db=s, current_user=s.get(User, pusher.id))
with S() as s:
    active = s.query(WebPushSubscription).filter_by(user_id=pusher.id, is_active=True).all()
    check(len(active) == 10, f"a user keeps at most 10 active push subscriptions ({len(active)})")
    check({a.endpoint for a in active} == {f"https://fcm.googleapis.com/fcm/send/tok{i}" for i in range(20, 30)},
          "... the 10 most recent ones (a new browser always works)")
with S() as s:
    for i in range(10):
        s.add(WebPushSubscription(user_id=pusher.id, endpoint=f"https://fcm.googleapis.com/legacy/{i}", p256dh="k", auth="a",
                                  is_active=True))
    s.commit()
check(len(T._load_web_push_targets(pusher.id)) == 10, "a push fans out to at most 10 subscriptions even with old rows in the table")

# ======================= SEC-B5-07: report / reset emails verify the mail server's certificate ======
import ssl  # noqa: E402

from utils import report_email as RE  # noqa: E402

ctx = RE.smtp_tls_context()
check(ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname, "SMTP TLS checks the certificate and host name")
os.environ["SMTP_TLS_VERIFY"] = "false"
check(RE.smtp_tls_context().verify_mode == ssl.CERT_NONE, "SMTP_TLS_VERIFY=false is an explicit escape hatch")
del os.environ["SMTP_TLS_VERIFY"]
import inspect  # noqa: E402

src = inspect.getsource(RE)
check("server.starttls(context=tls)" in src and "context=tls) as server" in src,
      "both report-mail paths (STARTTLS and implicit TLS) pass the verifying context")
auth_src = (BACKEND_DIR / "routers" / "auth_router.py").read_text(encoding="utf-8")
check("context=smtp_tls_context()" in auth_src and "starttls(context=smtp_tls_context())" in auth_src,
      "the password-reset mailer uses the same verifying context")

# ======================= PERF-B5-01: prompt reports load each avatar once, not per prompt row =======
from routers import reports_router as RR  # noqa: E402

with S() as s:
    face = s.get(User, alice.id)
    face.avatar = "data:image/webp;base64," + "A" * 20000
    s.commit()
    avatars = RR._avatars_for(s, [alice.id, alice.id, bob.id, None])
check(set(avatars) == {alice.id, bob.id} and avatars[alice.id].startswith("data:image/webp"),
      "one avatar per distinct person")
rr_src = (BACKEND_DIR / "routers" / "reports_router.py").read_text(encoding="utf-8")
chat_fn = rr_src.split("def _chat_prompt_rows(", 1)[1].split("\ndef ", 1)[0]
check("User.avatar" not in chat_fn and "_avatars_for(db" in chat_fn,
      "prompt rows no longer carry a copy of the avatar each (up to 30,000 rows)")

# ======================= SEC-B1-05: self-signup can't pick roles ==================================
check("requested_roles = []" in auth_src and "strip_privileged_roles(user_data.roles" not in auth_src,
      "self-signup grants no roles (hod/spoc/faculty can't be self-assigned through the API)")

# ======================= BUG-F3-06: task chat gets the NEWEST comments ============================
from models_new import Task, TaskComment, TaskStatus  # noqa: E402

with S() as s:
    tk = Task(title="Chatty", creator_id=alice.id, status=TaskStatus.ASSIGNED, to_department="Content", task_number="C-1",
              metadata_json={})
    s.add(tk)
    s.flush()
    base = datetime.utcnow() - timedelta(hours=2)
    s.add_all([TaskComment(task_id=tk.id, user_id=alice.id, comment=f"c{i}", created_at=base + timedelta(minutes=i))
               for i in range(1, 61)])
    s.commit()
    tk_id = tk.id
with S() as s:
    newest = T.get_comments(tk_id, page=1, page_size=40, include_history=False, include_seen_by=False, include_total=False,
                            latest=True, db=s, current_user=s.get(User, alice.id))["comments"]
    oldest = T.get_comments(tk_id, page=1, page_size=40, include_history=False, include_seen_by=False, include_total=False,
                            latest=False, db=s, current_user=s.get(User, alice.id))["comments"]
check([c["comment"] for c in newest] == [f"c{i}" for i in range(21, 61)],
      "latest=true returns the newest 40 comments, oldest first (c21..c60) - a just-sent comment shows")
check([c["comment"] for c in oldest] == [f"c{i}" for i in range(1, 41)], "the old paging (latest=false) is unchanged")
tcp = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/TaskChatPanel.jsx").read_text(encoding="utf-8")
check("latest: true," in tcp, "the task chat asks for the newest comments")

# ======================= BUG-F1-09: big folders download via POST (no 414 on long URLs) ============
import io  # noqa: E402
import zipfile  # noqa: E402

from botocore.response import StreamingBody  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from routers import upload as U  # noqa: E402
U._require_file_access = lambda *a, **k: None  # round 9 SEC-B1-04: access rules are tested in round9_file_access_smoke


class _FakeR2:
    size = None

    def head_object(self, Bucket, Key):
        return {"ContentLength": self.size if self.size is not None else len(f"content of {Key}".encode())}

    def get_object(self, Bucket, Key):
        data = f"content of {Key}".encode()
        return {"Body": StreamingBody(io.BytesIO(data), len(data)), "ContentLength": len(data)}


saved_u = (U._build_r2_client, U._is_r2_configured, U._env)
U._build_r2_client, U._is_r2_configured, U._env = (lambda: _FakeR2()), (lambda: True), (lambda name, *a: "bucket")
fapp = FastAPI()
fapp.include_router(U.router)
fapp.dependency_overrides[U.get_current_user] = lambda: SimpleNamespace(id=1)
items = [{"path": f"task-attachments/2026/folder/sub/file-{i:03d}.png", "relativePath": f"Shoot/sub/file-{i:03d}.png"} for i in range(120)]
r = TestClient(fapp).post("/api/files/download-folder", json={"name": "Shoot", "items": items})
U._build_r2_client, U._is_r2_configured, U._env = saved_u
names = zipfile.ZipFile(io.BytesIO(r.content)).namelist() if r.status_code == 200 else []
check(r.status_code == 200 and len(names) == 120, f"a 120-file folder downloads via POST as one ZIP ({r.status_code}, {len(names)} entries)")
check(TestClient(fapp).post("/api/files/download-folder", json={"name": "x", "items": items * 5}).status_code == 422,
      "more than 500 files is refused, as before")
# PERF-B1-11: the archive streams (built as it is sent); an over-size folder still gets a clean 413 up front
check(zipfile.ZipFile(io.BytesIO(r.content)).read(names[0]).startswith(b"content of"), "the streamed ZIP is valid and complete")
_FakeR2.size = U.FOLDER_ZIP_MAX_BYTES  # each file at the cap -> total over it
U._build_r2_client, U._is_r2_configured, U._env = (lambda: _FakeR2()), (lambda: True), (lambda name, *a: "bucket")
r_big = TestClient(fapp).post("/api/files/download-folder", json={"name": "Big", "items": items[:3]})
U._build_r2_client, U._is_r2_configured, U._env = saved_u
_FakeR2.size = None
check(r_big.status_code == 413, f"an over-size folder is refused with 413 BEFORE any data is streamed ({r_big.status_code})")
gallery = (ROOT / "my-dashboard/src/components/common/chat/ChatAttachmentGallery.jsx").read_text(encoding="utf-8")
check(gallery.count("onClick={(event) => handleFolderDownloadClick(event, folderGroup)}") == 2 and "MAX_FOLDER_GET_URL" in gallery,
      "both folder Download buttons switch to POST when the link would be too long")

# ======================= PERF-B5-06: report-library exports hold no DB connection while rendering ===
from models_new import SavedReport  # noqa: E402
from routers import report_distribution_router as RD  # noqa: E402

render_tx = []
current_db = {}


def fake_export(definition, fmt, html_snapshot=None):
    render_tx.append(current_db["s"].in_transaction())
    return b"%PDF-1.4 fake", "application/pdf", "pdf"


saved_export = RD.export_report
RD.export_report = fake_export
try:
    with S() as s:
        current_db["s"] = s
        adm = s.get(User, admin.id)
        rep = SavedReport(name="Monthly", definition_json={"blocks": []}, html_snapshot="<p>x</p>", owner_user_id=admin.id)
        s.add(rep)
        s.commit()
        s.get(User, admin.id).name  # the admin check has a transaction open, as in a real request
        r1 = RD.adhoc_export(RD.AdhocExportIn(definition={"blocks": []}, format="pdf"), db=s, current_user=adm)
        s.get(User, admin.id).name
        r2 = RD.export_saved_report(rep.id, format="pdf", db=s, current_user=s.get(User, admin.id))
finally:
    RD.export_report = saved_export
check(render_tx == [False, False], f"no transaction (pooled connection) is open during the PDF/PPTX render ({render_tx})")
check(r1.status_code == 200 and r2.status_code == 200 and r2.body.startswith(b"%PDF"), "both exports still return the file")

# ======================= PERF-B1-03: thumbnails - one generation per file, max 2 at once ============
import threading  # noqa: E402
import time  # noqa: E402

from botocore.exceptions import ClientError  # noqa: E402


class ThumbR2:
    def __init__(self):
        self.stored = set()
        self.lock = threading.Lock()

    def head_object(self, Bucket, Key):
        if Key.startswith("thumbnails/"):
            with self.lock:
                if Key not in self.stored:
                    raise ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
            return {"ContentLength": 10}
        return {"ContentLength": 1024}

    def generate_presigned_url(self, *_a, **_k):
        return "https://r2.example/thumb"

    def get_object(self, Bucket, Key):
        return {"ContentType": "image/png", "Body": io.BytesIO(b"png-bytes")}

    def put_object(self, Bucket, Key, **_k):
        with self.lock:
            self.stored.add(Key)


gen = {"now": 0, "peak": 0, "calls": 0}
glock = threading.Lock()


def slow_generate(_body, _width):
    with glock:
        gen["now"] += 1
        gen["calls"] += 1
        gen["peak"] = max(gen["peak"], gen["now"])
    time.sleep(0.4)
    with glock:
        gen["now"] -= 1
    return b"webp"


fake = ThumbR2()
saved_t = (U._build_r2_client, U._is_r2_configured, U._env, U._generate_image_thumbnail_bytes)
U._build_r2_client, U._is_r2_configured, U._env, U._generate_image_thumbnail_bytes = (lambda: fake), (lambda: True), (lambda n, *a: "b"), slow_generate
U._THUMBNAIL_FAILURES.clear()
codes = []


def hit(path):
    try:
        resp = U.thumbnail_file(request=None, url=None, path=path, width=360, _current_user=None)
        codes.append(resp.status_code)
    except HTTPException as exc:
        codes.append(exc.status_code)


threads = [threading.Thread(target=hit, args=("task-attachments/2026/same.png",)) for _ in range(6)]
[t.start() for t in threads]
[t.join() for t in threads]
check(gen["calls"] == 1 and all(c in (200, 307) for c in codes),
      f"6 simultaneous requests for the same new thumbnail generate it ONCE, the rest get the stored result ({gen['calls']} gen, {codes})")
gen.update(now=0, peak=0, calls=0)
codes.clear()
threads = [threading.Thread(target=hit, args=(f"task-attachments/2026/p{i}.png",)) for i in range(8)]
[t.start() for t in threads]
[t.join() for t in threads]
U._build_r2_client, U._is_r2_configured, U._env, U._generate_image_thumbnail_bytes = saved_t
check(gen["peak"] <= 2 and gen["calls"] + codes.count(503) == 8 and gen["calls"] >= 2
      and all(c in (200, 307, 503) for c in codes),
      f"8 different thumbnails: never more than 2 generated at once; the rest get a quick 503 retry instead of holding a "
      f"thread (round 11, BUG-R11-B1-03) (peak {gen['peak']}, generated {gen['calls']}, {codes})")

# ======================= PERF-ALL-01: unread counts scan a bounded window, not all history =========
carol = mk_user("Carol")
with S() as s:
    s.add(DirectMessage(sender_id=carol.id, recipient_id=bob.id, message="ancient", created_at=datetime.utcnow() - timedelta(days=100)))
    s.add(DirectMessage(sender_id=carol.id, recipient_id=bob.id, message="today"))
    s.commit()
with S() as s:
    counts = DM.get_direct_unread_counts(db=s, current_user=s.get(User, bob.id))["data"]
by_sender = {str(k): v for k, v in (counts.get("countsByUserId") or {}).items()}
check(by_sender.get(str(carol.id)) == 1, f"only unread messages inside the window count (the 100-day-old one doesn't) ({counts})")
grp_src = (BACKEND_DIR / "routers" / "groups_router.py").read_text(encoding="utf-8")
check("GroupChatMessage.created_at >= unread_window_start()" in grp_src, "the group unread counts use the same window")

# ======================= PERF-B5-05: ChatGPT account-usage export is bounded =======================
from datetime import date  # noqa: E402

from providers.chatgpt.models import ConversationPrompt, ConversationRecord, ConversationResponse  # noqa: E402
from utils.ai_report import chatgpt_accounts as CA  # noqa: E402

with S() as s:
    conv = ConversationRecord(provider="chatgpt", provider_conversation_id="conv-1", owner_user_id=alice.id, title="Chat")
    s.add(conv)
    s.flush()
    pr = ConversationPrompt(conversation_id=conv.id, prompt_text="Explain the plan", prompt_length=16,
                            prompt_timestamp=datetime.utcnow() - timedelta(hours=1))
    s.add(pr)
    s.flush()
    s.add(ConversationResponse(conversation_id=conv.id, prompt_id=pr.id, response_text="A" * 20000, response_length=20000,
                               response_status="completed"))
    s.commit()
with S() as s:
    try:
        CA.build_account_usage(s, start=date.today() - timedelta(days=400), end=date.today())
        refused = False
    except ValueError:
        refused = True
    data = CA.build_account_usage(s, start=date.today() - timedelta(days=1), end=date.today() + timedelta(days=1))
check(refused, "a period over 366 days is refused (the export no longer loads everything ever captured)")
check(len(data.rows) == 1 and data.rows[0].status == "Answered" and len(data.rows[0].response or "") <= CA.RESPONSE_CLIP,
      f"a normal export still works; the answer text is cut in SQL to {CA.RESPONSE_CLIP} chars")

# ======================= PERF-B5-09: report filter options are cached ==============================
built = {"n": 0}
saved_build = RR._build_report_filters
RR._build_report_filters = lambda db, user: (built.__setitem__("n", built["n"] + 1), {"success": True, "n": built["n"]})[1]
RR._REPORT_FILTERS_CACHE.update(at=0.0, data=None)
with S() as s:
    a1 = RR.report_filters(db=s, current_user=s.get(User, admin.id))
    a2 = RR.report_filters(db=s, current_user=s.get(User, admin.id))
    os.environ["REPORT_FILTERS_CACHE_SECONDS"] = "0"
    a3 = RR.report_filters(db=s, current_user=s.get(User, admin.id))
    del os.environ["REPORT_FILTERS_CACHE_SECONDS"]
RR._build_report_filters = saved_build
RR._REPORT_FILTERS_CACHE.update(at=0.0, data=None)
check(built["n"] == 2 and a1 == a2, "report page loads reuse the cached filter options (the full-table scans run once per 5 min)")
check(callable(RR._build_report_filters) and "departments = [" in rr_src.split("def _build_report_filters(", 1)[1][:400],
      "the original filter builder is unchanged behind the cache (it needs Postgres to run)")

# ======================= PERF-B5-11: task export releases the DB before building the workbook =====
import openpyxl  # noqa: E402

from models_new import TaskStatusHistory  # noqa: E402
from routers import task_report_router as TR  # noqa: E402

with S() as s:
    for i in range(3):
        t = Task(title=f"Export {i}", creator_id=alice.id, status=TaskStatus.ASSIGNED, to_department="Content",
                 task_number=f"EX-{i}", metadata_json={}, description="d", result_text="r")
        s.add(t)
        s.flush()
        s.add(TaskStatusHistory(task_id=t.id, status_from="pending", status_to="assigned", action="assign", user_id=alice.id))
    s.commit()
build_tx = []
real_wb = openpyxl.Workbook


def spy_workbook(*a, **k):
    build_tx.append(export_db["s"].in_transaction())
    return real_wb(*a, **k)


export_db = {}
openpyxl.Workbook = spy_workbook
try:
    with S() as s:
        export_db["s"] = s
        resp = TR.task_report_export(filters=TR.TaskReportFilters(start=None, end=None, date_field="created", q=None, status=None, priority=None, category=None, project=None, to_department=None, from_department=None, creator_id=None, assignee_id=None, deadline_state=None, has_result=None, stage=None), sort="newest", include_history=True, db=s,
                                     current_user=s.get(User, admin.id))
finally:
    openpyxl.Workbook = real_wb
wb = openpyxl.load_workbook(io.BytesIO(resp.body))
# Round 10 (PERF-B5-11): two workbooks now - the scratch Summary and the streaming export.
check(build_tx and not any(build_tx), f"no DB transaction is held while the export workbooks are built ({build_tx})")
check(wb.sheetnames == ["Summary", "Tasks", "Status history"] and wb["Status history"].max_row >= 4,
      f"the export still has every sheet and the status history ({wb.sheetnames})")

# ======================= BUG-B5-12: a Kling job recorded twice counts once everywhere ==============
from datetime import date as _date  # noqa: E402

from models_new import ITPortalTool, ITPortalToolUsageEvent  # noqa: E402
from utils.credit_report.dedupe import kling_duplicate_event_ids  # noqa: E402

with S() as s:
    kt = ITPortalTool(name="Kling", slug="kling", website_url="https://kling.ai", is_active=True)
    s.add(kt)
    s.flush()
    today = _date.today()
    starter = ITPortalToolUsageEvent(tool_id=kt.id, user_id=alice.id, event_type="generate_click", event_date=today,
                                     status="completed", credits_burned=25.0, generation_id="JOB-1", source="generate_intent")
    copy = ITPortalToolUsageEvent(tool_id=kt.id, user_id=bob.id, event_type="generate_click", event_date=today,
                                  status="completed", credits_burned=25.0, generation_id="JOB-1", source="asset_history_discovered")
    other = ITPortalToolUsageEvent(tool_id=kt.id, user_id=alice.id, event_type="generate_click", event_date=today,
                                   status="completed", credits_burned=10.0, generation_id="JOB-2", source="generate_intent")
    s.add_all([starter, copy, other])
    s.commit()
    ids = kling_duplicate_event_ids(s, today, today)
    check(ids == {copy.id}, f"the history-scan copy of a job recorded twice is the duplicate (Credit Report rule) ({ids})")
ui_src = (BACKEND_DIR / "utils" / "usage_intelligence" / "service.py").read_text(encoding="utf-8")
check("~ITPortalToolUsageEvent.id.in_(k_drop or {0})" in ui_src,  # round 9 lows: now drops + re-owns (BUG-B5-12)
      "Usage Intelligence leaves the duplicates out (credits, cost, generations count once)")
check(".filter(~ITPortalToolUsageEvent.id.in_(duplicate_ids or {0}))" in rr_src, "/reports/kling/accounts leaves them out too")

# ======================= REL-B6-03 + REL-B4-06 (safe_fetch): overall deadline, readable error pages ==
import gzip  # noqa: E402

import httpx  # noqa: E402

from utils import safe_fetch as SF  # noqa: E402

saved_sf = (SF._public_host, SF._peer_is_public, SF._fetch_deadline_seconds)
SF._public_host = lambda url: True
SF._peer_is_public = lambda response: True


def drip():
    for _ in range(50):
        time.sleep(0.2)
        yield b"x" * 10


def handler(request):
    if request.url.path == "/slow":
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=drip())
    if request.url.path == "/err":
        return httpx.Response(503, headers={"content-encoding": "gzip", "content-type": "text/html"},
                              content=gzip.compress(b"<h1>Service Unavailable</h1>"))
    return httpx.Response(200, headers={"content-type": "image/png"}, content=b"PNG" * 10)


http = httpx.Client(transport=httpx.MockTransport(handler))
SF._fetch_deadline_seconds = lambda: 0.6
t0 = time.monotonic()
try:
    SF.fetch_to_spool(http, "https://cdn.example/slow", timeout=30)
    slow_result = "finished"
except httpx.ReadTimeout:
    slow_result = "timeout"
took = time.monotonic() - t0
check(slow_result == "timeout" and took < 3, f"a slow-drip download is stopped by the overall deadline ({slow_result}, {took:.1f}s) - a transient error, not 'refused'")
try:
    SF.fetch_to_spool(http, "https://cdn.example/err", timeout=30)
    err = None
except httpx.HTTPStatusError as exc:
    err = exc
except Exception as exc:  # noqa: BLE001
    err = exc
check(isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 503,
      f"a gzip-compressed 503 error page keeps its HTTP status (was a DecodingError) ({type(err).__name__})")
check(b"Service Unavailable" in err.response.content or err.response.content[:2] == bytes([0x1F, 0x8B]),
      "... and its body is still readable")
spool, ctype, size = SF.fetch_to_spool(http, "https://cdn.example/ok.png", timeout=30)
check(size == 30 and ctype == "image/png", "a normal file still downloads")
spool.close()
SF._public_host, SF._peer_is_public, SF._fetch_deadline_seconds = saved_sf

# ======================= REL-B4-06: transient mirror failures are retried, not terminal =============
from providers.elevenlabs import asset_mirror as EM  # noqa: E402
from utils.mirror_errors import is_transient_mirror_error  # noqa: E402

saved_em = (EM._asset_url_candidates, EM._mirror_one_asset)
EM._asset_url_candidates = lambda g: ["https://cdn.example/a.mp3"]


def mirror_with(exc, age_hours=0):
    def boom(*a, **k):
        raise exc
    EM._mirror_one_asset = boom
    gen = SimpleNamespace(id=1, asset_mirror_status="pending", asset_mirror_attempted_at=None, asset_mirror_error=None,
                          mirrored_asset_key=None, created_at=datetime.utcnow() - timedelta(hours=age_hours))
    outcome = EM._mirror_generation(None, gen, http_client=None, r2_client=None)
    return outcome, gen.asset_mirror_status


req = httpx.Request("GET", "https://cdn.example/a.mp3")
o, st = mirror_with(httpx.ConnectTimeout("timed out", request=req))
check(o == "retry" and st == "pending", f"a timeout leaves the row pending - the next sweep retries it ({o}, {st})")
o, st = mirror_with(httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req)))
check(o == "retry" and st == "pending", "a 503 from the CDN is retried too")
o, st = mirror_with(httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req)))
check(o == "failed" and st == "failed", "a 404 (gone) is still a final failure")
o, st = mirror_with(httpx.ConnectTimeout("timed out", request=req), age_hours=7)
check(o == "failed" and st == "failed", "after the retry window (6 h after capture) a temporary error becomes final")
EM._asset_url_candidates, EM._mirror_one_asset = saved_em
check(not is_transient_mirror_error(SF.FetchRefused("host not allowed")) and is_transient_mirror_error(httpx.ReadTimeout("x")),
      "a refused target is permanent, a read timeout transient")
# fix-check batch 4: heygen wraps download errors in a scrubbed RuntimeError - judged by the real cause
from providers.heygen import asset_mirror as HGM  # noqa: E402

saved_hg = (HGM.fetch_to_spool, HGM.time.sleep, HGM._asset_url_candidates, getattr(HGM, "_thumbnail_url_candidates", None))


def heygen_with(exc):
    def boom(*a, **k):
        raise exc
    HGM.fetch_to_spool, HGM.time.sleep = boom, (lambda s: None)
    HGM._asset_url_candidates = lambda g: ["https://cdn.example/a.mp4"]
    if saved_hg[3] is not None:
        HGM._thumbnail_url_candidates = lambda g: []
    gen = SimpleNamespace(id=1, asset_mirror_status="pending", asset_mirror_attempted_at=None, asset_mirror_error=None,
                          mirrored_asset_key=None, mirrored_thumbnail_key=None, created_at=datetime.utcnow())
    return HGM._mirror_generation(None, gen, http_client=None, r2_client=None), gen


try:
    o, g = heygen_with(httpx.ConnectTimeout("timed out", request=req))
    check(o == "retry" and g.asset_mirror_status == "pending" and "a.mp4" not in (g.asset_mirror_error or ""),
          f"heygen: a timeout is retried too, and the stored error still hides the URL ({o}, {g.asset_mirror_error})")
    o, g = heygen_with(httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req)))
    check(o == "failed" and g.asset_mirror_status == "failed", "heygen: a 404 is still final")
finally:
    HGM.fetch_to_spool, HGM.time.sleep, HGM._asset_url_candidates = saved_hg[:3]
    if saved_hg[3] is not None:
        HGM._thumbnail_url_candidates = saved_hg[3]
for p in ("elevenlabs", "flow", "freepik", "heygen"):
    src = (BACKEND_DIR / "providers" / p / "asset_mirror.py").read_text(encoding="utf-8")
    check("is_transient_mirror_error(exc) and still_retryable(generation)" in src and "stats.get(outcome, 0) + 1" in src,
          f"{p} mirror retries temporary failures")

# ======================= BUG-B4-01: a mirror sweep never overwrites a newer write to the row ========
from providers.flow import asset_mirror as FM  # noqa: E402
from providers.flow.models import FlowGeneration  # noqa: E402

with S() as s:
    busy = FlowGeneration(provider=FM.PROVIDER, provider_creation_id="flow-c1", media_url="https://flow.example/v1.mp4", asset_mirror_status="pending")
    quiet = FlowGeneration(provider=FM.PROVIDER, provider_creation_id="flow-c2", media_url="https://flow.example/v2.mp4", asset_mirror_status="pending")
    s.add_all([busy, quiet])
    s.commit()
    busy_id, quiet_id = busy.id, quiet.id


def fake_mirror_one(http_client, r2_client, *, source_url, key_prefix):
    if source_url.endswith("v1.mp4"):
        with S() as other:  # an admin upload lands on this row while the sweep downloads
            row = other.get(FlowGeneration, busy_id)
            row.mirrored_asset_key, row.asset_mirror_status = "admin-upload/video.mp4", "mirrored"
            row.updated_at = datetime.utcnow() + timedelta(seconds=1)
            other.commit()
    return f"{key_prefix}.mp4"


saved_fm = (FM._mirror_one_asset, FM.r2_storage.is_configured, FM.r2_storage.build_client)
FM._mirror_one_asset = fake_mirror_one
FM.r2_storage.is_configured = lambda: True
FM.r2_storage.build_client = lambda: None
try:
    with S() as s:
        stats = FM.mirror_pending_generations(s, limit=10)
finally:
    FM._mirror_one_asset, FM.r2_storage.is_configured, FM.r2_storage.build_client = saved_fm
with S() as s:
    b, q = s.get(FlowGeneration, busy_id), s.get(FlowGeneration, quiet_id)
    check(b.mirrored_asset_key == "admin-upload/video.mp4" and b.asset_mirror_status == "mirrored",
          f"the admin upload that landed during the download is kept, not overwritten ({b.mirrored_asset_key})")
    check(q.asset_mirror_status == "mirrored" and (q.mirrored_asset_key or "").endswith(".mp4"),
          "an untouched row is still mirrored normally")
check(stats.get("superseded") == 1 and stats.get("mirrored") == 1, f"the sweep reports it ({stats})")

# ======================= PERF-B4-05: conversation search uses title / prompt / answer text ==========
from providers.chatgpt import queries as CQ  # noqa: E402

with S() as s:
    c2 = ConversationRecord(provider="chatgpt", provider_conversation_id="conv-budget", owner_user_id=alice.id, title="Budget plan Q3")
    s.add(c2)
    s.flush()
    p2 = ConversationPrompt(conversation_id=c2.id, prompt_text="how do I cook rice", prompt_length=18)
    s.add(p2)
    s.flush()
    s.add(ConversationResponse(conversation_id=c2.id, prompt_id=p2.id, response_text="Boil water... quarterly forecast", response_length=30))
    s.commit()
    found = {term: CQ._search_matching_conversation_ids(s, term) for term in ("budget", "cook", "forecast", "conv-budget", "x")}
check({"conv-budget"} <= found["budget"] and {"conv-budget"} <= found["cook"] and {"conv-budget"} <= found["forecast"],
      "search finds a conversation by its title, a prompt or an answer")
check("conv-budget" in found["conv-budget"] and found["x"] == set(), "id search still works; a 1-character search does nothing")
cq_src = (BACKEND_DIR / "providers" / "chatgpt" / "queries.py").read_text(encoding="utf-8")
fn = cq_src.split("def _search_matching_conversation_ids(", 1)[1].split("\ndef ", 1)[0]
check("cast(ConversationCaptureEvent.payload_json, Text)" not in fn and "statement_timeout" in fn,
      "no more casting every raw payload to text; the search has a statement timeout on Postgres")

# ======================= SEC-B1-06 + CHK-ALL-02: magic-link fetch checks recipient/time/scheme; IMAP timeout
from email.message import EmailMessage  # noqa: E402
from email.utils import format_datetime  # noqa: E402

from services import otp_mail_service as OMS  # noqa: E402


def mk_mail(to, link, minutes_ago, sender="noreply@tool.example"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, to, "Your sign-in link"
    m["Date"] = format_datetime(datetime.now().astimezone() - timedelta(minutes=minutes_ago))
    m.set_content(f"Click here: {link}")
    return m.as_bytes()


mails = [
    mk_mail("teamaccount@company.test", "https://tool.example/login?t=OLD", minutes_ago=4),     # before the launch
    mk_mail("other@company.test", "https://tool.example/login?t=OTHER", minutes_ago=0),         # someone else's
    mk_mail("teamaccount@company.test", "http://tool.example/login?t=PLAIN", minutes_ago=0),    # not https
    mk_mail("teamaccount@company.test", "https://tool.example/login?t=RIGHT", minutes_ago=0),
]
imap_args = {}


class FakeIMAP:
    def __init__(self, host, port, timeout=None):
        imap_args["timeout"] = timeout

    def login(self, *a):
        pass

    def select(self, *a):
        return "OK", [b"4"]

    def search(self, *a):
        return "OK", [b"1 2 3 4"]

    def fetch(self, msg_id, *_a):
        return "OK", [(b"x", mails[int(msg_id) - 1])]

    def uid(self, command, *args):
        # Round 11 (SEC-R11-B1-05): the magic-link fetch uses UID SEARCH / UID FETCH (headers
        # first, then the body of a matching candidate) like the OTP fetch - same mailbox.
        if command == "SEARCH":
            return self.search()
        raw = mails[int(args[0]) - 1]
        if "HEADER.FIELDS" in args[1]:
            return "OK", [(b"x", raw.split(b"\n\n", 1)[0] + b"\n\n")]
        return "OK", [(b"x", raw)]

    def logout(self):
        pass


saved_imap = OMS.imaplib.IMAP4_SSL
OMS.imaplib.IMAP4_SSL = FakeIMAP
try:
    launched = datetime.now(timezone.utc) - timedelta(minutes=1)
    link = OMS.fetch_auth_link_from_gmail("inbox@company.test", "pw", None, "tool.example", None, None, 300,
                                          "teamaccount@company.test", launched)
finally:
    OMS.imaplib.IMAP4_SSL = saved_imap
check(link == "https://tool.example/login?t=RIGHT",
      f"only the https link addressed to this login and sent after the launch is returned ({link})")
check(imap_args.get("timeout") and imap_args["timeout"] >= 5, "Gmail IMAP connections now have a socket timeout (CHK-ALL-02)")

# ======================= SEC-B3-05: a replayed colleague's job id can't overwrite or take their event
from database_config import get_operational_db  # noqa: E402
from models_new import ITPortalToolCredential  # noqa: E402
from routers import it_tools_router as ITR  # noqa: E402
from utils.credential_crypto import encrypt_secret  # noqa: E402

with S() as s:
    kling_tool = s.query(ITPortalTool).filter_by(slug="kling").first()
    kling_tool.launch_mode = "extension_autofill"
    acct_a = ITPortalToolCredential(tool_id=kling_tool.id, scope="company", login_identifier_encrypted=encrypt_secret("a@k.test"))
    acct_b = ITPortalToolCredential(tool_id=kling_tool.id, scope="company", login_identifier_encrypted=encrypt_secret("b@k.test"))
    s.add_all([acct_a, acct_b])
    s.commit()
    kling_id, acct_a_id, acct_b_id = kling_tool.id, acct_a.id, acct_b.id


def _db():
    d = S()
    try:
        yield d
    finally:
        d.close()


who = {"user": alice.id, "cred": acct_a_id}
saved_itr = (ITR._find_extension_tool, ITR._resolve_usage_event_actor, ITR.enforce_workplace_tools_access, ITR._resolve_usage_event_credential)
ITR._find_extension_tool = lambda db, payload: db.get(ITPortalTool, kling_id)
ITR._resolve_usage_event_actor = lambda **kw: kw["db"].get(User, who["user"])
ITR.enforce_workplace_tools_access = lambda user, db: None
ITR._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: db.get(ITPortalToolCredential, who["cred"]) if who["cred"] else None
main.app.dependency_overrides[get_operational_db] = _db
api2 = TestClient(main.app)


def report(prompt, gen="325852777700001", **extra):
    body = {
        "tool_slug": "kling", "hostname": "kling.ai", "usage_ticket": "t", "event_type": "generate_click",
        "status": "settled", "generation_id": gen, "source": "fetch_response", "credits_burned": 5, "prompt_text": prompt,
    }
    body.update(extra)
    return api2.post("/api/it-tools/extension/usage-event", json=body)


def event_for(gen):
    with S() as s_ev:
        rows = s_ev.query(ITPortalToolUsageEvent).filter_by(generation_id=gen).all()
        for r in rows:
            s_ev.expunge(r)
        return rows


_week_ago = datetime.now(timezone.utc) - timedelta(days=7)
try:
    report("warm-up", gen="325852777700999")  # see kling_ledger_credits_smoke: first call on single-connection SQLite
    r_a = report("alice's real prompt")
    r_a2 = report("alice's second prompt", gen="325852777700002")
    # 1) bob on a DIFFERENT account replays alice's job id -> only a duplicate reporter, gets only the id back
    who.update(user=bob.id, cred=acct_b_id)
    r_b = report("bob's forged prompt")
    # 2) bob with NO account (what a history scan sends) -> lifecycle only, never prompt / account / owner
    who.update(user=bob.id, cred=None)
    r_c = report("bob's second forged prompt", gen="325852777700002", source="asset_history_discovered",
                 metadata={"occurredAt": int(_week_ago.timestamp() * 1000)})
    # 3) the fix-check regression: a history scan (no account) records G1 first, then the real employee
    #    on the shared account reports it live -> the normal merge + ownership move happen again
    who.update(user=bob.id, cred=None)
    r_h = report(None, gen="325852777700777", status="submitted", source="asset_history_discovered", credits_burned=None)
    who.update(user=alice.id, cred=acct_a_id)
    r_e = report("employee prompt", gen="325852777700777", credits_burned=10)
finally:
    ITR._find_extension_tool, ITR._resolve_usage_event_actor, ITR.enforce_workplace_tools_access, ITR._resolve_usage_event_credential = saved_itr
    main.app.dependency_overrides.clear()
evs = event_for("325852777700001")
check(all(r.status_code == 200 for r in (r_a, r_a2, r_b, r_c, r_h, r_e)), f"all reports accepted ({[r.status_code for r in (r_a, r_a2, r_b, r_c, r_h, r_e)]})")
ev = next(e for e in evs if e.credential_id == acct_a_id)
check(ev.user_id == alice.id and ev.prompt_text == "alice's real prompt",
      f"a colleague replaying the job id can't overwrite alice's prompt, account or owner ({ev.user_id}, {ev.prompt_text!r})")
check(len(evs) == 2 and any(e.credential_id == acct_b_id and e.user_id == bob.id for e in evs),
      "... from another account it is that account's own event (as before round 9), alice's is untouched")
reps = (ev.metadata_json or {}).get("duplicateReporters", [])
ev2 = event_for("325852777700002")
check(len(ev2) == 1 and ev2[0].user_id == alice.id and ev2[0].credential_id == acct_a_id
      and ev2[0].prompt_text == "alice's second prompt" and ev2[0].event_date == _week_ago.date()
      and any(r.get("userId") == bob.id and r.get("lifecycleOnly") for r in (ev2[0].metadata_json or {}).get("duplicateReporters", [])),
      f"... with no account (history scan): only the lifecycle merges - earlier date taken, prompt/account/owner kept "
      f"({ev2 and (ev2[0].user_id, ev2[0].prompt_text, ev2[0].event_date)})")
g1 = event_for("325852777700777")
check(len(g1) == 1 and g1[0].user_id == alice.id and g1[0].credential_id == acct_a_id and g1[0].status == "settled"
      and g1[0].prompt_text == "employee prompt" and g1[0].credits_burned == 10,
      f"a history-scanned job (no account) is still completed + owned by the employee who ran it "
      f"({g1 and (g1[0].user_id, g1[0].credential_id, g1[0].status, g1[0].prompt_text, g1[0].credits_burned)})")

# ======================= PERF-B3-06: Kling usage exports have a window, a row cap, no avatars =======
try:
    ITR._kling_export_window(_date(2024, 1, 1), _date.today())
    too_long = False
except HTTPException as exc:
    too_long = exc.status_code == 400
dfrom, dto = ITR._kling_export_window(None, None)
check(too_long and (dto - dfrom).days == 365, "a range over 366 days is refused; no dates -> the last 366 days (not everything)")
_f2, _t2 = ITR._kling_export_window(_date.today() - timedelta(days=10), None)
check(_t2 >= _date.today(), f"fix-check: 'from X' with no end still runs up to today, as before ({_t2})")
os.environ["KLING_EXPORT_MAX_ROWS"] = "2"
try:
    ITR._refuse_cut_kling_export([1, 2])
    try:
        ITR._refuse_cut_kling_export([1, 2, 3])
        cut_refused = False
    except HTTPException as exc:
        cut_refused = exc.status_code == 400
finally:
    os.environ.pop("KLING_EXPORT_MAX_ROWS", None)
check(cut_refused, "fix-check: an export over the row cap is refused, never silently missing its newest rows")
with S() as s:
    adm_user = s.get(User, admin.id)
    adm_user.is_admin = True
    s.commit()
    try:
        resp_k = ITR.export_kling_usage_report(selected_date=None, date_from=str(_date.today()), date_to=str(_date.today()),
                                               user_id=None, credential_id=None, current_user=adm_user, db=s)
        export_ok = getattr(resp_k, "status_code", 200) == 200
    except HTTPException as exc:
        export_ok = f"HTTP {exc.status_code} {exc.detail}"
check(export_ok is True, f"a normal Kling usage export still works ({export_ok})")
seg_k = itr_src = (BACKEND_DIR / "routers" / "it_tools_router.py").read_text(encoding="utf-8")
check(seg_k.count(".options(defer(User.avatar))  # round 9 (PERF-B3-06)") == 2 and seg_k.count(".limit(_kling_export_max_rows() + 1)") == 2
      and seg_k.count("_refuse_cut_kling_export(event_rows)") == 2,
      "both exports skip the avatar column and cap the rows")

# ======================= PERF-B3-01: RMW data export memory bound ==================================
import routers.rmw_data_export_router as RMW  # noqa: E402

asked = []
real_q, real_w, real_s, real_e = RMW._query_rows, RMW._write_data_sheet, RMW._write_summary, RMW._write_employee_sheet


def fake_query_rows(db, spec, q, dfrom, dto, extra=None, max_rows=None):
    asked.append(max_rows)
    n = min(RMW.MAX_ROWS_PER_SHEET, max_rows)
    return [(object(), None)] * n, n < 999_999


RMW._query_rows = fake_query_rows
RMW._write_data_sheet = lambda *a, **k: None
RMW._write_summary = lambda *a, **k: None
RMW._write_employee_sheet = lambda *a, **k: None
os.environ["RMW_EXPORT_MAX_TOTAL_ROWS"] = "70000"
try:
    RMW._build_workbook(None, RMW.TOOLS["freepik"], None, None, None, None)
finally:
    RMW._query_rows, RMW._write_data_sheet, RMW._write_summary, RMW._write_employee_sheet = real_q, real_w, real_s, real_e
    os.environ.pop("RMW_EXPORT_MAX_TOTAL_ROWS", None)
check(asked == [70000, 20000, 0], f"one row budget shared by all sheets of a workbook ({asked})")
rmw_src = (BACKEND_DIR / "routers" / "rmw_data_export_router.py").read_text(encoding="utf-8")
check("query = query.options(defer(User.avatar))" in rmw_src, "the export never loads each owner's base64 avatar")


class _Busy:
    def acquire(self, blocking=True, timeout=None):   # round 11: tries without blocking first
        return False

    def release(self):
        raise AssertionError("released a slot it never got")


real_slots, RMW._EXPORT_SLOTS = RMW._EXPORT_SLOTS, _Busy()
try:
    try:
        with RMW._export_slot(wait_seconds=0):
            pass
        busy = None
    except HTTPException as exc:
        busy = exc
finally:
    RMW._EXPORT_SLOTS = real_slots
check(busy is not None and busy.status_code == 503 and busy.headers.get("Retry-After"), "a second export while one runs gets 503 + Retry-After")
with RMW._export_slot(wait_seconds=0):
    pass
with RMW._export_slot(wait_seconds=0):  # the slot was given back
    pass
check(RMW._cap_note([1] * 20000, True).startswith("Capped at 20,000 rows") and RMW._cap_note([], True).startswith("Not included")
      and RMW._cap_note([1], False) == "", "the Summary names the real cut point, not always 50,000")
check(rmw_src.count("with _export_slot(db=db):") == 2, "both the admin tool export and the Kling export take a slot")

# ======================= PERF-B3-04: generation recovery range cap + chunked lookup ================
import utils.generation_recovery as GRV  # noqa: E402
from models_new import GenerationRecord  # noqa: E402
from utils.generation_backfill import BackfillCandidate  # noqa: E402

GRV.parse_recovery_date_range("2026-01-01", "2026-01-31")  # 31 days: fine
try:
    GRV.parse_recovery_date_range("2024-01-01", "2026-12-31")
    capped = False
except ValueError as exc:
    capped = "at most 31 days" in str(exc)
check(capped, "a multi-year recovery range is refused (400 via the router), 31 days still works")

eng_g = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
GenerationRecord.__table__.create(eng_g)
SG = sessionmaker(bind=eng_g)
with SG() as s_g:
    for i in range(7):
        s_g.add(GenerationRecord(provider="kling", provider_task_id=f"t{i}", source_usage_event_id=100 + i,
                                 ingestion_source="extension", capture_status="active", ownership_status="resolved",
                                 metadata_json={}))
    s_g.add(GenerationRecord(provider="flow", provider_task_id="t3", ingestion_source="extension",
                             capture_status="active", ownership_status="resolved", metadata_json={}))
    s_g.commit()
    cands = [BackfillCandidate(usage_event_id=100 + i if i % 2 == 0 else 900 + i, owner_user_id=None,
                               provider_task_id=f"t{i}", provider_generation_id=None, canonical_asset_url=None,
                               canonical_asset_key=None, prompt_text=None, model_label=None, duration_label=None,
                               resolution_label=None, credits_burned=None, created_at=None, metadata_json={},
                               confidence="high") for i in range(7)]
    statements = []
    from sqlalchemy import event as _sa_event  # noqa: E402
    _sa_event.listen(eng_g, "before_cursor_execute", lambda *a: statements.append(a[2]))
    real_chunk, GRV._PREFETCH_CHUNK = GRV._PREFETCH_CHUNK, 2
    try:
        src_map, task_map, _g, _a = GRV._prefetch_matching_record_maps(s_g, cands)
    finally:
        GRV._PREFETCH_CHUNK = real_chunk
    check(len(statements) == 4 + 4, f"ids are looked up in chunks, never one giant IN-list ({len(statements)} queries)")
    check(sorted(src_map) == list(range(100, 107)) and sorted(task_map) == [f"t{i}" for i in range(7)],
          "every matching record is still found across chunks")
    check(task_map["t3"].provider == "kling", "a non-Kling record with the same task id is still ignored")

# ======================= PERF-B5-06 fix-check: report HTML snapshot size is bounded ================
import routers.report_distribution_router as RDR  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from utils.capture_guard import other_body_limit  # noqa: E402

RDR.AdhocExportIn(definition={}, htmlSnapshot="<p>ok</p>")
try:
    RDR.AdhocExportIn(definition={}, htmlSnapshot="x" * (RDR.REPORT_SNAPSHOT_MAX_CHARS + 1))
    snap_capped = False
except ValidationError:
    snap_capped = True
check(snap_capped, "an oversized report HTML snapshot is refused (422), a normal one accepted")
check(other_body_limit("/api/reports/library/export") == 16 * 1024 * 1024 and other_body_limit("/api/reports/kling") is None,
      "report library bodies are capped at 16 MB before parsing; other report routes untouched")

# ======================= PERF-B4-05 fix-check: % and _ in a ChatGPT search are literal ============
from providers.chatgpt.queries import _like_escape  # noqa: E402

check(_like_escape("50%_a\\b") == "50\\%\\_a\\\\b","a search for '50%' or 'a_b' no longer matches everything")

# ======================= dashboard fixes in this batch: guard checks ===============================
auth_ctx = (ROOT / "my-dashboard/src/context/AuthContext.jsx").read_text(encoding="utf-8")
check("userRef.current && error?.response?.status !== 401" in auth_ctx,
      "BUG-F1-03: a failed background /me refresh keeps the signed-in user (only 401 ends the session)")
check(auth_ctx.count("queryClient.clear();") >= 2 and auth_ctx.count("finishLocally();") >= 2,  # round 9 lows (SEC-F1-05): logout shares one finishLocally
      "LEAK-F1-02: logout (success + error) and the activity-tracker sign-out clear the React Query cache")
wtd = (ROOT / "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/workspaceTabData.js").read_text(encoding="utf-8")
check("return { data: [], tasks: [] };" not in wtd and "setTasks([]);" not in wtd,
      "BUG-F2-08: a failed inbox/outbox fetch is no longer turned into 'zero tasks'")
api_js = (ROOT / "my-dashboard/src/services/api.js").read_text(encoding="utf-8")
check("event?.code === 4409" in api_js, "a tab replaced by a newer one (4409) doesn't reconnect-loop")

print("\nall round 9 medium checks passed")
