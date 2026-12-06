"""
AI Library API - drag-and-drop uploads into the connected Google Drive.

Visibility is the "ai_library" Section Access grant (Admin Queue -> Section
Access); admins always have it, and only admins can connect or disconnect
the Google account.

The file bytes never touch this server. For each file:

1. POST /uploads with the name, size, type and client. The server works out
   the folder - AI Library / <IST date> / <user> / <client> / <kind>, the
   kind folder (Images, Videos, Music, ...) from the file's type, so a mixed
   drop (or a whole folder) lands sorted - creating any missing level, asks
   Drive for a resumable upload session in it, records a "pending" row and
   returns the session URL.
2. The browser PUTs the file to that URL in chunks (see
   my-dashboard/src/utils/driveResumableUpload.js), resuming from Drive's
   own byte count if the connection drops.
3. POST /uploads/{id}/complete with the Drive file id Drive returned. The
   server looks the file up on Drive itself and only marks the row
   "complete" if it is in the expected folder with the expected size.
"""

import logging
import mimetypes
import os
import re
import secrets
import threading

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from utils.http_headers import content_disposition  # round 11 (SEC-R11-B1-01 / BUG-R11-B6-09)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import defer, Session

from database_config import get_operational_db
from models_new import (
    AiLibraryActivity, AiLibraryFolderShare, AiLibraryShare, AiLibraryUpload, GenerationClient, User,
)
from services import google_drive_service as drive
from utils.credential_crypto import decrypt_secret
from utils.permissions import has_any_role, require_admin, require_ai_library_access
from utils.xlsx_compat import excel_safe

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ai-library", tags=["AI Library"])

IST_OFFSET = timedelta(minutes=330)
# Drive requires every chunk but the last to be a multiple of 256 KiB.
CHUNK_SIZE_BYTES = 32 * 256 * 1024  # 8 MiB
OAUTH_STATE_SALT = "ai-library-google-oauth"
OAUTH_STATE_MAX_AGE_SECONDS = 600
CALLBACK_PATH = "/api/ai-library/google/callback"


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _drive_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, drive.DriveNotConfigured):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, drive.DriveNotConnected):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, drive.DriveError):
        return HTTPException(status_code=502, detail=f"Google Drive: {exc}")
    if isinstance(exc, httpx.HTTPError):
        return HTTPException(status_code=502, detail="Could not reach Google Drive. Try again in a moment.")
    raise exc


def _state_serializer() -> URLSafeTimedSerializer:
    secret = (os.getenv("SECRET_KEY") or "").strip() or "rmw-dev-ai-library-state"
    return URLSafeTimedSerializer(secret_key=secret, salt=OAUTH_STATE_SALT)


def _redirect_uri(request: Request) -> str:
    """Must match an Authorized redirect URI on the Google OAuth client
    exactly. Set GOOGLE_OAUTH_REDIRECT_URI in production: behind nginx the
    request's own URL can come through as http:// and fail that match."""
    configured = (os.getenv("GOOGLE_OAUTH_REDIRECT_URI") or "").strip()
    if configured:
        return configured
    return f"{str(request.base_url).rstrip('/')}{CALLBACK_PATH}"


def _frontend_origin() -> str:
    parsed = urlparse((os.getenv("FRONTEND_URL") or "http://localhost:5173").strip())
    return f"{parsed.scheme}://{parsed.netloc}"


def _frontend_panel_url(**params) -> str:
    base = (os.getenv("FRONTEND_URL") or "http://localhost:5173").strip().rstrip("/")
    query = f"?{urlencode(params)}" if params else ""
    return f"{base}/dashboard/ai-library{query}"


def _ist_today() -> date:
    return (datetime.utcnow() + IST_OFFSET).date()


def _is_admin(user: User) -> bool:
    return has_any_role(user, {"admin"})


def _owned_upload(db: Session, upload_id: int, user: User) -> AiLibraryUpload:
    record = db.query(AiLibraryUpload).filter(AiLibraryUpload.id == upload_id).first()
    if not record or record.user_id != user.id:
        raise HTTPException(status_code=404, detail="Upload not found")
    return record


# A file's kind decides its folder under the client (history filters by it too).
KIND_FOLDERS = {"image": "Images", "video": "Videos", "audio": "Music", "document": "Documents",
                "archive": "Archives", "other": "Other"}
_VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".wmv", ".flv", ".mpg", ".mpeg", ".3gp", ".mts", ".m2ts")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif", ".raw",
               ".cr2", ".nef", ".arw", ".dng", ".ico")
_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wma", ".aif", ".aiff", ".mid", ".midi")


def file_mime_type(file_name: str, mime_type: Optional[str]) -> str:
    """The browser's type, else one guessed from the extension (browsers send
    none for some files, e.g. .mkv)."""
    given = (mime_type or "").strip().lower()
    if given and given != "application/octet-stream":
        return given
    return mimetypes.guess_type(file_name)[0] or given or "application/octet-stream"


def file_kind(file_name: str, mime_type: str) -> str:
    """One of FILE_KINDS, by the same rules as file_kind_expr (the history's)."""
    mime, name = (mime_type or "").lower(), file_name.lower()
    if mime.startswith("video/") or name.endswith(_VIDEO_EXTS):
        return "video"
    if mime.startswith("image/") or name.endswith(_IMAGE_EXTS):
        return "image"
    if mime.startswith("audio/") or name.endswith(_AUDIO_EXTS):
        return "audio"
    if name.endswith(_ARCHIVE_EXTS) or any(k in mime for k in ("zip", "rar", "7z")):
        return "archive"
    if (mime.startswith("text/") or mime == "application/pdf" or "officedocument" in mime or "msword" in mime
            or name.endswith(_DOC_EXTS)):
        return "document"
    return "other"


def _resolve_target_folder(db: Session, access_token: str, root_id: str, upload_day: date,
                           user: User, client: GenerationClient, kind: str, chain: list[str]) -> str:
    """Folder id for AI Library / <day> / <user> / <client> / <kind folder>.
    Appends each level's id to `chain` as it goes, so a caller that hits a
    stale cached folder knows which cache entries to drop."""
    parent = root_id
    for cache_key, name in (
        (upload_day.isoformat(), upload_day.isoformat()),
        (f"user:{user.id}", drive.clean_folder_name(user.name, f"User {user.id}")),
        (f"client:{client.id}", drive.clean_folder_name(client.name, f"Client {client.id}")),
        (f"kind:{kind}", KIND_FOLDERS[kind]),
    ):
        parent = drive.ensure_folder(db, access_token, parent, cache_key, name)
        chain.append(parent)
    return parent


def _first_stale_folder(access_token: str, path_ids: list[str]) -> Optional[str]:
    """The first folder, walking root -> leaf, that is gone or trashed."""
    for folder_id in path_ids:
        info = drive.get_file(access_token, folder_id, "id,trashed", missing_ok=True)
        if not info or info.get("trashed"):
            return folder_id
    return None


# ─── Connection ──────────────────────────────────────────────────────────────

