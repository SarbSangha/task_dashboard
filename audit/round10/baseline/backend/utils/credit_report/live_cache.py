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


def _run(key: Hashable, flight: _Flight, build: Callable[[], dict], keep: float) -> dict:
    try:
        flight.result = build()
        return flight.result
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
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
        _run(key, flight, build, keep)
    except Exception:  # noqa: BLE001 - nobody is waiting on a background refresh
        logger.exception("background refresh of %r failed; the previous result stays in use", key)
