"""Response header helpers (round 11).

SEC-R11-B1-01 / BUG-R11-B6-09: download routes built
    Content-Disposition: attachment; filename="<name>"
from user-chosen names (uploaded file names, folder and sheet names, report titles).
Starlette encodes header values as latin-1, so a curly apostrophe, an en dash, Hindi or an
emoji raised UnicodeEncodeError -> 500 (and the file download leaked its open storage
stream); a double quote or a line break in the name broke the header.

content_disposition() returns an RFC 6266 / RFC 5987 value: a plain-ASCII `filename=`
fallback (old clients) plus `filename*=UTF-8''<percent-encoded>` with the real name, which
every current browser uses.
"""
from __future__ import annotations

import os
import unicodedata
from typing import Optional
from urllib.parse import quote

_UNSAFE = set('"\\\r\n\t;') | {chr(c) for c in range(32)} | {chr(127)}


def _clean(name: str) -> str:
    """Base name only, no control characters or header-breaking quotes / separators."""
    name = os.path.basename((name or "").replace("\\", "/"))
    return "".join("_" if ch in _UNSAFE else ch for ch in name).strip(" ").rstrip(" .")  # Windows drops trailing dots


def _ascii_fallback(name: str, fallback: str) -> str:
    # Keep the readable part: "Client’s brief.pdf" -> "Clients brief.pdf", "रिपोर्ट.pdf" -> "download.pdf"
    def ascii_only(text: str) -> str:
        decomposed = unicodedata.normalize("NFKD", text)
        return "".join(ch for ch in decomposed if 32 <= ord(ch) < 127 and ch not in _UNSAFE)

    # Split the extension off the ORIGINAL name first (an all-Hindi stem left ".pdf", which
    # splitext reads as a stem without extension).
    stem, ext = os.path.splitext(name)
    ascii_stem = ascii_only(stem).strip(" ").rstrip(" .")
    ascii_ext = ascii_only(ext)
    if not ascii_stem.strip(" ._-"):
        ascii_stem = fallback
    return f"{ascii_stem}{ascii_ext}" if ascii_ext != "." else ascii_stem


def content_disposition(filename: Optional[str], fallback: str = "download", disposition: str = "attachment") -> str:
    name = _clean(str(filename or "")) or fallback
    ascii_name = _ascii_fallback(name, fallback)
    value = f'{disposition}; filename="{ascii_name}"'
    if ascii_name != name:
        value += f"; filename*=UTF-8''{quote(name, safe='')}"
    return value
