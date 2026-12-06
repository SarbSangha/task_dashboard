# utils/r2_storage.py
"""
Minimal, provider-agnostic R2 (Cloudflare's S3-compatible object storage)
helpers for writing bytes we fetched from somewhere else and reading them
back - the pattern asset-mirroring jobs need (see
providers/freepik/asset_mirror.py, the first caller).

The bucket is PRIVATE (confirmed 2026-08-05 by hitting build_public_url's
own output directly and getting a raw S3 "access denied"-style XML error,
not an image) - same bucket routers/upload.py already uses for task
attachments, which never hands the browser a permanent public link either;
it always mints a short-lived presigned GET URL per request (see its
/api/files/open, ExpiresIn=600). generate_presigned_url below is that same
pattern, so a mirrored asset's "public" URL is always freshly signed at
serialization time (see FreepikGeneration.to_dict()/HeygenGeneration.
to_dict()) rather than a permanently-stored link that would have quietly
been broken from the moment it was written. build_public_url is kept for
whichever future bucket genuinely IS public (R2_PUBLIC_BASE_URL set) - it's
just not what THIS bucket is.

This deliberately does NOT import from routers/upload.py, which already has
its own inline R2 client/env helpers for task attachments: routers/ sits
above providers/ and utils/ in this codebase's dependency direction (routers
call into providers and utils, never the other way around), so a
provider-layer module importing a router module would invert that. Both
modules read the exact same R2_* env vars and bucket, so they stay two
implementations of the same config, not two different storage backends -
the small duplication here is the deliberate tradeoff for keeping the layers
one-directional. If a third caller shows up, promote this module (or extract
routers/upload.py's helpers into it) to be the single shared implementation.
"""
import threading
import os
from typing import Optional

import boto3
from botocore.config import Config as BotoConfig

from utils.content_types import safe_content_type  # round 11 (SEC-R11-B4-03)

DEFAULT_PRESIGNED_URL_TTL_SECONDS = 600  # matches routers/upload.py's own file-serving presigned URLs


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


def _r2_client_config():
    return BotoConfig(
        connect_timeout=_int_env("R2_CONNECT_TIMEOUT_SECONDS", 10),
        read_timeout=_int_env("R2_READ_TIMEOUT_SECONDS", 60),
        retries={"max_attempts": _int_env("R2_MAX_ATTEMPTS", 3), "mode": "standard"},
    )


def is_configured() -> bool:
    return all([_env("R2_ENDPOINT"), _env("R2_ACCESS_KEY"), _env("R2_SECRET_KEY"), _env("R2_BUCKET")])


_CLIENTS: dict = {}
_CLIENTS_LOCK = threading.Lock()


def build_client():
    """The process-wide R2 client (per R2 settings).

    Round 11 (SEC-R11-B1-08, BUG-B4-11 follow-up): this built a NEW client per call with
    boto3.client(), i.e. on boto3's module-level default Session, which is not thread-safe -
    concurrent capture uploads hit intermittent KeyError / credential errors. Now one client
    is built from its own Session under a lock and reused (built clients are thread-safe).
    Timeout/retry bounds are shared with routers/upload.py's client - see _r2_client_config."""
    settings = (_env("R2_ENDPOINT"), _env("R2_ACCESS_KEY"), _env("R2_SECRET_KEY"), _env("R2_REGION", "auto"))
    client = _CLIENTS.get(settings)
    if client is not None:
        return client
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(settings)
        if client is None:
            client = boto3.session.Session().client(
                "s3",
                endpoint_url=settings[0],
                aws_access_key_id=settings[1],
                aws_secret_access_key=settings[2],
                region_name=settings[3],
                config=_r2_client_config(),
            )
            _CLIENTS.clear()  # settings changed: drop the old client
            _CLIENTS[settings] = client
    return client


def build_public_url(key: str) -> str:
    """Only correct for a bucket actually configured for public reads
    (R2_PUBLIC_BASE_URL set to a public custom domain/R2.dev URL). Without
    that, this falls back to the private S3 API endpoint, which will 400/403
    an anonymous browser request - see generate_presigned_url for the
    private-bucket case, which is what this app's bucket actually is today."""
    public_base = _env("R2_PUBLIC_BASE_URL")
    if public_base:
        return f"{public_base.rstrip('/')}/{key}"
    endpoint = _env("R2_ENDPOINT", "") or ""
    bucket = _env("R2_BUCKET", "") or ""
    return f"{endpoint.rstrip('/')}/{bucket}/{key}"


