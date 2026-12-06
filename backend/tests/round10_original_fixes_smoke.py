"""Round 10 - the original audit's open bugs, fixed one by one (audit/round10/PROGRESS.md).
Grows with each fix.  Run from backend/:  python tests/round10_original_fixes_smoke.py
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
_n = [0]


def mk_user(name, **kw):
    _n[0] += 1
    with S() as s:
        u = User(email=f"{name.lower()}{_n[0]}@ritzmediaworld.com", name=name, hashed_password="x",
                 is_active=True, is_deleted=False, **kw)
        s.add(u)
        s.commit()
        return u


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


# ======================= BUG-009: usage reports keep events whose source is NULL ===================
from models_new import ITPortalTool, ITPortalToolCredential, ITPortalToolUsageEvent  # noqa: E402
from routers import it_tools_router as ITR  # noqa: E402

with S() as s:
    u9 = mk_user("Clicker")
    kt = ITPortalTool(name="Kling", slug="kling", category="AI", website_url="https://kling.ai",
                      launch_mode="extension_autofill", status="active", is_active=True)
    s.add(kt)
    s.flush()
    acct = ITPortalToolCredential(tool_id=kt.id, scope="company")
    s.add(acct)
    s.flush()
    today = date.today()
    s.add_all([
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=u9.id, event_type="generate_click",
                               event_date=today, status="settled", source=None, credits_burned=7),
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=u9.id, event_type="generate_click",
                               event_date=today, status="settled", source="expected_credit_lock", credits_burned=5),
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=u9.id, event_type="network_generation",
                               event_date=today, status="settled", source="expected_credit_lock", credits_burned=3),
    ])
    s.commit()
    kept = sorted(e.credits_burned for e in s.query(ITPortalToolUsageEvent).filter(ITR._not_expected_lock_click()).all())
check(kept == [3, 7], f"BUG-009: a generate_click with no source stays in the usage report; only expected-lock clicks drop ({kept})")
check(read("backend/routers/it_tools_router.py").count(".filter(_not_expected_lock_click())") == 3,
      "... all three usage-report queries use the shared NULL-safe filter")

# ======================= PERF-007: only single-seat launches lock the tool row =====================
launch_src = read("backend/routers/it_tools_router.py").split("def launch_tool(")[1].split("\n@router")[0]
first_q = launch_src.split("if tool and tool.single_seat:")[0]
check("with_for_update" not in first_q and "if tool and tool.single_seat:" in launch_src
      and ".populate_existing()\n            .with_for_update()" in launch_src,
      "PERF-007: launch reads the tool without a lock; only a single-seat tool is re-read FOR UPDATE")

# ======================= BUG-022: a generation claim is taken under a row lock ======================
from models_new import GenerationRecord  # noqa: E402
from routers import generation_records_router as GRR  # noqa: E402

gr_src = read("backend/routers/generation_records_router.py")
for fn in ("def claim_generation(", "def revoke_generation_claim("):
    body = gr_src.split(fn)[1].split("\n@router")[0]
    check(".with_for_update()" in body.split("if not generation:")[0], f"BUG-022: {fn[4:-1]} loads the generation FOR UPDATE")
claimer_a, claimer_b = mk_user("ClaimA"), mk_user("ClaimB")
with S() as s:
    g = GenerationRecord(provider=GRR.KLING_PROVIDER, provider_task_id="claim-1", ingestion_source="extension",
                         capture_status="active", ownership_status="unknown", metadata_json={})
    s.add(g)
    s.commit()
    gid = g.id
with S() as s:
    GRR.claim_generation(gid, db=s, current_user=s.get(User, claimer_a.id))
with S() as s:
    check(status_of(GRR.claim_generation, gid, db=s, current_user=s.get(User, claimer_b.id)) == 409,
          "... a second claimer gets 409 and the first owner is kept")
    check(s.get(GenerationRecord, gid).owner_user_id == claimer_a.id, "... owner is still the first claimer")

# ======================= REL-007: a failed recovery import rolls back and is marked failed ===========
from models_new import GenerationRecoveryAudit  # noqa: E402
from utils import generation_recovery as GREC  # noqa: E402

rec_admin = mk_user("RecAdmin", is_admin=True)
with S() as s:
    ev = ITPortalToolUsageEvent(tool_id=kt.id, credential_id=acct.id, user_id=u9.id, event_type="generate_click",
                                event_date=today, status="settled", source="asset_history_discovered", generation_id="R1")
    s.add(ev)
    s.flush()
    aud = GenerationRecoveryAudit(action_type="import", requested_by_admin_id=rec_admin.id, date_from=today, date_to=today,
                                  report_json={"missing_candidates": [
                                      {"missing_reason": GREC.MISSING_REASON_NO_GENERATION_RECORD, "source_usage_event_id": ev.id}]})
    s.add(aud)
    s.commit()
    audit_id = aud.id


def _half_then_boom(session, usage_event, assign_owner=False):
    session.add(GenerationRecord(provider="kling", provider_task_id="half-import", ingestion_source="recovered",
                                 capture_status="active", ownership_status="unknown", metadata_json={}))
    session.flush()
    raise RuntimeError("boom mid-import")


saved_sync, saved_valid = GREC.sync_generation_record_from_usage_event, GREC._snapshot_has_valid_identity
GREC.sync_generation_record_from_usage_event, GREC._snapshot_has_valid_identity = _half_then_boom, (lambda item: True)
try:
    with S() as s:
        try:
            GREC.import_generation_recovery_audit(s, audit_id=audit_id, requested_by_admin_id=rec_admin.id)
            raised = False
        except RuntimeError:
            raised = True
finally:
    GREC.sync_generation_record_from_usage_event, GREC._snapshot_has_valid_identity = saved_sync, saved_valid
with S() as s:
    a = s.get(GenerationRecoveryAudit, audit_id)
    half = s.query(GenerationRecord).filter(GenerationRecord.provider_task_id == "half-import").count()
check(raised and a.status == "failed" and "boom" in (a.error_message or ""),
      f"REL-007: a failing import ends 'failed' with the error, not stuck at 'started' ({a.status})")
check(half == 0, "... and its half-done writes are rolled back, not committed")

# ======================= SEC-046: no open redirect on /api/files/open, /thumbnail, /download =========
from types import SimpleNamespace as _NS  # noqa: E402

from routers import upload as UPL  # noqa: E402


def _req(**headers):
    return _NS(headers={k.replace("_", "-"): v for k, v in headers.items()}, url=_NS(hostname="dash.example"))


evil = "https://evil.example/login"
for name, call in (
    ("open", lambda r: UPL.open_file(request=r, url=evil, path=None, sig=None, _current_user=None)),
    ("download", lambda r: UPL.download_file(request=r, filename=None, url=evil, path=None, sig=None, _current_user=None)),
):
    from_email = call(_req(sec_fetch_site="none", sec_fetch_dest="document"))
    from_site = call(_req(sec_fetch_site="cross-site", sec_fetch_dest="document"))
    no_meta = call(_req())
    from_dash = call(_req(sec_fetch_site="same-origin", sec_fetch_dest="document"))
    old_browser_dash = call(_req(referer="https://dash.example/app"))
    check(from_email.status_code == 200 and b"evil.example" in from_email.body and b"outside RMW" in from_email.body
          and from_site.status_code == 200 and no_meta.status_code == 200,
          f"SEC-046: /api/files/{name} from an email / other site shows the 'leaving RMW' page, no silent redirect")
    check(from_dash.status_code == 307 and old_browser_dash.status_code == 307,
          f"... from the dashboard itself it still redirects (307) as before")
thumb_img = UPL.thumbnail_file(request=_req(sec_fetch_site="cross-site", sec_fetch_dest="image"), url=evil, path=None, width=360, _current_user=None)
thumb_nav = UPL.thumbnail_file(request=_req(sec_fetch_site="cross-site", sec_fetch_dest="document"), url=evil, path=None, width=360, _current_user=None)
check(thumb_img.status_code == 307 and thumb_nav.status_code == 200,
      "... /thumbnail: an <img> load still redirects, a top-level navigation gets the leaving page")
xss = UPL.open_file(request=_req(), url='https://x.example/"><script>alert(1)</script>', path=None, sig=None, _current_user=None)
check(b"<script>alert" not in xss.body, "... the leaving page escapes the URL")

# ======================= SEC-050: /sync/cursor needs an identified caller and their own account =====
from starlette.requests import Request as _StarReq  # noqa: E402

from providers.freepik import router as FPR  # noqa: E402

with S() as s:
    fp_tool = ITPortalTool(name="Freepik", slug="freepik", category="AI", website_url="https://freepik.com",
                           launch_mode="extension_autofill", status="active", is_active=True)
    s.add(fp_tool)
    s.flush()
    fp_other_cred = ITPortalToolCredential(tool_id=fp_tool.id, scope="company")
    s.add(fp_other_cred)
    s.commit()
    fp_other_id = fp_other_cred.id
anon_req = _StarReq({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""})
cursor_in = FPR.SyncCursorIn(credential_id=fp_other_id, status="ok")
with S() as s:
    anon_code = status_of(FPR.report_sync_cursor, cursor_in, anon_req, db=s)
from providers.freepik.models import FreepikSyncCursor as _FSC  # noqa: E402

with S() as s:
    anon_rows = s.query(_FSC).filter(_FSC.credential_id == fp_other_id).count()
check(anon_code in (401, 403) and anon_rows == 0,
      f"SEC-050: an anonymous /sync/cursor report is refused ({anon_code}) and nothing is written")
stranger = mk_user("Stranger")
saved_actor = FPR.resolve_freepik_actor
FPR.resolve_freepik_actor = lambda **kw: kw["db"].get(User, stranger.id)
try:
    with S() as s:
        foreign_code = status_of(FPR.report_sync_cursor, cursor_in, anon_req, db=s)
finally:
    FPR.resolve_freepik_actor = saved_actor
check(foreign_code in (400, 403), f"... a signed-in user can't move another account's cursor ({foreign_code})")
for prov in ("envato", "freepik", "heygen", "higgsfield"):
    body = read(f"backend/providers/{prov}/router.py").split('@router.post("/sync/cursor"')[1].split("\n@router")[0]
    check("except HTTPException" not in body and "explicit_credential_id=payload.credential_id" in body,
          f"... {prov}: actor is mandatory and the credential is checked")

# ======================= SEC-030: generation output links only for Usage & Spend or the owner ========
from providers.freepik.models import FreepikGeneration  # noqa: E402
from routers import credit_report_router as CRR  # noqa: E402

out_owner, out_other, out_admin = mk_user("OutOwner"), mk_user("OutOther"), mk_user("OutAdmin", is_admin=True)
with S() as s:
    fg = FreepikGeneration(owner_user_id=out_owner.id, creation_id="sec030-1", raw_url="https://cdn.freepik.example/out.png")
    s.add(fg)
    s.commit()
    fg_id = fg.id
with S() as s:
    other_url = status_of(CRR.generation_output_url, "Freepik", fg_id, db=s, current_user=s.get(User, out_other.id))
    other_dl = status_of(CRR.generation_output_download, "Freepik", fg_id, db=s, current_user=s.get(User, out_other.id))
with S() as s:
    owner_res = CRR.generation_output_url("Freepik", fg_id, db=s, current_user=s.get(User, out_owner.id))
with S() as s:
    admin_res = CRR.generation_output_url("Freepik", fg_id, db=s, current_user=s.get(User, out_admin.id))
check(other_url == 404 and other_dl == 404,
      f"SEC-030: another employee can't open or download someone else's output by id ({other_url}/{other_dl})")
check(owner_res["url"] == "https://cdn.freepik.example/out.png" and admin_res["url"] == owner_res["url"],
      "... the owner and Usage & Spend users (here an admin) still can")

# ======================= REL-010: OTLP gzip is checked whole; no DB connection held during the read ====
import gzip as _gz  # noqa: E402

from providers.claude_code import router as CCR  # noqa: E402

one = _gz.compress(b'{"a":1,')
two = _gz.compress(b'"b":2}')
check(CCR._gunzip_capped(one + two, 1000) == b'{"a":1,"b":2}', "REL-010: a multi-member gzip body is read whole (was only the first member)")
check(status_of(CCR._gunzip_capped, _gz.compress(b'{"resourceLogs": []}')[:-6], 1000) == 400,
      "... a truncated gzip body is a 400, not half a batch")
check(status_of(CCR._gunzip_capped, one + two, 10) == 413, "... the size cap still covers all members together")
check(CCR._gunzip_capped(one + b"\x00\x00", 1000) == b'{"a":1,', "... trailing zero padding is accepted")
cc_src = read("backend/providers/claude_code/router.py").split("async def receive_logs(")[1].split("\ndef _receive_logs_sync")[0]
check("_check_token_then_release" in cc_src and "resolved" not in cc_src.split("_read_json_body")[1],
      "... the token check releases the pooled connection before the body is read")

# ======================= BUG-010: one OTP / auth link per launch ticket, across workers ================
import time as _time  # noqa: E402

from utils import ticket_claims as TC  # noqa: E402

tick = "header.payload.sig-otp-1"
exp = int(_time.time()) + 600
with S() as s1, S() as s2:  # two sessions = two workers
    first = TC.claim_ticket(s1, "otp", tick, user_id=u9.id, exp_epoch=exp)
    second = TC.claim_ticket(s2, "otp", tick, user_id=u9.id, exp_epoch=exp)
    used_seen_elsewhere = TC.ticket_used(s2, "otp", tick)
    other_kind = TC.claim_ticket(s2, "auth_link", tick, user_id=u9.id, exp_epoch=exp)
check(first and not second, "BUG-010: the same ticket can be claimed only once, even from another worker's session")
check(used_seen_elsewhere and other_kind, "... the pre-check sees it everywhere; OTP and auth-link are tracked separately")
with S() as s:
    s.add(TC.ConsumedExtensionTicket(kind="otp", ticket_digest="old", claimed_at=datetime.utcnow() - timedelta(days=2),
                                     expires_at=datetime.utcnow() - timedelta(days=1)))
    s.commit()
    TC.claim_ticket(s, "otp", "another-ticket", exp_epoch=exp)
    check(s.query(TC.ConsumedExtensionTicket).filter_by(ticket_digest="old").count() == 0, "... expired claims are purged")
itr_src = read("backend/routers/it_tools_router.py")
check("_otp_consumed_tickets" not in itr_src and "_auth_link_consumed_tickets" not in itr_src
      and itr_src.count('claim_ticket, db, "otp"') == 1 and itr_src.count('claim_ticket, db, "auth_link"') == 1,
      "... the per-process dicts are gone; both endpoints claim through the database")

# ======================= SEC-048: the auto-login page is single-use and only for its own user =========
with S() as s:
    auto_tool = ITPortalTool(name="AutoTool", slug="autotool", category="AI", website_url="https://auto.example",
                             launch_mode="automation", status="active", is_active=True)
    s.add(auto_tool)
    s.flush()
    auto_user = s.get(User, mk_user("AutoUser").id)
    auto_other = s.get(User, mk_user("AutoOther").id)
    s.add(ITPortalToolCredential(tool_id=auto_tool.id, scope="user", user_id=auto_user.id))
    s.commit()
    auto_tool_id, auto_uid, auto_oid = auto_tool.id, auto_user.id, auto_other.id


def _launch_ticket():
    return ITR._sign_ticket({"kind": "automation_launch", "toolId": auto_tool_id, "userId": auto_uid,
                             "exp": int(_time.time()) + 60, "n": _time.time_ns()})


saved_render, saved_enforce, saved_cred = ITR._render_auto_login_page, ITR.enforce_workplace_tools_access, ITR._resolve_tool_credential
ITR._render_auto_login_page = lambda tool, cred: "<html>login page</html>"
ITR.enforce_workplace_tools_access = lambda user, db: None
ITR._resolve_tool_credential = lambda db, tool_id, user_id: _NS(id=1, scope="user", user_id=user_id)
try:
    t1 = _launch_ticket()
    with S() as s:
        no_session = status_of(ITR.launch_with_ticket, t1, db=s, session_user=None)
        wrong_user = status_of(ITR.launch_with_ticket, t1, db=s, session_user=s.get(User, auto_oid))
        first_open = status_of(ITR.launch_with_ticket, t1, db=s, session_user=s.get(User, auto_uid))
        replay = status_of(ITR.launch_with_ticket, t1, db=s, session_user=s.get(User, auto_uid))
finally:
    ITR._render_auto_login_page, ITR.enforce_workplace_tools_access, ITR._resolve_tool_credential = saved_render, saved_enforce, saved_cred
check(no_session == 403 and wrong_user == 403,
      f"SEC-048: /launch/<ticket> refuses a browser with no session or another user's session ({no_session}/{wrong_user})")
check(first_open == 200 and replay == 410, f"... opens once for its own user, then the same link is refused ({first_open}/{replay})")

# ======================= SEC-060: Sheet Activity scope + who may register a spreadsheet ===============
from models_new import SheetActivity, TrackedSheet, TrackedSheetMember  # noqa: E402
from routers import sheet_activity_router as SAR  # noqa: E402
from routers import sheets_router as SHR  # noqa: E402

viewer_open, viewer_closed = mk_user("SheetOpen"), mk_user("SheetClosed")
with S() as s:
    ts = TrackedSheet(name="Ops", sheet_type=SHR.S.SHEET_TYPES[0], spreadsheet_id="SPREAD-ONE", url="https://docs.google.com/x",
                      tabs_json=[], mapping_json={}, statuses_json=[], config_json={})
    s.add(ts)
    s.flush()
    s.add_all([TrackedSheetMember(sheet_id=ts.id, user_id=viewer_open.id, can_open=True, can_open_google=True, can_edit_settings=False),
               TrackedSheetMember(sheet_id=ts.id, user_id=viewer_closed.id, can_open=False, can_open_google=False, can_edit_settings=False)])
    s.commit()
    scope_open = SAR._scope(s, s.get(User, viewer_open.id))
    scope_closed = SAR._scope(s, s.get(User, viewer_closed.id))
check(scope_open == frozenset({"SPREAD-ONE"}) and scope_closed == frozenset(),
      "SEC-060: Sheet Activity only covers sheets the member may 'open' (open switched off -> no history)")

adder = mk_user("SheetAdder")
saved_parse, saved_poll, saved_valid = SHR.S.parse_spreadsheet_id, SHR.S.poll_sheet, SHR._validated
SHR.S.parse_spreadsheet_id = lambda url: url.rsplit("/", 1)[-1]
SHR._validated = lambda tabs, mapping, statuses, sheet_type: ([{"name": "Main", "tracked": True}], {}, [])
try:
    with S() as s:
        s.add(SheetActivity(event_id="ev-r10-1", spreadsheet_id="SPREAD-TRACKED", sheet_name="Main",
                            change_type=next(iter(SAR.svc.CHANGE_TYPES)), timestamp=datetime.utcnow()))
        s.commit()
    body = SHR.SheetIn(name="Mine", sheetType=SHR.S.SHEET_TYPES[0], url="https://docs.google.com/d/SPREAD-TRACKED", tabs=[])
    with S() as s:
        tracked_code = status_of(SHR.create_sheet, body, db=s, actor=s.get(User, adder.id))
    SHR.S.poll_sheet = lambda db, sheet, force=False: {"error": "This spreadsheet is not shared"}
    body2 = SHR.SheetIn(name="Guess", sheetType=SHR.S.SHEET_TYPES[0], url="https://docs.google.com/d/SPREAD-PRIVATE", tabs=[])
    with S() as s:
        private_code = status_of(SHR.create_sheet, body2, db=s, actor=s.get(User, adder.id))
    with S() as s:
        left = s.query(TrackedSheet).filter(TrackedSheet.spreadsheet_id == "SPREAD-PRIVATE").count()
finally:
    SHR.S.parse_spreadsheet_id, SHR.S.poll_sheet, SHR._validated = saved_parse, saved_poll, saved_valid
check(tracked_code == 403, f"... a non-admin can't register a spreadsheet whose edit history is already tracked ({tracked_code})")
check(private_code == 400 and left == 0, f"... and a sheet that can't be read is not left registered ({private_code}, {left} left)")

# ======================= SEC-020: vault + ticket keys (no data loss, no dev key in production) =========
import base64 as _b64  # noqa: E402
import hashlib as _hl  # noqa: E402
import hmac as _hm  # noqa: E402

from cryptography.fernet import Fernet as _Fernet  # noqa: E402

from utils import credential_crypto as CC  # noqa: E402

_env_keys = ("SECRET_KEY", "TOOL_CREDENTIAL_ENCRYPTION_KEY", "TOOL_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS",
             "TOOL_CREDENTIAL_LAUNCH_SECRET", "ENVIRONMENT")
_saved_env = {k: os.environ.get(k) for k in _env_keys}


def _set_env(**values):
    for k in _env_keys:
        os.environ.pop(k, None)
    os.environ.update({k: v for k, v in values.items() if v is not None})


try:
    _set_env(SECRET_KEY="old-secret-key", ENVIRONMENT="development")
    old_style = _Fernet(CC._derive_fernet_key("old-secret-key")).encrypt(b"tool-password").decode()  # stored before
    check(CC.decrypt_secret(old_style) == "tool-password", "SEC-020: a credential stored the old way still decrypts")
    new_key = _Fernet.generate_key().decode()
    _set_env(SECRET_KEY="old-secret-key", TOOL_CREDENTIAL_ENCRYPTION_KEY=new_key, ENVIRONMENT="development")
    check(CC.decrypt_secret(old_style) == "tool-password",
          "... after moving to a dedicated key the old values still decrypt (no data loss)")
    rotated = CC.reencrypt(old_style)
    check(_Fernet(new_key.encode()).decrypt(rotated.encode()) == b"tool-password", "... and reencrypt() moves a value to the new key")
    _set_env(ENVIRONMENT="production")
    try:
        CC.encrypt_secret("x")
        refused = False
    except RuntimeError:
        refused = True
    check(refused, "... production with no key at all refuses the built-in dev key")

    # Launch tickets: own derived key; an old raw-SECRET_KEY ticket is still accepted.
    _set_env(SECRET_KEY="old-secret-key", ENVIRONMENT="development")
    now_ticket = ITR._sign_ticket({"kind": "x", "exp": int(_time.time()) + 60})
    body = now_ticket.split(".")[0]
    old_sig = _b64.urlsafe_b64encode(_hm.new(b"old-secret-key", body.encode(), _hl.sha256).digest()).decode().rstrip("=")
    check(now_ticket.split(".")[1] != old_sig, "... tickets are no longer signed with the raw SECRET_KEY (shared with sessions)")
    check(ITR._decode_ticket(f"{body}.{old_sig}")["kind"] == "x" and ITR._decode_ticket(now_ticket)["kind"] == "x",
          "... but tickets signed before the deploy are still accepted (24 h usage tickets keep working)")
    _set_env(ENVIRONMENT="production")
    check(status_of(ITR._sign_ticket, {"kind": "x"}) == 503, "... and production with no secret refuses the dev ticket key")
finally:
    for k, v in _saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

# ======================= SEC-051: output download checks the IP it actually connected to =============
from utils.credit_report import output_media as OM  # noqa: E402


class _Stream:
    def __init__(self, ip):
        self.ip = ip

    def get_extra_info(self, name):
        return (self.ip, 443) if name == "server_addr" else None


class _Resp:
    def __init__(self, ip):
        self.extensions = {"network_stream": _Stream(ip)}
        self.closed = False
        self.is_redirect, self.headers, self.status_code = False, {}, 200

    def close(self):
        self.closed = True


class _Client:
    def __init__(self, ip):
        self.ip, self.last = ip, None

    def build_request(self, method, url):
        return url

    def send(self, req, stream=True):
        self.last = _Resp(self.ip)
        return self.last

    def close(self):
        pass


saved_pub, saved_client = OM._public_host, OM.httpx.Client
OM._public_host = lambda url: True  # the name check passed ...
try:
    OM.httpx.Client = lambda **kw: _Client("169.254.169.254")  # ... but the connection went to the metadata IP
    try:
        OM.open_output_stream("https://rebind.example/out.mp4")
        rebound = None
    except OM.OutputFetchError as exc:
        rebound = str(exc)
    OM.httpx.Client = lambda **kw: _Client("93.184.216.34")
    ok_resp, _cl = OM.open_output_stream("https://cdn.example/out.mp4")
finally:
    OM._public_host, OM.httpx.Client = saved_pub, saved_client
check(rebound == "Output host is not allowed", "SEC-051: a DNS answer that flips to an internal IP after the check is refused")
check(ok_resp.status_code == 200 and not ok_resp.closed, "... a public host still streams")

# ======================= LEAK-009: tickets accepted from headers (kept out of access logs) =============
from routers import clients_router as CLR  # noqa: E402
from routers import tasks_router as TKR  # noqa: E402

seen_tickets = []


class _Stop(Exception):
    pass


def _capture_actor(**kw):
    seen_tickets.append((kw["usage_ticket"], kw["extension_ticket"]))
    raise _Stop()


for mod, fn in ((CLR, "list_active_clients_for_generation"), (TKR, "get_my_active_tasks_for_generation")):
    saved = (mod.resolve_generation_gate_tool, mod._resolve_usage_event_actor)
    mod.resolve_generation_gate_tool, mod._resolve_usage_event_actor = (lambda db, slug: object()), _capture_actor
    try:
        for kwargs in ({"usage_ticket": None, "extension_ticket": None, "x_usage_ticket": "HDR-U", "x_extension_ticket": "HDR-E"},
                       {"usage_ticket": "Q-U", "extension_ticket": "Q-E", "x_usage_ticket": None, "x_extension_ticket": None}):
            try:
                getattr(mod, fn)(request=None, tool_slug="kling", db=None, **kwargs)
            except _Stop:
                pass
    finally:
        mod.resolve_generation_gate_tool, mod._resolve_usage_event_actor = saved
check(seen_tickets == [("HDR-U", "HDR-E"), ("Q-U", "Q-E")] * 2,
      f"LEAK-009: /api/clients/active and /api/tasks/my-active read tickets from headers; old query form still works ({seen_tickets})")
ext_src = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "browser-extension").glob("tool-hub-autologin*/*.js"))
check("params.set('usage_ticket'" not in ext_src and "params.set('extension_ticket'" not in ext_src
      and ext_src.count("ticketHeaders['X-Usage-Ticket']") == 42,
      "... and both extension folders send them as headers at all 42 call sites")

# ======================= BUG-007 + BUG-008: Kling history-scan owner and IST event dates (real route) ==
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from database_config import get_operational_db  # noqa: E402

with S() as s:
    kling_tool = s.get(ITPortalTool, kt.id)
    kling_tool.launch_mode = "extension_autofill"
    shared_acct = ITPortalToolCredential(tool_id=kt.id, scope="company")  # two people start jobs here
    s.add(shared_acct)
    s.flush()
    starter_b = mk_user("StarterB")
    s.add_all([
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=shared_acct.id, user_id=u9.id, event_type="generate_click",
                               event_date=today, status="settled", source="generate_intent", generation_id="SH-1"),
        ITPortalToolUsageEvent(tool_id=kt.id, credential_id=shared_acct.id, user_id=starter_b.id, event_type="generate_click",
                               event_date=today, status="settled", source="generate_intent", generation_id="SH-2"),
    ])
    s.commit()
    shared_id, acct_id = shared_acct.id, acct.id
scanner = mk_user("Scanner")
route = {"cred": acct_id}


def _route_db():
    d = S()
    try:
        yield d
    finally:
        d.close()


saved_route = (ITR._find_extension_tool, ITR._resolve_usage_event_actor, ITR.enforce_workplace_tools_access,
               ITR._resolve_usage_event_credential)
ITR._find_extension_tool = lambda db, payload: db.get(ITPortalTool, kt.id)
ITR._resolve_usage_event_actor = lambda **kw: kw["db"].get(User, scanner.id)
ITR.enforce_workplace_tools_access = lambda user, db: None
ITR._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: db.get(ITPortalToolCredential, route["cred"])
main.app.dependency_overrides[get_operational_db] = _route_db
api = TestClient(main.app)
# 20:00 UTC = 01:30 IST the NEXT day.
late_utc = datetime.combine(today - timedelta(days=3), datetime.min.time()) + timedelta(hours=20)
occurred_ms = int(late_utc.replace(tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000)


def _history(gen):
    return api.post("/api/it-tools/extension/usage-event", json={
        "tool_slug": "kling", "hostname": "kling.ai", "usage_ticket": "t", "event_type": "generate_click",
        "status": "settled", "generation_id": gen, "source": "asset_history_discovered", "credits_burned": 10,
        "prompt_text": "a scanned job", "metadata": {"occurredAt": occurred_ms}})


try:
    _history("HIST-WARMUP")  # first call on the single-connection test SQLite (see round9_mediums_smoke)
    r_sole = _history("HIST-SOLE")
    route["cred"] = shared_id
    r_shared = _history("HIST-SHARED")
finally:
    (ITR._find_extension_tool, ITR._resolve_usage_event_actor, ITR.enforce_workplace_tools_access,
     ITR._resolve_usage_event_credential) = saved_route
    main.app.dependency_overrides.clear()
with S() as s:
    ev_sole = s.query(ITPortalToolUsageEvent).filter_by(generation_id="HIST-SOLE").one()
    ev_shared = s.query(ITPortalToolUsageEvent).filter_by(generation_id="HIST-SHARED").one()
check(r_sole.status_code == 200 and ev_sole.user_id == u9.id and ev_sole.metadata_json.get("discoveredByUserId") == scanner.id,
      f"BUG-007: a history-scan-only job goes to the account's one job starter, not the scanner ({r_sole.status_code}, user {ev_sole.user_id})")
check(ev_shared.user_id == scanner.id and ev_shared.metadata_json.get("ownerUncertain") is True,
      "... with two starters on the account it stays with the scanner, flagged owner-uncertain")
check(ev_sole.event_date == (late_utc + timedelta(minutes=330)).date() == today - timedelta(days=2),
      f"BUG-008: a job at 01:30 IST is dated that IST day, not the UTC day before ({ev_sole.event_date})")

# ======================= BUG-013: capture events with no resolved account are de-duplicated ===========
from sqlalchemy.exc import IntegrityError as _IE  # noqa: E402

import db_migrations as DBM  # noqa: E402
from providers.freepik.models import FreepikCaptureEvent  # noqa: E402
from providers.suno.models import SunoCaptureEvent  # noqa: E402


def _cap(model, cid, credential_id=None, provider="freepik"):
    return model(provider=provider, tool_id=kt.id, credential_id=credential_id, user_id=u9.id, event_date=today,
                 event_type="generation_completed", client_event_id=cid, payload_json={})


with S() as s:  # an older duplicate pair already in suno_capture_events (index can't be built there)
    s.add_all([_cap(SunoCaptureEvent, "dup-old", provider="suno"), _cap(SunoCaptureEvent, "dup-old", provider="suno")])
    s.commit()
with engine.begin() as conn:
    skipped = DBM.ensure_null_credential_capture_indexes(conn)
check(skipped == ["suno_capture_events"], f"BUG-013: the migration skips (not fails on) a table with old duplicates ({skipped})")
with S() as s:
    s.add(_cap(FreepikCaptureEvent, "same-event"))
    s.commit()
    s.add(_cap(FreepikCaptureEvent, "same-event"))
    try:
        s.commit()
        second_stored = True
    except _IE:
        s.rollback()
        second_stored = False
    s.add(_cap(FreepikCaptureEvent, "same-event", credential_id=acct_id))
    s.commit()  # the same id under a real account is a different key - still allowed
check(not second_stored, "... a second copy of an event with no resolved account is refused (the ingest reports it as duplicate)")
check(len(DBM.NULL_CREDENTIAL_CAPTURE_TABLES) == 11, "... all 11 capture-event tables are covered")

# ======================= BUG-014: a normalization that loses an insert race is retried as an update ===
from providers.normalize_retry import normalize_with_race_retry  # noqa: E402

attempts = []


def _racy_normalize(db, event):
    """First call: a concurrent winner already holds this generation -> our INSERT collides.
    Second call: the winner's row is visible, so the normalizer updates it."""
    attempts.append(1)
    existing = db.query(FreepikGeneration).filter_by(creation_id="race-1").first()
    if len(attempts) == 1:
        db.add(FreepikGeneration(creation_id="race-1", status="processing"))  # the loser's INSERT
        db.flush()
    existing.status = event["status"]  # the update path
    return existing


