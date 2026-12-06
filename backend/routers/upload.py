# routers/upload.py
import io
import os
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
import logging
from uuid import uuid4
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote, urlparse

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, StreamingResponse
from utils.http_headers import content_disposition  # round 11 (SEC-R11-B1-01 / BUG-R11-B6-09)
from utils.content_types import ACTIVE_CONTENT_TYPES, safe_content_type  # round 11 (SEC-R11-B4-02)
from starlette.datastructures import UploadFile as StarletteUploadFile
from pydantic import BaseModel, Field

from models_new import User
from sqlalchemy.orm import Session
from database_config import get_operational_db
from routers.auth_router import get_current_user
from utils.url_safety import external_redirect

try:
    from PIL import Image, UnidentifiedImageError
except ImportError:  # pragma: no cover - dependency guard for environments not yet upgraded
    Image = None
    UnidentifiedImageError = OSError


logger = logging.getLogger("upload")
router = APIRouter(tags=["Upload"])


class UploadPrepareFile(BaseModel):
    name: str = Field(min_length=1, max_length=512)
    size: int = Field(ge=0)
    contentType: Optional[str] = Field(default=None, max_length=255)
    relativePath: Optional[str] = Field(default=None, max_length=2048)


class UploadPreparePayload(BaseModel):
    files: List[UploadPrepareFile] = Field(default_factory=list, min_items=1, max_items=100)


class MultipartCompletePart(BaseModel):
    partNumber: int = Field(ge=1)
    etag: str = Field(min_length=1, max_length=512)


class MultipartCompletePayload(BaseModel):
    key: str = Field(min_length=1, max_length=2048)
    uploadId: str = Field(min_length=1, max_length=2048)
    parts: List[MultipartCompletePart] = Field(default_factory=list, min_items=1, max_items=10000)


class MultipartAbortPayload(BaseModel):
    key: str = Field(min_length=1, max_length=2048)
    uploadId: str = Field(min_length=1, max_length=2048)


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.getenv(name, default)
    if value is None:
        return None
    value = value.strip()
    return value or default


def _int_env(name: str, default: int) -> int:
    try:
        return int((_env(name) or "").strip())
    except (TypeError, ValueError):
        return default


def _is_r2_configured() -> bool:
    endpoint = _env("R2_ENDPOINT")
    access_key = _env("R2_ACCESS_KEY")
    secret_key = _env("R2_SECRET_KEY")
    bucket = _env("R2_BUCKET")
    values = [endpoint, access_key, secret_key, bucket]
    return all(values)


def _r2_client_config():
    """Bounds how long a single R2 call can block.

    botocore's defaults are 60s connect + 60s read with legacy retries (5
    attempts), so one stalled put_object can occupy its caller for minutes.
    That matters beyond slow uploads: several capture endpoints used to hold a
    database session across this call, which turned a slow R2 into parked
    Postgres connections. The session holds are fixed at the call sites, but an
    unbounded storage call is worth capping regardless - a request thread is
    also a finite resource.

    read_timeout is per socket read, not for the whole transfer, so a large
    multipart upload is not penalised by a value this size.
    """
    return BotoConfig(
        connect_timeout=_int_env("R2_CONNECT_TIMEOUT_SECONDS", 10),
        read_timeout=_int_env("R2_READ_TIMEOUT_SECONDS", 60),
        retries={"max_attempts": _int_env("R2_MAX_ATTEMPTS", 3), "mode": "standard"},
    )


_R2_CLIENTS: dict = {}
_R2_CLIENT_LOCK = threading.Lock()


def _build_r2_client():
    """Round 9 (BUG-B4-11): one client per process (per R2 settings), built under a
    lock. A new boto3.client() per request from concurrent threadpool threads used
    boto3's default Session, which is not thread-safe (intermittent KeyError /
    credential errors -> 500). Built clients are thread-safe and reusable."""
    settings = (_env("R2_ENDPOINT"), _env("R2_ACCESS_KEY"), _env("R2_SECRET_KEY"), _env("R2_REGION", "auto"))
    client = _R2_CLIENTS.get(settings)
    if client is not None:
        return client
    with _R2_CLIENT_LOCK:
        client = _R2_CLIENTS.get(settings)
        if client is None:
            client = boto3.session.Session().client(
                "s3",
                endpoint_url=settings[0],
                aws_access_key_id=settings[1],
                aws_secret_access_key=settings[2],
                region_name=settings[3],
                config=_r2_client_config(),
            )
            _R2_CLIENTS.clear()  # settings changed: drop the old client
            _R2_CLIENTS[settings] = client
    return client


def _multipart_part_size_bytes() -> int:
    raw_value = _env("R2_MULTIPART_PART_SIZE_MB", "24") or "24"
    try:
        megabytes = max(5, int(raw_value))
    except ValueError:
        megabytes = 24
    return megabytes * 1024 * 1024


def _build_public_url(key: str) -> str:
    public_base = _env("R2_PUBLIC_BASE_URL")
    if public_base:
        return f"{public_base.rstrip('/')}/{key}"
    endpoint = _env("R2_ENDPOINT", "") or ""
    bucket = _env("R2_BUCKET", "") or ""
    return f"{endpoint.rstrip('/')}/{bucket}/{key}"


def _normalized_content_type(content_type: Optional[str]) -> str:
    value = (content_type or "").strip()
    return value or "application/octet-stream"


def _should_use_multipart(size: Optional[int]) -> bool:
    if size is None:
        return False
    return size >= _multipart_part_size_bytes()