def put_object(key: str, data: bytes, *, content_type: str = "application/octet-stream", client=None) -> None:
    """Uploads `data` to `key`. Raises whatever botocore raises on failure -
    callers own deciding how to handle that (e.g. asset_mirror.py records it
    per-row instead of letting one bad upload take down a whole sweep)."""
    active_client = client or build_client()
    active_client.put_object(
        Bucket=_env("R2_BUCKET"),
        Key=key,
        Body=data,
        # Round 11 (SEC-R11-B4-03): every write goes through the one sanitiser - a client-chosen
        # text/html / image/svg+xml (provider media pushes) is stored as a plain download.
        ContentType=safe_content_type(content_type) or "application/octet-stream",
    )


def put_fileobj(key: str, fileobj, *, content_type: str = "application/octet-stream", client=None) -> None:
    """put_object for a file-like source (e.g. an UploadFile's spooled file):
    boto3 streams it in multipart chunks instead of holding it all in memory."""
    active_client = client or build_client()
    active_client.upload_fileobj(
        fileobj,
        _env("R2_BUCKET"),
        key,
        ExtraArgs={"ContentType": safe_content_type(content_type) or "application/octet-stream"},  # round 11
    )


def delete_object(key: str, *, client=None) -> None:
    active_client = client or build_client()
    active_client.delete_object(Bucket=_env("R2_BUCKET"), Key=key)


def object_size(key: str, *, client=None) -> Optional[int]:
    """Size in bytes of an existing object, or None when it isn't there."""
    active_client = client or build_client()
    try:
        head = active_client.head_object(Bucket=_env("R2_BUCKET"), Key=key)
    except Exception:
        return None
    return int(head.get("ContentLength") or 0)


def copy_object(source_key: str, target_key: str, *, content_type: str = "application/octet-stream", client=None) -> None:
    """Server-side copy inside the bucket (no download/upload through us);
    boto3's managed copy switches to multipart copy for large objects."""
    active_client = client or build_client()
    bucket = _env("R2_BUCKET")
    active_client.copy(
        {"Bucket": bucket, "Key": source_key},
        bucket,
        target_key,
        ExtraArgs={"ContentType": content_type or "application/octet-stream", "MetadataDirective": "REPLACE"},
    )



def shared_client():
    """One process-wide client for presigning at serialization time, where a
    list response would otherwise build a fresh boto3 client per row. boto3
    clients are thread-safe."""
    return build_client()  # round 11: build_client() itself is the cached, lock-built client


def upload_bytes(key: str, data: bytes, *, content_type: str = "application/octet-stream", client=None) -> str:
    """Uploads `data` to `key` and returns build_public_url(key) - only ever
    actually browser-loadable if the bucket is genuinely public (see that
    function's docstring). Prefer put_object() + generate_presigned_url()
    for a private bucket, which is what R2 buckets in this codebase default
    to unless proven otherwise."""
    put_object(key, data, content_type=content_type, client=client)
    return build_public_url(key)


_INLINE_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "mp3": "audio/mpeg", "wav": "audio/wav",
}


def generate_presigned_url(key: str, *, expires_in: int = DEFAULT_PRESIGNED_URL_TTL_SECONDS, client=None, inline: bool = False) -> str:
    """Mints a short-lived, browser-loadable GET URL for a private-bucket
    object - the correct way to serve a permanently-stored R2 key back to
    the browser (mirrors routers/upload.py's own /api/files/open). Callers
    should generate this fresh at serialization time, never persist it: it
    expires in `expires_in` seconds regardless of how long the underlying
    object itself lives."""
    active_client = client or build_client()
    params = {"Bucket": _env("R2_BUCKET"), "Key": key}
    if inline:
        # Show the file in the browser tab rather than downloading it, even
        # when it was stored as application/octet-stream.
        params["ResponseContentDisposition"] = "inline"
        media_type = _INLINE_TYPES.get(key.rsplit(".", 1)[-1].lower()) if "." in key else None
        if media_type:
            params["ResponseContentType"] = media_type
    return active_client.generate_presigned_url("get_object", Params=params, ExpiresIn=expires_in)
