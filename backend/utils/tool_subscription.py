"""A tool's own subscription (plan, price, billing period, next charge), as the
tool itself reports it - for Tool Renewals, without anyone typing dates in.

The browser extension watches the tool's billing page load its subscription
(it never calls the tool itself) and forwards the relevant fields; a per-tool
parser turns them into the common shape below, and record_tool_subscription()
stores it per company account and keeps that account's Tool Renewals dates in
step with it.

Common parsed shape:
    plan            "Pro", "Max", "Team", ...
    interval        "monthly" / "yearly" / ... (as the tool says)
    amount          price per period, in `currency` (None when not reported)
    currency        "USD", "INR", ...
    status          "active" / "cancelled" / "past_due" ...
    nextChargeAt    ISO datetime of the next charge (None when it won't renew)
    nextChargeDate  the same as a date
    endsAt          a cancelled plan's last moment
    externalAccountId   the tool's own id for the account (Claude organization uuid)
    fieldNames      the response's field names, no values (to keep parsers current)

Parsers: parse_claude_subscription (Claude's
/api/organizations/{uuid}/subscription_details). ChatGPT, Figma, Envato and
Splice follow the same path.

Applied to the account (only when it is certain which account it is - see
SYNCABLE_RESOLUTIONS): renewal date = next charge date; a monthly/yearly plan
becomes that plan with auto-renew on (off when the tool says it ends); the
cost is filled only when the tool bills in rupees. Each change is audited.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from utils.db_locks import xact_lock  # round 11 (BUG-R11-B3-03)
from models_new import ITPortalToolAudit, ITPortalToolCredential, ToolSubscriptionEvent, ToolSubscriptionSnapshot

logger = logging.getLogger(__name__)

# Only these account matches may change an account's dates (never a guess).
SYNCABLE_RESOLUTIONS = ("explicit", "account", "launch")
INTERVAL_PLANS = {"monthly": "MONTHLY", "month": "MONTHLY", "quarterly": "QUARTERLY", "quarter": "QUARTERLY",
                  "half_yearly": "HALF_YEARLY", "semiannual": "HALF_YEARLY", "yearly": "YEARLY",
                  "annual": "YEARLY", "annually": "YEARLY", "year": "YEARLY"}
MAX_REASONABLE_PRICE = Decimal("1000000")

_table_ready = False
_table_lock = threading.Lock()


def ensure_table(db: Session) -> None:
    """Create tool_subscription_snapshots on first use (production runs with
    startup schema sync off) - same pattern as direct_signin_router."""
    global _table_ready
    if _table_ready:
        return
    from utils.lazy_tables import create_tables

    with _table_lock:
        if not _table_ready:
            create_tables(db.get_bind(), [ToolSubscriptionSnapshot.__table__, ToolSubscriptionEvent.__table__])
            _table_ready = True


# ── Parsing ──────────────────────────────────────────────────────────────


def _text(value, limit: int = 80) -> Optional[str]:
    text = f"{value}".strip() if value is not None else ""
    return text[:limit] or None


def _to_datetime(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(f"{value}".replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:  # stored as naive UTC, like every other timestamp here
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _to_date(value) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(f"{value}"[:10])
    except ValueError:
        return None


def _money(value, *, minor_units: bool) -> Optional[Decimal]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(f"{value}")
    except (InvalidOperation, ValueError):
        return None
    if minor_units:
        amount = amount / 100
    if amount < 0 or amount > MAX_REASONABLE_PRICE:
        return None
    return amount.quantize(Decimal("0.01"))


# Where a price may sit in Claude's subscription_details. The response seen
# live (2026-11-25) showed billing_interval, currency, next_charge_at/_date,
# plan_ending_at/_before, has_discounts, gift_details ...; the price field
# wasn't in the part we saw, so these are tried in order, and fieldNames is
# kept so the parser can be pinned to the real one.
_CLAUDE_AMOUNT_KEYS = (
    ("next_charge_amount", False), ("next_charge_amount_cents", True), ("amount", False),
    ("amount_cents", True), ("price", False), ("price_cents", True), ("unit_amount", True),
    ("plan_price", False), ("total", False), ("total_cents", True),
)
_CLAUDE_PLAN_BY_CAPABILITY = (("claude_max", "Max"), ("raven", "Team"), ("claude_pro", "Pro"))


def claude_plan_from_capabilities(capabilities: Iterable) -> Optional[str]:
    caps = {f"{c}".lower() for c in capabilities or []}
    for capability, label in _CLAUDE_PLAN_BY_CAPABILITY:
        if capability in caps:
            return label
    return None


def parse_claude_subscription(details, *, plan: Optional[str] = None,
                              organization_id: Optional[str] = None,
                              field_names: Optional[list] = None) -> Optional[dict]:
    """Claude's /api/organizations/{uuid}/subscription_details, or None if it isn't one."""
    if not isinstance(details, dict):
        return None
    interval = _text(details.get("billing_interval"), 20)
    next_charge_at = _to_datetime(details.get("next_charge_at"))
    next_charge_date = _to_date(details.get("next_charge_date")) or (next_charge_at.date() if next_charge_at else None)
    ends_at = _to_datetime(details.get("plan_ending_at"))
    if not (interval or next_charge_date or ends_at):
        return None  # nothing that describes a subscription

    amount = None
    for key, minor in _CLAUDE_AMOUNT_KEYS:
        value = details.get(key)
        if isinstance(value, dict):  # {"amount": .., "currency": ..}
            value = value.get("amount") if "amount" in value else value.get("value")
        amount = _money(value, minor_units=minor)
        if amount is not None:
            break

    status = _text(details.get("status"), 40)
    if not status:
        status = "cancelled" if ends_at else ("paused" if details.get("manual_pause_scheduled_at") else "active")
    return {
        "plan": _text(plan, 80),
        "interval": interval.lower() if interval else None,
        "amount": amount,
        "currency": (_text(details.get("currency"), 8) or "").upper() or None,
        "status": status.lower(),
        "nextChargeAt": next_charge_at,
        "nextChargeDate": None if ends_at else next_charge_date,
        "endsAt": ends_at,
        "externalAccountId": _text(organization_id, 120),
        "fieldNames": sorted({f"{name}"[:80] for name in (field_names or details.keys())})[:200],
    }


# ChatGPT (seen live 2026-11-25 on a Plus account billed in INR):
#   GET /backend-api/accounts/check/v4-2023-04-27   - every page; per workspace:
#       account.plan_type ("plus"), entitlement {has_active_subscription,
#       subscription_plan, renews_at, expires_at, cancels_at, billing_period,
#       billing_currency, is_delinquent, ...}
#   GET /backend-api/subscriptions?account_id=...    - Settings -> Billing:
#       plan_type, is_active, active_until, billing_period, will_renew,
#       billing_currency, seats_entitled, cancellation_outcome, ...
#   GET /backend-api/payments/transaction-history     - Settings -> Billing:
#       transactions [{type "invoice", created_at, amount 169407 (minor units:
#       ₹1,694.07), currency "inr", status "paid", product {type "subscription"}}]
_CHATGPT_PLAN_LABELS = {"plus": "Plus", "pro": "Pro", "team": "Team", "business": "Business",
                        "enterprise": "Enterprise", "edu": "Edu", "go": "Go", "free": "Free"}
_ZERO_DECIMAL_CURRENCIES = {"JPY", "KRW", "VND", "CLP", "PYG", "UGX", "XAF", "XOF"}


def parse_chatgpt_subscription(*, entitlement: Optional[dict] = None, subscription: Optional[dict] = None,
                               plan_type: Optional[str] = None, latest_invoice: Optional[dict] = None,
                               account_id: Optional[str] = None,
                               field_names: Optional[list] = None) -> Optional[dict]:
    """A ChatGPT workspace's paid plan, or None when it has none (free)."""
    ent = entitlement if isinstance(entitlement, dict) else {}
    sub = subscription if isinstance(subscription, dict) else {}
    plan_key = f"{sub.get('plan_type') or plan_type or ''}".strip().lower()
    active = bool(ent.get("has_active_subscription") or sub.get("is_active"))
    if not active or plan_key in ("", "free"):
        return None

    currency = (_text(sub.get("billing_currency") or ent.get("billing_currency"), 8) or "").upper() or None
    will_renew = sub.get("will_renew")
    renews_at = _to_datetime(ent.get("renews_at")) or (
        _to_datetime(sub.get("active_until")) if will_renew is not False else None)
    ends_at = _to_datetime(ent.get("cancels_at")) or (
        _to_datetime(sub.get("active_until") or ent.get("expires_at")) if will_renew is False else None)
    delinquent = bool(sub.get("is_delinquent") or ent.get("is_delinquent"))

    amount = None
    invoice = latest_invoice if isinstance(latest_invoice, dict) else None
    if invoice and f"{invoice.get('status') or ''}".lower() == "paid":
        invoice_currency = (_text(invoice.get("currency"), 8) or "").upper()
        if not currency or invoice_currency == currency:
            amount = _money(invoice.get("amount"), minor_units=invoice_currency not in _ZERO_DECIMAL_CURRENCIES)
            currency = currency or invoice_currency or None

    return {
        "plan": _CHATGPT_PLAN_LABELS.get(plan_key, plan_key.title()[:80]),
        "interval": (_text(sub.get("billing_period") or ent.get("billing_period"), 20) or "").lower() or None,
        "amount": amount,
        "currency": currency,
        "status": "past_due" if delinquent else ("cancelled" if ends_at else "active"),
        "nextChargeAt": None if ends_at else renews_at,
        "nextChargeDate": None if ends_at or not renews_at else renews_at.date(),
        "endsAt": ends_at,
        "externalAccountId": _text(account_id, 120),
        "fieldNames": sorted({f"{name}"[:80] for name in (field_names or [*ent.keys(), *sub.keys()])})[:200],
    }