def _multipart_part_count(size: int, part_size: int) -> int:
    if size <= 0:
        return 1
    return max(1, (size + part_size - 1) // part_size)


def _r2_hosts() -> set[str]:
    """Hostnames that actually point at our own R2 bucket - anything else is
    some other CDN's URL (Freepik, Suno, etc.) that happens to have a
    non-empty path, not a key inside our bucket."""
    hosts = set()
    for env_name in ("R2_PUBLIC_BASE_URL", "R2_ENDPOINT"):
        raw = _env(env_name)
        if not raw:
            continue
        netloc = urlparse(raw).netloc.lower()
        if netloc:
            hosts.add(netloc)
    return hosts


def _extract_r2_key(path: Optional[str], url: Optional[str]) -> Optional[str]:
    bucket = (_env("R2_BUCKET") or "").strip()
    if path:
        normalized = path.replace("\\", "/").lstrip("/")
        if normalized:
            return normalized

    if not url:
        return None
    parsed = urlparse(url)
    if parsed.netloc.lower() not in _r2_hosts():
        # A real, externally-hosted URL (the provider's own CDN) - not one of
        # our own R2 keys just because it has a path component. Let the
        # caller fall through to its plain-redirect branch instead of trying
        # (and failing) to fetch this path out of our bucket. Also correct
        # when R2 isn't configured at all (_r2_hosts() then empty): with no
        # bucket of our own, nothing can genuinely be one of our R2 keys.
        return None
    candidate = (parsed.path or "").lstrip("/")
    if not candidate:
        return None
    if bucket and candidate.startswith(f"{bucket}/"):
        candidate = candidate[len(bucket) + 1 :]
    return unquote(candidate) if candidate else None


def _require_file_access(r2_key: str, user, sig: Optional[str] = None) -> None:
    """Round 9 (SEC-B1-04): the per-record rule in utils/file_access. A short
    session of its own, closed before any R2 transfer, so a long download never
    holds a pooled DB connection. Refused -> 404 (existence not revealed)."""
    from database_config import OperationalSessionLocal
    from utils.file_access import can_open

    db = OperationalSessionLocal()
    try:
        allowed = can_open(db, user, r2_key, sig)
    finally:
        db.close()
    if not allowed:
        raise HTTPException(status_code=404, detail="File not found")


def _safe_filename(filename: Optional[str], fallback: str = "download") -> str:
    name = (filename or fallback).strip()
    if not name:
        name = fallback
    return os.path.basename(name)


def _normalize_relative_path(relative_path: Optional[str]) -> Optional[str]:
    raw = (relative_path or "").replace("\\", "/").strip().lstrip("/")
    if not raw:
        return None

    parts = [part for part in raw.split("/") if part and part not in {".", ".."}]
    if not parts:
        return None

    return "/".join(parts)


def _build_attachment_record(
    filename: Optional[str],
    timestamp_ms: int,
    *,
    content_type: Optional[str] = None,
    size: Optional[int] = None,
    relative_path: Optional[str] = None,
) -> tuple[str, dict]:
    original_name = _safe_filename(filename)
    file_extension = Path(original_name).suffix
    unique_filename = f"{Path(original_name).stem}_{timestamp_ms}_{uuid4().hex[:8]}{file_extension}"
    normalized_relative_path = _normalize_relative_path(relative_path)

    relative_dir = ""
    if normalized_relative_path:
        relative_parent = Path(normalized_relative_path).parent.as_posix()
        if relative_parent not in {"", "."}:
            relative_dir = f"{relative_parent.strip('/')}/"

    key = f"task-attachments/{timestamp_ms}/{relative_dir}{unique_filename}"
    # Every upload path (presign, multipart, POST /upload) builds its record
    # here, so HTML/SVG/XML/JS are stored as plain downloads everywhere
    # (SEC-006 / FIX2-04) - never served from the bucket as a live page.
    normalized_content_type = _safe_stored_content_type(_normalized_content_type(content_type))

    return key, {
        "filename": unique_filename,
        "originalName": original_name,
        "relativePath": normalized_relative_path,
        "path": key,
        "size": size,
        "mimetype": normalized_content_type,
        "url": _build_public_url(key),
        "storage": "r2",
    }


def _safe_zip_entry_name(filename: Optional[str], fallback: str = "download") -> str:
    normalized = _normalize_relative_path(filename)
    if normalized:
        return normalized
    return _safe_filename(filename, fallback=fallback)


def _thumbnail_cache_key(r2_key: str, width: int) -> str:
    source = r2_key.replace("\\", "/").lstrip("/")
    return f"thumbnails/w{width}/{source}.webp"


def _is_video_content(content_type: str, r2_key: str) -> bool:
    extension = Path(r2_key).suffix.lower()
    return content_type.startswith("video/") or extension in {".mp4", ".mov", ".mkv", ".webm", ".avi"}


def _is_image_content(content_type: str, r2_key: str) -> bool:
    extension = Path(r2_key).suffix.lower()
    return content_type.startswith("image/") or extension in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}


