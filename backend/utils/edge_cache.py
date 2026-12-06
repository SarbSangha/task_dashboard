import asyncio
import logging

from utils.cache import purge_edge_cache

LOGGER = logging.getLogger(__name__)
# Round 9 (BUG-B6-06): keep a reference to every pending purge - the event loop only
# holds a weak one, so an unreferenced task can be garbage-collected mid-flight.
_PENDING: set = set()


def _normalize_patterns(patterns):
    normalized = []
    for pattern in patterns or []:
        value = f"{pattern or ''}".strip()
        if value and value not in normalized:
            normalized.append(value)
    return normalized


def _schedule(normalized_patterns) -> None:
    """Runs on the event loop thread: start the purge without waiting for it."""
    task = asyncio.get_running_loop().create_task(purge_edge_cache(normalized_patterns))
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


def queue_edge_cache_purge(patterns):
    normalized_patterns = _normalize_patterns(patterns)
    if not normalized_patterns:
        return

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # Round 9 (BUG-B6-06): called from a plain `def` route (FastAPI's worker
        # threads) - it used to return silently, so the edge unread / inbox caches
        # were never purged. Hand it to the event loop without blocking the request.
        try:
            import anyio.from_thread

            anyio.from_thread.run_sync(_schedule, normalized_patterns)
        except Exception:  # noqa: BLE001 - no loop to hand it to (scripts, tests): skip, as before
            LOGGER.debug("edge cache purge skipped: no event loop", exc_info=True)
        return

    _schedule(normalized_patterns)
