"""Epidemic Sound's own credit balance, for the dashboard's "credits left".

Epidemic Sound's web app loads the workspace's credits on every page (the
"Credits - Balance" menu at the bottom left):

    GET https://www.epidemicsound.com/json/workspace/credits/info
        (header Epidemic-Workspace-Id: <workspace id>)

Shape seen live on 2026-11-19 (a Free workspace, "Balance 2,500"):

    {"workspace_id": "...", "total": 2500, "used": 0, "remaining": 2500,
     "renewal_policy": "periodic", "renews_at": "2026-11-21T06:41:24.578114Z",
     "renewable_total": 2500, "renewable_used": 0,     # the plan's credits this period
     "otc_total": 0, "otc_used": 0}                    # one-time (bought) credits

parse_epidemicsound_credits() turns it into the common shape of
utils/tool_balance.py, which stores and reads balances per company account.
"""

from __future__ import annotations

from typing import Optional

from utils.tool_balance import EMPTY_FIELDS, MAX_REASONABLE_BALANCE, _iso, _iso_to_dt, _number

EPIDEMIC_CREDIT_FIELDS = (
    "workspace_id", "total", "used", "remaining", "renewal_policy", "renews_at",
    "renewable_total", "renewable_used", "otc_total", "otc_used",
)


def parse_epidemicsound_credits(info, plan_name: Optional[str] = None) -> Optional[dict]:
    """Credits from Epidemic Sound's /json/workspace/credits/info, or None if it isn't one.
    Credits left = remaining (plan credits left + one-time credits left)."""
    if not isinstance(info, dict):
        return None
    remaining = _number(info.get("remaining"))
    if remaining is None or remaining > MAX_REASONABLE_BALANCE:
        return None
    plan_total = _number(info.get("renewable_total"))
    plan_used = _number(info.get("renewable_used")) or 0.0
    otc_total = _number(info.get("otc_total")) or 0.0
    otc_used = _number(info.get("otc_used")) or 0.0
    plan_left = round(max(plan_total - plan_used, 0.0), 2) if plan_total is not None else None
    otc_left = round(max(otc_total - otc_used, 0.0), 2)
    periodic = f"{info.get('renewal_policy') or ''}".lower() == "periodic"
    renews_at = _iso(_iso_to_dt(info.get("renews_at"))) if periodic else None

    pots = []
    if plan_left is not None:
        pots.append({"category": "membership", "type": "renewable", "name": "Plan credits", "left": plan_left,
                     "granted": plan_total, "startsAt": None, "expiresAt": None})
    if otc_total:
        pots.append({"category": "topup", "type": "one_time", "name": "One-time credits", "left": otc_left,
                     "granted": otc_total, "startsAt": None, "expiresAt": None})

    total = _number(info.get("total"))
    used = _number(info.get("used"))
    return {
        **EMPTY_FIELDS,
        "total": round(remaining, 2),
        "membership": plan_left,
        "topup": otc_left,
        "pots": pots,
        "plan": f"{plan_name or ''}".strip()[:80] or None,
        "periodTotal": plan_total if plan_total is not None else total,
        "periodSpent": plan_used if plan_total is not None else used,
        "renewsAt": renews_at,
        "nextGrantAt": renews_at,
        "externalAccountId": f"{info.get('workspace_id') or ''}"[:80] or None,
    }
