"""Profile photos as short links instead of base64 text in every response.

users.avatar holds an uploaded photo as a base64 data URL (often ~400 KB).
Lists that show people (Kling cards, reports, collections) used to repeat
that text for every row: one page of 40 cards of one person was 15 MB.

avatar_url() turns a data URL into "/api/avatars/<key>", where <key> is a
128-bit hash of the photo itself. The link changes whenever the photo does,
so the browser may cache it for good, and it cannot be guessed, so the image
endpoint (routers/avatar_router.py) needs no session: a plain <img> cannot
send the X-Session-Id header some sign-ins use. Anything that is not a data
URL (an http(s) link, or empty) is returned unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import re
import threading
import time
from collections import OrderedDict
from typing import Optional

AVATAR_PATH = "/api/avatars/"
_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,", re.IGNORECASE)
_KEY = re.compile(r"^[0-9a-f]{32}$")

MAX_CACHED = 300                 # photos kept in memory (each worker)
DB_RESCAN_SECONDS = 60           # an unknown key rescans the users table at most this often

_lock = threading.Lock()
_photos: "OrderedDict[str, str]" = OrderedDict()   # key -> data URL
_last_scan = 0.0


def _key_of(data_url: str) -> str:
    return hashlib.blake2b(data_url.encode("utf-8"), digest_size=16).hexdigest()


def _remember(key: str, data_url: str) -> None:
    with _lock:
        _photos[key] = data_url
        _photos.move_to_end(key)
        while len(_photos) > MAX_CACHED:
            _photos.popitem(last=False)


def avatar_url(avatar: Optional[str]) -> Optional[str]:
    """The value to send for a user's avatar: a short link for an uploaded
    photo, otherwise the value as it was (None for none)."""
    if not avatar:
        return None
    value = avatar.strip()
    if not _DATA_URL.match(value):
        return value or None
    key = _key_of(value)
    _remember(key, value)
    return AVATAR_PATH + key


AVATAR_MAX_SIDE = 256            # px: the largest any screen shows a profile photo is ~52 px (x2 for sharp screens, with room)
AVATAR_WEBP_QUALITY = 85


def shrink_avatar(avatar: Optional[str]) -> Optional[str]:
    """A newly uploaded profile photo, scaled down to AVATAR_MAX_SIDE px on
    its longer side and saved as WebP (keeps transparency). Only for profile
    photos (users.avatar), never for captured tool outputs. Anything that is
    not a still data-URL image (a link, an animated GIF) or does not come out
    smaller is kept exactly as uploaded, and so is anything Pillow can't read."""
    if not avatar:
        return avatar
    match = _DATA_URL.match(avatar.strip())
    if not match:
        return avatar
    try:
        from io import BytesIO

        from PIL import Image, ImageOps

        raw = base64.b64decode(avatar.strip()[match.end():], validate=False)
        with Image.open(BytesIO(raw)) as img:
            if getattr(img, "is_animated", False):
                return avatar
            img = ImageOps.exif_transpose(img)        # phone photos: keep them upright
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
            img.thumbnail((AVATAR_MAX_SIDE, AVATAR_MAX_SIDE), Image.LANCZOS)
            out = BytesIO()
            img.save(out, format="WEBP", quality=AVATAR_WEBP_QUALITY, method=6)
    except Exception:  # noqa: BLE001 - an unreadable image is stored as before
        return avatar
    shrunk = "data:image/webp;base64," + base64.b64encode(out.getvalue()).decode("ascii")
    return shrunk if len(shrunk) < len(avatar) else avatar


def avatar_image(db, key: str) -> Optional[tuple[str, bytes]]:
    """(media type, image bytes) for a key from avatar_url, or None."""
    global _last_scan
    if not _KEY.match(key or ""):
        return None
    with _lock:
        data_url = _photos.get(key)
    if data_url is None:
        # Another worker made the link, or this one restarted: find the photo
        # among the users' current photos (rescanning at most once a minute,
        # so random keys cannot make every request scan the table).
        now = time.monotonic()
        with _lock:
            may_scan = now - _last_scan >= DB_RESCAN_SECONDS
            if may_scan:
                _last_scan = now
        if may_scan:
            from models_new import User

            for (avatar,) in db.query(User.avatar).filter(User.avatar.like("data:image/%")).yield_per(20):
                avatar_url(avatar)
            with _lock:
                data_url = _photos.get(key)
    if data_url is None:
        return None
    match = _DATA_URL.match(data_url)
    try:
        return match.group(1).lower(), base64.b64decode(data_url[match.end():], validate=False)
    except (ValueError, TypeError):
        return None