# Figma (seen live 2026-11-25, a Professional team, Admin -> Billing):
#   GET /api/plans/team/{teamId}/invoices/upcoming   meta.invoices[0]: {billing_interval
#       "month", issued_at (the next charge), period_starts_at/_ends_at, total 5900
#       (cents), currency "usd", state "pending", subtype "subscription_renewed",
#       tier "pro", ...}
#   GET /api/plans/team/{teamId}/invoices/open       unpaid invoices (past_due_at)
#   (organizations: /api/plans/org/{orgId}/... - same shape)
_FIGMA_TIER_LABELS = {"starter": "Starter", "pro": "Professional", "professional": "Professional",
                      "org": "Organization", "organization": "Organization", "enterprise": "Enterprise"}
_FIGMA_INTERVALS = {"month": "monthly", "monthly": "monthly", "year": "yearly", "annual": "yearly",
                    "yearly": "yearly", "quarter": "quarterly"}


def parse_figma_subscription(*, upcoming: Optional[dict] = None, open_invoices: Optional[list] = None,
                             plan_parent_id: Optional[str] = None, now: Optional[datetime] = None,
                             field_names: Optional[list] = None) -> Optional[dict]:
    """A Figma team's/organization's plan from its next (upcoming renewal)
    invoice, or None when there is none to read."""
    invoice = upcoming if isinstance(upcoming, dict) else None
    if not invoice:
        return None
    next_charge_at = _to_datetime(invoice.get("issued_at")) or _to_datetime(invoice.get("period_starts_at"))
    if not next_charge_at:
        return None
    currency = (_text(invoice.get("currency"), 8) or "").upper() or None
    total = invoice.get("total") if invoice.get("total") is not None else invoice.get("subtotal")
    amount = _money(total, minor_units=(currency or "") not in _ZERO_DECIMAL_CURRENCIES)

    now = now or datetime.utcnow()
    overdue = False
    for item in open_invoices or []:
        if not isinstance(item, dict) or f"{item.get('state') or ''}".lower() in ("paid", "void", "pending"):
            continue
        due = _to_datetime(item.get("past_due_at")) or _to_datetime(item.get("issued_at"))
        if due and due < now:
            overdue = True
            break

    tier = f"{invoice.get('tier') or ''}".strip().lower()
    interval = _FIGMA_INTERVALS.get(f"{invoice.get('billing_interval') or ''}".strip().lower())
    return {
        "plan": _FIGMA_TIER_LABELS.get(tier, tier.title()[:80] or None),
        "interval": interval,
        "amount": amount,
        "currency": currency,
        "status": "past_due" if overdue else "active",
        "nextChargeAt": next_charge_at,
        "nextChargeDate": next_charge_at.date(),
        "endsAt": None,
        "externalAccountId": _text(plan_parent_id, 120),
        "fieldNames": sorted({f"{name}"[:80] for name in (field_names or invoice.keys())})[:200],
    }


