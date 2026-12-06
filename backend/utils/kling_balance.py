"""Kling credit balances as Kling reports them (Credit Details:
Remaining = Membership + Top-up + Bonus), for the dashboard's "credits left".

The extension forwards the `data` object of Kling's `/api/account/pointAndTicket`
response whenever Kling's page loads it. Its shape (amounts in hundredths of a
credit, times in epoch milliseconds):

    {"total": 2100,
     "points": [{"type": "reward", "name": "...", "amount": 20000, "balance": 2100,
                 "startTime": ..., "endTime": ...}, ...],
     "tickets": [{"type": "hq_5s", "amount": 3, "balance": 3, "endTime": ...}, ...],
     "nextApplyTime": ...}

parse_kling_points() turns it into the common shape of utils/tool_balance.py,
which stores and reads balances for every tool (per account). The storage
helpers are re-exported here for existing callers.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Optional

from utils.tool_balance import (  # noqa: F401  (re-exported for existing callers)
    EMPTY_FIELDS,
    MAX_REASONABLE_BALANCE,
    STALE_AFTER,
    company_account,
    latest_balances,
    record_tool_balance,
    safe_latest_balances,
    serialize_snapshot,
)

MAX_POTS = 50
MAX_TICKETS = 50

# How Kling's Credit Details groups pots. Unrecognised types count as bonus,
# which is what the dialog does for rewards and promotions.
_MEMBERSHIP_HINTS = ("member", "vip", "subscri", "daily", "plan")
_TOPUP_HINTS = ("purchase", "recharge", "topup", "top_up", "top-up", "buy", "pay", "order")


def _credits(hundredths) -> Optional[float]:
    try:
        value = float(hundredths)
    except (TypeError, ValueError):
        return None
    # Round 9 (BUG-B3-05, verifier): 'Infinity' / 'nan' are not credits (Postgres JSON
    # rejects Infinity - the balance push was a 500).
    return round(value / 100.0, 2) if math.isfinite(value) and value >= 0 else None


def _when(epoch_ms) -> Optional[datetime]:
    try:
        value = float(epoch_ms)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    try:
        moment = datetime.utcfromtimestamp(value / 1000.0)
    except (OverflowError, OSError, ValueError):  # 1e20 ms and similar (was a 500)
        return None
    return moment if datetime(2015, 1, 1) <= moment <= datetime(2100, 1, 1) else None


def _iso_when(epoch_ms) -> Optional[str]:
    moment = _when(epoch_ms)
    return moment.isoformat() + "Z" if moment else None


def pot_category(pot: dict) -> str:
    text = f"{pot.get('type') or ''} {pot.get('name') or ''}".lower()
    if any(h in text for h in _MEMBERSHIP_HINTS):
        return "membership"
    if any(h in text for h in _TOPUP_HINTS):
        return "topup"
    return "bonus"


def parse_kling_points(data) -> Optional[dict]:
    """Credits from a pointAndTicket `data` object, or None if it isn't one."""
    if not isinstance(data, dict):
        return None
    pots_raw = data.get("points") if isinstance(data.get("points"), list) else []
    pots = []
    by_category = {"membership": 0.0, "topup": 0.0, "bonus": 0.0}
    for pot in pots_raw[:MAX_POTS]:
        if not isinstance(pot, dict):
            continue
        left = _credits(pot.get("balance"))
        if left is None:
            continue
        category = pot_category(pot)
        by_category[category] += left
        pots.append({
            "category": category,
            "type": f"{pot.get('type') or ''}"[:40],
            "name": f"{pot.get('name') or ''}"[:120],
            "left": left,
            "granted": _credits(pot.get("amount")),
            "startsAt": _iso_when(pot.get("startTime")),
            "expiresAt": _iso_when(pot.get("endTime")),
        })
    total = _credits(data.get("total"))
    if total is None:
        total = round(sum(by_category.values()), 2) if pots else None
    if total is None or total > MAX_REASONABLE_BALANCE:
        return None

    tickets = []
    for ticket in (data.get("tickets") if isinstance(data.get("tickets"), list) else [])[:MAX_TICKETS]:
        if not isinstance(ticket, dict):
            continue
        try:
            left = int(ticket.get("balance") or 0)
        except (TypeError, ValueError, OverflowError):  # 1e999 / Infinity (verifier r1, 2026-11-30)
            continue
        if left <= 0:
            continue
        tickets.append({"type": f"{ticket.get('type') or ''}"[:40], "left": left,
                        "expiresAt": _iso_when(ticket.get("endTime"))})

    expiring = sorted(
        (p for p in pots if p["left"] > 0 and p["expiresAt"]),
        key=lambda p: p["expiresAt"],
    )
    return {
        **EMPTY_FIELDS,
        "total": total,
        "membership": round(by_category["membership"], 2),
        "topup": round(by_category["topup"], 2),
        "bonus": round(by_category["bonus"], 2),
        "pots": pots,
        "tickets": tickets,
        "soonestExpiryAt": expiring[0]["expiresAt"] if expiring else None,
        "soonestExpiryCredits": expiring[0]["left"] if expiring else None,
        "nextGrantAt": _iso_when(data.get("nextApplyTime")),
    }


# Kept for existing callers: storage is shared by every tool (utils/tool_balance.py).
record_kling_balance = record_tool_balance
