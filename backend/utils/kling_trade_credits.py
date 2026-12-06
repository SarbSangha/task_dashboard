"""Kling's own credit ledger (Credit Details -> Consumed) as the source of truth
for what each Kling generation cost.

The browser extension estimates a generation's cost at click time (the price on
the Generate button, or the drop in the visible credit balance). That estimate
is sometimes wrong - e.g. 1-5 recorded for a 25-50 credit video. Kling's ledger
(`/api/account/trade`) lists every charge with the generation's task id and the
exact amount, in hundredths of a credit (-2500 = 25 credits charged).

The extension forwards ledger rows whenever Kling's page loads them (opening
Credit Details, switching its tabs, paging). This module matches each row to an
existing Kling generation by task id and records the charged credits on it and
on its usage event. It never creates a record (a row for a generation the
dashboard has not captured is skipped), never overrides credits an admin
entered, and marks corrected events so a later click-time estimate cannot
replace the ledger value (see routers/it_tools_router.py).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from models_new import GenerationRecord, ITPortalToolAudit, ITPortalToolUsageEvent

KLING_PROVIDER = "kling"
LEDGER_SOURCE = "kling_trade_history"
LEDGER_METADATA_KEY = "klingTradeCredits"   # on the usage event: the ledger value it now carries
MAX_LEDGER_CREDITS = 3000                    # same sanity ceiling as MAX_REASONABLE_KLING_CREDIT_BURN


def ledger_credits(amount) -> Optional[float]:
    """Credits charged by one ledger row: amounts are hundredths of a credit and
    negative for a charge (-2500 -> 25.0). None for anything that isn't a charge."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    if value >= 0:
        return None
    credits = round(-value / 100.0, 2)
    return credits if 0 < credits <= MAX_LEDGER_CREDITS else None


def is_ledger_confirmed(event: Optional[ITPortalToolUsageEvent]) -> bool:
    meta = getattr(event, "metadata_json", None)
    return isinstance(meta, dict) and isinstance(meta.get(LEDGER_METADATA_KEY), dict)


def _normalize_task_id(value) -> Optional[str]:
    text = f"{value or ''}".strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text if text.isdigit() and 6 <= len(text) <= 32 else None


def apply_kling_trade_rows(db: Session, rows: Iterable[dict], *, actor_id: int, tool_id: Optional[int] = None,
                           may_update=None) -> dict:
    """Record the ledger's charged credits on matching Kling generations.
    Does not commit. Returns counts per outcome and the corrections made.

    may_update(record, event) -> bool (round 9, SEC-B3-08): when given, only the
    generations it allows are touched - the reporter must be using that Kling
    account; anything else is counted as notAllowed and left as it is."""
    charged: dict = defaultdict(float)
    details: dict = {}
    ignored = 0
    seen_rows: set = set()
    for row in rows or []:
        if not isinstance(row, dict):
            ignored += 1
            continue
        kind = f"{row.get('type') or 'consume'}".strip().lower()
        task_id = _normalize_task_id(row.get("taskId"))
        credits = ledger_credits(row.get("amount"))
        if kind != "consume" or task_id is None or credits is None:
            ignored += 1
            continue
        # SEC-022 (round 10): the rows come from the Kling page and are claims, not facts.
        # The same row repeated in one report was added up again (one forged batch could
        # multiply a generation's cost); a real split charge differs in time or amount.
        row_key = (task_id, row.get("amount"), row.get("createTime"))
        if row_key in seen_rows:
            ignored += 1
            continue
        seen_rows.add(row_key)
        charged[task_id] += credits          # a task is normally charged once; sum if Kling split it
        details.setdefault(task_id, {"createTime": row.get("createTime"), "taskType": row.get("taskType")})
    # SEC-022 (round 10): one generation's total stays within the same sanity ceiling as a row.
    for task_id in [t for t, c in charged.items() if c > MAX_LEDGER_CREDITS]:
        charged.pop(task_id)
        details.pop(task_id, None)
        ignored += 1

    summary = {"rows": 0, "matched": 0, "corrected": 0, "unchanged": 0, "notCaptured": 0,
               "adminSet": 0, "notAllowed": 0, "ignoredRows": ignored, "corrections": []}
    if not charged:
        return summary
    summary["rows"] = len(charged)

    records = (
        db.query(GenerationRecord)
        .filter(GenerationRecord.provider == KLING_PROVIDER, GenerationRecord.provider_task_id.in_(list(charged)))
        .all()
    )
    by_task = {r.provider_task_id: r for r in records}
    now_iso = datetime.utcnow().isoformat() + "Z"

    for task_id, credits in charged.items():
        credits = round(credits, 2)
        record = by_task.get(task_id)
        if record is None:
            summary["notCaptured"] += 1
            continue
        summary["matched"] += 1
        if record.admin_credits is not None:
            summary["adminSet"] += 1          # an admin's figure stands
            continue
        event = db.get(ITPortalToolUsageEvent, record.source_usage_event_id) if record.source_usage_event_id else None
        if may_update is not None and not may_update(record, event):
            summary["notAllowed"] += 1        # not an account this reporter is using
            continue
        before = record.credits_burned
        event_before = event.credits_burned if event is not None else None
        confirmed = is_ledger_confirmed(event)
        if before == credits and (event is None or (event_before == credits and confirmed)):
            summary["unchanged"] += 1
            continue

        record.credits_burned = credits
        if event is not None:
            event.credits_burned = credits
            meta = dict(event.metadata_json or {})
            meta[LEDGER_METADATA_KEY] = {
                "credits": credits,
                "taskId": task_id,
                "createTime": details[task_id]["createTime"],
                "taskType": details[task_id]["taskType"],
                "previousCredits": event_before,
                "syncedAt": now_iso,
            }
            meta["creditSource"] = LEDGER_SOURCE
            event.metadata_json = meta
        if before != credits:
            summary["corrected"] += 1
            summary["corrections"].append({"taskId": task_id, "from": before, "to": credits})
            db.add(ITPortalToolAudit(
                actor_id=actor_id,
                action="kling_credits_from_ledger",
                tool_id=tool_id,
                credential_id=getattr(event, "credential_id", None),
                details_json={"taskId": task_id, "generationRecordId": record.id, "from": before, "to": credits,
                              "taskType": details[task_id]["taskType"], "source": LEDGER_SOURCE},
            ))
        else:
            summary["unchanged"] += 1         # value already right; the event is now marked confirmed
    summary["corrections"] = summary["corrections"][:50]
    return summary
