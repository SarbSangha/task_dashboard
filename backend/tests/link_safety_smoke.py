"""Link safety + public-endpoint lockdown (SEC-015, SEC-029, SEC-002, SEC-012).

Run from backend/:  python tests/link_safety_smoke.py

- javascript:/data:/vbscript: links are refused (typed task links) or dropped
  (attachments, captured URLs); normal and scheme-less links still work.
- resolve_output_url never returns a non-http(s) URL.
- /api/auth/department/{name}/users needs a login; /departments stays public.
- the legacy /api/approvals router is no longer mounted.
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from utils.url_safety import has_script_scheme, safe_web_url, strip_script_url  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


# ---- helpers ---------------------------------------------------------------
for value in ("javascript:alert(1)", " JavaScript:alert(1)", "java\tscript:alert(1)", "\x01javascript:x",
              "data:text/html,<script>alert(1)</script>", "vbscript:msgbox(1)"):
    check(has_script_scheme(value) and safe_web_url(value) is None and strip_script_url(value) is None,
          f"refused: {value!r}")
for value in ("https://drive.google.com/x", "http://example.com", "www.site.com/a", "/uploads/a.png", "plain text"):
    check(not has_script_scheme(value) and strip_script_url(value) == value, f"kept: {value!r}")
check(safe_web_url("https://cdn.example.com/a.mp4") == "https://cdn.example.com/a.mp4", "safe_web_url keeps https")
check(safe_web_url("www.site.com/a") is None and safe_web_url("https://") is None, "safe_web_url needs a real http(s) URL")

# ---- task links / attachments --------------------------------------------
from routers import tasks_router as T  # noqa: E402

check(T.normalize_task_links(["https://a.com", " www.b.com "]) == ["https://a.com", "www.b.com"], "normal task links unchanged")
try:
    T.normalize_task_links(["https://ok.com", "javascript:alert(document.cookie)"])
    refused = False
except HTTPException as exc:
    refused = exc.status_code == 422
check(refused, "a typed javascript: task link -> 422")
try:
    T._normalize_result_links(["data:text/html,x"])
    refused = False
except HTTPException as exc:
    refused = exc.status_code == 422
check(refused, "a typed data: result link -> 422")
check(T._normalize_result_links(["https://ok.com", "javascript:x"], strict=False) == ["https://ok.com"],
      "links already stored on a task: bad ones are dropped, not raised")
att = T.normalize_task_attachments([{"filename": "a", "url": "javascript:alert(1)"}, {"filename": "b", "url": "https://x/b"}])
check(att[0]["url"] is None and att[1]["url"] == "https://x/b", "task attachment javascript: url is dropped")
check(T._normalize_result_attachments([{"url": "vbscript:x"}])[0]["url"] is None, "result attachment vbscript: url is dropped")
check(T._normalize_task_comment_attachments([{"filename": "c", "url": "javascript:x"}])[0]["url"] is None,
      "comment attachment javascript: url is dropped")

from routers import groups_router as G  # noqa: E402

check(G._normalize_group_message_attachments([{"filename": "g", "url": "javascript:x"}])[0]["url"] is None,
      "group chat attachment javascript: url is dropped")

# ---- captured output URLs ---------------------------------------------------
from providers.conversation_links import chat_web_url  # noqa: E402
from utils.credit_report import facts  # noqa: E402

check(chat_web_url("gemini", None, "javascript:alert(1)") is None, "captured conversation url: javascript: dropped")
check(chat_web_url("gemini", None, "https://gemini.google.com/app/1") == "https://gemini.google.com/app/1",
      "captured conversation url: https kept")
original = facts._resolve_output_url_unchecked
facts._resolve_output_url_unchecked = lambda db, tool, rid: "javascript:fetch('//evil/'+localStorage.x)"
check(facts.resolve_output_url(None, "suno", 1) is None, "resolve_output_url never returns javascript: (anonymous Suno media_url)")
facts._resolve_output_url_unchecked = lambda db, tool, rid: "https://cdn1.suno.ai/a.mp3"
check(facts.resolve_output_url(None, "suno", 1) == "https://cdn1.suno.ai/a.mp3", "resolve_output_url keeps a real https URL")
facts._resolve_output_url_unchecked = original

# ---- public endpoints --------------------------------------------------------
from database_config import get_operational_db  # noqa: E402
from routers import auth_router as A  # noqa: E402

app = FastAPI()
app.include_router(A.router)
app.dependency_overrides[get_operational_db] = lambda: iter([None])
client = TestClient(app)
r = client.get("/api/auth/department/Design/users")
check(r.status_code == 401, "anonymous employee list -> 401 (was: emails, roles, last logins)")

import main  # noqa: E402

# FastAPI 0.165 wraps included routers, so read the mounted paths from OpenAPI.
paths = set(main.app.openapi()["paths"])
check("/api/auth/departments" in paths and "/api/auth/department/{department_name}/users" in paths,
      "the path list is real: public /api/auth/departments (Register page) is still mounted")
check(not any(p.startswith("/api/approvals") for p in paths), "legacy /api/approvals router is not mounted")

print("\nall link-safety checks passed")