# Envato (seen live 2026-11-25, account.envato.com dashboard - server-rendered,
# no API call): [data-testid=dashboardTitle] "Core Individual Subscription" and
#   "Your subscription renews yearly. Your next payment of USD $198.00 (excluding
#    tax) is scheduled for Dec 13, 2026 — in 18 days."
# The extension forwards that one sentence and the plan name; the wording is
# parsed here so it can be adjusted without an extension release.
_ENVATO_INTERVAL_RE = re.compile(r"\brenews\s+(?:every\s+)?(monthly|yearly|annually|month|year|quarterly)\b", re.I)
_ENVATO_PRICE_RE = re.compile(
    # Currency codes are matched case-sensitively, so "$16.50 per month" is not currency "PER".
    r"payment of\s+(?:((?-i:[A-Z]{3}))\s*)?([$€£₹]|A\$|US\$)?\s*([\d][\d,]*(?:\.\d{1,2})?)(?:\s*((?-i:[A-Z]{3}))\b)?", re.I)
_ENVATO_DATE_RE = re.compile(r"\b([A-Z][a-z]{2,8}\.?\s+\d{1,2},\s+\d{4}|\d{1,2}\s+[A-Z][a-z]{2,8}\.?\s+\d{4})")
_ENVATO_ENDING_RE = re.compile(r"\b(will\s+(?:end|expire|be\s+cancel+ed)|ends\s+on|expires\s+on|has\s+been\s+cancel+ed|"
                               r"(?:is|was)\s+cancel+ed|won't\s+renew|will\s+not\s+renew)\b", re.I)