def _generate_image_thumbnail_bytes(source_bytes: bytes, width: int) -> bytes:
    if Image is None:
        raise HTTPException(status_code=503, detail="Thumbnail generation dependency is not installed")

    # Round 9 (BUG-B1-02): Pillow's DecompressionBombError is not an OSError, so a
    # huge image answered 500 on every view (never cached), and images just under
    # Pillow's own limit decoded to ~0.5-0.7 GB. Check the pixel count from the
    # header (Image.open is lazy) before decoding; 413 is cached like other failures.
    max_pixels = _int_env("THUMBNAIL_MAX_PIXELS", 40_000_000)
    try:
        with Image.open(io.BytesIO(source_bytes)) as image:
            # JPEG: decode at a reduced scale straight away (up to 1/8 per side), so
            # a 61 MP camera photo decodes as ~1 MP. The pixel check comes AFTER
            # draft (fix-check: checking first refused normal 45-61 MP camera JPEGs).
            image.draft("RGB", (width * 2, width * 2))
            if image.width * image.height > max_pixels:
                raise HTTPException(status_code=413, detail="Image is too large to preview")
            image.thumbnail((width, width), Image.Resampling.LANCZOS)
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGB")
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=78, method=6)
            return output.getvalue()
    except Image.DecompressionBombError as exc:
        raise HTTPException(status_code=413, detail="Image is too large to preview") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(status_code=415, detail="File is not a supported image") from exc


def _generate_video_thumbnail_bytes(source_bytes: bytes, width: int) -> bytes:
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=503, detail="Video thumbnail generation requires ffmpeg")

    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = Path(temp_dir) / "source-video"
        output_path = Path(temp_dir) / "thumbnail.webp"
        input_path.write_bytes(source_bytes)
        # -protocol_whitelist file: an uploaded "video" that is really an
        # HLS/concat playlist must not make ffmpeg fetch URLs (SEC-007).
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-protocol_whitelist",
            "file",
            "-ss",
            "00:00:02",
            "-i",
            str(input_path),
            "-frames:v",
            "1",
            "-vf",
            f"scale='min({width},iw)':-2",
            "-q:v",
            "70",
            "-y",
            str(output_path),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=25)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            fallback_command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file",
                "-i",
                str(input_path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({width},iw)':-2",
                "-q:v",
                "70",
                "-y",
                str(output_path),
            ]
            try:
                subprocess.run(fallback_command, check=True, capture_output=True, timeout=25)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                raise HTTPException(status_code=415, detail="Could not generate a video thumbnail") from exc

        if not output_path.exists() or output_path.stat().st_size <= 0:
            raise HTTPException(status_code=415, detail="Could not generate a video thumbnail")

        return output_path.read_bytes()


def _generate_presigned_put_url(client, key: str, content_type: Optional[str], content_length: Optional[int] = None) -> str:
    params = {
        "Bucket": _env("R2_BUCKET"),
        "Key": key,
        "ContentType": _normalized_content_type(content_type),
    }
    # Signing the declared size means the browser can't PUT more bytes than it
    # said it would (FIX2-04): the signature only matches that exact length.
    if content_length is not None:
        params["ContentLength"] = int(content_length)
    return client.generate_presigned_url(
        "put_object",
        Params=params,
        ExpiresIn=900,
    )


def _generate_presigned_upload_part_url(
    client, key: str, upload_id: str, part_number: int, content_length: Optional[int] = None
) -> str:
    params = {
        "Bucket": _env("R2_BUCKET"),
        "Key": key,
        "UploadId": upload_id,
        "PartNumber": part_number,
    }
    if content_length is not None:
        params["ContentLength"] = int(content_length)  # exact part size (FIX2-04)
    return client.generate_presigned_url(
        "upload_part",
        Params=params,
        ExpiresIn=900,
    )


def _multipart_part_length(total_size: int, part_size: int, part_number: int) -> int:
    """Byte length of part `part_number` when the browser slices `total_size`
    into `part_size` chunks (api.js uploadFileMultipartToR2 does exactly this)."""
    start = (part_number - 1) * part_size
    return max(0, min(part_size, total_size - start))


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


# Limits for the file endpoints (SEC-006 / SEC-007 / FIX2-04). Override with env vars.
# UPLOAD_MAX_BYTES: one file through POST /upload (goes through this server).
# DIRECT_UPLOAD_MAX_BYTES: one file through presign/multipart (browser -> R2
# directly; big videos are a normal use here, so the default is generous).
UPLOAD_MAX_BYTES = _int_env("UPLOAD_MAX_BYTES", 200 * 1024 * 1024)
DIRECT_UPLOAD_MAX_BYTES = _int_env("DIRECT_UPLOAD_MAX_BYTES", 5 * 1024 * 1024 * 1024)
# Whole POST /upload request body (all files + form overhead).
UPLOAD_MAX_REQUEST_BYTES = _int_env("UPLOAD_MAX_REQUEST_BYTES", 500 * 1024 * 1024)
THUMBNAIL_MAX_SOURCE_BYTES = _int_env("THUMBNAIL_MAX_SOURCE_BYTES", 200 * 1024 * 1024)
FOLDER_ZIP_MAX_ITEMS = _int_env("FOLDER_ZIP_MAX_ITEMS", 500)
FOLDER_ZIP_MAX_BYTES = _int_env("FOLDER_ZIP_MAX_BYTES", 2 * 1024 * 1024 * 1024)

# Types a browser would render or run in-page if opened from the bucket.
# Round 11 (SEC-R11-B4-02 / B4-03): the allow-list and the sanitiser live in utils/content_types.py,
# shared with utils/r2_storage.put_object / put_fileobj so every R2 write applies them.
_ACTIVE_CONTENT_TYPES = ACTIVE_CONTENT_TYPES


_ACTIVE_FILE_SUFFIXES = {".html", ".htm", ".xhtml", ".shtml", ".svg", ".svgz", ".xml", ".xsl", ".js", ".mjs"}


