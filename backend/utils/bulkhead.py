"""Round 11 (ARCH-R11-06): a bulkhead for slow work on the request thread pool.

Every sync request handler runs on AnyIO's shared worker pool (THREADPOOL_SIZE, 40 by
default). Several features hold a thread for a long time: exports and LibreOffice PDF
renders, thumbnail generation, AI chats, live-sheet builds. Each feature has its own cap,
but the caps (and the threads WAITING for them) added up to more than the pool. One busy
feature could then stall login and every other sync endpoint.

`slow_work(kind)` is taken around each slow section, before any wait for the feature's own
slot. It never waits: when SLOW_WORK_MAX_THREADS pool threads are already inside slow work,
the request gets 503 + Retry-After at once. The rest of the pool (60 % by default) always
stays free for normal requests. Only AnyIO pool threads count. Background jobs run on
their own executor ("rmw-bg") or their own threads and are never refused. Nested sections on
one thread (an AI chat that builds a live sheet) take one slot, not two.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Iterator

from fastapi import HTTPException

logger = logging.getLogger(__name__)

_POOL_THREAD_PREFIX = "AnyIO worker thread"
_DEFAULT_POOL_SIZE = 40


def _int_env(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


def threadpool_size() -> int:
    """Threads in the request pool (applied at startup by configure_threadpool)."""
    return _int_env("THREADPOOL_SIZE", _DEFAULT_POOL_SIZE, 8)


def slow_work_limit() -> int:
    """At most this many pool threads in slow work (default 40 % of the pool, at least 4)."""
    default = max(4, (threadpool_size() * 2) // 5)
    return min(_int_env("SLOW_WORK_MAX_THREADS", default, 1), max(1, threadpool_size() - 4))


_lock = threading.Lock()
_in_use = [0]
_by_kind: dict[str, int] = {}
_local = threading.local()


class SlowWorkBusy(HTTPException):
    def __init__(self, kind: str):
        super().__init__(
            status_code=503,
            detail="The server is busy with other long-running requests - please try again in a few seconds",
            headers={"Retry-After": "5"},
        )
        self.kind = kind


def _counts_against_pool() -> bool:
    return threading.current_thread().name.startswith(_POOL_THREAD_PREFIX)


@contextmanager
def slow_work(kind: str) -> Iterator[None]:
    """Hold one of the slow-work slots for this block (no wait - 503 when none is free)."""
    if getattr(_local, "depth", 0) > 0 or not _counts_against_pool():
        _local.depth = getattr(_local, "depth", 0) + 1
        try:
            yield
        finally:
            _local.depth -= 1
        return
    limit = slow_work_limit()
    with _lock:
        if _in_use[0] >= limit:
            busy = dict(_by_kind)
            refused = True
        else:
            _in_use[0] += 1
            _by_kind[kind] = _by_kind.get(kind, 0) + 1
            refused = False
    if refused:
        logger.warning("slow-work bulkhead full (%s/%s, %s) - refusing %s", limit, limit, busy, kind)
        raise SlowWorkBusy(kind)
    _local.depth = 1
    try:
        yield
    finally:
        _local.depth = 0
        with _lock:
            _in_use[0] -= 1
            left = _by_kind.get(kind, 1) - 1
            if left > 0:
                _by_kind[kind] = left
            else:
                _by_kind.pop(kind, None)


def snapshot() -> dict:
    with _lock:
        return {"limit": slow_work_limit(), "in_use": _in_use[0], "by_kind": dict(_by_kind)}


def configure_threadpool() -> int:
    """Size AnyIO's default limiter from THREADPOOL_SIZE. Call once from the lifespan (loop running)."""
    import anyio.to_thread

    size = threadpool_size()
    anyio.to_thread.current_default_thread_limiter().total_tokens = size
    return size
