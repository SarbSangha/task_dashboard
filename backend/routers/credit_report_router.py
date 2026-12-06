"""
Credit Consumption Report API (Testing Report sidebar section).

Exporting is a per-user grant managed in Admin Queue -> Section Access
(feature key "credit_report"); admins always have it. Opening a Generation
Log output link only needs a signed-in account: the link lands on the
dashboard (/dashboard/open-output?ref=Tool:id), which calls /output here
and forwards the browser to the file. All endpoints are read-only.
"""

import logging
import os
import tempfile
import threading
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
import httpx
from fastapi.responses import FileResponse, StreamingResponse
from utils.http_headers import content_disposition  # round 11 (SEC-R11-B1-01 / BUG-R11-B6-09)
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from database_config import OperationalSessionLocal, get_operational_db
from models_new import User
from utils.credit_report import (
    MANAGEMENT,
    PDF_MIMETYPE,
    TOOL_NAMES,
    UNASSIGNED_USER_ID,
    VERSIONS,
    XLSX_MIMETYPE,
    PdfUnavailable,
    ReportFilters,
    generate_report,
    last_full_month,
    load_options,
    public_dashboard_url,
    report_filename,
    resolve_output_url,
    to_pdf,
)
from utils.credit_report.dashboard_workbook import DashboardTooLarge, generate_dashboard_workbook
from utils.credit_report.display import DisplayConfig
from utils.credit_report.facts import load_account_logins
from utils.credit_report.purchases import load_tool_purchases
from utils.credit_report.xlsx_styles import XLSM_MIMETYPE
from utils.credit_report.live_cache import BuildBusy, shared_build
from utils.credit_report.live_sheet import build_live_sheet, seed_demo_ai_usage
from utils.credit_report.output_media import (
    TOOL_KIND,
    OutputFetchError,
    chat_transcript,
    iter_and_close,
    open_output_stream,
    output_download_max_bytes,
    output_download_slot,
    output_filename,
    output_kind,
)

IST_OFFSET_MINUTES = 330
from utils.permissions import require_credit_report_access, require_user, require_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/reports/credit", tags=["Credit Report"])