def _storage_error(message: str, exc: Exception) -> HTTPException:
    """LEAK-008: log the storage/boto error server-side and answer with a fixed
    message - the raw text can carry bucket names, keys and endpoints."""
    print(f"[upload] {message}: {exc.__class__.__name__}: {exc}")
    if "NoSuchKey" in str(exc) or "Not Found" in str(exc):
        return HTTPException(status_code=404, detail="File not found")
    return HTTPException(status_code=500, detail=f"{message}. Please try again.")


def _safe_stored_content_type(content_type: Optional[str]) -> Optional[str]:
    """Store anything that is not a known inert type as a plain download, never as a page
    (one clean token - see utils/content_types.py)."""
    return safe_content_type(content_type)


def _uploaded_file_size(file: UploadFile) -> int:
    size = getattr(file, "size", None)
    if isinstance(size, int):
        return size
    current = file.file.tell()
    file.file.seek(0, os.SEEK_END)
    size = file.file.tell()
    file.file.seek(current)
    return size


def _upload_to_r2(file: UploadFile, timestamp_ms: int, relative_path: Optional[str] = None) -> dict:
    key, attachment = _build_attachment_record(
        file.filename,
        timestamp_ms,
        content_type=file.content_type,
        size=getattr(file, "size", None),
        relative_path=relative_path,
    )
    client = _build_r2_client()

    file.file.seek(0)
    extra_args = {}
    if attachment["mimetype"]:
        extra_args["ContentType"] = _safe_stored_content_type(attachment["mimetype"])

    upload_kwargs = {}
    if extra_args:
        upload_kwargs["ExtraArgs"] = extra_args

    client.upload_fileobj(
        file.file,
        _env("R2_BUCKET"),
        key,
        **upload_kwargs,
    )

    return attachment


@router.post("/api/uploads/presign")
def create_presigned_uploads(
    payload: UploadPreparePayload,
    _current_user: User = Depends(get_current_user),
):
    """Create short-lived presigned R2 upload URLs for direct browser uploads."""
    try:
        if not _is_r2_configured():
            raise HTTPException(status_code=500, detail="R2 is not configured on server")

        batch_timestamp = int(time.time() * 1000)
        too_big = [f.name for f in payload.files if f.size > DIRECT_UPLOAD_MAX_BYTES]
        if too_big:
            raise HTTPException(
                status_code=413,
                detail=f"{too_big[0]} is larger than {DIRECT_UPLOAD_MAX_BYTES // (1024 * 1024)} MB",
            )
        client = _build_r2_client()
        upload_targets = []
        multipart_part_size = _multipart_part_size_bytes()

        for file in payload.files:
            key, attachment = _build_attachment_record(
                file.name,
                batch_timestamp,
                content_type=file.contentType,
                size=file.size,
                relative_path=file.relativePath,
            )
            if getattr(_current_user, "id", None) is not None:  # round 9 (SEC-B1-04)
                from utils.file_access import upload_signature
                attachment["uploaderSig"] = upload_signature(_current_user.id, key)

            if _should_use_multipart(file.size):
                try:
                    multipart = client.create_multipart_upload(
                        Bucket=_env("R2_BUCKET"),
                        Key=key,
                        ContentType=attachment["mimetype"],
                    )
                    upload_id = multipart["UploadId"]
                    part_count = _multipart_part_count(file.size, multipart_part_size)
                    if part_count > 10_000:
                        raise HTTPException(
                            status_code=400,
                            detail="File is too large for the current multipart upload configuration",
                        )
                    parts = [
                        {
                            "partNumber": part_number,
                            "uploadUrl": _generate_presigned_upload_part_url(
                                client, key, upload_id, part_number,
                                content_length=_multipart_part_length(file.size, multipart_part_size, part_number),
                            ),
                        }
                        for part_number in range(1, part_count + 1)
                    ]
                except HTTPException:
                    raise
                except (ClientError, BotoCoreError, ValueError) as exc:
                    raise _storage_error("Unable to prepare multipart upload", exc) from exc

                upload_targets.append(
                    {
                        "strategy": "multipart",
                        "key": key,
                        "uploadId": upload_id,
                        "partSize": multipart_part_size,
                        "parts": parts,
                        "attachment": attachment,
                    }
                )
            else:
                try:
                    upload_url = _generate_presigned_put_url(client, key, attachment["mimetype"], content_length=file.size)
                except (ClientError, BotoCoreError, ValueError) as exc:
                    raise _storage_error("Unable to prepare upload", exc) from exc

                upload_targets.append(
                    {
                        "strategy": "single",
                        "uploadUrl": upload_url,
                        "method": "PUT",
                        "headers": {
                            "Content-Type": attachment["mimetype"],
                        },
                        "attachment": attachment,
                    }
                )

        return {
            "success": True,
            "message": f"{len(upload_targets)} upload target(s) prepared successfully",
            "data": upload_targets,
            "storage": "r2",
        }
    except HTTPException:
        raise
    except Exception as exc:
        print(f"❌ Presign error: {str(exc)}")
        raise _storage_error("Upload failed", exc)


