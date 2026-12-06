"""One definition of Kling generations and credits for every report (round 11).

ARCH-R11-01 / ARCH-R11-05: the Kling report (/api/reports/kling/*), Usage Intelligence,
the Credit Report, the AI Tool Usage workbook and the Tools usage report each decided
"which rows are generations", "which day they belong to" and "which credits are real"
their own way, so the same period showed different totals on different screens. They
all use this module now:

* day        - the event's IST ``event_date`` (never the ingest time);
* generation - the observed job (``network_generation``), or a row carrying a job id
               that no (kept) network_generation row has - a job only a history scan or
               a balance fallback saw. A bare click with no job id is a button press.
               A row the "recorded twice" dedupe dropped never counts, and never hides
               the job from its kept copy (BUG-R11-B5-04);
* credits    - the Tools usage report's rule (the most specific one):
               credits_burned when it is within 0..MAX_SANE_KLING_CREDITS - except a
               balance-difference guess with no expected cost behind it, and a "lock"
               estimate above MAX_EXPECTED_LOCK_CREDITS; when the recorded burn is absurd
               but the expected cost is plausible, the expected cost; a generate click
               that never recorded a burn counts its plausible expected cost; else 0.

On the test database (2026-12-02, 1,336 Kling rows) the credit rule gave exactly the
same total as the plain 0..3000 clamp the other reports used (30,179.16) - it only
stops them drifting apart on future edge rows.
"""
from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy import Integer, and_, case, cast, literal, or_, select
from sqlalchemy.orm import aliased

from models_new import ITPortalToolUsageEvent

KLING_TOOL_SLUGS = ("kling", "kling-ai", "klingai")
KLING_GENERATION_EVENT = "network_generation"   # the observed, settled generation
MAX_SANE_KLING_CREDITS = 3000                   # a captured value above this is garbage (e.g. a balance)
MAX_EXPECTED_LOCK_CREDITS = 300                 # a plausible per-job expected cost


def day_column(e=ITPortalToolUsageEvent):
    """The IST day a Kling event belongs to."""
    return e.event_date


def safe_credits_expr(e=ITPortalToolUsageEvent):
    """SQL: the credits a Kling usage-event row really burned (see the module docstring)."""
    return case(
        (
            and_(
                e.credits_burned >= 0,
                e.credits_burned <= MAX_SANE_KLING_CREDITS,
                or_(e.source.is_(None), e.source != "dom_balance_fallback", e.expected_credits >= 1),
                or_(e.source.is_(None), e.source != "expected_credit_lock",
                    e.credits_burned <= MAX_EXPECTED_LOCK_CREDITS),
            ),
            e.credits_burned,
        ),
        (
            and_(e.expected_credits > 0, e.expected_credits <= MAX_EXPECTED_LOCK_CREDITS,
                 e.credits_burned > MAX_SANE_KLING_CREDITS),
            e.expected_credits,
        ),
        (
            and_(e.source == "generate_intent", e.expected_credits > 0,
                 e.expected_credits <= MAX_EXPECTED_LOCK_CREDITS, e.credits_burned.is_(None)),
            e.expected_credits,
        ),
        else_=0,
    )


def safe_credits_value(credits_burned, expected_credits=None, source: Optional[str] = None) -> float:
    """The Python twin of safe_credits_expr (same branches, same NULL behaviour)."""

    def num(value):
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    burned, expected = num(credits_burned), num(expected_credits)
    if burned is not None and 0 <= burned <= MAX_SANE_KLING_CREDITS:
        fallback_ok = source != "dom_balance_fallback" or (expected is not None and expected >= 1)
        lock_ok = source != "expected_credit_lock" or burned <= MAX_EXPECTED_LOCK_CREDITS
        if fallback_ok and lock_ok:
            return burned
    if expected is not None and 0 < expected <= MAX_EXPECTED_LOCK_CREDITS:
        if burned is not None and burned > MAX_SANE_KLING_CREDITS:
            return expected
        if source == "generate_intent" and burned is None:
            return expected
    return 0.0


def is_generation_expr(e=ITPortalToolUsageEvent, drop_ids: Iterable[int] = ()):
    """SQL: whether a Kling usage-event row is one generation (see the module docstring).
    `drop_ids`: rows the "recorded twice" dedupe removed - they are filtered out by the
    caller and must not count as the job's network row here either."""
    other = aliased(ITPortalToolUsageEvent)
    has_network_row = (
        select(other.id)
        .where(other.tool_id == e.tool_id,
               other.generation_id == e.generation_id,
               other.event_type == KLING_GENERATION_EVENT)
    )
    drop = sorted({int(i) for i in drop_ids or ()})
    if drop:
        has_network_row = has_network_row.where(other.id.notin_(drop))
    return or_(
        e.event_type == KLING_GENERATION_EVENT,
        and_(e.generation_id.isnot(None), e.generation_id != "", ~has_network_row.exists()),
    )


def owner_expr(owners: dict, e=ITPortalToolUsageEvent):
    """SQL: who a Kling row counts for - the person who started a job recorded twice
    ({kept event id: user id} from the dedupe), else the row's own user."""
    whens = [(e.id == kept, literal(int(uid), Integer)) for kept, uid in sorted((owners or {}).items()) if uid is not None]
    if not whens:
        return e.user_id
    return case(*whens, else_=cast(e.user_id, Integer))
