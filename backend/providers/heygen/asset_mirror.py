# providers/heygen/asset_mirror.py
"""
Mirrors HeyGen's own asset URLs into our own R2 storage, so a generation
stays viewable long after HeyGen's CDN link expires. Mirrors
providers/freepik/asset_mirror.py exactly (this package's template for the
feature, built first for Freepik after a captured generation's "Open
Original" turned into an Akamai error page once its Pikaso token had
lapsed) - HeyGen's own video_url/download_url/thumbnail_url/preview_url
(see models.py) are signed with the identical kind of short-lived `Expires=`/
`Signature=` token, so the same failure mode applies here too.

Runs as a periodic sweep (main.py's _periodic_heygen_asset_mirror_dispatch),
not inline during capture normalization - fetching and re-uploading an asset
is a real network round-trip with no business adding latency to the ingest
request path, and a sweep can be resumed/retried independently of capture
traffic. Each row is committed individually so a crash mid-sweep never
leaves a half-mirrored row in an ambiguous state, and one bad URL can't roll
back everyone else's progress in the same batch.
"""
import logging
import time
from datetime import datetime, timedelta
from mimetypes import guess_extension
from typing import Optional
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from utils.safe_fetch import fetch_to_spool  # SEC-028 / LEAK-002: public hosts only, size-capped, streamed
from sqlalchemy.orm import Session

from utils.mirror_errors import changed_since_loaded, is_transient_mirror_error, snapshot_row, still_retryable  # round 9
from providers.heygen.constants import PROVIDER
from providers.heygen.models import HeygenGeneration
from utils import r2_storage

logger = logging.getLogger(__name__)

FETCH_TIMEOUT_SECONDS = 20.0
MIRROR_KEY_PREFIX = "heygen-mirror"
# See providers/freepik/asset_mirror.py's identical constant - a bulk sweep
# firing many rapid requests at a provider's CDN risks tripping its own
# rate-limit/WAF into 403s that look identical to a genuinely expired token
# but aren't. Paced defensively here too even though HeyGen's own backlog is
# far smaller today.
REQUEST_PACING_SECONDS = 0.4

# How much later than a failed attempt updated_at must be before the row counts
# as genuinely re-captured - see requeue_failed_mirrors for why a bare `>`
# comparison is not enough.
REQUEUE_MIN_CHANGE_GAP = timedelta(seconds=60)


def _asset_url_candidates(generation: HeygenGeneration) -> list[str]:
    # Same priority normalization.py's _project_into_generation_record uses
    # for GenerationRecord.canonical_asset_url (video_url first) - kept in
    # lockstep so the mirrored copy is the same asset the rest of the app
    # already treats as canonical, not a different one. video_url and
    # download_url are the same underlying file (download_url just adds a
    # response-content-disposition=attachment query param), so mirroring one
    # covers both the "Open Original" and "Download" buttons. Every non-null
    # candidate is tried in order (see _mirror_one_asset), not just the
    # first: Freepik's own asset_mirror.py (this module's template) found a
    # real 2026-08-05 case where a provider's different asset variants carry
    # INDEPENDENTLY expiring signed tokens - the same risk applies here since
    # HeyGen's video/download/thumbnail/preview URLs are each signed
    # separately (see models.py).
    return [url for url in (generation.video_url, generation.download_url, generation.preview_url) if url]


def _thumbnail_url_candidates(generation: HeygenGeneration) -> list[str]:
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


def _describe_fetch_error(source_url: str, exc: Exception) -> str:
    """Host-and-status-first description that survives the [:500] truncation
    in _mirror_generation below even when the signed URL's own query string
    is huge (a HeyGen signature alone regularly runs several hundred
    characters). Plain str(exc) - e.g. httpx's own "Client error '403
    Forbidden' for url '<the whole signed URL>'" - usually spends its entire
    truncated budget on that query string before reaching the one thing that
    would actually explain a 403 on a URL whose own Expires= param is still
    comfortably in the future: the response BODY (a CloudFront/S3 fetch
    rejection typically returns a short XML/JSON body naming the real reason,
    e.g. "SignatureDoesNotMatch" vs "Request has expired" vs a WAF block
    page) - captured here instead of being pushed out of the truncation
    window by the URL."""
    host = urlparse(source_url).netloc
    if isinstance(exc, httpx.HTTPStatusError):
        body_snippet = (exc.response.text or "").strip()[:300]
        suffix = f": {body_snippet}" if body_snippet else ""
        return f"HTTP {exc.response.status_code} from {host}{suffix}"
    return f"{type(exc).__name__} fetching {host}: {exc}"


