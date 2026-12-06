"""Round 7: leftovers found by the fix re-verification (audit/fix-verify/REPORT.md).
Progress log: audit/FIX_LOG.md.

Run from backend/:  python tests/round7_verify_fixes_smoke.py
"""

import asyncio
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT = BACKEND_DIR.parent
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# ---- #1 login lock-out (fix-verify NEW) + SEC-018 per-IP limit --------------------------------
from routers import auth_router as A  # noqa: E402
from utils import cache as cache_utils  # noqa: E402

cache_utils.redis_client = None
os.environ["AUTH_REQUIRE_REDIS"] = "0"
A._LOGIN_RATE_LIMIT_CACHE.clear()


class _NoDbCounters:
    """Round 10: since ARCH-006 the counters go to the database when there is no Redis,
    and this process reaches the .env database despite the placeholder URL - counts from
    an earlier run (same minute) made 'attempts without failures are never slowed' flaky.
    These scenarios are about the limiter rules: use this worker's memory counts. (The
    shared database counts are tested in round10_original_fixes_smoke ARCH-006.)"""

    @staticmethod
    def bump(key, window_seconds):
        raise RuntimeError("no database in this test")

    @staticmethod
    def read(key):
        raise RuntimeError("no database in this test")


A.db_counters = _NoDbCounters
A._safe_log = lambda *_a, **_k: None  # the fallback logs a line per call


def fake_request(ip: str) -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/auth/login", "headers": [],
                    "client": (ip, 1234), "query_string": b""})


def run(coro):
    return asyncio.run(coro)


def attempt(email, ip):
    """One login attempt's limiter decision: ('blocked', None) or ('ok', slowdown)."""
    try:
        return "ok", run(A._check_login_rate_limit(email, fake_request(ip)))
    except HTTPException as exc:
        return ("blocked", exc.status_code)


victim = "admin@ritzmediaworld.com"
# 25 wrong passwords for the victim from 25 different IPs (an attacker rotating IPs).
for i in range(25):
    state, _ = attempt(victim, f"10.0.0.{i}")
    if state == "ok":
        run(A._record_login_failure(victim, fake_request(f"10.0.0.{i}")))
state, rate = attempt(victim, "192.0.2.50")
check(state == "ok" and not rate.ip_blocked, "after 25 failed passwords from other IPs the real user is NOT blocked")
check(rate.slowdown > 0, f"... further attempts on that account are only slowed down ({rate.slowdown}s)")

# Password spraying: one IP, many emails, every one wrong.
A._LOGIN_RATE_LIMIT_CACHE.clear()
blocked_at = None
for i in range(60):
    state, rate = attempt(f"user{i}@ritzmediaworld.com", "203.0.113.9")
    if state == "ok" and rate.ip_blocked:
        blocked_at = i
        break
    run(A._record_login_failure(f"user{i}@ritzmediaworld.com", fake_request("203.0.113.9")))
check(blocked_at is not None and A._login_refusal(rate).status_code == 429 and rate.slowdown >= 1,
      f"one IP spraying many accounts: wrong passwords get 429 and every attempt is slowed (after {blocked_at} failures) - SEC-018")
check(A._login_refusal(A.LoginRateState()).status_code == 401, "... an unblocked wrong password is the usual 401")
_, other = attempt("someone@ritzmediaworld.com", "203.0.113.10")
check(not other.ip_blocked, "... other IPs are unaffected")
src_login = read("backend/routers/auth_router.py").split("def login(")[1].split(chr(10) + "@router")[0]
check(src_login.count("raise _login_refusal(rate_state)") == 2 and "Too many failed logins from this network" in src_login,
      "re-audit 2026-12-04 (SEC-NEW-01): a blocked network is refused outright with 429 before any password work "
      "(trusted office IPs get a higher limit via LOGIN_TRUSTED_IPS)")

# Successful logins don't count.
A._LOGIN_RATE_LIMIT_CACHE.clear()
for _ in range(4):
    attempt("ok@ritzmediaworld.com", "198.51.100.1")