@router.post("/api/uploads/multipart/complete")
def complete_multipart_upload(
    payload: MultipartCompletePayload,
    _current_user: User = Depends(get_current_user),
):
    try:
        if not _is_r2_configured():
            raise HTTPException(status_code=500, detail="R2 is not configured on server")

        client = _build_r2_client()
        normalized_parts = [
            {
                "PartNumber": part.partNumber,
                "ETag": part.etag.strip(),
            }
            for part in sorted(payload.parts, key=lambda item: item.partNumber)
        ]
        if not normalized_parts:
            raise HTTPException(status_code=400, detail="Multipart upload parts are required")

        bucket, key = _env("R2_BUCKET"), payload.key.strip()
        client.complete_multipart_upload(
            Bucket=bucket,
            Key=key,
            UploadId=payload.uploadId.strip(),
            MultipartUpload={"Parts": normalized_parts},
        )
        # Second line of defence behind the signed part sizes: an assembled
        # object over the limit is deleted, not kept (FIX2-04).
        stored_size = int(client.head_object(Bucket=bucket, Key=key).get("ContentLength") or 0)
        if stored_size > DIRECT_UPLOAD_MAX_BYTES:
            client.delete_object(Bucket=bucket, Key=key)
            raise HTTPException(
                status_code=413,
                detail=f"Upload is larger than {DIRECT_UPLOAD_MAX_BYTES // (1024 * 1024)} MB and was discarded",
            )
        return {
            "success": True,
            "message": "Multipart upload completed successfully",
        }
    except HTTPException:
        raise
    except (ClientError, BotoCoreError, ValueError) as exc:
        raise _storage_error("Unable to complete multipart upload", exc) from exc


@router.post("/api/uploads/multipart/abort")
def abort_multipart_upload(
    payload: MultipartAbortPayload,
    _current_user: User = Depends(get_current_user),
):
    try:
        if not _is_r2_configured():
            raise HTTPException(status_code=500, detail="R2 is not configured on server")

        client = _build_r2_client()
        client.abort_multipart_upload(
            Bucket=_env("R2_BUCKET"),
            Key=payload.key.strip(),
            UploadId=payload.uploadId.strip(),
        )
        return {
            "success": True,
            "message": "Multipart upload aborted successfully",
        }
    except HTTPException:
        raise
    except (ClientError, BotoCoreError, ValueError) as exc:
        raise _storage_error("Unable to abort multipart upload", exc) from exc


