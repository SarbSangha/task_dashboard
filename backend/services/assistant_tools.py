"""Read-only tools the RMW AI assistant (routers/assistant_router.py) can call.

Every tool answers for one signed-in user and enforces that user's access:
tool accounts are all company accounts for an admin and only the accounts
assigned to the user otherwise; spend and purchases need the Usage & Spend
("credit_report") grant; tasks are the user's own. Each call opens its own
short-lived database session and closes it, so a slow model reply never holds
a pooled connection.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Optional
from urllib.parse import quote

from sqlalchemy import or_
from sqlalchemy.orm import defer, load_only

from database_config import OperationalSessionLocal
from models_new import ITPortalTool, ITPortalToolCredential, ParticipantRole, Task, TaskParticipant
from utils.tool_renewal_service import (
    NO_COST_TYPES,
    NOT_PURCHASED,
    calculate_renewal_status,
    credit_usage,
    get_current_rate,
    normalize_renewal_type,
    plan_label,
    process_auto_renewal,
)

IST = timedelta(minutes=330)
# The filters of this request's last spend lookup, so the chat answer can offer
# the same data as an Excel download (Usage & Spend export). Set per request.
SPEND_EXPORT: ContextVar = ContextVar("assistant_spend_export", default=None)
WIDEST_PERIOD_DAYS = 399
MAX_RESULT_CHARS = 24_000
OPEN_TASK_STATUSES = ("pending", "forwarded", "assigned", "in_progress", "submitted", "under_review", "need_improvement")


@dataclass(frozen=True)
class AssistantUser:
    """What the tools need to know about the signed-in user, read once before
    the request's own database session is released."""
    id: int
    name: str
    is_admin: bool
    can_see_spend: bool


def today_ist() -> date:
    return (datetime.utcnow() + IST).date()


class ToolInputError(ValueError):
    """Bad tool input: returned to the model as an error result, not raised to the user."""