_CURRENCY_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "A$": "AUD"}


def _envato_date(text: str) -> Optional[date]:
    raw = re.sub(r"\s+", " ", text.replace(".", "")).strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def parse_envato_subscription(*, plan_name: Optional[str], renewal_text: Optional[str],
                              field_names: Optional[list] = None) -> Optional[dict]:
    """An Envato plan from its account page's renewal sentence, or None when
    the sentence carries no date (no subscription / wording not recognised)."""
    text = re.sub(r"\s+", " ", f"{renewal_text or ''}").strip()[:500]
    if not text:
        return None
    found = _ENVATO_DATE_RE.search(text)
    when = _envato_date(found.group(1)) if found else None
    if not when:
        return None
    ending = bool(_ENVATO_ENDING_RE.search(text)) and not re.search(r"\bnext payment\b", text, re.I)
    interval_match = _ENVATO_INTERVAL_RE.search(text)
    interval = None
    if interval_match:
        word = interval_match.group(1).lower()
        interval = {"month": "monthly", "year": "yearly", "annually": "yearly"}.get(word, word)

    amount = currency = None
    price = _ENVATO_PRICE_RE.search(text)
    if price:
        symbol = _CURRENCY_SYMBOLS.get((price.group(2) or "").upper())
        currency = (price.group(1) or price.group(4) or symbol or "").upper() or None
        amount = _money(price.group(3).replace(",", ""), minor_units=False)

    plan = _text(plan_name, 80)
    if plan:
        plan = re.sub(r"\s+subscription$", "", plan, flags=re.I).strip() or plan
    moment = datetime(when.year, when.month, when.day)
    return {
        "plan": plan,
        "interval": interval,
        "amount": amount,
        "currency": currency,
        "status": "cancelled" if ending else "active",
        "nextChargeAt": None if ending else moment,
        "nextChargeDate": None if ending else when,
        "endsAt": moment if ending else None,
        "externalAccountId": None,
        "fieldNames": sorted({f"{name}"[:80] for name in (field_names or ["planName", "renewalText"])})[:200],
    }