with S() as s:
    s.add(FreepikGeneration(creation_id="race-1", status="processing"))  # the race winner
    s.commit()
with S() as s:
    result = normalize_with_race_retry(s, _racy_normalize, {"status": "completed"})
    s.commit()
with S() as s:
    final = s.query(FreepikGeneration).filter_by(creation_id="race-1").all()
check(len(attempts) == 2 and result is not None and len(final) == 1 and final[0].status == "completed",
      f"BUG-014: the losing event is retried once and its newer snapshot lands (status {final[0].status}, {len(attempts)} tries)")
norm_src = {p: read(f"backend/providers/{p}/normalization.py") for p in
            ("elevenlabs", "envato", "epidemicsound", "flow", "freepik", "grammarly_docs", "heygen", "higgsfield", "splice", "suno")}
check(all("normalize_with_race_retry(db, normalize_capture_event, event)" in t for t in norm_src.values()),
      "... all 10 providers' batch normalizers use the retry")


def _always_fails(db, event):
    raise ValueError("bad payload")


with S() as s:
    try:
        normalize_with_race_retry(s, _always_fails, {})
        other_raised = False
    except ValueError:
        other_raised = True
check(other_raised, "... any other error is not retried and still counts as an error")

# ======================= Dashboard: BUG-026, BUG-027, PERF-010 (source checks) ======================
DASH = ROOT / "my-dashboard/src"
tp = (DASH / "components/leftsidebar/compofleftsidebar/trending/TrendingsPanel.jsx").read_text(encoding="utf-8")
lm = tp.split("const loadMoreAssets = useCallback(")[1].split("}, [")[0]
check("const requestFilterKey = databankFilterKeyRef.current;" in lm
      and lm.index("if (databankFilterKeyRef.current !== requestFilterKey) return;") < lm.index("setAssets((prev)"),
      "BUG-026: a Databank 'load more' answer for old filters is dropped before it is merged")