@router.post("/upload")
async def upload_files(
    request: Request,
    _current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db),
):
    """Upload multiple files to Cloudflare R2. Login required (SEC-006): both
    callers (the dashboard and the extension) already send the session.

    The multipart body is parsed HERE, after get_current_user has run. With
    File()/Form() parameters FastAPI would read and spool the whole body to
    disk before any dependency, so anonymous callers could still fill the
    server's temp disk (FIX2-05). Form fields: files (repeated), relative_paths."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared <= 0:
        raise HTTPException(status_code=411, detail="Content-Length is required")
    if declared > UPLOAD_MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Upload is larger than {UPLOAD_MAX_REQUEST_BYTES // (1024 * 1024)} MB in total",
        )
    # Round 11 (CHK-R11-A-03): the sign-in check's database connection used to stay checked out
    # (idle in transaction) while up to 500 MB streamed in and then went to R2. Give it back
    # first, like every other upload route; nothing below needs the database.
    db.close()
    form = await request.form()
    try:
        files = [item for item in form.getlist("files") if isinstance(item, StarletteUploadFile)]
        relative_paths = [str(item) for item in form.getlist("relative_paths")]
        if not files:
            raise HTTPException(status_code=422, detail="No files in the upload")
        # R2 calls are blocking: keep them off the event loop.
        return await run_in_threadpool(_store_uploaded_files, files, relative_paths, getattr(_current_user, "id", None))
    finally:
        await form.close()


def _store_uploaded_files(files: list, relative_paths: List[str], uploader_id: Optional[int] = None) -> dict:
    try:
        if not _is_r2_configured():
            raise HTTPException(status_code=500, detail="R2 is not configured on server")

        uploaded_files = []
        for index, file in enumerate(files):
            if not file.filename:
                continue
            if _uploaded_file_size(file) > UPLOAD_MAX_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"{file.filename} is larger than {UPLOAD_MAX_BYTES // (1024 * 1024)} MB",
                )

            timestamp_ms = int(time.time() * 1000)
            relative_path = relative_paths[index] if index < len(relative_paths) else None

            try:
                uploaded_file = _upload_to_r2(file, timestamp_ms, relative_path)
            except (ClientError, BotoCoreError, ValueError) as exc:
                raise _storage_error("R2 upload failed", exc) from exc

            if uploader_id is not None:  # round 9 (SEC-B1-04): lets the uploader preview it before attaching
                from utils.file_access import upload_signature
                uploaded_file["uploaderSig"] = upload_signature(uploader_id, uploaded_file.get("path") or "")
            uploaded_files.append(uploaded_file)
            file.file.close()

        if not uploaded_files:
            raise HTTPException(status_code=400, detail="No valid files provided")

        print(f"✅ {len(uploaded_files)} file(s) uploaded successfully to R2")

        return {
            "success": True,
            "message": f"{len(uploaded_files)} file(s) uploaded successfully",
            "data": uploaded_files,
            "storage": "r2",
        }
    except HTTPException:
        raise
    except Exception as exc:
        print(f"❌ Upload error: {str(exc)}")
        raise _storage_error("Upload failed", exc)


@router.get("/api/files/open")
def open_file(
    request: Request,
    url: Optional[str] = Query(None),
    path: Optional[str] = Query(None),
    sig: Optional[str] = Query(None, max_length=128),
    _current_user: User = Depends(get_current_user),
):
    """Open a file from R2 via short-lived signed URL, or redirect straight
    through for a plain externally-hosted URL (no R2 involved)."""
    r2_key = _extract_r2_key(path, url)
    if r2_key:
        if not _is_r2_configured():
            raise HTTPException(status_code=500, detail="R2 is not configured on server")
        _require_file_access(r2_key, _current_user, sig)
        try:
            client = _build_r2_client()
            params = {"Bucket": _env("R2_BUCKET"), "Key": r2_key}
            # Objects stored before the content-type fix may still be text/html
            # or SVG: serve those as a download, never as a live page.
            if Path(r2_key).suffix.lower() in _ACTIVE_FILE_SUFFIXES:
                params["ResponseContentType"] = "application/octet-stream"
                params["ResponseContentDisposition"] = "attachment"
            signed_url = client.generate_presigned_url(
                "get_object",
                Params=params,
                ExpiresIn=600,
            )
            return RedirectResponse(url=signed_url, status_code=307)
        except (ClientError, BotoCoreError) as exc:
            raise _storage_error("Unable to open R2 file", exc) from exc

    if url and (url.startswith("http://") or url.startswith("https://")):
        return external_redirect(request, url)  # SEC-046 (round 10): no open redirect

    raise HTTPException(status_code=404, detail="File not found")


@router.get("/api/files/thumbnail")
def thumbnail_file(
    request: Request,
    url: Optional[str] = Query(None),
    path: Optional[str] = Query(None),
    width: int = Query(360, ge=120, le=960),
    sig: Optional[str] = Query(None, max_length=128),
    _current_user: User = Depends(get_current_user),
):
    """Serve a cached WebP thumbnail for image/video files stored in R2, or
    redirect straight through for a plain externally-hosted URL (no R2
    involved - the provider's own CDN already serves a usable image)."""
    r2_key = _extract_r2_key(path, url)
    if not r2_key:
        if url and (url.startswith("http://") or url.startswith("https://")):
            # SEC-046 (round 10): <img> loads redirect; a top-level navigation does not.
            return external_redirect(request, url, allow_subresource=True)
        raise HTTPException(status_code=404, detail="File not found")

    if not _is_r2_configured():
        raise HTTPException(status_code=500, detail="R2 is not configured on server")
    _require_file_access(r2_key, _current_user, sig)

    client = _build_r2_client()
    bucket = _env("R2_BUCKET")
    cache_key = _thumbnail_cache_key(r2_key, width)

    try:
        client.head_object(Bucket=bucket, Key=cache_key)
        signed_url = client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": cache_key},
            ExpiresIn=600,
        )
        return RedirectResponse(url=signed_url, status_code=307)
    except ClientError as exc:
        status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        error_code = exc.response.get("Error", {}).get("Code")
        if status_code not in {403, 404} and error_code not in {"404", "NoSuchKey", "NotFound"}:
            raise _storage_error("Unable to check thumbnail cache", exc) from exc

    # PERF-012: a thumbnail that already failed (too large, unsupported,
    # unreadable video) is not retried for a day - each retry re-read up to
    # THUMBNAIL_MAX_SOURCE_BYTES and ran ffmpeg twice.
    failed = _THUMBNAIL_FAILURES.get(cache_key)
    if failed and failed[0] > time.monotonic():
        raise HTTPException(status_code=failed[1], detail=failed[2])

    # Round 11 (ARCH-R11-06): waiting for and generating a thumbnail hold a request thread -
    # both count against the shared slow-work bulkhead.
    from utils.bulkhead import slow_work

    with slow_work("thumbnail"):
        return _thumbnail_from_flight(client, bucket, r2_key, cache_key, width)


def _thumbnail_from_flight(client, bucket: str, r2_key: str, cache_key: str, width: int):
    # Round 9 (PERF-B1-03): one generation per thumbnail at a time (others wait for
    # it and are redirected to the stored result), and at most
    # THUMBNAIL_MAX_CONCURRENT (default 2) generations per worker - each one reads
    # the whole source (up to THUMBNAIL_MAX_SOURCE_BYTES) into memory.
    with _THUMB_INFLIGHT_LOCK:
        in_flight = _THUMB_INFLIGHT.get(cache_key)
        if in_flight is None:
            _THUMB_INFLIGHT[cache_key] = threading.Event()
    if in_flight is not None:
        # Round 11 (BUG-R11-B1-03): this waited up to 60 s on a threadpool thread (and the slot
        # below up to 20 s) - a gallery of new thumbnails parked every thread of the worker. A
        # short wait, then "busy, retry" (the dashboard retries with backoff).
        in_flight.wait(timeout=_THUMB_WAIT_SECONDS)
        failed = _THUMBNAIL_FAILURES.get(cache_key)
        if failed and failed[0] > time.monotonic():
            raise HTTPException(status_code=failed[1], detail=failed[2])
        try:
            client.head_object(Bucket=bucket, Key=cache_key)
            signed_url = client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": cache_key}, ExpiresIn=600)
            return RedirectResponse(url=signed_url, status_code=307)
        except (ClientError, BotoCoreError):
            raise HTTPException(status_code=503, detail="Thumbnail is being prepared, please retry", headers={"Retry-After": "2"})
    if not _THUMB_SLOTS.acquire(timeout=_THUMB_SLOT_WAIT_SECONDS):
        _release_thumb_flight(cache_key)
        raise HTTPException(status_code=503, detail="Thumbnails are busy, please retry", headers={"Retry-After": "3"})
    try:
        return _generate_and_store_thumbnail(client, bucket, r2_key, cache_key, width)
    finally:
        _THUMB_SLOTS.release()
        _release_thumb_flight(cache_key)


