# providers/flow/asset_mirror.py
"""
Mirrors Flow's own media asset URLs into our own R2 storage, so a generation
stays viewable long after Google's signed CDN link expires. Flow's media_url
(flow-content.google/image/...?Expires=...&KeyName=...&Signature=...) is a
Google Cloud signed URL - confirmed live 2026-08-14 (a 403 "Forbidden"
reported on a 2-day-old generation, Expires timestamp decoded to ~46 hours in
the past) - once it lapses the original URL goes dead permanently even though
the generation was captured correctly. Same bug class Freepik's/HeyGen's
asset_mirror.py already exist to fix (see providers/freepik/asset_mirror.py's
own docstring for the original incident) - this is that same fix, not yet
built for this provider until now.

Runs as a periodic sweep (main.py's _periodic_flow_asset_mirror_dispatch),
not inline during capture normalization - same reasoning as Freepik's:
fetching and re-uploading an asset is a real network round-trip with no
business adding latency to the ingest request path.

One real difference from Freepik: media_url does not exist at the moment a
FlowGeneration row is first created - it starts null and is patched in later,
sometimes much later, by a SEPARATE capture event once
content-flow-network.js observes the page's own media.getMediaUrlRedirect
response (see normalization.py's _normalize_media_url_event). So the sweep
below only ever selects rows that already HAVE a media_url - a row with none
yet simply stays at its default asset_mirror_status="pending" indefinitely,
picked up automatically the moment a later capture event supplies one,
rather than being prematurely marked "skipped" (which is terminal - see
mirror_pending_generations' own docstring) before Flow ever had a chance to
resolve it.
"""
import logging
import time
from datetime import datetime
from mimetypes import guess_extension
from typing import Optional
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from utils.safe_fetch import fetch_to_spool  # SEC-028 / LEAK-002: public hosts only, size-capped, streamed
from sqlalchemy.orm import Session

from utils.mirror_errors import changed_since_loaded, is_transient_mirror_error, snapshot_row, still_retryable  # round 9
from providers.flow.constants import MEDIA_KIND_VIDEO, PROVIDER, flow_media_kind
from providers.flow.models import FlowGeneration
from utils import r2_storage

logger = logging.getLogger(__name__)

# Sized for a video clip, not just a still: a 1080p Flow clip is tens of MB,
# which 20s (the old, image-only value) could not reliably download.
FETCH_TIMEOUT_SECONDS = 120.0
MIRROR_KEY_PREFIX = "flow-mirror"
# Same pacing precaution as Freepik's identical constant - see that file's
# own comment for the 2026-08-05 incident this guards against (a sweep
# firing requests back-to-back got rate-limited into false "failed"
# verdicts on tokens that hadn't actually expired).
REQUEST_PACING_SECONDS = 0.4


def _guess_extension(url: str, content_type: Optional[str]) -> str:
    if content_type:
        guessed = guess_extension(content_type.split(";")[0].strip())
        if guessed:
            return guessed
    tail = urlparse(url).path.rsplit(".", 1)
    suffix = tail[1] if len(tail) == 2 else ""
    suffix = "".join(char for char in suffix if char.isalnum())
    if suffix and len(suffix) <= 5:
        return f".{suffix.lower()}"
    return ".bin"


def _sniff_media_type(data: bytes) -> Optional[str]:
    """The media type a file's first bytes show, for responses served without a
    useful content-type. None when it isn't a recognised image or video."""
    head = bytes(data[:16]) if data else b""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "image/heic"
        return "video/quicktime" if brand.startswith(b"qt") else "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None


def _mirror_one_asset(http_client: httpx.Client, r2_client, *, source_url: str, key_prefix: str) -> str:
    """Returns the R2 object KEY, not a URL - the bucket is private (see
    utils/r2_storage.py), so nothing should ever store a "permanent" link to
    it; a fresh presigned URL is minted from this key at serialization time
    instead (see models.py's _presigned_mirror_url)."""
    try:
        body, content_type, _size = fetch_to_spool(http_client, source_url, timeout=FETCH_TIMEOUT_SECONDS)
    finally:
        time.sleep(REQUEST_PACING_SECONDS)
    try:
        return _store_flow_asset(body, content_type, r2_client, source_url=source_url, key_prefix=key_prefix)
    finally:
        body.close()