@router.get("/status")
def ai_library_status(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    return {
        "success": True,
        **drive.connection_status(db),
        "canManage": _is_admin(current_user),
        "maxFileSizeBytes": drive.max_file_size_bytes(),
        "chunkSizeBytes": CHUNK_SIZE_BYTES,
    }


@router.get("/google/connect")
def ai_library_google_connect(request: Request, current_user: User = Depends(require_admin)):
    """The Google consent URL. The frontend navigates the window to it;
    Google sends the admin back to /google/callback below."""
    try:
        state = _state_serializer().dumps({"uid": current_user.id, "n": secrets.token_urlsafe(12)})
        return {"success": True, "url": drive.build_auth_url(state, _redirect_uri(request))}
    except Exception as exc:  # noqa: BLE001 - mapped to an HTTP error
        raise _drive_http_error(exc)


@router.get("/google/callback", name="ai_library_google_callback")
def ai_library_google_callback(
    request: Request,
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
):
    """Google's redirect target. A browser redirect carries no X-Session-Id
    header, so the admin is identified by the signed `state` minted in
    /google/connect, and re-checked against the database here."""
    # Round 11 (SEC-R11-F4-10): only a short CODE goes back in the URL - the dashboard shows its
    # own fixed sentence for it. The text used to travel in ?drive_error=, so anyone could link
    # staff to the real dashboard with their own wording in the app's error banner (and Google's
    # raw `error` value was reflected into it too).
    if error:
        return RedirectResponse(_frontend_panel_url(drive_error="cancelled"))
    if not code or not state:
        return RedirectResponse(_frontend_panel_url(drive_error="no_code"))

    try:
        payload = _state_serializer().loads(state, max_age=OAUTH_STATE_MAX_AGE_SECONDS)
    except SignatureExpired:
        return RedirectResponse(_frontend_panel_url(drive_error="expired"))
    except BadSignature:
        return RedirectResponse(_frontend_panel_url(drive_error="invalid"))

    admin = db.query(User).filter(User.id == payload.get("uid")).first()
    if not admin or admin.is_deleted or not admin.is_active or not _is_admin(admin):
        return RedirectResponse(_frontend_panel_url(drive_error="not_admin"))

    try:
        drive.release_connection(db)
        tokens = drive.exchange_code(code, _redirect_uri(request))
        previous = drive.load_connection(db)
        drive.release_connection(db)        # build_connection makes several Google calls
        value = drive.build_connection(tokens, previous, admin.id, datetime.utcnow().isoformat() + "Z")
    except (drive.DriveNotConfigured, drive.DriveError, httpx.HTTPError) as exc:
        logger.warning("ai_library: Google connect failed: %s", exc)
        code_name = ("not_configured" if isinstance(exc, drive.DriveNotConfigured)
                     else "unreachable" if isinstance(exc, httpx.HTTPError) else "connect_failed")
        return RedirectResponse(_frontend_panel_url(drive_error=code_name))

    if previous.get("rootFolderId") != value["rootFolderId"]:
        # A different account (or a deleted root) means none of the cached
        # folder ids exist in the new tree.
        drive.forget_folders(db, [previous.get("rootFolderId")])
    drive.save_connection(db, value, admin.id)
    db.commit()
    logger.info("ai_library: Google Drive connected as %s by user_id=%s", value.get("accountEmail"), admin.id)
    return RedirectResponse(_frontend_panel_url(drive="connected"))


@router.post("/google/disconnect")
def ai_library_google_disconnect(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_admin),
):
    value = drive.load_connection(db)
    refresh_token = decrypt_secret(value.get("refreshTokenEnc")) if value.get("refreshTokenEnc") else None
    if refresh_token:
        drive.release_connection(db)
        drive.revoke(refresh_token)
    # The root folder id is kept, so reconnecting the same account carries
    # on in the same "AI Library" folder.
    drive.save_connection(db, {
        "accountEmail": value.get("accountEmail"),
        "rootFolderId": value.get("rootFolderId"),
        "rootFolderName": value.get("rootFolderName"),
    }, current_user.id)
    db.commit()
    return {"success": True, **drive.connection_status(db)}


# ─── Uploads ─────────────────────────────────────────────────────────────────

class UploadCreateIn(BaseModel):
    fileName: str = Field(..., min_length=1, max_length=500)
    sizeBytes: int = Field(..., ge=0)
    mimeType: Optional[str] = Field(None, max_length=255)
    clientId: int


class UploadCompleteIn(BaseModel):
    driveFileId: str = Field(..., min_length=1, max_length=128)


class UploadFailIn(BaseModel):
    error: Optional[str] = Field(None, max_length=1000)


