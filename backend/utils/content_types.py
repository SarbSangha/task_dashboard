"""The one rule for the Content-Type stored on an R2 object (SEC-006, SEC-B1-08, SEC-B4-05,
round 11 SEC-R11-B4-02 / SEC-R11-B4-03).

Objects in the bucket are served straight from R2 (presigned or public links). A type a browser
would render as a live document (HTML, SVG, XML, JS - or anything not known to be inert) is
stored as a plain download instead.

Round 11: the result is always ONE clean token rebuilt by us, never the client's string. The old
check looked only at the text before the first ';' and then stored the raw value, so
"video/mp4,text/html" passed as video and browsers (last type wins) rendered it as HTML.
"""
from __future__ import annotations

import re
from typing import Optional

OCTET_STREAM = "application/octet-stream"

ACTIVE_CONTENT_TYPES = {
    "text/html", "application/xhtml+xml", "image/svg+xml", "text/xml", "application/xml",
    "text/javascript", "application/javascript", "application/x-javascript",
}

# Round 9 (SEC-B1-08): an ALLOW-list of inert types.
INERT_TYPE_PREFIXES = ("video/", "audio/")
INERT_TYPES = {
    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/bmp", "image/avif",
    "image/heic", "image/heif", "image/tiff", "image/x-icon", "image/vnd.microsoft.icon",
    "application/pdf", "text/plain", "text/csv", "application/json", "application/zip",
    "application/x-zip-compressed", "application/x-rar-compressed", "application/vnd.rar",
    "application/x-7z-compressed", "application/gzip", "application/x-tar", OCTET_STREAM,
    "application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint", "application/rtf",
    "font/ttf", "font/otf", "font/woff", "font/woff2", "application/postscript",
}
INERT_TYPE_FAMILIES = (
    "application/vnd.openxmlformats-officedocument.", "application/vnd.oasis.opendocument.",
    "application/vnd.ms-", "application/vnd.adobe.",
)

# RFC 9110 token "/" token - nothing else (no ',', spaces, quotes, control characters).
_SINGLE_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$")


def safe_content_type(content_type: Optional[str]) -> Optional[str]:
    """The Content-Type to store: the client's type reduced to one validated token when it is a
    known inert type, application/octet-stream for anything else (active, unknown, malformed,
    a list of types). An empty value stays empty (the caller picks its default)."""
    raw = content_type or ""
    if not raw.strip():
        return content_type
    if "," in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return OCTET_STREAM
    normalized = raw.split(";", 1)[0].strip().lower()
    if not _SINGLE_TYPE.match(normalized) or normalized in ACTIVE_CONTENT_TYPES:
        return OCTET_STREAM
    if (normalized in INERT_TYPES or normalized.startswith(INERT_TYPE_PREFIXES)
            or normalized.startswith(INERT_TYPE_FAMILIES)):
        return normalized
    return OCTET_STREAM
