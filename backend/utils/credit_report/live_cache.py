"""One live-sheet build per distinct request, shared by every caller.

The Home page and the Usage & Spend report ask for the same period at the
same time, and a request the browser cancels keeps running on the server.
Each full build reads every tool's table twice (current and previous
period), so two at once slowed both and held the browser's few connections
to the API, queueing every other call behind them.

A caller asking for a report that is already being built waits for that
build instead of starting another, and a finished report is reused for
`ttl` seconds (TTL_SECONDS by default). The payload does not depend on who
asks (the endpoint checks access first), so it is shared across users.
`fresh` skips a finished report (the Refresh button) but still joins one
being built.

`stale` (opt-in, seconds): a finished report older than `ttl` but younger
than `stale` is returned at once and rebuilt in the background, so only the
first caller after a long quiet spell waits for a build. A build that may
run in the background must open its own database session (the request's
closes when the response is sent).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Hashable

logger = logging.getLogger(__name__)

TTL_SECONDS = 30
MAX_ENTRIES = 16


class BuildBusy(RuntimeError):
    """Round 11 (PERF-R11-B5-05): every build slot of this worker is in use."""


def _env_int(name: str, default: int) -> int:
    import os

    try:
        return max(1, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


# Round 11 (PERF-R11-B5-05): single-flight only merged IDENTICAL requests, so every distinct
# filter / search combination started another full build (own DB connection + thread), and a
# build the browser abandoned ran on. At most LIVE_SHEET_MAX_BUILDS builds run at once per
# worker; a new one waits LIVE_SHEET_BUILD_WAIT_SECONDS for a slot, then BuildBusy (the router
# answers 503 + Retry-After). Callers joining a running build and stale serves take no slot; a
# background refresh that finds no free slot keeps the older payload.
_build_slots = threading.BoundedSemaphore(_env_int("LIVE_SHEET_MAX_BUILDS", 2))
_BUILD_WAIT_SECONDS = float(_env_int("LIVE_SHEET_BUILD_WAIT_SECONDS", 15))


class _Flight:
    def __init__(self):
        self.done = threading.Event()
        self.result = None
        self.error = None


_lock = threading.Lock()
_running: dict = {}
_finished: dict = {}       # key -> (finished at, payload, seconds it may be kept)


def shared_build(key: Hashable, build: Callable[[], dict], fresh: bool = False, *,
                 ttl: float | None = None, stale: float = 0.0) -> dict:
    """The payload for `key`: a recent one, the one being built, or a new
    build. The returned dict is shared - callers must not modify it."""
    if ttl is None:
        # Read at call time, not fixed when this module loaded, so TTL_SECONDS
        # can still be changed at runtime (config, tests).
        ttl = TTL_SECONDS
    if not fresh:
        with _lock:
            hit = _finished.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
    # Round 11 (ARCH-R11-06): a build, or the wait for one, holds a request thread - it takes
    # a slot of the shared slow-work bulkhead first (BuildBusy -> 503 when that is full).
    from utils.bulkhead import SlowWorkBusy, slow_work

    try:
        bulkhead = slow_work("live-sheet")
        bulkhead.__enter__()
    except SlowWorkBusy as exc:
        raise BuildBusy("the server is busy with other long-running requests") from exc
    try:
        return _shared_build(key, build, fresh, ttl, stale)
    finally:
        bulkhead.__exit__(None, None, None)


def _shared_build(key: Hashable, build: Callable[[], dict], fresh: bool, ttl: float, stale: float) -> dict:
    with _lock:
        now = time.monotonic()
        hit = _finished.get(key)
        age = now - hit[0] if hit else None
        if hit and not fresh and age < ttl:
            return hit[1]
        serve_stale = bool(hit and not fresh and age < stale)
        flight = _running.get(key)
        owner = flight is None
        if owner:
            flight = _running[key] = _Flight()
    if serve_stale:
        if owner:
            threading.Thread(target=_run_quietly, args=(key, flight, build, max(ttl, stale)),
                             name="shared-build-refresh", daemon=True).start()
        return hit[1]
    if not owner:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.result
    return _run(key, flight, build, max(ttl, stale))


def _run(key: Hashable, flight: _Flight, build: Callable[[], dict], keep: float, wait: float | None = None) -> dict:
    slot = False
    try:
        slot = _build_slots.acquire(timeout=_BUILD_WAIT_SECONDS if wait is None else wait)
        if not slot:
            raise BuildBusy("every report build slot is in use")
        flight.result = build()
        return flight.result
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        if slot:
            _build_slots.release()
        with _lock:
            _running.pop(key, None)
            if flight.error is None:
                now = time.monotonic()
                _finished[key] = (now, flight.result, keep)
                # Drop expired entries, then the oldest beyond the cap.
                for k in [k for k, (at, _p, k_keep) in _finished.items() if now - at >= k_keep]:
                    del _finished[k]
                while len(_finished) > MAX_ENTRIES:
                    del _finished[min(_finished, key=lambda k: _finished[k][0])]
        flight.done.set()


def _run_quietly(key: Hashable, flight: _Flight, build: Callable[[], dict], keep: float) -> None:
    """A background refresh: its failure keeps the older payload and is logged."""
    try:
        _run(key, flight, build, keep, wait=0)
    except BuildBusy:
        logger.info("background refresh of %r skipped: every build slot is in use", key)
    except Exception:  # noqa: BLE001 - nobody is waiting on a background refresh
        logger.exception("background refresh of %r failed; the previous result stays in use", key)
