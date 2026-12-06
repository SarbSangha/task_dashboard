"""Credits left per tool account, as each tool itself reports them - the
dashboard's "credits left" (Usage & Spend card, Tool Renewals, RMW AI).

A tool can have several company accounts, so every balance is stored and read
per account (ToolCreditBalanceSnapshot.credential_id) and only summed per tool
for display. The browser extension forwards a tool's own balance response
whenever the tool's page loads it; a per-tool parser turns it into the common
shape below, and record_tool_balance() stores it (a new row only when the
balance changed).

Common parsed shape (credits, not the tool's internal units):
    total               credits left now
    membership/topup/bonus   split, where the tool reports one (Kling)
    plan, periodTotal, periodSpent, renewsAt   plan and billing period (Freepik)
    pots, tickets, soonestExpiryAt, soonestExpiryCredits, nextGrantAt
    externalAccountId   the tool's own id for the account (Freepik walletId)

Parsers: utils/kling_balance.parse_kling_points, parse_freepik_wallet and
parse_heygen_usage, parse_elevenlabs_subscription, parse_higgsfield_credits
and parse_flow_credits below.
"""

from __future__ import annotations

import math
import logging
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from models_new import ITPortalToolAudit, ITPortalToolCredential, ToolCreditBalanceSnapshot

logger = logging.getLogger(__name__)

MAX_REASONABLE_BALANCE = 10_000_000      # credits; anything above is a parse error
STALE_AFTER = timedelta(hours=24)
LAUNCH_LOOKBACK = timedelta(hours=24)

EMPTY_FIELDS = {
    "membership": None, "topup": None, "bonus": None, "pots": [], "tickets": [],
    "soonestExpiryAt": None, "soonestExpiryCredits": None, "nextGrantAt": None,
    "plan": None, "periodTotal": None, "periodSpent": None, "renewsAt": None, "externalAccountId": None,
}