tj = (DASH / "components/leftsidebar/compofleftsidebar/workspace/Tools.jsx").read_text(encoding="utf-8")
refresh = tj.split("const refreshUsage = () => {")[1].split("return controller;")[0]
lh = refresh.split("itToolsAPI.getLaunchHistory({")[1]
check("signal: controller.signal," in lh.split("})")[0] and "if (controller.signal.aborted) return;" in lh,
      "BUG-027: the polled launch-history refresh is aborted with the filters and ignores a stale answer")
check("document.visibilityState === 'hidden') return null;" in refresh, "PERF-010: the Tools usage poll skips hidden tabs")
tabs_dir = DASH / "components/leftsidebar/compofleftsidebar/workspace/tabs"
unguarded = []
for f in tabs_dir.rglob("*.jsx"):
    src = f.read_text(encoding="utf-8")
    if "setInterval(" in src and "visibilityState" not in src and "document.hidden" not in src:
        rest = [ln for ln in src.splitlines() if "setInterval(" in ln and "whenVisible(" not in ln and "setNow(" not in ln]
        if rest:
            unguarded.append((f.name, rest))
check(not unguarded, f"... every capture-center poll skips hidden tabs and never overlaps itself ({unguarded})")

# ======================= SEC-057: launch tickets never in the third-party tool's query string =========
tools_builder = tj.split("const buildExtensionLaunchUrl")[1].split("const resolveExtensionLaunchUrl")[0] if "SEC-057" in (
    tj := (DASH / "components/leftsidebar/compofleftsidebar/workspace/Tools.jsx").read_text(encoding="utf-8")) else ""