# Splice (seen live 2026-11-25, splice.com/profile/plans - the plan card, read
# off the page): name "Sounds+", badge "Canceled", price "$129.99/yr", info
# "Canceled on November 19, 2026". "Canceled on" is when it was cancelled, NOT
# when access ends (the yearly payment was 17 Nov, so access runs on) - it is
# never used as an end date.
_SPLICE_PRICE_RE = re.compile(r"([$€£₹]|US\$|A\$)?\s*([\d][\d,]*(?:\.\d{1,2})?)\s*((?-i:[A-Z]{3}))?\s*/\s*(yr|year|annually|mo|month|qtr|quarter)\b", re.I)
_SPLICE_INTERVALS = {"yr": "yearly", "year": "yearly", "annually": "yearly", "mo": "monthly", "month": "monthly",
                     "qtr": "quarterly", "quarter": "quarterly"}
_SPLICE_NEXT_RE = re.compile(r"\b(?:renews?|next\s+(?:billing|payment|charge|bill)(?:\s+date)?|billed|bills)\b[^0-9A-Za-z]*(?:on|is|:)?\s*", re.I)
_SPLICE_END_RE = re.compile(r"\b(?:ends?|expires?|access\s+until|active\s+until|available\s+until|until)\b\s*(?:on)?\s*", re.I)


def _splice_card_status(card: dict) -> str:
    text = f"{card.get('status') or ''} {card.get('info') or ''}".lower()
    # Whole words only: "Pending" must not read as "ending".
    if re.search(r"\bpast\s*due\b|\bpayment\s+failed\b|\boverdue\b", text):
        return "past_due"
    if re.search(r"\b(?:cancel+ed|cancel+ing|ending|expired)\b", text):
        return "cancelled"
    if re.search(r"\bpaused\b", text):
        return "paused"
    return "active"


def parse_splice_subscription(*, cards: Optional[list], field_names: Optional[list] = None) -> Optional[dict]:
    """A Splice plan from its Plans page card(s): the active one first, else
    the first. None when no card carries a price."""
    usable = [c for c in (cards or []) if isinstance(c, dict) and _SPLICE_PRICE_RE.search(f"{c.get('price') or ''}")]
    if not usable:
        return None
    usable.sort(key=lambda c: 0 if _splice_card_status(c) == "active" else 1)
    card = usable[0]
    status = _splice_card_status(card)
    price = _SPLICE_PRICE_RE.search(f"{card.get('price') or ''}")
    currency = (price.group(3) or _CURRENCY_SYMBOLS.get((price.group(1) or "$").upper()) or "USD").upper()
    amount = _money(price.group(2).replace(",", ""), minor_units=False)
    interval = _SPLICE_INTERVALS.get(price.group(4).lower())

    info = re.sub(r"\s+", " ", f"{card.get('info') or ''}").strip()[:200]
    next_date = end_date = None
    found = _ENVATO_DATE_RE.search(info)
    when = _envato_date(found.group(1)) if found else None
    if when and not re.search(r"\bcancel+ed\s+on\b", info, re.I):
        if _SPLICE_END_RE.search(info) and not _SPLICE_NEXT_RE.search(info):
            end_date = when
        elif _SPLICE_NEXT_RE.search(info) or status == "active":
            next_date = when
    if status != "active" and next_date:
        next_date = None
    return {
        "plan": _text(card.get("name"), 80),
        "interval": interval,
        "amount": amount,
        "currency": currency,
        "status": status,
        "nextChargeAt": datetime(next_date.year, next_date.month, next_date.day) if next_date else None,
        "nextChargeDate": next_date,
        "endsAt": datetime(end_date.year, end_date.month, end_date.day) if end_date else None,
        "externalAccountId": None,
        "fieldNames": sorted({f"{name}"[:80] for name in (field_names or ["name", "status", "price", "info"])})[:200],
    }


# ── Storage + syncing the account ────────────────────────────────────────


def _audit(db: Session, *, user_id: int, credential: ITPortalToolCredential, action: str, details: dict,
           at: Optional[datetime] = None) -> None:
    db.add(ITPortalToolAudit(actor_id=user_id, action=action, tool_id=credential.tool_id,
                             credential_id=credential.id, details_json=details, created_at=at or datetime.utcnow()))


