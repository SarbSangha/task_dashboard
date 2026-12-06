import base64
import hashlib
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

_DEV_FALLBACK_SECRET = "rmw-dev-tool-credential-key-change-me"


def _derive_fernet_key(raw_secret: str) -> bytes:
    digest = hashlib.sha256(raw_secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _fernet(key: str, name: str) -> Fernet:
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Invalid {name}. Use a Fernet key.") from exc


def _get_cipher() -> MultiFernet:
    """SEC-020 (round 10).

    Encrypts with TOOL_CREDENTIAL_ENCRYPTION_KEY when set, else a key derived from
    SECRET_KEY (unchanged from before, so stored credentials keep decrypting).
    Decrypts with that key AND every older key - TOOL_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS
    (comma-separated Fernet keys) and the SECRET_KEY-derived key - so the vault can be
    moved to a dedicated key (or the key rotated) without losing what is stored;
    reencrypt() re-encrypts a stored value with the new key.
    The hard-coded dev secret is refused in production.
    """
    ciphers = []
    configured_key = (os.getenv("TOOL_CREDENTIAL_ENCRYPTION_KEY") or "").strip()
    if configured_key:
        ciphers.append(_fernet(configured_key, "TOOL_CREDENTIAL_ENCRYPTION_KEY"))
    for previous in (os.getenv("TOOL_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS") or "").split(","):
        if previous.strip():
            ciphers.append(_fernet(previous.strip(), "TOOL_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS"))
    secret_key = (os.getenv("SECRET_KEY") or "").strip()
    if secret_key:
        ciphers.append(Fernet(_derive_fernet_key(secret_key)))
    if not ciphers:
        from auth import _is_production

        if _is_production():
            raise RuntimeError("Set TOOL_CREDENTIAL_ENCRYPTION_KEY (or SECRET_KEY) - the credential vault "
                               "refuses the built-in development key in production")
        ciphers.append(Fernet(_derive_fernet_key(_DEV_FALLBACK_SECRET)))
    return MultiFernet(ciphers)


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    normalized = (value or "").strip()
    if not normalized:
        return None
    return _get_cipher().encrypt(normalized.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return _get_cipher().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("Unable to decrypt stored credential. Check encryption key.") from exc


def reencrypt(value: Optional[str]) -> Optional[str]:
    """Re-encrypt one stored value with the current key (MultiFernet.rotate)."""
    if not value:
        return value
    return _get_cipher().rotate(value.encode("utf-8")).decode("utf-8")
