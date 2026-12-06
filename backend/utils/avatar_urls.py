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
import os
import threading
import time
from collections import OrderedDict
from typing import Optional

AVATAR_PATH = "/api/avatars/"
_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,", re.IGNORECASE)
_KEY = re.compile(r"^[0-9a-f]{32}$")

# Photos kept in memory (each worker). Round 9 (BUG-B1-08): was 300 - with more
# photos than that, a cold worker's rescan evicted the very photo it was looking for.
MAX_CACHED = max(100, int(os.getenv("AVATAR_CACHE_MAX") or 1000))
MISS_REMEMBER_SECONDS = 10       # round 11: a key no user has is not looked up again for this long

_lock = threading.Lock()
_photos: "OrderedDict[str, str]" = OrderedDict()   # key -> data URL
_misses: dict = {}                                   # key -> monotonic time until which it is "not found"


def _key_of(data_url: str) -> str:
    return hashlib.blake2b(data_url.encode("utf-8"), digest_size=16).hexdigest()


def avatar_key_of(avatar: Optional[str]) -> Optional[str]:
    """users.avatar_key for a stored avatar value: the link key of an uploaded photo, else None."""
    value = (avatar or "").strip()
    return _key_of(value) if _DATA_URL.match(value) else None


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
        # Round 9 (SEC-B1-10): an old stored external / '//host' / other-path value is
        # never handed to browsers (it pinged that host for every viewer).
        return value if value.startswith(AVATAR_PATH) else None
    key = _key_of(value)
    _remember(key, value)
    return AVATAR_PATH + key


def user_avatar_url(user) -> Optional[str]:
    """The photo link for a User row, from users.avatar_key - never loads the deferred
    avatar column (round 11 follow-up). A key exists exactly when avatar holds an uploaded
    photo (kept in step on every write, backfilled by db_migrations.ensure_user_avatar_keys);
    anything else was never sent to browsers by avatar_url() (SEC-B1-10)."""
    key = getattr(user, "avatar_key", None) if user is not None else None
    return AVATAR_PATH + key if key and _KEY.match(key) else None


AVATAR_MAX_SIDE = 256            # px: the largest any screen shows a profile photo is ~52 px (x2 for sharp screens, with room)
AVATAR_WEBP_QUALITY = 85
# Round 11 (SEC-R11-B1-02): the byte check (3 MB) says nothing about the decoded size - a
# 20 KB PNG can declare 13000 x 13000 px and the decode / resize then takes ~1 GB. A profile
# photo never needs more than this (an 8000 x 5000 phone photo is 40 M px).
AVATAR_MAX_PIXELS = 40_000_000
AVATAR_MAX_PIXEL_SIDE = 10_000


class AvatarTooLarge(ValueError):
    """The uploaded photo's pixel size is beyond AVATAR_MAX_PIXELS (callers answer 400 -
    the original must NOT be stored and served as it was uploaded)."""


def shrink_avatar(avatar: Optional[str]) -> Optional[str]:
    """A newly uploaded profile photo, scaled down to AVATAR_MAX_SIDE px on
    its longer side and saved as WebP (keeps transparency). Only for profile
    photos (users.avatar), never for captured tool outputs. Anything that is
    not a still data-URL image (a link, an animated GIF) or does not come out
    smaller is kept exactly as uploaded, and so is anything Pillow can't read.
    Raises AvatarTooLarge for a picture with more than AVATAR_MAX_PIXELS pixels
    (checked from the header, before any pixel is decoded)."""
    if not avatar:
        return avatar
    match = _DATA_URL.match(avatar.strip())
    if not match:
        return avatar
    try:
        import warnings
        from io import BytesIO

        from PIL import Image, ImageOps

        raw = base64.b64decode(avatar.strip()[match.end():], validate=False)
        with warnings.catch_warnings():
            # Belt and braces: Pillow's own bomb warning (default threshold ~89 M px) becomes
            # an error here (-> AvatarTooLarge below) instead of a log line.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(BytesIO(raw))
        with img:
            # Image.open reads only the header: size is known, nothing is decoded yet.
            width, height = img.size
            if width * height > AVATAR_MAX_PIXELS or max(width, height) > AVATAR_MAX_PIXEL_SIDE:
                raise AvatarTooLarge(f"{width}x{height} px")
            if getattr(img, "is_animated", False):
                return avatar
            if img.format == "JPEG":
                # Decode big JPEGs at a reduced scale straight from the codec.
                img.draft(img.mode if img.mode in ("L", "RGB", "CMYK") else "RGB", (AVATAR_MAX_SIDE * 2, AVATAR_MAX_SIDE * 2))
            img.load()
            img = ImageOps.exif_transpose(img)        # phone photos: keep them upright
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
            img.thumbnail((AVATAR_MAX_SIDE, AVATAR_MAX_SIDE), Image.LANCZOS)
            out = BytesIO()
            img.save(out, format="WEBP", quality=AVATAR_WEBP_QUALITY, method=6)
    except AvatarTooLarge:
        raise
    except Exception as exc:  # noqa: BLE001 - an unreadable image is stored as before
        if "DecompressionBomb" in type(exc).__name__:  # DecompressionBombError / -Warning as error
            raise AvatarTooLarge(str(exc)) from exc
        return avatar
    shrunk = "data:image/webp;base64," + base64.b64encode(out.getvalue()).decode("ascii")
    return shrunk if len(shrunk) < len(avatar) else avatar


def avatar_image(db, key: str) -> Optional[tuple[str, bytes]]:
    """(media type, image bytes) for a key from avatar_url, or None.

    Round 11 (BUG-R11-B1-06 / SEC-R11-B1-10): a key this worker hadn't seen used to trigger a
    full scan of every user's photo, at most once a minute per worker - every other miss in
    that minute (the other worker after a deploy, a photo just uploaded there) answered 404,
    and anyone could keep the scan running with random keys. Now the photo is looked up by
    users.avatar_key (indexed, set whenever the photo is saved): one cheap query per new key,
    remembered afterwards; a key nobody has is remembered as missing for a few seconds."""
    if not _KEY.match(key or ""):
        return None
    with _lock:
        data_url = _photos.get(key)
        missed_until = _misses.get(key)
    if data_url is None:
        if missed_until is not None and missed_until > time.monotonic():
            return None
        from models_new import User

        row = db.query(User.avatar).filter(User.avatar_key == key).first()
        value = (row[0] or "").strip() if row else ""
        if value and _DATA_URL.match(value) and _key_of(value) == key:
            _remember(key, value)
            data_url = value
        else:
            with _lock:
                if len(_misses) > MAX_CACHED:
                    _misses.clear()
                _misses[key] = time.monotonic() + MISS_REMEMBER_SECONDS
    if data_url is None:
        return None
    match = _DATA_URL.match(data_url)
    try:
        return match.group(1).lower(), base64.b64decode(data_url[match.end():], validate=False)
    except (ValueError, TypeError):
        return None