@router.post("/uploads")
def create_ai_library_upload(
    body: UploadCreateIn,
    request: Request,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    max_size = drive.max_file_size_bytes()
    if body.sizeBytes > max_size:
        raise HTTPException(status_code=413, detail=f"File is larger than the {max_size / 1024 ** 3:g} GB limit.")

    client = db.query(GenerationClient).filter(GenerationClient.id == body.clientId).first()
    if not client or not client.is_active:
        raise HTTPException(status_code=400, detail="Pick an active client for this upload.")

    # Round 11 (BUG-R11-B3-06s): control characters are dropped when stored (they broke the export).
    file_name = _CONTROL_CHARS.sub("", body.fileName).strip().replace("/", "-").replace("\\", "-")[:500] or "file"
    mime_type = file_mime_type(file_name, body.mimeType)
    kind = file_kind(file_name, mime_type)
    upload_day = _ist_today()
    # The browser always sends Origin on this cross-origin POST, and script
    # cannot forge it. A non-browser caller can, but that only decides which
    # site Drive lets PUT to the session that caller already holds.
    # Without one, Drive opens the session for no origin and the browser's
    # PUTs fail CORS, so fall back to the dashboard's own origin.
    origin = request.headers.get("origin") or _frontend_origin()

    try:
        access_token, connection = drive.connected_access_token(db)
        root_id = connection["rootFolderId"]
        for attempt in range(2):
            chain: list[str] = []
            try:
                folder_id = _resolve_target_folder(db, access_token, root_id, upload_day, current_user, client, kind,
                                                   chain)
                drive.release_connection(db)   # only Drive calls until the record is saved below
                # Drive happily accepts uploads into a trashed folder - the file
                # just lands in the trash too. `trashed` is also true when any
                # parent is trashed, so checking the leaf covers the whole path.
                leaf = drive.get_file(access_token, folder_id, "id,trashed", missing_ok=True)
                if not leaf or leaf.get("trashed"):
                    raise drive.DriveError(404, "The upload folder was deleted or trashed in Drive.")
                upload_url = drive.start_resumable_session(
                    access_token, name=file_name, mime_type=mime_type, size_bytes=body.sizeBytes,
                    parent_id=folder_id, origin=origin,
                )
                break
            except drive.DriveError as exc:
                if exc.status_code != 404 or attempt:
                    raise
                # Someone deleted or trashed a folder in Drive by hand. Forget
                # only that folder (and what is cached beneath it): dropping the
                # whole chain would also forget the still-valid date folder and
                # make the next upload create a second one beside it.
                stale = _first_stale_folder(access_token, [root_id, *chain]) or (chain[-1] if chain else None)
                if stale == root_id:
                    drive.forget_folders(db, [root_id])
                    root_id = drive.create_folder(access_token, drive.ROOT_FOLDER_NAME, None)
                    connection = {**connection, "rootFolderId": root_id}
                    drive.save_connection(db, connection, connection.get("connectedByUserId"))
                    db.commit()
                elif stale:
                    drive.forget_folders(db, [stale])
    except Exception as exc:  # noqa: BLE001 - mapped to an HTTP error
        raise _drive_http_error(exc)

    record = AiLibraryUpload(
        user_id=current_user.id,
        client_id=client.id,
        user_name=current_user.name,
        client_name=client.name,
        upload_date=upload_day,
        file_name=file_name,
        mime_type=mime_type,
        size_bytes=body.sizeBytes,
        folder_path=" / ".join([
            connection.get("rootFolderName") or drive.ROOT_FOLDER_NAME,
            upload_day.isoformat(),
            drive.clean_folder_name(current_user.name, f"User {current_user.id}"),
            drive.clean_folder_name(client.name, f"Client {client.id}"),
            KIND_FOLDERS[kind],
        ]),
        drive_folder_id=folder_id,
        status="pending",
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return {
        "success": True,
        "upload": record.to_dict(),
        "uploadUrl": upload_url,
        "chunkSizeBytes": CHUNK_SIZE_BYTES,
    }


@router.post("/uploads/{upload_id}/complete")
def complete_ai_library_upload(
    upload_id: int,
    body: UploadCompleteIn,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    record = _owned_upload(db, upload_id, current_user)
    if record.status == "complete":
        return {"success": True, "upload": record.to_dict()}

    try:
        access_token, _ = drive.connected_access_token(db)
        info = drive.get_file(access_token, body.driveFileId, "id,name,size,mimeType,webViewLink,parents,trashed",
                              missing_ok=True)
    except Exception as exc:  # noqa: BLE001 - mapped to an HTTP error
        raise _drive_http_error(exc)

    # The browser reports the id, so check it really is this upload's file
    # before the history points anyone at it.
    if (
        not info
        or info.get("trashed")
        or record.drive_folder_id not in (info.get("parents") or [])
        or info.get("name") != record.file_name
        or int(info.get("size") or 0) != int(record.size_bytes or 0)
    ):
        raise HTTPException(status_code=400, detail="That file was not found in this upload's Drive folder.")

    record.drive_file_id = info["id"]
    record.drive_web_link = info.get("webViewLink")
    record.status = "complete"
    record.error = None
    record.completed_at = datetime.utcnow()
    db.commit()
    return {"success": True, "upload": record.to_dict()}


@router.post("/uploads/{upload_id}/fail")
def fail_ai_library_upload(
    upload_id: int,
    body: UploadFailIn,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    record = _owned_upload(db, upload_id, current_user)
    if record.status == "pending":
        record.status = "failed"
        record.error = (_CONTROL_CHARS.sub("", body.error or "") or "Upload did not finish.").strip()[:1000]  # round 11
        db.commit()
    return {"success": True, "upload": record.to_dict()}


# ── History filters (list, options, Excel export) ───────────────────────────

FILE_KINDS = ("video", "image", "audio", "document", "archive", "other")
FILE_KIND_LABELS = {
    "video": "Video", "image": "Image", "audio": "Audio", "document": "Document",
    "archive": "Archive", "other": "Other",
}
STATUS_LABELS = {"complete": "Uploaded", "pending": "Incomplete", "failed": "Failed"}
SORTS = {"newest", "oldest", "largest", "smallest", "name"}
_ARCHIVE_EXTS = (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz")
_DOC_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv", ".psd", ".ai", ".svg")


def file_kind_expr():
    """File type from MIME type, falling back to the extension (archives and
    design files often arrive as application/octet-stream)."""
    mime = func.lower(func.coalesce(AiLibraryUpload.mime_type, ""))
    name = func.lower(AiLibraryUpload.file_name)
    return case(
        (or_(mime.like("video/%"), *[name.like(f"%{ext}") for ext in _VIDEO_EXTS]), "video"),
        (or_(mime.like("image/%"), *[name.like(f"%{ext}") for ext in _IMAGE_EXTS]), "image"),
        (or_(mime.like("audio/%"), *[name.like(f"%{ext}") for ext in _AUDIO_EXTS]), "audio"),
        (or_(*[name.like(f"%{ext}") for ext in _ARCHIVE_EXTS], mime.like("%zip%"), mime.like("%rar%"),
             mime.like("%7z%")), "archive"),
        (or_(mime.like("text/%"), mime.like("application/pdf"), mime.like("%officedocument%"), mime.like("%msword%"),
             *[name.like(f"%{ext}") for ext in _DOC_EXTS]), "document"),
        else_="other",
    )


class HistoryFilters:
    """Every history filter as one dependency, shared by the list, the
    options counts and the Excel export so they always agree."""

    def __init__(
        self,
        start: Optional[date] = Query(None),
        end: Optional[date] = Query(None),
        clientId: Optional[int] = Query(None),
        userId: Optional[int] = Query(None),
        status: Optional[str] = Query(None, pattern="^(pending|complete|failed)$"),
        q: Optional[str] = Query(None, max_length=200),
        kind: Optional[str] = Query(None),
        minMb: Optional[float] = Query(None, ge=0),
        maxMb: Optional[float] = Query(None, ge=0),
    ):
        if start and end and start > end:
            raise HTTPException(status_code=400, detail='"From" date must be on or before the "To" date.')
        if kind and kind not in FILE_KINDS:
            raise HTTPException(status_code=400, detail=f"Unknown file type. Expected one of {list(FILE_KINDS)}")
        if minMb is not None and maxMb is not None and minMb > maxMb:
            raise HTTPException(status_code=400, detail="Minimum size is above the maximum size.")
        self.start, self.end, self.client_id, self.user_id = start, end, clientId, userId
        self.status, self.q, self.kind, self.min_mb, self.max_mb = status, (q or "").strip() or None, kind, minMb, maxMb

    def describe(self, db: Session) -> list[str]:
        fmt = "%d %b %Y"
        parts = []
        if self.start or self.end:
            parts.append(f"Dates: {self.start.strftime(fmt) if self.start else 'start'} – "
                         f"{self.end.strftime(fmt) if self.end else 'today'}")
        if self.client_id:
            name = db.query(func.max(AiLibraryUpload.client_name)).filter(AiLibraryUpload.client_id == self.client_id).scalar()
            parts.append(f"Client: {name or self.client_id}")
        if self.user_id:
            name = db.query(User.name).filter(User.id == self.user_id).scalar()
            parts.append(f"Uploaded by: {name or self.user_id}")
        if self.status:
            parts.append(f"Status: {STATUS_LABELS[self.status]}")
        if self.kind:
            parts.append(f"File type: {FILE_KIND_LABELS[self.kind]}")
        if self.min_mb is not None or self.max_mb is not None:
            parts.append(f"Size: {self.min_mb or 0:g} – {'any' if self.max_mb is None else f'{self.max_mb:g}'} MB")
        if self.q:
            parts.append(f'File name contains "{self.q}"')
        return parts


def _visible_uploads(db: Session, current_user: User):
    query = db.query(AiLibraryUpload)
    # Everyone sees their own uploads; admins see everyone's.
    if not _is_admin(current_user):
        query = query.filter(AiLibraryUpload.user_id == current_user.id)
    return query


def _apply_history_filters(query, f: HistoryFilters, current_user: User, *, skip: tuple = ()):
    if f.user_id and "user" not in skip and _is_admin(current_user):
        query = query.filter(AiLibraryUpload.user_id == f.user_id)
    if f.start and "date" not in skip:
        query = query.filter(AiLibraryUpload.upload_date >= f.start)
    if f.end and "date" not in skip:
        query = query.filter(AiLibraryUpload.upload_date <= f.end)
    if f.client_id and "client" not in skip:
        query = query.filter(AiLibraryUpload.client_id == f.client_id)
    if f.status and "status" not in skip:
        query = query.filter(AiLibraryUpload.status == f.status)
    if f.kind and "kind" not in skip:
        query = query.filter(file_kind_expr() == f.kind)
    if f.min_mb is not None and "size" not in skip:
        query = query.filter(AiLibraryUpload.size_bytes >= f.min_mb * 1024 * 1024)
    if f.max_mb is not None and "size" not in skip:
        query = query.filter(AiLibraryUpload.size_bytes <= f.max_mb * 1024 * 1024)
    if f.q and "q" not in skip:
        query = query.filter(AiLibraryUpload.file_name.ilike(f"%{f.q}%"))
    return query


def _history_query(db: Session, current_user: User, *, start, end, client_id, user_id, status, q):
    """Kept for callers that pass the original keyword set."""
    f = HistoryFilters.__new__(HistoryFilters)
    f.start, f.end, f.client_id, f.user_id = start, end, client_id, user_id
    f.status, f.q, f.kind, f.min_mb, f.max_mb = status, (q or "").strip() or None, None, None, None
    return _apply_history_filters(_visible_uploads(db, current_user), f, current_user)


def _order(query, sort: str):
    if sort == "oldest":
        return query.order_by(AiLibraryUpload.created_at.asc(), AiLibraryUpload.id.asc())
    if sort == "largest":
        return query.order_by(AiLibraryUpload.size_bytes.desc(), AiLibraryUpload.id.desc())
    if sort == "smallest":
        return query.order_by(AiLibraryUpload.size_bytes.asc(), AiLibraryUpload.id.asc())
    if sort == "name":
        return query.order_by(func.lower(AiLibraryUpload.file_name).asc(), AiLibraryUpload.id.asc())
    return query.order_by(AiLibraryUpload.created_at.desc(), AiLibraryUpload.id.desc())


def _summary(query) -> dict:
    count, total, clients, users = query.with_entities(
        func.count(AiLibraryUpload.id),
        func.coalesce(func.sum(AiLibraryUpload.size_bytes), 0),
        func.count(func.distinct(AiLibraryUpload.client_id)),
        func.count(func.distinct(AiLibraryUpload.user_id)),
    ).one()
    return {"count": int(count or 0), "totalBytes": int(total or 0), "clients": int(clients or 0), "uploaders": int(users or 0)}


@router.get("/uploads")
def list_ai_library_uploads(
    filters: HistoryFilters = Depends(),
    sort: str = Query("newest"),
    page: int = Query(1, ge=1),
    pageSize: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    if sort not in SORTS:
        raise HTTPException(status_code=400, detail=f"Unknown sort. Expected one of {sorted(SORTS)}")
    query = _apply_history_filters(_visible_uploads(db, current_user), filters, current_user)
    summary = _summary(query)
    rows = _order(query, sort).offset((page - 1) * pageSize).limit(pageSize).all()
    kinds = dict(
        db.query(AiLibraryUpload.id, file_kind_expr()).filter(AiLibraryUpload.id.in_([r.id for r in rows])).all()
    ) if rows else {}
    items = []
    for row in rows:
        item = row.to_dict()
        item["fileKind"] = kinds.get(row.id, "other")
        item["previewKind"] = preview_kind(row)
        items.append(item)
    return {"success": True, "total": summary["count"], "summary": summary, "page": page, "pageSize": pageSize,
            "items": items}


@router.get("/uploads/options")
def ai_library_upload_options(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """Values (with upload counts) for every history filter, from the
    caller's visible history. Users are only listed for admins."""
    base = _visible_uploads(db, current_user)
    clients = (
        base.with_entities(AiLibraryUpload.client_id, func.max(AiLibraryUpload.client_name), func.count(AiLibraryUpload.id))
        .filter(AiLibraryUpload.client_id.isnot(None))
        .group_by(AiLibraryUpload.client_id)
        .all()
    )
    users = []
    if _is_admin(current_user):
        users = (
            base.with_entities(AiLibraryUpload.user_id, func.max(AiLibraryUpload.user_name), func.count(AiLibraryUpload.id))
            .filter(AiLibraryUpload.user_id.isnot(None))
            .group_by(AiLibraryUpload.user_id)
            .all()
        )
    kind = file_kind_expr()
    kinds = dict(base.with_entities(kind, func.count(AiLibraryUpload.id)).group_by(kind).all())
    statuses = dict(base.with_entities(AiLibraryUpload.status, func.count(AiLibraryUpload.id)).group_by(AiLibraryUpload.status).all())
    first, last, largest = base.with_entities(
        func.min(AiLibraryUpload.upload_date), func.max(AiLibraryUpload.upload_date), func.max(AiLibraryUpload.size_bytes)
    ).one()
    return {
        "success": True,
        "clients": sorted(({"id": cid, "name": name, "count": int(n)} for cid, name, n in clients),
                          key=lambda c: (c["name"] or "").lower()),
        "users": sorted(({"id": uid, "name": name, "count": int(n)} for uid, name, n in users),
                        key=lambda u: (u["name"] or "").lower()),
        "kinds": [{"value": k, "label": FILE_KIND_LABELS[k], "count": int(kinds[k])} for k in FILE_KINDS if kinds.get(k)],
        "statuses": [{"value": k, "label": STATUS_LABELS[k], "count": int(statuses[k])} for k in STATUS_LABELS if statuses.get(k)],
        "dateRange": {"from": first.isoformat() if first else None, "to": last.isoformat() if last else None},
        "largestMb": round(float(largest or 0) / (1024 * 1024), 1),
        "summary": _summary(base),
    }


@router.get("/uploads/export")
def export_ai_library_uploads(
    filters: HistoryFilters = Depends(),
    sort: str = Query("newest"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """Excel workbook of the (filtered) upload history: Summary with
    breakdowns, then every upload with a clickable Drive link."""
    import io
    from collections import defaultdict
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter
    from routers.rmw_data_export_router import BRAND_FILL, HEADER_FONT, IST, TITLE_FONT, _export_slot, _write_table
    from utils.xlsx_stream import cell as _cell, copy_sheet_into, discard, stream_workbook

    if sort not in SORTS:
        sort = "newest"
    query = _apply_history_filters(_visible_uploads(db, current_user), filters, current_user)
    rows = _order(query, sort).limit(50_000).all()
    # Round 11 (PERF-R11-B3-04): the file kinds only for the rows exported (this was an
    # unbounded second query over everything the filters matched).
    ids = [r.id for r in rows]
    kinds = {}
    for start in range(0, len(ids), 1000):
        kinds.update(dict(
            db.query(AiLibraryUpload.id, file_kind_expr()).filter(AiLibraryUpload.id.in_(ids[start:start + 1000])).all()
        ))
    # Everything below that still needs the database, done before release:
    # describe() runs lookups and _is_admin() may lazy-load the user's roles.
    generated_by = f"{current_user.name} ({current_user.email})"
    visibility = "Everyone's uploads" if _is_admin(current_user) else "Your uploads"
    filters_text = "; ".join(filters.describe(db)) or "None (everything)"
    # Never hold a pooled connection while building up to 50,000 rows of Excel
    # and streaming it to the browser. Rows stay readable after close() - only
    # plain columns are used below (detached instances keep loaded values).
    db.close()

    def mb(value):
        return round(float(value or 0) / (1024 * 1024), 2)

    def ist(value):
        return (value + IST_OFFSET) if value else None

    # Round 11 (PERF-R11-B3-04): like the RMW data and task exports, the small Summary is
    # built in a scratch workbook and copied into a WRITE-ONLY workbook; the up-to-50,000
    # upload rows stream to a temp file instead of living as openpyxl cells in memory, and
    # only RMW_EXPORT_MAX_CONCURRENT exports build at once per worker.
    scratch = Workbook()
    summary = scratch.active
    summary.title = "Summary"
    summary["A1"] = "AI Library — upload history"
    summary["A1"].font = TITLE_FONT
    meta = [
        ("Generated", datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")),
        ("Generated by", generated_by),
        ("Visibility", visibility),
        ("Filters", filters_text),
    ]
    for offset, (label, value) in enumerate(meta, start=3):
        summary.cell(row=offset, column=1, value=label).font = Font(bold=True)
        summary.cell(row=offset, column=2, value=value).alignment = Alignment(wrap_text=True, vertical="top")

    total_bytes = sum(int(r.size_bytes or 0) for r in rows)
    row_no = _write_table(summary, 4 + len(meta), "Totals", ["Measure", "Value"], [
        ["Uploads", len(rows)],
        ["Total size (MB)", mb(total_bytes)],
        ["Uploaded", sum(1 for r in rows if r.status == "complete")],
        ["Incomplete", sum(1 for r in rows if r.status == "pending")],
        ["Failed", sum(1 for r in rows if r.status == "failed")],
        ["Clients", len({r.client_id for r in rows if r.client_id})],
        ["Uploaders", len({r.user_id for r in rows if r.user_id})],
    ])

    def breakdown(title, key_fn, sort_by_key=False):
        nonlocal row_no
        buckets = defaultdict(lambda: [0, 0])
        for r in rows:
            b = buckets[key_fn(r)]
            b[0] += 1
            b[1] += int(r.size_bytes or 0)
        items = sorted(buckets.items(), key=(lambda kv: kv[0]) if sort_by_key else (lambda kv: (-kv[1][0], kv[0])))
        total = len(rows) or 1
        row_no = _write_table(summary, row_no, title, [title.split("By ")[-1].capitalize(), "Uploads", "Share", "Size (MB)"],
                              [[k, n, f"{n / total:.0%}", mb(size)] for k, (n, size) in items[:40]])

    breakdown("By client", lambda r: r.client_name or "No client")
    breakdown("By uploader", lambda r: r.user_name or "Unknown")
    breakdown("By month", lambda r: r.upload_date.strftime("%Y-%m (%b)") if r.upload_date else "Unknown", sort_by_key=True)
    breakdown("By file type", lambda r: FILE_KIND_LABELS.get(kinds.get(r.id, "other"), "Other"))
    breakdown("By status", lambda r: STATUS_LABELS.get(r.status, r.status))
    for letter, width in zip("ABCD", (30, 60, 12, 14)):
        summary.column_dimensions[letter].width = width

    headers = ["Uploaded (IST)", "Upload day", "File", "File type", "Size (MB)", "Client", "Uploaded by",
               "Status", "Folder", "Drive link", "Error", "Record ID"]
    widths = [19, 12, 48, 11, 11, 20, 20, 12, 44, 16, 30, 10]
    header_alignment = Alignment(vertical="center", wrap_text=True)
    with _export_slot():
        wb = stream_workbook()
        try:
            copy_sheet_into(summary, wb.create_sheet("Summary"))
            ws = wb.create_sheet("Uploads")
            for index, width in enumerate(widths, start=1):
                ws.column_dimensions[get_column_letter(index)].width = width
            ws.freeze_panes = "C2"
            if rows:
                ws.auto_filter.ref = f"A1:L{len(rows) + 1}"
            ws.row_dimensions[1].height = 22
            ws.append([_cell(ws, h, font=HEADER_FONT, fill=BRAND_FILL, alignment=header_alignment) for h in headers])
            for r in rows:
                link = r.drive_web_link or None
                ws.append([
                    _cell(ws, ist(r.completed_at or r.created_at), number_format="dd mmm yyyy, hh:mm"),
                    _cell(ws, r.upload_date, number_format="dd mmm yyyy"),
                    _cell(ws, r.file_name),
                    _cell(ws, FILE_KIND_LABELS.get(kinds.get(r.id, "other"), "Other")),
                    _cell(ws, mb(r.size_bytes), number_format="#,##0.00"),
                    _cell(ws, r.client_name),
                    _cell(ws, r.user_name),
                    _cell(ws, STATUS_LABELS.get(r.status, r.status)),
                    _cell(ws, r.folder_path),
                    _cell(ws, "Open in Drive" if link else None, hyperlink=link, style="Hyperlink" if link else None),
                    _cell(ws, r.error),
                    _cell(ws, r.id),
                ])
            buffer = io.BytesIO()
            from utils.xlsx_safe import neutralize_formulas  # SEC-031: every cell above is guarded per cell too
            neutralize_formulas(wb)
            wb.save(buffer)
        except BaseException:
            discard(wb)  # no half-written temp files left behind
            raise
    buffer = io.BytesIO(excel_safe(buffer.getvalue()))
    stamp = datetime.now(IST).strftime("%Y-%m-%d")
    filename = f"ai-library_uploads_{stamp}.xlsx"
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": content_disposition(filename), "Cache-Control": "no-store"},
    )


# ── Preview (view an upload inside the dashboard) ───────────────────────────
#
# Uploads go browser -> Drive directly; a preview is the reverse: this server
# reads the file from Drive with the connected account and streams it to the
# viewer, passing HTTP Range through so a video starts at once and can seek.
# <img>/<video>/<audio> tags can't send the dashboard's session header, so the
# viewer first asks for a short-lived signed link to one file (checked like
# the history list: your own uploads, or anyone's for an admin) and loads
# that. Only types a browser can show are previewable; everything else keeps
# "Open in Drive". Nothing about uploading changes.

PREVIEW_SALT = "ai-library-preview"
PREVIEW_LINK_MAX_AGE_SECONDS = 60 * 60
_PREVIEW_IMAGE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
                  ".webp": "image/webp", ".bmp": "image/bmp", ".avif": "image/avif", ".ico": "image/x-icon"}
_PREVIEW_VIDEO = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/mp4",
                  ".ogv": "video/ogg"}
_PREVIEW_AUDIO = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
                  ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac"}
_PREVIEW_TEXT = (".txt", ".csv", ".md", ".json", ".log", ".srt", ".vtt")
TEXT_PREVIEW_MAX_BYTES = 512 * 1024
_RANGE_RE = re.compile(r"^bytes=\d*-\d*$")


def _ext(name: str) -> str:
    name = (name or "").lower()
    return name[name.rfind("."):] if "." in name else ""


def preview_kind(record: AiLibraryUpload) -> Optional[str]:
    """image | video | audio | pdf | text when a browser can show this file,
    else None. Decided from the extension first: MIME types from browsers
    are often generic, and e.g. .mkv/.avi/.heic claim a video/image type a
    browser still can't play."""
    if record.status != "complete" or not record.drive_file_id:
        return None
    ext = _ext(record.file_name)
    mime = (record.mime_type or "").lower()
    if ext == ".pdf" or mime == "application/pdf":
        return "pdf"
    if ext in _PREVIEW_IMAGE:
        return "image"
    if ext in _PREVIEW_VIDEO:
        return "video"
    if ext in _PREVIEW_AUDIO:
        return "audio"
    if ext in _PREVIEW_TEXT or (mime.startswith("text/") and ext not in (".html", ".htm", ".svg", ".xml")):
        return "text"
    return None


def _preview_content_type(record: AiLibraryUpload, kind: str) -> str:
    """Never echo the stored type for text (a .txt saved as text/html must not
    render as a page); media get a type the browser can play."""
    if kind == "pdf":
        return "application/pdf"
    if kind == "text":
        return "text/plain; charset=utf-8"
    table = {"image": _PREVIEW_IMAGE, "video": _PREVIEW_VIDEO, "audio": _PREVIEW_AUDIO}[kind]
    mime = (record.mime_type or "").lower()
    if mime.startswith(f"{kind}/") and "svg" not in mime and "html" not in mime:
        return mime
    return table.get(_ext(record.file_name), "application/octet-stream")


def _preview_serializer() -> URLSafeTimedSerializer:
    secret = (os.getenv("SECRET_KEY") or "").strip() or "rmw-dev-ai-library-state"
    return URLSafeTimedSerializer(secret_key=secret, salt=PREVIEW_SALT)


@router.get("/uploads/{upload_id}/preview-link")
def ai_library_preview_link(
    upload_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """A signed link (valid an hour) for viewing one upload in the dashboard."""
    record = _viewable_upload(db, upload_id, current_user)  # own/admin, or shared with you
    if not record:
        raise HTTPException(status_code=404, detail="Upload not found")
    kind = preview_kind(record)
    if not kind:
        raise HTTPException(status_code=415, detail="This file type can't be previewed here. Download it instead.")
    _log_activity(db, "preview", current_user, upload=record, dedupe_minutes=10)
    db.commit()
    token = _preview_serializer().dumps({"u": record.id, "by": current_user.id})
    return {"success": True, "url": f"/api/ai-library/preview/{token}", "kind": kind,
            "expiresInSeconds": PREVIEW_LINK_MAX_AGE_SECONDS,
            "textLimitBytes": TEXT_PREVIEW_MAX_BYTES if kind == "text" else None}


@router.get("/uploads/{upload_id}/download-link")
def ai_library_download_link(
    upload_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """A signed link (valid an hour) that downloads the file through the
    dashboard - works without access to the Drive folder. Recorded."""
    record = _viewable_upload(db, upload_id, current_user)
    if not record or record.status != "complete" or not record.drive_file_id:
        raise HTTPException(status_code=404, detail="Upload not found")
    _log_activity(db, "download", current_user, upload=record)
    db.commit()
    token = _preview_serializer().dumps({"u": record.id, "by": current_user.id, "d": 1})
    return {"success": True, "url": f"/api/ai-library/preview/{token}", "fileName": record.file_name}


def _attachment_header(name: str) -> str:
    from urllib.parse import quote

    ascii_name = re.sub(r"[^A-Za-z0-9._ ()-]", "_", name or "").strip() or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name or 'download')}"


@router.get("/preview/{token}")
def ai_library_preview_stream(token: str, request: Request, db: Session = Depends(get_operational_db)):
    """The file's bytes from Drive: inline for the viewer, or as a download
    when the link came from download-link."""
    try:
        data = _preview_serializer().loads(token, max_age=PREVIEW_LINK_MAX_AGE_SECONDS)
    except SignatureExpired:
        raise HTTPException(status_code=410, detail="This link expired. Open the file again.")
    except BadSignature:
        raise HTTPException(status_code=404, detail="Preview not found")
    download = bool(data.get("d"))
    # Round 9 (SEC-B3-03): the link is a bearer URL for an hour - re-check, at every
    # use, that the person it was issued to is still active, still has AI Library
    # access and can still see the file (un-share / revoke / deactivate take effect now).
    from services.feature_access_service import has_feature_access

    viewer = db.query(User).filter(User.id == int(data.get("by") or 0)).first()
    if (
        viewer is None or not viewer.is_active or getattr(viewer, "is_deleted", False)
        or not has_feature_access(viewer, "ai_library")
        or _viewable_upload(db, int(data.get("u") or 0), viewer) is None
    ):
        raise HTTPException(status_code=404, detail="Preview not found")
    record = db.query(AiLibraryUpload).filter(AiLibraryUpload.id == int(data.get("u") or 0)).first()
    if not record or record.status != "complete" or not record.drive_file_id:
        raise HTTPException(status_code=404, detail="Preview not found")
    kind = None if download else preview_kind(record)
    if not download and not kind:
        raise HTTPException(status_code=404, detail="Preview not found")
    content_type = "application/octet-stream" if download else _preview_content_type(record, kind)
    file_id, file_name = record.drive_file_id, record.file_name

    range_header = (request.headers.get("range") or "").strip()
    if not _RANGE_RE.match(range_header):
        range_header = None
    if kind == "text" and not range_header:
        range_header = f"bytes=0-{TEXT_PREVIEW_MAX_BYTES - 1}"  # never stream a huge log into the page
    try:
        access_token, _ = drive.connected_access_token(db)
    except (drive.DriveNotConfigured, drive.DriveNotConnected, drive.DriveError, httpx.HTTPError) as exc:
        raise _drive_http_error(exc)
    db.close()  # don't hold a database connection for the length of a video
    try:
        status, headers, chunks = drive.open_media(access_token, file_id, range_header)
    except (drive.DriveError, httpx.HTTPError) as exc:
        raise _drive_http_error(exc)

    response_headers = {
        **headers,
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=3600",
        "Content-Disposition": _attachment_header(file_name) if download else "inline",
        "X-Content-Type-Options": "nosniff",
    }
    if kind != "pdf":
        # Nothing inside a previewed file may run script or load other content.
        # (Not on PDFs: Chrome's built-in viewer won't render under it, and it
        # runs no page script anyway.)
        response_headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'")
    return StreamingResponse(chunks, status_code=status, media_type=content_type, headers=response_headers)


# ── File manager, sharing (files and folders), activity record ──────────────
#
# The file manager shows uploaded files (complete ones) as folders built from
# each upload's folder_path - the same folders they sit in on Drive. "Mine"
# is what the history list shows (your own uploads; everyone's for an admin);
# "Shared with me" is exactly what someone shared with you: single files
# (AiLibraryShare) and folders (AiLibraryFolderShare - everything in and below
# the folder, including files added later). A normal user can share only
# their own files, and a folder share of theirs covers only their own files
# in it; an admin's covers everyone's. Recipients never see anything else of
# the sharer's. Every share, un-share, download and preview is recorded in
# AiLibraryActivity for admins. The history list, its filters and the Excel
# export are unchanged.

FILE_LIST_LIMIT = 5000
ACTIVITY_ACTIONS = ("share_file", "unshare_file", "share_folder", "unshare_folder", "download", "preview")

_sharing_tables_ready = False
_sharing_tables_lock = threading.Lock()


def _ensure_shares_table(db: Session) -> None:
    """Create the sharing/activity tables on first use (production runs with
    startup schema sync off) - same pattern as direct_signin_router."""
    global _sharing_tables_ready
    if _sharing_tables_ready:
        return
    from utils.lazy_tables import create_tables

    with _sharing_tables_lock:
        if not _sharing_tables_ready:
            create_tables(db.get_bind(), [AiLibraryShare.__table__, AiLibraryFolderShare.__table__,
                                          AiLibraryActivity.__table__])
            _sharing_tables_ready = True


def _display_name(user: Optional[User]) -> Optional[str]:
    if not user:
        return None
    return (user.name or "").strip() or user.email or f"User {user.id}"


def _log_activity(db: Session, action: str, actor: User, *, upload: Optional[AiLibraryUpload] = None,
                  folder_path: Optional[str] = None, target: Optional[User] = None,
                  dedupe_minutes: int = 0) -> None:
    """Add one record (caller commits). dedupe_minutes skips a repeat of the
    same action by the same person on the same file (e.g. paging through
    previews)."""
    _ensure_shares_table(db)
    if dedupe_minutes and upload is not None:
        recent = (
            db.query(AiLibraryActivity.id)
            .filter(AiLibraryActivity.action == action, AiLibraryActivity.actor_user_id == actor.id,
                    AiLibraryActivity.upload_id == upload.id,
                    AiLibraryActivity.created_at >= datetime.utcnow() - timedelta(minutes=dedupe_minutes))
            .first()
        )
        if recent:
            return
    db.add(AiLibraryActivity(
        action=action,
        actor_user_id=actor.id,
        actor_name=_display_name(actor),
        upload_id=upload.id if upload is not None else None,
        file_name=upload.file_name if upload is not None else None,
        folder_path=folder_path or (upload.folder_path if upload is not None else None),
        owner_name=upload.user_name if upload is not None else None,
        target_user_id=target.id if target is not None else None,
        target_name=_display_name(target),
    ))


def _like_escape(text_value: str) -> str:
    return text_value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _in_folder(path: str):
    """Files directly in `path` or anywhere below it."""
    return or_(AiLibraryUpload.folder_path == path,
               AiLibraryUpload.folder_path.like(_like_escape(path) + " / %", escape="\\"))


def _folder_share_condition(share: AiLibraryFolderShare):
    conditions = [_in_folder(share.folder_path), AiLibraryUpload.status == "complete"]
    if share.owner_scope_user_id:
        conditions.append(AiLibraryUpload.user_id == share.owner_scope_user_id)
    return and_(*conditions)


def _viewable_upload(db: Session, upload_id: int, user: User) -> Optional[AiLibraryUpload]:
    """An upload this user may look at: their own (any, for an admin), or one
    shared with them - as a file or inside a shared folder."""
    record = _visible_uploads(db, user).filter(AiLibraryUpload.id == upload_id).first()
    if record:
        return record
    _ensure_shares_table(db)
    record = (
        db.query(AiLibraryUpload)
        .join(AiLibraryShare, AiLibraryShare.upload_id == AiLibraryUpload.id)
        .filter(AiLibraryUpload.id == upload_id, AiLibraryShare.shared_with_user_id == user.id)
        .first()
    )
    if record:
        return record
    folder_shares = db.query(AiLibraryFolderShare).filter(AiLibraryFolderShare.shared_with_user_id == user.id).all()
    if not folder_shares:
        return None
    return (
        db.query(AiLibraryUpload)
        .filter(AiLibraryUpload.id == upload_id, or_(*[_folder_share_condition(s) for s in folder_shares]))
        .first()
    )


def _shared_with_me(db: Session, user: User) -> dict[int, tuple]:
    """upload id -> (upload, how it reached you) for everything shared with
    this user. A file shared directly wins over the same file via a folder."""
    _ensure_shares_table(db)
    out: dict[int, tuple] = {}
    pairs = (
        db.query(AiLibraryUpload, AiLibraryShare)
        .join(AiLibraryShare, AiLibraryShare.upload_id == AiLibraryUpload.id)
        .filter(AiLibraryShare.shared_with_user_id == user.id, AiLibraryUpload.status == "complete")
        .order_by(AiLibraryShare.created_at.desc())
        .limit(FILE_LIST_LIMIT + 1)
        .all()
    )
    for upload, share in pairs:
        out[upload.id] = (upload, {"type": "file", "by": share.shared_by_user_id, "at": share.created_at})
    folder_shares = (
        db.query(AiLibraryFolderShare)
        .filter(AiLibraryFolderShare.shared_with_user_id == user.id)
        .order_by(AiLibraryFolderShare.created_at.desc())
        .all()
    )
    for share in folder_shares:
        uploads = (
            db.query(AiLibraryUpload).filter(_folder_share_condition(share))
            .order_by(AiLibraryUpload.created_at.desc()).limit(FILE_LIST_LIMIT + 1).all()
        )
        for upload in uploads:
            out.setdefault(upload.id, (upload, {"type": "folder", "by": share.shared_by_user_id,
                                                "at": share.created_at, "folder": share.folder_path}))
    return out


def _share_targets(db: Session) -> list[User]:
    """Active people who can open AI Library at all (so a share is usable)."""
    from services.feature_access_service import has_feature_access

    users = (
        db.query(User).options(defer(User.avatar))
        .filter(User.is_active == True, User.is_deleted == False)  # noqa: E712
        .order_by(func.lower(User.name).asc())
        .all()
    )
    return [u for u in users if has_feature_access(u, "ai_library")]


def _file_items(db: Session, rows: list[AiLibraryUpload]) -> dict[int, dict]:
    if not rows:
        return {}
    ids = [r.id for r in rows]
    kinds = dict(db.query(AiLibraryUpload.id, file_kind_expr()).filter(AiLibraryUpload.id.in_(ids)).all())
    out = {}
    for row in rows:
        item = row.to_dict()
        item["fileKind"] = kinds.get(row.id, "other")
        item["previewKind"] = preview_kind(row)
        out[row.id] = item
    return out


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() + "Z" if value else None


def _folder_scope(user: User) -> Optional[int]:
    """Whose files a folder share by this user covers: None = everyone's (admin)."""
    return None if _is_admin(user) else user.id


@router.get("/files")
def ai_library_files(
    scope: str = Query("mine", pattern="^(mine|shared)$"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """Files for the file manager: scope=mine (your uploads; all, for an
    admin) or scope=shared (files and folders others shared with you)."""
    _ensure_shares_table(db)
    is_admin = _is_admin(current_user)
    if scope == "mine":
        rows = (
            _visible_uploads(db, current_user)
            .filter(AiLibraryUpload.status == "complete")
            .order_by(AiLibraryUpload.created_at.desc(), AiLibraryUpload.id.desc())
            .limit(FILE_LIST_LIMIT + 1)
            .all()
        )
        truncated = len(rows) > FILE_LIST_LIMIT
        rows = rows[:FILE_LIST_LIMIT]
        items = _file_items(db, rows)
        counts = dict(
            db.query(AiLibraryShare.upload_id, func.count(AiLibraryShare.id))
            .filter(AiLibraryShare.upload_id.in_(list(items)))
            .group_by(AiLibraryShare.upload_id)
            .all()
        ) if items else {}
        result = []
        for row in rows:
            item = items[row.id]
            item["shareCount"] = int(counts.get(row.id, 0))
            item["canShare"] = is_admin or row.user_id == current_user.id
            result.append(item)
        # Folders this person has shared, for the "Shared" marks - counted in the
        # same scope the share dialog edits (an admin's everyone's-files shares;
        # a user's own-files shares), so a mark and its dialog always agree.
        # Who else shared what is in the admin's Activity record.
        folder_query = _folder_share_scope_filter(
            db.query(AiLibraryFolderShare.folder_path, func.count(AiLibraryFolderShare.id)), _folder_scope(current_user))
        folder_shares = [{"path": path, "count": int(count)}
                         for path, count in folder_query.group_by(AiLibraryFolderShare.folder_path).all()]
        return {"success": True, "scope": scope, "items": result, "truncated": truncated,
                "folderShares": folder_shares, "canShareFolders": True}

    shared = _shared_with_me(db, current_user)
    entries = sorted(shared.values(), key=lambda pair: pair[1]["at"] or datetime.min, reverse=True)
    truncated = len(entries) > FILE_LIST_LIMIT
    entries = entries[:FILE_LIST_LIMIT]
    items = _file_items(db, [upload for upload, _ in entries])
    sharer_ids = {how["by"] for _, how in entries if how["by"]}
    sharers = {u.id: _display_name(u) for u in db.query(User).filter(User.id.in_(sharer_ids)).all()} if sharer_ids else {}
    result = []
    for upload, how in entries:
        item = dict(items[upload.id])
        item["sharedBy"] = {"id": how["by"], "name": sharers.get(how["by"]) or "A former user"}
        item["sharedAt"] = _iso(how["at"])
        item["sharedVia"] = ({"type": "folder", "folder": how["folder"].split(" / ")[-1]}
                             if how["type"] == "folder" else {"type": "file"})
        item["canShare"] = False
        if upload.user_id != current_user.id:
            item["driveLink"] = None  # recipients view and download here, not on Drive
        result.append(item)
    return {"success": True, "scope": scope, "items": result, "truncated": truncated}


@router.get("/share-targets")
def ai_library_share_targets(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """People a file or folder can be shared with (they have AI Library access)."""
    users = [u for u in _share_targets(db) if u.id != current_user.id]
    return {"success": True, "users": [
        {"id": u.id, "name": _display_name(u), "email": u.email, "department": u.department} for u in users
    ]}


class ShareUpdateIn(BaseModel):
    userIds: list[int] = Field(default_factory=list, max_length=500)


class FolderShareIn(BaseModel):
    path: str = Field(..., min_length=1, max_length=1000)
    userIds: list[int] = Field(default_factory=list, max_length=500)


def _shareable_upload(db: Session, upload_id: int, user: User) -> AiLibraryUpload:
    _ensure_shares_table(db)
    record = _visible_uploads(db, user).filter(AiLibraryUpload.id == upload_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Upload not found")
    if not (_is_admin(user) or record.user_id == user.id):
        raise HTTPException(status_code=403, detail="Only the person who uploaded this file (or an admin) can share it.")
    if record.status != "complete":
        raise HTTPException(status_code=400, detail="Only uploaded files can be shared.")
    return record


def _resolve_targets(db: Session, user_ids: set[int], exclude: set[int], keep: set[int] = frozenset()) -> dict[int, User]:
    """The people to share with. Someone newly added must be able to open AI
    Library; someone already on the list (`keep`) who has since lost access
    may stay - otherwise their now-invisible entry blocked every later save."""
    wanted = {int(uid) for uid in user_ids} - exclude
    allowed = {u.id: u for u in _share_targets(db)}
    kept = (wanted - set(allowed)) & set(keep)
    if wanted - set(allowed) - kept:
        raise HTTPException(status_code=400,
                            detail="Some of these people can't open AI Library. Ask an admin to grant it first.")
    result = {uid: allowed[uid] for uid in wanted if uid in allowed}
    if kept:
        result.update({u.id: u for u in db.query(User).options(defer(User.avatar)).filter(User.id.in_(kept)).all()})
    return result


def _people(db: Session, rows) -> list[dict]:
    """Who something is shared with; hasAccess is False for anyone who can no
    longer open AI Library (shown so the sharer can tidy them away)."""
    allowed = {u.id for u in _share_targets(db)} if rows else set()
    return [{"userId": user.id, "name": _display_name(user), "email": user.email, "sharedAt": _iso(created),
             "hasAccess": user.id in allowed}
            for created, user in rows]


def _file_share_list(db: Session, upload_id: int) -> list[dict]:
    rows = (
        db.query(AiLibraryShare.created_at, User)
        .join(User, User.id == AiLibraryShare.shared_with_user_id)
        .filter(AiLibraryShare.upload_id == upload_id)
        .order_by(func.lower(User.name).asc())
        .all()
    )
    return _people(db, rows)


@router.get("/uploads/{upload_id}/shares")
def ai_library_upload_shares(
    upload_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    record = _shareable_upload(db, upload_id, current_user)
    return {"success": True, "uploadId": record.id, "shares": _file_share_list(db, record.id)}


@router.put("/uploads/{upload_id}/shares")
def ai_library_set_upload_shares(
    upload_id: int,
    body: ShareUpdateIn,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """Set exactly who this one file is shared with (adds and removes)."""
    record = _shareable_upload(db, upload_id, current_user)
    existing = {s.shared_with_user_id: s for s in
                db.query(AiLibraryShare).filter(AiLibraryShare.upload_id == record.id).all()}
    targets = _resolve_targets(db, set(body.userIds), {record.user_id} if record.user_id else set(),
                               keep=set(existing))
    removed_ids = [uid for uid in existing if uid not in targets]
    removed_users = {u.id: u for u in db.query(User).options(defer(User.avatar)).filter(User.id.in_(removed_ids)).all()} if removed_ids else {}
    for uid in removed_ids:
        db.delete(existing[uid])
        _log_activity(db, "unshare_file", current_user, upload=record,
                      target=removed_users.get(uid))
    for uid, target in targets.items():
        if uid not in existing:
            db.add(AiLibraryShare(upload_id=record.id, shared_with_user_id=uid, shared_by_user_id=current_user.id))
            _log_activity(db, "share_file", current_user, upload=record, target=target)
    db.commit()
    return {"success": True, "uploadId": record.id, "shares": _file_share_list(db, record.id)}


def _shareable_folder(db: Session, path: str, user: User) -> str:
    """The folder must hold at least one of the files this person may share."""
    _ensure_shares_table(db)
    path = " / ".join(part.strip() for part in path.split(" / ") if part.strip())
    if not path:
        raise HTTPException(status_code=400, detail="Choose a folder to share.")
    query = _visible_uploads(db, user).filter(AiLibraryUpload.status == "complete", _in_folder(path))
    if not _is_admin(user):
        query = query.filter(AiLibraryUpload.user_id == user.id)
    if not query.first():
        raise HTTPException(status_code=404, detail="Folder not found")
    return path


def _folder_share_scope_filter(query, scope: Optional[int]):
    if scope is None:
        return query.filter(AiLibraryFolderShare.owner_scope_user_id.is_(None))
    return query.filter(AiLibraryFolderShare.owner_scope_user_id == scope)


def _folder_share_rows(db: Session, path: str, scope: Optional[int]):
    return _folder_share_scope_filter(
        db.query(AiLibraryFolderShare).filter(AiLibraryFolderShare.folder_path == path), scope)


def _folder_share_list(db: Session, path: str, scope: Optional[int]) -> list[dict]:
    rows = (
        _folder_share_rows(db, path, scope)
        .join(User, User.id == AiLibraryFolderShare.shared_with_user_id)
        .with_entities(AiLibraryFolderShare.created_at, User)
        .order_by(func.lower(User.name).asc())
        .all()
    )
    return _people(db, rows)


@router.get("/folder-shares")
def ai_library_folder_shares(
    path: str = Query(..., min_length=1, max_length=1000),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    folder = _shareable_folder(db, path, current_user)
    scope = _folder_scope(current_user)
    count_query = _visible_uploads(db, current_user).filter(AiLibraryUpload.status == "complete", _in_folder(folder))
    if scope is not None:
        count_query = count_query.filter(AiLibraryUpload.user_id == scope)
    return {"success": True, "path": folder, "fileCount": count_query.count(),
            "everyonesFiles": scope is None, "shares": _folder_share_list(db, folder, scope)}


@router.put("/folder-shares")
def ai_library_set_folder_shares(
    body: FolderShareIn,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """Set exactly who this folder is shared with (adds and removes)."""
    folder = _shareable_folder(db, body.path, current_user)
    scope = _folder_scope(current_user)
    existing = {s.shared_with_user_id: s for s in _folder_share_rows(db, folder, scope).all()}
    targets = _resolve_targets(db, set(body.userIds), {current_user.id}, keep=set(existing))
    removed_ids = [uid for uid in existing if uid not in targets]
    removed_users = {u.id: u for u in db.query(User).options(defer(User.avatar)).filter(User.id.in_(removed_ids)).all()} if removed_ids else {}
    for uid in removed_ids:
        db.delete(existing[uid])
        _log_activity(db, "unshare_folder", current_user, folder_path=folder, target=removed_users.get(uid))
    for uid, target in targets.items():
        if uid not in existing:
            db.add(AiLibraryFolderShare(folder_path=folder, owner_scope_user_id=scope,
                                        shared_with_user_id=uid, shared_by_user_id=current_user.id))
            _log_activity(db, "share_folder", current_user, folder_path=folder, target=target)
    db.commit()
    return {"success": True, "path": folder, "shares": _folder_share_list(db, folder, scope)}


@router.get("/activity")
def ai_library_activity(
    action: Optional[str] = Query(None),
    userId: Optional[int] = Query(None),
    q: Optional[str] = Query(None, max_length=200),
    page: int = Query(1, ge=1),
    pageSize: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_ai_library_access),
):
    """Admin record: who shared what with whom, and who downloaded or viewed what."""
    if not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="Only admins can see the AI Library activity record.")
    _ensure_shares_table(db)
    if action and action not in ACTIVITY_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown action. Expected one of {list(ACTIVITY_ACTIONS)}")
    query = db.query(AiLibraryActivity)
    if action:
        query = query.filter(AiLibraryActivity.action == action)
    if userId:
        query = query.filter(or_(AiLibraryActivity.actor_user_id == userId, AiLibraryActivity.target_user_id == userId))
    text_q = (q or "").strip()
    if text_q:
        like = f"%{_like_escape(text_q)}%"
        query = query.filter(or_(
            AiLibraryActivity.file_name.ilike(like, escape="\\"), AiLibraryActivity.folder_path.ilike(like, escape="\\"),
            AiLibraryActivity.actor_name.ilike(like, escape="\\"), AiLibraryActivity.target_name.ilike(like, escape="\\"),
        ))
    total = query.count()
    rows = (query.order_by(AiLibraryActivity.created_at.desc(), AiLibraryActivity.id.desc())
            .offset((page - 1) * pageSize).limit(pageSize).all())
    people = {}
    for uid, name in db.query(AiLibraryActivity.actor_user_id, AiLibraryActivity.actor_name).distinct().all():
        if uid:
            people[uid] = name
    for uid, name in db.query(AiLibraryActivity.target_user_id, AiLibraryActivity.target_name).distinct().all():
        if uid:
            people.setdefault(uid, name)
    counts = dict(db.query(AiLibraryActivity.action, func.count(AiLibraryActivity.id))
                  .group_by(AiLibraryActivity.action).all())
    return {
        "success": True, "total": total, "page": page, "pageSize": pageSize,
        "counts": {a: int(counts.get(a, 0)) for a in ACTIVITY_ACTIONS},
        "people": sorted([{"id": uid, "name": name or f"User {uid}"} for uid, name in people.items()],
                         key=lambda p: (p["name"] or "").lower()),
        "items": [{
            "id": r.id,
            "action": r.action,
            "at": _iso(r.created_at),
            "actor": {"id": r.actor_user_id, "name": r.actor_name},
            "uploadId": r.upload_id,
            "fileName": r.file_name,
            "folderPath": r.folder_path,
            "ownerName": r.owner_name,
            "target": {"id": r.target_user_id, "name": r.target_name} if r.target_name or r.target_user_id else None,
        } for r in rows],
    }
