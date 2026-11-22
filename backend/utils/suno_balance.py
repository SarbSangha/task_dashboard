"""Suno's own credit balance, for the dashboard's "credits left".

The extension forwards the credit fields of Suno's billing response
(GET https://suno.com/a/api/billing/info/ - formerly
studio-api-prod.suno.com/api/billing/info/), which Suno's web app loads on
every page. Shape seen live on 2026-11-19 (a free account):

    {"is_active": false, "subscription_type": false,      # paid plans: "pro", "premier", ...
     "total_credits_left": 100,                           # what Suno shows as credits remaining
     "monthly_limit": 100, "monthly_usage": 0,            # plan credits this period
     "credits": 0,                                        # extra (bought) credits on top
     "visuals_credits_left": 0,
     "download_usage": {"current_period_downloads_used": 0, "current_period_downloads_limit": 0,
                        "additional_download_remaining": 7, ...},
     "credit_rate_limit": {"available_credits": 50, ...}, ...}

parse_suno_billing() turns it into the common shape of utils/tool_balance.py,
which stores and reads balances per company account.
"""

from __future__ import annotations

from typing import Optional

from utils.tool_balance import EMPTY_FIELDS, MAX_REASONABLE_BALANCE, _iso, _iso_to_dt, _number

# The only fields the extension sends (and the server keeps looking at).
SUNO_BILLING_FIELDS = (
    "is_active", "is_past_due", "is_paused", "is_gifted", "subscription_type", "plan",
    "total_credits_left", "monthly_limit", "monthly_usage", "credits", "visuals_credits_left",
    "download_usage", "renews_on", "renewal_date", "period", "current_period_end", "cancel_on",
)


def _plan_name(info: dict) -> Optional[str]:
    plan = info.get("plan")
    if isinstance(plan, dict):
        plan = plan.get("name") or plan.get("plan_key") or plan.get("key")
    kind = plan or info.get("subscription_type")
    if kind in (False, None, "", "free"):
        return "Free"
    return f"{kind}".replace("_", " ").strip().title()[:80] or None


def parse_suno_billing(info, account_key: Optional[str] = None) -> Optional[dict]:
    """Credits from Suno's billing info, or None if it isn't one.
    Credits left = total_credits_left (plan credits left + extra credits)."""
    if not isinstance(info, dict):
        return None
    total = _number(info.get("total_credits_left"))
    if total is None or total > MAX_REASONABLE_BALANCE:
        return None
    limit = _number(info.get("monthly_limit"))
    used = _number(info.get("monthly_usage"))
    extra = _number(info.get("credits")) or 0.0
    plan_left = round(max(limit - (used or 0.0), 0.0), 2) if limit is not None else None

    pots = []
    if plan_left is not None:
        pots.append({"category": "membership", "type": "plan_credits", "name": "Plan credits", "left": plan_left,
                     "granted": limit, "startsAt": None, "expiresAt": None})
    if extra:
        pots.append({"category": "topup", "type": "extra_credits", "name": "Extra credits", "left": extra,
                     "granted": None, "startsAt": None, "expiresAt": None})

    tickets = []
    visuals = _number(info.get("visuals_credits_left"))
    if visuals is not None:
        tickets.append({"type": "Visual credits", "left": int(visuals), "expiresAt": None})
    downloads = info.get("download_usage")
    if isinstance(downloads, dict):
        period_left = max((_number(downloads.get("current_period_downloads_limit")) or 0.0)
                          - (_number(downloads.get("current_period_downloads_used")) or 0.0), 0.0)
        bought_left = _number(downloads.get("additional_download_remaining")) or 0.0
        tickets.append({"type": "Downloads", "left": int(period_left + bought_left), "expiresAt": None})

    renews = None
    for key in ("renews_on", "renewal_date", "current_period_end"):
        renews = _iso_to_dt(info.get(key))
        if renews:
            break

    return {
        **EMPTY_FIELDS,
        "total": round(total, 2),
        "membership": plan_left,
        "topup": round(extra, 2),
        "pots": pots,
        "tickets": tickets,
        "plan": _plan_name(info),
        "periodTotal": limit,
        "periodSpent": used,
        "renewsAt": _iso(renews),
        "externalAccountId": f"{account_key or ''}"[:80] or None,
    }