_state, _rate = attempt("ok@ritzmediaworld.com", "198.51.100.1")
check(_state == "ok" and _rate.slowdown == 0 and not _rate.ip_blocked, "attempts without failures are never slowed")
src = read("backend/routers/auth_router.py")
check(src.count("from_thread.run(_record_login_failure, normalized_email, request)") == 2,
      "both wrong-password paths (unknown email, wrong password) record a failure")
A._LOGIN_RATE_LIMIT_CACHE.clear()
print("\n#1 passed")

# ---- #2 BUG-012 Retry posts to the wrong group ------------------------------------------------
gm = read("my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx")
rollback = gm[gm.index("onRollbackMessage: ({ payload, context }) => {"):gm.index("onSettled:", gm.index("onRollbackMessage: ({ payload, context }) => {"))]
check("context.optimisticMessage?.groupId" in rollback and "threadId: sourceGroupId" in rollback,
      "a failed group message keeps the group it was sent from (BUG-012)")
check("threadId: selectedGroupIdRef.current" not in rollback, "... not the group open when the error arrives")
check("String(sourceGroupId) !== String(selectedGroupIdRef.current)" in rollback,
      "... and is not dropped into another group's list after a switch")
print("\n#2 passed")

# ---- #3 BUG-015 report filters compare UTC columns with IST day bounds --------------------------
import re  # noqa: E402

rr = read("backend/routers/reports_router.py").split("\n")
bound = re.compile(r"(>=|<=|<|>)\s*(start_dt|end_exclusive|prev_start_dt|prev_end_exclusive|prev_start|prev_end|day_start|day_end|s|e)\b(?!\s*\()")
bare = [i + 1 for i, line in enumerate(rr)
        if bound.search(line) and "_utc_bound" not in line and ".date()" not in line and not line.strip().startswith("#")]
check(not bare, f"every UTC column is compared with a converted bound (BUG-015){'' if not bare else ': lines ' + str(bare)}")
col_vs_local = [i + 1 for i, line in enumerate(rr)
                if re.search(r"(created_at|timestamp|completed_at)\s*(>=|<|<=|>)\s*datetime\(", line) and "_utc_bound" not in line]
check(not col_vs_local, "no UTC column is compared with a raw local datetime(...)")
from routers import reports_router as RR  # noqa: E402
from datetime import datetime as _dt  # noqa: E402

check(RR._utc_bound(_dt(2026, 11, 27)) == _dt(2026, 11, 26, 18, 30), "an IST day starts at 18:30 UTC the day before")
print("\n#3 passed")

# ---- #4 SEC-031 formula injection in the remaining XLSX exports ---------------------------------
import io  # noqa: E402

from openpyxl import Workbook, load_workbook  # noqa: E402

from utils.xlsx_safe import neutralize_formulas  # noqa: E402

wb = Workbook()
wb.active.append(["TASK-1", '=HYPERLINK("http://evil.example","click")', "-5 days", "@SUM(1)", 42])
check(wb.active["B1"].data_type == "f", "openpyxl stores a '=' title as a live formula (the bug)")
check(neutralize_formulas(wb) == 1, "neutralize_formulas finds the formula cell")
out = io.BytesIO()
wb.save(out)
cell = load_workbook(io.BytesIO(out.getvalue()))["Sheet"]["B1"]
check(cell.data_type == "s" and cell.value.startswith("=HYPERLINK"), "after saving it is plain text with the exact original value")
saves = {
    "backend/routers/ai_library_router.py": 1, "backend/routers/buffer_router.py": 1,
    "backend/routers/reports_router.py": 2, "backend/routers/rmw_data_export_router.py": 1,
    "backend/routers/task_report_router.py": 1, "backend/utils/report_exports.py": 1,
    "backend/utils/usage_intelligence/workbook.py": 4, "backend/utils/ai_report/chatgpt_accounts.py": 1,
    "backend/utils/ai_report/workbook.py": 1,
}
for rel, n in saves.items():
    text = read(rel)
    guarded = len(re.findall(r"neutralize_formulas\((\w+)\)\n\s*\1\.save\(", text.replace("\r\n", "\n")))
    check(guarded == n, f"{rel}: {n} workbook save(s) neutralize formulas first")
