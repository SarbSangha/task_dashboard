"""Tool Renewals -> History: every company account's subscription record over
time, per account or for a whole tool.

Two sources, merged into one timeline:
  * tool_subscription_events - what the TOOL itself reported, change by change
    (first seen, renewed, plan / price / period changed, cancelled, resumed,
    payment overdue / cleared) - written by utils/tool_subscription.py each time
    the extension reads a billing page. Never updated or deleted.
  * it_portal_tool_audit - what happened on the DASHBOARD side: an admin's
    edits to the plan / dates / cost (before -> after), the automatic
    roll-forward of a passed renewal date, updates applied from a tool sync,
    the account being added or removed.

Billing periods (start -> end, plan, price) are rebuilt from both: the tool's
renewals first, then admin-entered purchase/renewal dates, then automatic
roll-forwards, then the account's current settings - so a period stays on
record after the next renewal opens a new one.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from models_new import ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, ToolSubscriptionEvent, User
from utils.credential_crypto import decrypt_secret
from utils.tool_subscription import _state, ensure_table, first_seen_event, latest_subscriptions, serialize_subscription

AUDIT_ACTIONS = ("credential_created", "credential_updated", "credential_auto_renewed",
                 "credential_synced_from_tool", "credential_deleted")
MAX_EVENTS = 600
SOURCE_RANK = {"tool": 0, "admin": 1, "auto": 2, "account": 3}
CURRENCY_SIGNS = {"USD": "$", "INR": "₹", "EUR": "€", "GBP": "£", "AUD": "A$"}
PLAN_LABELS = {"MONTHLY": "Monthly", "QUARTERLY": "Quarterly", "HALF_YEARLY": "Half-yearly", "YEARLY": "Yearly",
               "MANUAL": "Custom dates", "CREDIT_CONSUMPTION": "Credit pack", "FREE": "Free",
               "NOT_PURCHASED": "Not purchased"}
FIELD_LABELS = {"renewalDate": "Renewal date", "purchaseDate": "Purchase date", "renewalType": "Plan",
                "autoRenew": "Auto-renew", "toolCost": "Cost", "creditEnabled": "Credits tracked",
                "creditReset": "Credit reset", "renewal_date": "Renewal date", "renewal_type": "Plan",
                "auto_renew": "Auto-renew", "tool_cost": "Cost"}


# ── formatting ──────────────────────────────────────────────────────────
def _to_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def fmt_date(value) -> str:
    day = _to_date(value)
    return f"{day.day} {day.strftime('%b %Y')}" if day else "—"


def fmt_money(amount, currency: Optional[str]) -> str:
    if amount is None:
        return "—"
    value = Decimal(f"{amount}")
    code = (currency or "").upper()
    sign = CURRENCY_SIGNS.get(code)
    text = f"{value:,.2f}".rstrip("0").rstrip(".") if code == "INR" else f"{value:,.2f}"
    return f"{sign}{text}" if sign else f"{text} {code}".strip()


def _fmt_field(field: str, value) -> str:
    if value is None or value == "":
        return "not set"
    if field in ("renewalDate", "purchaseDate", "renewal_date"):
        return fmt_date(value)
    if field in ("autoRenew", "auto_renew", "creditEnabled"):
        return "on" if value else "off"
    if field in ("renewalType", "renewal_type"):
        return PLAN_LABELS.get(f"{value}", f"{value}")
    if field in ("toolCost", "tool_cost"):
        return fmt_money(value, "INR")
    if field == "creditReset":
        return {"CYCLE": "each billing period", "MONTHLY": "every month"}.get(f"{value}", f"{value}")
    return f"{value}"


def _plan_line(plan, interval, amount, currency) -> str:
    price = fmt_money(amount, currency) if amount is not None else None
    per = {"monthly": "month", "yearly": "year", "quarterly": "quarter"}.get(f"{interval or ''}")
    parts = [p for p in (plan, interval, f"{price}/{per}" if price and per else price) if p]
    return " · ".join(parts)


def _iso(value) -> Optional[str]:
    if isinstance(value, datetime):
        return value.isoformat() + "Z"
    if isinstance(value, date):
        return value.isoformat()
    return value


# ── timeline items ──────────────────────────────────────────────────────
def _tool_event_item(event: ToolSubscriptionEvent, tool_name: str) -> dict:
    d = event.details or {}
    plan = _plan_line(event.plan_name, event.billing_interval, event.amount, event.currency)
    lines: list[str] = []
    kind = event.kind
    if kind == "first_seen":
        title = f"First read from {tool_name}"
        if plan:
            lines.append(plan)
        if event.period_end:
            lines.append(f"Current period {fmt_date(event.period_start)} → {fmt_date(event.period_end)}"
                         + (" (start estimated from the billing period)" if d.get("estimatedStart") else ""))
    elif kind == "renewed":
        title = f"Renewed — new period {fmt_date(d.get('from'))} → {fmt_date(d.get('to'))}"
        if plan:
            lines.append(plan)
        if d.get("priceFrom") is not None:
            lines.append(f"Price changed from {fmt_money(d.get('priceFrom'), d.get('currencyFrom'))}")
    elif kind == "date_changed":
        title = f"Next charge date changed {fmt_date(d.get('from'))} → {fmt_date(d.get('to'))}"
    elif kind == "cancelled":
        title = "Cancelled — won't renew"
        if d.get("endsAt"):
            lines.append(f"Access ends {fmt_date(d.get('endsAt'))}")
        elif d.get("lastCharge"):
            lines.append(f"Was due to renew {fmt_date(d.get('lastCharge'))}")
    elif kind == "resumed":
        title = "Subscription resumed"
        if plan:
            lines.append(plan)
    elif kind == "past_due":
        title = "Payment overdue"
        if d.get("due"):
            lines.append(f"Charge of {fmt_date(d.get('due'))} not paid yet")
    elif kind == "payment_ok":
        title = "Overdue payment cleared"
    elif kind == "plan_changed":
        title = f"Plan changed {d.get('from')} → {d.get('to')}"
    elif kind == "interval_changed":
        title = f"Billing period changed {d.get('from')} → {d.get('to')}"
    elif kind == "price_changed":
        title = (f"Price changed {fmt_money(d.get('from'), d.get('currencyFrom'))} → "
                 f"{fmt_money(d.get('to'), d.get('currencyTo'))}")
    else:
        title = f"Status: {d.get('from')} → {d.get('to')}" if kind == "status_changed" else kind.replace("_", " ")
    return {"id": f"t{event.id}", "at": _iso(event.observed_at), "credentialId": event.credential_id,
            "kind": kind, "source": "tool", "sourceLabel": tool_name, "title": title, "lines": lines}


def _audit_item(audit: ITPortalToolAudit, actor: Optional[str]) -> Optional[dict]:
    d = audit.details_json or {}
    lines: list[str] = []
    source, kind = "admin", audit.action
    if audit.action == "credential_created":
        title = "Account added"
    elif audit.action == "credential_deleted":
        title = "Account removed"
    elif audit.action == "credential_auto_renewed":
        source, kind = "auto", "auto_renewed"
        title = f"Renewal date rolled forward {fmt_date(d.get('from'))} → {fmt_date(d.get('to'))}"
        lines.append("The renewal date passed on an auto-renewing plan, so the dashboard started the next period"
                     + (f" (purchase date {fmt_date(d.get('purchaseTo'))})" if d.get("purchaseTo") else ""))
    elif audit.action == "credential_synced_from_tool":
        source, kind = "tool", "synced"
        title = f"Tool Renewals updated from {(d.get('source') or 'the tool').replace(' subscription', '')}"
        for field, change in (d.get("changes") or {}).items():
            if isinstance(change, (list, tuple)) and len(change) == 2:
                lines.append(f"{FIELD_LABELS.get(field, field)}: {_fmt_field(field, change[0])} → {_fmt_field(field, change[1])}")
    elif audit.action == "credential_updated":
        config = d.get("renewalConfig") or {}
        before, after = config.get("before") or {}, config.get("after") or {}
        for field in ("renewalType", "purchaseDate", "renewalDate", "autoRenew", "toolCost", "creditEnabled", "creditReset"):
            if before.get(field) != after.get(field):
                lines.append(f"{FIELD_LABELS.get(field, field)}: {_fmt_field(field, before.get(field))} → "
                             f"{_fmt_field(field, after.get(field))}")
        if not lines:
            return None                                  # login / assignment edits: not subscription history
        title = "Plan details edited"
    else:
        return None
    return {"id": f"a{audit.id}", "at": _iso(audit.created_at), "credentialId": audit.credential_id,
            "kind": kind, "source": source, "sourceLabel": actor if source == "admin" else None,
            "title": title, "lines": lines}


# ── billing periods ─────────────────────────────────────────────────────
def _periods(credential: ITPortalToolCredential, tool_name: str, tool_events: list, audits: list,
             today: date) -> list:
    found: dict = {}

    def put(start, end, source, **extra):
        start, end = _to_date(start), _to_date(end)
        if not end:
            return
        current = found.get(end)
        if current and SOURCE_RANK[current["source"]] <= SOURCE_RANK[source]:
            # Keep the better source, but take the newest rupee cost (sources
            # arrive oldest first; the account's current settings come last).
            if extra.get("costInr") is not None:
                current["costInr"] = extra["costInr"]
            if not current.get("start") and start:
                current["start"] = start
            return
        keep_inr = current.get("costInr") if current else None
        found[end] = {"start": start, "end": end, "source": source, "costInr": keep_inr, **extra}

    for event in tool_events:
        if event.period_end:
            put(event.period_start, event.period_end, "tool", plan=event.plan_name, interval=event.billing_interval,
                amount=event.amount, currency=event.currency,
                estimatedStart=bool((event.details or {}).get("estimatedStart")), sourceLabel=tool_name)
    for audit in audits:
        d = audit.details_json or {}
        if audit.action == "credential_auto_renewed" and d.get("to"):
            put(d.get("from") or d.get("purchaseTo"), d.get("to"), "auto")
        elif audit.action == "credential_updated":
            after = (d.get("renewalConfig") or {}).get("after") or {}
            if after.get("renewalDate") and after.get("purchaseDate"):
                put(after["purchaseDate"], after["renewalDate"], "admin",
                    plan=PLAN_LABELS.get(after.get("renewalType"), after.get("renewalType")),
                    costInr=after.get("toolCost"))
    if credential.renewal_date:
        put(credential.purchase_date, credential.renewal_date, "account",
            plan=PLAN_LABELS.get(credential.renewal_type, credential.renewal_type),
            costInr=float(credential.tool_cost) if credential.tool_cost is not None else None)

    rows = []
    for item in sorted(found.values(), key=lambda p: p["end"], reverse=True):
        start, end = item["start"], item["end"]
        state = ("past" if end <= today else "upcoming" if start and start > today else "current")
        rows.append({
            "start": _iso(start), "end": _iso(end), "state": state, "source": item["source"],
            "sourceLabel": item.get("sourceLabel"), "plan": item.get("plan"), "interval": item.get("interval"),
            "amount": float(item["amount"]) if item.get("amount") is not None else None,
            "currency": item.get("currency"), "costInr": item.get("costInr"),
            "estimatedStart": bool(item.get("estimatedStart")),
            "days": (end - start).days if start else None,
        })
    return rows


# ── the API payload ─────────────────────────────────────────────────────
def build_history(db: Session, *, tool_id: Optional[int] = None, credential_id: Optional[int] = None,
                  today: Optional[date] = None) -> dict:
    ensure_table(db)
    today = today or datetime.utcnow().date()
    query = db.query(ITPortalToolCredential).filter(ITPortalToolCredential.scope == "company")
    if credential_id:
        query = query.filter(ITPortalToolCredential.id == credential_id)
    if tool_id:
        query = query.filter(ITPortalToolCredential.tool_id == tool_id)
    credentials = query.all()
    ids = [c.id for c in credentials]
    if not ids:
        return {"accounts": [], "events": []}

    tool_names = dict(db.query(ITPortalTool.id, ITPortalTool.name)
                      .filter(ITPortalTool.id.in_({c.tool_id for c in credentials})).all())
    tool_events = (db.query(ToolSubscriptionEvent).filter(ToolSubscriptionEvent.credential_id.in_(ids))
                   .order_by(ToolSubscriptionEvent.observed_at.asc(), ToolSubscriptionEvent.id.asc()).all())
    audits = (db.query(ITPortalToolAudit)
              .filter(ITPortalToolAudit.credential_id.in_(ids), ITPortalToolAudit.action.in_(AUDIT_ACTIONS))
              .order_by(ITPortalToolAudit.created_at.asc(), ITPortalToolAudit.id.asc()).all())
    actor_ids = {a.actor_id for a in audits if a.actor_id}
    actors = dict(db.query(User.id, User.name).filter(User.id.in_(actor_ids)).all()) if actor_ids else {}
    snapshots = latest_subscriptions(db, ids)

    events_by_cred, audits_by_cred = defaultdict(list), defaultdict(list)
    for event in tool_events:
        events_by_cred[event.credential_id].append(event)
    # Read from the tool before the history existed: show how it was first
    # seen now (the stored record follows on its next read - see
    # record_tool_subscription).
    for cred_id, snapshot in snapshots.items():
        if not events_by_cred[cred_id]:
            seen = first_seen_event(tool_id=snapshot.tool_id, credential_id=cred_id, state=_state(snapshot),
                                    at=snapshot.first_seen_at or snapshot.last_seen_at, user_id=snapshot.reported_by)
            seen.id = f"snap{cred_id}"
            events_by_cred[cred_id].append(seen)
    for audit in audits:
        audits_by_cred[audit.credential_id].append(audit)

    accounts, items = [], []
    for credential in credentials:
        tool_name = tool_names.get(credential.tool_id) or "Tool"
        own_events, own_audits = events_by_cred[credential.id], audits_by_cred[credential.id]
        if not credential.is_active and not own_events and not own_audits:
            continue                                     # removed long ago with nothing on record
        try:
            label = decrypt_secret(credential.login_identifier_encrypted) or f"Saved login #{credential.id}"
        except Exception:  # noqa: BLE001 - one unreadable login must not break the whole view
            label = f"Saved login #{credential.id}"
        accounts.append({
            "credentialId": credential.id, "toolId": credential.tool_id, "toolName": tool_name, "account": label,
            "isActive": bool(credential.is_active),
            "renewalType": credential.renewal_type, "planLabel": PLAN_LABELS.get(credential.renewal_type, credential.renewal_type),
            "renewalDate": _iso(credential.renewal_date), "purchaseDate": _iso(credential.purchase_date),
            "autoRenew": bool(credential.auto_renew),
            "toolCost": float(credential.tool_cost) if credential.tool_cost is not None else None,
            "live": serialize_subscription(snapshots.get(credential.id), tool_name),
            "periods": _periods(credential, tool_name, own_events, own_audits, today),
            "eventCount": len(own_events) + len(own_audits),
        })
        for event in own_events:
            items.append({**_tool_event_item(event, tool_name), "toolName": tool_name, "account": label})
        for audit in own_audits:
            item = _audit_item(audit, actors.get(audit.actor_id))
            if item:
                items.append({**item, "toolName": tool_name, "account": label})

    accounts.sort(key=lambda a: (not a["isActive"], a["toolName"].lower(), a["account"].lower()))
    items.sort(key=lambda i: i["at"] or "", reverse=True)
    return {"accounts": accounts, "events": items[:MAX_EVENTS], "truncated": len(items) > MAX_EVENTS,
            "today": today.isoformat()}
