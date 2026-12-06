"""Low findings fixed in round 5 (AUDIT_REPORT.md).

Run from backend/:  python tests/round5_low_fixes_smoke.py

Backend:  REL-006 admin bootstrap   SEC-040 system status / API docs   SEC-042 login timing
          LEAK-008 storage errors   PERF-012 thumbnail failures   BUG-020 task numbers
          BUG-011 receipt races   PERF-009 cache invalidation   REL-008 web-push backlog
          SEC-055 push endpoints   MNT-004 task errors   SEC-052 PDF fetcher
Frontend (source checks):  BUG-025 BUG-023 LEAK-011 PERF-006 SEC-038 SEC-053 MNT-002
          BUG-021 LEAK-010 BUG-024
"""

import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
DASHBOARD_SRC = BACKEND_DIR.parent / "my-dashboard" / "src"
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def read(rel: str, base: Path = BACKEND_DIR) -> str:
    return (base / rel).read_text(encoding="utf-8")


# ---- REL-006 / SEC-040 / SEC-042 ---------------------------------------------------------
import main  # noqa: E402

main_src = read("main.py")
check("if not admin_email:" in main_src and "except SQLAlchemyError" in main_src,
      "admin bootstrap survives a failed lookup instead of crashing startup")
check("def system_status(_admin: User = Depends(require_admin))" in main_src, "/system/status needs an admin")
check('docs_url=None if _is_production() else "/docs"' in main_src
      and 'openapi_url=None if _is_production() else "/openapi.json"' in main_src,
      "API docs and the OpenAPI schema are off in production")

auth_src = read("routers/auth_router.py")
check("verify_password(" in auth_src, "login still verifies the password")
pw_at = auth_src.index("if not verify_password(credentials.password, found.hashed_password)")  # round 9: id+hash read first
lookup_at = auth_src.rfind("if not found:", 0, pw_at)
check(lookup_at > 0 and "is_deleted" not in auth_src[lookup_at:pw_at] and auth_src.index("if user.is_deleted", pw_at) > pw_at,
      "a wrong password is rejected before any account state is revealed (SEC-042)")

# ---- LEAK-008 / PERF-012 -------------------------------------------------------------------------
from routers import upload as U  # noqa: E402

err = U._storage_error("Unable to read file", RuntimeError("bucket=secret-bucket key=a/b endpoint=https://r2.internal"))
check(err.status_code == 500 and "secret-bucket" not in str(err.detail) and "r2.internal" not in str(err.detail),
      "storage errors answer with a fixed message (no bucket/key/endpoint)")
check(U._storage_error("x", RuntimeError("NoSuchKey")).status_code == 404, "a missing object is still a 404")
check("detail=str(exc)" not in read("routers/upload.py") and "detail=f\"{exc}\"" not in read("routers/upload.py"),
      "no raw exception text left in upload responses")
U._THUMBNAIL_FAILURES.clear()
U._remember_thumbnail_failure("thumb:1", HTTPException(status_code=413, detail="File is too large for a thumbnail"))
entry = U._THUMBNAIL_FAILURES["thumb:1"]
check(entry[1] == 413 and entry[0] > 0, "a failed thumbnail is remembered with its status (PERF-012)")
for i in range(5005):
    U._remember_thumbnail_failure(f"k{i}", HTTPException(status_code=415, detail="x"))
check(len(U._THUMBNAIL_FAILURES) <= 5001, f"the failure cache stays bounded ({len(U._THUMBNAIL_FAILURES)})")
U._THUMBNAIL_FAILURES.clear()

# ---- BUG-020 / BUG-011 (sqlite) ------------------------------------------------------------------
from models_new import Base, ChatMessageReadReceipt, IdSequence  # noqa: E402
from task_helpers import TaskHelpers  # noqa: E402
from utils.receipts import insert_receipts_safely  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[IdSequence.__table__, ChatMessageReadReceipt.__table__])
S = sessionmaker(bind=engine, expire_on_commit=False)

db = S()
first = TaskHelpers.generate_task_number(db)
second = TaskHelpers.generate_task_number(db)
db.commit()
year = datetime.utcnow().year
check(first == f"TASK-{year}-00001" and second == f"TASK-{year}-00002", f"task numbers are sequential ({first}, {second})")
check(".with_for_update()" in read("task_helpers.py"), "the sequence row is locked while it is read and bumped")

