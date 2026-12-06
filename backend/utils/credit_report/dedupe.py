"""
Credit Consumption Report - Kling generations recorded twice.

One Kling job (one generation_id) can reach the database more than once:
the browser that clicked Generate records it at submit time
(generate_intent / expected_credit_lock / xhr_response), and any browser
that later scans the Kling history records it again
(asset_history_discovered). Each copy carries the job's full credits, so
summing them counts one charge two or more times - and the copies can sit
under different people.

Rule, among a job's Charged rows in the report period:

* keep the earliest row from the person who started the job (a submit-time
  source); drop the rest;
* a job seen only by history scans keeps its earliest row, credited to the
  one person who started Kling jobs on that account during the period, or
  to nobody ("Unknown user (imported history)") when that is not exactly
  one person - and is flagged "owner uncertain".

Charged Kling rows with no generation_id cannot be checked; they are kept
and listed. Rows with no client are skipped: the report leaves them out
entirely (see facts.py). Read-only: the database is never changed, the report just
leaves the dropped rows out (see facts._kling_select).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from models_new import ITPortalTool, ITPortalToolUsageEvent, User

# dom_balance_fallback is the click itself when the submit response was
# missed (53 of 254 click cards, 2026-10-15..21) - still the person who ran it.
STARTER_SOURCES = frozenset({"generate_intent", "expected_credit_lock", "xhr_response", "dom_balance_fallback"})
HISTORY_SOURCE = "asset_history_discovered"


@dataclass(frozen=True)
class KlingRow:
    id: int
    user_id: Optional[int]
    source: str
    credits: float
    created_at: object
    day: Optional[date]
    account: Optional[int]
    job: Optional[str]


@dataclass
class RecordedTwice:
    """One Kling job recorded more than once: the row kept and the rows removed."""

    job: str
    day: Optional[date]
    kept: KlingRow
    owner_id: Optional[int]            # who the kept row is credited to (None = Unknown user)
    removed: list                      # [KlingRow]
    owner_uncertain: bool

    @property
    def removed_credits(self) -> float:
        return sum(r.credits for r in self.removed)


@dataclass
class KlingDedup:
    jobs: list = field(default_factory=list)         # [RecordedTwice]
    no_job_id: list = field(default_factory=list)    # [KlingRow] Charged rows that cannot be checked
    names: dict = field(default_factory=dict)        # user id -> display name (for Data Quality)

    @property
    def drop_ids(self) -> set:
        return {r.id for j in self.jobs for r in j.removed}

    @property
    def owner_override(self) -> dict:
        """{kept event id: credited user id or None}, only where it differs from the row's own user."""
        return {j.kept.id: j.owner_id for j in self.jobs if j.owner_id != j.kept.user_id}

    @property
    def removed_rows(self) -> int:
        return sum(len(j.removed) for j in self.jobs)

    @property
    def removed_credits(self) -> float:
        return sum(j.removed_credits for j in self.jobs)

    @property
    def uncertain(self) -> list:
        return [j for j in self.jobs if j.owner_uncertain]


