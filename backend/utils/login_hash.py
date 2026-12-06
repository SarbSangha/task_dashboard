"""Keyed hash of a tool account's login (PERF-008, round 10).

Balance pushes (Flow / Suno / Epidemic Sound) and the subscription routes find "the
company account whose login is X". That used to decrypt EVERY company credential of the
tool on every page load. ITPortalToolCredential.login_hash (indexed) now holds
HMAC(key, normalized login) - keyed, because a plain hash of an email address can be
reversed by guessing - and login_hash_kid says which key made it, so a key change is
detected and those rows are re-hashed (by decrypting once) instead of silently missed.
"""

import hashlib
import hmac
import os
from typing import Optional


def _key() -> bytes:
    secret = (os.getenv("TOOL_CREDENTIAL_ENCRYPTION_KEY") or os.getenv("SECRET_KEY") or "rmw-dev-login-hash").strip()
    return hashlib.sha256(f"rmw-login-hash:{secret}".encode("utf-8")).digest()


def current_kid() -> str:
    """Short id of the hashing key (not secret: a hash of the key, 8 hex chars)."""
    return hashlib.sha256(_key()).hexdigest()[:8]


def normalize_login(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def login_hash(login: Optional[str]) -> Optional[str]:
    normalized = normalize_login(login)
    if not normalized:
        return None
    return hmac.new(_key(), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def hash_from_encrypted(login_identifier_encrypted: Optional[str]) -> tuple:
    """(hash, kid) for a stored encrypted login; (None, None) if it can't be read."""
    if not login_identifier_encrypted:
        return None, None
    from utils.credential_crypto import decrypt_secret

    try:
        plain = decrypt_secret(login_identifier_encrypted)
    except RuntimeError:
        return None, None
    value = login_hash(plain)
    return (value, current_kid()) if value else (None, None)