print("\n#4 passed")

# ---- #5 BUG-029 report PDF links for extension captures (Kling) needed a login -------------------
from types import SimpleNamespace  # noqa: E402

from utils import r2_storage  # noqa: E402

calls = []
_saved = (r2_storage.is_configured, r2_storage.build_client, r2_storage.generate_presigned_url)
r2_storage.is_configured = lambda: True
r2_storage.build_client = lambda: "client"
r2_storage.generate_presigned_url = lambda key, **kw: calls.append((key, kw)) or f"https://r2.example/{key}?sig=1"
RR._REPORT_R2_CLIENT.clear()
try:
    kling = SimpleNamespace(id=7, provider="kling", metadata_json={},
                            canonical_asset_url="https://dashboard.example/api/files/open?path=task-attachments/1700000000000/tool-captures/kling/out.mp4")
    link = RR._direct_asset_url(kling, None, None)
    check(link and link.startswith("https://r2.example/") and "/api/files/open" not in link,
          "a Kling capture's report link is a signed storage URL, not the login-only /api/files/open (BUG-029)")
    check(calls and calls[-1][1].get("expires_in") == RR.REPORT_LINK_TTL_SECONDS and calls[-1][1].get("inline"),
          "... valid for the same 7 days as mirrored outputs, opened inline")
    other = SimpleNamespace(id=8, provider="kling", metadata_json={},
                            canonical_asset_url="/api/files/open?path=task-attachments/1/secret/report.pdf")
    check(RR._direct_asset_url(other, None, None) is None, "a non-capture own file is never signed into a report")
finally:
    r2_storage.is_configured, r2_storage.build_client, r2_storage.generate_presigned_url = _saved
    RR._REPORT_R2_CLIENT.clear()
print("\n#5 passed")

# ---- #6 BUG-017 a revoked workflow task could be reopened -------------------------------------
from models_new import TaskStageStatus, TaskStatus  # noqa: E402
from routers import tasks_router as T  # noqa: E402

active = SimpleNamespace(id=1, status=TaskStageStatus.ACTIVE.value, started_at=None, stage_order=1, title="S1")
_saved_stages = T._get_task_workflow_stages
T._get_task_workflow_stages = lambda task_id, db: [active]
try:
    for closed in (TaskStatus.CANCELLED, TaskStatus.REJECTED):
        revoked = SimpleNamespace(id=5, status=closed, metadata_json={}, workflow_stage="revoked_regularised",
                                  completed_at=None, started_at=None)
        T._sync_task_workflow_summary(revoked, db=None)
        check(revoked.status == closed and revoked.workflow_stage == "revoked_regularised",
              f"syncing the stages of a {closed.value} task leaves it {closed.value} (BUG-017)")
finally:
    T._get_task_workflow_stages = _saved_stages
for closed in (TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.REJECTED):
    try:
        T._ensure_task_not_terminal(SimpleNamespace(status=closed))
        refused = False
    except HTTPException as exc:
        refused = exc.status_code == 400
    check(refused, f"stage actions refuse a {closed.value} task")
tsrc = read("backend/routers/tasks_router.py")
for fn in ("_start_workflow_stage", "submit_task_stage", "approve_task_stage", "request_stage_improvement", "update_task_stage"):
    body = tsrc[tsrc.index(f"\ndef {fn}("):][:2500]
    check("_ensure_task_not_terminal(task)" in body, f"{fn} checks the task is still open")
print("\n#6 passed")

# ---- #7 BUG-003 /api/auth/me lazy-loaded the user on the event loop --------------------------
import ast  # noqa: E402

tree = ast.parse(read("backend/routers/auth_router.py"))
on_loop = []
for node in ast.walk(tree):
    if isinstance(node, ast.AsyncFunctionDef):
        for call in ast.walk(node):
            if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "_serialize_user":
                on_loop.append(f"{node.name}:{call.lineno}")