now = datetime.utcnow()
db.add(ChatMessageReadReceipt(message_scope="group", message_id=7, user_id=3, delivered_at=now))
db.commit()
rows = [
    {"message_scope": "group", "message_id": 7, "user_id": 3, "delivered_at": now, "seen_at": now},  # already exists
    {"message_scope": "group", "message_id": 8, "user_id": 3, "delivered_at": now, "seen_at": now},
]
try:
    insert_receipts_safely(db, rows, scope="group", user_id=3, now=now, mark_seen=True)
    db.commit()
    raised = False
except IntegrityError:
    raised = True
check(not raised, "a receipt the other request just created no longer causes a 500 (BUG-011)")
got = {r.message_id: r for r in db.query(ChatMessageReadReceipt).all()}
check(set(got) == {7, 8} and got[7].seen_at is not None, "the clashing receipt is updated, the new one inserted")
db.close()
for rel in ("routers/groups_router.py", "routers/direct_messages_router.py"):
    check("insert_receipts_safely(" in read(rel), f"{rel} uses the race-safe receipt insert")


# ---- PERF-009 ---------------------------------------------------------------------------------
class FakeRedis:
    def __init__(self):
        self.data, self.scans = {}, 0

    async def incr(self, key):
        self.data[key] = int(self.data.get(key) or 0) + 1
        return self.data[key]

    async def get(self, key):
        return self.data.get(key)

    async def setex(self, key, ttl, value):
        self.data[key] = value

    async def scan_iter(self, match=None):
        self.scans += 1
        for k in list(self.data):
            yield k

    async def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    def pipeline(self, transaction=True):   # round 11: version bumps go out pipelined
        outer, queued = self, []

        class _Pipe:
            def incr(self, key):
                queued.append(key)

            async def execute(self):
                return [await outer.incr(key) for key in queued]

        return _Pipe()


from utils import cache as C  # noqa: E402

fake = FakeRedis()
C.redis_client = fake
asyncio.run(C.invalidate_pattern("cache:tasks:*"))
check(fake.data.get("cache:ver:tasks") == 1 and fake.scans == 0, "namespace invalidation is one INCR, no SCAN")
asyncio.run(C.invalidate_pattern("cache:tasks:*"))
check(fake.data.get("cache:ver:tasks") == 2, "each invalidation bumps the version")
asyncio.run(C.invalidate_pattern("cache:*user_42*"))
check(fake.scans == 1, "non-namespace patterns still SCAN")
C.redis_client = None

# ---- REL-008 / SEC-055 / MNT-004 ------------------------------------------------------------------
from routers import tasks_router as T  # noqa: E402

os.environ["WEB_PUSH_MAX_PENDING"] = "3"
check(T._web_push_max_pending() == 10, "the web-push backlog cap has a floor of 10")
os.environ["WEB_PUSH_MAX_PENDING"] = "250"
check(T._web_push_max_pending() == 250, "the web-push backlog cap reads WEB_PUSH_MAX_PENDING")
os.environ.pop("WEB_PUSH_MAX_PENDING")
check(T._web_push_max_pending() == 500, "the default backlog cap is 500")
check("webPushDropped" in read("routers/tasks_router.py"), "dropped pushes are reported in the status endpoint")

keys = {"p256dh": "x" * 20, "auth": "y" * 10}
for good in ("https://fcm.googleapis.com/fcm/send/abc", "https://updates.push.services.mozilla.com/wpush/v2/abc",
             "https://wns2-par02p.notify.windows.com/w/?token=abc", "https://web.push.apple.com/abc"):
    check(T._is_allowed_push_endpoint(good), f"accepted push service {good.split('/')[2]}")
for bad in ("http://fcm.googleapis.com/x", "https://169.254.169.254/latest/meta-data", "https://localhost:8000/x",
            "https://fcm.googleapis.com.evil.example/x", "file:///etc/passwd"):
    check(not T._is_allowed_push_endpoint(bad), f"rejected push endpoint {bad}")
try:
    T.WebPushSubscriptionPayload(endpoint="https://10.0.0.5/internal", keys=keys)
    rejected = False
except ValidationError:
    rejected = True
check(rejected, "the subscription payload refuses a non-push-service endpoint (SEC-055)")


def status_of(exc):
    try:
        T._raise_task_error(exc)
    except HTTPException as h:
        return h.status_code, h.detail
    except Exception as other:  # noqa: BLE001
        return type(other).__name__, None