def _sync_account(db: Session, credential: ITPortalToolCredential, parsed: dict, *, user_id: int,
                  tool_name: str, at: Optional[datetime] = None) -> dict:
    """Bring the account's Tool Renewals fields in line with what the tool
    reports. Returns what changed (for the audit and the extension)."""
    from utils.tool_renewal_service import CREDIT_PACK, NO_COST_TYPES, NOT_PURCHASED, normalize_renewal_type

    current_plan = normalize_renewal_type(credential.renewal_type)
    # Not purchased, or a credit pack the admin chose on purpose (its dates
    # follow the credits, not a billing cycle): leave the account as set. The
    # tool's report is still stored and kept in the history.
    if current_plan in (NOT_PURCHASED, CREDIT_PACK):
        return {}
    changes: dict = {}
    reported_plan = INTERVAL_PLANS.get((parsed.get("interval") or "").lower())
    if reported_plan and current_plan not in NO_COST_TYPES and current_plan != reported_plan:
        changes["renewal_type"] = (current_plan, reported_plan)
        credential.renewal_type = reported_plan
    # Ending: the tool gives an end date, or says it is cancelled without one
    # (Splice shows only when it was cancelled) - auto-renew off either way.
    ends_at = parsed.get("endsAt")
    ending = bool(ends_at) or (parsed.get("status") == "cancelled" and not parsed.get("nextChargeDate"))
    if reported_plan:
        auto = not ending
        if bool(credential.auto_renew) != auto:
            changes["auto_renew"] = (bool(credential.auto_renew), auto)
            credential.auto_renew = auto
    new_date = parsed.get("nextChargeDate") or (ends_at.date() if ends_at else None)
    if new_date and credential.renewal_date != new_date:
        changes["renewal_date"] = (credential.renewal_date.isoformat() if credential.renewal_date else None,
                                   new_date.isoformat())
        credential.renewal_date = new_date
    amount = parsed.get("amount")
    if amount is not None and parsed.get("currency") == "INR" and current_plan not in NO_COST_TYPES:
        if credential.tool_cost is None or Decimal(f"{credential.tool_cost}") != amount:
            changes["tool_cost"] = (float(credential.tool_cost) if credential.tool_cost is not None else None, float(amount))
            credential.tool_cost = amount
    if changes:
        _audit(db, user_id=user_id, credential=credential, action="credential_synced_from_tool",
               details={"source": f"{tool_name} subscription", "changes": {k: list(v) for k, v in changes.items()}},
               at=at)
    return changes


# ── History: the permanent record (tool_subscription_events) ─────────────
_INTERVAL_MONTHS = {"monthly": 1, "month": 1, "quarterly": 3, "quarter": 3, "half_yearly": 6, "semiannual": 6,
                    "yearly": 12, "annual": 12, "annually": 12, "year": 12}
_HISTORY_FIELDS = ("plan_name", "billing_interval", "amount", "currency", "status", "next_charge_date", "ends_at")


def months_back(day: date, months: int) -> date:
    """`day` minus whole months, clamped to the month's last day (31 Mar - 1 month = 28/29 Feb)."""
    import calendar

    total = day.year * 12 + (day.month - 1) - months
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _period_start(end: Optional[date], interval: Optional[str]) -> Optional[date]:
    months = _INTERVAL_MONTHS.get(f"{interval or ''}".lower())
    return months_back(end, months) if end and months else None


def _state(source) -> dict:
    """The history-relevant fields of a snapshot row or a values dict."""
    get = (lambda key: source.get(key)) if isinstance(source, dict) else (lambda key: getattr(source, key, None))
    return {key: get(key) for key in _HISTORY_FIELDS}