check("url.searchParams.set('rmw_extension_ticket'" not in tools_builder and "url.searchParams.set('rmw_usage_ticket'" not in tools_builder
      and "params.set('rmw_extension_ticket', extensionTicket)" in tools_builder,
      "SEC-057: the dashboard puts launch tickets only in the #fragment (never sent to the tool's server)")
for folder in ("tool-hub-autologin", "tool-hub-autologin-updater-test"):
    bm = (ROOT / "browser-extension" / folder / "background-main.js").read_text(encoding="utf-8")
    fn = bm.split("function appendExtensionLaunchParamsToUrl")[1].split("\nfunction ")[0]
    check("url.searchParams.set('rmw_extension_ticket'" not in fn and "url.searchParams.set('rmw_usage_ticket'" not in fn
          and "hashParams.set('rmw_extension_ticket', ticket)" in fn, f"... and so does the extension ({folder})")

# ======================= LEAK-006: auto-login page watchers sleep once settled ======================
no_cleanup = []
for folder in ("tool-hub-autologin", "tool-hub-autologin-updater-test"):
    for f in sorted((ROOT / "browser-extension" / folder).glob("content-*.js")):
        src = f.read_text(encoding="utf-8")
        if "STATE.observer = new MutationObserver" in src and "STATE.keepAliveTimer = window.setInterval" in src:
            if "LEAK-006 (round 10)" not in src and "STATE.observer.disconnect()" not in src:
                no_cleanup.append(f"{folder}/{f.name}")