code, detail = status_of(IntegrityError("INSERT INTO tasks ...", {}, Exception("duplicate key task_number")))
check(code == 409 and "tasks" not in detail and "duplicate" not in detail, "an IntegrityError is a 409 with a fixed message")
check(status_of(ValueError("Due date is in the past"))[0] == 400, "a ValueError stays a 400 with its message")
check(status_of(RuntimeError("pool timeout"))[0] == "RuntimeError", "other errors go to the global handlers")
check(read("routers/tasks_router.py").count("detail=str(exc)") == 1,
      "no raw exception text in task responses (only _raise_task_error's ValueError branch)")

# ---- SEC-052 ------------------------------------------------------------------------------------
from utils import report_exports as R  # noqa: E402

import types  # noqa: E402

# WeasyPrint is optional locally: stand in for its default fetcher to see what gets through.
fetched = []
_real_weasyprint = sys.modules.get("weasyprint")
sys.modules["weasyprint"] = types.SimpleNamespace(default_url_fetcher=lambda url, *a, **k: fetched.append(url) or {"string": b""})
for url in ("file:///etc/passwd", "http://169.254.169.254/latest", "https://example.com/x.png"):
    try:
        R._pdf_url_fetcher(url)
        blocked = False
    except ValueError:  # WeasyPrint treats a raise as "missing resource"
        blocked = True
    check(blocked and url not in fetched, f"the PDF renderer does not fetch {url.split(':')[0]}:// URLs")
R._pdf_url_fetcher("data:image/png;base64,AAAA")
check(fetched == ["data:image/png;base64,AAAA"], "inline data: assets still load")
if _real_weasyprint is None:
    sys.modules.pop("weasyprint")
else:
    sys.modules["weasyprint"] = _real_weasyprint
check("url_fetcher=_pdf_url_fetcher" in read("utils/report_exports.py"), "the PDF renderer uses the safe fetcher")

# ---- Frontend source checks ----------------------------------------------------------------------------
tpl = read("components/reports/reportBuilder/reportTemplate.js", DASHBOARD_SRC)
for name in ("activeUserRows", "chatDayRows", "promptAuthorRows", "taskLoadRows", "contributorRows",
             "dayToolRows", "dayTaskRows", "dayGenRows", "timelineRows"):
    start = tpl.index(f"const {name} = ")
    body = tpl[start: tpl.index("\nconst ", start + 1)]
    check("esc(" not in body, f"{name} cells are escaped once, by simpleTableHtml (BUG-025)")

chat = read("components/leftsidebar/compofleftsidebar/messagesystem/TaskChatPanel.jsx", DASHBOARD_SRC)
check(chat.count("if (isStale(requestedTaskId)) return;") >= 2,   # round 11 added more (upload progress)
       "late chat/history responses for another task are dropped (BUG-023)")

api = read("services/api.js", DASHBOARD_SRC)
ctx = read("context/AuthContext.jsx", DASHBOARD_SRC)
check("export const clearLocalTaskDraft" in api and "clearLocalTaskDraft();" in ctx,
      "the local task draft is cleared on logout (LEAK-011)")
check(api.count("clearLocalTaskDraft();") >= 1, "... and when the session is lost")

app = read("App.jsx", DASHBOARD_SRC)
check("lazy(() => import('./pages/Dashboard'))" in app and "<Suspense" in app, "the dashboard is lazy-loaded (PERF-006)")
check("tab.opener = null" in read("components/aiAssistant/AssistantMessageExtras.jsx", DASHBOARD_SRC),
      "the output tab can't navigate the dashboard (SEC-038)")
check('sandbox="allow-same-origin allow-modals"' in read("components/reports/reportBuilder/ReportBuilder.jsx", DASHBOARD_SRC),
      "the report preview iframe is sandboxed, no scripts (SEC-053)")
perms = read("hooks/usePermissions.js", DASHBOARD_SRC)
check("user?.isAdmin" in perms, "admin comes from the server's isAdmin flag only (MNT-002)")
check("neverSent" in api, "login is retried only when the request never reached the server (BUG-021)")
check("const endLostSession" in api and "removeBrowserSubscription: true" in api, "a lost session also drops web push (LEAK-010)")
check("1008" in api and "confirmSessionLost" in api, "a 1008 socket close confirms the session before logging out (BUG-024)")

print("\nall round 5 checks passed")