def _release_thumb_flight(cache_key: str) -> None:
    with _THUMB_INFLIGHT_LOCK:
        event = _THUMB_INFLIGHT.pop(cache_key, None)
    if event is not None:
        event.set()


def _generate_and_store_thumbnail(client, bucket: str, r2_key: str, cache_key: str, width: int):
    try:
        # Check the size BEFORE reading the object into memory (SEC-007).
        source_size = int(client.head_object(Bucket=bucket, Key=r2_key).get("ContentLength") or 0)
        if source_size > THUMBNAIL_MAX_SOURCE_BYTES:
            raise HTTPException(status_code=413, detail="File is too large for a thumbnail")
        obj = client.get_object(Bucket=bucket, Key=r2_key)
        content_type = (obj.get("ContentType") or "").lower()
        body = obj["Body"].read()
        if _is_image_content(content_type, r2_key):
            thumbnail_bytes = _generate_image_thumbnail_bytes(body, width)
        elif _is_video_content(content_type, r2_key):
            thumbnail_bytes = _generate_video_thumbnail_bytes(body, width)
        else:
            raise HTTPException(status_code=415, detail="Thumbnails are only available for image and video files")

        client.put_object(
            Bucket=bucket,
            Key=cache_key,
            Body=thumbnail_bytes,
            ContentType="image/webp",
            CacheControl="public, max-age=31536000, immutable",
        )
        return StreamingResponse(io.BytesIO(thumbnail_bytes), media_type="image/webp")
    except HTTPException as exc:
        if exc.status_code in (413, 415):
            _remember_thumbnail_failure(cache_key, exc)
        raise
    except (ClientError, BotoCoreError) as exc:
        raise _storage_error("Unable to generate thumbnail", exc) from exc


_THUMBNAIL_FAILURES: dict = {}
_THUMBNAIL_FAILURE_TTL = 24 * 3600
_THUMB_SLOTS = threading.BoundedSemaphore(max(1, _int_env("THUMBNAIL_MAX_CONCURRENT", 2)))
_THUMB_WAIT_SECONDS = max(0.0, float(os.getenv("THUMBNAIL_WAIT_SECONDS") or 2))        # round 11 (BUG-R11-B1-03)
_THUMB_SLOT_WAIT_SECONDS = max(0.0, float(os.getenv("THUMBNAIL_SLOT_WAIT_SECONDS") or 1))
_THUMB_INFLIGHT: dict = {}
_THUMB_INFLIGHT_LOCK = threading.Lock()


def _remember_thumbnail_failure(cache_key: str, exc: HTTPException) -> None:
    if len(_THUMBNAIL_FAILURES) > 5000:  # bounded: drop expired, then the oldest
        now = time.monotonic()
        for k in [k for k, v in _THUMBNAIL_FAILURES.items() if v[0] <= now][:2500] or list(_THUMBNAIL_FAILURES)[:2500]:
            _THUMBNAIL_FAILURES.pop(k, None)
    _THUMBNAIL_FAILURES[cache_key] = (time.monotonic() + _THUMBNAIL_FAILURE_TTL, exc.status_code, exc.detail)


_DOWNLOAD_CHUNK_BYTES = 1024 * 1024