def find_recorded_twice(db: Session, start: date, end: date, *, kling_slugs, sane_max: float,
                        is_charged, has_client=None, name_of=None, ignore_users=()) -> KlingDedup:
    """Kling jobs recorded more than once among Charged rows with an IST
    event_date in [start, end]. `is_charged(raw status)` is the report's own
    charge rule; `has_client(raw client)` its no-client rule (default: not
    blank); `name_of(user id, raw name)` its display name rule.
    `ignore_users` (excluded test & admin accounts) never count as the one
    person using an account."""
    ignore = set(ignore_users)
    has_client = has_client or (lambda c: bool((c or "").strip()))
    e = ITPortalToolUsageEvent
    tool_ids = [tid for (tid,) in db.query(ITPortalTool.id).filter(
        func.lower(func.coalesce(ITPortalTool.slug, "")).in_(tuple(kling_slugs))).all()]
    out = KlingDedup()
    if not tool_ids:
        return out
    rows = (db.query(e.id, e.user_id, e.source, e.status, e.credits_burned, e.created_at, e.event_date,
                     e.credential_id, e.generation_id, e.linked_client_name)
            .filter(e.tool_id.in_(tool_ids), e.event_date >= start, e.event_date <= end)
            .order_by(e.created_at, e.id).all())
    starters_by_account = defaultdict(set)
    by_job = defaultdict(list)
    for r in rows:
        source = (r.source or "").strip().lower()
        if source in STARTER_SOURCES and r.user_id is not None and int(r.user_id) not in ignore:
            starters_by_account[r.credential_id].add(int(r.user_id))
        if not is_charged(r.status) or not has_client(r.linked_client_name):
            continue
        credits = float(r.credits_burned or 0.0)
        row = KlingRow(id=int(r.id), user_id=int(r.user_id) if r.user_id is not None else None, source=source,
                       credits=credits if 0 <= credits <= sane_max else 0.0, created_at=r.created_at,
                       day=r.event_date, account=r.credential_id, job=(r.generation_id or "").strip() or None)
        if row.job is None:
            out.no_job_id.append(row)
        else:
            by_job[row.job].append(row)

    for job, copies in by_job.items():
        if len(copies) < 2:
            continue
        starters = [c for c in copies if c.source in STARTER_SOURCES]
        if starters:
            kept, owner, uncertain = starters[0], starters[0].user_id, False
        else:
            kept = copies[0]
            people = starters_by_account.get(kept.account, set())
            owner, uncertain = (next(iter(people)) if len(people) == 1 else None), True
        out.jobs.append(RecordedTwice(job=job, day=kept.day, kept=kept, owner_id=owner,
                                      removed=[c for c in copies if c.id != kept.id], owner_uncertain=uncertain))
    out.jobs.sort(key=lambda j: (j.day or date.min, j.job))

    ids = {u for j in out.jobs for u in [j.kept.user_id, j.owner_id] + [r.user_id for r in j.removed] if u}
    ids |= {r.user_id for r in out.no_job_id if r.user_id}
    if ids:
        for uid, name in db.query(User.id, User.name).filter(User.id.in_(ids)).all():
            out.names[int(uid)] = name_of(uid, name) if name_of else (name or f"User {uid}")
    return out


def kling_dedup_rules(db: Session, start: date, end: date) -> tuple[set, dict]:
    """(extra-copy ids to drop, {kept event id: person who started the job}) by the
    Credit Report's rule. Owner entries only where the starter is known - where the
    Credit Report says "Unknown" the row keeps its own owner (round 9, BUG-B5-12)."""
    from utils.credit_report.facts import CHARGED, KLING_TOOL_SLUGS, MAX_SANE_KLING_CREDITS, charge_status

    if not start or not end or start > end:
        return set(), {}
    dedup = find_recorded_twice(
        db, start, end, kling_slugs=KLING_TOOL_SLUGS, sane_max=MAX_SANE_KLING_CREDITS,
        is_charged=lambda s: charge_status(s) == CHARGED, has_client=lambda _c: True,
    )
    owners = {kept: uid for kept, uid in dedup.owner_override.items() if uid is not None}
    return dedup.drop_ids, owners


def kling_duplicate_event_ids(db: Session, start: date, end: date) -> set:
    """Round 9 (BUG-B5-12): ids of the extra copies of Kling jobs recorded twice in
    [start, end] (IST event dates), by the SAME rule as the Credit Report (charged
    rows; every client counts). Usage Intelligence and /reports/kling/accounts left
    them in, so duplicate jobs double-counted credits, cost and generations and
    those pages disagreed with the Credit Report for the same period."""
    from utils.credit_report.facts import CHARGED, KLING_TOOL_SLUGS, MAX_SANE_KLING_CREDITS, charge_status

    if not start or not end or start > end:
        return set()
    dedup = find_recorded_twice(
        db, start, end, kling_slugs=KLING_TOOL_SLUGS, sane_max=MAX_SANE_KLING_CREDITS,
        is_charged=lambda s: charge_status(s) == CHARGED, has_client=lambda _c: True,
    )
    return dedup.drop_ids