def _parse_iso_date(value: Optional[str], name: str) -> Optional[str]:
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(value.strip()[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a date in YYYY-MM-DD format")


REPORT_DB_ENV = "CREDIT_REPORT_DATABASE_URL"   # a SELECT-only role (report_ro); unset = the app's connection
_report_engine = None
_report_engine_lock = threading.Lock()   # round 9 (LEAK-B5-13)


_MAX_ACCOUNT_FILTER_IDS = 50
_INT4_MAX = 2_147_483_647


def _parse_account_ids(value: Optional[str]) -> list:
    ids = [p.strip() for p in (value or "").split(",") if p.strip()]
    if not all(p.isdigit() for p in ids):
        raise HTTPException(status_code=400, detail="account must be comma-separated account ids")
    # Round 11 (SEC-R11-B5-06): an id beyond the INTEGER column reached the query as a DataError
    # (500), and the list had no length limit.
    if len(ids) > _MAX_ACCOUNT_FILTER_IDS or any(int(p) > _INT4_MAX for p in ids):
        raise HTTPException(status_code=400, detail=f"account takes at most {_MAX_ACCOUNT_FILTER_IDS} valid account ids")
    return [int(p) for p in ids]


def _report_bind():
    """The export's own connection: the read-only report role when configured."""
    global _report_engine
    url = (os.getenv(REPORT_DB_ENV) or "").strip()
    if not url:
        return OperationalSessionLocal.kw["bind"]
    if _report_engine is None:
        # Round 9 (LEAK-B5-13): two first exports at once each built an engine and the
        # loser's connection pool was never disposed. Double-checked lock.
        with _report_engine_lock:
            if _report_engine is None:
                from database_config import _create_engine
                _report_engine = _create_engine(url)
    return _report_engine


def _snapshot_session() -> Session:
    """A read-only session whose every query sees one consistent snapshot,
    so the summary sheets and the streamed Generation Log can never disagree
    when new generations land mid-export.

    database_config's connect hook runs SET statements on each new
    connection and leaves that implicit transaction open, so neither an
    isolation-level execution option (psycopg refuses to toggle autocommit
    mid-transaction) nor a session-level SET (lost behind Supabase's
    transaction pooler) works. Instead: end the hook's transaction, then make
    SET TRANSACTION the first statement of the export's own transaction.
    """
    bind = _report_bind()
    if bind.dialect.name != "postgresql":
        return Session(bind=bind, autoflush=False)
    conn = bind.connect()
    try:
        conn.connection.dbapi_connection.commit()
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    except Exception:
        conn.close()
        raise
    db = Session(bind=conn, autoflush=False)
    db.info["snapshot_connection"] = conn
    return db


def _close_snapshot(db: Session) -> None:
    conn = db.info.pop("snapshot_connection", None)
    db.close()
    if conn is not None:
        conn.close()


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        logger.warning("credit report: could not remove temp file %s", path)


@router.get("/options")
def credit_report_options(
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_credit_report_access),
):
    return {"success": True, "dashboardUrl": public_dashboard_url(), **load_options(db)}


# Home's spend cards (allowStale): a report up to this old is shown at once
# while a fresh one is built in the background. The Usage & Spend page
# itself never takes a stale report: it says "Live" and refreshes itself.
LIVE_SHEET_STALE_SECONDS = 15 * 60


@router.get("/live-sheet")
def credit_report_live_sheet(
    start: Optional[str] = Query(None, description="YYYY-MM-DD"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD"),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None, description="0 = Unknown user"),
    tool: Optional[str] = Query(None),
    client: Optional[str] = Query(None),
    account: Optional[str] = Query(None, description="One login: its account (credential) ids, comma-separated"),
    outputType: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    excludeTestAccounts: bool = Query(False),
    limit: int = Query(800, ge=50, le=3000),
    fresh: bool = Query(False, description="Skip a report finished in the last few seconds (Refresh)"),
    allowStale: bool = Query(False, description="Home: a report up to LIVE_SHEET_STALE_SECONDS old is "
                                                "returned at once and rebuilt in the background"),
    feeMode: str = Query("spread", pattern="^(spread|paid)$",
                         description="Plan fees: spread over each plan, or paid = counted on the payment day"),
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_credit_report_access),
):
    """Live JSON representation of the multi-sheet Excel workbook (KPIs,
    averages, spend in ₹, and all sheets) for in-app viewing and 1-2 click
    filtering inside RMW Eye."""
    start_iso = _parse_iso_date(start, "start")
    end_iso = _parse_iso_date(end, "end")
    if start_iso and end_iso and start_iso > end_iso:
        raise HTTPException(status_code=400, detail="start must be on or before end")
    accounts = _parse_account_ids(account)
    # Without a search or output-type filter the log is the newest rows, so
    # one build at the default size serves any smaller limit (Home asks for
    # 50): it keeps the first `limit` rows. A filtered log is built as asked.
    scan = bool((search or "").strip() or (outputType or "").strip().lower() not in ("", "all"))
    build_limit = limit if scan else max(limit, 800)
    key = (start_iso, end_iso, department, user, tool, client, tuple(accounts), outputType, search,
           excludeTestAccounts, build_limit, feeMode)

    def build() -> dict:
        # Its own session: with allowStale the build may run in the
        # background, after this request's session has closed.
        build_db = OperationalSessionLocal()
        try:
            return build_live_sheet(
                build_db,
                start=start_iso,
                end=end_iso,
                department=department,
                user_id=user,
                tool=tool,
                client=client,
                accounts=accounts,
                output_type=outputType,
                search=search,
                exclude_test_accounts=excludeTestAccounts,
                log_limit=build_limit,
                fee_mode=feeMode,
            )
        finally:
            build_db.rollback()
            build_db.close()

    # Hand the auth check's connection back before the long build.
    db.close()
    try:
        payload = shared_build(key, build, fresh=fresh, stale=LIVE_SHEET_STALE_SECONDS if allowStale else 0.0)
    except BuildBusy:
        # Round 11 (PERF-R11-B5-05): every distinct filter / search started its own full build.
        raise HTTPException(status_code=503, detail="The report is busy with other builds - try again in a moment",
                            headers={"Retry-After": "5"})
    if limit >= build_limit:
        return payload
    return {**payload, "sheets": {**payload["sheets"], "log": payload["sheets"]["log"][:limit]}}


@router.get("/purchases")
def credit_report_tool_purchases(
    start: Optional[str] = Query(None, description="YYYY-MM-DD; with no dates, the last 30 days"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD"),
    tool: Optional[str] = Query(None),
    account: Optional[str] = Query(None, description="One login: its account (credential) ids, comma-separated"),
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_credit_report_access),
):
    """Tool purchases paid between two dates (and renewals still due in
    them), each on the day it was paid: see utils/credit_report/purchases.py.
    Company-level, so only the Tool and Account filters apply."""
    start_iso = _parse_iso_date(start, "start")
    end_iso = _parse_iso_date(end, "end")
    today = (datetime.utcnow() + timedelta(minutes=IST_OFFSET_MINUTES)).date()
    # Round 11 (SEC-R11-B5-06): the same date guards as the rest of the Credit Report - year 0001
    # overflowed in "end - 29 days" (500) and a 0001..9999 window was accepted.
    from utils.usage_intelligence.service import bounded_year, check_period_bounds

    end_day = bounded_year(datetime.strptime(end_iso, "%Y-%m-%d").date()) if end_iso else today
    start_day = bounded_year(datetime.strptime(start_iso, "%Y-%m-%d").date()) if start_iso else end_day - timedelta(days=29)
    if start_day > end_day:
        raise HTTPException(status_code=400, detail="start must be on or before end")
    check_period_bounds(start_day, end_day)
    clean_tool = (tool or "").strip()
    display = DisplayConfig.load()
    display.account_logins = load_account_logins(db)
    return {
        "success": True,
        **load_tool_purchases(
            db, start_day, end_day,
            tool=None if clean_tool.lower() in ("", "all") else clean_tool,
            account_ids=_parse_account_ids(account),
            display=display,
        ),
    }


# Tools whose own credit balance the extension captures (utils/tool_balance.py),
# by IT Tools slug -> the name the report shows.
LIVE_BALANCE_TOOLS = {"kling": "Kling", "kling-ai": "Kling", "klingai": "Kling", "freepik": "Freepik", "magnific": "Freepik",
                      "heygen": "HeyGen", "elevenlabs": "ElevenLabs", "eleven-labs": "ElevenLabs", "eleven-lab": "ElevenLabs",
                      "higgsfield": "Higgsfield", "flow": "Flow"}


@router.get("/live-balances")
def credit_report_live_balances(
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_credit_report_access),
):
    """Credits left on each active company account of the tools that report a
    balance (Kling, Freepik, HeyGen, ElevenLabs, Higgsfield, Flow), as each tool itself last reported it. One tool
    has many accounts: every account is listed, with a total per tool (credits
    of different tools are not added together). Accounts the tool has not
    reported yet are listed with no balance."""
    from models_new import ITPortalTool, ITPortalToolCredential
    from utils.tool_balance import safe_latest_balances, serialize_snapshot

    c, t = ITPortalToolCredential, ITPortalTool
    accounts = (
        db.query(c.id, t.slug)
        .join(t, c.tool_id == t.id)
        .filter(c.scope == "company", c.is_active.is_(True), func.lower(t.slug).in_(tuple(LIVE_BALANCE_TOOLS)))
        .all()
    )
    display = DisplayConfig.load()
    display.account_logins = load_account_logins(db)
    snapshots = safe_latest_balances(db, [a.id for a in accounts])
    rows = []
    for account_id, slug in accounts:
        tool_name = LIVE_BALANCE_TOOLS[(slug or "").lower()]
        rows.append({"accountId": account_id, "tool": tool_name, "account": display.account_label(account_id, tool_name),
                     "balance": serialize_snapshot(snapshots.get(account_id))})
    rows.sort(key=lambda r: (r["tool"], r["balance"] is None, -(r["balance"] or {}).get("total", 0), r["account"].lower()))

    def summarize(tool_name: str) -> dict:
        tool_rows = [r for r in rows if r["tool"] == tool_name]
        reported = [r["balance"] for r in tool_rows if r["balance"]]
        expiring = sorted((b for b in reported if b.get("soonestExpiryAt")), key=lambda b: b["soonestExpiryAt"])
        renewing = sorted((b for b in reported if b.get("renewsAt")), key=lambda b: b["renewsAt"])

        def total(key):
            values = [b.get(key) for b in reported if b.get(key) is not None]
            return round(sum(values), 2) if values else None

        return {
            "tool": tool_name,
            "totalCredits": total("total") or 0.0,
            "membership": total("membership"),
            "topup": total("topup"),
            "bonus": total("bonus"),
            "periodTotal": total("periodTotal"),
            "periodSpent": total("periodSpent"),
            "freeTickets": sum(tk.get("left", 0) for b in reported for tk in b.get("tickets") or []),
            "accounts": len(tool_rows),
            "accountsReported": len(reported),
            "lastSeenAt": max((b["lastSeenAt"] for b in reported if b.get("lastSeenAt")), default=None),
            "soonestExpiry": {"at": expiring[0]["soonestExpiryAt"], "credits": expiring[0]["soonestExpiryCredits"]} if expiring else None,
            "nextRenewal": renewing[0]["renewsAt"] if renewing else None,
        }

    tools = [summarize(name) for name in sorted({r["tool"] for r in rows})]
    return {
        "success": True,
        "tools": tools,
        "accounts": len(rows),
        "accountsReported": sum(1 for r in rows if r["balance"]),
        "lastSeenAt": max((tl["lastSeenAt"] for tl in tools if tl["lastSeenAt"]), default=None),
        "rows": rows,
    }