check(not on_loop, f"no async handler serializes a user (lazy DB loads) on the event loop{'' if not on_loop else ': ' + str(on_loop)}")
check("await run_in_threadpool(_serialize_user, user)" in read("backend/routers/auth_router.py"),
      "/api/auth/me serializes in the threadpool (BUG-003)")
print("\n#7 passed")

# ---- #8 PERF-011 sheet export parsed the whole workbook in memory with no cell cap ----------------
from services.sheets import public_export as PE  # noqa: E402


def xlsx_bytes(rows, cols):
    w = Workbook()
    ws = w.active
    ws.append([f"H{c}" for c in range(cols)])
    for r in range(rows):
        ws.append([f"r{r}c{c}" for c in range(cols)])
    b = io.BytesIO()
    w.save(b)
    return b.getvalue()


_saved_cap = PE._MAX_CELLS
PE._MAX_CELLS = 200
try:
    small = PE.parse_workbook(xlsx_bytes(5, 5))
    check(len(next(iter(small.values())).rows) == 5, "a normal sheet still parses (with links/fills, full mode)")
    try:
        PE.parse_workbook(xlsx_bytes(40, 10))
        refused = False
    except PE.SheetAccessError:
        refused = True
    check(refused, "a sheet over the cell cap is refused BEFORE openpyxl loads it (PERF-011)")
finally:
    PE._MAX_CELLS = _saved_cap
print("\n#8 passed")

# ---- #9 BUG-024 the socket closed before accept, so the browser saw 1006 and reconnected forever ----
from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

import main  # noqa: E402

ws_client = TestClient(main.app)


def ws_close_code(**kwargs):
    try:
        with ws_client.websocket_connect("/api/tasks/ws/notifications", **kwargs) as ws:
            ws.receive_text()
    except WebSocketDisconnect as exc:
        return exc.code
    return None


check(ws_close_code() == 4401, "no session: the socket is accepted, then closed with 4401 the client can read (BUG-024)")
check(ws_close_code(subprotocols=["rmw-session", "rmw-token.forged"]) == 4401, "a forged/revoked session also gets 4401")
api_js = read("my-dashboard/src/services/api.js")
check("event?.code === 4401" in api_js and "realtimeFailedOpens >= REALTIME_MAX_FAILED_OPENS" in api_js,
      "the dashboard checks the session on 4401, or after 3 connection attempts that never opened")
print("\n#9 passed")

# ---- #10 SEC-041 logout order during a Redis outage + BUG-028 summary copied before commit ----------
order = []
_saved_logout = (A.persist_session_revocation, A.invalidate_session)
A.persist_session_revocation = lambda token: order.append("db") or True


def _redis_down(token):
    order.append("redis")
    raise RuntimeError("redis unavailable")


A.invalidate_session = _redis_down
try:
    import auth as _auth  # round 9 (SEC-B1-11): only a server-signed token is recorded
    resp = ws_client.post("/api/auth/logout", headers={"X-Session-Id": _auth.create_session_token(1)})
    check(resp.status_code == 200, f"logout still succeeds while Redis is down (got {resp.status_code})")
    check(order == ["db", "redis"], "the durable database revocation is written before the Redis step (SEC-041)")
finally:
    A.persist_session_revocation, A.invalidate_session = _saved_logout

ct = read("backend/routers/tasks_router.py").replace("\r\n", "\n")
body = ct[ct.index("\ndef create_task("):]
body = body[:body.index("\ndef ", 10)]
i_sum, i_commit = body.index("saved_summary = {"), body.index("db.commit()", body.index("saved_summary = {"))
check(i_sum < i_commit, "create_task copies id/number/title before commit (BUG-028)")
fallback = body[body.index("except Exception as post_exc"):][:300]
check("new_task." not in fallback and "saved_summary" in fallback,
      "... and the post-commit fallback never touches the expired ORM object")
print("\n#10 passed")
print("\nall round 7 checks passed")
