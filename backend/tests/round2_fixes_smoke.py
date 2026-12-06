"""Second-round fixes after the adversarial review of the first ones.

Run from backend/:  python tests/round2_fixes_smoke.py

FIX2-01  our own /api/files/open capture links are signed server-side (no 401 loop)
FIX2-02  any *_url column is scrubbed of javascript:/data:/vbscript: on flush
FIX2-03  every link-carrying request model rejects script links (422)
FIX2-04  presign/multipart: safe content type, size cap, signed exact lengths, complete-time check
FIX2-05  POST /upload: login is checked before the multipart body is parsed
FIX1-02  usage/balance credential lookup ignores another user's credential_id
SEC-014  /extension/credential|totp|otp|auth-link refuse web-page origins
"""

import io
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import database_config  # noqa: E402,F401  (installs the *_url column guard)
from database_config import get_operational_db  # noqa: E402
from models_new import Base, ITPortalTool, ITPortalToolCredential, User  # noqa: E402
from utils import url_safety  # noqa: E402
from utils.credential_crypto import encrypt_secret  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


# ---- FIX2-01: own capture links ------------------------------------------------
CAPTURE = "https://dashboard.ritzmediaworld.in/api/files/open?path=task-attachments/1764000000000/tool-captures/kling_1_ab12cd34.mp4"
check(url_safety.own_capture_key(CAPTURE) == "task-attachments/1764000000000/tool-captures/kling_1_ab12cd34.mp4",
      "own_capture_key reads the key of our own capture link")
check(url_safety.own_capture_key("/api/files/download?path=task-attachments/1/tool-captures/a.png&filename=a.png")
      == "task-attachments/1/tool-captures/a.png", "relative /api/files/download capture link too")
for bad in ("https://x/api/files/open?path=task-attachments/1/secret.pdf",          # not a capture
            "https://x/api/files/open?path=task-attachments/1/tool-captures/../../etc",  # traversal
            "https://x/other?path=task-attachments/1/tool-captures/a.mp4",           # not our proxy
            "javascript:alert(1)//api/files/open?path=task-attachments/1/tool-captures/a"):
    check(url_safety.own_capture_key(bad) is None, f"not signed: {bad[:70]}")

from utils import r2_storage  # noqa: E402
from utils.credit_report import facts  # noqa: E402

r2_storage.is_configured = lambda: True
r2_storage.generate_presigned_url = lambda key, **kw: f"https://r2.example.test/{key}?sig=1"
facts._resolve_output_url_unchecked = lambda db, tool, rid: CAPTURE
check(facts.resolve_output_url(None, "Kling", 1).startswith("https://r2.example.test/task-attachments/"),
      "Kling capture output resolves to a signed R2 URL (download proxy no longer hits the login wall)")
check(url_safety.sign_own_capture_link(CAPTURE).startswith("https://r2.example.test/"),
      "report /asset links sign the capture too")

# ---- FIX2-02: *_url column guard --------------------------------------------------
engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine, tables=[User.__table__, ITPortalTool.__table__, ITPortalToolCredential.__table__,
                                              Base.metadata.tables["it_portal_tool_audit"]])
SessionLocal = sessionmaker(bind=engine)
db = SessionLocal()
tool = ITPortalTool(id=10, name="Freepik", slug="freepik", website_url="javascript:alert(document.cookie)",
                    login_url="https://www.freepik.com/log-in", launch_mode="extension_autofill", is_active=True,
                    single_seat=False)
db.add(tool)
db.commit()
check(db.get(ITPortalTool, 10).website_url == "", "insert: javascript: in a NOT NULL *_url column becomes '' (write still succeeds)")
check(db.get(ITPortalTool, 10).login_url == "https://www.freepik.com/log-in", "a normal *_url value is kept")
tool.login_url = " data:text/html,<script>x</script>"
db.commit()
check(db.get(ITPortalTool, 10).login_url is None, "update: data: in a *_url column is cleared on flush")

# ---- FIX2-03: request models --------------------------------------------------------
from routers import direct_messages_router, drafts_router, groups_router, tasks_router  # noqa: E402

models = [tasks_router.TaskCreate, tasks_router.TaskUpdate, tasks_router.TaskActionPayload,
          tasks_router.TaskCommentPayload, tasks_router.ResultEditPayload, drafts_router.DraftCreate,
          direct_messages_router.DirectMessagePayload, groups_router.GroupMessagePayload]
check(all(issubclass(m, url_safety.SafeLinksModel) for m in models),
      "all 8 link-carrying payloads (create, edit, stage submit, comment, result edit, draft, DM, group) use SafeLinksModel")


class Probe(url_safety.SafeLinksModel):
    links: list = []
    result_links: list = []
    attachments: list = []
    result_attachments: list = []