@router.post("/seed-demo")
def seed_credit_report_demo(
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_admin),  # round 9 (SEC-B5-06): admins only (was any credit-report user)
):
    """Populate realistic RMW AI tool usage, users, tools, and ₹ costs when
    running on a fresh local database."""
    # The production database can also sit on localhost, so the host check
    # alone is not enough: seeding must be switched on explicitly.
    if os.getenv("ENABLE_DEMO_SEED", "").strip().lower() not in {"1", "true", "yes"}:
        raise HTTPException(status_code=403, detail="Sample data loading is disabled on this server.")
    url = db.get_bind().url
    if (url.host or "").lower() not in {"localhost", "127.0.0.1", "::1"} or not (url.database or "").startswith("task_dashboard"):
        raise HTTPException(status_code=403, detail="Sample data can only be loaded into a local database.")
    result = seed_demo_ai_usage(db)
    return {"success": True, **result}


DASHBOARD = "dashboard"


def _export_dashboard(db: Session, start_iso: Optional[str], end_iso: Optional[str], exclude_test_accounts: bool,
                      selection: dict, fee_mode: str = "spread") -> FileResponse:
    """The interactive dashboard workbook: every row of the period, with the
    page's current filters as its starting filter values (the workbook
    applies them itself, so the export's own filters cover the whole period)."""
    filters = ReportFilters.build(start=start_iso, end=end_iso, exclude_test_accounts=exclude_test_accounts,
                                  fee_mode=fee_mode)
    db.close()
    fd, path = tempfile.mkstemp(prefix="credit-dashboard-", suffix=".xlsm")
    os.close(fd)
    report_db = _snapshot_session()
    try:
        # Round 11 (PERF-R11-B5-07): one export build slot per worker, shared with the RMW data and
        # task exports (busy -> 503 + Retry-After); released before the file streams.
        from routers.rmw_data_export_router import _export_slot

        with _export_slot():
            generate_dashboard_workbook(report_db, filters, path, dashboard_url=public_dashboard_url() or "",
                                        selection=selection)
    except DashboardTooLarge as exc:
        _remove(path)
        raise HTTPException(status_code=413, detail=str(exc))
    except Exception:
        _remove(path)
        raise
    finally:
        _close_snapshot(report_db)
    return FileResponse(
        path,
        media_type=XLSM_MIMETYPE,     # macro-enabled: its filters stay in sync across sheets
        filename=f"RMW-AI-Dashboard_{filters.start.isoformat()}_to_{filters.end.isoformat()}.xlsm",
        background=BackgroundTask(_remove, path),
    )