def _mirror_one_asset(http_client: httpx.Client, r2_client, *, source_urls: list[str], key_prefix: str) -> str:
    """Tries each candidate URL in order until one fetches successfully -
    see _asset_url_candidates' docstring for why a single dead candidate
    must not abort the whole asset. Raises the last candidate's error only
    once every candidate has failed (as a RuntimeError carrying
    _describe_fetch_error's message, not the raw exception - see that
    function's docstring for why). Returns the R2 object KEY, not a URL -
    the bucket is private (see r2_storage.py's module docstring), so nothing
    should ever store a "permanent" link to it; a fresh presigned URL is
    minted from this key at serialization time instead."""
    last_message: Optional[str] = None
    last_exc: Optional[Exception] = None
    for source_url in source_urls:
        try:
            body, content_type, _size = fetch_to_spool(http_client, source_url, timeout=FETCH_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - try the next candidate, only the last failure is ever raised
            last_message = _describe_fetch_error(source_url, exc)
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
    # Round 9 (REL-B4-06 fix-check): chained, so the sweep can still tell a
    # timeout / 5xx (retry later) from a permanent failure.
    raise RuntimeError(last_message or "no candidate URL succeeded") from last_exc


def _asset_slot_filled(generation: HeygenGeneration) -> bool:
    """Round 11 (PERF-R11-B4-06): the main file is already stored (for a Freepik video: the clip,
    not a start-frame still) - a retry only fetches what is still missing."""
    return bool(generation.mirrored_asset_key)


def _discard_objects(keys: list, r2_client) -> None:
    for key in keys:
        try:
            r2_storage.delete_object(key, client=r2_client)
        except Exception:  # noqa: BLE001 - an orphan is only logged
            logger.warning("asset mirror: could not delete the superseded object %s", key, exc_info=True)


def _mirror_generation(db: Session, generation: HeygenGeneration, *, http_client: httpx.Client, r2_client,
                       uploaded: Optional[list] = None) -> str:
    """Mirrors one row's assets and updates it in place. Returns "mirrored",
    "skipped" (nothing to mirror), or "failed" (every candidate URL for at
    least one asset slot failed - never raises, so one bad row can't take
    down the rest of the sweep)."""
    asset_candidates = _asset_url_candidates(generation)
    thumbnail_candidates = _thumbnail_url_candidates(generation)
    if not asset_candidates and not thumbnail_candidates:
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
    # view) is deliberately left untouched here - see
    # providers/freepik/asset_mirror.py's identical comment for why.

    return "mirrored"


def mirror_pending_generations(db: Session, *, limit: int = 25) -> dict:
    """Sweeps up to `limit` un-mirrored rows, newest first - a generation's
    HeyGen token is most likely still valid the more recently it was
    captured, so prioritizing newest gives the sweep the best odds of
    actually succeeding before a link dies un-mirrored. Rows already marked
    "failed" or "skipped" are terminal and not retried automatically here -
    a dead signed URL will never start working again on its own, so an
    infinite auto-retry would just hammer it forever. requeue_failed_mirrors
    below is what puts such a row back into this sweep, once its URLs have
    actually been re-captured."""
    stats = {"scanned": 0, "mirrored": 0, "skipped": 0, "failed": 0, "r2_not_configured": False}
    if not r2_storage.is_configured():
        stats["r2_not_configured"] = True
        return stats

    rows = (
        db.query(HeygenGeneration)
        .filter(HeygenGeneration.provider == PROVIDER, HeygenGeneration.asset_mirror_status == "pending")
        .order_by(HeygenGeneration.created_at.desc())
        .limit(limit)
        .all()
    )
    if not rows:
        return stats
    # Give the connection back before the downloads and R2 uploads below (they
    # can take minutes on a slow CDN). The rows stay loaded (expire_on_commit
    # is off) and each row's own commit takes a connection just for its write.
    db.commit()

    snapshots = {g.id: snapshot_row(HeygenGeneration, g) for g in rows}  # round 9 (BUG-B4-01)
    r2_client = r2_storage.build_client()
    with httpx.Client(follow_redirects=True) as http_client:
        for generation in rows:
            stats["scanned"] += 1
            uploaded: list = []
            try:
                outcome = _mirror_generation(db, generation, http_client=http_client, r2_client=r2_client,
                                             uploaded=uploaded)
                if changed_since_loaded(db, HeygenGeneration, generation, snapshots.get(generation.id)):
                    # Round 9 (BUG-B4-01): someone else updated the row while we
                    # downloaded (media push / admin upload / fresh link) - keep theirs.
                    db.expire(generation)
                    outcome = "superseded"
                    _discard_objects(uploaded, r2_client)  # round 11: not referenced by the row - don't orphan them
                db.commit()
            except Exception as exc:  # noqa: BLE001 - a DB-layer failure on one row must not kill the whole sweep
                db.rollback()
                logger.warning("HeyGen asset mirror commit failed for generation id=%s: %s", generation.id, exc)
                continue
            stats[outcome] = stats.get(outcome, 0) + 1

    return stats


def requeue_failed_mirrors(db: Session, *, limit: int = 200, force: bool = False) -> dict:
    """Puts terminal ("failed"/"skipped") rows back into the sweep above.

    Without this, a row whose HeyGen URL expired before the sweep first
    reached it stays preview-less forever: the Capture Center card exhausts
    every candidate URL and renders "No preview", and nothing ever tries
    again. That is not a hypothetical - HeyGen serves thumbnails from
    short-lived `.../avatar_tmp/...` links, and rows have already failed here
    with a 403 for exactly that reason.

    Retrying blindly would just hammer a dead link, which is why the original
    sweep made these states terminal. The condition that makes a retry
    worthwhile is that the row has been RE-CAPTURED since the failed attempt:
    normalization refreshes video_url/thumbnail_url every time a new listing
    row arrives for the same video, so an updated_at meaningfully later than
    asset_mirror_attempted_at means the URLs on the row now are not the ones
    that failed. Rows that haven't changed are left alone unless `force` is set
    (an operator explicitly deciding to spend the requests anyway).

    The comparison needs REQUEUE_MIN_CHANGE_GAP rather than a plain `>`: the
    single commit that records a failed attempt writes asset_mirror_attempted_at
    and bumps updated_at, so updated_at is always a few microseconds later than
    attempted_at even when nothing has been re-captured. A bare `>` therefore
    called every failed row "re-captured" and re-queued the whole set - exactly
    the hammering this guard exists to prevent. A real re-capture arrives on a
    later listing response, minutes or hours afterwards, so any gap this small
    is self-evidently the bookkeeping write and not new data.

    Only flips status back to "pending" - the actual fetch/upload stays with
    mirror_pending_generations, so there is one code path that mirrors, and
    this stays cheap enough to call from a request handler."""
    stats = {"scanned": 0, "requeued": 0, "unchanged_since_failure": 0, "no_candidate_url": 0}

    # Round 9 (BUG-B4-09): LIMIT was applied BEFORE the "re-captured" test, so once
    # the newest `limit` failed rows were dead links (the normal case) an older row
    # that WAS re-captured was never even looked at. Page through the failed rows
    # (newest first) until `limit` rows have been re-queued.
    def _failed_rows():
        last_id = None
        while True:
            query = db.query(HeygenGeneration).filter(
                HeygenGeneration.provider == PROVIDER,
                HeygenGeneration.asset_mirror_status.in_(("failed", "skipped")),
            )
            if last_id is not None:
                query = query.filter(HeygenGeneration.id < last_id)
            batch = query.order_by(HeygenGeneration.id.desc()).limit(500).all()
            if not batch:
                return
            yield from batch
            last_id = batch[-1].id

    for generation in _failed_rows():
        if stats["requeued"] >= limit or stats["scanned"] >= 20_000:
            break
        stats["scanned"] += 1
        # Nothing to fetch means "skipped" was the honest answer and still is;
        # re-queueing would only make the sweep re-derive that same verdict.
        if not (_asset_url_candidates(generation) or _thumbnail_url_candidates(generation)):
            stats["no_candidate_url"] += 1
            continue
        if not force:
            attempted_at = generation.asset_mirror_attempted_at
            updated_at = generation.updated_at
            unchanged = (
                attempted_at is None
                or updated_at is None
                or (updated_at - attempted_at) < REQUEUE_MIN_CHANGE_GAP
            )
            if unchanged:
                stats["unchanged_since_failure"] += 1
                continue
        generation.asset_mirror_status = "pending"
        generation.asset_mirror_error = None
        db.add(generation)
        stats["requeued"] += 1

    if stats["requeued"]:
        db.commit()
    return stats