check(not no_cleanup, f"LEAK-006: every auto-login script stops its page-wide observer + keep-alive once settled ({no_cleanup})")

# ======================= LEAK-007: the extension release signing key is stored encrypted =============
import importlib.util as _ilu  # noqa: E402
import tempfile as _tf  # noqa: E402

from cryptography.hazmat.primitives import serialization as _ser  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec as _ec  # noqa: E402

_spec = _ilu.spec_from_file_location("release_extension", ROOT / "browser-extension" / "release_extension.py")
REL = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(REL)
with _tf.TemporaryDirectory() as _d:
    key_file = Path(_d) / "private_key.pem"
    plain = _ec.generate_private_key(_ec.SECP256R1())
    key_file.write_bytes(plain.private_bytes(_ser.Encoding.PEM, _ser.PrivateFormat.PKCS8, _ser.NoEncryption()))
    public_before = REL._public_b64(plain)
    _saved_pp = os.environ.get(REL.PASSPHRASE_ENV)
    os.environ[REL.PASSPHRASE_ENV] = "a-long-test-passphrase"
    try:
        REL.encrypt_key(_NS(key=str(key_file)))
        encrypted_text = key_file.read_text()
        loaded = REL._load_key(key_file)
        os.environ[REL.PASSPHRASE_ENV] = "the-wrong-passphrase!"
        try:
            REL._load_key(key_file)
            wrong_refused = False
        except SystemExit:
            wrong_refused = True
    finally:
        if _saved_pp is None:
            os.environ.pop(REL.PASSPHRASE_ENV, None)
        else:
            os.environ[REL.PASSPHRASE_ENV] = _saved_pp
check("ENCRYPTED PRIVATE KEY" in encrypted_text and REL._public_b64(loaded) == public_before,
      "LEAK-007: encrypt-key stores the signing key encrypted and keeps the same public key (releases keep verifying)")
check(wrong_refused, "... a wrong passphrase can't load it")
rel_src = (ROOT / "browser-extension" / "release_extension.py").read_text(encoding="utf-8")
check("serialization.NoEncryption()" not in rel_src, "... and init-key never writes a plain key any more")

# ======================= SEC-061: the SEC-001 fix ships - version raised, release guard ===============
import json as _json  # noqa: E402

for folder, version in (("tool-hub-autologin-updater-test", "0.1.104"), ("tool-hub-autologin", "0.1.92")):
    mf = _json.loads((ROOT / "browser-extension" / folder / "manifest.json").read_text(encoding="utf-8"))
    check(REL._version_tuple(mf["version"]) >= REL._version_tuple(version), f"SEC-061: {folder} version raised ({mf['version']})")
    check(REL._wildcard_trust_problems(ROOT / "browser-extension" / folder) == [], f"... {folder} trusts no whole hosting domain")
with _tf.TemporaryDirectory() as _d:
    bad = Path(_d) / "content-dashboard.js"
    bad.write_text("const DASHBOARD_HOST_SUFFIXES = ['.workers.dev'];\n// comments may say *.workers.dev\n", encoding="utf-8")
    check(len(REL._wildcard_trust_problems(Path(_d))) == 1, "... and a build refuses a script that brings the wildcard trust back")

# ======================= SEC-059: Sheet Activity uses a key per spreadsheet ==========================
_saved_sa = {k: os.environ.get(k) for k in ("SHEET_ACTIVITY_WEBHOOK_SECRET", "SHEET_ACTIVITY_ACCEPT_SHARED_SECRET")}
os.environ["SHEET_ACTIVITY_WEBHOOK_SECRET"] = "master-secret-for-the-round-10-test"
os.environ.pop("SHEET_ACTIVITY_ACCEPT_SHARED_SECRET", None)
try:
    key_a = SAR.spreadsheet_key("SHEET-A")
    check(key_a != SAR.spreadsheet_key("SHEET-B") and key_a != os.environ["SHEET_ACTIVITY_WEBHOOK_SECRET"],
          "SEC-059: each spreadsheet gets its own key, different from the shared secret")
    check(status_of(SAR._check_secret, key_a, {"SHEET-A"}) == 200, "... its key posts for its own spreadsheet")
    check(status_of(SAR._check_secret, key_a, {"SHEET-B"}) == 401 and status_of(SAR._check_secret, key_a, {"SHEET-A", "SHEET-B"}) == 401,
          "... but not for another one (or a batch mixing in another)")
    check(status_of(SAR._check_secret, os.environ["SHEET_ACTIVITY_WEBHOOK_SECRET"], {"SHEET-B"}) == 200,
          "... the shared secret still works during the switch-over")
    os.environ["SHEET_ACTIVITY_ACCEPT_SHARED_SECRET"] = "0"
    check(status_of(SAR._check_secret, os.environ["SHEET_ACTIVITY_WEBHOOK_SECRET"], {"SHEET-B"}) == 401
          and status_of(SAR._check_secret, key_a, {"SHEET-A"}) == 200,
          "... and SHEET_ACTIVITY_ACCEPT_SHARED_SECRET=0 turns the shared secret off")
    with S() as s:
        os.environ.pop("SHEET_ACTIVITY_ACCEPT_SHARED_SECRET", None)
        rank_code = status_of(SHR.receive_ranking_results, SHR.RankingReportIn.model_construct(spreadsheetId="SHEET-B", tab="x"),
                              db=s, x_sheet_activity_secret=key_a)
    check(rank_code == 401, "... ranking results posted with another sheet's key are refused")
finally:
    for k, v in _saved_sa.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

# ======================= PERF-008: account-by-login lookups use an indexed keyed hash =================
from utils.credential_crypto import encrypt_secret as _enc  # noqa: E402

with S() as s:
    flow_t = ITPortalTool(name="Flow", slug="flow", category="AI", website_url="https://labs.google",
                          launch_mode="extension_autofill", status="active", is_active=True)
    s.add(flow_t)
    s.flush()
    creds = [ITPortalToolCredential(tool_id=flow_t.id, scope="company", is_active=True,
                                    login_identifier_encrypted=_enc(f"acct{i}@ritzmediaworld.com")) for i in range(6)]
    s.add_all(creds)
    s.commit()
    flow_tid = flow_t.id
    check(all(c.login_hash and c.login_hash_kid for c in creds), "PERF-008: saving a login fills its keyed hash (listener)")
    legacy = creds[5]
    s.query(ITPortalToolCredential).filter_by(id=legacy.id).update({"login_hash": None, "login_hash_kid": None})
    s.commit()
    legacy_id = legacy.id

decrypts = []
_saved_dec = ITR.decrypt_secret
ITR.decrypt_secret = lambda v: (decrypts.append(1), _saved_dec(v))[1]
try:
    with S() as s:
        hit = ITR._flow_account_for_login(s, flow_tid, "acct2@ritzmediaworld.com")
        first = len(decrypts)
        decrypts.clear()
        miss = ITR._flow_account_for_login(s, flow_tid, "someone@gmail.com")
        miss_cost = len(decrypts)
        s.commit()
        decrypts.clear()
        ITR._flow_account_for_login(s, flow_tid, "someone@gmail.com")
        healed_cost = len(decrypts)
        decrypts.clear()
        old_hit = ITR._flow_account_for_login(s, flow_tid, "ACCT5@ritzmediaworld.com ".strip().lower())
finally:
    ITR.decrypt_secret = _saved_dec
check(hit is not None and _saved_dec(hit.login_identifier_encrypted) == "acct2@ritzmediaworld.com" and first == 1,
      f"... a company login is found with ONE decrypt (was one per company account) - {first}")
check(miss is None and miss_cost == 1 and healed_cost == 0,
      f"... a non-company login costs one decrypt only while an old unhashed row exists, then none ({miss_cost} -> {healed_cost})")
check(old_hit is not None and old_hit.id == legacy_id, "... and the old row (hashed on the way) is still found")

# ======================= CHK-003: the extension command poll writes and reads less ===================
er_src = read("backend/routers/extension_release_router.py")
cmd_fn = er_src.split("def install_command(")[1].split("\n@router")[0]
check("now - install.last_seen_at >= LAST_SEEN_REFRESH" in cmd_fn and "_cached_release_facts(db)" in cmd_fn
      and "_min_version(db)" not in cmd_fn,
      "CHK-003: /installs/command refreshes last_seen at most every 10 min and reads release facts from a 30 s cache")
check(er_src.count("_clear_command_cache()  # CHK-003") == 3, "... publish, make-current and the minimum-version setting clear that cache at once")
upd = (ROOT / "browser-extension/tool-hub-autologin-updater-test/background-updater.js").read_text(encoding="utf-8")
check("const RMW_FORCE_POLL_MINUTES = 5;" in upd and "if (await chrome.alarms.get(RMW_FORCE_ALARM)) return;" in upd,
      "... and the extension polls every 5 min (was 1), spread out, without resetting its alarm on every wake-up")

