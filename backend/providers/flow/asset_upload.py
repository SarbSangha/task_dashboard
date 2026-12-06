# providers/flow/asset_upload.py
"""Flow files uploaded by the browser extension.

Since November 2026 Flow serves its files through signed-in addresses only:
- a thumbnail at flow.google.com/asb/<token> (or lh3.googleusercontent.com/asb/<token>),
- the video at .../asb/<token>=mm,18,15, which redirects to a
  googlevideo.com/videoplayback link bound to the viewer's IP and expiring
  within hours.
Fetched from the server (no Google sign-in) every one of these answers an HTML
sign-in page (checked 2026-11-11), so asset_mirror.py can't copy them. The
extension downloads them in the signed-in browser instead and uploads the
bytes here; they land in the same R2 keys the mirror uses
(flow-mirror/<generation id>/...), so the dashboard shows them unchanged.

POST /api/providers/flow/capture/assets/needed   which of these media ids still need files
POST /api/providers/flow/capture/assets/{media_id} upload one file (kind: video | thumbnail | image)
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from database_config import get_operational_db
from providers.capture_access import ensure_can_push_media
from providers.flow.asset_mirror import MIRROR_KEY_PREFIX
from providers.flow.capture import resolve_flow_actor, resolve_flow_tool
from providers.flow.constants import PROVIDER
from providers.flow.models import FlowGeneration
from utils import r2_storage

logger = logging.getLogger("flow_asset_upload")
router = APIRouter()

MAX_UPLOAD_BYTES = 150 * 1024 * 1024          # a long 1080p clip stays well under this
MAX_MEDIA_IDS = 100
KINDS = {"video": "video/", "thumbnail": "image/", "image": "image/"}
EXTENSIONS = {"video/mp4": ".mp4", "video/webm": ".webm", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


class AssetsNeededRequest(BaseModel):
    media_ids: List[str] = Field(default_factory=list, max_length=MAX_MEDIA_IDS)
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    extension_ticket: Optional[str] = Field(None, max_length=4000)


def _sniff(data: bytes) -> Optional[str]:
    """The media type the file's first bytes say it is (SEC-027, round 10)."""
    head = data[:16]
    if head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _broken_or_missing(key: Optional[str]) -> bool:
    """No file yet, or the HTML page an earlier link-based copy stored (row 44)."""
    return not key or key.lower().endswith((".html", ".htm", ".bin"))


def _is_video(generation: FlowGeneration) -> bool:
    settings = (generation.metadata_json or {}).get("rmwSettings") or {}
    return (generation.media_type or "").lower() == "video" or (settings.get("type") or "").lower() == "video"


def _actor(request: Request, db: Session, usage_ticket: Optional[str], extension_ticket: Optional[str]):
    tool = resolve_flow_tool(db)
    if not tool:
        raise HTTPException(status_code=404, detail="Flow is not configured")
    return resolve_flow_actor(request=request, db=db, tool=tool, usage_ticket=usage_ticket, extension_ticket=extension_ticket)



def _discard_upload(key: str) -> None:
    """Delete an object this request uploaded but did not end up referencing (round 11)."""
    try:
        r2_storage.delete_object(key)
    except Exception:  # noqa: BLE001 - an orphan is logged, the request's own error matters more
        logger.warning("flow asset upload: could not delete the unused object %s", key, exc_info=True)

@router.post("/capture/assets/needed")
def assets_needed(payload: AssetsNeededRequest, request: Request, db: Session = Depends(get_operational_db)):
    """Of the media ids visible in the signed-in Flow project, the captured
    generations that still have no file (or a broken one), and what to send."""
    _actor(request, db, payload.usage_ticket, payload.extension_ticket)
    media_ids = sorted({f"{m}".strip()[:160] for m in payload.media_ids if f"{m}".strip()})
    if not media_ids:
        return {"success": True, "needed": []}
    rows = (
        db.query(FlowGeneration)
        .filter(FlowGeneration.provider == PROVIDER, FlowGeneration.primary_media_id.in_(media_ids),
                FlowGeneration.archived_at.is_(None),
                or_(FlowGeneration.mirrored_asset_key.is_(None), FlowGeneration.mirrored_thumbnail_key.is_(None),
                    FlowGeneration.mirrored_asset_key.ilike("%.html"), FlowGeneration.mirrored_asset_key.ilike("%.bin")))
        .all()
    )
    needed = []
    for row in rows:
        video = _is_video(row)
        kinds = []
        if _broken_or_missing(row.mirrored_asset_key):
            kinds.append("video" if video else "image")
        if video and _broken_or_missing(row.mirrored_thumbnail_key):
            kinds.append("thumbnail")
        if kinds:
            needed.append({"mediaId": row.primary_media_id, "generationId": row.id, "kinds": kinds})
    return {"success": True, "needed": needed}