for kwargs in ({"links": ["javascript:alert(1)"]}, {"result_links": ["data:text/html,x"]},
               {"attachments": [{"url": "vbscript:x"}]}, {"result_attachments": [{"href": "javascript:x"}]}):
    try:
        Probe(**kwargs)
        rejected = False
    except ValidationError:
        rejected = True
    check(rejected, f"422 for {kwargs}")
check(Probe(links=["https://a.com", "www.b.com"], attachments=[{"url": "/uploads/x.png"}]).links[0] == "https://a.com",
      "normal links and attachments pass")
try:
    tasks_router.TaskActionPayload(result_links=["javascript:alert(1)"])
    stage_rejected = False
except ValidationError:
    stage_rejected = True
check(stage_rejected, "workflow stage submit (TaskActionPayload) rejects a javascript: result link")

# ---- FIX2-04 / FIX2-05: uploads -------------------------------------------------------
from routers import upload as U  # noqa: E402
U._require_file_access = lambda *a, **k: None  # round 9 SEC-B1-04: access rules are tested in round9_file_access_smoke
from routers.auth_router import get_current_user  # noqa: E402


class FakeR2:
    def __init__(self):
        self.signed, self.deleted, self.stored = [], [], {}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.signed.append((op, dict(Params)))
        return f"https://r2.example.test/{Params['Key']}?op={op}"

    def create_multipart_upload(self, **kw):
        return {"UploadId": "up-1"}

    def complete_multipart_upload(self, **kw):
        self.stored[kw["Key"]] = self.next_size

    def head_object(self, Bucket, Key):
        return {"ContentLength": self.stored.get(Key, 0)}

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)

    def upload_fileobj(self, fileobj, bucket, key, **kwargs):
        self.stored[key] = len(fileobj.read())


fake = FakeR2()
U._is_r2_configured = lambda: True
U._build_r2_client = lambda: fake
app = FastAPI()
app.include_router(U.router)
anon = TestClient(app)

parsed = {"form": 0}
from starlette.requests import Request as StarletteRequest  # noqa: E402

real_form = StarletteRequest.form


def counting_form(self, *a, **kw):
    parsed["form"] += 1
    return real_form(self, *a, **kw)


StarletteRequest.form = counting_form
r = anon.post("/upload", files={"files": ("big.bin", b"x" * (2 * 1024 * 1024), "application/octet-stream")})
check(r.status_code == 401 and parsed["form"] == 0, "anonymous POST /upload -> 401 and the body is never parsed")

app.dependency_overrides[get_current_user] = lambda: object()
user = TestClient(app)
U.UPLOAD_MAX_REQUEST_BYTES = 1024
r = user.post("/upload", files={"files": ("a.bin", b"x" * 4096, "application/octet-stream")})
check(r.status_code == 413 and parsed["form"] == 0, "POST /upload over the request cap -> 413 before parsing")
U.UPLOAD_MAX_REQUEST_BYTES = 500 * 1024 * 1024

r = user.post("/api/uploads/presign", json={"files": [{"name": "huge.mp4", "size": U.DIRECT_UPLOAD_MAX_BYTES + 1,
                                                      "contentType": "video/mp4"}]})
check(r.status_code == 413, "presign over DIRECT_UPLOAD_MAX_BYTES -> 413 (was: no limit)")

fake.signed.clear()
r = user.post("/api/uploads/presign", json={"files": [{"name": "evil.html", "size": 1234, "contentType": "text/html"}]})
target = r.json()["data"][0]
check(target["headers"]["Content-Type"] == "application/octet-stream"
      and target["attachment"]["mimetype"] == "application/octet-stream", "presign stores HTML as a plain download")
put = [p for op, p in fake.signed if op == "put_object"][0]
check(put.get("ContentLength") == 1234 and put.get("ContentType") == "application/octet-stream",
      "the single PUT URL is signed for the exact declared size and the safe type")

fake.signed.clear()
part = U._multipart_part_size_bytes()
size = part * 2 + 123
r = user.post("/api/uploads/presign", json={"files": [{"name": "v.mp4", "size": size, "contentType": "video/mp4"}]})
lengths = [p["ContentLength"] for op, p in fake.signed if op == "upload_part"]
check(r.status_code == 200 and lengths == [part, part, 123], "each multipart part URL is signed for its exact length")

fake.next_size = U.DIRECT_UPLOAD_MAX_BYTES + 1
r = user.post("/api/uploads/multipart/complete",
              json={"key": "task-attachments/1/v.mp4", "uploadId": "up-1", "parts": [{"partNumber": 1, "etag": "e"}]})
check(r.status_code == 413 and fake.deleted == ["task-attachments/1/v.mp4"], "an assembled object over the cap is deleted")