def _iter_r2_body(body):
    try:
        if hasattr(body, "iter_chunks"):  # botocore StreamingBody
            for chunk in body.iter_chunks(chunk_size=_DOWNLOAD_CHUNK_BYTES):
                if chunk:
                    yield chunk
        else:  # any other file-like body
            while True:
                chunk = body.read(_DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            close()


@router.get("/api/files/download")
def download_file(
    request: Request,
    filename: Optional[str] = Query(None),
    url: Optional[str] = Query(None),
    path: Optional[str] = Query(None),
    sig: Optional[str] = Query(None, max_length=128),
    _current_user: User = Depends(get_current_user),
):
    """Force-download a file from R2, or redirect straight through for a
    plain externally-hosted URL (no R2 involved)."""
    download_name = _safe_filename(filename)
    r2_key = _extract_r2_key(path, url)
    if r2_key:
        if not _is_r2_configured():
            raise HTTPException(status_code=500, detail="R2 is not configured on server")
        _require_file_access(r2_key, _current_user, sig)
        # Round 11 (SEC-R11-B1-01): the header is built BEFORE the object is opened (a name the
        # header can't carry used to raise after get_object and leak the open stream).
        headers = {"Content-Disposition": content_disposition(download_name)}
        body = None
        try:
            client = _build_r2_client()
            obj = client.get_object(Bucket=_env("R2_BUCKET"), Key=r2_key)
            content_type = obj.get("ContentType") or "application/octet-stream"
            body = obj["Body"]
            if obj.get("ContentLength") is not None:
                headers["Content-Length"] = str(obj["ContentLength"])
            # Round 9 (PERF-B1-01): iterating botocore's StreamingBody yields 1 KB
            # pieces - one threadpool round-trip per KB (~0.45 s per MB measured).
            # Stream 1 MB chunks and always close the R2 connection.
            response = StreamingResponse(_iter_r2_body(body), media_type=content_type, headers=headers)
            body = None  # the response owns it now (_iter_r2_body closes it)
            return response
        except (ClientError, BotoCoreError) as exc:
            raise _storage_error("Unable to download R2 file", exc) from exc
        finally:
            if body is not None:
                try:
                    body.close()
                except Exception:  # noqa: BLE001
                    pass

    if url and (url.startswith("http://") or url.startswith("https://")):
        return external_redirect(request, url)  # SEC-046 (round 10): no open redirect

    raise HTTPException(status_code=404, detail="File not found")


class FolderDownloadItem(BaseModel):
    path: str = Field(..., min_length=1, max_length=2048)
    relativePath: Optional[str] = Field(None, max_length=1024)
    sig: Optional[str] = Field(None, max_length=128)


class FolderDownloadRequest(BaseModel):
    name: Optional[str] = Field(None, max_length=255)
    items: List[FolderDownloadItem] = Field(..., min_length=1, max_length=500)


@router.post("/api/files/download-folder")
def download_folder_post(
    payload: FolderDownloadRequest,
    _current_user: User = Depends(get_current_user),
):
    """Round 9 (BUG-F1-09): the same ZIP for big folders - the GET form puts every
    path in the query string, and folders above ~60-100 files ran past nginx /
    h11 URL limits (414/400) although up to 500 files are allowed."""
    return download_folder(
        name=payload.name,
        path=[item.path for item in payload.items],
        relative_paths=[item.relativePath or "" for item in payload.items],
        sigs=[item.sig or "" for item in payload.items],
        _current_user=_current_user,
    )


@router.get("/api/files/download-folder")
def download_folder(
    name: Optional[str] = Query(None),
    path: List[str] = Query(default=[]),
    relative_paths: List[str] = Query(default=[], alias="relative_path"),
    sigs: List[str] = Query(default=[], alias="sig"),
    _current_user: User = Depends(get_current_user),
):
    """Download a folder attachment collection as a ZIP archive. The archive
    is built in a temp file (not RAM) and capped in items and bytes (SEC-007)."""
    if not _is_r2_configured():
        raise HTTPException(status_code=500, detail="R2 is not configured on server")
    if len(path or []) > FOLDER_ZIP_MAX_ITEMS:
        raise HTTPException(status_code=413, detail=f"A folder download is limited to {FOLDER_ZIP_MAX_ITEMS} files")

    normalized_items = []
    for index, item_path in enumerate(path or []):
        r2_key = _extract_r2_key(item_path, None)
        if not r2_key:
            continue
        relative_path = relative_paths[index] if index < len(relative_paths) else None
        _require_file_access(r2_key, _current_user, sigs[index] if index < len(sigs) else None)
        archive_name = _safe_zip_entry_name(relative_path, fallback=Path(r2_key).name)
        normalized_items.append((r2_key, archive_name))

    if not normalized_items:
        raise HTTPException(status_code=404, detail="Folder files not found")

    # Round 9 (PERF-B1-11): the archive used to be built completely (up to 500
    # files / FOLDER_ZIP_MAX_BYTES) before the first byte was sent, so the proxy
    # timed out and a retry built it again. Sizes are checked up front (an over-
    # size folder still gets a clean 413), then the ZIP is streamed as it is built
    # (zipfile writes data descriptors to the unseekable sink).
    try:
        client = _build_r2_client()
        bucket = _env("R2_BUCKET")
        total_bytes = 0
        for r2_key, _archive_name in normalized_items:
            total_bytes += int(client.head_object(Bucket=bucket, Key=r2_key).get("ContentLength") or 0)
            if total_bytes > FOLDER_ZIP_MAX_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Folder is larger than {FOLDER_ZIP_MAX_BYTES // (1024 * 1024)} MB; download the files separately",
                )
    except (ClientError, BotoCoreError, ValueError) as exc:
        raise _storage_error("Unable to download folder archive", exc) from exc

    folder_name = _safe_filename(name or "folder")
    if not folder_name.lower().endswith(".zip"):
        folder_name = f"{folder_name}.zip"
    headers = {"Content-Disposition": content_disposition(folder_name)}

    class _Sink:
        """Write-only, unseekable buffer zipfile streams into."""

        def __init__(self):
            self.parts, self.position = [], 0

        def write(self, data):
            self.parts.append(bytes(data))
            self.position += len(data)
            return len(data)

        def tell(self):
            return self.position

        def flush(self):
            pass

        def drain(self) -> bytes:
            out, self.parts = b"".join(self.parts), []
            return out

    def _stream_zip():
        sink = _Sink()
        seen_names = set()
        with zipfile.ZipFile(sink, mode="w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            for r2_key, archive_name in normalized_items:
                entry_name = archive_name
                if entry_name in seen_names:
                    stem, suffix, counter = Path(entry_name).stem, Path(entry_name).suffix, 2
                    while f"{stem}_{counter}{suffix}" in seen_names:
                        counter += 1
                    entry_name = f"{stem}_{counter}{suffix}"
                seen_names.add(entry_name)
                try:
                    source = client.get_object(Bucket=bucket, Key=r2_key)["Body"]
                except (ClientError, BotoCoreError) as exc:
                    logger.warning("Folder ZIP: skipped %s (%s)", r2_key, exc.__class__.__name__)
                    continue
                try:
                    with zip_file.open(entry_name, mode="w", force_zip64=True) as entry:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            entry.write(chunk)
                            if sink.position and len(sink.parts) > 4:
                                yield sink.drain()
                finally:
                    source.close()
                data = sink.drain()
                if data:
                    yield data
        tail = sink.drain()
        if tail:
            yield tail

    return StreamingResponse(_stream_zip(), media_type="application/zip", headers=headers)