def _store_flow_asset(body, content_type: str, r2_client, *, source_url: str, key_prefix: str) -> str:
    # A generation's asset is an image or a video. Anything else - typically
    # an HTML sign-in or app page answered for a link that was never a media
    # file (seen 2026-11-06, row 44) - is a failure, not something to store.
    # A generic or missing type is judged by the file's own first bytes.
    declared = content_type.split(";")[0].strip().lower()
    if not declared.startswith(("image/", "video/")):
        head = body.read(4096)
        body.seek(0)
        sniffed = _sniff_media_type(head) if declared in ("", "application/octet-stream", "binary/octet-stream") else None
        if not sniffed:
            raise ValueError(f"not an image or video (content-type {declared or 'missing'})")
        content_type = sniffed
    key = f"{key_prefix}{_guess_extension(source_url, content_type)}"
    r2_storage.put_fileobj(key, body, content_type=content_type, client=r2_client)
    return key


def _asset_slot_filled(generation: FlowGeneration) -> bool:
    """Round 11 (PERF-R11-B4-06, ported from Freepik/HeyGen): the main file is
    already stored - a retry only fetches what is still missing.

    A key stored from the poster STILL does not count once media_url has
    upgraded to the actual clip: normalization re-queues such rows to
    "pending" precisely so this sweep replaces the still with the video
    (see flow/normalization.py, upgraded_to_video)."""
    if not generation.mirrored_asset_key:
        return False
    if flow_media_kind(generation.media_url) == MEDIA_KIND_VIDEO \
            and flow_media_kind(generation.mirrored_asset_key) != MEDIA_KIND_VIDEO:
        return False
    return True


def _discard_objects(keys: list, r2_client) -> None:
    for key in keys:
        try:
            r2_storage.delete_object(key, client=r2_client)
        except Exception:  # noqa: BLE001 - an orphan is only logged
            logger.warning("asset mirror: could not delete the superseded object %s", key, exc_info=True)


def _mirror_generation(db: Session, generation: FlowGeneration, *, http_client: httpx.Client, r2_client,
                       uploaded: Optional[list] = None) -> str:
    """Mirrors one row's asset(s) and updates it in place. Returns "mirrored",
    "skipped" (nothing to mirror - shouldn't normally happen given the sweep
    query already filters on media_url IS NOT NULL, kept as a defensive
    fallback), or "failed" (never raises, so one bad row can't take down the
    rest of the sweep)."""
    if not generation.media_url and not generation.thumbnail_url:
        generation.asset_mirror_status = "skipped"
        generation.asset_mirror_attempted_at = datetime.utcnow()
        generation.asset_mirror_error = None
        return "skipped"

    key_root = f"{MIRROR_KEY_PREFIX}/{generation.id}/{uuid4().hex[:8]}"
    # Round 11 (PERF-R11-B4-06): a slot stored by an earlier attempt is not fetched again - a
    # thumbnail that failed after the video was stored used to re-download and re-upload the
    # whole video every sweep for up to 6 h (a new orphaned R2 copy each time).
    uploaded = uploaded if uploaded is not None else []
    try:
        if generation.media_url and not _asset_slot_filled(generation):
            previous_key = generation.mirrored_asset_key
            key = _mirror_one_asset(
                http_client, r2_client, source_url=generation.media_url, key_prefix=f"{key_root}-asset",
            )
            uploaded.append(key)
            generation.mirrored_asset_key = key
            if previous_key and previous_key != key:
                # The poster still was replaced by the actual clip - drop the
                # superseded R2 copy so it doesn't linger as an orphan.
                _discard_objects([previous_key], r2_client)
        if generation.thumbnail_url and not generation.mirrored_thumbnail_key:
            key = _mirror_one_asset(
                http_client, r2_client, source_url=generation.thumbnail_url, key_prefix=f"{key_root}-thumb",
            )
            uploaded.append(key)
            generation.mirrored_thumbnail_key = key
    except Exception as exc:  # noqa: BLE001 - deliberately broad: any fetch/upload failure is just "failed", not a crash
        # Round 9 (REL-B4-06): a temporary problem (timeout, DNS, 429/5xx, R2 5xx)
        # leaves the row pending - the next sweep retries it - until the retry
        # window after capture ends; only then, or for a permanent error, "failed".
        if is_transient_mirror_error(exc) and still_retryable(generation):
            generation.asset_mirror_attempted_at = datetime.utcnow()
            generation.asset_mirror_error = f"retrying after a temporary error: {exc}"[:500]
            return "retry"
        if _asset_slot_filled(generation):
            # Round 11 (PERF-R11-B4-06): the main file is stored; only the thumbnail is missing.
            generation.asset_mirror_status = "mirrored"
            generation.asset_mirror_attempted_at = datetime.utcnow()
            generation.asset_mirror_error = f"thumbnail not stored: {exc}"[:500]
            return "mirrored"
        generation.asset_mirror_status = "failed"
        generation.asset_mirror_attempted_at = datetime.utcnow()
        generation.asset_mirror_error = str(exc)[:500]
        return "failed"

    generation.asset_mirror_status = "mirrored"
    generation.asset_mirror_attempted_at = datetime.utcnow()
    generation.asset_mirror_error = None
    return "mirrored"