# ======================= ARCH-006: login rate limits shared by all workers without Redis ==============
import asyncio as _aio  # noqa: E402

import database_config as _dbc  # noqa: E402
from routers import auth_router as AUR  # noqa: E402
from utils import cache as _cache_utils  # noqa: E402

_saved_session, _saved_redis = _dbc.OperationalSessionLocal, _cache_utils.redis_client
_dbc.OperationalSessionLocal, _cache_utils.redis_client = S, None
try:
    worker_a, worker_b = {}, {}  # two workers' own memory

    async def _hits():
        codes = []
        for cache in (worker_a, worker_b, worker_a, worker_b, worker_a):
            try:
                await AUR._check_simple_rate_limit("auth:test-shared-limit", attempts_limit=4, window_seconds=60,
                                                   local_cache=cache, message="slow down")
                codes.append(200)
            except HTTPException as exc:
                codes.append(exc.status_code)
        await AUR._bump_counter("auth:test-fail", 60)
        await AUR._bump_counter("auth:test-fail", 60)
        return codes, await AUR._read_counter("auth:test-fail")

    shared_codes, fail_count = _aio.run(_hits())
finally:
    _dbc.OperationalSessionLocal, _cache_utils.redis_client = _saved_session, _saved_redis
check(shared_codes == [200, 200, 200, 200, 429] and worker_a == {} and worker_b == {},
      f"ARCH-006: without Redis the login limit is counted once across workers (5th hit -> 429), not per worker ({shared_codes})")
check(fail_count == 2, "... and the failed-login counters are shared the same way")
from utils import db_counters as _dbcnt  # noqa: E402

with S() as s:
    s.add(__import__("models_new").RateLimitCounter(key="auth:old", count=99, window_ends_at=datetime.utcnow() - timedelta(seconds=1)))
    s.commit()
_dbc.OperationalSessionLocal = S
try:
    restarted = _dbcnt.bump("auth:old", 60)
finally:
    _dbc.OperationalSessionLocal = _saved_session
check(restarted == 1, "... an expired window starts again at 1")

# ======================= SEC-022: Kling ledger rows from the page are claims, not facts ===============
from utils import kling_trade_credits as KTC  # noqa: E402

with S() as s:
    s.add(GenerationRecord(provider="kling", provider_task_id="777000111", ingestion_source="extension",
                           capture_status="active", ownership_status="resolved", metadata_json={}, credits_burned=5))
    s.add(GenerationRecord(provider="kling", provider_task_id="777000222", ingestion_source="extension",
                           capture_status="active", ownership_status="resolved", metadata_json={}, credits_burned=5))
    s.commit()
    row = {"taskId": "777000111", "amount": -2500, "createTime": 1764000000000}
    split = [{"taskId": "777000222", "amount": -1000, "createTime": 1764000000000},
             {"taskId": "777000222", "amount": -500, "createTime": 1764000005000}]
    huge = [{"taskId": "777000333", "amount": -290000, "createTime": i} for i in range(3)]
    res = KTC.apply_kling_trade_rows(s, [row] * 20 + split + huge, actor_id=u9.id)
    s.commit()
    repeated = s.query(GenerationRecord).filter_by(provider_task_id="777000111").one().credits_burned
    split_total = s.query(GenerationRecord).filter_by(provider_task_id="777000222").one().credits_burned
check(repeated == 25, f"SEC-022: a ledger row repeated 20x in one report is counted once ({repeated}, not 500)")
check(split_total == 15, "... a genuine split charge (different time / amount) still adds up")
check(res["ignoredRows"] >= 20, "... and a generation whose total passes the ceiling is ignored, not stored")

# ======================= MNT-003: rupee arithmetic in exact decimals ==================================
from sqlalchemy import Numeric as _Numeric  # noqa: E402

from utils.credit_report import facts as _facts  # noqa: E402

fx_src = read("backend/utils/credit_report/facts.py")
costed = fx_src.split("def _costed(")[1].split("\ndef ")[0]
check(isinstance(_facts._MONEY, _Numeric) and "_exact(l1.c.credits) * _exact(rate)" in costed
      and "_exact(cost.fee_sql(l1.c.account)) * _exact(l1.c.weight) / _exact(l1.c.weight_total)" in costed,
      "MNT-003: per-row rupees (credits x rate, fee share) are computed in NUMERIC, not floats")
check("func.sum(exact)" in fx_src.split("def _rupee_sums(")[1].split("\ndef ")[0], "... and rupee totals are summed as NUMERIC")

# ======================= MNT-005: usage dashboard code moved out of Tools.jsx =========================
WS = DASH / "components/leftsidebar/compofleftsidebar/workspace"
tools_now = (WS / "Tools.jsx").read_text(encoding="utf-8")
check(len(tools_now.splitlines()) < 4300 and "from './usageHelpers'" in tools_now and "from './UsageCharts'" in tools_now
      and "function UsageCreditsLineChart" not in tools_now and "const formatUsageNumber =" not in tools_now,
      f"MNT-005: the usage helpers and charts live in their own modules (Tools.jsx {len(tools_now.splitlines())} lines, was 4,816)")
check("export function UsageCreditsLineChart" in (WS / "UsageCharts.jsx").read_text(encoding="utf-8")
      and "export const normalizeToolSlug" in (WS / "toolSlug.js").read_text(encoding="utf-8"),
      "... charts in UsageCharts.jsx, the slug helper shared from toolSlug.js")

# ======================= User report: Messages "Syncing…" every second, slow chat switch ==============
api_js = (DASH / "services/api.js").read_text(encoding="utf-8")
onopen = api_js.split("socket.onopen = () => {")[1].split("socket.onmessage")[0]
onclose = api_js.split("socket.onclose = (event) => {")[1].split("\n};")[0]
check("realtimeBackoffMs = REALTIME_MIN_BACKOFF_MS" not in onopen and "livedMs >= REALTIME_STABLE_MS" in onclose
      and "if (livedMs < REALTIME_STABLE_MS) realtimeFailedOpens += 1;" in onclose,
      "realtime socket: an open-then-closed socket no longer resets the backoff (no reconnect every second)")
gmp_src = (DASH / "components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx").read_text(encoding="utf-8")
check("if (now - lastOpenRefreshAtRef.current < OPEN_REFRESH_MIN_GAP_MS) return;" in gmp_src,
      "... and the Messages panel's catch-up refetch on (re)connect runs at most every 30 s")
check(gmp_src.count("THREAD_SWITCH_CACHE_TTL_MS)") == 4,
      "... switching to a chat opened in the last 30 min shows its messages at once while they refresh")

# ======================= User report: chat switch shows previous chat's messages ======================
open_direct = gmp_src.split("const openDirectThread = (userId) => {")[1].split("\n  };")[0]
open_group = gmp_src.split("const openGroupThread = (groupId) => {")[1].split("\n  };")[0]
check("setDirectMessages(cached?.messages || [])" in open_direct and "directThreadOwnerRef.current = userId;" in open_direct
      and "setMessages(cached?.messages || [])" in open_group and "groupThreadOwnerRef.current = groupId;" in open_group,
      "chat switch: the header and the message list change in the same render (no old messages under the new name)")
check("if (directThreadOwnerRef.current !== selectedDirectUserId) return;" in gmp_src
      and "if (groupThreadOwnerRef.current !== selectedGroupId) return;" in gmp_src
      and "directThreadOwnerRef.current = selectedDirectUserId;" in gmp_src
      and "groupThreadOwnerRef.current = selectedGroupId;" in gmp_src,
      "... and a chat's saved copy is never overwritten with another chat's messages")

# ======================= Load check follow-up: socket ticket re-check + DB-free ticket ===============
import inspect as _inspect
from unittest import mock as _mock
import itsdangerous as _itsd
import auth as _auth_mod
_tr_src = (Path(__file__).resolve().parents[1] / "routers/tasks_router.py").read_text(encoding="utf-8")
_ws_tok = _auth_mod.create_session_token(1, _auth_mod.create_session_fingerprint("ua-x"))
_ws_tkt = _auth_mod.create_ws_ticket(_ws_tok, _auth_mod.create_session_fingerprint("ua-x"))
try:
    _auth_mod.create_ws_ticket(_ws_tok, _auth_mod.create_session_fingerprint("other-browser"))
    _fp_ok = False
except Exception as _exc:  # HTTPException 401
    _fp_ok = getattr(_exc, "status_code", None) == 401
check(_fp_ok, "ws ticket: a ticket is refused for a session token from another browser (device check kept)")
class _Row: is_active = True; is_deleted = False; session_revoked_at = None; token_revoked = False
class _Q:
    def __getattr__(self, _n): return lambda *a, **k: self
    def first(self): return _Row()
class _Db:
    def query(self, *a, **k): return _Q()
_later = int(_time.time()) + 600  # 10 min later: past the 60 s ticket limit
with _mock.patch.object(_itsd.TimestampSigner, "get_timestamp", lambda self: _later):
    try:
        _auth_mod.verify_ws_ticket(_ws_tkt, _Db()); _connect_refused = False
    except Exception as _exc:
        _connect_refused = getattr(_exc, "status_code", None) == 401
    _recheck_uid = _auth_mod.verify_ws_ticket(_ws_tkt, _Db(), recheck=True)