@router.get("/export.xlsx")
def export_credit_report(
    start: Optional[str] = Query(None, description="YYYY-MM-DD; with no dates, the last full month"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD; with no dates, the last full month"),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None, description="0 = Unknown user (generations with no owner)"),
    tool: Optional[str] = Query(None),
    client: Optional[str] = Query(None),
    account: Optional[str] = Query(None, description="One login: its account (credential) ids, comma-separated"),
    # On by default: the Summary is a management view, so test & admin
    # accounts stay out unless asked for (excludeTestAccounts=false).
    excludeTestAccounts: bool = Query(True, description="Leave out admin and test accounts (config + "
                                                        "CREDIT_REPORT_EXCLUDED_ACCOUNTS)"),
    version: str = Query("full", description="full = every sheet; management = Summary, Team & Clients, Glossary; "
                                             "dashboard = the Usage & Spend page as an interactive workbook"),
    format: str = Query("xlsx", description="xlsx, or pdf (management version only)"),
    search: Optional[str] = Query(None, description="dashboard version: the page's search, its starting value"),
    feeMode: str = Query("spread", pattern="^(spread|paid)$",
                         description="Plan fees: spread over each plan, or paid = counted on the payment day"),
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_credit_report_access),
):
    start_iso = _parse_iso_date(start, "start")
    end_iso = _parse_iso_date(end, "end")
    if start_iso and end_iso and start_iso > end_iso:
        raise HTTPException(status_code=400, detail="start must be on or before end")
    if version == DASHBOARD:
        return _export_dashboard(db, start_iso, end_iso, excludeTestAccounts, {
            "tool": tool, "account_ids": _parse_account_ids(account), "department": department,
            "user_id": user, "client": client, "search": search,
        }, fee_mode=feeMode)
    if tool and tool.strip() and tool.strip() not in TOOL_NAMES:
        raise HTTPException(status_code=400, detail=f"Unknown tool: {tool}")
    if version not in VERSIONS:
        raise HTTPException(status_code=400, detail=f"version must be one of {', '.join(VERSIONS + (DASHBOARD,))}")
    if format not in ("xlsx", "pdf"):
        raise HTTPException(status_code=400, detail="format must be xlsx or pdf")
    if format == "pdf" and version != MANAGEMENT:
        raise HTTPException(status_code=400, detail="PDF is available for the management version")
    if not start_iso and not end_iso:
        today = (datetime.utcnow() + timedelta(minutes=IST_OFFSET_MINUTES)).date()
        first, last = last_full_month(today)
        start_iso, end_iso = first.isoformat(), last.isoformat()

    filters = ReportFilters.build(start=start_iso, end=end_iso, department=department, user_id=user,
                                  tool=tool, client=client, accounts=_parse_account_ids(account),
                                  exclude_test_accounts=excludeTestAccounts, fee_mode=feeMode)
    if filters.user_id not in (None, UNASSIGNED_USER_ID):
        target = db.query(User.name).filter(User.id == filters.user_id).scalar()
        filters.user_label = filters.display.person_name(filters.user_id, target) if target else f"User #{filters.user_id}"
    # Release the auth session's connection before the long export; the
    # export opens its own snapshot connection.
    db.close()

    fd, path = tempfile.mkstemp(prefix="credit-report-", suffix=".xlsx")
    os.close(fd)
    report_db = _snapshot_session()
    from routers.rmw_data_export_router import _export_slot  # round 11 (PERF-R11-B5-07)

    try:
        with _export_slot():
            generate_report(report_db, filters, path, dashboard_url=public_dashboard_url() or "", version=version)
    except Exception:
        _remove(path)
        raise
    finally:
        _close_snapshot(report_db)

    if format == "pdf":
        pdf_path = path[:-5] + ".pdf"
        try:
            with _export_slot():
                to_pdf(path, pdf_path)
        except PdfUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        finally:
            _remove(path)
        return FileResponse(pdf_path, media_type=PDF_MIMETYPE, filename=report_filename(filters, version, "pdf"),
                            background=BackgroundTask(_remove, pdf_path))
    return FileResponse(
        path,
        media_type=XLSX_MIMETYPE,
        filename=report_filename(filters, version),
        background=BackgroundTask(_remove, path),
    )


