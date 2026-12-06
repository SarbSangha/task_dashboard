"""
Reports / Business Intelligence aggregation endpoints.

Powers the frontend "AI Intelligence Command Center" (Reports module).
All endpoints are faculty/admin gated (same policy as generation analytics)
and read-only. They reuse existing SQLAlchemy models — no schema changes.

Metric philosophy: only real, derivable numbers are returned. Metrics that
require an external baseline (productivity lift, ROI) are returned as null with
`baselineRequired: true` so the UI can render them honestly instead of
fabricating a value.
"""

from utils.safe_compare import equal_secret  # round 9 (BUG-B3-03)
import hashlib
import hmac
import io
import json
import math
import os
import threading
import re
import logging
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from utils.http_headers import content_disposition  # round 11 (SEC-R11-B1-01 / BUG-R11-B6-09)
from sqlalchemy import String, and_, case, func, literal, literal_column, or_, select, text
from sqlalchemy.orm import Session

from database_config import get_operational_db
from models_new import ActivityStatus, GenerationRecord, GenerationTag, ITPortalTool, ITPortalToolCredential, ITPortalToolUsageEvent, ParticipantRole, Task, TaskParticipant, TaskStatus, TaskStatusHistory, ToolCreditRate, User, UserActivity
from providers.chatgpt.models import ConversationCaptureEvent, ConversationPrompt, ConversationRecord, ConversationResponse
from utils.avatar_urls import avatar_url, user_avatar_url
from utils.credential_crypto import decrypt_secret
from providers.elevenlabs.models import ElevenlabsGeneration
from providers.flow.models import FlowGeneration
from providers.freepik.models import FreepikGeneration
from providers.heygen.models import HeygenGeneration
from providers.suno.models import SunoGeneration
from utils import r2_storage
from utils.url_safety import own_capture_key, sign_own_capture_link
from utils.permissions import require_admin
from utils.tool_renewal_service import account_credit_rates
from utils.xlsx_compat import excel_safe

router = APIRouter(prefix="/api/reports", tags=["Reports"])

# capture_status values treated as a successful generation outcome.
SUCCESS_STATUSES = ("active", "completed")
DEFAULT_WINDOW_DAYS = 30
KLING_PROVIDER = "kling"
CHATGPT_PROVIDER = "chatgpt"
FREEPIK_PROVIDER = "freepik"



