"""Round 9 (REL-B4-06): tell a temporary mirror failure from a permanent one.

The asset mirrors marked a row "failed" (terminal - never retried) on ANY error,
including an R2 5xx, a timeout or a DNS blip. Only HeyGen had a requeue path, so
short-lived originals (ElevenLabs links last ~2 h) were lost for good. A transient
failure now leaves the row "pending" (the next sweep retries it) until
MIRROR_TRANSIENT_RETRY_HOURS (default 6) after the row was captured.
"""
import os
from datetime import datetime, timedelta

import httpx

try:
    from botocore.exceptions import BotoCoreError, ClientError, ConnectionError as BotoConnectionError
except Exception:  # noqa: BLE001
    BotoCoreError = ClientError = BotoConnectionError = ()  # type: ignore[assignment]


def is_transient_mirror_error(exc: BaseException, _depth: int = 0) -> bool:
    # A wrapper raised "from" the real error (heygen's scrubbed RuntimeError)
    # is judged by that real error.
    cause = getattr(exc, "__cause__", None)
    if cause is not None and cause is not exc and _depth < 5 and is_transient_mirror_error(cause, _depth + 1):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True  # timeouts, connect / DNS failures, dropped connections
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else 0
        return status == 429 or status >= 500
    if BotoConnectionError and isinstance(exc, BotoConnectionError):
        return True
    if ClientError and isinstance(exc, ClientError):
        meta = (getattr(exc, "response", None) or {}).get("ResponseMetadata", {})
        return int(meta.get("HTTPStatusCode") or 0) >= 500 or (exc.response.get("Error", {}).get("Code") in {"SlowDown", "RequestTimeout", "InternalError", "ServiceUnavailable"})
    if BotoCoreError and isinstance(exc, BotoCoreError):
        return True  # endpoint / network trouble talking to R2
    return False


def still_retryable(row) -> bool:
    try:
        hours = max(0.5, float(os.getenv("MIRROR_TRANSIENT_RETRY_HOURS") or 6))
    except ValueError:
        hours = 6.0
    started = getattr(row, "created_at", None)
    return started is None or datetime.utcnow() - started < timedelta(hours=hours)


# Round 9 (BUG-B4-01): a sweep loads its rows, gives the connection back, spends
# minutes downloading, then wrote status / key back WITHOUT re-reading - so a media
# push, an admin upload or a fresh link that landed meanwhile was overwritten (or a
# fresh link was lost behind "failed"). Snapshot the row when loaded; before the
# write, read it again (no autoflush) and keep the other writer's version if it moved.
_SNAPSHOT_COLUMNS = ("asset_mirror_status", "mirrored_asset_key", "updated_at")


def snapshot_row(model, row) -> dict:
    return {c: getattr(row, c, None) for c in _SNAPSHOT_COLUMNS if hasattr(model, c)}


def changed_since_loaded(db, model, row, snapshot: dict) -> bool:
    if not snapshot:
        return False
    with db.no_autoflush:
        current = db.query(*[getattr(model, c) for c in snapshot]).filter(model.id == row.id).first()
    return current is None or tuple(current) != tuple(snapshot.values())