def mirror_pending_generations(db: Session, *, limit: int = 25) -> dict:
    """Sweeps up to `limit` un-mirrored rows that already have a media_url,
    newest first - a generation's Google signed token is most likely still
    valid the more recently it resolved, so prioritizing newest gives the
    sweep the best odds of actually succeeding before a link dies un-mirrored.
    Rows already marked "failed" are terminal here (a dead signed URL never
    starts working again on its own) UNLESS normalization later patches in a
    genuinely different media_url, which resets the row back to "pending" -
    see normalization.py's _normalize_media_url_event."""
    stats = {"scanned": 0, "mirrored": 0, "skipped": 0, "failed": 0, "r2_not_configured": False}
    if not r2_storage.is_configured():
        stats["r2_not_configured"] = True
        return stats

    rows = (
        db.query(FlowGeneration)
        .filter(
            FlowGeneration.provider == PROVIDER,
            FlowGeneration.asset_mirror_status == "pending",
            FlowGeneration.media_url.isnot(None),
        )
        .order_by(FlowGeneration.created_at.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        return stats
    # Give the connection back before the downloads and R2 uploads below (they
    # can take minutes on a slow CDN). The rows stay loaded (expire_on_commit
    # is off) and each row's own commit takes a connection just for its write.
    db.commit()

    snapshots = {g.id: snapshot_row(FlowGeneration, g) for g in rows}  # round 9 (BUG-B4-01)
    r2_client = r2_storage.build_client()
    with httpx.Client(follow_redirects=True) as http_client:
        for generation in rows:
            stats["scanned"] += 1
            uploaded: list = []
            try:
                outcome = _mirror_generation(db, generation, http_client=http_client, r2_client=r2_client,
                                             uploaded=uploaded)
                if changed_since_loaded(db, FlowGeneration, generation, snapshots.get(generation.id)):
                    # Round 9 (BUG-B4-01): someone else updated the row while we
                    # downloaded (media push / admin upload / fresh link) - keep theirs.
                    db.expire(generation)
                    outcome = "superseded"
                    _discard_objects(uploaded, r2_client)  # round 11: not referenced by the row - don't orphan them
                db.commit()
            except Exception as exc:  # noqa: BLE001 - a DB-layer failure on one row must not kill the whole sweep
                db.rollback()
                logger.warning("Flow asset mirror commit failed for generation id=%s: %s", generation.id, exc)
                continue
            stats[outcome] = stats.get(outcome, 0) + 1

    return stats
