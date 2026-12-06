# providers/freepik/asset_mirror.py
"""
Mirrors Freepik/Pikaso's own asset URLs into our own R2 storage, so a
generation stays viewable long after Freepik's CDN link expires. Freepik's
asset URLs (preview_url/raw_url/download_url/thumbnail_url on
FreepikGeneration) are signed with a short-lived `exp=` token - once it
lapses, the original URL 404s permanently even though the generation was
captured correctly (see the 2026-08-05 report this exists to fix: an Akamai
error page in place of the image once the token had passed).

Runs as a periodic sweep (main.py's _periodic_freepik_asset_mirror_dispatch),
not inline during capture normalization - fetching and re-uploading an asset
is a real network round-trip with no business adding latency to the ingest
request path, and a sweep can be resumed/retried independently of capture
traffic. Each row is committed individually so a crash mid-sweep never
leaves a half-mirrored row in an ambiguous state, and one bad URL can't roll
back everyone else's progress in the same batch.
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
from providers.freepik.constants import PROVIDER
from providers.freepik.models import FreepikGeneration
from utils import r2_storage

logger = logging.getLogger(__name__)

FETCH_TIMEOUT_SECONDS = 20.0
MIRROR_KEY_PREFIX = "freepik-mirror"
# A first production run against the full historical backlog (2026-08-05)
# fired ~1500+ requests at pikaso.cdnpk.net in under 3 minutes and got
# rate-limited into 403s across the board - including candidate URLs whose
# token hadn't actually expired yet (confirmed by re-fetching the exact same
# still-"failed" URL seconds later in isolation and getting a clean 200).
# That is NOT the same as a genuinely expired token and must not be recorded
# as a terminal "failed" - this pacing delay keeps the sweep well under
# whatever threshold Pikaso's CDN/WAF is enforcing.
REQUEST_PACING_SECONDS = 0.4


_VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm", ".mkv", ".avi")


def is_video_url(url: Optional[str]) -> bool:
    return bool(url) and urlparse(url).path.lower().endswith(_VIDEO_EXTENSIONS)


def is_video_generation(generation: FreepikGeneration) -> bool:
    """file_type_id 4 is Freepik's video type - it lines up exactly with the
    rows whose download_url/raw_url is an .mp4 (96/96 in the 2026-10-29
    data); the URL/tool checks cover a row captured before those arrive."""
    return (
        generation.file_type_id == 4
        or "video" in (generation.tool or "").lower()
        or is_video_url(generation.download_url)
        or is_video_url(generation.raw_url)
    )


def _asset_url_candidates(generation: FreepikGeneration) -> list[str]:
    # A video's only real asset is the clip itself. Its preview/large_preview
    # are the START FRAME still (normalization.py's _extract_video_asset), so
    # falling back to them when the clip's token had expired stored a
    # picture as the "video" and marked it done for good - 12 of 14 mirrored
    # video rows on 2026-10-29. raw_url is a second, independently tokened
    # copy of the clip.
    if is_video_generation(generation):
        return [url for url in dict.fromkeys((generation.download_url, generation.raw_url)) if is_video_url(url)]
    # Same priority normalization.py's _project_into_generation_record uses
    # for GenerationRecord.canonical_asset_url (download_url first) - kept in
    # lockstep so the mirrored copy is the same asset the rest of the app
    # already treats as canonical, not a different one. Every non-null
    # candidate is tried in order (see _mirror_one_asset), not just the
    # first: a real 2026-08-05 sample proved Pikaso's different asset
    # variants (thumbnail/download/preview) carry INDEPENDENTLY expiring
    # `exp=` tokens - a row's download_url token can already be dead while
    # its preview_url token is still hours or days from expiring, so picking
    # only the first non-null URL and giving up on its failure was leaving
    # perfectly mirrorable generations stuck un-mirrored.
    return [url for url in (generation.download_url, generation.large_preview_url, generation.preview_url) if url]


def _thumbnail_url_candidates(generation: FreepikGeneration) -> list[str]:
    return [url for url in (generation.thumbnail_url, generation.preview_url) if url]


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


def _mirror_one_asset(http_client: httpx.Client, r2_client, *, source_urls: list[str], key_prefix: str) -> str:
    """Tries each candidate URL in order until one fetches successfully -
    see _asset_url_candidates' docstring for why a single dead candidate
    must not abort the whole asset. Raises the last candidate's error only
    once every candidate has failed. Returns the R2 object KEY, not a URL -
    the bucket is private (see r2_storage.py's module docstring), so nothing
    should ever store a "permanent" link to it; a fresh presigned URL is
    minted from this key at serialization time instead."""
    last_exc: Optional[Exception] = None
    for source_url in source_urls:
        try:
            body, content_type, _size = fetch_to_spool(http_client, source_url, timeout=FETCH_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - try the next candidate, only the last failure is ever raised
            last_exc = exc
            continue
        finally:
            time.sleep(REQUEST_PACING_SECONDS)
        try:
            key = f"{key_prefix}{_guess_extension(source_url, content_type)}"
            r2_storage.put_fileobj(key, body, content_type=content_type, client=r2_client)
        finally:
            body.close()
        return key
    raise last_exc


def _asset_slot_filled(generation: FreepikGeneration) -> bool:
    """Round 11 (PERF-R11-B4-06): the main file is already stored (for a Freepik video: the clip,
    not a start-frame still) - a retry only fetches what is still missing."""
    return bool(generation.mirrored_asset_key) and (not is_video_generation(generation) or is_video_url(generation.mirrored_asset_key))


def _discard_objects(keys: list, r2_client) -> None:
    for key in keys:
        try:
            r2_storage.delete_object(key, client=r2_client)
        except Exception:  # noqa: BLE001 - an orphan is only logged
            logger.warning("asset mirror: could not delete the superseded object %s", key, exc_info=True)


def _mirror_generation(db: Session, generation: FreepikGeneration, *, http_client: httpx.Client, r2_client,
                       uploaded: Optional[list] = None) -> str:
    """Mirrors one row's assets and updates it in place. Returns "mirrored",
    "skipped" (nothing to mirror), or "failed" (every candidate URL for at
    least one asset slot failed - never raises, so one bad row can't take
    down the rest of the sweep)."""
    asset_candidates = _asset_url_candidates(generation)
    thumbnail_candidates = _thumbnail_url_candidates(generation)
    # A video with no clip link yet (still rendering) must not be marked
    # "mirrored" on the strength of its start-frame thumbnail alone -
    # normalization re-queues it once a capture brings the clip's link.
    if not asset_candidates and (not thumbnail_candidates or is_video_generation(generation)):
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
        if asset_candidates and not _asset_slot_filled(generation):
            key = _mirror_one_asset(
                http_client, r2_client, source_urls=asset_candidates, key_prefix=f"{key_root}-asset",
            )
            uploaded.append(key)
            generation.mirrored_asset_key = key
        if thumbnail_candidates and not generation.mirrored_thumbnail_key:
            key = _mirror_one_asset(
                http_client, r2_client, source_urls=thumbnail_candidates, key_prefix=f"{key_root}-thumb",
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

    # GenerationRecord.canonical_asset_url (the generic cross-tool browse
    # view) is deliberately left untouched here - it's a plain stored string
    # with no presigning applied wherever it's read, so pointing it at a bare
    # R2 key would just trade one broken link for another. This mirror only
    # fixes the Capture Center's own FreepikGeneration-backed views, which
    # read mirroredAssetUrl/mirroredThumbnailUrl freshly presigned via
    # to_dict() below.

    return "mirrored"


def mirror_pending_generations(db: Session, *, limit: int = 25) -> dict:
    """Sweeps up to `limit` un-mirrored rows, newest first - a generation's
    Pikaso token is most likely still valid the more recently it was
    captured, so prioritizing newest gives the sweep the best odds of
    actually succeeding before a link dies un-mirrored. Rows already marked
    "failed" or "skipped" are terminal and not retried automatically here -
    a dead signed URL will never start working again on its own, so an
    infinite auto-retry would just hammer it forever. Resetting a row's
    asset_mirror_status back to "pending" (e.g. via an admin action, not
    built yet) is what re-queues it."""
    stats = {"scanned": 0, "mirrored": 0, "skipped": 0, "failed": 0, "r2_not_configured": False}
    if not r2_storage.is_configured():
        stats["r2_not_configured"] = True
        return stats

    rows = (
        db.query(FreepikGeneration)
        .filter(FreepikGeneration.provider == PROVIDER, FreepikGeneration.asset_mirror_status == "pending")
        .order_by(FreepikGeneration.created_at.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        return stats
    # Give the connection back before the downloads and R2 uploads below (they
    # can take minutes on a slow CDN). The rows stay loaded (expire_on_commit
    # is off) and each row's own commit takes a connection just for its write.
    db.commit()

    snapshots = {g.id: snapshot_row(FreepikGeneration, g) for g in rows}  # round 9 (BUG-B4-01)
    r2_client = r2_storage.build_client()
    with httpx.Client(follow_redirects=True) as http_client:
        for generation in rows:
            stats["scanned"] += 1
            uploaded: list = []
            try:
                outcome = _mirror_generation(db, generation, http_client=http_client, r2_client=r2_client,
                                             uploaded=uploaded)
                if changed_since_loaded(db, FreepikGeneration, generation, snapshots.get(generation.id)):
                    # Round 9 (BUG-B4-01): someone else updated the row while we
                    # downloaded (media push / admin upload / fresh link) - keep theirs.
                    db.expire(generation)
                    outcome = "superseded"
                    _discard_objects(uploaded, r2_client)  # round 11: not referenced by the row - don't orphan them
                db.commit()
            except Exception as exc:  # noqa: BLE001 - a DB-layer failure on one row must not kill the whole sweep
                db.rollback()
                logger.warning("Freepik asset mirror commit failed for generation id=%s: %s", generation.id, exc)
                continue
            stats[outcome] = stats.get(outcome, 0) + 1

    return stats