def _iso(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def _event(*, tool_id: int, credential_id: int, kind: str, state: dict, at: datetime, user_id: Optional[int],
           period_start: Optional[date] = None, period_end: Optional[date] = None,
           details: Optional[dict] = None) -> ToolSubscriptionEvent:
    return ToolSubscriptionEvent(
        tool_id=tool_id, credential_id=credential_id, kind=kind, observed_at=at,
        plan_name=state.get("plan_name"), billing_interval=state.get("billing_interval"),
        amount=state.get("amount"), currency=state.get("currency"), status=state.get("status"),
        period_start=period_start, period_end=period_end,
        details={key: _iso(value) if not isinstance(value, Decimal) else float(value)
                 for key, value in (details or {}).items()},
        reported_by=user_id,
    )


def first_seen_event(*, tool_id: int, credential_id: int, state: dict, at: datetime,
                     user_id: Optional[int]) -> ToolSubscriptionEvent:
    end = state.get("next_charge_date") or (state["ends_at"].date() if state.get("ends_at") else None)
    start = _period_start(end, state.get("billing_interval"))
    return _event(tool_id=tool_id, credential_id=credential_id, kind="first_seen", state=state, at=at,
                  user_id=user_id, period_start=start, period_end=end,
                  details={"estimatedStart": bool(start)})


def history_events(prev: dict, new: dict, *, tool_id: int, credential_id: int, today: date, at: datetime,
                   user_id: Optional[int]) -> list:
    """What changed between two reports of the same account, as history rows."""
    events = []
    add = lambda kind, **kw: events.append(_event(tool_id=tool_id, credential_id=credential_id, kind=kind,  # noqa: E731
                                                  state=new, at=at, user_id=user_id, **kw))
    old_next, new_next = prev.get("next_charge_date"), new.get("next_charge_date")
    old_status, new_status = prev.get("status") or "active", new.get("status") or "active"
    same_currency = prev.get("currency") == new.get("currency")
    old_amount, new_amount = prev.get("amount"), new.get("amount")
    price_moved = (old_amount is not None and new_amount is not None
                   and (not same_currency or Decimal(f"{old_amount}") != Decimal(f"{new_amount}")))

    renewed = bool(old_next and new_next and new_next > old_next and today >= old_next - timedelta(days=1))
    if renewed:
        # The old period closed on its charge date and the next one began.
        details = {"from": old_next, "to": new_next}
        if price_moved:
            details.update(priceFrom=old_amount, currencyFrom=prev.get("currency"))
        add("renewed", period_start=old_next, period_end=new_next, details=details)
    elif old_next != new_next and new_next and new_status == old_status:
        add("date_changed", details={"from": old_next, "to": new_next})

    if new_status != old_status:
        if new_status == "cancelled":
            add("cancelled", details={"endsAt": new.get("ends_at"), "lastCharge": old_next})
        elif old_status == "cancelled" and new_status == "active":
            add("resumed", period_start=_period_start(new_next, new.get("billing_interval")), period_end=new_next,
                details={"estimatedStart": True})
        elif new_status == "past_due":
            add("past_due", details={"due": new_next or old_next})
        elif old_status == "past_due" and new_status == "active":
            add("payment_ok", details={})
        else:
            add("status_changed", details={"from": old_status, "to": new_status})

    if prev.get("plan_name") and new.get("plan_name") and prev["plan_name"] != new["plan_name"]:
        add("plan_changed", details={"from": prev["plan_name"], "to": new["plan_name"]})
    if prev.get("billing_interval") and new.get("billing_interval") and prev["billing_interval"] != new["billing_interval"]:
        add("interval_changed", details={"from": prev["billing_interval"], "to": new["billing_interval"]})
    if price_moved and not renewed:
        add("price_changed", details={"from": old_amount, "to": new_amount,
                                      "currencyFrom": prev.get("currency"), "currencyTo": new.get("currency")})
    return events


def record_tool_subscription(db: Session, *, tool_id: int, tool_name: str,
                             credential: Optional[ITPortalToolCredential], resolution: str,
                             parsed: dict, user_id: int,
                             now: Optional[datetime] = None) -> tuple[Optional[ToolSubscriptionSnapshot], dict]:
    """Store the subscription for `credential` and sync the account (only for
    a certain match). Returns (snapshot or None, changes applied)."""
    ensure_table(db)
    if credential is None or resolution not in SYNCABLE_RESOLUTIONS:
        return None, {}
    now = now or datetime.utcnow()
    # Round 11 (BUG-R11-B3-03): one report per account at a time. Two reports of the same shared
    # account (two people / tabs on the billing page) both diffed against the same old snapshot
    # and both wrote 'renewed' / 'price_changed' / 'first_seen'. The second now waits and diffs
    # against the first one's result (lock held until the caller's commit; no-op off Postgres).
    xact_lock(db, "tool-subscription", credential.id)
    row = db.query(ToolSubscriptionSnapshot).filter(ToolSubscriptionSnapshot.credential_id == credential.id).first()
    values = {
        "plan_name": parsed.get("plan"),
        "billing_interval": parsed.get("interval"),
        "amount": parsed.get("amount"),
        "currency": parsed.get("currency"),
        "status": parsed.get("status"),
        "next_charge_at": parsed.get("nextChargeAt"),
        "next_charge_date": parsed.get("nextChargeDate"),
        "ends_at": parsed.get("endsAt"),
    }
    if row is None:
        row = ToolSubscriptionSnapshot(tool_id=tool_id, credential_id=credential.id, first_seen_at=now,
                                       changed_at=now, **values)
        db.add(row)
        db.add(first_seen_event(tool_id=tool_id, credential_id=credential.id, state=_state(values), at=now,
                                user_id=user_id))
    else:
        # Keep a known plan name/price when this report lacks it.
        if values["plan_name"] is None:
            values["plan_name"] = row.plan_name
        if values["amount"] is None and row.currency == values["currency"]:
            values["amount"] = row.amount
        prev = _state(row)
        # Accounts stored before the history existed start theirs with how
        # they were first seen.
        if not db.query(ToolSubscriptionEvent.id).filter(ToolSubscriptionEvent.credential_id == credential.id).first():
            db.add(first_seen_event(tool_id=tool_id, credential_id=credential.id, state=prev,
                                    at=row.first_seen_at or now, user_id=row.reported_by))
        for event in history_events(prev, _state(values), tool_id=tool_id, credential_id=credential.id,
                                    today=now.date(), at=now, user_id=user_id):
            db.add(event)
        if any(getattr(row, key) != value for key, value in values.items()):
            row.changed_at = now
        for key, value in values.items():
            setattr(row, key, value)
    row.tool_id = tool_id
    row.external_account_id = parsed.get("externalAccountId") or row.external_account_id
    row.resolution = resolution
    row.field_names = parsed.get("fieldNames") or row.field_names
    row.reported_by = user_id
    row.last_seen_at = now
    changes = _sync_account(db, credential, parsed, user_id=user_id, tool_name=tool_name, at=now)
    return row, changes


def account_for_external_id(db: Session, tool_id: int, external_account_id: Optional[str]) -> Optional[int]:
    """The company account a tool account id (Claude organization) was matched to before."""
    if not external_account_id:
        return None
    ensure_table(db)
    row = (db.query(ToolSubscriptionSnapshot.credential_id)
           .filter(ToolSubscriptionSnapshot.tool_id == tool_id,
                   ToolSubscriptionSnapshot.external_account_id == external_account_id)
           .order_by(ToolSubscriptionSnapshot.last_seen_at.desc()).first())
    return row[0] if row else None


def latest_subscriptions(db: Session, credential_ids: Iterable[int]) -> dict:
    """{credential id: snapshot} for these accounts. Never breaks the page:
    returns {} if the table or query fails."""
    ids = [int(i) for i in credential_ids if i]
    if not ids:
        return {}
    try:
        ensure_table(db)
        with db.begin_nested():
            rows = db.query(ToolSubscriptionSnapshot).filter(ToolSubscriptionSnapshot.credential_id.in_(ids)).all()
        return {row.credential_id: row for row in rows}
    except Exception:  # noqa: BLE001 - a nicety on the page; never fail the listing
        logger.warning("Tool subscriptions unavailable", exc_info=True)
        return {}


def serialize_subscription(row: Optional[ToolSubscriptionSnapshot], tool_name: Optional[str] = None) -> Optional[dict]:
    if row is None:
        return None

    def iso(value):
        return value.isoformat() + "Z" if isinstance(value, datetime) else (value.isoformat() if value else None)

    return {
        "source": tool_name,
        "plan": row.plan_name,
        "interval": row.billing_interval,
        "amount": float(row.amount) if row.amount is not None else None,
        "currency": row.currency,
        "status": row.status,
        "nextChargeDate": iso(row.next_charge_date),
        "nextChargeAt": iso(row.next_charge_at),
        "endsAt": iso(row.ends_at),
        "lastSeenAt": iso(row.last_seen_at),
        "changedAt": iso(row.changed_at),
    }