@router.post("/capture/assets/{media_id}")
def upload_asset(
    media_id: str,
    request: Request,
    kind: str = Form(...),
    file: UploadFile = File(...),
    usage_ticket: Optional[str] = Form(None),
    extension_ticket: Optional[str] = Form(None),
    db: Session = Depends(get_operational_db),
):
    """One file for a captured Flow generation, downloaded by the extension in
    the signed-in browser. Only an image or video is stored."""
    actor = _actor(request, db, usage_ticket, extension_ticket)
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        raise HTTPException(status_code=400, detail="kind must be video, thumbnail or image")
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    # SEC-027 (round 10): only the listed types (image/svg+xml passed the old "image/"
    # prefix test and can carry script).
    if not content_type.startswith(KINDS[kind]) or content_type not in EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"A {kind} upload must be {KINDS[kind]}*, got {content_type or 'nothing'}")
    generation = (
        db.query(FlowGeneration)
        .filter(FlowGeneration.provider == PROVIDER, FlowGeneration.primary_media_id == media_id[:160],
                FlowGeneration.archived_at.is_(None))
        .first()
    )
    if generation is None:
        raise HTTPException(status_code=404, detail="No captured Flow generation with this media id")
    # SEC-027 (round 10): any ticketed user could replace any generation's stored video or
    # image. Now: the owner, an admin, or (unowned / shared account) someone assigned to
    # Flow - the media-push rule - and only to fill a missing or broken file, never to
    # replace a good one.
    ensure_can_push_media(db, actor, tool_id=generation.tool_id, owner_user_id=generation.owner_user_id)
    current_key = generation.mirrored_thumbnail_key if kind == "thumbnail" else generation.mirrored_asset_key
    if not _broken_or_missing(current_key):
        raise HTTPException(status_code=409, detail="This generation already has that file")
    if not r2_storage.is_configured():
        raise HTTPException(status_code=503, detail="File storage isn't configured on the server")

    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The file is too large")
    if _sniff(data) != content_type:
        # The bytes decide, not the label the client sent.
        raise HTTPException(status_code=400, detail=f"The file's contents are not {content_type}")

    suffix = "thumb" if kind == "thumbnail" else "asset"
    key = f"{MIRROR_KEY_PREFIX}/{generation.id}/{uuid4().hex[:8]}-{suffix}{EXTENSIONS.get(content_type, '')}"
    # Up to 150 MB to R2. A plain `def` handler runs in the thread pool, so the
    # event loop keeps serving others; and the database connection goes back
    # first - holding it idle in a transaction for the whole upload counted
    # against the pool every other request needs. close() releases it (the
    # rule tests/db_session_hold_smoke.py enforces); it also detaches
    # `generation`, so the row is re-loaded by id before it is written to.
    generation_id = generation.id
    db.close()
    r2_storage.put_object(key, data, content_type=content_type)
    # Round 11 (SEC-R11-B4-07): re-load the row LOCKED and check the slot again - a concurrent
    # upload (or the mirror) may have stored a good file during ours. Then the good file stays
    # and our just-uploaded object is deleted, instead of silently replacing it and orphaning
    # the other object.
    try:
        generation = db.query(FlowGeneration).filter(FlowGeneration.id == generation_id).with_for_update().first()
        if generation is None:
            raise HTTPException(status_code=404, detail="The captured Flow generation was removed during the upload")
        current_key = generation.mirrored_thumbnail_key if kind == "thumbnail" else generation.mirrored_asset_key
        if not _broken_or_missing(current_key):
            raise HTTPException(status_code=409, detail="This generation already has that file")
    except BaseException:
        db.rollback()
        _discard_upload(key)
        raise
    if kind == "thumbnail":
        generation.mirrored_thumbnail_key = key
    else:
        generation.mirrored_asset_key = key
        if kind == "video" and not generation.media_type:
            generation.media_type = "video"
    generation.asset_mirror_status = "mirrored"
    generation.asset_mirror_attempted_at = datetime.utcnow()
    generation.asset_mirror_error = None
    try:
        db.commit()
    except BaseException:
        db.rollback()
        _discard_upload(key)
        raise
    logger.info("flow asset uploaded: generation=%s kind=%s bytes=%s", generation.id, kind, len(data))
    return {"success": True, "generationId": generation.id, "kind": kind, "bytes": len(data)}