def _output_owner_ids(db: Session, tool: str, record_id: int) -> set:
    """Who owns one Generation Log row (record ids are the ones the report prints)."""
    from models_new import GenerationRecord, ITPortalToolUsageEvent
    from utils.credit_report.facts import CONVERSATION_TOOLS, KLING, SOURCES_BY_NAME, ConversationPrompt, ConversationRecord

    if tool == KLING:  # the row id is the usage event's
        ids = {db.query(ITPortalToolUsageEvent.user_id).filter(ITPortalToolUsageEvent.id == record_id).scalar()}
        ids.add(db.query(GenerationRecord.owner_user_id).filter(GenerationRecord.source_usage_event_id == record_id).scalar())
    elif tool in dict(CONVERSATION_TOOLS):
        ids = {db.query(ConversationRecord.owner_user_id)
               .join(ConversationPrompt, ConversationPrompt.conversation_id == ConversationRecord.id)
               .filter(ConversationPrompt.id == record_id).scalar()}
    else:
        src = SOURCES_BY_NAME.get(tool)
        ids = {db.query(src.model.owner_user_id).filter(src.model.id == record_id).scalar()} if src else set()
    return {i for i in ids if i is not None}


def _require_output_access(db: Session, user: User, tool: str, record_id: int) -> None:
    """SEC-030 (round 10): Usage & Spend grantees (the report and RMW AI links), or the
    generation's own owner. Any logged-in employee could step through record ids and
    fetch every other person's AI outputs before. 404, not 403, so ids don't leak."""
    from services.feature_access_service import has_feature_access

    if has_feature_access(user, "credit_report"):
        return
    if user.id in _output_owner_ids(db, tool, record_id):
        return
    raise HTTPException(status_code=404, detail="This generation has no stored output")