# BUG-015: reports count days in REPORTS_TIMEZONE (default Asia/Kolkata), not
# UTC. created_at / completed_at are stored as naive UTC, so a period's local
# day bounds are converted to UTC for filtering (indexes stay usable) and day
# buckets add the zone offset. Before, work between 00:00 and 05:30 IST was
# counted on the previous day and "today" was the server's UTC date.
def _report_tz_minutes() -> int:
    import os
    from zoneinfo import ZoneInfo

    name = (os.getenv("REPORTS_TIMEZONE") or "Asia/Kolkata").strip()
    try:
        offset = datetime.now(ZoneInfo(name)).utcoffset()
    except Exception:  # noqa: BLE001 - unknown zone: keep IST
        offset = timedelta(minutes=330)
    return int(offset.total_seconds() // 60)


_REPORT_TZ_MINUTES = _report_tz_minutes()
_REPORT_TZ_DELTA = timedelta(minutes=_REPORT_TZ_MINUTES)


def _utc_bound(local_dt):
    """A local-day period bound as the naive-UTC instant the DB columns use."""
    return local_dt - _REPORT_TZ_DELTA if local_dt is not None else None


def _local_today():
    return (datetime.utcnow() + _REPORT_TZ_DELTA).date()


# ---------------------------------------------------------------------------
# Period helpers
# ---------------------------------------------------------------------------
def _parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None


def _resolve_period(start: Optional[str], end: Optional[str]):
    """Return (start_dt, end_exclusive_dt, prev_start_dt, prev_end_exclusive_dt, days)."""
    from utils.usage_intelligence.service import bounded_year

    end_date = bounded_year(_parse_date(end)) or _local_today()
    start_date = bounded_year(_parse_date(start)) or (end_date - timedelta(days=DEFAULT_WINDOW_DAYS - 1))
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    from utils.usage_intelligence.service import check_period_bounds  # round 9 (BUG-B5-02): no 500 on year 0001 / 9999

    check_period_bounds(start_date, end_date)

    start_dt = datetime(start_date.year, start_date.month, start_date.day)
    end_exclusive = datetime(end_date.year, end_date.month, end_date.day) + timedelta(days=1)
    days = max((end_date - start_date).days + 1, 1)

    prev_end_exclusive = start_dt
    prev_start_dt = start_dt - timedelta(days=days)
    return start_dt, end_exclusive, prev_start_dt, prev_end_exclusive, days


def _metric(current, previous, *, baseline_required: bool = False):
    if baseline_required:
        return {
            "value": None,
            "previous": None,
            "deltaPct": None,
            "direction": "flat",
            "baselineRequired": True,
        }
    current = float(current or 0)
    previous = float(previous or 0)
    if previous == 0:
        delta_pct = 100.0 if current > 0 else 0.0
    else:
        delta_pct = round(((current - previous) / previous) * 100.0, 1)
    direction = "up" if current > previous else "down" if current < previous else "flat"
    return {
        "value": round(current, 2) if current % 1 else int(current),
        "previous": round(previous, 2) if previous % 1 else int(previous),
        "deltaPct": delta_pct,
        "direction": direction,
    }


# ---------------------------------------------------------------------------
# Query building blocks
# ---------------------------------------------------------------------------
def _gen_query(db: Session, start_dt, end_exclusive, department: Optional[str], provider: Optional[str] = None, user: Optional[int] = None):
    q = (
        db.query(GenerationRecord)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if provider:
        q = q.filter(GenerationRecord.provider == provider)
    if department and department != "all":
        q = q.join(User, GenerationRecord.owner_user_id == User.id).filter(User.department == department)
    if user:
        q = q.filter(GenerationRecord.owner_user_id == user)
    return q


def _count(query) -> int:
    return int(query.with_entities(func.count(GenerationRecord.id)).scalar() or 0)


def _credits(query) -> float:
    return float(query.with_entities(func.coalesce(func.sum(GenerationRecord.credits_burned), 0)).scalar() or 0)


# ---------------------------------------------------------------------------
# Credit -> currency cost (Tier 1)
# ---------------------------------------------------------------------------
# Rates are keyed by tool account (it_portal_tool_credentials.id). A generation
# record reaches its account via source_usage_event_id -> usage event ->
# credential_id, so cost queries LEFT JOIN the usage event and the rate CASE keys
# on ITPortalToolUsageEvent.credential_id.
#
# A generation costs only at its own account's current rate
# (tool_renewal_service.account_credit_rates): correcting an account's rate in
# Admin Queue -> Tool Renew re-prices every generation of that account. With
# no rate on the account (or no linkable account) the rate is NULL, so the
# cost is "Not set" (None in the JSON) -- never another account's rate or a
# global default. An account that had a rate and then had Credit System
# turned off costs 0.
def _credit_rate_context(db: Session):
    whens = [
        (ITPortalToolUsageEvent.credential_id == cid, literal(rate))
        for cid, rate in account_credit_rates(db).items()
    ]
    rate_expr = case(*whens, else_=literal(None)) if whens else literal(None)
    return rate_expr, "INR"


# LEFT JOIN a GenerationRecord query to its source usage event so the rate CASE
# (keyed on credential_id) can be evaluated. The FK is to-one, so no row fan-out.
def _with_cost_join(query):
    return query.outerjoin(
        ITPortalToolUsageEvent,
        GenerationRecord.source_usage_event_id == ITPortalToolUsageEvent.id,
    )


# NULL when none of the group's generations has a rate ("Not set"); otherwise
# the cost of the ones that do.
def _cost_sum_expr(rate_expr, credits_col=GenerationRecord.credits_burned):
    return func.sum(credits_col * rate_expr)


# Credits of the group's generations whose account has no rate: left out of its cost.
def _unpriced_credits_expr(rate_expr, credits_col=GenerationRecord.credits_burned):
    return func.coalesce(func.sum(case((rate_expr.is_(None), credits_col), else_=0)), 0)


def _cost(query, rate_expr) -> Optional[float]:
    value = _with_cost_join(query).with_entities(_cost_sum_expr(rate_expr)).scalar()
    return float(value) if value is not None else None


def _unpriced_credits(query, rate_expr) -> float:
    return float(_with_cost_join(query).with_entities(_unpriced_credits_expr(rate_expr)).scalar() or 0)


def _money(value) -> Optional[float]:
    """A cost for the JSON: None stays None ("Not set")."""
    return round(float(value), 2) if value is not None else None


def _known_sum(values) -> Optional[float]:
    """Sum of the costs that are set; None when none of them is."""
    known = [v for v in values if v is not None]
    return round(sum(known), 2) if known else None


def _success_count(query) -> int:
    return int(
        query.with_entities(func.count(GenerationRecord.id))
        .filter(GenerationRecord.capture_status.in_(SUCCESS_STATUSES))
        .scalar()
        or 0
    )


# A user is "active on a day" when a row exists with a login or heartbeats.
_ACTIVE_ROW = or_(UserActivity.login_time.isnot(None), UserActivity.heartbeat_count > 0)


def _active_users(db: Session, start_dt, end_exclusive, department: Optional[str]) -> int:
    """Distinct users present in the window, measured from captured presence.

    Deliberately NOT User.last_login: that column only moves on a fresh
    authentication, so anyone whose session persists across days reads as
    inactive even while they are using the product. Counting user_activities
    rows also keeps this KPI identical to its /users/active drill-down.
    """
    q = (
        db.query(func.count(func.distinct(UserActivity.user_id)))
        .join(User, UserActivity.user_id == User.id)
        .filter(
            User.is_deleted.is_(False),
            UserActivity.date >= start_dt.date(),
            UserActivity.date < end_exclusive.date(),
            _ACTIVE_ROW,
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    return int(q.scalar() or 0)


def _total_users(db: Session, department: Optional[str]) -> int:
    q = db.query(func.count(User.id)).filter(User.is_deleted.is_(False))
    if department and department != "all":
        q = q.filter(User.department == department)
    return int(q.scalar() or 0)


# Timestamps are stored in UTC but the whole team works in IST, so any
# hour-of-day reporting has to be shifted before bucketing — otherwise the
# 6pm IST peak is reported as a 12:30pm one.
LOCAL_TZ_OFFSET = timedelta(minutes=330)  # Asia/Kolkata, UTC+5:30
LOCAL_TZ_LABEL = "IST"


def _local_hour(dt) -> int:
    """Hour of day in the reporting timezone (IST) for a UTC timestamp."""
    return (dt + LOCAL_TZ_OFFSET).hour


def _ist_iso(dt) -> Optional[str]:
    """Serialize a UTC-naive timestamp as IST wall-clock ISO for report display.

    created_at columns are stored in UTC (datetime.utcnow). The report frontends
    render times with `new Date(iso).toLocaleTimeString()`, which shows a naive
    ISO string as-is, so baking the +05:30 offset here makes those columns read in
    IST regardless of the server/browser timezone. Use this for UTC-stored
    timestamps (generations, tool-usage events, conversations) — NOT for values
    that are already stored in local time.
    """
    return (dt + LOCAL_TZ_OFFSET).isoformat() if dt else None


# A generation is treated as a "video" when it carries a duration label,
# otherwise it is counted as an image. Kling clips always carry a duration.
def _is_video_filter(query):
    return query.filter(
        GenerationRecord.duration_label.isnot(None),
        GenerationRecord.duration_label != "",
    )


def _is_image_filter(query):
    from sqlalchemy import or_

    return query.filter(
        or_(GenerationRecord.duration_label.is_(None), GenerationRecord.duration_label == "")
    )


# ---------------------------------------------------------------------------
# Filter options
# ---------------------------------------------------------------------------
_REPORT_FILTERS_CACHE: dict = {"at": 0.0, "data": None}
_REPORT_FILTERS_LOCK = threading.Lock()


@router.get("/filters")
def report_filters(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Round 9 (PERF-B5-09): the filter options (same for every admin, they change
    rarely) are built by several unwindowed SELECT DISTINCT scans of the capture
    and generation tables - on every report page load, with no statement timeout.
    Cached per worker for REPORT_FILTERS_CACHE_SECONDS (default 300)."""
    import time as _time

    ttl = max(0, int(os.getenv("REPORT_FILTERS_CACHE_SECONDS") or 300))
    with _REPORT_FILTERS_LOCK:
        cached = _REPORT_FILTERS_CACHE["data"]
        if cached is not None and _time.monotonic() - _REPORT_FILTERS_CACHE["at"] < ttl:
            return cached
    data = _build_report_filters(db, current_user)
    with _REPORT_FILTERS_LOCK:
        _REPORT_FILTERS_CACHE.update(at=_time.monotonic(), data=data)
    return data


def _build_report_filters(db: Session, current_user: User):
    departments = [
        row[0]
        for row in db.query(User.department)
        .filter(User.is_deleted.is_(False), User.department.isnot(None), User.department != "")
        .distinct()
        .order_by(User.department.asc())
        .all()
    ]
    providers = [
        row[0]
        for row in db.query(GenerationRecord.provider)
        .filter(GenerationRecord.provider.isnot(None))
        .distinct()
        .order_by(GenerationRecord.provider.asc())
        .all()
    ]
    models = [
        row[0]
        for row in db.query(GenerationRecord.model_label)
        .filter(GenerationRecord.model_label.isnot(None), GenerationRecord.model_label != "")
        .distinct()
        .order_by(GenerationRecord.model_label.asc())
        .limit(100)
        .all()
    ]
    # Kling accounts (credential -> person name / email) for the account filter.
    wide_start = datetime(2000, 1, 1)
    wide_end = datetime.utcnow() + timedelta(days=1)
    label_map = _kling_account_label_map(db, wide_start, wide_end)
    emails = {e.lower() for e in label_map.values() if e and "@" in e}
    email_to_name = {}
    if emails:
        for name, email in db.query(User.name, User.email).filter(func.lower(User.email).in_(list(emails))).all():
            if email and name:
                email_to_name[email.lower()] = name
    kling_accounts = sorted(
        [
            {"credentialId": cid, "label": (email_to_name.get((e or "").lower()) or e or f"Account #{cid}")}
            for cid, e in label_map.items()
        ],
        key=lambda a: a["label"].lower(),
    )
    # Kling users: the PEOPLE who actually generated, as distinct from the
    # shared Kling logins above — several people share one credential.
    kling_user_rows = (
        db.query(
            User.id, User.name, User.department,
            func.count(GenerationRecord.id).label("generations"),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            User.is_deleted.is_(False),
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.provider == KLING_PROVIDER,
        )
        .group_by(User.id, User.name, User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .all()
    )
    kling_users = [
        {
            "userId": uid,
            "name": name or f"User #{uid}",
            "department": dept or "Unassigned",
            "generations": int(count or 0),
        }
        for uid, name, dept, count in kling_user_rows
    ]

    # Every active tool in the system (the IT portal catalogue), as the value
    # the reports' Tool filter sends: the provider id the capture data uses.
    # Tools with generations but no catalogue entry are kept too.
    slug_to_provider = {"chat-gpt": "chatgpt", "epidemic-sound": "epidemicsound"}
    tool_options = {}
    for tool_name, slug in (
        db.query(ITPortalTool.name, ITPortalTool.slug)
        .filter(ITPortalTool.is_active.is_(True))
        .order_by(ITPortalTool.name.asc())
        .all()
    ):
        key = slug_to_provider.get((slug or "").lower(), (slug or "").lower())
        if key and key not in tool_options:
            tool_options[key] = tool_name
    for provider_id in providers:
        tool_options.setdefault(provider_id, provider_id)
    tools = [{"id": key, "name": tool_name} for key, tool_name in tool_options.items()]

    # Accounts (tool logins) and users for each tool, so the Account/User
    # filters can follow the selected Tool; "all" holds every one of them.
    tool_key_by_id = {}
    for tool_id, slug in db.query(ITPortalTool.id, ITPortalTool.slug).all():
        tool_key_by_id[tool_id] = slug_to_provider.get((slug or "").lower(), (slug or "").lower())

    def _scope(key):
        return tool_scopes.setdefault(key, {"accounts": {}, "users": {}})

    # Catalogue names are free text ("CHAT GPT", "heygen"); these read better.
    display_names = {
        "chatgpt": "ChatGPT", "claude": "Claude", "kling": "Kling AI", "freepik": "Freepik",
        "heygen": "HeyGen", "elevenlabs": "ElevenLabs", "higgsfield": "Higgsfield",
        "epidemicsound": "Epidemic Sound", "genspark": "GenSpark",
    }
    tool_scopes = {}
    # Only accounts that were actually used (a usage event or a capture upload
    # names them) - every saved login, incl. never-used per-user copies, made
    # the list unusably long.
    capture_triples = _capture_tool_account_user_triples(db)
    used_credential_ids = {
        cid for (cid,) in db.query(ITPortalToolUsageEvent.credential_id)
        .filter(ITPortalToolUsageEvent.credential_id.isnot(None)).distinct().all()
    } | {
        cid for (cid,) in db.query(ConversationCaptureEvent.credential_id)
        .filter(ConversationCaptureEvent.credential_id.isnot(None)).distinct().all()
    } | {cid for _tool_id, cid, _uid in capture_triples if cid}
    for cred_id, tool_id, login_encrypted in (
        db.query(ITPortalToolCredential.id, ITPortalToolCredential.tool_id, ITPortalToolCredential.login_identifier_encrypted)
        .filter(ITPortalToolCredential.id.in_(used_credential_ids) if used_credential_ids else literal(False))
        .all()
    ):
        key = tool_key_by_id.get(tool_id)
        if not key:
            continue
        try:
            login = (decrypt_secret(login_encrypted) or "").strip()
        except Exception:
            login = ""
        # Kling captures the account's own email on each event - same label
        # the Kling account filter has always shown.
        label = login or label_map.get(cred_id) or f"Account #{cred_id}"
        _scope(key)["accounts"][cred_id] = label
        _scope("all")["accounts"][cred_id] = f"{display_names.get(key) or tool_options.get(key, key)} - {label}"

    user_info = {
        uid: (name or f"User #{uid}", dept or "Unassigned")
        for uid, name, dept in db.query(User.id, User.name, User.department).filter(User.is_deleted.is_(False)).all()
    }

    def _add_user(key, uid):
        if key and uid in user_info:
            _scope(key)["users"][uid] = user_info[uid]
            _scope("all")["users"][uid] = user_info[uid]

    for tool_id, uid in db.query(ITPortalToolUsageEvent.tool_id, ITPortalToolUsageEvent.user_id).distinct().all():
        _add_user(tool_key_by_id.get(tool_id), uid)
    for tool_id, _cid, uid in capture_triples:
        _add_user(tool_key_by_id.get(tool_id), uid)
    for provider_id, uid in (
        db.query(GenerationRecord.provider, GenerationRecord.owner_user_id)
        .filter(GenerationRecord.owner_user_id.isnot(None))
        .distinct()
        .all()
    ):
        _add_user(provider_id, uid)
    for provider_id, uid in (
        db.query(ConversationRecord.provider, ConversationRecord.owner_user_id)
        .filter(ConversationRecord.owner_user_id.isnot(None))
        .distinct()
        .all()
    ):
        _add_user(provider_id, uid)

    tool_scopes_out = {
        key: {
            "accounts": sorted(
                [{"credentialId": cid, "label": label} for cid, label in scope["accounts"].items()],
                key=lambda a: a["label"].lower(),
            ),
            "users": sorted(
                [{"userId": uid, "name": name, "department": dept} for uid, (name, dept) in scope["users"].items()],
                key=lambda u: u["name"].lower(),
            ),
        }
        for key, scope in tool_scopes.items()
    }

    return {
        "success": True,
        "departments": departments,
        "providers": providers,
        "tools": tools,
        "toolScopes": tool_scopes_out,
        "models": models,
        "klingAccounts": kling_accounts,
        "klingUsers": kling_users,
    }


# ---------------------------------------------------------------------------
# Executive Command Center
# ---------------------------------------------------------------------------
@router.get("/executive")
def executive_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)

    def block(s, e):
        base = _gen_query(db, s, e, department)
        gens = _count(base)
        videos = _count(_is_video_filter(_gen_query(db, s, e, department)))
        images = _count(_is_image_filter(_gen_query(db, s, e, department)))
        credits = _credits(_gen_query(db, s, e, department))
        active = _active_users(db, s, e, department)
        return {"gens": gens, "videos": videos, "images": images, "credits": credits, "active": active}

    cur = block(start_dt, end_exclusive)
    prv = block(prev_start, prev_end)

    total_users = _total_users(db, department)
    adoption_cur = round((cur["active"] / total_users) * 100.0, 1) if total_users else 0.0
    prev_total = total_users  # headcount is treated as stable across the comparison window
    adoption_prev = round((prv["active"] / prev_total) * 100.0, 1) if prev_total else 0.0

    # Task productivity (real completion signal; lift % needs a baseline).
    tasks_created = int(
        db.query(func.count(Task.id))
        .filter(Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive))
        .scalar()
        or 0
    )
    tasks_completed = int(
        db.query(func.count(Task.id))
        .filter(
            Task.status == TaskStatus.COMPLETED,
            Task.completed_at.isnot(None),
            Task.completed_at >= _utc_bound(start_dt),
            Task.completed_at < _utc_bound(end_exclusive),
        )
        .scalar()
        or 0
    )

    # Daily sparkline series (generations + credits) across the current window.
    daily_rows = (
        _gen_query(db, start_dt, end_exclusive, department)
        .with_entities(
            func.date(GenerationRecord.created_at + IST_INTERVAL).label("day"),
            func.count(GenerationRecord.id).label("count"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(func.date(GenerationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(GenerationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    series_generations = [{"date": str(d), "value": int(c)} for d, c, _cr in daily_rows]
    series_credits = [{"date": str(d), "value": float(cr)} for d, _c, cr in daily_rows]

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "activeUsers": _metric(cur["active"], prv["active"]),
            "aiGenerations": {**_metric(cur["gens"], prv["gens"]), "series": series_generations},
            "videosGenerated": _metric(cur["videos"], prv["videos"]),
            "imagesGenerated": _metric(cur["images"], prv["images"]),
            "aiCost": {**_metric(cur["credits"], prv["credits"]), "unit": "credits", "series": series_credits},
            "productivityImprovement": _metric(None, None, baseline_required=True),
            "aiAdoptionRate": {**_metric(adoption_cur, adoption_prev), "unit": "%"},
            "roi": _metric(None, None, baseline_required=True),
        },
        "tasks": {
            "created": tasks_created,
            "completed": tasks_completed,
            "completionRate": round((tasks_completed / tasks_created) * 100.0, 1) if tasks_created else 0.0,
        },
        "context": {"totalUsers": total_users},
    }


# ---------------------------------------------------------------------------
# Kling Intelligence
# ---------------------------------------------------------------------------
@router.get("/kling/summary")
def kling_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)

    def block(s, e):
        base = _gen_query(db, s, e, department, provider=KLING_PROVIDER, user=user)
        total = _count(base)
        success = _success_count(_gen_query(db, s, e, department, provider=KLING_PROVIDER, user=user))
        credits = _credits(_gen_query(db, s, e, department, provider=KLING_PROVIDER, user=user))
        unique_users = int(
            _gen_query(db, s, e, department, provider=KLING_PROVIDER, user=user)
            .with_entities(func.count(func.distinct(GenerationRecord.owner_user_id)))
            .scalar()
            or 0
        )
        return {"total": total, "success": success, "credits": credits, "users": unique_users}

    cur = block(start_dt, end_exclusive)
    prv = block(prev_start, prev_end)

    avg_cur = round(cur["total"] / cur["users"], 1) if cur["users"] else 0.0
    avg_prv = round(prv["total"] / prv["users"], 1) if prv["users"] else 0.0
    success_rate_cur = round((cur["success"] / cur["total"]) * 100.0, 1) if cur["total"] else 0.0
    success_rate_prv = round((prv["success"] / prv["total"]) * 100.0, 1) if prv["total"] else 0.0

    # Status breakdown for an honest success/failure view.
    status_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=KLING_PROVIDER, user=user)
        .with_entities(GenerationRecord.capture_status, func.count(GenerationRecord.id))
        .group_by(GenerationRecord.capture_status)
        .all()
    )
    status_breakdown = [{"status": s or "unknown", "count": int(c)} for s, c in status_rows]

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "totalVideos": _metric(cur["total"], prv["total"]),
            "uniqueUsers": _metric(cur["users"], prv["users"]),
            "avgVideosPerUser": _metric(avg_cur, avg_prv),
            "successRate": {**_metric(success_rate_cur, success_rate_prv), "unit": "%"},
            "creditsConsumed": {**_metric(cur["credits"], prv["credits"]), "unit": "credits"},
        },
        "statusBreakdown": status_breakdown,
    }


@router.get("/kling/trends")
def kling_trends(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    # Daily generation trend.
    daily_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=KLING_PROVIDER, user=user)
        .with_entities(
            func.date(GenerationRecord.created_at + IST_INTERVAL).label("day"),
            func.count(GenerationRecord.id).label("count"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(func.date(GenerationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(GenerationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    daily = [{"date": str(d), "videos": int(c), "credits": float(cr)} for d, c, cr in daily_rows]

    # By department.
    dept_rows = (
        db.query(User.department, func.count(GenerationRecord.id))
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.provider == KLING_PROVIDER,
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            User.department.isnot(None),
        )
        .group_by(User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .all()
    )
    by_department = [{"department": d or "Unassigned", "videos": int(c)} for d, c in dept_rows]

    # Peak usage hour (DB-agnostic: bucket created_at in Python).
    created_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=KLING_PROVIDER, user=user)
        .with_entities(GenerationRecord.created_at, GenerationRecord.capture_status)
        .all()
    )
    hour_buckets = defaultdict(int)
    success_total = 0
    failure_total = 0
    for created_at, status in created_rows:
        if created_at is not None:
            hour_buckets[_local_hour(created_at)] += 1
        if status in SUCCESS_STATUSES:
            success_total += 1
        else:
            failure_total += 1
    by_hour = [{"hour": h, "videos": hour_buckets.get(h, 0)} for h in range(24)]

    return {
        "success": True,
        "daily": daily,
        "byDepartment": by_department,
        "byHour": by_hour,
        "successVsFailure": [
            {"label": "Success", "count": success_total},
            {"label": "Failure", "count": failure_total},
        ],
    }


@router.get("/kling/users")
def kling_users(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    rows = (
        db.query(
            User.id,
            User.name,
            User.avatar,
            User.department,
            func.count(GenerationRecord.id).label("videos"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.provider == KLING_PROVIDER,
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if department and department != "all":
        rows = rows.filter(User.department == department)
    if user:
        rows = rows.filter(User.id == user)
    rows = (
        rows.group_by(User.id, User.name, User.avatar, User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )

    # Success counts per user (separate pass keeps the query portable).
    user_ids = [r[0] for r in rows]
    success_map = {}
    if user_ids:
        success_rows = (
            db.query(GenerationRecord.owner_user_id, func.count(GenerationRecord.id))
            .filter(
                GenerationRecord.archived_at.is_(None),
                GenerationRecord.provider == KLING_PROVIDER,
                GenerationRecord.created_at >= _utc_bound(start_dt),
                GenerationRecord.created_at < _utc_bound(end_exclusive),
                GenerationRecord.owner_user_id.in_(user_ids),
                GenerationRecord.capture_status.in_(SUCCESS_STATUSES),
            )
            .group_by(GenerationRecord.owner_user_id)
            .all()
        )
        success_map = {uid: int(c) for uid, c in success_rows}

    users = []
    for rank, (uid, name, avatar, dept, videos, credits) in enumerate(rows, start=1):
        videos = int(videos)
        success = success_map.get(uid, 0)
        users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "videos": videos,
            "successRate": round((success / videos) * 100.0, 1) if videos else 0.0,
            "credits": float(credits),
        })

    return {"success": True, "users": users}


# ---------------------------------------------------------------------------
# Freepik / Magnific Analytics
# ---------------------------------------------------------------------------
# Mirrors the Kling summary/trends/users trio above, on the same generic
# GenerationRecord table (provider="freepik") - Freepik generations DO carry
# real per-employee attribution (owner_user_id), unlike Kling's shared-login
# account, so no separate "account intelligence" layer is needed here.
#
# One real difference: GenerationRecord.credits_burned collapses Freepik's two
# distinct numbers (an actual *charged* deduction vs. a pre-generation
# *estimated* cost - see FreepikGeneration.credits_charged/credits_estimated)
# into one column. creditsEstimated below reads FreepikGeneration directly
# rather than losing that distinction.
def _freepik_estimated_credits(db: Session, start_dt, end_exclusive, department: Optional[str], user: Optional[int]) -> float:
    """Estimated credits over EXACTLY the population the charged figure beside
    it uses.

    This used to stand alone on FreepikGeneration: it required a resolved
    owner and windowed on provider_created_at, while the charged number
    (_credits over _gen_query) required neither and windowed on
    GenerationRecord.created_at. Unattributed generations are not an edge case
    - the 15-minute ownership freshness gate leaves reconciliation imports
    deliberately unowned - so they landed in charged but not estimated, and
    the two KPIs sitting side by side in the UI diverged in a way that reads
    as an overcharge. Driving both off the same _gen_query and reaching
    FreepikGeneration only for the estimate column keeps one definition of
    "which generations are in this window".
    """
    q = (
        _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
        .join(FreepikGeneration, FreepikGeneration.generation_record_id == GenerationRecord.id)
        .with_entities(func.coalesce(func.sum(FreepikGeneration.credits_estimated), 0.0))
    )
    return float(q.scalar() or 0)


@router.get("/freepik/summary")
def freepik_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)

    def block(s, e):
        base = _gen_query(db, s, e, department, provider=FREEPIK_PROVIDER, user=user)
        total = _count(base)
        success = _success_count(_gen_query(db, s, e, department, provider=FREEPIK_PROVIDER, user=user))
        charged = _credits(_gen_query(db, s, e, department, provider=FREEPIK_PROVIDER, user=user))
        estimated = _freepik_estimated_credits(db, s, e, department, user)
        unique_users = int(
            _gen_query(db, s, e, department, provider=FREEPIK_PROVIDER, user=user)
            .with_entities(func.count(func.distinct(GenerationRecord.owner_user_id)))
            .scalar()
            or 0
        )
        return {"total": total, "success": success, "charged": charged, "estimated": estimated, "users": unique_users}

    cur = block(start_dt, end_exclusive)
    prv = block(prev_start, prev_end)

    avg_cur = round(cur["total"] / cur["users"], 1) if cur["users"] else 0.0
    avg_prv = round(prv["total"] / prv["users"], 1) if prv["users"] else 0.0
    success_rate_cur = round((cur["success"] / cur["total"]) * 100.0, 1) if cur["total"] else 0.0
    success_rate_prv = round((prv["success"] / prv["total"]) * 100.0, 1) if prv["total"] else 0.0

    status_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
        .with_entities(GenerationRecord.capture_status, func.count(GenerationRecord.id))
        .group_by(GenerationRecord.capture_status)
        .all()
    )
    status_breakdown = [{"status": s or "unknown", "count": int(c)} for s, c in status_rows]

    # Video vs image split - see providers/freepik/normalization.py's
    # duration_label mapping (only video-generator creations set it).
    media_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
        .with_entities(
            case((and_(GenerationRecord.duration_label.isnot(None), GenerationRecord.duration_label != ""), "video"), else_="image").label("kind"),
            func.count(GenerationRecord.id),
        )
        .group_by("kind")
        .all()
    )
    media_breakdown = [{"kind": k, "count": int(c)} for k, c in media_rows]

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "totalGenerations": _metric(cur["total"], prv["total"]),
            "uniqueUsers": _metric(cur["users"], prv["users"]),
            "avgGenerationsPerUser": _metric(avg_cur, avg_prv),
            "successRate": {**_metric(success_rate_cur, success_rate_prv), "unit": "%"},
            "creditsCharged": {**_metric(cur["charged"], prv["charged"]), "unit": "credits"},
            "creditsEstimated": {**_metric(cur["estimated"], prv["estimated"]), "unit": "credits"},
        },
        "statusBreakdown": status_breakdown,
        "mediaBreakdown": media_breakdown,
    }


@router.get("/freepik/trends")
def freepik_trends(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    daily_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
        .with_entities(
            func.date(GenerationRecord.created_at + IST_INTERVAL).label("day"),
            func.count(GenerationRecord.id).label("count"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(func.date(GenerationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(GenerationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    daily = [{"date": str(d), "generations": int(c), "creditsCharged": float(cr)} for d, c, cr in daily_rows]

    dept_rows = (
        db.query(User.department, func.count(GenerationRecord.id))
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.provider == FREEPIK_PROVIDER,
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            User.department.isnot(None),
        )
        .group_by(User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .all()
    )
    by_department = [{"department": d or "Unassigned", "generations": int(c)} for d, c in dept_rows]

    created_rows = (
        _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
        .with_entities(GenerationRecord.created_at, GenerationRecord.capture_status)
        .all()
    )
    hour_buckets = defaultdict(int)
    success_total = 0
    failure_total = 0
    for created_at, status in created_rows:
        if created_at is not None:
            hour_buckets[_local_hour(created_at)] += 1
        if status in SUCCESS_STATUSES:
            success_total += 1
        else:
            failure_total += 1
    by_hour = [{"hour": h, "generations": hour_buckets.get(h, 0)} for h in range(24)]

    return {
        "success": True,
        "daily": daily,
        "byDepartment": by_department,
        "byHour": by_hour,
        "successVsFailure": [
            {"label": "Success", "count": success_total},
            {"label": "Failure", "count": failure_total},
        ],
    }


@router.get("/freepik/users")
def freepik_users(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    rows = (
        db.query(
            User.id,
            User.name,
            User.avatar,
            User.department,
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.provider == FREEPIK_PROVIDER,
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if department and department != "all":
        rows = rows.filter(User.department == department)
    if user:
        rows = rows.filter(User.id == user)
    rows = (
        rows.group_by(User.id, User.name, User.avatar, User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )

    user_ids = [r[0] for r in rows]
    success_map = {}
    estimated_map = {}
    if user_ids:
        success_rows = (
            db.query(GenerationRecord.owner_user_id, func.count(GenerationRecord.id))
            .filter(
                GenerationRecord.archived_at.is_(None),
                GenerationRecord.provider == FREEPIK_PROVIDER,
                GenerationRecord.created_at >= _utc_bound(start_dt),
                GenerationRecord.created_at < _utc_bound(end_exclusive),
                GenerationRecord.owner_user_id.in_(user_ids),
                GenerationRecord.capture_status.in_(SUCCESS_STATUSES),
            )
            .group_by(GenerationRecord.owner_user_id)
            .all()
        )
        success_map = {uid: int(c) for uid, c in success_rows}

        # Windowed through GenerationRecord, not FreepikGeneration's own
        # provider_created_at, so each row's estimated credits are attributed
        # to the same user and the same day as its charged credits in the
        # `rows` query above - see _freepik_estimated_credits' docstring.
        estimated_rows = (
            db.query(
                GenerationRecord.owner_user_id,
                func.coalesce(func.sum(FreepikGeneration.credits_estimated), 0.0),
            )
            .join(FreepikGeneration, FreepikGeneration.generation_record_id == GenerationRecord.id)
            .filter(
                GenerationRecord.archived_at.is_(None),
                GenerationRecord.provider == FREEPIK_PROVIDER,
                GenerationRecord.created_at >= _utc_bound(start_dt),
                GenerationRecord.created_at < _utc_bound(end_exclusive),
                GenerationRecord.owner_user_id.in_(user_ids),
            )
            .group_by(GenerationRecord.owner_user_id)
            .all()
        )
        estimated_map = {uid: float(c) for uid, c in estimated_rows}

    users = []
    for rank, (uid, name, avatar, dept, generations, credits) in enumerate(rows, start=1):
        generations = int(generations)
        success = success_map.get(uid, 0)
        users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "generations": generations,
            "successRate": round((success / generations) * 100.0, 1) if generations else 0.0,
            "creditsCharged": float(credits),
            "creditsEstimated": estimated_map.get(uid, 0.0),
        })

    return {"success": True, "users": users}


# Round 10: the "Unassigned" label inlined as SQL text. As a bound parameter each copy -
# in SELECT and in GROUP BY - was sent separately ($2, $3) by the psycopg 3 driver, so
# Postgres could not see they were the same expression (GroupingError, 500) on the
# Freepik / Kling task and client breakdowns.
_UNASSIGNED = literal_column("'Unassigned'")

@router.get("/freepik/tasks")
def freepik_tasks_breakdown(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Task Mapping breakdown - how many Freepik generations were linked to
    each task, and how many credits they burned. Rows with no linked task
    collapse into "Unassigned", mirroring freepik_trends' department split."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    base = _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
    rows = (
        base.with_entities(
            GenerationRecord.linked_task_id,
            func.coalesce(GenerationRecord.linked_task_name, _UNASSIGNED).label("task_name"),
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(GenerationRecord.linked_task_id, func.coalesce(GenerationRecord.linked_task_name, _UNASSIGNED))
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )
    return {
        "success": True,
        "tasks": [
            {"taskId": task_id, "taskName": task_name, "generations": int(generations), "creditsCharged": float(credits)}
            for task_id, task_name, generations, credits in rows
        ],
    }


@router.get("/freepik/clients")
def freepik_clients_breakdown(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Client Mapping breakdown - same idea as freepik_tasks_breakdown, for
    the admin-curated Client list instead (see utils/client_gate.py)."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    base = _gen_query(db, start_dt, end_exclusive, department, provider=FREEPIK_PROVIDER, user=user)
    rows = (
        base.with_entities(
            GenerationRecord.linked_client_id,
            func.coalesce(GenerationRecord.linked_client_name, _UNASSIGNED).label("client_name"),
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(GenerationRecord.linked_client_id, func.coalesce(GenerationRecord.linked_client_name, _UNASSIGNED))
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )
    return {
        "success": True,
        "clients": [
            {"clientId": client_id, "clientName": client_name, "generations": int(generations), "creditsCharged": float(credits)}
            for client_id, client_name, generations, credits in rows
        ],
    }


@router.get("/kling/tasks")
def kling_tasks_breakdown(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Task Mapping breakdown - Kling's equivalent of freepik_tasks_breakdown,
    now that Kling has its own pre-generation Task/Client gate (see
    content-kling-task-modal.js). Rows with no linked task collapse into
    "Unassigned"."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    base = _gen_query(db, start_dt, end_exclusive, department, provider=KLING_PROVIDER, user=user)
    rows = (
        base.with_entities(
            GenerationRecord.linked_task_id,
            func.coalesce(GenerationRecord.linked_task_name, _UNASSIGNED).label("task_name"),
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(GenerationRecord.linked_task_id, func.coalesce(GenerationRecord.linked_task_name, _UNASSIGNED))
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )
    return {
        "success": True,
        "tasks": [
            {"taskId": task_id, "taskName": task_name, "generations": int(generations), "creditsCharged": float(credits)}
            for task_id, task_name, generations, credits in rows
        ],
    }


@router.get("/kling/clients")
def kling_clients_breakdown(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Client Mapping breakdown - same idea as kling_tasks_breakdown, for the
    admin-curated Client list instead (see utils/client_gate.py)."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    base = _gen_query(db, start_dt, end_exclusive, department, provider=KLING_PROVIDER, user=user)
    rows = (
        base.with_entities(
            GenerationRecord.linked_client_id,
            func.coalesce(GenerationRecord.linked_client_name, _UNASSIGNED).label("client_name"),
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
        )
        .group_by(GenerationRecord.linked_client_id, func.coalesce(GenerationRecord.linked_client_name, _UNASSIGNED))
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )
    return {
        "success": True,
        "clients": [
            {"clientId": client_id, "clientName": client_name, "generations": int(generations), "creditsCharged": float(credits)}
            for client_id, client_name, generations, credits in rows
        ],
    }


@router.get("/kling/export.xlsx")
def kling_export_xlsx(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """
    One-sheet Kling submission report: Employee Name, Department, Kling
    Videos, Kling Credits Used, and the client(s) they worked on (heaviest
    use first) — the same shape as the report the team has been assembling
    by hand, generated straight from live GenerationRecord data instead.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    user_rows_q = (
        db.query(
            User.id, User.name, User.department,
            func.count(GenerationRecord.id),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.provider == KLING_PROVIDER,
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if department and department != "all":
        user_rows_q = user_rows_q.filter(User.department == department)
    user_rows = (
        user_rows_q.group_by(User.id, User.name, User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .all()
    )

    # Per-user client mix (Client Mapping — see utils/client_gate.py), so
    # "Client Heavy Use" lists the client(s) each employee worked on, heaviest
    # generation count first, mirroring kling_clients_breakdown's ordering.
    user_ids = [r[0] for r in user_rows]
    client_counts: dict[int, Counter] = defaultdict(Counter)
    if user_ids:
        client_rows = (
            db.query(
                GenerationRecord.owner_user_id,
                func.coalesce(GenerationRecord.linked_client_name, ""),
                func.count(GenerationRecord.id),
            )
            .filter(
                GenerationRecord.archived_at.is_(None),
                GenerationRecord.provider == KLING_PROVIDER,
                GenerationRecord.created_at >= _utc_bound(start_dt),
                GenerationRecord.created_at < _utc_bound(end_exclusive),
                GenerationRecord.owner_user_id.in_(user_ids),
            )
            .group_by(GenerationRecord.owner_user_id, GenerationRecord.linked_client_name)
            .all()
        )
        for uid, client_name, count in client_rows:
            client_name = (client_name or "").strip()
            if client_name:
                client_counts[uid][client_name] += int(count)

    wb = Workbook()
    ws = wb.active
    ws.title = "Kling Report"

    headers = ["Employee Name", "Department", "Kling Videos", "Kling Credits Used", "Client Heavy Use"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for uid, name, dept, videos, credits in user_rows:
        clients_sorted = [client for client, _n in client_counts.get(uid, Counter()).most_common()]
        ws.append([
            name or f"User #{uid}",
            dept or "Unassigned",
            int(videos),
            round(float(credits)),
            ", ".join(clients_sorted),
        ])

    for idx, width in enumerate((24, 22, 14, 18, 42), start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"

    buf = io.BytesIO()
    from utils.xlsx_safe import neutralize_formulas  # SEC-031: no live formulas from data
    neutralize_formulas(wb)
    wb.save(buf)
    filename = f"Kling-Report_{(end_exclusive - timedelta(days=1)).date()}.xlsx"
    return Response(
        content=excel_safe(buf.getvalue()),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": content_disposition(filename)},
    )


# ---------------------------------------------------------------------------
# Kling Account & Usage Intelligence
# ---------------------------------------------------------------------------
# Built on it_portal_tool_usage_events (the raw capture) rather than the
# de-duplicated generation_records. Rationale from the data: all Kling activity is
# captured under a single shared company login, so per-employee attribution does
# not exist — the real cost/usage entity is the Kling ACCOUNT (credential_id). The
# usage-event layer also carries event_type/status, model_label and per-event
# credits that generation_records lacks. IST (+05:30) is used for hour-of-day so
# "peak hours" reflect the working day, not UTC.
KLING_TOOL_SLUGS = ("kling", "kling-ai", "klingai")
# Ignore obviously-garbage per-event credit values (e.g. a captured credits_before
# of 123456789) so a couple of bad rows don't dominate credit/cost totals.
IST_INTERVAL = text(f"interval '{_REPORT_TZ_MINUTES} minutes'")  # REPORTS_TIMEZONE offset (default IST, +330)
# Round 11 (ARCH-R11-01 / ARCH-R11-05): one definition of Kling generations, days and credits for
# every report - utils/kling_metrics.py.
from utils.kling_metrics import KLING_GENERATION_EVENT, MAX_SANE_KLING_CREDITS  # noqa: E402
from utils.kling_metrics import is_generation_expr as _kling_generation_expr  # noqa: E402
from utils.kling_metrics import owner_expr as _kling_owner_expr  # noqa: E402
from utils.kling_metrics import safe_credits_expr as _kling_safe_credits  # noqa: E402


def _kling_usage_query(db: Session, start_dt, end_exclusive, account=None):
    # Round 11 (ARCH-R11-01): a Kling event belongs to its IST event_date (as in Usage
    # Intelligence, the Credit Report and the Tools report) - this used the ingest time.
    q = (
        db.query(ITPortalToolUsageEvent)
        .join(ITPortalTool, ITPortalToolUsageEvent.tool_id == ITPortalTool.id)
        .filter(
            func.lower(func.coalesce(ITPortalTool.slug, "")).in_(KLING_TOOL_SLUGS),
            ITPortalToolUsageEvent.event_date >= start_dt.date(),
            ITPortalToolUsageEvent.event_date < end_exclusive.date(),
        )
    )
    if account not in (None, "", "all"):
        try:
            q = q.filter(ITPortalToolUsageEvent.credential_id == int(account))
        except (TypeError, ValueError):
            pass
    return q


def _kling_account_label_map(db: Session, start_dt, end_exclusive) -> dict:
    """Resolve each Kling credential_id to its captured human label
    (klingAccountLabel — typically the account's email).

    Read in Python rather than via SQL ``->>`` because some captured metadata
    contains a NUL char (\\u0000) that Postgres cannot convert to text. DISTINCT ON
    keeps this to one (most-recent) metadata row per credential in the window.
    """
    rows = (
        _kling_usage_query(db, start_dt, end_exclusive)
        .filter(ITPortalToolUsageEvent.credential_id.isnot(None))
        .with_entities(ITPortalToolUsageEvent.credential_id, ITPortalToolUsageEvent.metadata_json)
        .order_by(ITPortalToolUsageEvent.credential_id, ITPortalToolUsageEvent.created_at.desc())
        .distinct(ITPortalToolUsageEvent.credential_id)
        .all()
    )
    label_map: dict = {}
    for cid, md in rows:
        if isinstance(md, str):
            try:
                md = json.loads(md)
            except Exception:
                md = None
        if isinstance(md, dict):
            label = md.get("klingAccountLabel")
            label = label if isinstance(label, str) else None  # round 11 (BUG-R11-B3-07s): client metadata
            if label:
                label_map[cid] = label
    return label_map


@router.get("/kling/accounts")
def kling_accounts(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    account: Optional[str] = Query(None),
    by: Optional[str] = Query("account"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Per Kling account (credential) OR per generating user: usage, credits and ₹ cost.

    ``by='account'`` (default) groups by the shared Kling login. ``by='user'`` groups
    by the actual person who generated (usage-event ``user_id``) — so shared accounts
    are split back to the individual employee. ``account`` (a credential id) restricts
    to one account (combine with by='user' to see who used that shared account).
    """
    start_dt, end_exclusive, _ps, _pe, days = _resolve_period(start, end)
    rate_expr, currency = _credit_rate_context(db)  # keys on credential_id
    sane_credits = _kling_safe_credits(ITPortalToolUsageEvent)   # round 11 (ARCH-R11-05): the shared rule
    cost_expr = _cost_sum_expr(rate_expr, sane_credits)

    # Round 9 (BUG-B5-12): a Kling job recorded twice counts once, as in the Credit Report -
    # round 11 (BUG-R11-B5-02): and "by person" credits it to whoever started it.
    from datetime import timedelta as _td
    from utils.credit_report.dedupe import kling_dedup_rules

    duplicate_ids, owners = kling_dedup_rules(db, start_dt.date(), (end_exclusive - _td(days=1)).date())
    gen_filter = _kling_generation_expr(ITPortalToolUsageEvent, duplicate_ids)   # round 11 (ARCH-R11-01)
    person = _kling_owner_expr(owners, ITPortalToolUsageEvent)

    mode = (by or "account").lower()
    if mode == "user-account":
        group_cols = (person, ITPortalToolUsageEvent.credential_id)
    elif mode == "user":
        group_cols = (person,)
    else:
        group_cols = (ITPortalToolUsageEvent.credential_id,)
    rows = (
        _kling_usage_query(db, start_dt, end_exclusive, account=account)
        .filter(~ITPortalToolUsageEvent.id.in_(duplicate_ids or {0}))
        .with_entities(
            *group_cols,
            func.count(ITPortalToolUsageEvent.id),
            func.count(ITPortalToolUsageEvent.id).filter(gen_filter),
            func.coalesce(func.sum(sane_credits), 0),
            cost_expr,
            _unpriced_credits_expr(rate_expr, sane_credits),
        )
        .group_by(*group_cols)
        .all()
    )

    # Account (credential) label resolver: owner name where the email matches a user.
    label_map = _kling_account_label_map(db, start_dt, end_exclusive)
    emails = {e.lower() for e in label_map.values() if e and "@" in e}
    email_to_name = {}
    if emails:
        for name, email in db.query(User.name, User.email).filter(func.lower(User.email).in_(list(emails))).all():
            if email and name:
                email_to_name[email.lower()] = name

    def account_label(cid):
        email = label_map.get(cid)
        person = email_to_name.get(email.lower()) if email else None
        return (person or email or (f"Account #{cid}" if cid is not None else "Unlinked"), person, email)

    # Generating-person resolver.
    uid_needed = set(r[0] for r in rows) if mode in ("user", "user-account") else set()
    users = {
        uid: (name, email)
        for uid, name, email in db.query(User.id, User.name, User.email).filter(User.id.in_([x for x in uid_needed if x is not None])).all()
    } if uid_needed else {}

    def user_label(uid):
        name, email = users.get(uid, (None, None))
        return (name or f"User #{uid}", name, email)

    ncols = len(group_cols)
    total_credits = sum(float(r[ncols + 2]) for r in rows)
    accounts = []
    for r in rows:
        keys = r[:ncols]
        events, gens, credits, cost, unpriced = r[ncols], r[ncols + 1], r[ncols + 2], r[ncols + 3], r[ncols + 4]
        credits = float(credits)
        gens = int(gens or 0)
        entry = {
            "events": int(events),
            "generations": gens,
            "credits": round(credits, 1),
            "cost": _money(cost),
            "creditsWithoutRate": round(float(unpriced or 0), 1),
            "avgCreditsPerGeneration": round(credits / gens, 1) if gens else 0.0,
            "creditSharePct": round(credits / total_credits * 100.0, 1) if total_credits else 0.0,
        }
        if mode == "user-account":
            uid, cid = keys
            uname, _, uemail = user_label(uid)
            alabel, aowner, aemail = account_label(cid)
            entry.update({
                "userId": uid, "credentialId": cid,
                "label": uname, "personName": uname, "accountEmail": uemail,
                "klingAccount": alabel, "klingAccountEmail": aemail,
            })
        elif mode == "user":
            (uid,) = keys
            uname, _, uemail = user_label(uid)
            entry.update({"userId": uid, "credentialId": None, "label": uname, "personName": uname, "accountEmail": uemail})
        else:
            (cid,) = keys
            alabel, aowner, aemail = account_label(cid)
            entry.update({"credentialId": cid, "userId": None, "label": alabel, "personName": aowner, "accountEmail": aemail})
        accounts.append(entry)
    accounts.sort(key=lambda a: (a["cost"] is not None, a["cost"] or 0, a["credits"]), reverse=True)

    return {
        "success": True,
        "currency": currency,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "totals": {
            "accounts": len(accounts),
            "credits": round(total_credits, 1),
            "cost": _known_sum(a["cost"] for a in accounts),
            "creditsWithoutRate": round(sum(a["creditsWithoutRate"] for a in accounts), 1),
            "generations": sum(a["generations"] for a in accounts),
        },
        "accounts": accounts,
    }


@router.get("/kling/timing")
def kling_timing(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """When Kling generations happen: hour-of-day, day-of-week and a day×hour heatmap (IST)."""
    start_dt, end_exclusive, _ps, _pe, days = _resolve_period(start, end)
    ist_ts = ITPortalToolUsageEvent.created_at + IST_INTERVAL
    hour_col = func.extract("hour", ist_ts)
    dow_col = func.extract("dow", ist_ts)  # 0=Sunday .. 6=Saturday (Postgres)
    from utils.credit_report.dedupe import kling_dedup_rules

    drop, _owners = kling_dedup_rules(db, start_dt.date(), (end_exclusive - timedelta(days=1)).date())
    base = _kling_usage_query(db, start_dt, end_exclusive).filter(
        _kling_generation_expr(ITPortalToolUsageEvent, drop),       # round 11 (ARCH-R11-01)
        ~ITPortalToolUsageEvent.id.in_(drop or {0}),
    )

    hour_rows = base.with_entities(hour_col, func.count(ITPortalToolUsageEvent.id)).group_by(hour_col).all()
    hour_map = {int(h): int(c) for h, c in hour_rows if h is not None}
    by_hour = [{"hour": h, "count": hour_map.get(h, 0)} for h in range(24)]

    dow_rows = base.with_entities(dow_col, func.count(ITPortalToolUsageEvent.id)).group_by(dow_col).all()
    dow_names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    dow_map = {int(d): int(c) for d, c in dow_rows if d is not None}
    by_day_of_week = [{"day": dow_names[d], "dow": d, "count": dow_map.get(d, 0)} for d in range(7)]

    heat_rows = base.with_entities(dow_col, hour_col, func.count(ITPortalToolUsageEvent.id)).group_by(dow_col, hour_col).all()
    heatmap = [
        {"dow": int(d), "day": dow_names[int(d)], "hour": int(h), "count": int(c)}
        for d, h, c in heat_rows if d is not None and h is not None
    ]

    peak = max(by_hour, key=lambda x: x["count"]) if any(x["count"] for x in by_hour) else None
    peak_day = max(by_day_of_week, key=lambda x: x["count"]) if any(x["count"] for x in by_day_of_week) else None

    return {
        "success": True,
        "timezone": "IST (+05:30)",
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "byHour": by_hour,
        "byDayOfWeek": by_day_of_week,
        "heatmap": heatmap,
        "peakHour": peak,
        "peakDay": peak_day,
    }


@router.get("/kling/funnel")
def kling_funnel(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Capture funnel and model mix: attempts vs settled generations, and which Kling models are used."""
    start_dt, end_exclusive, _ps, _pe, days = _resolve_period(start, end)
    base = _kling_usage_query(db, start_dt, end_exclusive)

    event_rows = (
        base.with_entities(
            ITPortalToolUsageEvent.event_type,
            ITPortalToolUsageEvent.status,
            func.count(ITPortalToolUsageEvent.id),
        )
        .group_by(ITPortalToolUsageEvent.event_type, ITPortalToolUsageEvent.status)
        .all()
    )
    events = [{"eventType": et or "unknown", "status": st or "unknown", "count": int(c)} for et, st, c in event_rows]

    clicks = sum(e["count"] for e in events if e["eventType"] == "generate_click")
    # Round 11 (ARCH-R11-01): the same generation count as every other report (deduped jobs,
    # including the ones only a history scan / balance fallback saw).
    from utils.credit_report.dedupe import kling_dedup_rules

    drop, _owners = kling_dedup_rules(db, start_dt.date(), (end_exclusive - timedelta(days=1)).date())
    generations = int(base.filter(_kling_generation_expr(ITPortalToolUsageEvent, drop),
                                  ~ITPortalToolUsageEvent.id.in_(drop or {0}))
                      .with_entities(func.count(ITPortalToolUsageEvent.id)).scalar() or 0)
    # Generations can exceed captured clicks (re-runs, or clicks the extension missed),
    # so this is reported as a ratio + a click-capture coverage %, not a >100% "conversion".
    generations_per_click = round(generations / clicks, 2) if clicks else None
    click_capture_pct = round(min(clicks / generations, 1.0) * 100.0, 1) if generations else None

    model_rows = (
        base.filter(ITPortalToolUsageEvent.model_label.isnot(None))
        .with_entities(ITPortalToolUsageEvent.model_label, func.count(ITPortalToolUsageEvent.id))
        .group_by(ITPortalToolUsageEvent.model_label)
        .order_by(func.count(ITPortalToolUsageEvent.id).desc())
        .all()
    )
    model_mix = [{"model": m, "count": int(c)} for m, c in model_rows]

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "funnel": {
            "capturedClicks": clicks,
            "generations": generations,
            "generationsPerClick": generations_per_click,
            "clickCapturePct": click_capture_pct,
        },
        "events": events,
        "modelMix": model_mix,
    }


# ---------------------------------------------------------------------------
# ChatGPT Intelligence  (reads the normalized conversation_records table)
# ---------------------------------------------------------------------------
def _conv_query(db: Session, start_dt, end_exclusive, department: Optional[str]):
    q = db.query(ConversationRecord).filter(
        ConversationRecord.archived_at.is_(None),
        ConversationRecord.provider == CHATGPT_PROVIDER,
        ConversationRecord.created_at >= _utc_bound(start_dt),
        ConversationRecord.created_at < _utc_bound(end_exclusive),
    )
    if department and department != "all":
        q = q.join(User, ConversationRecord.owner_user_id == User.id).filter(User.department == department)
    return q


@router.get("/chatgpt/summary")
def chatgpt_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)

    def block(s, e):
        base = _conv_query(db, s, e, department)
        conversations = int(base.with_entities(func.count(ConversationRecord.id)).scalar() or 0)
        prompts = int(_conv_query(db, s, e, department).with_entities(func.coalesce(func.sum(ConversationRecord.prompt_count), 0)).scalar() or 0)
        responses = int(_conv_query(db, s, e, department).with_entities(func.coalesce(func.sum(ConversationRecord.response_count), 0)).scalar() or 0)
        users = int(_conv_query(db, s, e, department).with_entities(func.count(func.distinct(ConversationRecord.owner_user_id))).scalar() or 0)
        return {"conversations": conversations, "prompts": prompts, "responses": responses, "users": users}

    cur = block(start_dt, end_exclusive)
    prv = block(prev_start, prev_end)

    avg_cur = round(cur["prompts"] / cur["conversations"], 1) if cur["conversations"] else 0.0
    avg_prv = round(prv["prompts"] / prv["conversations"], 1) if prv["conversations"] else 0.0

    daily_rows = (
        _conv_query(db, start_dt, end_exclusive, department)
        .with_entities(func.date(ConversationRecord.created_at + IST_INTERVAL), func.count(ConversationRecord.id))
        .group_by(func.date(ConversationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(ConversationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    series = [{"date": str(d), "value": int(c)} for d, c in daily_rows]

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "uniqueUsers": {**_metric(cur["users"], prv["users"]), "series": series},
            "conversations": {**_metric(cur["conversations"], prv["conversations"]), "series": series},
            "prompts": _metric(cur["prompts"], prv["prompts"]),
            "responses": _metric(cur["responses"], prv["responses"]),
            "avgPromptsPerConversation": _metric(avg_cur, avg_prv),
        },
        "messages": {
            "total": cur["prompts"] + cur["responses"],
            "avgPerConversation": round((cur["prompts"] + cur["responses"]) / cur["conversations"], 1) if cur["conversations"] else 0.0,
            "tokensBilled": None,  # ChatGPT billed tokens are not captured by the extension
        },
    }


@router.get("/chatgpt/trends")
def chatgpt_trends(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    daily_rows = (
        _conv_query(db, start_dt, end_exclusive, department)
        .with_entities(
            func.date(ConversationRecord.created_at + IST_INTERVAL),
            func.count(ConversationRecord.id),
            func.coalesce(func.sum(ConversationRecord.prompt_count), 0),
        )
        .group_by(func.date(ConversationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(ConversationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    daily = [{"date": str(d), "conversations": int(c), "prompts": int(p)} for d, c, p in daily_rows]

    model_label = func.coalesce(
        func.nullif(ConversationRecord.model_label, ""),
        func.nullif(ConversationRecord.gpt_version, ""),
        "Unknown",
    )
    model_rows = (
        _conv_query(db, start_dt, end_exclusive, department)
        .with_entities(model_label, func.count(ConversationRecord.id))
        .group_by(model_label)
        .order_by(func.count(ConversationRecord.id).desc())
        .limit(8)
        .all()
    )
    by_model = [{"model": m or "Unknown", "conversations": int(c)} for m, c in model_rows]

    dept_rows = (
        db.query(User.department, func.count(ConversationRecord.id))
        .join(ConversationRecord, ConversationRecord.owner_user_id == User.id)
        .filter(
            ConversationRecord.archived_at.is_(None),
            ConversationRecord.provider == CHATGPT_PROVIDER,
            ConversationRecord.created_at >= _utc_bound(start_dt),
            ConversationRecord.created_at < _utc_bound(end_exclusive),
            User.department.isnot(None),
        )
        .group_by(User.department)
        .order_by(func.count(ConversationRecord.id).desc())
        .limit(8)
        .all()
    )
    by_department = [{"department": d or "Unassigned", "conversations": int(c)} for d, c in dept_rows]

    created_rows = (
        _conv_query(db, start_dt, end_exclusive, department)
        .with_entities(ConversationRecord.created_at)
        .all()
    )
    hour_buckets = defaultdict(int)
    for (created_at,) in created_rows:
        if created_at is not None:
            hour_buckets[created_at.hour] += 1
    by_hour = [{"hour": h, "conversations": hour_buckets.get(h, 0)} for h in range(24)]

    return {"success": True, "daily": daily, "byModel": by_model, "byDepartment": by_department, "byHour": by_hour}


@router.get("/chatgpt/user-timeline")
def chatgpt_user_timeline(
    userId: int = Query(...),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """One person's ChatGPT activity per day — when they actually chatted.

    This is the chat-side counterpart to /users/timeline: it reports conversation
    and message volume per day plus the first/last chat time, rather than logins.
    """
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    u = db.query(User).filter(User.id == userId).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    ist_conv_at = ConversationRecord.created_at + IST_INTERVAL  # UTC-stored; bucket/window in IST
    day_expr = func.date(ist_conv_at)
    rows = (
        db.query(
            day_expr.label("day"),
            func.count(ConversationRecord.id).label("conversations"),
            func.coalesce(func.sum(ConversationRecord.prompt_count), 0).label("prompts"),
            func.coalesce(func.sum(ConversationRecord.response_count), 0).label("responses"),
            func.min(ist_conv_at).label("first_at"),
            func.max(ist_conv_at).label("last_at"),
            func.count(func.distinct(ConversationRecord.model_label)).label("models"),
        )
        .filter(
            ConversationRecord.archived_at.is_(None),
            ConversationRecord.provider == CHATGPT_PROVIDER,
            ConversationRecord.owner_user_id == userId,
            ConversationRecord.created_at >= _utc_bound(start_dt),
            ConversationRecord.created_at < _utc_bound(end_exclusive),
        )
        .group_by(day_expr)
        .order_by(day_expr.desc())
        .all()
    )

    timeline = []
    for day, convos, prompts, responses, first_at, last_at, models in rows:
        convos = int(convos or 0)
        prompts = int(prompts or 0)
        responses = int(responses or 0)
        timeline.append({
            "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
            "conversations": convos,
            "prompts": prompts,
            "responses": responses,
            "messages": prompts + responses,
            "avgDepth": round(prompts / convos, 1) if convos else 0.0,
            "models": int(models or 0),
            "firstAt": first_at.isoformat() if first_at else None,
            "lastAt": last_at.isoformat() if last_at else None,
        })

    return {
        "success": True,
        "user": {"userId": u.id, "name": u.name, "department": u.department, "avatar": user_avatar_url(u)},
        "totals": {
            "days": len(timeline),
            "conversations": sum(t["conversations"] for t in timeline),
            "prompts": sum(t["prompts"] for t in timeline),
            "messages": sum(t["messages"] for t in timeline),
        },
        "timeline": timeline,
    }


@router.get("/chatgpt/conversations")
def chatgpt_conversations(
    userId: int = Query(...),
    date: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """The individual chats — title, time, model and depth — for a person/day."""
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
        start_dt = datetime.combine(day, datetime.min.time())
        end_exclusive = start_dt + timedelta(days=1)
    else:
        start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    rows = (
        db.query(ConversationRecord)
        .filter(
            ConversationRecord.archived_at.is_(None),
            ConversationRecord.provider == CHATGPT_PROVIDER,
            ConversationRecord.owner_user_id == userId,
            ConversationRecord.created_at >= _utc_bound(start_dt),
            ConversationRecord.created_at < _utc_bound(end_exclusive),
        )
        .order_by(ConversationRecord.created_at.asc())
        .limit(limit)
        .all()
    )

    conversations = [{
        "conversationId": c.id,
        "time": c.created_at.isoformat() if c.created_at else None,
        "providerTime": c.provider_created_time.isoformat() if c.provider_created_time else None,
        "title": (c.title or "Untitled chat")[:180],
        "model": c.model_label,
        "prompts": int(c.prompt_count or 0),
        "responses": int(c.response_count or 0),
        "messages": int(c.prompt_count or 0) + int(c.response_count or 0),
        "url": c.conversation_url,
        "pinned": bool(c.is_pinned),
    } for c in rows]

    return {
        "success": True,
        "count": len(conversations),
        "totals": {
            "conversations": len(conversations),
            "prompts": sum(c["prompts"] for c in conversations),
            "messages": sum(c["messages"] for c in conversations),
        },
        "conversations": conversations,
    }


@router.get("/chatgpt/conversation-messages")
def chatgpt_conversation_messages(
    conversationId: int = Query(...),
    limit: int = Query(200, ge=1, le=500),
    maxChars: int = Query(4000, ge=200, le=20000),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """The actual message thread for one conversation: prompts and responses.

    Interleaved by sequence so it reads like the original chat. Long bodies are
    truncated to keep the payload sane; ``truncated`` flags which were cut.
    """
    conv = db.query(ConversationRecord).filter(ConversationRecord.id == conversationId).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    prompts = (
        db.query(ConversationPrompt)
        .filter(ConversationPrompt.conversation_id == conversationId)
        .order_by(ConversationPrompt.sequence_index.asc(), ConversationPrompt.id.asc())
        .limit(limit)
        .all()
    )
    responses = (
        db.query(ConversationResponse)
        .filter(ConversationResponse.conversation_id == conversationId)
        .order_by(ConversationResponse.sequence_index.asc(), ConversationResponse.id.asc())
        .limit(limit)
        .all()
    )

    def clip(txt):
        t = (txt or "").strip()
        return (t[:maxChars], len(t) > maxChars, len(t))

    messages = []
    for p in prompts:
        body, cut, full_len = clip(p.prompt_text)
        messages.append({
            "role": "user",
            "sequence": int(p.sequence_index or 0),
            "text": body,
            "truncated": cut,
            "length": full_len,
            "time": (p.prompt_timestamp or p.created_at).isoformat() if (p.prompt_timestamp or p.created_at) else None,
            "sortKey": (int(p.sequence_index or 0), 0, p.id),
        })
    for r in responses:
        body, cut, full_len = clip(r.response_text)
        messages.append({
            "role": "assistant",
            "sequence": int(r.sequence_index or 0),
            "text": body,
            "truncated": cut,
            "length": full_len,
            "time": r.created_at.isoformat() if r.created_at else None,
            "sortKey": (int(r.sequence_index or 0), 1, r.id),
        })

    messages.sort(key=lambda m: m["sortKey"])
    for m in messages:
        m.pop("sortKey", None)

    return {
        "success": True,
        "conversation": {
            "conversationId": conv.id,
            "title": (conv.title or "Untitled chat")[:180],
            "model": conv.model_label,
            "url": conv.conversation_url,
            "time": conv.created_at.isoformat() if conv.created_at else None,
        },
        "count": len(messages),
        "totals": {
            "prompts": sum(1 for m in messages if m["role"] == "user"),
            "responses": sum(1 for m in messages if m["role"] == "assistant"),
            "emptyResponses": sum(1 for m in messages if m["role"] == "assistant" and not m["text"]),
        },
        "messages": messages,
    }


@router.get("/chatgpt/users")
def chatgpt_users(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    rows = (
        db.query(
            User.id,
            User.name,
            User.avatar,
            User.department,
            func.count(ConversationRecord.id).label("conversations"),
            func.coalesce(func.sum(ConversationRecord.prompt_count), 0).label("prompts"),
            func.coalesce(func.sum(ConversationRecord.response_count), 0).label("responses"),
            func.max(ConversationRecord.created_at).label("last_active"),
            func.min(ConversationRecord.created_at).label("first_active"),
            func.count(func.distinct(func.date(ConversationRecord.created_at + IST_INTERVAL))).label("days"),
        )
        .join(ConversationRecord, ConversationRecord.owner_user_id == User.id)
        .filter(
            ConversationRecord.archived_at.is_(None),
            ConversationRecord.provider == CHATGPT_PROVIDER,
            ConversationRecord.created_at >= _utc_bound(start_dt),
            ConversationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if department and department != "all":
        rows = rows.filter(User.department == department)
    rows = (
        rows.group_by(User.id, User.name, User.avatar, User.department)
        .order_by(func.count(ConversationRecord.id).desc())
        .limit(limit)
        .all()
    )

    users = []
    for rank, (uid, name, avatar, dept, conversations, prompts, responses, last_active, first_active, days) in enumerate(rows, start=1):
        conversations = int(conversations)
        prompts = int(prompts)
        responses = int(responses)
        users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "conversations": conversations,
            "prompts": prompts,
            "responses": responses,
            "messages": prompts + responses,
            "avgDepth": round(prompts / conversations, 1) if conversations else 0.0,
            "activeDays": int(days or 0),
            "firstActive": first_active.isoformat() if first_active else None,
            "lastActive": last_active.isoformat() if last_active else None,
        })

    return {
        "success": True,
        "count": len(users),
        "totals": {
            "users": len(users),
            "conversations": sum(u["conversations"] for u in users),
            "prompts": sum(u["prompts"] for u in users),
            "messages": sum(u["messages"] for u in users),
        },
        "users": users,
    }


# ---------------------------------------------------------------------------
# Cost Intelligence  (credits are the platform's real spend signal)
# ---------------------------------------------------------------------------
@router.get("/cost/summary")
def cost_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)
    rate_expr, currency = _credit_rate_context(db)

    def block(s, e):
        total_credits = _credits(_gen_query(db, s, e, department))
        total_cost = _cost(_gen_query(db, s, e, department), rate_expr)
        success = _success_count(_gen_query(db, s, e, department))
        success_query = _gen_query(db, s, e, department).filter(
            GenerationRecord.capture_status.in_(SUCCESS_STATUSES)
        )
        success_credits = _credits(success_query)
        success_cost = _cost(success_query, rate_expr)
        return {
            "credits": total_credits,
            "cost": total_cost,
            "unpriced_credits": _unpriced_credits(_gen_query(db, s, e, department), rate_expr),
            "success": success,
            "success_credits": success_credits,
            "success_cost": success_cost,
        }

    cur = block(start_dt, end_exclusive)
    prv = block(prev_start, prev_end)

    def wasted_cost(b):
        return max(b["cost"] - (b["success_cost"] or 0.0), 0.0) if b["cost"] is not None else None

    def cost_metric(current, previous, unit):
        # No generation has a rate: "Not set", not a ₹0 that looks real.
        if current is None:
            return {"value": None, "previous": _money(previous), "deltaPct": None, "direction": "flat", "unit": unit,
                    "notSet": True}
        return {**_metric(current, previous), "unit": unit}

    wasted_cur = max(cur["credits"] - cur["success_credits"], 0.0)
    wasted_prv = max(prv["credits"] - prv["success_credits"], 0.0)
    wasted_cost_cur = wasted_cost(cur)
    wasted_cost_prv = wasted_cost(prv)
    cpo_cur = round(cur["credits"] / cur["success"], 2) if cur["success"] else 0.0
    cpo_prv = round(prv["credits"] / prv["success"], 2) if prv["success"] else 0.0
    cost_po_cur = (round(cur["cost"] / cur["success"], 2) if cur["success"] else 0.0) if cur["cost"] is not None else None
    cost_po_prv = (round(prv["cost"] / prv["success"], 2) if prv["success"] else 0.0) if prv["cost"] is not None else None
    wasted_pct = round((wasted_cur / cur["credits"]) * 100.0, 1) if cur["credits"] else 0.0

    return {
        "success": True,
        "currency": currency,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "totalCredits": {**_metric(cur["credits"], prv["credits"]), "unit": "credits"},
            "totalCost": cost_metric(cur["cost"], prv["cost"], currency),
            "costPerOutput": {**_metric(cpo_cur, cpo_prv), "unit": "cr/output"},
            "costPerOutputCurrency": cost_metric(cost_po_cur, cost_po_prv, f"{currency}/output"),
            "wastedCredits": {**_metric(wasted_cur, wasted_prv), "unit": "credits"},
            "wastedCost": cost_metric(wasted_cost_cur, wasted_cost_prv, currency),
            "roi": _metric(None, None, baseline_required=True),
        },
        # Credits on accounts with no rate: not in any cost above.
        "creditsWithoutRate": round(cur["unpriced_credits"], 2),
        "wastedPct": wasted_pct,
        "spend": [
            {"label": "Productive", "credits": round(cur["success_credits"], 2), "cost": _money(cur["success_cost"])},
            {"label": "Wasted", "credits": round(wasted_cur, 2), "cost": _money(wasted_cost_cur)},
        ],
    }


@router.get("/cost/breakdown")
def cost_breakdown(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    rate_expr, currency = _credit_rate_context(db)
    cost_sum = _cost_sum_expr(rate_expr)

    daily_rows = (
        _with_cost_join(_gen_query(db, start_dt, end_exclusive, department))
        .with_entities(
            func.date(GenerationRecord.created_at + IST_INTERVAL),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0),
            cost_sum,
            func.count(GenerationRecord.id),
        )
        .group_by(func.date(GenerationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(GenerationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    daily = [{"date": str(d), "credits": float(cr), "cost": _money(cost), "generations": int(g)}
             for d, cr, cost, g in daily_rows]

    dept_rows = (
        db.query(
            User.department,
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0),
            cost_sum,
            func.count(GenerationRecord.id),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .outerjoin(ITPortalToolUsageEvent, GenerationRecord.source_usage_event_id == ITPortalToolUsageEvent.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            User.department.isnot(None),
        )
        .group_by(User.department)
        .order_by(func.coalesce(func.sum(GenerationRecord.credits_burned), 0).desc())
        .limit(12)
        .all()
    )
    by_department = [
        {"department": d or "Unassigned", "credits": float(cr), "cost": _money(cost), "generations": int(g),
         "creditsPerOutput": round(float(cr) / int(g), 2) if g else 0.0,
         "costPerOutput": (round(float(cost) / int(g), 2) if g else 0.0) if cost is not None else None}
        for d, cr, cost, g in dept_rows
    ]

    provider_rows = (
        _with_cost_join(_gen_query(db, start_dt, end_exclusive, department))
        .with_entities(
            GenerationRecord.provider,
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0),
            cost_sum,
            func.count(GenerationRecord.id),
        )
        .group_by(GenerationRecord.provider)
        .order_by(func.coalesce(func.sum(GenerationRecord.credits_burned), 0).desc())
        .all()
    )
    # generations (a plain count, always present) is additive alongside
    # credits/cost - not every integrated provider has a credits model yet
    # (Suno's SunoGeneration.credits_used is permanently null - see that
    # provider's normalization.py docstring; ElevenLabs/Flow/Envato are the
    # same today). Those rows still land here at credits=0/cost=0 - correct,
    # not a bug - but a credits-only view (like the "Credit share by tool"
    # pie chart this feeds) has no way to represent a real, non-zero amount
    # of activity for them: a 0-credit slice of a cost pie chart is
    # indistinguishable from "nothing happened". generations lets the
    # frontend show that activity by count instead, for exactly the
    # providers a cost-only chart would otherwise make invisible.
    by_provider = [
        {"provider": p or "unknown", "credits": float(cr), "cost": _money(cost), "generations": int(g)}
        for p, cr, cost, g in provider_rows
    ]

    user_rows = (
        db.query(
            User.id, User.name, User.avatar, User.department,
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            cost_sum.label("cost"),
            func.count(GenerationRecord.id).label("generations"),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .outerjoin(ITPortalToolUsageEvent, GenerationRecord.source_usage_event_id == ITPortalToolUsageEvent.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if department and department != "all":
        user_rows = user_rows.filter(User.department == department)
    user_rows = (
        user_rows.group_by(User.id, User.name, User.avatar, User.department)
        .order_by(func.coalesce(func.sum(GenerationRecord.credits_burned), 0).desc())
        .limit(limit)
        .all()
    )
    top_users = []
    for rank, (uid, name, avatar, dept, credits, cost, generations) in enumerate(user_rows, start=1):
        generations = int(generations)
        top_users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "credits": float(credits),
            "cost": _money(cost),
            "generations": generations,
            "creditsPerOutput": round(float(credits) / generations, 2) if generations else 0.0,
            "costPerOutput": (round(float(cost) / generations, 2) if generations else 0.0) if cost is not None else None,
        })

    return {
        "success": True,
        "currency": currency,
        "daily": daily,
        "byDepartment": by_department,
        "byProvider": by_provider,
        "topUsers": top_users,
    }


# ---------------------------------------------------------------------------
# User Intelligence  (real presence data from user_activities)
# ---------------------------------------------------------------------------
def _active_users_between(db: Session, d_start, d_end_inclusive, department: Optional[str]) -> int:
    q = (
        db.query(func.count(func.distinct(UserActivity.user_id)))
        .join(User, UserActivity.user_id == User.id)
        .filter(
            User.is_deleted.is_(False),
            UserActivity.date >= d_start,
            UserActivity.date <= d_end_inclusive,
            _ACTIVE_ROW,
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    return int(q.scalar() or 0)


@router.get("/users/summary")
def users_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)
    d_start = start_dt.date()
    d_end = (end_exclusive - timedelta(days=1)).date()
    p_start = prev_start.date()
    p_end = (prev_end - timedelta(days=1)).date()

    active_cur = _active_users_between(db, d_start, d_end, department)
    active_prv = _active_users_between(db, p_start, p_end, department)

    dau = _active_users_between(db, d_end, d_end, department)
    wau = _active_users_between(db, d_end - timedelta(days=6), d_end, department)
    mau = _active_users_between(db, d_end - timedelta(days=29), d_end, department)

    def avg_session_minutes(a, b):
        q = (
            db.query(func.avg(UserActivity.total_session_duration))
            .join(User, UserActivity.user_id == User.id)
            .filter(User.is_deleted.is_(False), UserActivity.date >= a, UserActivity.date <= b, _ACTIVE_ROW)
        )
        if department and department != "all":
            q = q.filter(User.department == department)
        val = q.scalar() or 0
        return round(float(val) / 60.0, 1)

    avg_cur = avg_session_minutes(d_start, d_end)
    avg_prv = avg_session_minutes(p_start, p_end)

    daily_rows = (
        db.query(UserActivity.date, func.count(func.distinct(UserActivity.user_id)))
        .join(User, UserActivity.user_id == User.id)
        .filter(User.is_deleted.is_(False), UserActivity.date >= d_start, UserActivity.date <= d_end, _ACTIVE_ROW)
    )
    if department and department != "all":
        daily_rows = daily_rows.filter(User.department == department)
    daily_rows = daily_rows.group_by(UserActivity.date).order_by(UserActivity.date.asc()).all()
    series = [{"date": str(d), "value": int(c)} for d, c in daily_rows]

    stickiness = round((dau / mau) * 100.0, 1) if mau else 0.0

    return {
        "success": True,
        "period": {"start": str(d_start), "end": str(d_end), "days": days},
        "kpis": {
            "activeUsers": {**_metric(active_cur, active_prv), "series": series},
            "avgSessionMinutes": {**_metric(avg_cur, avg_prv), "unit": "min"},
        },
        "dau": dau,
        "wau": wau,
        "mau": mau,
        "stickiness": stickiness,
    }


@router.get("/users/activity-trends")
def users_activity_trends(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    d_start = start_dt.date()
    d_end = (end_exclusive - timedelta(days=1)).date()

    base = (
        db.query(UserActivity)
        .join(User, UserActivity.user_id == User.id)
        .filter(User.is_deleted.is_(False), UserActivity.date >= d_start, UserActivity.date <= d_end, _ACTIVE_ROW)
    )
    if department and department != "all":
        base = base.filter(User.department == department)

    daily_rows = (
        base.with_entities(
            UserActivity.date,
            func.count(func.distinct(UserActivity.user_id)),
            func.avg(UserActivity.total_session_duration),
        )
        .group_by(UserActivity.date)
        .order_by(UserActivity.date.asc())
        .all()
    )
    daily = [
        {"date": str(d), "activeUsers": int(c), "avgSessionMin": round(float(s or 0) / 60.0, 1)}
        for d, c, s in daily_rows
    ]

    dept_rows = (
        db.query(User.department, func.count(func.distinct(UserActivity.user_id)))
        .join(UserActivity, UserActivity.user_id == User.id)
        .filter(
            User.is_deleted.is_(False),
            User.department.isnot(None),
            UserActivity.date >= d_start,
            UserActivity.date <= d_end,
            _ACTIVE_ROW,
        )
        .group_by(User.department)
        .order_by(func.count(func.distinct(UserActivity.user_id)).desc())
        .limit(12)
        .all()
    )
    by_department = [{"department": d or "Unassigned", "activeUsers": int(c)} for d, c in dept_rows]

    status_rows = (
        db.query(UserActivity.status, func.count(UserActivity.id))
        .filter(UserActivity.date == d_end)
        .group_by(UserActivity.status)
        .all()
    )
    status_mix = [
        {"status": (s.value if hasattr(s, "value") else str(s)) if s else "offline", "count": int(c)}
        for s, c in status_rows
    ]

    return {"success": True, "daily": daily, "byDepartment": by_department, "statusMix": status_mix}


@router.get("/users/retention")
def users_retention(
    weeks: int = Query(8, ge=2, le=16),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    today = _local_today()
    lookback_start = today - timedelta(weeks=weeks)

    user_q = db.query(User.id, User.created_at).filter(
        User.is_deleted.is_(False),
        User.created_at.isnot(None),
        User.created_at >= _utc_bound(datetime(lookback_start.year, lookback_start.month, lookback_start.day)),
    )
    if department and department != "all":
        user_q = user_q.filter(User.department == department)
    users = user_q.limit(5000).all()

    if not users:
        return {"success": True, "cohorts": [], "windows": {"d1": None, "d7": None, "d30": None}, "churnRisk": 0, "maxWeeks": weeks}

    user_ids = [u[0] for u in users]
    signup_by_user = {u[0]: u[1].date() for u in users if u[1]}

    act_rows = (
        db.query(UserActivity.user_id, UserActivity.date)
        .filter(UserActivity.user_id.in_(user_ids), UserActivity.date >= lookback_start, _ACTIVE_ROW)
        .all()
    )
    active_by_user = defaultdict(set)
    for uid, d in act_rows:
        active_by_user[uid].add(d)

    # Weekly cohorts anchored on Monday of signup week.
    cohorts_map = defaultdict(list)
    for uid, signup in signup_by_user.items():
        week_start = signup - timedelta(days=signup.weekday())
        cohorts_map[week_start].append(uid)

    cohorts = []
    for week_start in sorted(cohorts_map.keys()):
        members = cohorts_map[week_start]
        size = len(members)
        week_cells = []
        for w in range(weeks):
            win_start = week_start + timedelta(days=7 * w)
            win_end = win_start + timedelta(days=6)
            if win_start > today:
                week_cells.append({"w": w, "retentionPct": None})
                continue
            retained = sum(
                1 for uid in members
                if any(win_start <= ad <= win_end for ad in active_by_user.get(uid, ()))
            )
            week_cells.append({"w": w, "retentionPct": round((retained / size) * 100.0, 1) if size else 0.0})
        cohorts.append({"cohort": str(week_start), "size": size, "weeks": week_cells})

    # D1 / D7 / D30 windows (active within N days of signup, excluding signup day).
    def window_retention(n):
        eligible = 0
        retained = 0
        for uid, signup in signup_by_user.items():
            if signup + timedelta(days=n) > today:
                continue
            eligible += 1
            days_active = active_by_user.get(uid, ())
            if any(signup + timedelta(days=1) <= ad <= signup + timedelta(days=n) for ad in days_active):
                retained += 1
        return round((retained / eligible) * 100.0, 1) if eligible else None

    windows = {"d1": window_retention(1), "d7": window_retention(7), "d30": window_retention(30)}

    # Churn risk: users whose most recent activity is 15–90 days ago (went quiet).
    last_rows = (
        db.query(UserActivity.user_id, func.max(UserActivity.date))
        .join(User, UserActivity.user_id == User.id)
        .filter(User.is_deleted.is_(False), _ACTIVE_ROW)
    )
    if department and department != "all":
        last_rows = last_rows.filter(User.department == department)
    last_rows = last_rows.group_by(UserActivity.user_id).all()
    churn_risk = sum(1 for _uid, last_d in last_rows if last_d and (today - timedelta(days=90)) <= last_d <= (today - timedelta(days=15)))

    return {"success": True, "cohorts": cohorts, "windows": windows, "churnRisk": churn_risk, "maxWeeks": weeks}


# ---- AI Maturity Score components (all inputs real; formula documented in mapping doc) ----
def _diversity_score(tool_count: int) -> float:
    if tool_count <= 0:
        return 0.0
    return {1: 25.0, 2: 55.0, 3: 80.0}.get(tool_count, 100.0)


def _maturity_level(score: float) -> str:
    if score >= 75:
        return "AI Champion"
    if score >= 50:
        return "Practitioner"
    if score >= 25:
        return "Explorer"
    return "Beginner"


@router.get("/users/power-users")
def users_power_users(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, days = _resolve_period(start, end)
    d_start = start_dt.date()
    d_end = (end_exclusive - timedelta(days=1)).date()
    period_days = max(days, 1)
    total_weeks = max((period_days + 6) // 7, 1)

    # Candidate pool: users with generation activity in the window.
    gen_rows = (
        db.query(
            User.id, User.name, User.avatar, User.department,
            func.count(GenerationRecord.id).label("gens"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            func.count(func.distinct(GenerationRecord.provider)).label("providers"),
        )
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(
            User.is_deleted.is_(False),
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
        )
    )
    if department and department != "all":
        gen_rows = gen_rows.filter(User.department == department)
    gen_rows = (
        gen_rows.group_by(User.id, User.name, User.avatar, User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(200)
        .all()
    )
    if not gen_rows:
        return {"success": True, "users": [], "distribution": [], "concentration": {"top10SharePct": 0.0}, "totalGenerations": 0}

    candidate_ids = [r[0] for r in gen_rows]

    # Success counts per candidate.
    success_rows = (
        db.query(GenerationRecord.owner_user_id, func.count(GenerationRecord.id))
        .filter(
            GenerationRecord.owner_user_id.in_(candidate_ids),
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            GenerationRecord.capture_status.in_(SUCCESS_STATUSES),
        )
        .group_by(GenerationRecord.owner_user_id)
        .all()
    )
    success_map = {uid: int(c) for uid, c in success_rows}

    # Active days per candidate (and weeks with activity).
    act_rows = (
        db.query(UserActivity.user_id, UserActivity.date)
        .filter(UserActivity.user_id.in_(candidate_ids), UserActivity.date >= d_start, UserActivity.date <= d_end, _ACTIVE_ROW)
        .all()
    )
    active_days = defaultdict(set)
    active_weeks = defaultdict(set)
    for uid, d in act_rows:
        active_days[uid].add(d)
        active_weeks[uid].add(d.isocalendar()[1])

    # ChatGPT usage per candidate (tool diversity input).
    cg_rows = (
        db.query(ConversationRecord.owner_user_id, func.count(ConversationRecord.id))
        .filter(
            ConversationRecord.owner_user_id.in_(candidate_ids),
            ConversationRecord.archived_at.is_(None),
            ConversationRecord.provider == CHATGPT_PROVIDER,
            ConversationRecord.created_at >= _utc_bound(start_dt),
            ConversationRecord.created_at < _utc_bound(end_exclusive),
        )
        .group_by(ConversationRecord.owner_user_id)
        .all()
    )
    cg_map = {uid: int(c) for uid, c in cg_rows}

    total_generations = sum(int(r[4]) for r in gen_rows)

    users = []
    for uid, name, avatar, dept, gens, credits, providers in gen_rows:
        gens = int(gens)
        providers = int(providers)
        success = success_map.get(uid, 0)
        adays = len(active_days.get(uid, ()))
        aweeks = len(active_weeks.get(uid, ()))
        tool_count = providers + (1 if cg_map.get(uid, 0) > 0 else 0)

        freq = min(100.0, (adays / period_days) * 100.0)
        volume = min(100.0, (gens ** 0.6) * 8.0)
        diversity = _diversity_score(tool_count)
        success_rate = (success / gens) * 100.0 if gens else 0.0
        consistency = min(100.0, (aweeks / total_weeks) * 100.0)

        score = round(0.25 * freq + 0.20 * volume + 0.15 * diversity + 0.20 * success_rate + 0.20 * consistency, 1)

        users.append({
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "generations": gens,
            "credits": float(credits),
            "activeDays": adays,
            "toolCount": tool_count,
            "successRate": round(success_rate, 1),
            "maturityScore": score,
            "level": _maturity_level(score),
            "components": {
                "frequency": round(freq, 1),
                "volume": round(volume, 1),
                "diversity": round(diversity, 1),
                "success": round(success_rate, 1),
                "consistency": round(consistency, 1),
            },
        })

    users.sort(key=lambda u: u["maturityScore"], reverse=True)
    for rank, u in enumerate(users, start=1):
        u["rank"] = rank

    # Level distribution (across the candidate pool).
    dist_order = ["Beginner", "Explorer", "Practitioner", "AI Champion"]
    dist_counts = defaultdict(int)
    for u in users:
        dist_counts[u["level"]] += 1
    distribution = [{"level": lvl, "count": dist_counts.get(lvl, 0)} for lvl in dist_order]

    # Output concentration: share of generations from the top 10 producers.
    top10 = sorted((u["generations"] for u in users), reverse=True)[:10]
    top10_share = round((sum(top10) / total_generations) * 100.0, 1) if total_generations else 0.0

    return {
        "success": True,
        "users": users[:limit],
        "distribution": distribution,
        "concentration": {"top10SharePct": top10_share},
        "totalGenerations": total_generations,
    }


# ---------------------------------------------------------------------------
# Prompt Intelligence
#   Primary signal: generation_records.prompt_text + capture_status (real
#   prompt -> output success). ChatGPT prompts add volume only (no success).
# ---------------------------------------------------------------------------
PROMPT_MIN_USES = 3
GOLDEN_MIN_SUCCESS = 80.0
GOLDEN_FETCH_CAP = 30000
_SUCCESS_CASE = case((GenerationRecord.capture_status.in_(SUCCESS_STATUSES), 1), else_=0)


def _norm_prompt(text: Optional[str]) -> str:
    if not text:
        return ""
    return " ".join(str(text).lower().split())[:400]


@router.get("/users/active")
def users_active(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Who was actually active in the window — the drill-down behind the Active Users KPI."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    q = (
        db.query(
            User.id, User.name, User.avatar, User.department, User.email,
            func.count(func.distinct(UserActivity.date)).label("active_days"),
            func.coalesce(func.sum(UserActivity.total_session_duration), 0).label("session_secs"),
            func.coalesce(func.sum(UserActivity.active_time), 0).label("active_secs"),
            func.max(UserActivity.last_seen).label("last_seen"),
        )
        .join(UserActivity, UserActivity.user_id == User.id)
        .filter(
            User.is_deleted.is_(False),
            UserActivity.date >= start_dt.date(),
            UserActivity.date < end_exclusive.date(),
            _ACTIVE_ROW,
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    rows = (
        q.group_by(User.id, User.name, User.avatar, User.department, User.email)
        .order_by(func.count(func.distinct(UserActivity.date)).desc())
        .limit(limit)
        .all()
    )
    users = []
    for rank, (uid, name, avatar, dept, email, days, secs, active_secs, last_seen) in enumerate(rows, start=1):
        users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "email": email,
            "activeDays": int(days or 0),
            "sessionMinutes": round(float(secs or 0) / 60.0, 1),
            "activeMinutes": round(float(active_secs or 0) / 60.0, 1),
            "lastSeen": last_seen.isoformat() if last_seen else None,
        })
    return {"success": True, "count": len(users), "users": users}


@router.get("/users/contributors")
def users_contributors(
    metric: str = Query("generations"),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    provider: Optional[str] = Query(None),
    hour: Optional[int] = Query(None, ge=0, le=23),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Who produced a given output KPI — the drill behind Generations / Videos / Images / Cost.

    Every row carries all four measures so the same payload backs any of the
    cards; `metric` only decides the sort order. `provider` scopes it to one
    tool (e.g. 'kling'), and `hour` (0-23, IST) scopes it to one hour-of-day so
    the peak-usage bars can drill to the people behind them.
    """
    metric = (metric or "generations").strip().lower()
    if metric not in {"generations", "videos", "images", "credits", "cost"}:
        raise HTTPException(status_code=400, detail=f"Unsupported metric '{metric}'")

    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    rate_expr, currency = _credit_rate_context(db)

    video_case = case(
        (and_(GenerationRecord.duration_label.isnot(None), GenerationRecord.duration_label != ""), 1),
        else_=0,
    )
    q = _with_cost_join(
        db.query(GenerationRecord)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            GenerationRecord.owner_user_id.isnot(None),
        )
        .join(User, GenerationRecord.owner_user_id == User.id)
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    if provider and provider != "all":
        q = q.filter(GenerationRecord.provider == provider)
    if hour is not None:
        # Match the IST bucketing used by the peak-usage chart.
        q = q.filter(
            func.extract("hour", GenerationRecord.created_at + text("interval '330 minutes'")) == hour
        )

    gen_count = func.count(GenerationRecord.id)
    video_count = func.coalesce(func.sum(video_case), 0)
    credit_sum = func.coalesce(func.sum(GenerationRecord.credits_burned), 0)
    cost_sum = _cost_sum_expr(rate_expr)
    first_at = func.min(GenerationRecord.created_at)
    last_at = func.max(GenerationRecord.created_at)
    active_days = func.count(func.distinct(func.date(GenerationRecord.created_at + IST_INTERVAL)))

    order_by = {
        "generations": gen_count,
        "videos": video_count,
        "images": gen_count - video_count,
        "credits": credit_sum,
        "cost": cost_sum,
    }[metric]

    rows = (
        q.with_entities(
            User.id, User.name, User.avatar, User.department,
            gen_count.label("gens"), video_count.label("videos"),
            credit_sum.label("credits"), cost_sum.label("cost"),
            active_days.label("days"), first_at.label("first_at"), last_at.label("last_at"),
        )
        .group_by(User.id, User.name, User.avatar, User.department)
        .order_by(order_by.desc().nullslast())
        .limit(limit)
        .all()
    )

    users = []
    total_gens = 0
    for rank, (uid, name, avatar, dept, gens, videos, credits, cost, days, first_at_v, last_at_v) in enumerate(rows, start=1):
        gens = int(gens or 0)
        videos = int(videos or 0)
        total_gens += gens
        users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "generations": gens,
            "videos": videos,
            "images": gens - videos,
            "credits": round(float(credits or 0), 2),
            "cost": _money(cost),
            "activeDays": int(days or 0),
            "firstAt": first_at_v.isoformat() if first_at_v else None,
            "lastAt": last_at_v.isoformat() if last_at_v else None,
        })
    for u in users:
        u["sharePct"] = round(u["generations"] / total_gens * 100, 1) if total_gens else 0.0

    return {
        "success": True,
        "metric": metric,
        "provider": provider or "all",
        "hour": hour,
        "timezone": LOCAL_TZ_LABEL,
        "currency": currency,
        "count": len(users),
        "totals": {
            "generations": total_gens,
            "credits": round(sum(u["credits"] for u in users), 2),
            "cost": _known_sum(u["cost"] for u in users),
        },
        "users": users,
    }


@router.get("/users/generation-timeline")
def user_generation_timeline(
    userId: int = Query(...),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    provider: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """A single user's timeline of the days they actually generated on.

    This is the output-side counterpart to /users/timeline: instead of logins it
    reports, per day, what the person produced and what it cost — the level-3
    drill when you enter from Generations / Videos / Images / Cost.
    """
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    u = db.query(User).filter(User.id == userId).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    rate_expr, currency = _credit_rate_context(db)
    # created_at is stored in UTC; the team works in IST. Bucket the day and the
    # first/last "window" times in IST (+05:30) so production (UTC server) shows
    # the same local days and window as everyone expects, instead of UTC.
    ist_created_at = GenerationRecord.created_at + IST_INTERVAL
    day_expr = func.date(ist_created_at)
    video_case = case(
        (and_(GenerationRecord.duration_label.isnot(None), GenerationRecord.duration_label != ""), 1),
        else_=0,
    )

    base_q = db.query(GenerationRecord).filter(
        GenerationRecord.archived_at.is_(None),
        GenerationRecord.owner_user_id == userId,
        GenerationRecord.created_at >= _utc_bound(start_dt),
        GenerationRecord.created_at < _utc_bound(end_exclusive),
    )
    if provider and provider != "all":
        base_q = base_q.filter(GenerationRecord.provider == provider)

    rows = (
        _with_cost_join(base_q)
        .with_entities(
            day_expr.label("day"),
            func.count(GenerationRecord.id).label("gens"),
            func.coalesce(func.sum(video_case), 0).label("videos"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            _cost_sum_expr(rate_expr).label("cost"),
            func.min(ist_created_at).label("first_at"),
            func.max(ist_created_at).label("last_at"),
            func.count(func.distinct(GenerationRecord.model_label)).label("models"),
        )
        .group_by(day_expr)
        .order_by(day_expr.desc())
        .all()
    )

    timeline = []
    for day, gens, videos, credits, cost, first_at, last_at, models in rows:
        gens = int(gens or 0)
        videos = int(videos or 0)
        credits = float(credits or 0)
        timeline.append({
            "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
            "generations": gens,
            "videos": videos,
            "images": gens - videos,
            "credits": round(credits, 2),
            "cost": _money(cost),
            "avgCredits": round(credits / gens, 2) if gens else 0.0,
            "models": int(models or 0),
            "firstAt": first_at.isoformat() if first_at else None,
            "lastAt": last_at.isoformat() if last_at else None,
        })

    return {
        "success": True,
        "currency": currency,
        "provider": provider or "all",
        "user": {
            "userId": u.id, "name": u.name, "email": u.email,
            "department": u.department, "avatar": user_avatar_url(u),
        },
        "totals": {
            "days": len(timeline),
            "generations": sum(t["generations"] for t in timeline),
            "videos": sum(t["videos"] for t in timeline),
            "images": sum(t["images"] for t in timeline),
            "credits": round(sum(t["credits"] for t in timeline), 2),
            "cost": _known_sum(t["cost"] for t in timeline),
        },
        "timeline": timeline,
    }


@router.get("/users/timeline")
def user_timeline(
    userId: int = Query(...),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """A single user's login/session timeline — when they logged in and for how long."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    u = db.query(User).filter(User.id == userId).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    rows = (
        db.query(UserActivity)
        .filter(
            UserActivity.user_id == userId,
            UserActivity.date >= start_dt.date(),
            UserActivity.date < end_exclusive.date(),
        )
        .order_by(UserActivity.date.desc())
        .all()
    )
    timeline = [{
        "date": r.date.isoformat() if r.date else None,
        "loginTime": r.login_time.isoformat() if r.login_time else None,
        "logoutTime": r.logout_time.isoformat() if r.logout_time else None,
        "sessionMinutes": round((r.total_session_duration or 0) / 60.0, 1),
        "activeMinutes": round((r.active_time or 0) / 60.0, 1),
        "idleMinutes": round((r.idle_time or 0) / 60.0, 1),
        "status": (r.status.value if hasattr(r.status, "value") else r.status) if r.status else None,
        "heartbeats": int(r.heartbeat_count or 0),
        "lastSeen": r.last_seen.isoformat() if r.last_seen else None,
    } for r in rows]

    return {
        "success": True,
        "user": {
            "userId": u.id, "name": u.name, "email": u.email,
            "department": u.department, "avatar": user_avatar_url(u),
        },
        "totals": {
            "days": len(timeline),
            "sessionMinutes": round(sum(t["sessionMinutes"] for t in timeline), 1),
            "activeMinutes": round(sum(t["activeMinutes"] for t in timeline), 1),
        },
        "timeline": timeline,
    }


@router.get("/users/day")
def user_day(
    userId: int = Query(...),
    date: str = Query(...),
    provider: Optional[str] = Query(None),
    # 0 means "Unassigned" (linked_client_id IS NULL) - never a real client id,
    # since GenerationClient ids are DB-autoincrement and start at 1. Omitted
    # entirely means "no client filter yet" (the initial call right after
    # opening a date, used only to populate the `clients` breakdown below -
    # the frontend doesn't render the Tools/Generations levels until the
    # person has actually picked one).
    client_id: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """One person, one day: their session, task activity, tool usage and generations."""
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    u = db.query(User).filter(User.id == userId).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")

    day_start = datetime.combine(day, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    enum_val = lambda v: (v.value if hasattr(v, "value") else v) if v is not None else None

    # 1) Session / presence for the day
    act = db.query(UserActivity).filter(UserActivity.user_id == userId, UserActivity.date == day).first()
    activity = None
    if act:
        activity = {
            "loginTime": act.login_time.isoformat() if act.login_time else None,
            "logoutTime": act.logout_time.isoformat() if act.logout_time else None,
            "sessionMinutes": round((act.total_session_duration or 0) / 60.0, 1),
            "activeMinutes": round((act.active_time or 0) / 60.0, 1),
            "idleMinutes": round((act.idle_time or 0) / 60.0, 1),
            "status": enum_val(act.status),
            "heartbeats": int(act.heartbeat_count or 0),
        }

    # 2) Tasks this person created that day
    tasks_created = [{
        "taskNumber": t.task_number,
        "title": t.title,
        "projectName": t.project_name,
        "taskType": t.task_type,
        "status": enum_val(t.status),
        "priority": enum_val(t.priority),
        "createdAt": t.created_at.isoformat() if t.created_at else None,
    } for t in (
        db.query(Task)
        .filter(Task.creator_id == userId, Task.created_at >= _utc_bound(day_start), Task.created_at < _utc_bound(day_end),
                Task.is_deleted.is_(False))
        .order_by(Task.created_at.asc()).limit(100).all()
    )]

    # 3) What they did to tasks that day (status history is the real action log)
    task_actions = [{
        "time": h.timestamp.isoformat() if h.timestamp else None,
        "action": h.action,
        "statusFrom": h.status_from,
        "statusTo": h.status_to,
        "taskNumber": t.task_number,
        "title": t.title,
        "projectName": t.project_name,
        "taskType": t.task_type,
        "priority": enum_val(t.priority),
    } for h, t in (
        db.query(TaskStatusHistory, Task)
        .join(Task, TaskStatusHistory.task_id == Task.id)
        .filter(TaskStatusHistory.user_id == userId,
                TaskStatusHistory.timestamp >= _utc_bound(day_start), TaskStatusHistory.timestamp < _utc_bound(day_end))
        .order_by(TaskStatusHistory.timestamp.asc()).limit(100).all()
    )]

    # 4) Tool usage that day (credits bounded so garbage rows don't skew the day) - round 11:
    # the shared credit rule (it only differs from a plain 0..3000 clamp on Kling's own sources).
    sane = _kling_safe_credits(ITPortalToolUsageEvent)
    tool_usage = [{
        "tool": name or "Unknown",
        "events": int(cnt),
        "credits": round(float(cr or 0), 1),
    } for name, cnt, cr in (
        db.query(ITPortalTool.name, func.count(ITPortalToolUsageEvent.id), func.coalesce(func.sum(sane), 0))
        .join(ITPortalToolUsageEvent, ITPortalToolUsageEvent.tool_id == ITPortalTool.id)
        .filter(ITPortalToolUsageEvent.user_id == userId,
                ITPortalToolUsageEvent.created_at >= _utc_bound(day_start), ITPortalToolUsageEvent.created_at < _utc_bound(day_end))
        .group_by(ITPortalTool.name)
        .order_by(func.count(ITPortalToolUsageEvent.id).desc()).all()
    )]

    # 5) Generations that day. Sourced from GenerationRecord — the same table the
    #    executive KPIs and the generation timeline count, so levels 3 and 4
    #    reconcile. (Usage events above stay event-level: they can outnumber or
    #    undercount records, so they drive tool activity, not output totals.)
    gen_day_q = db.query(GenerationRecord).filter(
        GenerationRecord.archived_at.is_(None),
        GenerationRecord.owner_user_id == userId,
        GenerationRecord.created_at >= _utc_bound(day_start),
        GenerationRecord.created_at < _utc_bound(day_end),
    )
    if provider and provider != "all":
        gen_day_q = gen_day_q.filter(GenerationRecord.provider == provider)

    rate_expr, currency = _credit_rate_context(db)

    # Client Mapping breakdown (level 3, "Client") - always computed over the
    # FULL day (never itself filtered by client_id, since this is the list a
    # person picks a client FROM). Rows with no linked client collapse into
    # "Unassigned" (clientId 0), same convention client_id above uses.
    client_rows = (
        _with_cost_join(gen_day_q)
        .with_entities(
            GenerationRecord.linked_client_id,
            func.coalesce(GenerationRecord.linked_client_name, _UNASSIGNED).label("client_name"),
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            _cost_sum_expr(rate_expr).label("cost"),
        )
        .group_by(GenerationRecord.linked_client_id, func.coalesce(GenerationRecord.linked_client_name, _UNASSIGNED))
        .order_by(func.count(GenerationRecord.id).desc())
        .all()
    )
    clients_breakdown = [{
        "clientId": cid or 0,
        "clientName": cname,
        "generations": int(gens or 0),
        "credits": round(float(credits or 0), 1),
        "cost": _money(cost),
    } for cid, cname, gens, credits, cost in client_rows]

    # Everything below (Tools breakdown + Generations list + totals) is scoped
    # to the selected client once one is picked - levels 4 and 5 of the drill.
    scoped_gen_q = gen_day_q
    if client_id is not None:
        scoped_gen_q = (
            scoped_gen_q.filter(GenerationRecord.linked_client_id.is_(None))
            if client_id == 0
            else scoped_gen_q.filter(GenerationRecord.linked_client_id == client_id)
        )

    # Tools breakdown (level 4, "Tools") - which AI tool (provider) produced
    # this client's generations that day, by generation/credit/cost - distinct
    # from `toolUsage` above (raw portal login/usage events across every
    # tool, not just AI generators; kept as-is for the Report Builder export,
    # see reportTemplate.js's dayToolRows).
    tool_breakdown_rows = (
        _with_cost_join(scoped_gen_q)
        .with_entities(
            GenerationRecord.provider,
            func.count(GenerationRecord.id).label("generations"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            _cost_sum_expr(rate_expr).label("cost"),
        )
        .group_by(GenerationRecord.provider)
        .order_by(func.count(GenerationRecord.id).desc())
        .all()
    )
    tool_breakdown = [{
        "tool": prov or "unknown",
        "generations": int(gens or 0),
        "credits": round(float(credits or 0), 1),
        "cost": _money(cost),
    } for prov, gens, credits, cost in tool_breakdown_rows]

    gen_total, gen_credits = (
        scoped_gen_q.with_entities(
            func.count(GenerationRecord.id),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0),
        ).first() or (0, 0)
    )
    gen_cost = _cost(scoped_gen_q, rate_expr)
    GEN_ROW_LIMIT = 200
    generations = [{
        "time": _ist_iso(g.created_at),
        "model": g.model_label,
        "duration": g.duration_label,
        "resolution": g.resolution_label,
        "credits": round(float(g.credits_burned or 0), 1) if (g.credits_burned or 0) <= MAX_SANE_KLING_CREDITS else None,
        "prompt": (g.prompt_text or "")[:220],
        "assetUrl": g.canonical_asset_url or None,
        "generationId": g.provider_generation_id or g.provider_task_id or None,
    } for g in (
        scoped_gen_q.order_by(GenerationRecord.created_at.asc()).limit(GEN_ROW_LIMIT).all()
    )]

    return {
        "success": True,
        "date": day.isoformat(),
        "currency": currency,
        "user": {"userId": u.id, "name": u.name, "email": u.email, "department": u.department, "avatar": user_avatar_url(u)},
        "activity": activity,
        "tasksCreated": tasks_created,
        "taskActions": task_actions,
        "toolUsage": tool_usage,
        "clients": clients_breakdown,
        "toolBreakdown": tool_breakdown,
        "generations": generations,
        # Rows are capped for payload size; the counts below are the true totals.
        "generationsTruncated": int(gen_total or 0) > len(generations),
        "totals": {
            "tasksCreated": len(tasks_created),
            "taskActions": len(task_actions),
            "generations": int(gen_total or 0),
            "credits": round(float(gen_credits or 0), 1),
            "cost": _money(gen_cost),
            "toolEvents": sum(t["events"] for t in tool_usage),
        },
    }


def _report_tool_provider(tool: Optional[str]) -> Optional[str]:
    """The reports page's global Tool filter ('all', or a GenerationRecord
    provider such as 'kling'/'freepik') as a provider to filter on, or None."""
    value = (tool or "").strip().lower()
    return None if value in ("", "all") else value


def _capture_tool_account_user_triples(db: Session) -> set:
    """Distinct (tool_id, credential_id, user_id) across every provider's own
    capture log (envato_capture_events, freepik_capture_events, ...).

    Most tools record who used which account only there, not in
    it_portal_tool_usage_events - confirmed for Envato (2026-10-01): 88 capture
    events naming its account and user, zero usage events - so the reports'
    Account/User lists came out empty for them. Discovered from the schema so
    a newly added provider is covered without touching this code; table names
    come from information_schema, never from the request."""
    tables = [
        name for (name,) in db.execute(text(
            """
            SELECT c.table_name
            FROM information_schema.columns c
            JOIN information_schema.tables t
              ON t.table_name = c.table_name AND t.table_schema = c.table_schema
            WHERE c.table_schema = current_schema()
              AND t.table_type = 'BASE TABLE'
              AND c.table_name LIKE '%\\_capture\\_events'
              AND c.column_name IN ('tool_id', 'credential_id', 'user_id')
            GROUP BY c.table_name
            HAVING COUNT(DISTINCT c.column_name) = 3
            """
        )).fetchall()
    ]
    triples = set()
    for name in tables:
        if not name.replace("_", "").isalnum():
            continue
        try:
            rows = db.execute(text(f'SELECT DISTINCT tool_id, credential_id, user_id FROM "{name}"')).fetchall()
        except Exception:
            db.rollback()
            continue
        triples.update((tool_id, cid, uid) for tool_id, cid, uid in rows)
    return triples


def _report_account_id(account: Optional[str]) -> Optional[int]:
    """The reports' Account filter (a tool credential id, or 'all')."""
    try:
        value = int(f"{account or ''}".strip())
    except ValueError:
        return None
    return value if value > 0 else None


def _scope_generations(q, user: Optional[int], account: Optional[str]):
    """Apply the reports' User (owner) and Account (credential) filters to a
    GenerationRecord query. A generation knows its account through the usage
    event it was captured from."""
    if user:
        q = q.filter(GenerationRecord.owner_user_id == user)
    account_id = _report_account_id(account)
    if account_id:
        q = q.filter(
            GenerationRecord.source_usage_event_id.in_(
                select(ITPortalToolUsageEvent.id).where(ITPortalToolUsageEvent.credential_id == account_id)
            )
        )
    return q


def _scope_chats(q, provider: str, user: Optional[int], account: Optional[str]):
    """Same as _scope_generations for ConversationRecord queries: a chat knows
    its account through the capture events it was uploaded with."""
    if user:
        q = q.filter(ConversationRecord.owner_user_id == user)
    account_id = _report_account_id(account)
    if account_id:
        q = q.filter(
            ConversationRecord.provider_conversation_id.in_(
                select(ConversationCaptureEvent.provider_conversation_id).where(
                    ConversationCaptureEvent.provider == provider,
                    ConversationCaptureEvent.credential_id == account_id,
                )
            )
        )
    return q


# Chat tools keep their prompts in the conversation capture tables, not in
# GenerationRecord - the prompt reports read them from there when one of these
# is the selected Tool.
CHAT_PROMPT_PROVIDERS = ("chatgpt", "claude")
_CHAT_PROMPT_NOISE_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>")


def _clean_chat_prompt(text_value: Optional[str]) -> str:
    """Claude in Chrome sends hidden <system-reminder> context as user-role
    messages; older captures stored those as prompts. Never a real prompt."""
    return _CHAT_PROMPT_NOISE_RE.sub("", text_value or "").strip()


def _avatars_for(db: Session, user_ids) -> dict:
    """Round 9 (PERF-B5-01): one avatar per distinct person, not one copy of the
    (base64) avatar on every one of up to 30,000 prompt rows."""
    ids = sorted({uid for uid in user_ids if uid})
    if not ids:
        return {}
    return {uid: avatar for uid, avatar in db.query(User.id, User.avatar).filter(User.id.in_(ids)).all()}


def _chat_prompt_rows(db: Session, start_dt, end_exclusive, department: Optional[str], provider: str, user: Optional[int] = None, account: Optional[str] = None):
    """Owned chat prompts in the window as tuples:
    (text, answered, owner_id, model_label, name, avatar, department, at).
    'answered' = a completed, non-empty response is linked to the prompt -
    the chat equivalent of a generation's success status."""
    answered = (
        select(ConversationResponse.id)
        .where(
            ConversationResponse.prompt_id == ConversationPrompt.id,
            ConversationResponse.response_status == "completed",
            func.coalesce(ConversationResponse.response_length, 0) > 0,
        )
        .exists()
    )
    at = func.coalesce(ConversationPrompt.prompt_timestamp, ConversationPrompt.created_at)
    q = (
        db.query(
            ConversationPrompt.prompt_text,
            answered.label("answered"),
            ConversationRecord.owner_user_id,
            ConversationRecord.model_label,
            User.name,
            User.department,
            at.label("at"),
        )
        .join(ConversationRecord, ConversationRecord.id == ConversationPrompt.conversation_id)
        # Outer join: chats nobody owns yet still count, exactly like unowned
        # generations do - with an inner join "All tools" showed 170 Claude
        # prompts while selecting Claude showed 20.
        .outerjoin(User, ConversationRecord.owner_user_id == User.id)
        .filter(
            ConversationRecord.provider == provider,
            ConversationRecord.archived_at.is_(None),
            at >= _utc_bound(start_dt),
            at < _utc_bound(end_exclusive),
            ConversationPrompt.prompt_text.isnot(None),
            ConversationPrompt.prompt_text != "",
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    q = _scope_chats(q, provider, user, account)
    rows = []
    fetched = q.order_by(at.asc()).limit(GOLDEN_FETCH_CAP).all()
    avatars = _avatars_for(db, (r[2] for r in fetched))
    for text_value, ok, owner_id, model_label, name, dept, when in fetched:
        cleaned = _clean_chat_prompt(text_value)
        if cleaned:
            rows.append((cleaned, bool(ok), owner_id, model_label, name, avatars.get(owner_id), dept, when))
    return rows


def _gen_prompt_query(db: Session, start_dt, end_exclusive, department: Optional[str], user: Optional[int] = None, provider: Optional[str] = None):
    """Generation records that carry a prompt, in-window, non-archived."""
    q = (
        db.query(GenerationRecord)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            GenerationRecord.prompt_text.isnot(None),
            GenerationRecord.prompt_text != "",
        )
    )
    if department and department != "all":
        q = q.join(User, GenerationRecord.owner_user_id == User.id).filter(User.department == department)
    if user:
        q = q.filter(GenerationRecord.owner_user_id == user)
    if provider:
        q = q.filter(GenerationRecord.provider == provider)
    return q


def _prompt_norm():
    """Normalised prompt text - the key every prompt report counts as 'unique'.

    Mirrors _norm_prompt exactly (lowercase, every whitespace run collapsed to
    one space, trimmed, first 400 chars). The SQL side used to be only
    lower(trim()), so Prompt Performance and the Golden Prompt Library
    disagreed on how many unique prompts the same period had."""
    collapsed = func.regexp_replace(func.lower(GenerationRecord.prompt_text), r"\s+", " ", "g")
    return func.left(func.trim(collapsed), 400)


def _iso_utc(value) -> Optional[str]:
    """Timestamps are stored as naive UTC. Without an explicit offset the
    browser reads them as local time, so prompt times showed 5h30m early."""
    if value is None:
        return None
    text_value = value.isoformat()
    return text_value if value.tzinfo is not None else f"{text_value}Z"


def _scoped_prompt_query(db: Session, start_dt, end_exclusive, department, tool, user, account):
    """_gen_prompt_query plus the page-wide Tool / Account / User filters."""
    q = _gen_prompt_query(db, start_dt, end_exclusive, department, provider=_report_tool_provider(tool))
    return _scope_generations(q, user, account)


class _UnattributedUser:
    """Stand-in row for prompts whose generation/chat has no owner, so they
    show up (as "Unattributed") instead of vanishing from detail views."""
    id = None
    name = "Unattributed"
    avatar = None
    department = None


_UNATTRIBUTED = _UnattributedUser()


def _chat_day(value) -> Optional[str]:
    return value.date().isoformat() if value else None


def _chat_ist_day(value) -> Optional[str]:
    return (value + timedelta(minutes=330)).date().isoformat() if value else None


@router.get("/prompts/contributors")
def prompts_contributors(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Per-person prompt volume, uniqueness and reuse - the drill behind the prompt KPIs.

    Reuse is computed the same way as the KPI card: 1 - unique/total, so a person
    who leans on a small set of proven prompts shows a high rate.
    """
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    provider = _report_tool_provider(tool)

    if provider in CHAT_PROMPT_PROVIDERS:
        rows = _chat_prompt_rows(db, start_dt, end_exclusive, department, provider, user=user, account=account)
        per = {}
        unattributed = 0
        for text_value, ok, owner_id, _m, name, avatar, dept, when in rows:
            if owner_id is None:
                unattributed += 1
                continue
            u = per.setdefault(owner_id, {"name": name, "avatar": avatar_url(avatar), "dept": dept, "total": 0, "norms": set(), "success": 0, "len": 0, "days": set()})
            u["total"] += 1
            u["norms"].add(_norm_prompt(text_value))
            u["success"] += 1 if ok else 0
            u["len"] += len(text_value)
            if when:
                u["days"].add(_chat_day(when))
        ordered = sorted(per.items(), key=lambda kv: -kv[1]["total"])[:limit]
        users = []
        for rank, (uid, u) in enumerate(ordered, start=1):
            total, uniq = u["total"], len(u["norms"])
            users.append({
                "rank": rank, "userId": uid, "name": u["name"] or "Unknown", "avatar": avatar_url(u["avatar"]),
                "department": u["dept"] or "Unassigned", "prompts": total, "uniquePrompts": uniq,
                "reusedPrompts": total - uniq,
                "reuseRate": round((1 - uniq / total) * 100, 1) if total else 0.0,
                "successPct": round(u["success"] / total * 100, 1) if total else 0.0,
                "avgLength": int(round(u["len"] / total)) if total else 0,
                "activeDays": len(u["days"]),
            })
        overall_total = len(rows)
        overall_unique = len({_norm_prompt(r[0]) for r in rows})
        return {
            "success": True,
            "count": len(users),
            "totals": {
                "prompts": overall_total,
                "uniquePrompts": overall_unique,
                "reuseRate": round((1 - overall_unique / overall_total) * 100, 1) if overall_total else 0.0,
                "unattributedPrompts": unattributed,
            },
            "users": users,
        }

    norm = _prompt_norm()

    def gq():
        return _scoped_prompt_query(db, start_dt, end_exclusive, department, tool, user, account)

    # _gen_prompt_query already joins User when a department is selected;
    # joining it again made Postgres reject the query ("table name users
    # specified more than once") - the drill failed for any department.
    people_q = gq()
    if not (department and department != "all"):
        people_q = people_q.join(User, GenerationRecord.owner_user_id == User.id)
    rows = (
        people_q
        .with_entities(
            User.id, User.name, User.avatar, User.department,
            func.count(GenerationRecord.id).label("total"),
            func.count(func.distinct(norm)).label("uniq"),
            func.sum(case((GenerationRecord.capture_status.in_(SUCCESS_STATUSES), 1), else_=0)).label("success"),
            func.avg(func.length(GenerationRecord.prompt_text)).label("avg_len"),
            func.count(func.distinct(func.date(GenerationRecord.created_at + IST_INTERVAL))).label("days"),
        )
        .group_by(User.id, User.name, User.avatar, User.department)
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(limit)
        .all()
    )

    users = []
    for rank, (uid, name, avatar, dept, total, uniq, success, avg_len, days) in enumerate(rows, start=1):
        total = int(total or 0)
        uniq = int(uniq or 0)
        users.append({
            "rank": rank,
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "prompts": total,
            "uniquePrompts": uniq,
            "reusedPrompts": total - uniq,
            "reuseRate": round((1 - (uniq / total)) * 100, 1) if total else 0.0,
            "successPct": round((int(success or 0) / total) * 100, 1) if total else 0.0,
            "avgLength": int(round(float(avg_len or 0))),
            "activeDays": int(days or 0),
        })

    # Unique counts are per-person; summing them would double-count a prompt two
    # people both used. Recompute the true distinct across the whole scope.
    overall_unique = int(gq().with_entities(func.count(func.distinct(norm))).scalar() or 0)
    overall_total = int(gq().with_entities(func.count(GenerationRecord.id)).scalar() or 0)
    # Prompts whose generation has no owner are in the totals (and in the KPI
    # this drill opens from) but belong to no person row - reported so the
    # table visibly adds up instead of silently coming up short.
    unattributed = int(
        gq().filter(GenerationRecord.owner_user_id.is_(None)).with_entities(func.count(GenerationRecord.id)).scalar() or 0
    )
    return {
        "success": True,
        "count": len(users),
        "totals": {
            "prompts": overall_total,
            "uniquePrompts": overall_unique,
            "reuseRate": round((1 - (overall_unique / overall_total)) * 100, 1) if overall_total else 0.0,
            "unattributedPrompts": unattributed,
        },
        "users": users,
    }


@router.get("/prompts/user-timeline")
def prompts_user_timeline(
    userId: int = Query(...),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    account: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """One person's prompt activity per day - level 3 of the prompt drill."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    u = db.query(User).filter(User.id == userId).first()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    provider = _report_tool_provider(tool)

    if provider in CHAT_PROMPT_PROVIDERS:
        rows = _chat_prompt_rows(db, start_dt, end_exclusive, None, provider, user=userId, account=account)
        per_day = {}
        for text_value, ok, _o, _m, _n, _a, _d, when in rows:
            b = per_day.setdefault(_chat_ist_day(when) or "unknown", {"total": 0, "norms": set(), "success": 0, "len": 0})
            b["total"] += 1
            b["norms"].add(_norm_prompt(text_value))
            b["success"] += 1 if ok else 0
            b["len"] += len(text_value)
        timeline = []
        for day in sorted(per_day, reverse=True):
            b = per_day[day]
            total, uniq = b["total"], len(b["norms"])
            timeline.append({
                "date": day, "prompts": total, "uniquePrompts": uniq, "reusedPrompts": total - uniq,
                "reuseRate": round((1 - uniq / total) * 100, 1) if total else 0.0,
                "successPct": round(b["success"] / total * 100, 1) if total else 0.0,
                "avgLength": int(round(b["len"] / total)) if total else 0,
            })
        return {
            "success": True,
            "user": {"userId": u.id, "name": u.name, "department": u.department, "avatar": user_avatar_url(u)},
            "totals": {
                "days": len(timeline),
                "prompts": len(rows),
                "uniquePrompts": len({_norm_prompt(r[0]) for r in rows}),
            },
            "timeline": timeline,
        }

    norm = _prompt_norm()
    day_expr = func.date(GenerationRecord.created_at + IST_INTERVAL)  # bucket by IST day

    def gq():
        return _scoped_prompt_query(db, start_dt, end_exclusive, None, tool, userId, account)

    rows = (
        gq()
        .with_entities(
            day_expr.label("day"),
            func.count(GenerationRecord.id).label("total"),
            func.count(func.distinct(norm)).label("uniq"),
            func.sum(case((GenerationRecord.capture_status.in_(SUCCESS_STATUSES), 1), else_=0)).label("success"),
            func.avg(func.length(GenerationRecord.prompt_text)).label("avg_len"),
        )
        .group_by(day_expr)
        .order_by(day_expr.desc())
        .all()
    )

    timeline = []
    for day, total, uniq, success, avg_len in rows:
        total = int(total or 0)
        uniq = int(uniq or 0)
        timeline.append({
            "date": day.isoformat() if hasattr(day, "isoformat") else str(day),
            "prompts": total,
            "uniquePrompts": uniq,
            "reusedPrompts": total - uniq,
            "reuseRate": round((1 - (uniq / total)) * 100, 1) if total else 0.0,
            "successPct": round((int(success or 0) / total) * 100, 1) if total else 0.0,
            "avgLength": int(round(float(avg_len or 0))),
        })

    return {
        "success": True,
        "user": {"userId": u.id, "name": u.name, "department": u.department, "avatar": user_avatar_url(u)},
        "totals": {
            "days": len(timeline),
            "prompts": sum(t["prompts"] for t in timeline),
            # Distinct across the whole window - NOT the sum of the daily uniques,
            # which counts a prompt reused on another day twice.
            "uniquePrompts": int(gq().with_entities(func.count(func.distinct(norm))).scalar() or 0),
        },
        "timeline": timeline,
    }


@router.get("/prompts/list")
def prompts_list(
    userId: Optional[int] = Query(None),
    date: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    repeatedOnly: bool = Query(False),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """The actual prompt texts — the deepest level of the prompt drill.

    Grouped by normalised text so a prompt used ten times is one row with a use
    count, which is what makes ``repeatedOnly`` meaningful for the reuse drill.
    """
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
        # The timeline this date comes from buckets by IST day
        # (prompts_user_timeline), so list the same IST day - a plain UTC day
        # dropped/added everything between 00:00 and 05:30 IST.
        start_dt = datetime.combine(day, datetime.min.time()) - timedelta(minutes=330)
        end_exclusive = start_dt + timedelta(days=1)
    else:
        start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    provider = _report_tool_provider(tool)
    # userId is the prompt drill's own "this person" parameter; user is the
    # page-wide User filter. Either narrows to one owner.
    owner = userId if userId is not None else user
    if provider in CHAT_PROMPT_PROVIDERS:
        return _chat_prompts_list(db, start_dt, end_exclusive, department, provider, owner, repeatedOnly, limit, account)

    norm = _prompt_norm()
    q = _gen_prompt_query(db, start_dt, end_exclusive, department, provider=provider)
    q = _scope_generations(q, user if userId is None else None, account)
    if userId is not None:
        q = q.filter(GenerationRecord.owner_user_id == userId)

    uses = func.count(GenerationRecord.id)
    rows = (
        q.with_entities(
            norm.label("norm"),
            func.min(GenerationRecord.prompt_text).label("text"),
            uses.label("uses"),
            func.sum(case((GenerationRecord.capture_status.in_(SUCCESS_STATUSES), 1), else_=0)).label("success"),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            func.min(GenerationRecord.created_at).label("first_at"),
            func.max(GenerationRecord.created_at).label("last_at"),
            func.count(func.distinct(GenerationRecord.owner_user_id)).label("people"),
        )
        .group_by(norm)
        .having(uses > 1 if repeatedOnly else literal(True))
        .order_by(uses.desc(), func.max(GenerationRecord.created_at).desc())
        .limit(limit)
        .all()
    )

    links = _prompt_asset_links(q, [r[0] for r in rows])
    who = _prompt_people_clients(q, [r[0] for r in rows])
    prompts = []
    for rank, (n_key, text, n_uses, success, credits, first_at, last_at, people) in enumerate(rows, start=1):
        n_uses = int(n_uses or 0)
        prompts.append({
            "rank": rank,
            "prompt": (text or "").strip(),
            "promptHash": _prompt_hash(text),
            "assets": links.get(n_key, []),
            **who.get(n_key, {"usedBy": [], "clients": []}),
            "uses": n_uses,
            "successPct": round((int(success or 0) / n_uses) * 100, 1) if n_uses else 0.0,
            "credits": round(float(credits or 0), 2),
            "people": int(people or 0),
            "length": len((text or "").strip()),
            "firstAt": _iso_utc(first_at),
            "lastAt": _iso_utc(last_at),
        })

    return {
        "success": True,
        "count": len(prompts),
        "repeatedOnly": repeatedOnly,
        "totals": {"uses": sum(p["uses"] for p in prompts), "distinct": len(prompts)},
        "prompts": prompts,
    }


def _chat_prompts_list(db: Session, start_dt, end_exclusive, department, provider, user_id, repeated_only, limit, account=None):
    """prompts_list's response, built from ChatGPT/Claude conversation prompts."""
    agg = {}
    for text_value, ok, owner_id, _model, _name, _avatar, _dept, when in _chat_prompt_rows(
        db, start_dt, end_exclusive, department, provider, user=user_id, account=account
    ):
        norm = _norm_prompt(text_value)
        if not norm:
            continue
        a = agg.get(norm)
        if a is None:
            a = agg[norm] = {"text": text_value, "uses": 0, "success": 0, "people": set(), "first": when, "last": when}
        a["uses"] += 1
        a["success"] += 1 if ok else 0
        if owner_id is not None:
            a["people"].add(owner_id)
        if when and (a["first"] is None or when < a["first"]):
            a["first"] = when
        if when and (a["last"] is None or when > a["last"]):
            a["last"] = when

    items = [a for a in agg.values() if not repeated_only or a["uses"] > 1]
    items.sort(key=lambda a: (a["uses"], a["last"] or datetime.min), reverse=True)
    prompts = []
    for rank, a in enumerate(items[:limit], start=1):
        text_value = (a["text"] or "").strip()
        prompts.append({
            "rank": rank,
            "prompt": text_value,
            "promptHash": _prompt_hash(text_value),
            "assets": [],  # chat prompts produce answers, not media
            "uses": a["uses"],
            "successPct": round((a["success"] / a["uses"]) * 100, 1) if a["uses"] else 0.0,
            "credits": 0.0,
            "people": len(a["people"]),
            "length": len(text_value),
            "firstAt": _iso_utc(a["first"]),
            "lastAt": _iso_utc(a["last"]),
        })
    return {
        "success": True,
        "count": len(prompts),
        "repeatedOnly": repeated_only,
        "totals": {"uses": sum(p["uses"] for p in prompts), "distinct": len(prompts)},
        "prompts": prompts,
    }


def _chat_prompt_detail(db: Session, prompt_hash, start_dt, end_exclusive, department, provider, limit, user=None, account=None):
    """prompt_detail's response for a ChatGPT/Claude prompt: who sent it and
    the answer each time (responseText in place of a generated asset)."""
    at = func.coalesce(ConversationPrompt.prompt_timestamp, ConversationPrompt.created_at)
    q = (
        db.query(ConversationPrompt, ConversationRecord, User)
        .join(ConversationRecord, ConversationRecord.id == ConversationPrompt.conversation_id)
        # Outer join: chats nobody owns yet still count, exactly like unowned
        # generations do - with an inner join "All tools" showed 170 Claude
        # prompts while selecting Claude showed 20.
        .outerjoin(User, ConversationRecord.owner_user_id == User.id)
        .filter(
            ConversationRecord.provider == provider,
            ConversationRecord.archived_at.is_(None),
            at >= _utc_bound(start_dt),
            at < _utc_bound(end_exclusive),
            ConversationPrompt.prompt_text.isnot(None),
            ConversationPrompt.prompt_text != "",
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    q = _scope_chats(q, provider, user, account)

    matches = []
    for prompt, record, usr in q.order_by(at.asc()).limit(GOLDEN_FETCH_CAP).all():
        cleaned = _clean_chat_prompt(prompt.prompt_text)
        if cleaned and _prompt_hash(cleaned) == prompt_hash:
            matches.append((cleaned, prompt, record, usr or _UNATTRIBUTED))
    if not matches:
        raise HTTPException(status_code=404, detail="Prompt not found in this period")

    responses = {}
    for response in (
        db.query(ConversationResponse)
        .filter(ConversationResponse.prompt_id.in_([m[1].id for m in matches]))
        .order_by(ConversationResponse.id.asc())
        .all()
    ):
        current = responses.get(response.prompt_id)
        # Prefer an answer with text over an empty placeholder row.
        if current is None or (not (current.response_text or "").strip() and (response.response_text or "").strip()):
            responses[response.prompt_id] = response

    by_user = {}
    runs = []
    success_total = 0
    for cleaned, prompt, record, usr in matches:
        response = responses.get(prompt.id)
        answer = (response.response_text or "").strip() if response else ""
        ok = bool(response and response.response_status == "completed" and answer)
        success_total += 1 if ok else 0
        ts = prompt.prompt_timestamp or prompt.created_at
        u = by_user.setdefault(usr.id, {
            "userId": usr.id, "name": usr.name or "Unknown", "avatar": user_avatar_url(usr),
            "department": usr.department or "Unassigned",
            "uses": 0, "success": 0, "credits": 0.0, "firstAt": None, "lastAt": None,
        })
        u["uses"] += 1
        u["success"] += 1 if ok else 0
        if ts:
            if u["firstAt"] is None or ts < u["firstAt"]:
                u["firstAt"] = ts
            if u["lastAt"] is None or ts > u["lastAt"]:
                u["lastAt"] = ts
        runs.append({
            "generationId": f"chat-{prompt.id}",
            "time": _iso_utc(ts),
            "userId": usr.id,
            "userName": usr.name or "Unknown",
            "model": record.model_label,
            "duration": None,
            "resolution": None,
            "credits": None,
            "status": "answered" if ok else "no answer",
            "success": ok,
            "assetUrl": None,
            "thumbnailUrl": None,
            "responseText": answer[:600] or None,
            "conversationTitle": record.title,
        })

    users = []
    for u in by_user.values():
        users.append({
            **u,
            "successPct": round((u["success"] / u["uses"]) * 100, 1) if u["uses"] else 0.0,
            "firstAt": _iso_utc(u["firstAt"]),
            "lastAt": _iso_utc(u["lastAt"]),
        })
    users.sort(key=lambda x: -x["uses"])
    for i, u in enumerate(users, start=1):
        u["rank"] = i

    runs.sort(key=lambda g: g["time"] or "", reverse=True)
    uses = len(matches)
    return {
        "success": True,
        "promptHash": prompt_hash,
        "prompt": matches[0][0],
        "totals": {
            "uses": uses,
            "people": len(users),
            "successPct": round((success_total / uses) * 100, 1) if uses else 0.0,
            "credits": 0.0,
            "withAsset": 0,
        },
        "users": users,
        "generations": runs[:limit],
        "generationsTruncated": len(runs) > limit,
    }


def _prompt_hash(text: Optional[str]) -> str:
    """Stable id for a prompt, keyed on the same normalisation golden uses."""
    import hashlib

    return hashlib.md5(_norm_prompt(text).encode("utf-8")).hexdigest()


def _asset_urls(record) -> dict:
    """Best available playable/viewable URLs for a generation."""
    url = record.canonical_asset_url
    thumb = None
    md = record.metadata_json if isinstance(record.metadata_json, dict) else {}
    assets = md.get("mediaAssets")
    if isinstance(assets, list):
        for a in assets:
            if not isinstance(a, dict):
                continue
            if not url:
                url = a.get("permanentUrl") or a.get("storageUrl") or a.get("url") or None
            key = (a.get("key") or "").lower()
            mime = (a.get("mimeType") or "").lower()
            if thumb is None and ("thumb" in key or "cover" in key or mime.startswith("image/")):
                thumb = a.get("permanentUrl") or a.get("storageUrl") or a.get("url") or None
    return {"assetUrl": url, "thumbnailUrl": thumb}


PROMPT_ASSET_LINKS = 3

# Providers whose outputs a sweep copies into our own R2 bucket (each
# providers/<name>/asset_mirror.py). Their source CDN links are signed and
# expire - Pikaso's `exp=` token being the one reports kept hitting.
_MIRRORED_GENERATION_MODELS = (FreepikGeneration, FlowGeneration, HeygenGeneration, ElevenlabsGeneration, SunoGeneration)


def _mirrored_asset_keys(db: Session, record_ids) -> dict:
    """generation_record_id -> our own R2 object key, for records already mirrored."""
    ids = list({rid for rid in record_ids if rid is not None})
    keys: dict[int, str] = {}
    if not ids:
        return keys
    for model in _MIRRORED_GENERATION_MODELS:
        for rid, key in (
            db.query(model.generation_record_id, model.mirrored_asset_key)
            .filter(model.generation_record_id.in_(ids), model.mirrored_asset_key.isnot(None))
            .all()
        ):
            keys.setdefault(rid, key)
    return keys


def _asset_link_sig(record_id: int, exp: Optional[int] = None) -> str:
    """exp=None is the legacy (never-expiring) form, still accepted for reports
    already sent unless REPORT_ASSET_LEGACY_LINKS=0."""
    secret = (os.getenv("REPORT_LINK_SECRET") or os.getenv("SECRET_KEY") or "").strip()
    if not secret:
        # No secret = a public signing key: refused in production, like the session
        # serializer (auth._get_session_serializer); dev keeps working (verifier, 2026-11-30).
        from auth import _is_production

        if _is_production():
            raise HTTPException(status_code=503, detail="Report links are not configured on this server")
        secret = "rmw-dev-secret-key-change-me"
    payload = str(record_id) if exp is None else f"{record_id}:{int(exp)}"
    return hmac.new(f"report-asset:{secret}".encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def _asset_link_days() -> int:
    try:
        return max(1, int(os.getenv("REPORT_ASSET_LINK_DAYS") or 365))
    except ValueError:
        return 365


_REPORT_ASSET_HOST_SUFFIXES = ("klingai.com", "kling.ai")


def _report_asset_host_ok(url: str) -> bool:
    """Round 9 (SEC-B5-04): only https on a known output host (Kling's CDNs, our own
    R2, REPORT_ASSET_EXTRA_HOSTS) - a captured URL pointing at a phishing page was
    redirected to by a no-login link printed in a company report."""
    from urllib.parse import urlparse

    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return False
    extra = tuple(h.strip().lower() for h in (os.getenv("REPORT_ASSET_EXTRA_HOSTS") or "").split(",") if h.strip())
    for base in ("R2_PUBLIC_BASE_URL", "R2_ENDPOINT"):
        r2_host = (urlparse((os.getenv(base) or "").strip()).hostname or "").lower()
        if r2_host:
            extra += (r2_host,)
    return any(host == suffix or host.endswith("." + suffix) for suffix in _REPORT_ASSET_HOST_SUFFIXES + extra)


def _leaving_page(url: str) -> Response:
    """Any other https output host (Higgsfield, Envato, un-mirrored Freepik/HeyGen/...):
    no silent redirect - the reader sees where the link goes and clicks through
    (verifier, 2026-11-30: a strict host list 404'd every non-Kling output)."""
    import html as _html
    from urllib.parse import urlparse

    host = _html.escape(urlparse(url).hostname or "")
    href = _html.escape(url, quote=True)
    body = (
        "<!doctype html><meta charset=utf-8><meta name=referrer content=no-referrer>"
        "<title>Open output</title><body style=\"font-family:system-ui;max-width:40rem;margin:4rem auto;padding:0 1rem\">"
        f"<p>This report output is hosted on <b>{host}</b>, outside RMW.</p>"
        f"<p><a href=\"{href}\" rel=\"noopener noreferrer\">Open the output on {host}</a></p></body>"
    )
    return Response(content=body, media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})


def _asset_link(record_id: int) -> str:
    """A permanent link to one generation's output, served by /asset below.

    Reports are PDFs that get shared and opened weeks later, so they can't
    carry a provider's expiring CDN link or a 10-minute R2 presigned URL. This
    path never expires; each click mints a fresh link at that moment. The
    signature stops record ids from being enumerated - it grants viewing that
    one output only, which is exactly what printing it in a report shares.

    The link is absolute on the live site (PUBLIC_DASHBOARD_URL, the same base
    the credit report's "Open output" links use), never the API address the
    report happened to be generated from - a report built on a dev machine
    otherwise carried localhost links nobody else could open.
    """
    from utils.credit_report import public_dashboard_url

    # Round 9 (SEC-B5-04): new links expire (REPORT_ASSET_LINK_DAYS, default 365) -
    # a forwarded report no longer opens the outputs forever.
    exp = int(time.time()) + _asset_link_days() * 86400
    path = f"/api/reports/asset/{record_id}?exp={exp}&sig={_asset_link_sig(record_id, exp)}"
    return f"{public_dashboard_url() or ''}{path}"


@router.get("/asset/{record_id}")
def report_asset(record_id: int, sig: str = Query(..., min_length=8, max_length=64),
                 exp: Optional[int] = Query(None, ge=0), db: Session = Depends(get_operational_db)):
    """Opens a generation's output from a report link: our R2 copy when one
    exists, otherwise the provider's own URL. No login - see _asset_link."""
    if exp is not None:
        if not equal_secret(sig, _asset_link_sig(record_id, exp)):  # round 9 (BUG-B3-03)
            raise HTTPException(status_code=403, detail="Invalid link")
        if exp < int(time.time()):
            raise HTTPException(status_code=410, detail="This report link has expired - ask for a fresh report")
    else:
        legacy_ok = (os.getenv("REPORT_ASSET_LEGACY_LINKS") or "1").strip() != "0"
        if not legacy_ok or not equal_secret(sig, _asset_link_sig(record_id)):
            raise HTTPException(status_code=403, detail="Invalid link")
    logging.getLogger(__name__).info("report asset link used: record %s", record_id)
    key = _mirrored_asset_keys(db, [record_id]).get(record_id)
    rec = db.query(GenerationRecord).filter(GenerationRecord.id == record_id).first()
    url = _asset_urls(rec)["assetUrl"] if rec else None
    # Never hold a pooled connection across the R2 call.
    db.close()
    if key and r2_storage.is_configured():
        try:
            return RedirectResponse(r2_storage.generate_presigned_url(key))
        except Exception:  # noqa: BLE001 - fall back to the provider URL below
            pass
    # An extension capture stored as our own /api/files/open link: that link
    # needs a login, and this one is opened by report readers without one -
    # sign the capture's R2 key instead (FIX2-01).
    signed = sign_own_capture_link(url)
    if signed:
        return RedirectResponse(signed)
    if not url or not url.lower().startswith("https://"):
        raise HTTPException(status_code=404, detail="This output is not available")
    if not _report_asset_host_ok(url):
        return _leaving_page(url)
    return RedirectResponse(url)


def _prompt_asset_links(base_q, norms, per_prompt: int = PROMPT_ASSET_LINKS) -> dict:
    """Newest output links for each prompt, keyed by normalised prompt text.

    ``base_q`` is the endpoint's already-filtered GenerationRecord query, so the
    links come from the same window / department / tool / user scope as the
    counts beside them. Only the few newest successful generations per prompt
    are loaded (row_number per prompt), not every use of a heavily reused one.
    Links are our own permanent /asset links (see _asset_link), preferring
    records already copied into our storage.
    """
    norms = [n for n in norms if n]
    if not norms:
        return {}
    norm = _prompt_norm()
    rn = func.row_number().over(partition_by=norm, order_by=GenerationRecord.created_at.desc()).label("rn")
    sub = (
        base_q.filter(norm.in_(norms), GenerationRecord.capture_status.in_(SUCCESS_STATUSES))
        .with_entities(GenerationRecord.id.label("id"), norm.label("norm"), rn)
        .subquery()
    )
    # Over-fetch a little: a successful record can still lack a viewable URL.
    picked = base_q.session.query(sub.c.id, sub.c.norm).filter(sub.c.rn <= per_prompt * 2).all()
    if not picked:
        return {}
    norm_by_id = {rid: n for rid, n in picked}
    records = (
        base_q.session.query(GenerationRecord)
        .filter(GenerationRecord.id.in_(list(norm_by_id)))
        .order_by(GenerationRecord.created_at.desc())
        .all()
    )
    mirrored = _mirrored_asset_keys(base_q.session, norm_by_id)
    # Our own stored copies first, then the newest of the rest.
    records.sort(key=lambda rec: rec.id not in mirrored)
    r2_client = r2_storage.build_client() if mirrored and r2_storage.is_configured() else None
    links: dict[str, list[str]] = {}
    for rec in records:
        bucket = links.setdefault(norm_by_id[rec.id], [])
        if len(bucket) >= per_prompt:
            continue
        url = _direct_asset_url(rec, mirrored.get(rec.id), r2_client)
        if url:
            bucket.append(url)
    return links


PROMPT_PEOPLE_LIMIT = 15


def _prompt_people_clients(base_q, norms) -> dict:
    """Who used each prompt and for which clients, keyed by normalised text.

    Each entry is {"usedBy": [{"name", "uses"}], "clients": [{"name", "uses"}]},
    most uses first, capped at PROMPT_PEOPLE_LIMIT. Client is the generation's
    linked client tag; untagged uses are left out of "clients".
    """
    norms = [n for n in norms if n]
    if not norms:
        return {}
    norm = _prompt_norm()
    rows = (
        base_q.filter(norm.in_(norms))
        .with_entities(norm, GenerationRecord.owner_user_id, GenerationRecord.linked_client_name, func.count(GenerationRecord.id))
        .group_by(norm, GenerationRecord.owner_user_id, GenerationRecord.linked_client_name)
        .all()
    )
    user_ids = {uid for _n, uid, _c, _k in rows if uid is not None}
    names = dict(base_q.session.query(User.id, User.name).filter(User.id.in_(user_ids)).all()) if user_ids else {}
    people: dict[str, Counter] = defaultdict(Counter)
    clients: dict[str, Counter] = defaultdict(Counter)
    for n_key, uid, client, count in rows:
        people[n_key][names.get(uid) or "Unattributed"] += int(count or 0)
        if (client or "").strip():
            clients[n_key][client.strip()] += int(count or 0)

    def ranked(counter):
        return [{"name": name, "uses": uses} for name, uses in counter.most_common(PROMPT_PEOPLE_LIMIT)]

    return {n: {"usedBy": ranked(people[n]), "clients": ranked(clients[n])} for n in norms}


# The longest an R2 (S3 SigV4) presigned URL may live.
REPORT_LINK_TTL_SECONDS = 7 * 24 * 3600
_SIGNED_EXPIRY = re.compile(r"[?&~]exp=(\d{9,11})")


_REPORT_R2_CLIENT = []


def _report_r2_client():
    """One shared R2 client for report links (boto3 clients are thread-safe)."""
    if not _REPORT_R2_CLIENT:
        if not r2_storage.is_configured():
            return None
        _REPORT_R2_CLIENT.append(r2_storage.build_client())
    return _REPORT_R2_CLIENT[0]


def _direct_asset_url(rec, mirrored_key, r2_client) -> Optional[str]:
    """A link that opens one output from any machine with no login and no
    deploy: our own R2 copy, presigned for 7 days, else the provider's URL when
    it is https on a known output host, else our signed /asset link (_asset_link),
    which shows the "leaving RMW" page for that host. A provider URL
    whose own `exp=` token (Pikaso's) has already passed is dropped - it would
    only open an error page.
    """
    if mirrored_key and r2_client is not None:
        try:
            return r2_storage.generate_presigned_url(mirrored_key, expires_in=REPORT_LINK_TTL_SECONDS, client=r2_client, inline=True)
        except Exception:  # noqa: BLE001 - fall back to the provider URL
            pass
    # BUG-029 (round 7): an extension capture (Kling and others) is stored as our
    # own /api/files/open link, which needs a login - report readers have none.
    # Sign its R2 key for the same 7 days as a mirrored output instead.
    capture_key = own_capture_key(_asset_urls(rec)["assetUrl"])
    if capture_key:
        client = r2_client or _report_r2_client()
        if client is None:
            return None
        try:
            return r2_storage.generate_presigned_url(capture_key, expires_in=REPORT_LINK_TTL_SECONDS, client=client, inline=True)
        except Exception:  # noqa: BLE001 - no usable link rather than one that 401s
            return None
    # Freepik's own (Pikaso "private") links 403 for anyone outside the
    # capturing session even before their exp= passes - tested 0 of 8
    # unexpired ones opening - so an un-mirrored Freepik output gets no link.
    if rec.provider == "freepik":
        return None
    url = _asset_urls(rec)["assetUrl"]
    # Round 9 (SEC-B5-04, verifier r1 2026-11-30): only https - /asset 404s plain
    # http too, and a cleartext output link is no use in a shared report.
    if not url or not url.lower().startswith("https://"):
        return None
    exp = _SIGNED_EXPIRY.search(url)
    if exp and int(exp.group(1)) < time.time():
        return None
    if _report_asset_host_ok(url):
        return url
    # Any other host (a captured URL can be anything the extension sent): print our
    # own signed /asset link, which shows the "leaving RMW" page naming the host,
    # never the raw captured address.
    try:
        return _asset_link(rec.id)
    except HTTPException:  # production without a link secret: no link rather than a raw one
        return None


@router.get("/prompts/detail")
def prompt_detail(
    hash: str = Query(..., min_length=8, max_length=64),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    limit: int = Query(120, ge=1, le=300),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Everything behind one prompt: who used it and what it produced.

    A reused prompt often spans several people, so this returns the per-person
    breakdown alongside the individual generations (with asset URLs) so the
    actual output can be watched.
    """
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    provider = _report_tool_provider(tool)
    if provider in CHAT_PROMPT_PROVIDERS:
        return _chat_prompt_detail(db, hash, start_dt, end_exclusive, department, provider, limit, user=user, account=account)

    q = (
        db.query(GenerationRecord, User)
        # Outer join: the library and lists include unowned generations, so
        # opening one of those prompts must not answer "Prompt not found".
        .outerjoin(User, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            GenerationRecord.prompt_text.isnot(None),
            GenerationRecord.prompt_text != "",
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    if provider:
        q = q.filter(GenerationRecord.provider == provider)
    q = _scope_generations(q, user, account)

    matches = []
    for rec, usr in q.order_by(GenerationRecord.created_at.asc()).limit(GOLDEN_FETCH_CAP).all():
        if _prompt_hash(rec.prompt_text) == hash:
            matches.append((rec, usr or _UNATTRIBUTED))

    if not matches:
        raise HTTPException(status_code=404, detail="Prompt not found in this period")

    by_user: dict[int, dict] = {}
    generations = []
    total_credits = 0.0
    success_total = 0
    mirrored = _mirrored_asset_keys(db, [rec.id for rec, _u in matches])
    r2_client = r2_storage.build_client() if mirrored and r2_storage.is_configured() else None

    for rec, usr in matches:
        ok = rec.capture_status in SUCCESS_STATUSES
        credits = float(rec.credits_burned or 0)
        total_credits += credits
        success_total += 1 if ok else 0

        u = by_user.setdefault(usr.id, {
            "userId": usr.id, "name": usr.name or "Unknown", "avatar": user_avatar_url(usr),
            "department": usr.department or "Unassigned",
            "uses": 0, "success": 0, "credits": 0.0, "firstAt": None, "lastAt": None,
        })
        u["uses"] += 1
        u["success"] += 1 if ok else 0
        u["credits"] += credits
        ts = rec.created_at
        if ts:
            if u["firstAt"] is None or ts < u["firstAt"]:
                u["firstAt"] = ts
            if u["lastAt"] is None or ts > u["lastAt"]:
                u["lastAt"] = ts

        generations.append({
            "generationId": rec.id,
            "time": _iso_utc(rec.created_at),
            "userId": usr.id,
            "userName": usr.name or "Unknown",
            "model": rec.model_label,
            "duration": rec.duration_label,
            "resolution": rec.resolution_label,
            "credits": round(credits, 2),
            "status": rec.capture_status,
            "success": ok,
            **_asset_urls(rec),
            "reportUrl": _direct_asset_url(rec, mirrored.get(rec.id), r2_client),
        })

    users = []
    for u in by_user.values():
        users.append({
            **u,
            "credits": round(u["credits"], 2),
            "successPct": round((u["success"] / u["uses"]) * 100, 1) if u["uses"] else 0.0,
            "firstAt": _iso_utc(u["firstAt"]),
            "lastAt": _iso_utc(u["lastAt"]),
        })
    users.sort(key=lambda x: -x["uses"])
    for i, u in enumerate(users, start=1):
        u["rank"] = i

    generations.sort(key=lambda g: g["time"] or "", reverse=True)
    uses = len(matches)

    return {
        "success": True,
        "promptHash": hash,
        "prompt": matches[0][0].prompt_text or "",
        "totals": {
            "uses": uses,
            "people": len(users),
            "successPct": round((success_total / uses) * 100, 1) if uses else 0.0,
            "credits": round(total_credits, 2),
            "withAsset": sum(1 for g in generations if g["assetUrl"]),
        },
        "users": users,
        "generations": generations[:limit],
        "generationsTruncated": len(generations) > limit,
    }


@router.get("/prompts/summary")
def prompts_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)
    provider = _report_tool_provider(tool)

    def success_pct(b):
        return round((b["success"] / b["total"]) * 100.0, 1) if b["total"] else 0.0

    def reuse_pct(b):
        return round((1 - (b["distinct"] / b["total"])) * 100.0, 1) if b["total"] else 0.0

    if provider in CHAT_PROMPT_PROVIDERS:
        # ChatGPT / Claude: prompts come from captured chats; "success" means
        # the prompt got a completed answer (see _chat_prompt_rows).
        def chat_block(s_dt, e_dt):
            rows = _chat_prompt_rows(db, s_dt, e_dt, department, provider, user=user, account=account)
            return rows, {
                "total": len(rows),
                "success": sum(1 for r in rows if r[1]),
                "distinct": len({_norm_prompt(r[0]) for r in rows}),
            }

        cur_rows, cur = chat_block(start_dt, end_exclusive)
        _prev_rows, prv = chat_block(prev_start, prev_end)
        avg_length = (sum(len(r[0]) for r in cur_rows) / len(cur_rows)) if cur_rows else 0
        per_day = Counter(_chat_day(r[7]) for r in cur_rows if r[7])
        series = [{"date": d, "value": per_day[d]} for d in sorted(per_day)]
        chat_counts = {provider: cur["total"]}
    else:
        def gq(s_dt, e_dt):
            return _scoped_prompt_query(db, s_dt, e_dt, department, tool, user, account)

        norm_expr = _prompt_norm()

        def block(s_dt, e_dt):
            total = int(gq(s_dt, e_dt).with_entities(func.count(GenerationRecord.id)).scalar() or 0)
            success = int(
                gq(s_dt, e_dt)
                .with_entities(func.count(GenerationRecord.id))
                .filter(GenerationRecord.capture_status.in_(SUCCESS_STATUSES))
                .scalar()
                or 0
            )
            distinct_norm = int(gq(s_dt, e_dt).with_entities(func.count(func.distinct(norm_expr))).scalar() or 0)
            return {"total": total, "success": success, "distinct": distinct_norm}

        cur = block(start_dt, end_exclusive)
        prv = block(prev_start, prev_end)
        avg_length = float(
            gq(start_dt, end_exclusive).with_entities(func.avg(func.length(GenerationRecord.prompt_text))).scalar() or 0
        )
        daily_rows = (
            gq(start_dt, end_exclusive)
            .with_entities(func.date(GenerationRecord.created_at + IST_INTERVAL), func.count(GenerationRecord.id))
            .group_by(func.date(GenerationRecord.created_at + IST_INTERVAL))
            .order_by(func.date(GenerationRecord.created_at + IST_INTERVAL).asc())
            .all()
        )
        series = [{"date": str(d), "value": int(c)} for d, c in daily_rows]

        # Chat prompt volume shown alongside, only when no specific tool is
        # selected. Counted by when the prompt was sent (not when it was
        # uploaded), without the hidden <system-reminder> messages Claude in
        # Chrome sends, and now including Claude - it was ChatGPT only.
        chat_counts = {}
        if not provider and not _report_account_id(account):
            at = func.coalesce(ConversationPrompt.prompt_timestamp, ConversationPrompt.created_at)
            for chat_provider in CHAT_PROMPT_PROVIDERS:
                cq = (
                    db.query(func.count(ConversationPrompt.id))
                    .join(ConversationRecord, ConversationPrompt.conversation_id == ConversationRecord.id)
                    .filter(
                        ConversationRecord.provider == chat_provider,
                        ConversationRecord.archived_at.is_(None),
                        at >= _utc_bound(start_dt),
                        at < _utc_bound(end_exclusive),
                        ConversationPrompt.prompt_text.isnot(None),
                        ConversationPrompt.prompt_text != "",
                        ~ConversationPrompt.prompt_text.like("<system-reminder>%"),
                    )
                )
                if department and department != "all":
                    cq = cq.join(User, ConversationRecord.owner_user_id == User.id).filter(User.department == department)
                if user:
                    cq = cq.filter(ConversationRecord.owner_user_id == user)
                chat_counts[chat_provider] = int(cq.scalar() or 0)

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "totalPrompts": {**_metric(cur["total"], prv["total"]), "series": series},
            "successfulPct": {**_metric(success_pct(cur), success_pct(prv)), "unit": "%"},
            "reuseRate": {**_metric(reuse_pct(cur), reuse_pct(prv)), "unit": "%"},
            "uniquePrompts": _metric(cur["distinct"], prv["distinct"]),
            "avgLength": {**_metric(round(avg_length, 0), None), "unit": "chars"},
        },
        "source": "chat" if provider in CHAT_PROMPT_PROVIDERS else "generations",
        "chatgptPrompts": chat_counts.get("chatgpt", 0),
        "claudePrompts": chat_counts.get("claude", 0),
    }


@router.get("/prompts/trends")
def prompts_trends(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    provider = _report_tool_provider(tool)

    if provider in CHAT_PROMPT_PROVIDERS:
        rows = _chat_prompt_rows(db, start_dt, end_exclusive, department, provider, user=user, account=account)
        by_day = {}
        by_model = {}
        for text_value, ok, _owner, model_label, _n, _a, _d, when in rows:
            day = _chat_day(when)
            if day:
                b = by_day.setdefault(day, [0, 0, 0])
                b[0] += 1
                b[1] += 1 if ok else 0
                b[2] += len(text_value)
            m = by_model.setdefault(model_label or "Unknown", [0, 0])
            m[0] += 1
            m[1] += 1 if ok else 0
        daily = [
            {"date": d, "prompts": c, "successRate": round(ok_n / c * 100.0, 1) if c else 0.0, "avgLength": round(ln / c, 0) if c else 0}
            for d, (c, ok_n, ln) in sorted(by_day.items())
        ]
        success_by_model = sorted(
            [{"model": m, "prompts": c, "successRate": round(ok_n / c * 100.0, 1) if c else 0.0} for m, (c, ok_n) in by_model.items()],
            key=lambda x: -x["prompts"],
        )[:8]
        return {"success": True, "daily": daily, "topThemes": [], "successByModel": success_by_model, "source": "chat"}

    def gq():
        return _scoped_prompt_query(db, start_dt, end_exclusive, department, tool, user, account)

    daily_rows = (
        gq()
        .with_entities(
            func.date(GenerationRecord.created_at + IST_INTERVAL),
            func.count(GenerationRecord.id),
            func.sum(_SUCCESS_CASE),
            func.avg(func.length(GenerationRecord.prompt_text)),
        )
        .group_by(func.date(GenerationRecord.created_at + IST_INTERVAL))
        .order_by(func.date(GenerationRecord.created_at + IST_INTERVAL).asc())
        .all()
    )
    daily = [
        {
            "date": str(d),
            "prompts": int(c),
            "successRate": round((int(s or 0) / int(c)) * 100.0, 1) if c else 0.0,
            "avgLength": round(float(ln or 0), 0),
        }
        for d, c, s, ln in daily_rows
    ]

    # Themes over the same generations as every other number on the page -
    # this used to ignore the Department filter (and every later filter).
    tag_rows = (
        db.query(GenerationTag.normalized_tag, func.count(GenerationTag.id))
        .filter(GenerationTag.generation_id.in_(gq().with_entities(GenerationRecord.id)))
        .group_by(GenerationTag.normalized_tag)
        .order_by(func.count(GenerationTag.id).desc())
        .limit(10)
        .all()
    )
    top_themes = [{"theme": t or "untagged", "count": int(c)} for t, c in tag_rows]

    # Build the grouping expression once and reuse the same object, so SELECT and
    # GROUP BY render identical bind params (otherwise Postgres raises GroupingError).
    model_label_expr = func.coalesce(func.nullif(GenerationRecord.model_label, ""), "Unknown")
    model_rows = (
        gq()
        .with_entities(
            model_label_expr,
            func.count(GenerationRecord.id),
            func.sum(_SUCCESS_CASE),
        )
        .group_by(model_label_expr)
        .order_by(func.count(GenerationRecord.id).desc())
        .limit(8)
        .all()
    )
    success_by_model = [
        {"model": m or "Unknown", "prompts": int(c), "successRate": round((int(s or 0) / int(c)) * 100.0, 1) if c else 0.0}
        for m, c, s in model_rows
    ]

    return {"success": True, "daily": daily, "topThemes": top_themes, "successByModel": success_by_model, "source": "generations"}


@router.get("/prompts/golden")
def prompts_golden(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    limit: int = Query(60, ge=1, le=120),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    from collections import Counter

    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    q = (
        db.query(
            GenerationRecord.prompt_text,
            GenerationRecord.capture_status,
            GenerationRecord.owner_user_id,
            GenerationRecord.credits_burned,
            GenerationRecord.model_label,
            User.name,
            literal(None).label("avatar"),  # filled once per person below (PERF-B5-01)
            User.department,
        )
        # Outer join: unowned generations count toward the library's stats
        # exactly as they do in Prompt Performance and in the "All prompts"
        # list this page opens - an inner join made "Unique Prompts" here
        # smaller than the list it drills into.
        .outerjoin(User, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None),
            GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            GenerationRecord.prompt_text.isnot(None),
            GenerationRecord.prompt_text != "",
        )
    )
    if department and department != "all":
        q = q.filter(User.department == department)
    provider = _report_tool_provider(tool)
    if provider in CHAT_PROMPT_PROVIDERS:
        # Same tuple shape as the generation query below; chat prompts cost no
        # credits, and success means the prompt got a completed answer.
        rows = [
            (text_value, "completed" if ok else "failed", owner_id, 0, model_label, name, avatar, dept)
            for text_value, ok, owner_id, model_label, name, avatar, dept, _at in
            _chat_prompt_rows(db, start_dt, end_exclusive, department, provider, user=user, account=account)
        ]
    else:
        if provider:
            q = q.filter(GenerationRecord.provider == provider)
        q = _scope_generations(q, user, account)
        rows = q.order_by(GenerationRecord.created_at.asc()).limit(GOLDEN_FETCH_CAP).all()
        gen_avatars = _avatars_for(db, (r[2] for r in rows))
        rows = [(r[0], r[1], r[2], r[3], r[4], r[5], gen_avatars.get(r[2]), r[7]) for r in rows]

    agg = {}
    for prompt_text, status, owner_id, credits, model_label, name, avatar, dept in rows:
        norm = _norm_prompt(prompt_text)
        if not norm:
            continue
        a = agg.get(norm)
        if a is None:
            a = {
                "uses": 0, "success": 0, "owners": set(), "credits": 0.0,
                "creator": {"name": name or "Unknown", "avatar": avatar_url(avatar), "userId": owner_id},
                "model": model_label, "depts": Counter(), "sample": (prompt_text or "").strip(),
                "hash": _prompt_hash(prompt_text),
            }
            agg[norm] = a
        a["uses"] += 1
        if status in SUCCESS_STATUSES:
            a["success"] += 1
        if owner_id is not None:
            a["owners"].add(owner_id)
        a["credits"] += float(credits or 0)
        a["depts"][dept or "Unassigned"] += 1

    total_unique = len(agg)
    total_rows = len(rows)
    reuse_rate = round((1 - (total_unique / total_rows)) * 100.0, 1) if total_rows else 0.0

    golden = []
    for norm, a in agg.items():
        if a["uses"] < PROMPT_MIN_USES:
            continue
        success_rate = round((a["success"] / a["uses"]) * 100.0, 1)
        if success_rate < GOLDEN_MIN_SUCCESS:
            continue
        top_dept = a["depts"].most_common(1)[0][0] if a["depts"] else "Unassigned"
        golden.append({
            "prompt": a["sample"],
            "promptHash": a["hash"],
            "norm": norm,
            "uses": a["uses"],
            "successRate": success_rate,
            "uniqueUsers": len(a["owners"]),
            "credits": round(a["credits"], 2),
            "creator": a["creator"],
            "category": a["model"] or "General",
            "recommendedFor": top_dept,
            "rankScore": round(a["uses"] * success_rate, 1),
        })

    golden.sort(key=lambda g: g["rankScore"], reverse=True)
    golden = golden[:limit]
    # Chat prompts produce answers, not media, so only generation tools get links.
    is_chat = provider in CHAT_PROMPT_PROVIDERS
    links = {} if is_chat else _prompt_asset_links(q, [g["norm"] for g in golden])
    who = {} if is_chat else _prompt_people_clients(q, [g["norm"] for g in golden])
    for i, g in enumerate(golden, start=1):
        g["id"] = i
        n_key = g.pop("norm")
        g["assets"] = links.get(n_key, [])
        g.update(who.get(n_key, {"usedBy": [], "clients": []}))

    return {
        "success": True,
        "golden": golden,
        "stats": {"uniquePrompts": total_unique, "goldenCount": len(golden), "reuseRate": reuse_rate, "scanned": total_rows},
    }


@router.get("/prompts/engineers")
def prompts_engineers(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    tool: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    account: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    provider = _report_tool_provider(tool)

    if provider in CHAT_PROMPT_PROVIDERS:
        per = {}
        for text_value, ok, owner_id, _m, name, avatar, dept, _when in _chat_prompt_rows(
            db, start_dt, end_exclusive, department, provider, user=user, account=account
        ):
            if owner_id is None:
                continue
            e = per.setdefault(owner_id, [name, avatar, dept, 0, 0, set()])
            e[3] += 1
            e[4] += 1 if ok else 0
            e[5].add(_norm_prompt(text_value))
        rows = [(uid, n, a, d, c, s_ok, len(norms), 0) for uid, (n, a, d, c, s_ok, norms) in per.items()]
    else:
        norm_expr = _prompt_norm()
        q = (
            db.query(
                User.id, User.name, User.avatar, User.department,
                func.count(GenerationRecord.id).label("prompts"),
                func.sum(_SUCCESS_CASE).label("successes"),
                func.count(func.distinct(norm_expr)).label("unique_prompts"),
                func.coalesce(func.sum(GenerationRecord.credits_burned), 0).label("credits"),
            )
            .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
            .filter(
                User.is_deleted.is_(False),
                GenerationRecord.archived_at.is_(None),
                GenerationRecord.created_at >= _utc_bound(start_dt),
                GenerationRecord.created_at < _utc_bound(end_exclusive),
                GenerationRecord.prompt_text.isnot(None),
                GenerationRecord.prompt_text != "",
            )
        )
        if department and department != "all":
            q = q.filter(User.department == department)
        if provider:
            q = q.filter(GenerationRecord.provider == provider)
        q = _scope_generations(q, user, account)
        # No volume pre-cut before scoring: ranking is by score, and a
        # high-scoring person with fewer prompts must not be dropped first.
        rows = q.group_by(User.id, User.name, User.avatar, User.department).all()

    engineers = []
    for uid, name, avatar, dept, prompts, successes, unique_prompts, credits in rows:
        prompts = int(prompts)
        successes = int(successes or 0)
        unique_prompts = int(unique_prompts or 0)
        success_rate = (successes / prompts) * 100.0 if prompts else 0.0
        volume = min(100.0, (prompts ** 0.6) * 8.0)
        uniqueness = (unique_prompts / prompts) * 100.0 if prompts else 0.0
        score = round(0.5 * success_rate + 0.3 * volume + 0.2 * uniqueness, 1)
        engineers.append({
            "userId": uid,
            "name": name or "Unknown",
            "avatar": avatar_url(avatar),
            "department": dept or "Unassigned",
            "prompts": prompts,
            "uniquePrompts": unique_prompts,
            "successRate": round(success_rate, 1),
            "uniquenessPct": round(uniqueness, 1),
            "credits": float(credits or 0),
            "performanceScore": score,
            "topEngineer": score >= 75,
        })

    engineers.sort(key=lambda e: e["performanceScore"], reverse=True)
    for rank, e in enumerate(engineers, start=1):
        e["rank"] = rank

    return {"success": True, "engineers": engineers[:limit]}


# ---------------------------------------------------------------------------
# Task Intelligence
#   Task lifecycle is fully real. There is NO task<->AI foreign key, so AI value
#   is measured as a user-level cohort *correlation* (labelled), never per-task.
# ---------------------------------------------------------------------------
TASK_FAILED = (TaskStatus.REJECTED, TaskStatus.CANCELLED)
TASK_OPEN_EXCLUDE = (TaskStatus.COMPLETED, TaskStatus.REJECTED, TaskStatus.CANCELLED)
TASK_FETCH_CAP = 50000


def _enum_val(v):
    return v.value if hasattr(v, "value") else (str(v) if v is not None else "unknown")


def _as_utc_naive(value):
    """Round 10: the database hands some timestamps back timezone-aware and some naive
    (UTC); subtracting one from the other raised a TypeError (tasks/bottlenecks 500)."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _hours_between(a, b):
    if not a or not b:
        return None
    return (_as_utc_naive(b) - _as_utc_naive(a)).total_seconds() / 3600.0


def _task_dept(q, department):
    if department and department != "all":
        return q.filter(Task.to_department == department)
    return q


def _completed_at_expr():
    """When a task was completed, resilient to the unset-``completed_at`` gap.

    Most COMPLETED rows never had ``completed_at`` written, so relying on that
    column alone reports a ~0% completion rate. The status-history row that
    moved the task to 'completed' carries the real timestamp, so fall back to it.
    """
    hist = (
        select(func.min(TaskStatusHistory.timestamp))
        .where(
            TaskStatusHistory.task_id == Task.id,
            func.lower(TaskStatusHistory.status_to) == "completed",
        )
        .correlate(Task)
        .scalar_subquery()
    )
    return func.coalesce(Task.completed_at, hist)


def _build_task_detail_query(db: Session, start, end, department, status, user_id):
    """Shared filter chain for the Task Report (Analytics -> Task Report):
    the JSON listing (tasks_detail_report) and the Excel export
    (tasks_detail_xlsx) must agree on exactly which tasks match, so both call
    this instead of each building their own. Date range is by
    Task.created_at (when the task was raised), matching how every other
    report window in this router (_resolve_period) is interpreted.
    ``user_id`` narrows to tasks that person is an active assignee on (not
    the creator - "what's on their plate", matching the report's own
    "Assignees" column). Drafts are always excluded - a draft hasn't been
    raised yet, so it isn't a task this report should be listing regardless
    of the ``status`` filter."""
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    query = (
        db.query(Task)
        .filter(
            Task.is_deleted.is_(False),
            Task.status != TaskStatus.DRAFT,
            Task.created_at >= _utc_bound(start_dt),
            Task.created_at < _utc_bound(end_exclusive),
        )
    )
    query = _task_dept(query, department)
    if status and status != "all":
        try:
            status_enum = TaskStatus(status.strip().lower())
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid status. Expected one of {sorted(s.value for s in TaskStatus)}",
            )
        query = query.filter(Task.status == status_enum)
    if user_id is not None:
        assignee_task_ids = db.query(TaskParticipant.task_id).filter(
            TaskParticipant.user_id == user_id,
            TaskParticipant.role == ParticipantRole.ASSIGNEE,
            TaskParticipant.is_active.is_(True),
        )
        query = query.filter(Task.id.in_(assignee_task_ids))
    return query, start_dt, end_exclusive


def _resolve_completed_at_by_task(db: Session, tasks: list) -> dict:
    """{taskId: resolved completed-at datetime} - shared by the JSON listing
    and the Excel export. Falls back to the TaskStatusHistory row that moved
    the task to "completed" when Task.completed_at itself was never written
    (see _completed_at_expr's docstring: most COMPLETED rows hit this gap),
    so a completed task doesn't show a blank completion date just because
    that one column was never populated."""
    task_ids = [t.id for t in tasks]
    if not task_ids:
        return {}
    resolved_completed_at = _completed_at_expr()
    rows = db.query(Task.id, resolved_completed_at).filter(Task.id.in_(task_ids)).all()
    return dict(rows)


def _load_task_creators_and_assignees(db: Session, tasks: list):
    """{creatorId: label} and {taskId: [assignee labels]} for a batch of Task
    rows - shared by the JSON listing and the Excel export."""
    task_ids = [t.id for t in tasks]
    creator_ids = {t.creator_id for t in tasks if t.creator_id}

    assignees_by_task = defaultdict(list)
    if task_ids:
        assignee_rows = (
            db.query(TaskParticipant.task_id, User.name, User.email)
            .join(User, TaskParticipant.user_id == User.id)
            .filter(
                TaskParticipant.task_id.in_(task_ids),
                TaskParticipant.role == ParticipantRole.ASSIGNEE,
                TaskParticipant.is_active.is_(True),
            )
            .all()
        )
        for task_id, name, email in assignee_rows:
            assignees_by_task[task_id].append(name or email or "Unknown")

    creator_label_by_id = {}
    if creator_ids:
        creator_label_by_id = {
            uid: (name or email)
            for uid, name, email in (
                db.query(User.id, User.name, User.email).filter(User.id.in_(creator_ids)).all()
            )
        }
    return creator_label_by_id, assignees_by_task


@router.get("/tasks/detail")
def tasks_detail_report(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    user_id: Optional[int] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Task Report (Analytics -> Task Report): a raw, one-row-per-task listing
    for a department over a date range - distinct from the aggregated Task
    Intelligence dashboards above (contributors/summary/trends/bottlenecks/
    ai-impact), which report metrics, not task rows."""
    query, start_dt, end_exclusive = _build_task_detail_query(db, start, end, department, status, user_id)

    total = int(query.with_entities(func.count(Task.id)).scalar() or 0)
    tasks = query.order_by(Task.created_at.desc()).offset(offset).limit(limit).all()
    creator_label_by_id, assignees_by_task = _load_task_creators_and_assignees(db, tasks)
    completed_at_by_id = _resolve_completed_at_by_task(db, tasks)

    rows = [
        {
            "id": t.id,
            "taskNumber": t.task_number,
            "title": t.title,
            "projectName": t.project_name,
            "fromDepartment": t.from_department,
            "toDepartment": t.to_department,
            "priority": t.priority.value if t.priority else None,
            "status": t.status.value if t.status else None,
            "createdBy": creator_label_by_id.get(t.creator_id),
            "assignees": assignees_by_task.get(t.id, []),
            "createdAt": t.created_at.isoformat() if t.created_at else None,
            "deadline": t.deadline.isoformat() if t.deadline else None,
            "completedAt": completed_at_by_id.get(t.id).isoformat() if completed_at_by_id.get(t.id) else None,
        }
        for t in tasks
    ]

    return {
        "success": True,
        "period": {
            "start": start_dt.date().isoformat(),
            "end": (end_exclusive - timedelta(days=1)).date().isoformat(),
        },
        "department": department if department and department != "all" else "All Departments",
        "total": total,
        "count": len(rows),
        "tasks": rows,
    }


@router.get("/tasks/detail.xlsx")
def tasks_detail_xlsx(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    user_id: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Excel version of the Task Report - same filters/rows as
    GET /tasks/detail (via the shared query builder), exported as a real
    .xlsx instead of a page of JSON. No Task # column: an internal task
    number isn't part of what this report is meant to communicate. No
    Client column: Task has no client association in the data model (Client
    Mapping - GenerationClient - is deliberately independent of Task, see
    the docstring on models_new.GenerationClient) - a real client column
    here would have to be fabricated, so it's left out rather than guessed."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    query, start_dt, end_exclusive = _build_task_detail_query(db, start, end, department, status, user_id)
    tasks = query.order_by(Task.created_at.desc()).limit(TASK_FETCH_CAP).all()
    creator_label_by_id, assignees_by_task = _load_task_creators_and_assignees(db, tasks)
    completed_at_by_id = _resolve_completed_at_by_task(db, tasks)

    def _fmt_dt(value, empty_label=""):
        return value.strftime("%Y-%m-%d %H:%M") if value else empty_label

    wb = Workbook()
    ws = wb.active
    ws.title = "Task Report"

    headers = [
        "Task", "Project", "From Dept", "To Dept", "Priority", "Status",
        "Created By", "Assignees", "Created At", "Deadline", "Completed At",
    ]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for t in tasks:
        status_label = t.status.value.replace("_", " ").title() if t.status else ""
        is_completed = t.status == TaskStatus.COMPLETED
        # Completed At either shows the real completion date (COMPLETED
        # tasks) or, for anything still in flight, the task's current
        # status instead of leaving the cell blank -- a blank "Completed
        # At" otherwise reads as "we don't know", when the real answer is
        # "not completed yet, currently Pending/In Progress/etc.".
        completed_at_cell = (
            _fmt_dt(completed_at_by_id.get(t.id), empty_label="Not set")
            if is_completed
            else status_label
        )
        ws.append([
            t.title or "",
            t.project_name or "",
            t.from_department or "",
            t.to_department or "",
            t.priority.value.title() if t.priority else "",
            status_label,
            creator_label_by_id.get(t.creator_id) or "",
            ", ".join(assignees_by_task.get(t.id, [])),
            _fmt_dt(t.created_at),
            _fmt_dt(t.deadline, empty_label="Not set"),
            completed_at_cell,
        ])

    for idx, width in enumerate((32, 22, 16, 16, 10, 16, 20, 28, 18, 18, 18), start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"

    buf = io.BytesIO()
    from utils.xlsx_safe import neutralize_formulas  # SEC-031: no live formulas from data
    neutralize_formulas(wb)
    wb.save(buf)
    department_label = department if department and department != "all" else "All-Departments"
    # Round 9 (SEC-B5-05): the raw query value went into the header - a quote could
    # rename the download (filename*=... .html) and non-ASCII text crashed it (500).
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", department_label).strip("-")[:60] or "Department"
    filename = f"Task-Report_{safe_label}_{(end_exclusive - timedelta(days=1)).date()}.xlsx"
    return Response(
        content=excel_safe(buf.getvalue()),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.get("/tasks/contributors")
def tasks_contributors(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    date: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Per-person task load: what they CREATED vs what they RECEIVED.

    'Created' is authorship (``Task.creator_id``); 'received' is assignment
    (``TaskParticipant`` with the assignee role). Both carry their own completed
    counts, so a person who raises a lot but finishes little is visible.
    ``date`` narrows to a single day for the created-vs-completed drill;
    ``priority`` narrows to one priority band.
    """
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
        start_dt = datetime.combine(day, datetime.min.time())
        end_exclusive = start_dt + timedelta(days=1)
    else:
        start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    completed_at = _completed_at_expr()
    in_window = and_(completed_at.isnot(None), completed_at >= _utc_bound(start_dt), completed_at < _utc_bound(end_exclusive))
    is_done = Task.status == TaskStatus.COMPLETED

    def scoped(q):
        q = _task_dept(q, department)
        if priority and priority != "all":
            q = q.filter(func.lower(func.cast(Task.priority, String)) == priority.lower())
        return q

    # --- Created by each person, in window ---
    created_q = scoped(
        db.query(
            Task.creator_id.label("uid"),
            func.count(Task.id).label("created"),
            func.sum(case((and_(is_done, in_window), 1), else_=0)).label("created_done"),
        ).filter(
            Task.is_deleted.is_(False),
            Task.created_at >= _utc_bound(start_dt),
            Task.created_at < _utc_bound(end_exclusive),
        )
    ).group_by(Task.creator_id)

    # --- Received (assigned to) each person, in window ---
    received_q = scoped(
        db.query(
            TaskParticipant.user_id.label("uid"),
            func.count(func.distinct(Task.id)).label("received"),
            func.count(func.distinct(case((and_(is_done, in_window), Task.id)))).label("received_done"),
        )
        .join(Task, TaskParticipant.task_id == Task.id)
        .filter(
            Task.is_deleted.is_(False),
            TaskParticipant.role == ParticipantRole.ASSIGNEE,
            TaskParticipant.is_active.is_(True),
            Task.created_at >= _utc_bound(start_dt),
            Task.created_at < _utc_bound(end_exclusive),
        )
    ).group_by(TaskParticipant.user_id)

    agg: dict[int, dict] = {}
    for uid, created, created_done in created_q.all():
        if uid is None:
            continue
        agg.setdefault(uid, {}).update(created=int(created or 0), createdCompleted=int(created_done or 0))
    for uid, received, received_done in received_q.all():
        if uid is None:
            continue
        agg.setdefault(uid, {}).update(received=int(received or 0), receivedCompleted=int(received_done or 0))
    if not agg:
        return {"success": True, "count": 0, "totals": {}, "users": [], "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date())}}

    people = {
        u.id: u for u in db.query(User).filter(User.id.in_(list(agg.keys()))).all()
    }
    users = []
    for uid, v in agg.items():
        u = people.get(uid)
        created = v.get("created", 0)
        received = v.get("received", 0)
        c_done = v.get("createdCompleted", 0)
        r_done = v.get("receivedCompleted", 0)
        users.append({
            "userId": uid,
            "name": (u.name if u else None) or "Unknown",
            "avatar": user_avatar_url(u) if u else None,
            "department": (u.department if u else None) or "Unassigned",
            "created": created,
            "createdCompleted": c_done,
            "received": received,
            "receivedCompleted": r_done,
            "total": created + received,
            "completed": c_done + r_done,
            "completionRate": round((r_done / received) * 100, 1) if received else 0.0,
        })
    users.sort(key=lambda x: (-x["total"], x["name"]))
    for i, u in enumerate(users[:limit], start=1):
        u["rank"] = i
    users = users[:limit]

    # Totals are DISTINCT task counts, not column sums: one task has a creator
    # and may have several assignees, so summing the per-person rows would
    # double-count it and drift away from the KPI card.
    base = scoped(
        db.query(Task).filter(
            Task.is_deleted.is_(False),
            Task.created_at >= _utc_bound(start_dt),
            Task.created_at < _utc_bound(end_exclusive),
        )
    )
    total_created = int(base.with_entities(func.count(Task.id)).scalar() or 0)
    total_completed = int(
        base.filter(is_done, in_window).with_entities(func.count(Task.id)).scalar() or 0
    )

    return {
        "success": True,
        "count": len(users),
        "priority": priority or "all",
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date())},
        "totals": {
            "created": total_created,
            "completed": total_completed,
            "completionRate": round(total_completed / total_created * 100, 1) if total_created else 0.0,
        },
        "users": users,
    }


@router.get("/tasks/summary")
def tasks_summary(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, prev_start, prev_end, days = _resolve_period(start, end)

    def created_count(s, e):
        q = db.query(func.count(Task.id)).filter(Task.is_deleted.is_(False), Task.created_at >= _utc_bound(s), Task.created_at < _utc_bound(e))
        return int(_task_dept(q, department).scalar() or 0)

    completed_at = _completed_at_expr()

    def completed_count(s, e):
        q = db.query(func.count(Task.id)).filter(
            Task.is_deleted.is_(False), Task.status == TaskStatus.COMPLETED,
            completed_at.isnot(None), completed_at >= _utc_bound(s), completed_at < _utc_bound(e),
        )
        return int(_task_dept(q, department).scalar() or 0)

    created_cur, created_prv = created_count(start_dt, end_exclusive), created_count(prev_start, prev_end)
    completed_cur, completed_prv = completed_count(start_dt, end_exclusive), completed_count(prev_start, prev_end)

    comp_rate_cur = round((completed_cur / created_cur) * 100.0, 1) if created_cur else 0.0
    comp_rate_prv = round((completed_prv / created_prv) * 100.0, 1) if created_prv else 0.0

    # Cycle time + on-time from completed-in-range tasks (bounded fetch).
    comp_q = db.query(Task.created_at, completed_at, Task.deadline).filter(
        Task.is_deleted.is_(False), Task.status == TaskStatus.COMPLETED,
        completed_at.isnot(None), completed_at >= _utc_bound(start_dt), completed_at < _utc_bound(end_exclusive),
    )
    comp_rows = _task_dept(comp_q, department).limit(TASK_FETCH_CAP).all()
    cycle_hours = [h for h in (_hours_between(c, d) for c, d, _dl in comp_rows) if h is not None and h >= 0]
    avg_cycle = round(sum(cycle_hours) / len(cycle_hours), 1) if cycle_hours else 0.0
    with_deadline = [(d, dl) for _c, d, dl in comp_rows if dl is not None]
    on_time = sum(1 for d, dl in with_deadline if d and dl and d <= dl)
    on_time_rate = round((on_time / len(with_deadline)) * 100.0, 1) if with_deadline else 0.0

    # Estimation accuracy: actual / estimated where both present.
    est_q = db.query(func.avg(Task.actual_hours * 1.0 / Task.estimated_hours)).filter(
        Task.is_deleted.is_(False), Task.estimated_hours.isnot(None), Task.estimated_hours > 0,
        Task.actual_hours.isnot(None), Task.completed_at >= _utc_bound(start_dt), Task.completed_at < _utc_bound(end_exclusive),
    )
    est_ratio = _task_dept(est_q, department).scalar()
    est_accuracy = round(float(est_ratio) * 100.0, 1) if est_ratio else None

    completed_daily = (
        _task_dept(
            db.query(func.date(completed_at + IST_INTERVAL), func.count(Task.id)).filter(
                Task.is_deleted.is_(False), Task.status == TaskStatus.COMPLETED,
                completed_at.isnot(None), completed_at >= _utc_bound(start_dt), completed_at < _utc_bound(end_exclusive),
            ), department,
        )
        .group_by(func.date(completed_at + IST_INTERVAL)).order_by(func.date(completed_at + IST_INTERVAL).asc()).all()
    )
    series = [{"date": str(d), "value": int(c)} for d, c in completed_daily]

    return {
        "success": True,
        "period": {"start": str(start_dt.date()), "end": str((end_exclusive - timedelta(days=1)).date()), "days": days},
        "kpis": {
            "tasksCompleted": {**_metric(completed_cur, completed_prv), "series": series},
            "completionRate": {**_metric(comp_rate_cur, comp_rate_prv), "unit": "%"},
            "avgCycleHours": {**_metric(avg_cycle, None), "unit": "h"},
            "onTimeRate": {**_metric(on_time_rate, None), "unit": "%"},
            "estimationAccuracy": ({**_metric(est_accuracy, None), "unit": "%"} if est_accuracy is not None else _metric(None, None, baseline_required=True)),
        },
        "tasksCreated": created_cur,
    }


@router.get("/tasks/trends")
def tasks_trends(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)

    created_daily = dict(
        _task_dept(
            db.query(func.date(Task.created_at + IST_INTERVAL), func.count(Task.id)).filter(
                Task.is_deleted.is_(False), Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive),
            ), department,
        ).group_by(func.date(Task.created_at + IST_INTERVAL)).all()
    )
    completed_daily = dict(
        _task_dept(
            db.query(func.date(Task.completed_at + IST_INTERVAL), func.count(Task.id)).filter(
                Task.is_deleted.is_(False), Task.status == TaskStatus.COMPLETED,
                Task.completed_at.isnot(None), Task.completed_at >= _utc_bound(start_dt), Task.completed_at < _utc_bound(end_exclusive),
            ), department,
        ).group_by(func.date(Task.completed_at + IST_INTERVAL)).all()
    )
    all_days = sorted(set(list(created_daily.keys()) + list(completed_daily.keys())))
    daily = [{"date": str(d), "created": int(created_daily.get(d, 0)), "completed": int(completed_daily.get(d, 0))} for d in all_days]

    # By department: created + completed.
    dept_created = dict(
        db.query(Task.to_department, func.count(Task.id)).filter(
            Task.is_deleted.is_(False), Task.to_department.isnot(None),
            Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive),
        ).group_by(Task.to_department).all()
    )
    dept_completed = dict(
        db.query(Task.to_department, func.count(Task.id)).filter(
            Task.is_deleted.is_(False), Task.to_department.isnot(None), Task.status == TaskStatus.COMPLETED,
            Task.completed_at >= _utc_bound(start_dt), Task.completed_at < _utc_bound(end_exclusive),
        ).group_by(Task.to_department).all()
    )
    by_department = sorted(
        [
            {"department": d or "Unassigned", "created": int(dept_created.get(d, 0)), "completed": int(c),
             "completionRate": round((int(c) / int(dept_created.get(d, 0))) * 100.0, 1) if dept_created.get(d) else 0.0}
            for d, c in dept_completed.items()
        ],
        key=lambda x: x["completed"], reverse=True,
    )[:10]

    # By priority.
    pri_rows = _task_dept(
        db.query(
            Task.priority,
            func.count(Task.id),
            func.sum(case((Task.status == TaskStatus.COMPLETED, 1), else_=0)),
        ).filter(Task.is_deleted.is_(False), Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive)),
        department,
    ).group_by(Task.priority).all()
    by_priority = [
        {"priority": _enum_val(p), "created": int(c), "completed": int(done or 0),
         "completionRate": round((int(done or 0) / int(c)) * 100.0, 1) if c else 0.0}
        for p, c, done in pri_rows
    ]

    # Status distribution (of tasks created in range).
    status_rows = _task_dept(
        db.query(Task.status, func.count(Task.id)).filter(
            Task.is_deleted.is_(False), Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive),
        ), department,
    ).group_by(Task.status).all()
    status_distribution = [{"status": _enum_val(s), "count": int(c)} for s, c in status_rows]

    return {"success": True, "daily": daily, "byDepartment": by_department, "byPriority": by_priority, "statusDistribution": status_distribution}


@router.get("/tasks/bottlenecks")
def tasks_bottlenecks(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, _days = _resolve_period(start, end)
    now = datetime.utcnow()

    # Aging backlog: open tasks bucketed by age. Round 11 (BUG-R11-B5-08): counted in SQL - this
    # fetched at most TASK_FETCH_CAP rows, so a large backlog was silently cut (and the open total
    # with it).
    def _within(days):
        return Task.created_at >= now - timedelta(days=days)

    def _bucket(cond):
        return func.coalesce(func.sum(case((cond, 1), else_=0)), 0)

    age_q = db.query(
        func.count(Task.id),
        _bucket(_within(1)),
        _bucket(and_(~_within(1), _within(3))),
        _bucket(and_(~_within(3), _within(7))),
        _bucket(and_(~_within(7), _within(14))),
        _bucket(~_within(14)),
    ).filter(Task.is_deleted.is_(False), Task.status.notin_(TASK_OPEN_EXCLUDE))
    open_total, b1, b3, b7, b14, bmore = (int(v or 0) for v in _task_dept(age_q, department).one())
    buckets = {"0-1d": b1, "1-3d": b3, "3-7d": b7, "7-14d": b14, "14d+": bmore}
    aging_backlog = [{"bucket": k, "count": v} for k, v in buckets.items()]

    # Overdue open tasks.
    overdue_q = db.query(func.count(Task.id)).filter(
        Task.is_deleted.is_(False), Task.status.notin_(TASK_OPEN_EXCLUDE),
        Task.deadline.isnot(None), Task.deadline < now,
    )
    overdue = int(_task_dept(overdue_q, department).scalar() or 0)

    # Dwell time by status (from status history within window).
    # Round 11 (BUG-R11-B5-08): bounded by the period END and the department too, and streamed
    # instead of cut at TASK_FETCH_CAP rows ordered by task id (newer tasks silently dropped out).
    hist_q = (
        db.query(TaskStatusHistory.task_id, TaskStatusHistory.status_to, TaskStatusHistory.timestamp)
        .join(Task, Task.id == TaskStatusHistory.task_id)
        .filter(TaskStatusHistory.timestamp >= _utc_bound(start_dt),
                TaskStatusHistory.timestamp < _utc_bound(end_exclusive),
                Task.is_deleted.is_(False))
    )
    hist_rows = (
        _task_dept(hist_q, department)
        .order_by(TaskStatusHistory.task_id.asc(), TaskStatusHistory.timestamp.asc())
        .yield_per(5000)
    )
    dwell_sums = defaultdict(float)
    dwell_counts = defaultdict(int)
    prev_task = None
    prev_status = None
    prev_ts = None
    for task_id, status_to, ts in hist_rows:
        if task_id == prev_task and prev_ts is not None and ts is not None:
            hours = _hours_between(prev_ts, ts)
            if hours >= 0:
                dwell_sums[_enum_val(prev_status)] += hours
                dwell_counts[_enum_val(prev_status)] += 1
        prev_task, prev_status, prev_ts = task_id, status_to, ts
    dwell_by_status = sorted(
        [{"status": s, "avgHours": round(dwell_sums[s] / dwell_counts[s], 1), "transitions": dwell_counts[s]} for s in dwell_counts],
        key=lambda x: x["avgHours"], reverse=True,
    )[:10]

    # Slowest task types (avg cycle among completed in range).
    comp_q = db.query(Task.task_type, Task.created_at, Task.completed_at).filter(
        Task.is_deleted.is_(False), Task.status == TaskStatus.COMPLETED,
        Task.completed_at.isnot(None), Task.completed_at >= _utc_bound(start_dt), Task.completed_at < _utc_bound(end_exclusive),
    )
    comp_rows = _task_dept(comp_q, department).yield_per(5000)  # round 11: no silent row cap
    type_sums = defaultdict(float)
    type_counts = defaultdict(int)
    for ttype, c, done in comp_rows:
        h = _hours_between(c, done)
        if h is not None and h >= 0:
            key = ttype or "task"
            type_sums[key] += h
            type_counts[key] += 1
    slowest_types = sorted(
        [{"type": t, "avgCycleHours": round(type_sums[t] / type_counts[t], 1), "count": type_counts[t]} for t in type_counts],
        key=lambda x: x["avgCycleHours"], reverse=True,
    )[:8]

    # Rework / rejection rate.
    created_total = int(_task_dept(
        db.query(func.count(Task.id)).filter(Task.is_deleted.is_(False), Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive)),
        department,
    ).scalar() or 0)
    rework = int(_task_dept(
        db.query(func.count(Task.id)).filter(
            Task.is_deleted.is_(False), Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive),
            Task.status.in_((TaskStatus.NEED_IMPROVEMENT, TaskStatus.REJECTED)),
        ),
        department,
    ).scalar() or 0)
    rework_rate = round((rework / created_total) * 100.0, 1) if created_total else 0.0

    return {
        "success": True,
        "agingBacklog": aging_backlog,
        "openTotal": open_total,
        "overdue": overdue,
        "dwellByStatus": dwell_by_status,
        "slowestTypes": slowest_types,
        "reworkRate": rework_rate,
    }


@router.get("/tasks/ai-impact")
def tasks_ai_impact(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """User-level correlation between AI usage and task productivity. NOT causal, NOT per-task."""
    start_dt, end_exclusive, _ps, _pe, days = _resolve_period(start, end)

    # AI-active users = owned a generation or a ChatGPT conversation in the window.
    gen_owner_rows = (
        db.query(func.distinct(GenerationRecord.owner_user_id))
        .filter(GenerationRecord.archived_at.is_(None), GenerationRecord.owner_user_id.isnot(None),
                GenerationRecord.created_at >= _utc_bound(start_dt), GenerationRecord.created_at < _utc_bound(end_exclusive))
        .all()
    )
    cg_owner_rows = (
        db.query(func.distinct(ConversationRecord.owner_user_id))
        .filter(ConversationRecord.archived_at.is_(None), ConversationRecord.owner_user_id.isnot(None),
                ConversationRecord.provider == CHATGPT_PROVIDER,
                ConversationRecord.created_at >= _utc_bound(start_dt), ConversationRecord.created_at < _utc_bound(end_exclusive))
        .all()
    )
    ai_users = {r[0] for r in gen_owner_rows} | {r[0] for r in cg_owner_rows}

    # Tasks created in window, attributed to creator.
    task_q = db.query(Task.creator_id, Task.to_department, Task.status, Task.created_at, Task.completed_at).filter(
        Task.is_deleted.is_(False), Task.creator_id.isnot(None),
        Task.created_at >= _utc_bound(start_dt), Task.created_at < _utc_bound(end_exclusive),
    )
    task_rows = _task_dept(task_q, department).limit(TASK_FETCH_CAP).all()

    def new_cohort():
        return {"users": set(), "tasks": 0, "completed": 0, "cycle_hours": []}

    cohorts = {"ai": new_cohort(), "non": new_cohort()}
    dept_stats = defaultdict(lambda: {"ai_users": set(), "users": set(), "completed": 0})

    for creator_id, dept, status, created, completed in task_rows:
        key = "ai" if creator_id in ai_users else "non"
        c = cohorts[key]
        c["users"].add(creator_id)
        c["tasks"] += 1
        is_done = status == TaskStatus.COMPLETED
        if is_done:
            c["completed"] += 1
            h = _hours_between(created, completed)
            if h is not None and h >= 0:
                c["cycle_hours"].append(h)
        d = dept_stats[dept or "Unassigned"]
        d["users"].add(creator_id)
        if creator_id in ai_users:
            d["ai_users"].add(creator_id)
        if is_done:
            d["completed"] += 1

    def summarize(c):
        n = len(c["users"])
        return {
            "users": n,
            "tasks": c["tasks"],
            "completed": c["completed"],
            "completedPerUser": round(c["completed"] / n, 2) if n else 0.0,
            "completionRate": round((c["completed"] / c["tasks"]) * 100.0, 1) if c["tasks"] else 0.0,
            "avgCycleHours": round(sum(c["cycle_hours"]) / len(c["cycle_hours"]), 1) if c["cycle_hours"] else 0.0,
        }

    ai_s = summarize(cohorts["ai"])
    non_s = summarize(cohorts["non"])

    def delta_pct(a, b):
        if not b:
            return None
        return round(((a - b) / b) * 100.0, 1)

    throughput_delta = delta_pct(ai_s["completedPerUser"], non_s["completedPerUser"])
    # For cycle time, lower is better — express as % faster.
    cycle_delta = None
    if non_s["avgCycleHours"] and ai_s["avgCycleHours"]:
        cycle_delta = round(((non_s["avgCycleHours"] - ai_s["avgCycleHours"]) / non_s["avgCycleHours"]) * 100.0, 1)

    dept_scatter = []
    for dept, d in dept_stats.items():
        n = len(d["users"])
        if n < 1:
            continue
        dept_scatter.append({
            "department": dept,
            "aiAdoptionPct": round((len(d["ai_users"]) / n) * 100.0, 1),
            "completedPerUser": round(d["completed"] / n, 2),
            "users": n,
        })
    dept_scatter.sort(key=lambda x: x["users"], reverse=True)

    return {
        "success": True,
        "period": {"days": days},
        "cohorts": {"aiActive": ai_s, "nonAI": non_s},
        "deltas": {"throughputPct": throughput_delta, "cycleFasterPct": cycle_delta},
        "departmentScatter": dept_scatter[:20],
        "caveat": "User-level correlation, not causation. No task-to-AI link exists; attribution is by task creator.",
    }


# ---------------------------------------------------------------------------
# AI Recommendations
#   A transparent, rules-based engine over the real aggregates. Every card
#   carries evidence + a heuristic confidence (data volume x effect size).
#   No causation is claimed; acceptance/outcome tracking is future architecture.
# ---------------------------------------------------------------------------
def _confidence(sample_size: float, effect: float):
    effect = max(0.0, min(1.0, effect))
    volume = min(45.0, 15.0 * math.log10(max(sample_size, 0) + 1))
    eff = min(45.0, effect * 45.0)
    score = int(max(0, min(99, round(10 + volume + eff))))
    band = "High" if score >= 75 else "Medium" if score >= 50 else "Low"
    return score, band


def _rec(rid, rtype, title, action, reason, evidence, impact, sample, effect, targets, priority=2):
    conf, band = _confidence(sample, effect)
    return {
        "id": rid, "type": rtype, "title": title, "action": action,
        "reason": reason, "evidence": evidence, "expectedImpact": impact,
        "confidence": conf, "confidenceBand": band, "targets": targets, "priority": priority,
    }


@router.get("/recommendations")
def recommendations(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    start_dt, end_exclusive, _ps, _pe, days = _resolve_period(start, end)
    period_days = max(days, 1)
    total_weeks = max((period_days + 6) // 7, 1)
    recs = []

    # ---- Cost + Tool: per-provider efficiency ----
    prov_rows = (
        _gen_query(db, start_dt, end_exclusive, department)
        .with_entities(
            GenerationRecord.provider,
            func.count(GenerationRecord.id),
            func.sum(_SUCCESS_CASE),
            func.coalesce(func.sum(GenerationRecord.credits_burned), 0),
        )
        .group_by(GenerationRecord.provider)
        .all()
    )
    tools = []
    total_credits = 0.0
    total_success_credits = 0.0
    for prov, cnt, succ, cred in prov_rows:
        cnt = int(cnt); succ = int(succ or 0); cred = float(cred or 0)
        total_credits += cred
        sr = round((succ / cnt) * 100.0, 1) if cnt else 0.0
        cpo = round(cred / succ, 2) if succ else 0.0
        tools.append({"tool": prov or "unknown", "gens": cnt, "successRate": sr, "costPerOutput": cpo})
    tools.sort(key=lambda t: t["gens"], reverse=True)

    if len(tools) >= 2:
        # best value = high success, low cost/output (min cost among those with decent success & volume)
        eligible = [t for t in tools if t["gens"] >= 10]
        if eligible:
            best = min(eligible, key=lambda t: (t["costPerOutput"] if t["costPerOutput"] else 1e9, -t["successRate"]))
            worst = max(eligible, key=lambda t: (t["costPerOutput"] if t["costPerOutput"] else 0, -t["successRate"]))
            if best["tool"] != worst["tool"] and worst["costPerOutput"] > best["costPerOutput"] * 1.3:
                gap = (worst["costPerOutput"] - best["costPerOutput"]) / worst["costPerOutput"] if worst["costPerOutput"] else 0
                recs.append(_rec(
                    "tool-standardise", "Tool",
                    f"Route more routine work to {best['tool'].title()}",
                    f"Standardise routine generations on {best['tool'].title()} where suitable.",
                    [
                        f"{best['tool'].title()}: {best['successRate']}% success at {best['costPerOutput']} credits/output",
                        f"{worst['tool'].title()}: {worst['successRate']}% success at {worst['costPerOutput']} credits/output",
                    ],
                    {"bestTool": best["tool"], "bestCostPerOutput": best["costPerOutput"], "worstTool": worst["tool"], "worstCostPerOutput": worst["costPerOutput"]},
                    "Medium", best["gens"], gap, "All AI users", priority=2,
                ))

    # ---- Cost: wasted-credit reliability ----
    success_credits = float(
        _gen_query(db, start_dt, end_exclusive, department)
        .with_entities(func.coalesce(func.sum(GenerationRecord.credits_burned), 0))
        .filter(GenerationRecord.capture_status.in_(SUCCESS_STATUSES))
        .scalar() or 0
    )
    wasted = max(total_credits - success_credits, 0.0)
    wasted_pct = (wasted / total_credits) if total_credits else 0.0
    gens_total = _count(_gen_query(db, start_dt, end_exclusive, department))
    if total_credits > 0 and wasted_pct > 0.10:
        recs.append(_rec(
            "cost-waste", "Cost",
            f"Recover {round(wasted_pct * 100, 1)}% of AI spend lost to failed generations",
            "Prioritise reliability fixes on the highest-failure workflows and models.",
            [
                f"{round(wasted, 0):.0f} credits ({round(wasted_pct * 100, 1)}%) were spent on generations that did not succeed",
                f"Total spend in period: {round(total_credits, 0):.0f} credits",
            ],
            {"wastedCredits": round(wasted, 2), "wastedPct": round(wasted_pct * 100, 1), "totalCredits": round(total_credits, 2)},
            "High", gens_total, wasted_pct, "Platform / tool owners", priority=1,
        ))

    # ---- Model routing (success by model) ----
    # Same object in SELECT and GROUP BY to avoid Postgres GroupingError.
    model_label_expr = func.coalesce(func.nullif(GenerationRecord.model_label, ""), "Unknown")
    model_rows = (
        _gen_prompt_query(db, start_dt, end_exclusive, department)
        .with_entities(
            model_label_expr,
            func.count(GenerationRecord.id),
            func.sum(_SUCCESS_CASE),
        )
        .group_by(model_label_expr)
        .all()
    )
    models = [
        {"model": m, "gens": int(c), "successRate": round((int(s or 0) / int(c)) * 100.0, 1) if c else 0.0}
        for m, c, s in model_rows if int(c) >= 10 and m and m != "Unknown"
    ]
    if len(models) >= 2:
        best_m = max(models, key=lambda x: x["successRate"])
        worst_m = min(models, key=lambda x: x["successRate"])
        if best_m["model"] != worst_m["model"] and (best_m["successRate"] - worst_m["successRate"]) >= 10:
            eff = (best_m["successRate"] - worst_m["successRate"]) / 100.0
            recs.append(_rec(
                "model-routing", "Tool",
                f"Prefer {best_m['model']} for higher success",
                f"Guide users toward {best_m['model']} where the use case fits.",
                [
                    f"{best_m['model']}: {best_m['successRate']}% success ({best_m['gens']} prompts)",
                    f"{worst_m['model']}: {worst_m['successRate']}% success ({worst_m['gens']} prompts)",
                ],
                {"bestModel": best_m["model"], "bestSuccess": best_m["successRate"], "worstModel": worst_m["model"], "worstSuccess": worst_m["successRate"]},
                "Medium", best_m["gens"], eff, "All AI users", priority=3,
            ))

    # ---- Golden prompt promotion (compact) ----
    g_q = (
        db.query(GenerationRecord.prompt_text, GenerationRecord.capture_status, GenerationRecord.owner_user_id, User.department)
        .join(User, GenerationRecord.owner_user_id == User.id)
        .filter(
            GenerationRecord.archived_at.is_(None), GenerationRecord.created_at >= _utc_bound(start_dt),
            GenerationRecord.created_at < _utc_bound(end_exclusive),
            GenerationRecord.prompt_text.isnot(None), GenerationRecord.prompt_text != "",
        )
    )
    if department and department != "all":
        g_q = g_q.filter(User.department == department)
    g_rows = g_q.order_by(GenerationRecord.created_at.asc()).limit(12000).all()
    g_agg = {}
    for ptext, status, owner, dept in g_rows:
        norm = _norm_prompt(ptext)
        if not norm:
            continue
        a = g_agg.get(norm)
        if a is None:
            a = {"uses": 0, "success": 0, "depts": Counter(), "sample": (ptext or "")[:200]}
            g_agg[norm] = a
        a["uses"] += 1
        if status in SUCCESS_STATUSES:
            a["success"] += 1
        a["depts"][dept or "Unassigned"] += 1
    golden = []
    for a in g_agg.values():
        if a["uses"] >= 3 and (a["success"] / a["uses"]) >= 0.8:
            golden.append({"uses": a["uses"], "successRate": round(a["success"] / a["uses"] * 100.0, 1),
                           "dept": a["depts"].most_common(1)[0][0], "sample": a["sample"]})
    golden.sort(key=lambda x: x["uses"] * x["successRate"], reverse=True)
    for i, g in enumerate(golden[:2], start=1):
        recs.append(_rec(
            f"prompt-golden-{i}", "Prompt",
            f"Promote a proven prompt to {g['dept']}",
            "Publish this golden prompt to the shared library and route the team to it.",
            [
                f"{g['successRate']}% success across {g['uses']} uses",
                f"Most used by {g['dept']}",
                f"Prompt: \"{g['sample'][:120]}{'…' if len(g['sample']) > 120 else ''}\"",
            ],
            {"uses": g["uses"], "successRate": g["successRate"], "topDepartment": g["dept"]},
            "Medium", g["uses"], g["successRate"] / 100.0, g["dept"], priority=2,
        ))

    # ---- Department adoption gap ----
    head_rows = (
        db.query(User.department, func.count(User.id))
        .filter(User.is_deleted.is_(False), User.department.isnot(None), User.department != "")
        .group_by(User.department).all()
    )
    headcount = {d: int(c) for d, c in head_rows}
    ai_dept_rows = (
        db.query(User.department, func.count(func.distinct(User.id)))
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(User.is_deleted.is_(False), User.department.isnot(None),
                GenerationRecord.archived_at.is_(None),
                GenerationRecord.created_at >= _utc_bound(start_dt), GenerationRecord.created_at < _utc_bound(end_exclusive))
        .group_by(User.department).all()
    )
    ai_by_dept = {d: int(c) for d, c in ai_dept_rows}
    total_head = sum(headcount.values())
    total_ai = sum(ai_by_dept.get(d, 0) for d in headcount)
    org_avg = (total_ai / total_head) if total_head else 0.0
    dept_gaps = []
    for d, hc in headcount.items():
        if hc < 3:
            continue
        adopt = ai_by_dept.get(d, 0) / hc
        if org_avg > 0 and adopt < org_avg * 0.6:
            dept_gaps.append({"dept": d, "adoptPct": round(adopt * 100, 1), "headcount": hc, "gap": (org_avg - adopt) / org_avg})
    dept_gaps.sort(key=lambda x: x["gap"], reverse=True)
    for i, dg in enumerate(dept_gaps[:2], start=1):
        recs.append(_rec(
            f"dept-adoption-{i}", "Department",
            f"Run an AI enablement drive in {dg['dept']}",
            f"Targeted onboarding + champion support for {dg['dept']}.",
            [
                f"{dg['dept']} AI adoption is {dg['adoptPct']}% vs org average {round(org_avg * 100, 1)}%",
                f"{dg['headcount']} people in the department",
                "AI-active users show higher task throughput (correlation)",
            ],
            {"adoptionPct": dg["adoptPct"], "orgAvgPct": round(org_avg * 100, 1), "headcount": dg["headcount"]},
            "High", dg["headcount"], dg["gap"], dg["dept"], priority=1,
        ))

    # ---- Maturity-derived: users + training ----
    mg = (
        db.query(User.id, User.name, User.department,
                 func.count(GenerationRecord.id), func.sum(_SUCCESS_CASE),
                 func.count(func.distinct(GenerationRecord.provider)))
        .join(GenerationRecord, GenerationRecord.owner_user_id == User.id)
        .filter(User.is_deleted.is_(False), GenerationRecord.archived_at.is_(None),
                GenerationRecord.created_at >= _utc_bound(start_dt), GenerationRecord.created_at < _utc_bound(end_exclusive))
    )
    if department and department != "all":
        mg = mg.filter(User.department == department)
    mg = mg.group_by(User.id, User.name, User.department).order_by(func.count(GenerationRecord.id).desc()).limit(200).all()
    cand_ids = [r[0] for r in mg]
    act_days = defaultdict(set)
    act_weeks = defaultdict(set)
    if cand_ids:
        for uid, d in (
            db.query(UserActivity.user_id, UserActivity.date)
            .filter(UserActivity.user_id.in_(cand_ids), UserActivity.date >= start_dt.date(),
                    UserActivity.date <= (end_exclusive - timedelta(days=1)).date(), _ACTIVE_ROW).all()
        ):
            act_days[uid].add(d); act_weeks[uid].add(d.isocalendar()[1])
    cg_map = {}
    if cand_ids:
        cg_map = {uid: int(c) for uid, c in (
            db.query(ConversationRecord.owner_user_id, func.count(ConversationRecord.id))
            .filter(ConversationRecord.owner_user_id.in_(cand_ids), ConversationRecord.archived_at.is_(None),
                    ConversationRecord.provider == CHATGPT_PROVIDER,
                    ConversationRecord.created_at >= _utc_bound(start_dt), ConversationRecord.created_at < _utc_bound(end_exclusive))
            .group_by(ConversationRecord.owner_user_id).all()
        )}

    champions = 0
    explorers_near = 0
    single_tool = []
    low_success = []
    gens_list = []
    for uid, name, dept, gens, succ, providers in mg:
        gens = int(gens); succ = int(succ or 0); providers = int(providers)
        gens_list.append(gens)
        adays = len(act_days.get(uid, ()))
        aweeks = len(act_weeks.get(uid, ()))
        tool_count = providers + (1 if cg_map.get(uid, 0) > 0 else 0)
        sr = (succ / gens) * 100.0 if gens else 0.0
        freq = min(100.0, (adays / period_days) * 100.0)
        volume = min(100.0, (gens ** 0.6) * 8.0)
        diversity = _diversity_score(tool_count)
        consistency = min(100.0, (aweeks / total_weeks) * 100.0)
        score = 0.25 * freq + 0.20 * volume + 0.15 * diversity + 0.20 * sr + 0.20 * consistency
        if score >= 75:
            champions += 1
        elif 40 <= score < 50:
            explorers_near += 1
        if tool_count <= 1 and gens >= 10:
            single_tool.append((name, dept))
        if gens >= 5 and sr < 60:
            low_success.append((name, dept))

    cand_n = len(mg)
    if champions >= 2:
        recs.append(_rec(
            "user-mentors", "User",
            f"Deploy {champions} AI Champions as mentors",
            "Stand up a champions/mentor program pairing them with lower-maturity teams.",
            [f"{champions} users score in the AI Champion band (75+)", "Champions concentrate proven, high-success usage"],
            {"champions": champions, "candidatePool": cand_n},
            "High", champions, min(1.0, champions / 10.0), f"{champions} champions", priority=2,
        ))
    if len(single_tool) >= 3:
        names = ", ".join(n for n, _d in single_tool[:3])
        recs.append(_rec(
            "user-second-tool", "User",
            f"Introduce a second AI tool to {len(single_tool)} single-tool power users",
            "Cross-introduce complementary tools (e.g. ChatGPT to Kling-only users) to broaden fluency.",
            [f"{len(single_tool)} high-volume users rely on a single tool", f"Examples: {names}"],
            {"count": len(single_tool)},
            "Medium", len(single_tool), min(1.0, len(single_tool) / (cand_n or 1)), f"{len(single_tool)} users", priority=3,
        ))
    if len(low_success) >= 3:
        names = ", ".join(n for n, _d in low_success[:3])
        recs.append(_rec(
            "training-prompt", "Training",
            f"Prompt-craft training for {len(low_success)} active users",
            "Run a targeted prompt-engineering cohort for active users with low output success.",
            [f"{len(low_success)} active users have <60% prompt success", f"Examples: {names}", "Surface Golden Prompts in-product to reinforce"],
            {"count": len(low_success)},
            "Medium", len(low_success), min(1.0, len(low_success) / (cand_n or 1)), f"{len(low_success)} users", priority=2,
        ))
    if explorers_near >= 3:
        recs.append(_rec(
            "training-explorers", "Training",
            f"Coach {explorers_near} Explorers toward Practitioner",
            "Targeted coaching on their weakest maturity component to advance a level.",
            [f"{explorers_near} users sit just below the Practitioner threshold", "Small, focused coaching yields a level jump"],
            {"count": explorers_near},
            "Low", explorers_near, min(1.0, explorers_near / (cand_n or 1)), f"{explorers_near} users", priority=3,
        ))

    # ---- Churn re-engagement ----
    today = _local_today()
    last_rows = (
        db.query(UserActivity.user_id, func.max(UserActivity.date))
        .join(User, UserActivity.user_id == User.id)
        .filter(User.is_deleted.is_(False), _ACTIVE_ROW)
    )
    if department and department != "all":
        last_rows = last_rows.filter(User.department == department)
    last_rows = last_rows.group_by(UserActivity.user_id).all()
    churn = sum(1 for _uid, last_d in last_rows if last_d and (today - timedelta(days=90)) <= last_d <= (today - timedelta(days=15)))
    if churn >= 3:
        recs.append(_rec(
            "user-reengage", "User",
            f"Re-engage {churn} users who have gone quiet",
            "Launch a win-back nudge to users active in the last 90 days but not the last 15.",
            [f"{churn} previously-active users have no activity in 15–90 days", "Reactivation is cheaper than new adoption"],
            {"churnRisk": churn},
            "Medium", churn, min(1.0, churn / 20.0), f"{churn} users", priority=2,
        ))

    # Sort by (priority asc, confidence desc)
    recs.sort(key=lambda r: (r["priority"], -r["confidence"]))
    if type and type.lower() != "all":
        recs = [r for r in recs if r["type"].lower() == type.lower()]

    by_type = Counter(r["type"] for r in recs)
    summary = {
        "total": len(recs),
        "highConfidence": sum(1 for r in recs if r["confidenceBand"] == "High"),
        "byType": [{"type": t, "count": c} for t, c in by_type.items()],
    }
    return {"success": True, "recommendations": recs, "summary": summary,
            "note": "Evidence-based suggestions from real aggregates. Confidence is heuristic (data volume x effect size), not statistical. Acceptance/outcome tracking is future architecture."}


# ---------------------------------------------------------------------------
# Downloadable executive workbook (multi-sheet .xlsx)
# ---------------------------------------------------------------------------
@router.get("/chatgpt/account-usage.xlsx")
def chatgpt_account_usage_xlsx(
    start: Optional[str] = Query(None, description="First day (YYYY-MM-DD, IST)."),
    end: Optional[str] = Query(None, description="Last day (YYYY-MM-DD, IST). Defaults to start."),
    account: Optional[str] = Query(None, description="ChatGPT tool credential id, or 'all'."),
    department: Optional[str] = Query(None),
    user: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """Which people used each ChatGPT account (login) in a period, and how much:
    a Summary (account -> person), a Daily breakdown, and every prompt."""
    from utils.ai_report.chatgpt_accounts import build_account_usage, render_account_usage

    end_date = _parse_date(end) or _parse_date(start) or _local_today()
    start_date = _parse_date(start) or end_date
    account_id = _report_account_id(account)
    if account_id:
        tool_slug = (
            db.query(ITPortalTool.slug)
            .join(ITPortalToolCredential, ITPortalToolCredential.tool_id == ITPortalTool.id)
            .filter(ITPortalToolCredential.id == account_id)
            .scalar()
        )
        if (tool_slug or "").lower() not in ("chat-gpt", "chatgpt", "gpt"):
            raise HTTPException(status_code=400, detail="The selected account is not a ChatGPT account. Pick a ChatGPT account (or All accounts).")

    try:
        data = build_account_usage(
            db, start=start_date, end=end_date, account_id=account_id,
            department=department, user_id=user,
        )
    except ValueError as exc:  # round 9 (PERF-B5-05): period too long
        raise HTTPException(status_code=400, detail=str(exc))
    db.close()
    content, mimetype, filename = render_account_usage(data)
    return Response(
        content=content,
        media_type=mimetype,
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.get("/ai-workbook.xlsx")
def ai_workbook_xlsx(
    start: Optional[str] = Query(None, description="Window start date (YYYY-MM-DD)."),
    end: Optional[str] = Query(None, description="Window end date (YYYY-MM-DD)."),
    ref: Optional[str] = Query(None, description="Cycle end date (YYYY-MM-DD); used only when start/end are omitted. Defaults to today."),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    """
    Generate and stream the seven-sheet AI Tool Usage workbook (Read Me,
    Dashboard, Overview, Tool Master, Employee Summary, ChatGPT + Kling logs).

    Reporting window: pass ``start`` and ``end`` for a custom range; otherwise a
    rolling 15-day cycle ending on ``ref`` (default today) is used.

    Fully server-rendered from live data — no template file, no manual editing.
    """
    from utils.ai_report import render_ai_workbook
    from utils.ai_report.dataset import build_dataset

    # Split deliberately rather than calling build_ai_workbook(db, ...): that
    # helper does the DB read pass AND the openpyxl render behind one call, so
    # the connection stayed checked out for the whole serialization of a
    # seven-sheet workbook. build_dataset returns plain dataclasses, so the
    # session can go back before any rendering starts.
    # Round 11 (BUG-R11-B5-06): the same year guard as every other report (year 0001 / 9999
    # overflowed in the cycle arithmetic -> 500), and the default cycle ends on TODAY IN INDIA,
    # not on the server's UTC date.
    from utils.usage_intelligence.service import bounded_year

    start_date, end_date = bounded_year(_parse_date(start)), bounded_year(_parse_date(end))
    ref_date = bounded_year(_parse_date(ref)) or (datetime.utcnow() + timedelta(minutes=330)).date()
    dataset = build_dataset(
        db,
        start=start_date,
        end=end_date,
        ref_date=ref_date,
    )
    db.close()

    data, mimetype, filename = render_ai_workbook(dataset)
    return Response(
        content=data,
        media_type=mimetype,
        headers={"Content-Disposition": content_disposition(filename)},
    )