fake.signed.clear()
r = user.get("/api/files/open?path=task-attachments/1/old.svg", follow_redirects=False)
opened = [p for op, p in fake.signed if op == "get_object"][0]
check(r.status_code == 307 and opened.get("ResponseContentDisposition") == "attachment",
      "an already-stored .svg opens as a download, not a page")

r = user.post("/upload", files={"files": ("ok.txt", b"hello", "text/plain")}, data={"relative_paths": "notes/ok.txt"})
check(r.status_code == 200 and r.json()["data"][0]["relativePath"] == "notes/ok.txt",
      "a logged-in legacy upload still works (files + relative_paths)")
StarletteRequest.form = real_form

# ---- FIX1-02 + SEC-014: credential vault ----------------------------------------------
from routers import it_tools_router as IT  # noqa: E402
from services.workplace_access_service import get_current_user_with_workplace_tools_access  # noqa: E402

alice = User(id=2, email="alice@example.test", name="Alice", is_active=True, is_admin=False)
bob = User(id=3, email="bob@example.test", name="Bob", is_active=True, is_admin=False)
for u in (alice, bob):
    u.hashed_password = "x" if hasattr(User, "hashed_password") else None
db.add_all([alice, bob])
tool.website_url = "https://www.freepik.com"
alice_cred = ITPortalToolCredential(tool_id=10, scope="user", user_id=2, is_active=True, login_method="email_password",
                                    login_identifier_encrypted=encrypt_secret("alice@shared"),
                                    password_encrypted=encrypt_secret("alice-pw"))
bob_cred = ITPortalToolCredential(tool_id=10, scope="user", user_id=3, is_active=True, login_method="email_password",
                                  login_identifier_encrypted=encrypt_secret("bob@shared"),
                                  password_encrypted=encrypt_secret("bob-pw"))
db.add_all([alice_cred, bob_cred])
db.commit()
A, B = alice_cred.id, bob_cred.id

got = IT._resolve_usage_event_credential(db, tool_id=10, user_id=3, explicit_credential_id=A)
check(got is not None and got.id == B, "usage/balance lookup: Bob naming Alice's credential id gets his own (was: Alice's)")
got = IT._resolve_usage_event_credential(db, tool_id=10, user_id=3, explicit_credential_id=B)
check(got.id == B, "usage/balance lookup: Bob's own id still works")
check(IT._credential_for_tool_by_id(db, 10, A).id == A, "server-derived lookup (subscription account match) unchanged")
from models_new import ITPortalToolAudit  # noqa: E402

db.add(ITPortalToolAudit(action="tool_launched", tool_id=10, actor_id=3, credential_id=A))
db.commit()
got = IT._resolve_usage_event_credential(db, tool_id=10, user_id=3, explicit_credential_id=A)
check(got.id == A, "...but an account Bob really launched from the dashboard (launch audit, 24 h) is accepted")
db.close()


def override_db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


vault = FastAPI()
vault.include_router(IT.router)
vault.dependency_overrides[get_operational_db] = override_db
vault.dependency_overrides[get_current_user_with_workplace_tools_access] = lambda: SessionLocal().get(User, 3)
vc = TestClient(vault)
now = int(time.time())
ticket = IT._sign_ticket({"kind": "extension_autofill", "toolId": 10, "userId": 3, "iat": now, "exp": now + 600})
body = {"tool_slug": "freepik", "hostname": "www.freepik.com", "page_url": "https://www.freepik.com/log-in",
        "extension_ticket": ticket}
r = vc.post("/api/it-tools/extension/credential", json=body, headers={"Origin": "https://dashboard.ritzmediaworld.in"})
check(r.status_code == 403 and "bob-pw" not in r.text, "dashboard page swapping its launch ticket for the password -> 403")
r = vc.post("/api/it-tools/extension/credential", json=body, headers={"Origin": "chrome-extension://abcdefghijklmnop"})
check(r.status_code == 200 and r.json()["credential"]["password"] == "bob-pw", "the extension (chrome-extension:// origin) still gets it")
os.environ["EXTENSION_ALLOWED_IDS"] = "pinnedextensionid"
r = vc.post("/api/it-tools/extension/credential", json=body, headers={"Origin": "chrome-extension://otherextension"})
check(r.status_code == 403, "with EXTENSION_ALLOWED_IDS set, another extension is refused")
del os.environ["EXTENSION_ALLOWED_IDS"]
for ep in ("totp", "otp", "auth-link"):
    r = vc.post(f"/api/it-tools/extension/{ep}", json=body, headers={"Origin": "https://evil.example"})
    check(r.status_code == 403, f"/extension/{ep} from a web page -> 403")

print("\nall round-2 checks passed")