def _parse_day(value, name: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        raise ToolInputError(f"{name} must be a date in YYYY-MM-DD format")


def _period(args: dict) -> tuple:
    end = _parse_day(args.get("end"), "end") or today_ist()
    start = _parse_day(args.get("start"), "start") or end - timedelta(days=29)
    if start > end:
        raise ToolInputError("start must be on or before end")
    if (end - start).days > 400:
        raise ToolInputError("the period can be at most about 13 months")
    return start, end


def _weekday(value) -> Optional[str]:
    """"2026-11-09" -> "Monday"; None for anything that isn't a date."""
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").strftime("%A")
    except (TypeError, ValueError):
        return None


def calendar_note(today: date, days: int = 21) -> str:
    """The last `days` days with their weekdays, for the system prompt."""
    return ", ".join(f"{d:%a} {d.day} {d:%b}" for d in (today - timedelta(days=i) for i in range(days)))


def _note_export(start_iso: str, end_iso: str, **filters) -> None:
    """Remember this lookup for the answer's Excel download. An answer built
    from several lookups (one per day of a week, say) downloads all of them:
    the period stretches over every lookup, and a filter stays only while
    every lookup used the same value."""
    user_name = filters.pop("user_name", None)
    prev = SPEND_EXPORT.get()
    if prev:
        start_iso, end_iso = min(prev["start"], start_iso), max(prev["end"], end_iso)
        filters = {k: (v if prev.get(k) == v else None) for k, v in filters.items()}
        if filters["user"] is None:
            user_name = None
    label = ", ".join(x for x in (user_name, filters["tool"], filters["client"]) if x) or "All usage"
    SPEND_EXPORT.set({"start": start_iso, "end": end_iso, **filters, "excludeTestAccounts": False, "label": label})


def _clean_tool(value) -> Optional[str]:
    text = (value or "").strip() if isinstance(value, str) else ""
    return None if text.lower() in ("", "all", "any") else text


# ── Tool accounts: credits and renewals ──────────────────────────────────


_ACCOUNT_COLUMNS = (
    ITPortalToolCredential.id, ITPortalToolCredential.tool_id, ITPortalToolCredential.scope,
    ITPortalToolCredential.user_id, ITPortalToolCredential.linked_credential_id,
    ITPortalToolCredential.renewal_type, ITPortalToolCredential.renewal_date,
    ITPortalToolCredential.purchase_date, ITPortalToolCredential.auto_renew,
    ITPortalToolCredential.credit_enabled, ITPortalToolCredential.credit_reset,
    ITPortalToolCredential.tool_cost, ITPortalToolCredential.is_active,
)


def _visible_accounts(db, user: AssistantUser, tool: Optional[str]) -> list:
    """Active company accounts the user may see, as detached plain objects."""
    query = (
        db.query(ITPortalToolCredential, ITPortalTool.name, ITPortalTool.slug)
        .options(load_only(*_ACCOUNT_COLUMNS))     # never the encrypted login columns
        .join(ITPortalTool, ITPortalToolCredential.tool_id == ITPortalTool.id)
        .filter(ITPortalToolCredential.scope == "company", ITPortalToolCredential.is_active.is_(True))
    )
    if not user.is_admin:
        seats = (
            db.query(ITPortalToolCredential.linked_credential_id)
            .filter(
                ITPortalToolCredential.scope == "user",
                ITPortalToolCredential.user_id == user.id,
                ITPortalToolCredential.is_active.is_(True),
                ITPortalToolCredential.linked_credential_id.isnot(None),
            )
        )
        query = query.filter(ITPortalToolCredential.id.in_(seats))
    out = []
    for cred, tool_name, slug in query.all():
        if tool and tool.lower() not in {(tool_name or "").lower(), (slug or "").lower()}:
            continue
        # A detached copy: rolling an auto-renewal forward below must never be written back.
        out.append((SimpleNamespace(**{c.key: getattr(cred, c.key) for c in _ACCOUNT_COLUMNS}), tool_name))
    return out


def _account_label(display, account_id: int, tool_name: str) -> str:
    return display.account_label(account_id, tool_name) if display is not None else f"{tool_name} #{account_id}"


def _account_rows(user: AssistantUser, tool: Optional[str]) -> list:
    from utils.credit_report.display import DisplayConfig
    from utils.credit_report.facts import load_account_logins

    db = OperationalSessionLocal()
    try:
        display = DisplayConfig.load()
        display.account_logins = load_account_logins(db)
        today = datetime.utcnow().date()
        visible = _visible_accounts(db, user, tool)
        from utils.tool_balance import safe_latest_balances, serialize_snapshot
        live = safe_latest_balances(db, [cred.id for cred, _name in visible])
        rows = []
        for cred, tool_name in visible:
            # The IT Tools page rolls passed auto-renewals forward lazily; do the
            # same here, in memory only, so dates and credit periods are current.
            process_auto_renewal(db, cred, today)
            plan = normalize_renewal_type(cred.renewal_type)
            rate = get_current_rate(db, cred.id) if cred.credit_enabled else None
            usage = credit_usage(db, cred, rate=rate, today=today) if rate is not None else None
            total = float(rate.package_credits) if rate is not None and rate.package_credits is not None else None
            status = calculate_renewal_status(cred, usage["remaining"] if usage else None, today=today, total_credits=total)
            rows.append({
                "tool": tool_name,
                "account": _account_label(display, cred.id, tool_name),
                "plan": plan_label(plan),
                "autoRenew": bool(cred.auto_renew) if plan not in NO_COST_TYPES else False,
                "costRupees": float(cred.tool_cost) if cred.tool_cost is not None and plan not in NO_COST_TYPES else None,
                "purchaseDate": cred.purchase_date.isoformat() if cred.purchase_date and plan != NOT_PURCHASED else None,
                "renewalDate": cred.renewal_date.isoformat() if cred.renewal_date else None,
                "daysToRenewal": status.get("daysLeft"),
                "status": status.get("status"),
                "credits": None if usage is None else {
                    "total": usage["total"],
                    "used": round(usage["used"], 2),
                    "left": round(usage["remaining"], 2),
                    "periodStart": usage["periodStart"].isoformat() if usage["periodStart"] else None,
                    "resetsOn": usage["resetsOn"].isoformat() if usage["resetsOn"] else None,
                },
                "creditsTracked": bool(cred.credit_enabled) and plan != NOT_PURCHASED,
                # What the tool itself last reported (Kling's Credit Details); prefer it over "credits".
                "liveBalance": serialize_snapshot(live.get(cred.id)),
            })
        rows.sort(key=lambda r: (r["tool"].lower(), r["account"].lower()))
        return rows
    finally:
        db.rollback()
        db.close()


def get_tool_credits(user: AssistantUser, args: dict) -> dict:
    tool = _clean_tool(args.get("tool"))
    rows = _account_rows(user, tool)
    return {
        "scope": "all company accounts" if user.is_admin else "accounts assigned to you",
        "toolFilter": tool,
        "accounts": rows,
        "note": None if rows else ("No matching active account" + ("" if user.is_admin else " is assigned to you") + "."),
    }


def get_renewals(user: AssistantUser, args: dict) -> dict:
    try:
        within = int(args.get("within_days", 30))
    except (TypeError, ValueError):
        raise ToolInputError("within_days must be a whole number")
    within = max(0, min(within, 366))
    tool = _clean_tool(args.get("tool"))
    rows = _account_rows(user, tool)
    attention = {"renewal_required", "credits_exhausted", "due_soon", "renews_soon", "credits_low", "needs_setup"}
    picked = [
        r for r in rows
        if (r["daysToRenewal"] is not None and r["daysToRenewal"] <= within) or r["status"] in attention
    ]
    picked.sort(key=lambda r: (r["daysToRenewal"] if r["daysToRenewal"] is not None else 10_000))
    return {
        "scope": "all company accounts" if user.is_admin else "accounts assigned to you",
        "withinDays": within,
        "today": datetime.utcnow().date().isoformat(),
        "accounts": picked,
        "accountsChecked": len(rows),
    }


# ── Spend, outputs and purchases (Usage & Spend grant) ───────────────────


def _require_spend(user: AssistantUser):
    if not user.can_see_spend:
        raise PermissionError("This person does not have access to Usage & Spend, so spend and usage figures can't be shown.")


def _match_person(db, text: str) -> list:
    """People whose name, email or employee id matches what the user typed
    ("admin" finds "Administrator"). Active accounts win over deactivated ones
    (an old disabled "admin" login must not hide the real Administrator), then
    exact matches over partial ones."""
    from models_new import User

    needle = text.strip().lower()
    # Round 9 (SEC-B6-28): % and _ were wildcards ('%' matched everyone and listed
    # names + emails); they are literal now, and at least 2 real characters are needed.
    if len(needle.replace("%", "").replace("_", "").strip()) < 2:
        return []
    pattern = f"%{_like_literal(needle)}%"
    rows = (db.query(User).options(defer(User.avatar)).options(load_only(User.id, User.name, User.email, User.employee_id, User.is_active))
            .filter(or_(User.name.ilike(pattern, escape="\\"), User.email.ilike(pattern, escape="\\"),
                        User.employee_id.ilike(pattern, escape="\\")))
            .limit(20).all())
    rows = [u for u in rows if u.is_active] or rows
    exact = [u for u in rows if needle in {(u.name or "").lower(), (u.email or "").lower(), (u.employee_id or "").lower()}]
    return exact or rows


def _like_literal(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _match_client(db, text: str) -> list:
    """Client names (as the report stores them) matching what the user typed."""
    from models_new import GenerationClient
    from utils.credit_report.facts import NO_CLIENT

    needle = text.strip().lower()
    if needle in {"none", "no client", "without client", "unmapped"}:
        return [NO_CLIENT]
    names = [n for (n,) in db.query(GenerationClient.name)
             .filter(GenerationClient.name.ilike(f"%{_like_literal(needle)}%", escape="\\")).limit(20).all()]
    exact = [n for n in names if n.lower() == needle]
    return exact or names


BY_DAY_MAX_DAYS = 31
BY_DAY_PEOPLE = 3


def _by_day(db, start_iso: str, end_iso: str, *, department, user_id, tool, client, names: dict) -> list:
    """Each day of the period with its outputs, credits, spend and top people,
    from the same day groups the Usage & Spend page's Daily sheet sums (only
    charged outputs count, as there). Days with no usage are listed too, so
    the answer can say so instead of skipping them.

    Spend here is credit usage only (pay-per-use tools: credits x the
    account's rate), which belongs to its day. A plan-fee tool's rupees are a
    share of the whole period's fee, so they change with the period chosen
    and are left out of the daily figures."""
    from utils.credit_report.costing import PAY_PER_USE_TOOLS
    from utils.credit_report.facts import CHARGED, UNASSIGNED_USER_ID, ReportFilters, load_day_groups

    filters = ReportFilters.build(start=start_iso, end=end_iso, department=department, user_id=user_id,
                                  tool=tool, client=client, accounts=None, exclude_test_accounts=False)
    per_day: dict = {}
    for g in load_day_groups(db, filters):
        if g.charge_status != CHARGED or not g.day:
            continue
        person = per_day.setdefault(g.day, {}).setdefault(g.user_id, {"outputs": 0, "credits": 0.0, "rupees": 0.0,
                                                                      "clients": {}})
        person["outputs"] += g.rows
        if g.tool in PAY_PER_USE_TOOLS:
            person["credits"] += g.credits
            person["rupees"] += g.rupees
        person["clients"][g.client] = person["clients"].get(g.client, 0) + g.rows

    def name_of(uid):
        if uid in names:
            return names[uid]
        return filters.display.person_name(uid, None) or f"User {uid}"

    out = []
    day = date.fromisoformat(start_iso)
    while day <= date.fromisoformat(end_iso):
        people = per_day.get(day.isoformat(), {})
        ranked = sorted(people.items(), key=lambda kv: (-kv[1]["rupees"], -kv[1]["outputs"]))
        out.append({
            "date": day.isoformat(),
            "weekday": day.strftime("%A"),
            "outputs": sum(p["outputs"] for p in people.values()),
            "creditsUsed": round(sum(p["credits"] for p in people.values()), 2),
            "creditUsageRupees": round(sum(p["rupees"] for p in people.values()), 2),
            "activePeople": len([uid for uid in people if uid != UNASSIGNED_USER_ID]),
            # by credit usage spend; ties (e.g. plan-fee tools only) go to more outputs
            "topPeople": [
                {"name": name_of(uid), "outputs": p["outputs"], "creditsUsed": round(p["credits"], 2),
                 "creditUsageRupees": round(p["rupees"], 2),
                 "topClient": max(p["clients"].items(), key=lambda kv: kv[1])[0] if p["clients"] else None}
                for uid, p in ranked[:BY_DAY_PEOPLE]
            ],
        })
        day += timedelta(days=1)
    return out


def get_spend_report(user: AssistantUser, args: dict) -> dict:
    _require_spend(user)
    from utils.credit_report.live_cache import shared_build
    from utils.credit_report.live_sheet import build_live_sheet

    start, end = _period(args)
    tool = _clean_tool(args.get("tool"))
    department = _clean_tool(args.get("department"))
    person_text = _clean_tool(args.get("person"))
    client_text = _clean_tool(args.get("client"))
    start_iso, end_iso = start.isoformat(), end.isoformat()
    db = OperationalSessionLocal()
    try:
        person = None
        if person_text:
            people = _match_person(db, person_text)
            if not people:
                return {"error": f"No person in RMW Eye matches '{person_text}'."}
            if len(people) > 1:
                return {"needsChoice": "Several people match; ask which one is meant.",
                        "people": [{"name": u.name, "email": u.email} for u in people[:10]]}
            person = people[0]
        client = None
        if client_text:
            clients = _match_client(db, client_text)
            if not clients:
                return {"error": f"No client in RMW Eye matches '{client_text}'."}
            if len(clients) > 1:
                return {"needsChoice": "Several clients match; ask which one is meant.", "clients": clients[:15]}
            client = clients[0]
        user_id = person.id if person else None
        person_name = person.name if person else None

        def build(first_day: str):
            # Same cache key the Usage & Spend page uses, so a report it built a
            # moment ago is reused instead of rebuilt.
            key = (first_day, end_iso, department, user_id, tool, client, tuple(), None, None, False, 800)
            return shared_build(key, lambda: build_live_sheet(
                db, start=first_day, end=end_iso, department=department, user_id=user_id, tool=tool,
                client=client, log_limit=800,
            ))

        payload = build(start_iso)
        widened = False
        # "Which client does X work for" with no period named: the default 30
        # days can easily be empty, so look back as far as the report allows
        # rather than answer "nothing".
        if (user_id or client) and not args.get("start") and not (payload.get("kpis") or {}).get("totalGenerations"):
            start_iso = (end - timedelta(days=WIDEST_PERIOD_DAYS)).isoformat()
            payload = build(start_iso)
            widened = True
        by_day = None
        days = (end - date.fromisoformat(start_iso)).days + 1
        if 1 < days <= BY_DAY_MAX_DAYS:
            names = {u.get("userId"): u.get("userName") for u in (payload.get("sheets") or {}).get("users") or []}
            by_day = _by_day(db, start_iso, end_iso, department=department, user_id=user_id, tool=tool,
                             client=client, names=names)
    finally:
        db.rollback()
        db.close()
    _note_export(start_iso, end_iso, department=department, user=user_id, user_name=person_name,
                 tool=tool, client=client)
    k = payload.get("kpis", {})
    avgs = k.get("averages", {})
    sheets = payload.get("sheets", {})
    return {
        "period": payload.get("period", {}).get("label") or f"{start_iso} to {end_iso}",
        # Weekdays worked out here, not by the model (it guesses them wrong).
        "periodDays": {"start": f"{start_iso} ({_weekday(start_iso)})", "end": f"{end_iso} ({_weekday(end_iso)})"},
        "periodWidened": ("Nothing in the last 30 days, so this covers the last 13 months instead."
                          if widened else None),
        "filters": {"tool": tool, "department": department, "person": person_name, "client": client},
        # Every day of the period (up to a month), oldest first, with its top
        # people: answers "each day" questions in this one lookup.
        "byDay": by_day,
        "byDayNote": ("Daily spend is credit usage (Kling, HeyGen, Splice); plan fees of other tools are not split "
                      "by day.") if by_day else None,
        "totals": {
            "totalSpentRupees": k.get("totalSpendRupees"),
            "creditUsageRupees": k.get("payPerUseRupees"),
            "toolPlanFeesRupees": k.get("subscriptionRupees"),
            "unusedPlanFeesRupees": k.get("unusedSubscriptionRupees"),
            "previousPeriodRupees": k.get("prevTotalSpendRupees"),
            "changeVsPrevious": k.get("spendChangeText"),
            "outputs": k.get("totalGenerations"),
            "pendingOutputs": k.get("pendingGenerations"),
            "failedOutputs": k.get("failedGenerations"),
            "credits": k.get("totalCredits"),
            "activePeople": k.get("activeUsers"),
            "activeTools": k.get("activeTools"),
        },
        "averages": {
            "spendPerDay": avgs.get("spendPerDay"),
            "spendPerMonth": avgs.get("spendPerMonth"),
            "spendPerPerson": avgs.get("spendPerUser"),
            "spendPerOutput": avgs.get("spendPerOutput"),
            "outputsPerDay": avgs.get("generationsPerDay"),
        },
        "byTool": [
            {"tool": t.get("tool"), "outputs": t.get("generations"), "credits": t.get("credits"),
             "usageCostRupees": t.get("itemSpendRupees"), "planFeeRupees": t.get("subscriptionFeeRupees"),
             "totalRupees": t.get("totalSpendRupees"), "sharePct": t.get("sharePct"), "note": t.get("costNote") or None}
            for t in sorted(sheets.get("tools") or [], key=lambda t: -(t.get("totalSpendRupees") or 0))[:25]
        ],
        "byDepartment": [
            {"department": d.get("department"), "people": d.get("users"), "outputs": d.get("generations"),
             "spendRupees": d.get("spendRupees"), "topTool": d.get("topTool")}
            for d in (sheets.get("departments") or [])[:15]
        ],
        "topPeople": [
            {"name": u.get("userName"), "department": u.get("department"), "outputs": u.get("generations"),
             "spendRupees": u.get("spendRupees"), "topTool": u.get("topTool"), "topClient": u.get("topClient")}
            for u in sorted(sheets.get("users") or [], key=lambda u: -(u.get("spendRupees") or 0))[:10]
        ],
        "byClient": [
            {"client": c.get("client"), "people": c.get("users"), "topPerson": c.get("topUser"),
             "topTool": c.get("topTool"), "outputs": c.get("generations"), "credits": c.get("credits"),
             "spendRupees": c.get("spendRupees")}
            for c in sorted(sheets.get("clients") or [], key=lambda c: -(c.get("generations") or 0))[:20]
        ],
        # One person or one client asked about: the outputs themselves, newest
        # first, so "which client was X working for" has its answer.
        "outputs": [
            {"date": r.get("date"), "weekday": _weekday(r.get("date")), "time": r.get("time"),
             "person": r.get("userName"), "tool": r.get("tool"),
             "what": r.get("whatGenerated"), "client": r.get("client"), "task": r.get("task"),
             "credits": r.get("credits"), "spendRupees": r.get("spendRupees"),
             "link": f"rmw-output://{quote(str(r.get('tool') or ''))}/{r.get('recordId')}" if r.get("recordId") else None}
            for r in sorted(sheets.get("log") or [], key=lambda r: (r.get("date") or "", r.get("time") or ""),
                            reverse=True)[:40]
        ] if (user_id or client) else None,
    }


def get_tool_purchases(user: AssistantUser, args: dict) -> dict:
    _require_spend(user)
    from utils.credit_report.display import DisplayConfig
    from utils.credit_report.facts import load_account_logins
    from utils.credit_report.purchases import load_tool_purchases

    start, end = _period(args)
    db = OperationalSessionLocal()
    try:
        display = DisplayConfig.load()
        display.account_logins = load_account_logins(db)
        result = load_tool_purchases(db, start, end, tool=_clean_tool(args.get("tool")), display=display)
    finally:
        db.rollback()
        db.close()
    result["items"] = result["items"][:60]
    return result


# ── The user's own tasks ─────────────────────────────────────────────────


def get_my_tasks(user: AssistantUser, args: dict) -> dict:
    status = (args.get("status") or "open").strip().lower()
    try:
        limit = max(1, min(int(args.get("limit", 20)), 50))
    except (TypeError, ValueError):
        raise ToolInputError("limit must be a whole number")
    db = OperationalSessionLocal()
    try:
        involved = (
            db.query(TaskParticipant.task_id)
            .filter(TaskParticipant.user_id == user.id, TaskParticipant.is_active.is_(True),
                    TaskParticipant.role != ParticipantRole.CREATOR)
        )
        query = db.query(Task).filter(Task.is_deleted.is_(False), or_(Task.id.in_(involved), Task.creator_id == user.id))
        if status == "open":
            query = query.filter(Task.status.in_(OPEN_TASK_STATUSES))
        elif status != "all":
            query = query.filter(Task.status == status)
        total = query.count()
        tasks = query.order_by(Task.deadline.is_(None), Task.deadline.asc(), Task.updated_at.desc()).limit(limit).all()
        involved_ids = {tid for (tid,) in involved.all()}
        now = datetime.utcnow()

        def value(v):
            return getattr(v, "value", v)

        def utc(dt):
            # Deadlines can be stored with or without a timezone; compare in naive UTC.
            return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt is not None and dt.tzinfo else dt

        return {
            "statusFilter": status,
            "total": total,
            "shown": len(tasks),
            "tasks": [
                {
                    "number": t.task_number,
                    "title": t.title,
                    "status": value(t.status),
                    "priority": value(t.priority),
                    "project": t.project_name,
                    "deadlineIST": (utc(t.deadline) + IST).strftime("%Y-%m-%d %H:%M") if t.deadline else None,
                    "overdue": bool(t.deadline and utc(t.deadline) < now and value(t.status) in OPEN_TASK_STATUSES),
                    "yourRole": "assigned to you" if t.id in involved_ids else "created by you",
                    "stage": t.current_stage_title,
                }
                for t in tasks
            ],
        }
    finally:
        db.rollback()
        db.close()


# ── Definitions sent to Claude (kept in a fixed order so the prompt cache holds) ──

TOOL_DEFINITIONS = [
    {
        "name": "get_tool_credits",
        "description": (
            "Credits left, used and total for AI tool accounts (Kling, HeyGen, ElevenLabs, ChatGPT, ...), with each "
            "account's plan, cost, purchase and renewal dates and status. Use it for questions like 'how many Kling "
            "credits are left'. A tool can have several accounts: answer per account and give the tool total. When an "
            "account has liveBalance, that is the tool's own figure and wins over the computed 'credits' - Kling: "
            "remaining = membership + top-up + bonus, with free-video tickets and expiry; Freepik, HeyGen, ElevenLabs (credits = characters), Higgsfield (monthly + bought + bonus + daily) and Flow (\"AI credits\" of the Google account): credits left, "
            "plan, credits spent of the period's total, the renewal date, and HeyGen's free per-feature credits. Say when it was last reported (lastSeenAt) "
            "and flag it if stale. Admins see every company account; other people see "
            "only accounts assigned to them."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tool": {"type": "string", "description": "Tool name to narrow to, e.g. 'Kling'. Omit for every tool."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_renewals",
        "description": (
            "Tool accounts that renew within the next N days, are overdue, or need attention (credits used up or "
            "low, setup missing). Use it for 'what renews this month' or 'what needs renewing'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "within_days": {"type": "integer", "description": "How many days ahead to look. Default 30."},
                "tool": {"type": "string", "description": "Optional tool name to narrow to."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_spend_report",
        "description": (
            "Usage & Spend report for a date range: total spent in rupees (credit usage plus tool plan fees spread "
            "over the period), outputs generated, credits, averages, and breakdowns by tool, department, client "
            "(byClient: which clients the work was for) and top people (with each person's top client). Narrow it "
            "by tool, department, person and/or client; when a person or client is given it also lists the outputs "
            "themselves (date, time, person, tool, client, task, link), which answers 'which client did X use Flow for "
            "today'. Each output's link opens its stored file in RMW Eye. Outputs with no client mapped show as 'No "
            "client'. For a period of 2 to 31 days it also has byDay: every day (with its weekday) and that day's "
            "outputs (all tools), credit usage (credits and rupees of the pay-per-use tools Kling, HeyGen and "
            "Splice) and top 3 people by credit usage spend; answer 'each day', 'day by day' or 'which day' "
            "questions from byDay with one call for the whole period, never one call per day. Plan fees of other "
            "tools are not split by day: when asked for a day's spend, give the credit usage and say plan fees "
            "are not included. If the result has needsChoice, ask the user which person or client they mean. A person or client "
            "with nothing in the default 30 days is looked up over the last 13 months (periodWidened says so). Every "
            "call also puts a Download Excel button under your answer with the same filters. Needs the Usage & Spend "
            "permission. Dates are IST, YYYY-MM-DD; default is the last 30 days; for 'today' pass today's date as "
            "both start and end; for 'from the start', 'ever' or 'all time' pass a start 13 months before today."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "First day, YYYY-MM-DD."},
                "end": {"type": "string", "description": "Last day, YYYY-MM-DD."},
                "tool": {"type": "string", "description": "Optional tool name to narrow to."},
                "department": {"type": "string", "description": "Optional department name to narrow to."},
                "person": {"type": "string", "description": "Optional person: name, email or employee id as the user wrote it (e.g. 'admin')."},
                "client": {"type": "string", "description": "Optional client name, or part of it, as the user wrote it."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_tool_purchases",
        "description": (
            "Payments for tool accounts made in a date range (purchases, renewals, credit packs), each on the day it "
            "was paid, plus renewals still due in the range. This is cash paid, unlike the spend report which spreads "
            "plan fees. Needs the Usage & Spend permission. Default range is the last 30 days."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "First day, YYYY-MM-DD."},
                "end": {"type": "string", "description": "Last day, YYYY-MM-DD."},
                "tool": {"type": "string", "description": "Optional tool name to narrow to."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_my_tasks",
        "description": (
            "The signed-in person's own tasks (assigned to them or created by them) with status, priority, deadline "
            "and whether they are overdue. status: 'open' (default, anything not finished), 'all', or one exact "
            "status such as 'in_progress', 'submitted', 'need_improvement', 'approved', 'completed'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "'open', 'all', or an exact status."},
                "limit": {"type": "integer", "description": "Most tasks to return, 1-50. Default 20."},
            },
            "additionalProperties": False,
        },
    },
]

_HANDLERS: dict = {
    "get_tool_credits": get_tool_credits,
    "get_renewals": get_renewals,
    "get_spend_report": get_spend_report,
    "get_tool_purchases": get_tool_purchases,
    "get_my_tasks": get_my_tasks,
}


def run_tool(name: str, args, user: AssistantUser) -> tuple:
    """(result text, is_error) for one tool call. Never raises."""
    handler: Optional[Callable] = _HANDLERS.get(name)
    if handler is None:
        return f"Unknown tool: {name}", True
    if not isinstance(args, dict):
        return "Tool input must be a JSON object.", True
    try:
        text = json.dumps(handler(user, args), default=str, ensure_ascii=False)
    except PermissionError as exc:
        return str(exc), True
    except ToolInputError as exc:
        return f"Invalid input: {exc}", True
    except Exception as exc:  # noqa: BLE001 - reported to the model as a failed lookup
        return f"The lookup failed ({exc.__class__.__name__}). Tell the user the data could not be loaded right now.", True
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + ' ... [truncated: ask a narrower question for the rest]'
    return text, False
