"""Tool purchases paid in a period: what the company actually paid for tool
accounts between two dates (Usage & Spend "Tool purchases" card).

Total spent elsewhere in the report spreads each plan's fee over the period.
This instead lists each payment on the day it happened, at the account's
cost (`tool_cost`: per billing period for a subscription, per pack, or per
purchase). The app stores only an account's latest purchase date, so
payments come from what is on record:

  - the account's current purchase date;
  - earlier purchase dates kept in its edit history (Tool Renew audit
    "renewalConfig" before -> after). A date moved forward by at least
    MIN_REPURCHASE_DAYS counts as an earlier purchase; a backward or
    small shift is treated as a correction;
  - auto-renewals the system already rolled forward (audit
    "credential_auto_renewed", which can cover several periods at once);
  - auto-renewals due on or before today that have not been rolled forward
    yet (that happens lazily, when the IT Tools page is opened).

Renewals after today but inside the period are returned separately as "due",
never in the paid total. Free and not-purchased plans and zero costs are left
out. Only company accounts count; a person's own account is not company spend.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from models_new import ITPortalTool, ITPortalToolAudit, ITPortalToolCredential
from utils.tool_renewal_service import (
    NO_COST_TYPES,
    PLAN_PERIOD_MONTHS,
    calculate_next_renewal_date,
    normalize_renewal_type,
    plan_label,
)

from .costing import report_tool

PAID = "paid"
DUE = "due"

# How a payment is known (shown next to it, so a reader can judge it).
SOURCE_PURCHASE = "purchase"      # the account's purchase date
SOURCE_HISTORY = "history"        # an earlier purchase date from the edit history
SOURCE_RENEWAL = "auto_renewal"   # an automatic subscription renewal
SOURCE_SCHEDULED = "scheduled"    # a renewal date still ahead

MIN_REPURCHASE_DAYS = 7
MAX_PERIODS = 240                 # same safety cap as process_auto_renewal
AUDIT_ACTIONS = ("credential_created", "credential_updated", "credential_auto_renewed")


def _as_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _money(value) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _renewals(first: date, months: int, until: date) -> Iterable[date]:
    """first, first + months, ... while on or before `until` (the dates
    process_auto_renewal steps through)."""
    current, guard = first, 0
    while current <= until and guard < MAX_PERIODS:
        yield current
        current = calculate_next_renewal_date(current, months)
        guard += 1


def load_tool_purchases(
    db: Session,
    start: date,
    end: date,
    *,
    tool: Optional[str] = None,
    account_ids: Optional[list] = None,
    display=None,
    today: Optional[date] = None,
) -> dict:
    # Same "today" as tool_renewal_service, so a renewal counts as paid on
    # the same day the IT Tools page would roll it forward.
    today = today or datetime.utcnow().date()
    c, t = ITPortalToolCredential, ITPortalTool
    # Named columns only: the report's read-only role cannot read login secrets.
    accounts = (
        db.query(c.id, c.renewal_type, c.auto_renew, c.purchase_date, c.renewal_date, c.tool_cost, c.is_active,
                 t.name, t.slug)
        .join(t, c.tool_id == t.id)
        .filter(c.scope == "company")
        .all()
    )
    wanted_ids = {int(a) for a in account_ids or []}
    picked = {}
    for row in accounts:
        name = report_tool(row.name, row.slug) or (row.name or row.slug or "").strip() or f"Tool {row.id}"
        if tool and name != tool:
            continue
        if wanted_ids and row.id not in wanted_ids:
            continue
        picked[row.id] = (row, name)

    audits_by_account: dict = {}
    if picked:
        for credential_id, action, details, _created in (
            db.query(ITPortalToolAudit.credential_id, ITPortalToolAudit.action, ITPortalToolAudit.details_json,
                     ITPortalToolAudit.created_at)
            .filter(ITPortalToolAudit.credential_id.in_(list(picked)), ITPortalToolAudit.action.in_(AUDIT_ACTIONS))
            .order_by(ITPortalToolAudit.created_at.asc())
            .all()
        ):
            audits_by_account.setdefault(credential_id, []).append((action, details or {}))

    items = []
    for account_id, (row, name) in picked.items():
        plan = normalize_renewal_type(row.renewal_type)
        cost = _money(row.tool_cost)
        months = PLAN_PERIOD_MONTHS.get(plan)
        payments: dict = {}     # date -> (amount, plan, source, status); the first record of a date wins

        def add(day, amount, at_plan, source, status=PAID):
            day = _as_date(day)
            if day is None or day in payments or not (start <= day <= end):
                return
            if normalize_renewal_type(at_plan) in NO_COST_TYPES or not amount or amount <= 0:
                return
            payments[day] = (float(amount), normalize_renewal_type(at_plan), source, status)

        add(row.purchase_date, cost, plan, SOURCE_PURCHASE)

        for action, details in audits_by_account.get(account_id, []):
            if action == "credential_auto_renewed":
                renewed_from, renewed_to = _as_date(details.get("from")), _as_date(details.get("to"))
                if months and renewed_from and renewed_to:
                    for day in _renewals(renewed_from, months, renewed_to):
                        if day < renewed_to:
                            add(day, cost, plan, SOURCE_RENEWAL)
                continue
            config = details.get("renewalConfig") or {}
            before, after = config.get("before") or {}, config.get("after") or {}
            old_day, new_day = _as_date(before.get("purchaseDate")), _as_date(after.get("purchaseDate"))
            if old_day and new_day and (new_day - old_day).days >= MIN_REPURCHASE_DAYS:
                old_cost = _money(before.get("toolCost"))
                add(old_day, old_cost if old_cost is not None else cost, before.get("renewalType") or plan,
                    SOURCE_HISTORY)

        if row.renewal_date and plan not in NO_COST_TYPES:
            if months and row.auto_renew:
                for day in _renewals(row.renewal_date, months, end):
                    if day <= today:
                        add(day, cost, plan, SOURCE_RENEWAL)
                    elif row.is_active:
                        add(day, cost, plan, SOURCE_SCHEDULED, DUE)
            elif (months or plan == "MANUAL") and row.is_active and today < row.renewal_date <= end:
                add(row.renewal_date, cost, plan, SOURCE_SCHEDULED, DUE)

        label = display.account_label(account_id, name) if display is not None else f"{name} #{account_id}"
        for day, (amount, at_plan, source, status) in payments.items():
            items.append({
                "date": day.isoformat(),
                "tool": name,
                "accountId": account_id,
                "account": label,
                "plan": at_plan,
                "planLabel": plan_label(at_plan),
                "amountRupees": round(amount, 2),
                "status": status,
                "source": source,
                "isActive": bool(row.is_active),
            })

    items.sort(key=lambda item: (item["date"], item["tool"], item["account"]), reverse=True)
    paid = [i for i in items if i["status"] == PAID]
    due = [i for i in items if i["status"] == DUE]
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "paidRupees": round(sum(i["amountRupees"] for i in paid), 2),
        "paidCount": len(paid),
        "dueRupees": round(sum(i["amountRupees"] for i in due), 2),
        "dueCount": len(due),
        "tools": sorted({i["tool"] for i in paid}),
        "items": items,
    }
