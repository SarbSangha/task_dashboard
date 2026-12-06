"""One owner per background job across all uvicorn workers / hosts (ARCH-002).

Production runs `uvicorn --workers 2` (ecosystem.config.cjs), and every worker
starts the same lifespan sweeps (notification outbox, report schedules, asset
mirrors, sheets poll, telegram alerts). Without coordination each cycle runs
once per worker: report emails and outbox notifications went out twice and
the mirrors downloaded the same media twice.

A row per job in background_job_leases says which process owns it until when.
A cycle runs only in the process that holds (or can take) the lease; the
owner renews it every cycle, and if that process dies the lease simply
expires and another worker takes over. This uses plain UPDATE ... WHERE, so it
works through a transaction-mode pooler (Supabase / Hyperdrive), unlike
session-level advisory locks.
"""

import functools
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database_config import OperationalSessionLocal
from models_new import BackgroundJobLease

OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def try_acquire(job: str, ttl_seconds: int) -> bool:
    """True if this process holds the lease for `job` for the next ttl_seconds."""
    now = datetime.utcnow()
    with OperationalSessionLocal() as db:
        try:
            if db.get(BackgroundJobLease, job) is None:
                db.add(BackgroundJobLease(job=job, owner=None, lease_until=None))
                db.commit()
        except IntegrityError:  # another worker created it at the same moment
            db.rollback()
        result = db.execute(
            update(BackgroundJobLease)
            .where(
                BackgroundJobLease.job == job,
                or_(
                    BackgroundJobLease.lease_until.is_(None),
                    BackgroundJobLease.lease_until < now,
                    BackgroundJobLease.owner == OWNER,
                ),
            )
            .values(owner=OWNER, lease_until=now + timedelta(seconds=ttl_seconds))
        )
        db.commit()
        return result.rowcount == 1


# REL-005: jobs (no_overlap=True) whose previous run is still going in this
# process -> time.monotonic() it started. The lifespan loops call each cycle
# with asyncio.wait_for(to_thread(...)); on timeout wait_for stops waiting but
# Python cannot stop the thread, so the old run keeps going. The lease alone
# does not stop the next cycle: this process owns the lease, so it would start
# a second copy beside the first, on the same 'pending' rows.
_RUNNING: dict = {}
_RUNNING_GUARD = threading.Lock()


def singleton_job(job: str, *, ttl_seconds: int, skipped=None, no_overlap: bool = False):
    """Decorator for a sync `_run_*_cycle` function: run it only in the worker
    that holds `job`'s lease; elsewhere return `skipped` (a fresh copy of an
    empty dict/list, or 0) so callers see "nothing to do".

    ttl_seconds should be a few times the cycle interval, so a live owner keeps
    the job and a dead one is replaced within that time. If the lease table
    can't be reached the cycle is skipped (it would fail on the same database
    anyway) - never run unguarded.

    no_overlap=True (REL-005): while an earlier run of this job is still
    running in this process, a new cycle returns `skipped` instead of starting
    a second copy, and keeps the lease so another worker does not start one
    either. If that run is still going after ttl_seconds (stuck), the lease is
    no longer renewed, so another worker can take the job over."""

    def _skip():
        return type(skipped)() if isinstance(skipped, (dict, list)) else skipped

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if no_overlap:
                with _RUNNING_GUARD:
                    started = _RUNNING.get(job)
                    if started is None:
                        _RUNNING[job] = time.monotonic()
                if started is not None:
                    running_for = time.monotonic() - started
                    print(f"Background job {job}: previous run still going ({int(running_for)}s) - this cycle skipped")
                    if running_for < ttl_seconds:
                        try:
                            try_acquire(job, ttl_seconds)  # keep the lease while the run is alive
                        except SQLAlchemyError:
                            pass
                    return _skip()
            try:
                try:
                    if not try_acquire(job, ttl_seconds):
                        return _skip()
                except SQLAlchemyError:
                    return _skip()
                return fn(*args, **kwargs)
            finally:
                if no_overlap:
                    with _RUNNING_GUARD:
                        _RUNNING.pop(job, None)

        wrapper.job_lease_name = job
        wrapper.no_overlap = no_overlap
        return wrapper

    return decorator