def _number(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # Round 9 (BUG-B3-05): also rejects Infinity / 1e999 (int(inf) raised OverflowError
    # -> 500) and anything above the sane cap.
    if not math.isfinite(number) or number < 0 or number > MAX_REASONABLE_BALANCE:
        return None
    return number


def _iso_to_dt(value) -> Optional[datetime]:
    if not value:
        return None
    text = f"{value}".strip().rstrip("Z").replace(" ", "T")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.replace(tzinfo=None) - (moment.utcoffset() or timedelta(0))
    return moment if datetime(2015, 1, 1) <= moment <= datetime(2100, 1, 1) else None


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() + "Z" if value else None


# ── Freepik / Magnific ───────────────────────────────────────────────────

def parse_freepik_wallet(wallet) -> Optional[dict]:
    """Credits from Magnific's /app/api/wallet response (plain credits):
    {"walletId", "productName": "Premium+", "credits": 14625, "totalCredits": 45000,
     "creditsSpend": 30375, "availablePoolCredits": 0, "nextBillingDate": "2026-11-12 07:16:03", ...}.
    None if it isn't one."""
    if not isinstance(wallet, dict):
        return None
    credits = _number(wallet.get("credits"))
    if credits is None or credits > MAX_REASONABLE_BALANCE:
        return None
    pool = _number(wallet.get("availablePoolCredits")) or 0.0
    period_total = _number(wallet.get("totalCredits"))
    period_spent = _number(wallet.get("creditsSpend"))
    renews_at = _iso_to_dt(wallet.get("nextBillingDate")) or _iso_to_dt(wallet.get("creditsNextReset"))
    pots = []
    if pool:
        pots.append({"category": "pool", "type": "team_pool", "name": "Team pool", "left": pool,
                     "granted": _number(wallet.get("totalPoolCredits")), "startsAt": None, "expiresAt": None})
    return {
        **EMPTY_FIELDS,
        "total": round(credits, 2),
        "pots": pots,
        "plan": f"{wallet.get('productName') or wallet.get('product') or ''}"[:80] or None,
        "periodTotal": period_total,
        "periodSpent": period_spent,
        "renewsAt": _iso(renews_at),
        "externalAccountId": f"{wallet.get('walletId') or ''}"[:80] or None,
    }


# ── HeyGen ───────────────────────────────────────────────────────────────

HEYGEN_FREE_CREDIT_LABELS = {
    "avatar_iv_free_credit": "Avatar IV",
    "video_upscale_free_credit": "Video upscale",
    "hyperframes_render_free_credit": "Hyperframes render",
    "hyperframes_api_render_free_credit": "Hyperframes API render",
    "podcast_free_credit": "Podcast",
    "b_roll_free_credit": "B-roll",
    "hyperion_render_free_credit": "Hyperion render",
}


def parse_heygen_usage(usage) -> Optional[dict]:
    """Credits from HeyGen's /v1/space/usage.member, as the extension trims it:
    {"workspaceId", "tier": "creator", "price": 29, "period": "month", "expiredTs": 1796367981,
     "quotas": {"plan_credit": {"amount": 573, "total": 600}, "avatar_iv_free_credit": {...}, ...}}.
    Credits left = the plan credits plus any rollover credits (Usage & History:
    "573 remaining"); the free per-feature credits are listed as tickets."""
    if not isinstance(usage, dict) or not isinstance(usage.get("quotas"), dict):
        return None
    quotas = usage["quotas"]
    plan = quotas.get("plan_credit") if isinstance(quotas.get("plan_credit"), dict) else None
    left = _number(plan.get("amount")) if plan else None
    if left is None or left > MAX_REASONABLE_BALANCE:
        return None
    period_total = _number(plan.get("total"))
    pots = [{"category": "plan", "type": "plan_credit", "name": "Monthly credits", "left": left,
             "granted": period_total, "startsAt": None, "expiresAt": None}]
    for key, value in quotas.items():           # rollover credits, when the account has any
        if "rollover" in key and isinstance(value, dict) and _number(value.get("amount")):
            pots.append({"category": "rollover", "type": key[:40], "name": "Rollover credits",
                         "left": _number(value.get("amount")), "granted": _number(value.get("total")),
                         "startsAt": None, "expiresAt": None})
    total = round(sum(p["left"] for p in pots), 2)
    tickets = []
    for key, value in quotas.items():
        if key.endswith("_free_credit") and isinstance(value, dict):
            amount = _number(value.get("amount"))
            if amount:
                tickets.append({"type": HEYGEN_FREE_CREDIT_LABELS.get(key, key.replace("_", " "))[:40],
                                "left": int(amount), "expiresAt": None})
    try:
        renews = datetime.utcfromtimestamp(float(usage.get("expiredTs"))) if usage.get("expiredTs") else None
    except (TypeError, ValueError, OverflowError):
        renews = None
    tier = f"{usage.get('planName') or usage.get('tier') or ''}".strip()
    return {
        **EMPTY_FIELDS,
        "total": total,
        "pots": pots,
        "tickets": tickets,
        "plan": tier.replace("_", " ").title()[:80] or None,
        "periodTotal": period_total,
        "periodSpent": round(period_total - left, 2) if period_total is not None else None,
        "renewsAt": _iso(renews) if renews and datetime(2015, 1, 1) <= renews <= datetime(2100, 1, 1) else None,
        "externalAccountId": f"{usage.get('workspaceId') or ''}"[:80] or None,
    }


# ── ElevenLabs ───────────────────────────────────────────────────────────

def parse_elevenlabs_subscription(subscription, workspace_id: Optional[str] = None) -> Optional[dict]:
    """Credits from ElevenLabs' /v1/user/subscription (credits are "characters"):
    {"tier": "creator", "character_count": 12000 (used), "character_limit": 100000,
     "next_character_count_reset_unix": 1796494002, "billing_period": "monthly_period", ...}.
    Credits left = limit - used. None if it isn't one."""
    if not isinstance(subscription, dict):
        return None
    limit = _number(subscription.get("character_limit"))
    used = _number(subscription.get("character_count"))
    if limit is None or limit > MAX_REASONABLE_BALANCE:
        return None
    used = used or 0.0
    try:
        reset_ts = subscription.get("next_character_count_reset_unix")
        renews = datetime.utcfromtimestamp(float(reset_ts)) if reset_ts else None
    except (TypeError, ValueError, OverflowError):
        renews = None
    tier = f"{subscription.get('tier') or ''}".strip()
    return {
        **EMPTY_FIELDS,
        "total": round(max(limit - used, 0.0), 2),
        "plan": tier.replace("_", " ").title()[:80] or None,
        "periodTotal": limit,
        "periodSpent": used,
        "renewsAt": _iso(renews) if renews and datetime(2015, 1, 1) <= renews <= datetime(2100, 1, 1) else None,
        "externalAccountId": f"{workspace_id or ''}"[:80] or None,
    }


# ── Higgsfield ───────────────────────────────────────────────────────────

def parse_higgsfield_credits(credits) -> Optional[dict]:
    """Credits from Higgsfield's signed-in user object (fnf-api-gw /fnf/user,
    plain credits): {"plan_type": "free", "subscription_credits": 0 (monthly
    left), "total_plan_credits": 10, "package_credits": 0 (bought),
    "bonus_credits": 0, "bonus_credits_expire_at": null, "daily_credits": 0,
    "next_credit_allocation_at": null, "workspace_id": "..."}.
    Credits left = monthly + bought + bonus + daily (Settings -> Subscription
    shows the monthly part as "Monthly credits left 0 / 10")."""
    if not isinstance(credits, dict):
        return None
    monthly = _number(credits.get("subscription_credits"))
    if monthly is None:
        return None
    bought = _number(credits.get("package_credits")) or 0.0
    bonus = _number(credits.get("bonus_credits")) or 0.0
    daily = _number(credits.get("daily_credits")) or 0.0
    total = round(monthly + bought + bonus + daily, 2)
    if total > MAX_REASONABLE_BALANCE:
        return None
    plan_total = _number(credits.get("total_plan_credits"))
    bonus_expires = _iso(_iso_to_dt(credits.get("bonus_credits_expire_at")))
    pots = [
        {"category": category, "type": key, "name": name, "left": left, "granted": granted,
         "startsAt": None, "expiresAt": expires}
        for category, key, name, left, granted, expires in (
            ("membership", "subscription_credits", "Monthly credits", monthly, plan_total, None),
            ("topup", "package_credits", "Bought credits", bought, None, None),
            ("bonus", "bonus_credits", "Bonus credits", bonus, None, bonus_expires),
            ("bonus", "daily_credits", "Daily credits", daily, None, None),
        )
        if left or category == "membership"
    ]
    plan = f"{credits.get('plan_type') or ''}".strip()
    return {
        **EMPTY_FIELDS,
        "total": total,
        "membership": monthly,
        "topup": bought,
        "bonus": round(bonus + daily, 2),
        "pots": pots,
        "plan": plan.replace("_", " ").title()[:80] or None,
        "periodTotal": plan_total,
        "periodSpent": round(max(plan_total - monthly, 0.0), 2) if plan_total is not None else None,
        "renewsAt": _iso(_iso_to_dt(credits.get("next_credit_allocation_at")) or _iso_to_dt(credits.get("plan_ends_at"))),
        "soonestExpiryAt": bonus_expires if bonus else None,
        "soonestExpiryCredits": bonus if bonus and bonus_expires else None,
        "externalAccountId": f"{credits.get('workspace_id') or ''}"[:80] or None,
    }


FLOW_DAILY_FREE_CREDITS = 50     # every Google account, subscribed or not (Flow help: "Manage your Google Flow credits")


def parse_flow_credits(raw, account_key: Optional[str] = None) -> Optional[dict]:
    """Credits from Google Flow's own balance call (flow.google.com batchexecute,
    rpc nzlxg on 2026-11-06), a positional array, e.g. a free account:
        [50, 3, 4, 1, null, 50, [1793949954, 176640000]]
    [0] credits left - the "50 AI credits" of the account menu;
    [5] of those, the daily credits still left today (both fell 50 -> 46
        together after a 4-credit generation, 2026-11-06). The daily
        allowance itself is 50 for everyone (Flow help); a Google AI plan
        adds monthly credits on top, so [0] can exceed [5] - then there is no
        "of 50" figure, only the split.
    [6] is a time Google does not document (not the refill: the daily refill
    starts with the first generation of the day), so it is not shown.
    account_key: the tool's own id for the account - a hash of the signed-in
    Google login (Flow's response carries none)."""
    def plain_number(value) -> Optional[float]:
        return _number(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    if not isinstance(raw, (list, tuple)) or len(raw) < 6:
        return None
    left = plain_number(raw[0])
    if left is None or left > MAX_REASONABLE_BALANCE:
        return None
    daily_left = plain_number(raw[5])
    if daily_left is not None and not daily_left <= min(left, FLOW_DAILY_FREE_CREDITS):
        daily_left = None                       # not the shape seen live - keep the total only
    other = round(left - daily_left, 2) if daily_left is not None else None
    daily_only = daily_left is not None and other == 0
    pots = [{"category": "bonus", "type": "daily_credits", "name": "Daily credits", "left": daily_left,
             "granted": FLOW_DAILY_FREE_CREDITS, "startsAt": None, "expiresAt": None}] if daily_left is not None else []
    if other:
        pots.append({"category": "membership", "type": "plan_credits", "name": "Plan / AI credits", "left": other,
                     "granted": None, "startsAt": None, "expiresAt": None})
    return {
        **EMPTY_FIELDS,
        "total": left,
        "membership": other,
        "bonus": daily_left,
        "pots": pots,
        "plan": "Daily credits" if daily_only else None,
        "periodTotal": FLOW_DAILY_FREE_CREDITS if daily_only else None,
        "periodSpent": round(FLOW_DAILY_FREE_CREDITS - daily_left, 2) if daily_only else None,
        "externalAccountId": f"{account_key or ''}"[:80] or None,
    }


# ── Accounts ─────────────────────────────────────────────────────────────

def company_account(credential: Optional[ITPortalToolCredential], db: Session) -> Optional[ITPortalToolCredential]:
    """A person's seat stands for the company account it is linked to."""
    if credential is None:
        return None
    if credential.scope == "user" and credential.linked_credential_id:
        return db.get(ITPortalToolCredential, credential.linked_credential_id) or credential
    return credential


def resolve_balance_account(db: Session, *, tool_id: int, user_id: int, explicit_credential_id: Optional[int],
                            external_account_id: Optional[str], fallback) -> tuple:
    """(company account, how it was resolved), most certain first:
    "explicit"  the account the extension logged in with;
    "account"   an account this tool account id (e.g. Freepik walletId) was matched to before;
    "launch"    the account this person last launched from the dashboard (launch audit, 24 h);
    "inferred"  the person's assigned account (fallback(credential_id or None)), shown as matched.
    """
    if int(explicit_credential_id or 0) > 0:
        return company_account(fallback(explicit_credential_id), db), "explicit"
    if external_account_id:
        known = (
            db.query(ToolCreditBalanceSnapshot.credential_id)
            .filter(ToolCreditBalanceSnapshot.tool_id == tool_id,
                    ToolCreditBalanceSnapshot.external_account_id == external_account_id,
                    ToolCreditBalanceSnapshot.credential_id.isnot(None),
                    ToolCreditBalanceSnapshot.credential_resolution.in_(("explicit", "launch", "account")))
            .order_by(ToolCreditBalanceSnapshot.last_seen_at.desc())
            .first()
        )
        if known:
            return company_account(db.get(ITPortalToolCredential, known[0]), db), "account"
    last_launch = (
        db.query(ITPortalToolAudit.credential_id)
        .filter(ITPortalToolAudit.action == "tool_launched", ITPortalToolAudit.tool_id == tool_id,
                ITPortalToolAudit.actor_id == user_id, ITPortalToolAudit.credential_id.isnot(None),
                ITPortalToolAudit.created_at >= datetime.utcnow() - LAUNCH_LOOKBACK)
        .order_by(ITPortalToolAudit.created_at.desc())
        .first()
    )
    if last_launch:
        return company_account(fallback(last_launch[0]), db), "launch"
    return company_account(fallback(None), db), "inferred"


# ── Storage ──────────────────────────────────────────────────────────────

def _same_balance(row: ToolCreditBalanceSnapshot, parsed: dict) -> bool:
    return (
        row.total_credits == parsed["total"]
        and (row.membership_credits, row.topup_credits, row.bonus_credits)
        == (parsed["membership"], parsed["topup"], parsed["bonus"])
        and (row.tickets_json or []) == (parsed["tickets"] or [])
        and (row.plan_name, row.period_total_credits, row.period_spent_credits)
        == (parsed["plan"], parsed["periodTotal"], parsed["periodSpent"])
        and _iso(row.renews_at) == parsed["renewsAt"]
    )


def record_tool_balance(db: Session, *, tool_id: int, credential: Optional[ITPortalToolCredential],
                        resolution: str, scope: str, parsed: dict, user_id: int,
                        now: Optional[datetime] = None) -> tuple:
    """(snapshot, changed). Writes a new snapshot when the account's balance
    differs from its latest one; otherwise only refreshes last_seen_at.
    Does not commit."""
    parsed = {**EMPTY_FIELDS, **parsed}
    now = now or datetime.utcnow()
    credential_id = credential.id if credential is not None else None
    latest = (
        db.query(ToolCreditBalanceSnapshot)
        .filter(ToolCreditBalanceSnapshot.tool_id == tool_id,
                ToolCreditBalanceSnapshot.credential_id == credential_id,
                ToolCreditBalanceSnapshot.scope == scope)
        .order_by(ToolCreditBalanceSnapshot.captured_at.desc(), ToolCreditBalanceSnapshot.id.desc())
        .first()
    )
    if latest is not None and _same_balance(latest, parsed):
        latest.last_seen_at = now
        latest.reported_by = user_id
        if parsed["externalAccountId"] and not latest.external_account_id:
            latest.external_account_id = parsed["externalAccountId"]
        return latest, False
    snapshot = ToolCreditBalanceSnapshot(
        tool_id=tool_id,
        credential_id=credential_id,
        credential_resolution=resolution,
        scope=scope,
        external_account_id=parsed["externalAccountId"],
        total_credits=parsed["total"],
        membership_credits=parsed["membership"],
        topup_credits=parsed["topup"],
        bonus_credits=parsed["bonus"],
        plan_name=parsed["plan"],
        period_total_credits=parsed["periodTotal"],
        period_spent_credits=parsed["periodSpent"],
        renews_at=_iso_to_dt(parsed["renewsAt"]),
        soonest_expiry_at=_iso_to_dt(parsed["soonestExpiryAt"]),
        soonest_expiry_credits=parsed["soonestExpiryCredits"],
        next_grant_at=_iso_to_dt(parsed["nextGrantAt"]),
        pots_json=parsed["pots"],
        tickets_json=parsed["tickets"],
        reported_by=user_id,
        captured_at=now,
        last_seen_at=now,
    )
    db.add(snapshot)
    return snapshot, True


def serialize_snapshot(snapshot: Optional[ToolCreditBalanceSnapshot], now: Optional[datetime] = None) -> Optional[dict]:
    if snapshot is None:
        return None
    now = now or datetime.utcnow()
    return {
        "total": snapshot.total_credits,
        "membership": snapshot.membership_credits,
        "topup": snapshot.topup_credits,
        "bonus": snapshot.bonus_credits,
        "plan": snapshot.plan_name,
        "periodTotal": snapshot.period_total_credits,
        "periodSpent": snapshot.period_spent_credits,
        "renewsAt": _iso(snapshot.renews_at),
        "tickets": snapshot.tickets_json or [],
        "pots": snapshot.pots_json or [],
        "soonestExpiryAt": _iso(snapshot.soonest_expiry_at),
        "soonestExpiryCredits": snapshot.soonest_expiry_credits,
        "nextGrantAt": _iso(snapshot.next_grant_at),
        "scope": snapshot.scope,
        "capturedAt": _iso(snapshot.captured_at),       # when the balance last changed
        "lastSeenAt": _iso(snapshot.last_seen_at),       # when the tool last reported it
        "stale": bool(snapshot.last_seen_at and now - snapshot.last_seen_at > STALE_AFTER),
        "accountGuessed": snapshot.credential_resolution == "inferred",
    }


def latest_balances(db: Session, credential_ids: Optional[Iterable[int]] = None, scope: Optional[str] = None) -> dict:
    """{credential id: latest snapshot} - per account, the most recently seen.
    scope None = any workspace (each account normally reports one)."""
    newest = (
        db.query(ToolCreditBalanceSnapshot.credential_id,
                 func.max(ToolCreditBalanceSnapshot.last_seen_at).label("seen"))
        .filter(ToolCreditBalanceSnapshot.credential_id.isnot(None))
    )
    if scope:
        newest = newest.filter(ToolCreditBalanceSnapshot.scope == scope)
    if credential_ids is not None:
        ids = [int(i) for i in credential_ids]
        if not ids:
            return {}
        newest = newest.filter(ToolCreditBalanceSnapshot.credential_id.in_(ids))
    newest = newest.group_by(ToolCreditBalanceSnapshot.credential_id).subquery()
    rows = (
        db.query(ToolCreditBalanceSnapshot)
        .join(newest, (ToolCreditBalanceSnapshot.credential_id == newest.c.credential_id)
              & (ToolCreditBalanceSnapshot.last_seen_at == newest.c.seen))
        .all()
    )
    out = {}
    for row in rows:
        current = out.get(row.credential_id)
        if current is None or row.id > current.id:
            out[row.credential_id] = row
    return out


def safe_latest_balances(db: Session, credential_ids: Optional[Iterable[int]] = None, scope: Optional[str] = None) -> dict:
    """latest_balances that can never break the page around it: before the
    snapshot table exists (migrations not run yet) it returns {}. Runs in a
    savepoint so a failed query does not poison the caller's transaction."""
    try:
        with db.begin_nested():
            return latest_balances(db, credential_ids, scope)
    except Exception:  # noqa: BLE001 - "credits left" is an extra; the page must still load
        logger.warning("Tool live balances unavailable", exc_info=True)
        return {}