# --------------------------------------------------------------------------- #
# Round 11 (BUG-R11-B3-06 / SEC-R11-B3-02 / PERF-R11-B3-08): who a job that only a
# Kling history scan saw belongs to - ONE rule for capture time (it_tools_router) and the report.
# --------------------------------------------------------------------------- #
HISTORY_OWNER_WINDOW = timedelta(days=30)
_IGNORE_CACHE_SECONDS = 300
_ignore_cache: dict = {"at": 0.0, "ids": frozenset()}
_ignore_lock = threading.Lock()


def history_owner_max_ratio() -> float:
    """History-only jobs credited to the account's sole starter may not outnumber the jobs that
    person was seen starting in the window (KLING_HISTORY_OWNER_MAX_RATIO, default 1)."""
    try:
        return max(0.0, float(os.getenv("KLING_HISTORY_OWNER_MAX_RATIO", "1") or 1))
    except ValueError:
        return 1.0


def report_ignored_user_ids(db: Session) -> frozenset:
    """The accounts the Credit Report's "exclude test & admin accounts" removes
    (facts.resolve_excluded_accounts), cached for a few minutes - a history scan posts many events."""
    now = time.monotonic()
    with _ignore_lock:
        if _ignore_cache["at"] and now - _ignore_cache["at"] < _IGNORE_CACHE_SECONDS:
            return _ignore_cache["ids"]
    from utils.credit_report.facts import resolve_excluded_accounts

    try:
        with db.begin_nested():      # a failure here must not abort the caller's transaction
            ids = frozenset(uid for uid, _name in resolve_excluded_accounts(db))
    except Exception:  # noqa: BLE001 - attribution still works, just without the exclusions
        logging.getLogger(__name__).warning("could not read the report's excluded accounts", exc_info=True)
        return frozenset()
    with _ignore_lock:
        _ignore_cache.update(at=now, ids=ids)
    return ids


def history_job_owner(db: Session, *, tool_id: int, credential_id: Optional[int], at: datetime,
                      ignore_users=None) -> tuple:
    """(owner user id or None, reason). The owner is the ONE person who started Kling jobs on that
    account in the 30 days around `at` - test & admin accounts never count (the report's
    ignore_users rule) - and only while the history-only jobs already credited to them stay
    within history_owner_max_ratio() of the jobs they were seen starting: a co-user can no
    longer pile unlimited fabricated "history" jobs onto a colleague. Reasons: "sole_starter",
    "no_account", "no_single_starter", "history_cap"."""
    if not credential_id:
        return None, "no_account"
    e = ITPortalToolUsageEvent
    ignore = set(report_ignored_user_ids(db) if ignore_users is None else ignore_users)
    source = func.lower(func.coalesce(e.source, ""))
    rows = (db.query(e.user_id,
                     func.sum(case((source.in_(tuple(STARTER_SOURCES)), 1), else_=0)),
                     func.sum(case((source == HISTORY_SOURCE, 1), else_=0)))
            .filter(e.credential_id == credential_id, e.tool_id == tool_id,
                    e.created_at >= at - HISTORY_OWNER_WINDOW, e.created_at <= at + HISTORY_OWNER_WINDOW)
            .group_by(e.user_id).all())
    started = {int(uid): int(s or 0) for uid, s, _h in rows if uid is not None and int(s or 0) > 0 and int(uid) not in ignore}
    if len(started) != 1:
        return None, "no_single_starter"
    (owner, own_jobs), = started.items()
    credited_history = next((int(h or 0) for uid, _s, h in rows if uid is not None and int(uid) == owner), 0)
    if credited_history >= own_jobs * history_owner_max_ratio():
        return None, "history_cap"
    return owner, "sole_starter"