check(_connect_refused and _recheck_uid == 1,
      "... a 10-minute-old ticket can't CONNECT, but an open ticket socket's 5-minute re-check still passes (was closed as 'refused' every 5 min)")
check("await run_in_threadpool(_verify_user_id, True)" in _tr_src
      and "verify_ws_ticket(ticket, db, recheck=recheck)" in _tr_src,
      "... and the socket's periodic re-check uses recheck mode")
_ws_ticket_src = _tr_src.split("async def ws_ticket(")[1].split("\nasync def notifications_ws")[0]
check("Depends(" not in _ws_ticket_src and "db" not in _ws_ticket_src.replace("database", ""),
      "... /ws/ticket is async with no database work or threadpool dependency (100 at once: ~150 ms)")

# ======================= BUG-B5-12 (rest): Usage Intelligence counts Kling JOBS, not every event ====
from datetime import date as _b512_date  # noqa: E402
from models_new import ITPortalTool as _B512Tool, ITPortalToolCredential as _B512Cred, ITPortalToolUsageEvent as _B512E  # noqa: E402
from utils.usage_intelligence import service as _UIS  # noqa: E402

with S() as s:
    _b512_u = mk_user("Kling Maker")
    _kt = s.query(_B512Tool).filter(_B512Tool.slug == "kling").first()
    if not _kt:
        _kt = _B512Tool(name="Kling", slug="kling", category="AI", website_url="https://kling.ai",
                        launch_mode="extension_autofill", status="active", is_active=True)
        s.add(_kt); s.flush()
    _acct = _B512Cred(tool_id=_kt.id, scope="company"); s.add(_acct); s.flush()
    _d = _b512_date(2026, 11, 2)
    _ev = lambda **kw: _B512E(tool_id=_kt.id, credential_id=_acct.id, user_id=_b512_u.id, event_date=_d,
                              status="settled", linked_client_name="Acme", **kw)
    s.add_all([
        _ev(event_type="generate_click", credits_burned=1),                                   # bare click
        _ev(event_type="generate_click", credits_burned=1),                                   # bare click
        _ev(event_type="network_generation", generation_id="B512-J1", credits_burned=20),     # job 1
        _ev(event_type="generate_click", generation_id="B512-J2", credits_burned=10,
            source="asset_history_discovered"),                                                # job 2, only a click row
    ])
    s.commit()
    _facts = _UIS._load_generation_facts(s, _UIS.resolve_period("custom", start="2026-11-02", end="2026-11-02"))
_k = _facts.get((_b512_u.id, "Kling"), {})
check(_k.get("generations") == 2 and _k.get("credits") == 32 and _k.get("success") == 2,
      f"BUG-B5-12: Usage Intelligence counts 2 Kling jobs (not 4 rows: bare clicks are not jobs), credits stay 32 - {dict(_k)}")

# ======================= REL-B2-09: batched notification bus (big groups no longer drop events) =====
import json as _bjson  # noqa: E402
from utils import notification_bus as _NB  # noqa: E402

_ids = list(range(1, 301))
_grams = _NB._encode_batches(_ids, {"eventType": "group_message", "metadata": {"groupId": 7}})
_got = []
_bus = _NB.LocalNotificationBus()
_bus.handle_incoming = lambda u, p: _got.append((u, p["eventType"]))
for _g in _grams:
    _NB._BusProtocol(_bus).datagram_received(_g, ("127.0.0.1", 9))
check(len(_grams) == 1 and [u for u, _ in _got] == _ids and all(len(g) <= _NB.MAX_DATAGRAM_BYTES for g in _grams),
      f"REL-B2-09: a 300-member group event is {len(_grams)} signed datagram (was 300) and the peer delivers it to all 300")
_big = {"eventType": "group_message", "message": "x" * 40000, "metadata": {}}
_bg = _NB._encode_batches(list(range(1, 1001)), _big)
_got.clear()
for _g in _bg:
    _NB._BusProtocol(_bus).datagram_received(_g, ("127.0.0.1", 9))
check(len(_bg) > 1 and len(_got) == 1000 and all(len(g) <= _NB.MAX_DATAGRAM_BYTES for g in _bg),
      f"... a large event for 1000 users splits into {len(_bg)} datagrams that all fit, nobody missed")
_got.clear()
_NB._BusProtocol(_bus).datagram_received(_NB._encode(42, {"eventType": "assigned"}), ("127.0.0.1", 9))
_forged = b"0" * 64 + b"." + _bjson.dumps({"us": [1, 2], "p": {"eventType": "fake"}}).encode()
_NB._BusProtocol(_bus).datagram_received(_forged, ("127.0.0.1", 9))
check(_got == [(42, "assigned")], "... the old one-user datagram still works and a forged batch is dropped")

from routers import groups_router as _GR  # noqa: E402
_calls = []
_saved_em = _GR.notification_dispatcher.enqueue_many
_GR.notification_dispatcher.enqueue_many = lambda items: _calls.append(list(items))
try:
    _queued_n = _GR._notify_group_members(range(1, 301), 5, lambda mid: {"eventType": "group_message"})
finally:
    _GR.notification_dispatcher.enqueue_many = _saved_em
_gr_src = (Path(__file__).resolve().parents[1] / "routers/groups_router.py").read_text(encoding="utf-8")
check(_queued_n == 299 and len(_calls) == 1 and len(_calls[0]) == 299 and 5 not in [u for u, _ in _calls[0]]
      and "for member_id in member_ids:\n        if member_id == current_user.id:\n            continue\n        _notify_receipt_update(" not in _gr_src.replace("\r\n", "\n"),
      "... a group message / reaction / edit / delete fan-out is ONE hand-off for all members (sender skipped)")

# ======================= SEC-B4-07 (rest): owner's prompt / output links (HeyGen + Freepik) ========
from types import SimpleNamespace as _NS  # noqa: E402
from providers.owner_guard import is_other_owners_row as _ioor, may_write as _mw  # noqa: E402

_g = _NS(ownership_status="resolved", owner_user_id=1, prompt="mine", download_url="https://cdn.freepik.com/a.mp4?s=1", status="x")
_kw = dict(prompt_fields=("prompt",), url_fields=("download_url",))
_other = _ioor(_g, _NS(user_id=2), is_new=False)
check(_other and not _ioor(_g, _NS(user_id=1), is_new=False) and not _ioor(_g, _NS(user_id=2), is_new=True),
      "SEC-B4-07: 'someone else's generation' = owned by another user (not new, not the owner's own event)")
check(not _mw(_g, "prompt", "theirs", other_owners_row=_other, **_kw)
      and not _mw(_g, "download_url", "https://evil.example/a.mp4", other_owners_row=_other, **_kw)
      and _mw(_g, "download_url", "https://cdn.freepik.com/a.mp4?s=2", other_owners_row=_other, **_kw)
      and _mw(_g, "status", "done", other_owners_row=_other, **_kw)
      and _mw(_g, "prompt", "edited", other_owners_row=False, **_kw),
      "... a teammate can't replace the prompt or re-point a link to another host; same-host refresh, status and the owner's own edits still apply")
for _prov in ("heygen", "freepik"):
    _ns = (Path(__file__).resolve().parents[1] / "providers" / _prov / "normalization.py").read_text(encoding="utf-8")
    # round 11: Freepik now merges through owner_guard.guarded_merge (which calls may_write)
    check((_ns.count("may_write(") + _ns.count("guarded_merge(generation, fields")) == 1 and "other_owners_row = is_other_owners_row(generation, event, is_new=is_new)" in _ns,
          f"... {_prov}: the field merge goes through the owner guard")

# ======================= PERF-B3-01 / PERF-B5-11: exports stream (write-only workbooks) =============
import io as _xio  # noqa: E402
from datetime import datetime as _xdt, timedelta as _xtd  # noqa: E402
from openpyxl import load_workbook as _xload  # noqa: E402
from openpyxl.worksheet import _writer as _xwriter  # noqa: E402
from models_new import Task as _XTask, TaskStatus as _XTS, TaskStatusHistory as _XTSH  # noqa: E402
from routers import task_report_router as _XTR, rmw_data_export_router as _XRMW  # noqa: E402
from utils.xlsx_stream import discard as _xdiscard, stream_workbook as _xstream  # noqa: E402

with S() as s:
    _xadmin = s.get(User, mk_user("XlsAdmin", is_admin=True).id)
    _t1 = _XTask(title='=HYPERLINK("http://evil.example","x")', creator_id=_xadmin.id, status=_XTS.ASSIGNED,
                 task_number="TASK-XLS-1", deadline=_xdt.utcnow() - _xtd(days=3), created_at=_xdt(2026, 11, 2, 4, 30))
    _t2 = _XTask(title="Normal task", creator_id=_xadmin.id, status=_XTS.COMPLETED, task_number="TASK-XLS-2",
                 created_at=_xdt(2026, 11, 3, 4, 30))
    s.add_all([_t1, _t2]); s.flush()
    s.add(_XTSH(task_id=_t1.id, status_to="assigned", action="assign", comments="=cmd|' /C calc'!A0",
                timestamp=_xdt(2026, 11, 2, 4, 30)))
    s.commit()
    _xfilters = _XTR.TaskReportFilters(start=None, end=None, date_field="created", q=None, status=None, priority=None,
                                       category=None, project=None, to_department=None, from_department=None,
                                       creator_id=None, assignee_id=None, deadline_state=None, has_result=None, stage=None)
    _temps_before = len(_xwriter.ALL_TEMP_FILES)
    _resp = _XTR._task_report_export(_xfilters, "newest", True, s, _xadmin)