@router.get("/output/{tool}/{record_id}")
def generation_output_url(
    tool: str,
    record_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_user),
):
    """Resolve a Generation Log "Open output" link to a URL the browser can
    open right now (mirrored files get a freshly signed link)."""
    if tool not in TOOL_NAMES:
        raise HTTPException(status_code=404, detail="Unknown tool")
    _require_output_access(db, current_user, tool, record_id)
    url = resolve_output_url(db, tool, record_id)
    if not url:
        raise HTTPException(status_code=404, detail="This generation has no stored output")
    return {
        "success": True,
        "url": url,
        "kind": output_kind(url, tool),
        # What the tool makes, so a Suno song stored only as its cover art
        # can say so instead of passing the picture off as the song.
        "expected": TOOL_KIND.get(tool),
        "filename": output_filename(url, tool, record_id),
    }


@router.get("/output/{tool}/{record_id}/chat")
def generation_chat_transcript(
    tool: str,
    record_id: int,
    db: Session = Depends(get_operational_db),
    _: User = Depends(require_credit_report_access),
):
    """A Claude / ChatGPT log row's whole conversation, to read in the
    dashboard (the shared company account's chat page needs its login)."""
    data = chat_transcript(db, tool, record_id)
    if not data:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"success": True, **data}


@router.get("/output/{tool}/{record_id}/download")
def generation_output_download(
    tool: str,
    record_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_user),
):
    """Stream a generation's output back as an attachment, so the dashboard
    can save provider / R2 files the browser would otherwise only open."""
    if tool not in TOOL_NAMES or output_kind("", tool) == "chat":
        raise HTTPException(status_code=404, detail="This generation has no downloadable output")
    _require_output_access(db, current_user, tool, record_id)  # SEC-030 (round 10)
    url = resolve_output_url(db, tool, record_id)
    # The fetch and the whole streamed download happen after this, and the
    # request's session would otherwise stay checked out until the stream ends.
    db.close()
    if not url:
        raise HTTPException(status_code=404, detail="This generation has no stored output")
    # Round 11 (SEC-R11-B5-07): at most OUTPUT_DOWNLOAD_MAX_CONCURRENT proxied downloads per worker,
    # each with an overall deadline and a byte cap (iter_and_close) - a drip-fed or endless source
    # used to hold a threadpool thread per download indefinitely.
    if not output_download_slot.acquire(timeout=1):
        raise HTTPException(status_code=503, detail="Too many downloads are running - try again in a moment",
                            headers={"Retry-After": "5"})
    handed_over = False
    try:
        try:
            resp, client = open_output_stream(url)
        except OutputFetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        except httpx.HTTPError:
            raise HTTPException(status_code=502, detail="Could not reach the output source")
        declared = resp.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > output_download_max_bytes():
            resp.close()
            client.close()
            raise HTTPException(status_code=413, detail="This output is too large to download through the dashboard")
        content_type = resp.headers.get("content-type") or "application/octet-stream"
        headers = {"Content-Disposition": content_disposition(output_filename(url, tool, record_id, content_type))}
        if declared:
            headers["Content-Length"] = declared
        response = StreamingResponse(iter_and_close(resp, client, release=output_download_slot.release),
                                     media_type=content_type, headers=headers)
        handed_over = True
        return response
    finally:
        if not handed_over:
            output_download_slot.release()