_xwb = _xload(_xio.BytesIO(_resp.body))
_tasks = _xwb["Tasks"]
_by_num = {r[0].value: r for r in _tasks.iter_rows(min_row=2)}
_r1 = _by_num.get("TASK-XLS-1")
_hist = _xwb["Status history"]
check(_xwb.sheetnames == ["Summary", "Tasks", "Status history"] and _tasks.max_row == 3
      and _xwb["Summary"]["A1"].value == "Task Report" and _xwb["Summary"]["A1"].font.b,
      f"PERF-B5-11: task export streams Tasks / Status history; the Summary is kept as before ({_xwb.sheetnames})")
check(_r1 is not None and _r1[1].data_type == "s" and _r1[1].value.startswith("'=")
      and _hist["H2"].data_type == "s" and not str(_hist["H2"].value).startswith("="),
      "... user text that looks like a formula stays text (SEC-031) in both data sheets")
check(_r1[12].number_format == "dd mmm yyyy, hh:mm" and _r1[15].fill.fgColor.rgb.endswith("FDE2E1")
      and _tasks["A1"].font.b and _tasks.freeze_panes == "C2" and _tasks.auto_filter.ref == "A1:U3"
      and _tasks.column_dimensions["T"].width == 50 and _r1[1].alignment.wrap_text,
      "... dates, overdue highlight, header style, widths, wrap, frozen header and filter are unchanged")
check(len(_xwriter.ALL_TEMP_FILES) == _temps_before, "... the export's temp files are removed once it is saved")

with S() as s:
    _rmw = _XRMW._build_workbook(s, _XRMW.TOOLS["elevenlabs"], s.get(User, _xadmin.id), None, None, None)
_rwb = _xload(_xio.BytesIO(_rmw))
check(_rwb.sheetnames[:2] == ["Summary", "By employee"] and _rwb["Summary"]["A1"].font.b
      and _rwb[_rwb.sheetnames[2]].freeze_panes == "B2" and _rwb[_rwb.sheetnames[2]]["A1"].font.b,
      f"PERF-B3-01: the RMW data export streams its data sheets; Summary / By employee first, styled as before ({_rwb.sheetnames})")

_half = _xstream()
_hs = _half.create_sheet("x")
_hs.append(["secret row"])
_n_before = len(_xwriter.ALL_TEMP_FILES)
_xdiscard(_half)
check(len(_xwriter.ALL_TEMP_FILES) == _n_before - 1, "... an export that fails half way leaves no temp file with its data behind")

# ======================= PERF-B6-09: Buffer feed - exact totals, every item reachable =============
from datetime import datetime as _bdt, timedelta as _btd  # noqa: E402
from sqlalchemy import event as _bevent  # noqa: E402
from models_new import BufferSelfUpload as _BSU, GenerationClient as _BGC, GenerationRecord as _BGR  # noqa: E402
from utils import buffer_feed as _BF  # noqa: E402

with S() as s:
    _bown = s.get(User, mk_user("BufferOwner").id)
    _bclient = _BGC(name="Buffer test client")
    s.add(_bclient); s.flush()
    _t0 = _bdt(2026, 1, 1)
    # 700 generations in ONE source (old cap: 300 per source) + 5 self uploads, interleaved in time
    s.add_all([_BGR(provider="heygen", provider_generation_id=f"bf-{i}", linked_client_id=_bclient.id,
                    owner_user_id=_bown.id, prompt_text=f"clip {i}", created_at=_t0 + _btd(minutes=2 * i))
               for i in range(700)])
    s.add_all([_BSU(title=f"upload {i}", media_type="image", owner_user_id=_bown.id, tags="q3-campaign", asset_url=f"/u/{i}.png",
                    created_at=_t0 + _btd(minutes=2 * i * 100 + 1)) for i in range(5)])
    s.commit()
    _bstmts = []
    _spy_b = lambda conn, cur, stmt, *a: _bstmts.append(stmt)
    _bevent.listen(engine, "before_cursor_execute", _spy_b)
    try:
        _first = _BF.get_buffer_feed(s, client_id=_bclient.id, limit=24, offset=0)
    finally:
        _bevent.remove(engine, "before_cursor_execute", _spy_b)
    _ids, _off = [], 0
    while True:
        _pg = _BF.get_buffer_feed(s, client_id=_bclient.id, limit=50, offset=_off)
        _ids += [i["id"] for i in _pg["items"]]
        if not _pg["hasMore"]:
            break
        _off += 50
    _last = _BF.get_buffer_feed(s, client_id=_bclient.id, limit=24, offset=696)
    _search = _BF.get_buffer_feed(s, client_id=_bclient.id, q="camp", limit=24)
    _img = _BF.get_buffer_feed(s, client_id=_bclient.id, media_type="image", limit=24)
_selects = [x for x in _bstmts if x.lstrip().upper().startswith("SELECT")]
check(_first["total"] == 705 and _first["counts"]["video"] == 700 and _first["counts"]["image"] == 5
      and _first["counts"]["all"] == 705 and _first["hasMore"],
      f"PERF-B6-09: exact total and chip counts past the old 300-per-source cap ({_first['total']}, {_first['counts']})")
check(len(_ids) == 705 and len(set(_ids)) == 705 and [i["id"] for i in _last["items"]][-1] == "heygen-generation-" + str(min(
          r for r in [int(x.rsplit("-", 1)[1]) for x in _ids if x.startswith("heygen")])),
      "... paging reaches every item once, down to the oldest (was unreachable past each source's newest 300)")
check(_search["total"] == 5 and _img["total"] == 5 and all(i["mediaType"] == "image" for i in _img["items"])
      and _first["items"][0]["ownerName"] == "BufferOwner",
      "... search (title or tags) and the media filter count every match; owner names still filled")
check(len(_selects) <= 10 + 3, f"... page 1 is one light query per source + full rows for the page only ({len(_selects)} SELECTs)")

# ======================= MNT-003 (rest): money / credit columns are exact NUMERIC ================
import re as _mre  # noqa: E402
from datetime import datetime as _mdt, timezone as _mtz  # noqa: E402
from sqlalchemy import Float as _MFloat, Numeric as _MNumeric  # noqa: E402
import db_migrations as _MIG  # noqa: E402
import database_config as _DBC  # noqa: E402
from routers import reports_router as _RR  # noqa: E402
import importlib as _mimp, pkgutil as _mpkg, providers as _mprov  # noqa: E402

for _m in _mpkg.iter_modules(_mprov.__path__):
    try:
        _mimp.import_module(f"providers.{_m.name}.models")
    except Exception:  # noqa: BLE001
        pass
_money_pat = _mre.compile(r"credit|cost|balance|price|fee|amount|rupee|spend|charge")
_float_left = [(t.name, c.name) for t in Base.metadata.tables.values() for c in t.columns
               if isinstance(c.type, _MFloat) and _money_pat.search(c.name)]
_money_cols = {(t.name, c.name) for t in Base.metadata.tables.values() for c in t.columns
               if isinstance(c.type, _MNumeric) and not isinstance(c.type, _MFloat) and c.type.asdecimal is False}
_mig_cols = {(t, c) for t, cols in _MIG.MONEY_NUMERIC_COLUMNS.items() for c in cols}
check(not _float_left and _mig_cols == _money_cols and len(_mig_cols) == 29,
      f"MNT-003: all 29 money / credit columns use the exact Money type and the migration converts exactly those ({_float_left})")
check(_DBC.Money.asdecimal is False and "ensure_money_numeric_columns(engine)" in read("backend/db_migrations.py")
      and _MIG.ensure_money_numeric_columns(engine) == {"converted": [], "skipped": {}},
      "... Python still gets floats (asdecimal=False); the step runs after the schema migration and is a no-op off Postgres")
_mig_src = read("backend/db_migrations.py")
check("SET LOCAL lock_timeout" in _mig_src.split("def ensure_money_numeric_columns")[1].split("\ndef ")[0]
      and 'types.get(c) == "double precision"' in _mig_src,
      "... one short transaction per table with lock_timeout, only columns still double precision (idempotent)")

# ======================= Report 500s found by the endpoint sweep ===================================
_rr_src = read("backend/routers/reports_router.py")
check('linked_task_name, "Unassigned")' not in _rr_src and 'linked_client_name, "Unassigned")' not in _rr_src
      and _rr_src.count("_UNASSIGNED)") == 10,
      "Freepik / Kling task and client breakdowns: 'Unassigned' is inlined SQL, so SELECT and GROUP BY match (was a GroupingError 500)")
_aware = _mdt(2026, 11, 30, 10, 0, tzinfo=_mtz.utc)
check(_RR._hours_between(_mdt(2026, 11, 30, 8, 0), _aware) == 2.0 and _RR._hours_between(_aware, _mdt(2026, 11, 30, 11, 0)) == 1.0,
      "tasks/bottlenecks: hours between a naive and a timezone-aware time work (was a TypeError 500)")

# @@NEXT@@
print("\nround 10 checks passed")
