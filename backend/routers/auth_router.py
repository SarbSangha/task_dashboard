# routers/auth_router.py - Authentication endpoints
import asyncio
import hashlib
import json
import base64
import logging
import smtplib
import ssl
from utils.report_email import smtp_tls_context  # round 9 (SEC-B5-07)
from email.message import EmailMessage
import anyio
from anyio import from_thread
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, Cookie, Request, Header
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, or_, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from typing import Optional, List
from datetime import datetime, timedelta
from time import monotonic as _monotonic
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, validator
import os
import time
from urllib.parse import urlparse
from database_config import get_operational_db
from models_new import DepartmentDirectory, PendingPasswordChange, User, UserApprovalRequest, UserRole
from schemas import (
    UserCreate, 
    UserLoginExtended,
    UserResponse, 
    PasswordUpdate, 
    MessageResponse,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    AvatarUpload,
    ProfileUpdate
)
from auth import (
    get_password_hash, 
    authenticate_user, 
    create_session_fingerprint,
    create_session_token,
    resolve_session_user,
    verify_session_token,
    invalidate_session,
    persist_session_revocation,
    revoke_user_sessions,
    verify_password,
    create_reset_token,
    verify_reset_token,
    invalidate_reset_token,
    reset_token_matches_password,
    get_request_session_token,
    is_genuine_session_token,
)
from utils import cache as cache_utils
from utils import db_counters  # ARCH-006 (round 10): shared rate-limit counts without Redis
from utils.avatar_urls import AvatarTooLarge, avatar_url, shrink_avatar, user_avatar_url


def _own_avatar(value):
    """The caller's own photo: the stored data:image as is; an old external /
    '//host' value is dropped like everywhere else (round 9, SEC-B1-10)."""
    if value and value.strip().lower().startswith("data:image/"):
        return value
    return avatar_url(value)
from services.admin_workflow_service import (
    pending_password_change_for_request,
    push_admin_realtime_event,
    sanitize_request_payload,
)
from services.feature_access_service import feature_access_map, section_visibility_map
from services.role_service import replace_user_roles, user_role_names


KNOWN_DEPARTMENTS = (
    "CREATIVE",
    "CONTENT",
    "CONTENT CREATOR",
    "CRACK TEAM",
    "DIGITAL",
    "GEN AI",
    "INTERNAL BRANDS",
    "3D Visualizer",
)
from utils.cache import cache_response
from utils.permissions import get_current_user as _shared_get_current_user, has_any_role, require_admin

router = APIRouter(prefix="/api/auth", tags=["Authentication"])
logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_COMPANY_DOMAINS = (
    "@ritzmediaworld.com",
    "@ctm.co.in",
    "@rmwcreative.in",
    "@contenaissance.com",
)

_LOGIN_RATE_LIMIT_CACHE: dict[str, tuple[int, float]] = {}
_DUMMY_PASSWORD_HASH: Optional[str] = None


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _is_production_auth() -> bool:
    environment = (os.getenv("ENVIRONMENT") or "").strip().lower()
    render_flag = (os.getenv("RENDER") or "").strip().lower()
    return environment == "production" or render_flag in {"1", "true", "yes", "on"}


def _auth_requires_redis() -> bool:
    raw = (os.getenv("AUTH_REQUIRE_REDIS") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    return _is_production_auth()


# Round 11 (SEC-R11-B1-09, ARCH-006 regression): login / register / forgot-password are
# plain `def` handlers, so each already holds one token of anyio's default thread limiter
# (40). From there they hop back to the loop (from_thread.run) and the limiter helpers
# awaited run_in_threadpool(db_counters.*) - a SECOND token of the SAME limiter. With 40
# such requests at once every token was held by a handler waiting for a token: the worker
# hung for good. The database counters now run on their own small limiter.
_COUNTER_LIMITER = anyio.CapacityLimiter(max(2, _int_env("AUTH_COUNTER_THREADS", 8)))


# Round 11 (PERF-R11-B1-07): a counter call that can't get a database connection quickly is
# abandoned (the request falls back to this worker's memory count) instead of waiting the
# whole pool timeout per call; the thread finishes or fails on its own.
_COUNTER_TIMEOUT_SECONDS = max(0.2, float(os.getenv("AUTH_COUNTER_TIMEOUT_SECONDS") or 1.5))


async def _counter_call(fn, *args):
    with anyio.fail_after(_COUNTER_TIMEOUT_SECONDS):
        return await anyio.to_thread.run_sync(fn, *args, limiter=_COUNTER_LIMITER, abandon_on_cancel=True)


# Round 11 (REL-R11-A-01): INCR and EXPIRE were two round trips and the TTL was set only when
# the count was exactly 1 - one lost EXPIRE (Redis timeout, worker restart between the two
# awaits) left a counter that never expired: that email + IP, or the whole office IP, locked
# out of login for good. One atomic script now increments and sets the TTL whenever the key
# has none, which also repairs keys already stuck that way.
_INCR_WITH_TTL = """
local count = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""
_GET_WITH_TTL = """
local value = redis.call('GET', KEYS[1])
if value and redis.call('TTL', KEYS[1]) == -1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return value
"""


async def _redis_incr(redis_client, key: str, window_seconds: int) -> int:
    return int(await redis_client.eval(_INCR_WITH_TTL, 1, key, int(window_seconds)))


async def _redis_get(redis_client, key: str, window_seconds: int) -> int:
    return int(await redis_client.eval(_GET_WITH_TTL, 1, key, int(window_seconds)) or 0)


_LOGIN_RATE_LIMIT_ATTEMPTS = max(1, _int_env("LOGIN_RATE_LIMIT_ATTEMPTS", 5))
_LOGIN_RATE_LIMIT_WINDOW_SECONDS = max(10, _int_env("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 60))
_FORGOT_PASSWORD_RATE_LIMIT_ATTEMPTS = max(1, _int_env("FORGOT_PASSWORD_RATE_LIMIT_ATTEMPTS", 3))
_FORGOT_PASSWORD_RATE_LIMIT_WINDOW_SECONDS = max(60, _int_env("FORGOT_PASSWORD_RATE_LIMIT_WINDOW_SECONDS", 300))
_AUTH_RESPONSE_CACHE_TTL_SECONDS = max(0, _int_env("AUTH_RESPONSE_CACHE_TTL_SECONDS", 10))
_AUTH_RESPONSE_CACHE: dict[str, tuple[dict, float]] = {}


def _ascii_safe_text(value: object) -> str:
    return f"{value}".encode("ascii", "backslashreplace").decode("ascii")


def _log_exception(prefix: str, exc: Exception) -> None:
    logger.exception("%s: %s", prefix, _ascii_safe_text(exc))


def _safe_log(message: str) -> None:
    logger.info("%s", _ascii_safe_text(message))


def _cleanup_local_auth_caches() -> None:
    now = _monotonic()
    expired_login_keys = [
        key for key, (_attempts, expires_at) in _LOGIN_RATE_LIMIT_CACHE.items()
        if expires_at <= now
    ]
    for key in expired_login_keys:
        _LOGIN_RATE_LIMIT_CACHE.pop(key, None)

    expired_auth_keys = [
        key for key, (_value, expires_at) in _AUTH_RESPONSE_CACHE.items()
        if expires_at <= now
    ]
    for key in expired_auth_keys:
        _AUTH_RESPONSE_CACHE.pop(key, None)


def _fake_password_verify_for_timing(password: str) -> None:
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = get_password_hash("rmw-auth-dummy-password")
    verify_password(password, _DUMMY_PASSWORD_HASH)


def _request_ip(request: Request) -> str:
    """Client IP for rate limiting (SEC-018). The LEFT-most X-Forwarded-For
    entry is whatever the client sent, so rotating it reset every limit.
    Each proxy APPENDS the address it received the request from, so the
    entry TRUSTED_PROXY_HOPS from the right is the real client (1 = one proxy
    in front, e.g. Render's or nginx's). With no header, the socket peer."""
    peer = request.client.host if request.client else "unknown"
    # Round 9 (SEC-B6-25): X-Forwarded-For is honoured only when the request really
    # came through a proxy (loopback / private peer, or TRUSTED_PROXY_IPS). A client
    # reaching uvicorn's port directly set the header itself and reset the limit.
    if not _is_trusted_proxy(peer):
        return peer
    hops = max(1, _int_env_auth("TRUSTED_PROXY_HOPS", 1))
    entries = [e.strip() for e in (request.headers.get("x-forwarded-for") or "").split(",") if e.strip()]
    if len(entries) >= hops:
        return entries[-hops]
    return peer


def _is_trusted_proxy(peer: str) -> bool:
    import ipaddress

    configured = {item.strip() for item in (os.getenv("TRUSTED_PROXY_IPS") or "").split(",") if item.strip()}
    if peer in configured:
        return True
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer in ("testclient", "localhost")  # TestClient / local tooling
    return ip.is_loopback or ip.is_private


def _int_env_auth(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _login_email_rate_limit_key(email: str) -> str:
    """Per-account limit that no IP rotation can reset (SEC-018)."""
    digest = hashlib.sha256(f"{email or ''}".strip().lower().encode("utf-8")).hexdigest()[:24]
    return f"auth:login-rate-email:{digest}"


def _login_rate_limit_key(email: str, request: Request) -> str:
    normalized = f"{email or ''}".strip().lower()
    raw_key = f"{_request_ip(request)}:{normalized}"
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    return f"auth:login-rate:{digest}"


def _forgot_password_rate_limit_key(email: str, request: Request) -> str:
    normalized = f"{email or ''}".strip().lower()
    raw_key = f"forgot:{_request_ip(request)}:{normalized}"
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
    return f"auth:forgot-password-rate:{digest}"


async def _check_simple_rate_limit(
    key: str,
    *,
    attempts_limit: int,
    window_seconds: int,
    local_cache: dict[str, tuple[int, float]],
    message: str,
) -> None:
    redis_client = cache_utils.redis_client
    if redis_client is not None:
        try:
            attempts = await _redis_incr(redis_client, key, window_seconds)
            if attempts > attempts_limit:
                raise HTTPException(status_code=429, detail=message)
            return
        except HTTPException:
            raise
        except Exception as exc:
            _safe_log(f"Rate-limit Redis error for key_prefix={key.split(':', 2)[:2]}: {exc}")
            if _auth_requires_redis():
                raise HTTPException(status_code=503, detail="Authentication rate limiter unavailable")

    if _auth_requires_redis():
        raise HTTPException(status_code=503, detail="Authentication rate limiter unavailable")

    # ARCH-006 (round 10): without Redis, count in the database so every worker shares one
    # count (per-worker memory made each limit N-workers times looser and reset on restart).
    try:
        attempts = await _counter_call(db_counters.bump, key, window_seconds)
    except Exception as exc:  # noqa: BLE001 - database trouble must not lock people out
        _safe_log(f"Rate-limit DB counter unavailable ({exc.__class__.__name__}); using this worker's count")
    else:
        if attempts > attempts_limit:
            raise HTTPException(status_code=429, detail=message)
        return

    now = _monotonic()
    attempts, expires_at = local_cache.get(key, (0, now + window_seconds))
    if expires_at <= now:
        attempts = 0
        expires_at = now + window_seconds
    attempts += 1
    local_cache[key] = (attempts, expires_at)
    if attempts > attempts_limit:
        raise HTTPException(status_code=429, detail=message)


def _login_ip_failure_key(request: Request) -> str:
    """Failed logins from one client IP, across every email (SEC-018 password spraying)."""
    digest = hashlib.sha256(_request_ip(request).encode("utf-8")).hexdigest()[:24]
    return f"auth:login-fail-ip:{digest}"


async def _read_counter(key: str, window_seconds: int = 900) -> int:
    redis_client = cache_utils.redis_client
    if redis_client is not None:
        try:
            return await _redis_get(redis_client, key, window_seconds)
        except Exception as exc:  # noqa: BLE001 - fall back to this worker's count
            _safe_log(f"Login counter Redis read error: {exc.__class__.__name__}")
    else:
        try:  # ARCH-006 (round 10): the shared database count when there is no Redis
            return await _counter_call(db_counters.read, key)
        except Exception as exc:  # noqa: BLE001
            _safe_log(f"Login counter DB read error: {exc.__class__.__name__}")
    attempts, expires_at = _LOGIN_RATE_LIMIT_CACHE.get(key, (0, 0.0))
    return attempts if expires_at > _monotonic() else 0


async def _bump_counter(key: str, window_seconds: int) -> None:
    redis_client = cache_utils.redis_client
    if redis_client is not None:
        try:
            await _redis_incr(redis_client, key, window_seconds)
            return
        except Exception as exc:  # noqa: BLE001
            _safe_log(f"Login counter Redis write error: {exc.__class__.__name__}")
    else:
        try:  # ARCH-006 (round 10): the shared database count when there is no Redis
            await _counter_call(db_counters.bump, key, window_seconds)
            return
        except Exception as exc:  # noqa: BLE001
            _safe_log(f"Login counter DB write error: {exc.__class__.__name__}")
    now = _monotonic()
    attempts, expires_at = _LOGIN_RATE_LIMIT_CACHE.get(key, (0, now + window_seconds))
    if expires_at <= now:
        attempts, expires_at = 0, now + window_seconds
    _LOGIN_RATE_LIMIT_CACHE[key] = (attempts + 1, expires_at)


def _login_ip_failure_limits(request: Optional[Request] = None) -> tuple[int, int]:
    limit = max(5, _int_env_auth("LOGIN_IP_FAILURE_LIMIT", 30))
    if request is not None and _is_trusted_login_ip(_request_ip(request)):
        # Round 11 (ARCH-R11-02): the office's own egress IP(s) carry every employee's typos.
        limit = max(limit, _int_env_auth("LOGIN_TRUSTED_IP_FAILURE_LIMIT", 300))
    return limit, max(60, _int_env_auth("LOGIN_IP_FAILURE_WINDOW_SECONDS", 900))


def _is_trusted_login_ip(ip: str) -> bool:
    """LOGIN_TRUSTED_IPS: comma-separated addresses / CIDR ranges (the office's public IPs)."""
    import ipaddress

    raw = (os.getenv("LOGIN_TRUSTED_IPS") or "").strip()
    if not raw:
        return False
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


# Kept for compatibility (LoginRateState.slowdown); SEC-NEW-01 restored the hard 429 block
# for a network over its failed-login limit, and login no longer sleeps (REL-NEW-01).
_LOGIN_IP_BLOCKED_SLOWDOWN_SECONDS = max(0.0, float(os.getenv("LOGIN_IP_BLOCKED_SLOWDOWN_SECONDS") or 3))


def _login_account_failure_limits() -> tuple[int, int, float]:
    return (max(3, _int_env_auth("LOGIN_ACCOUNT_FAILURE_LIMIT", 10)),
            max(60, _int_env_auth("LOGIN_ACCOUNT_FAILURE_WINDOW_SECONDS", 900)),
            float(os.getenv("LOGIN_ACCOUNT_SLOWDOWN_SECONDS") or 2))


class LoginRateState:
    """What _check_login_rate_limit decided: `ip_blocked` = this network has too many
    failed logins, so the attempt is refused with 429 before the password is checked.
    `slowdown` is kept for callers/tests that read it, but login no longer sleeps on it
    (REL-NEW-01: time.sleep in the handler tied up the shared threadpool)."""

    __slots__ = ("slowdown", "ip_blocked")

    def __init__(self, slowdown: float = 0.0, ip_blocked: bool = False):
        self.slowdown = slowdown
        self.ip_blocked = ip_blocked

    def __bool__(self):  # older callers treated the result as the slowdown number
        return bool(self.slowdown)


async def _check_login_rate_limit(email: str, request: Request) -> "LoginRateState":
    """Returns how long to slow this attempt down and whether this network is over its failed-
    login limit; raises 429 only for the per IP + email attempt limit.

    Fix-verify NEW (round 7): the per-account counter used to count EVERY attempt
    before the password was checked, so 21 wrong passwords from anywhere locked
    any employee (admins too) out for an hour. Now:
      - this IP + this email: attempts (5/min) - only ever blocks the sender;
      - this IP, any email: FAILED logins (30 / 15 min; LOGIN_TRUSTED_IPS get
        LOGIN_TRUSTED_IP_FAILURE_LIMIT) -> ip_blocked is set and the login handler
        refuses the attempt with 429 BEFORE the password check (SEC-018/SEC-NEW-01
        spraying guard). Office NAT lockouts (ARCH-R11-02) are handled by listing the
        office egress IPs in LOGIN_TRUSTED_IPS, which raises this limit;
      - this account, any IP: FAILED logins over 10 / 15 min only SLOW each further
        attempt down (2 s) - brute force stays slow, the real user still gets in.
    """
    _cleanup_local_auth_caches()
    attempt_key = _login_rate_limit_key(email, request)
    ip_key, account_key = _login_ip_failure_key(request), _login_email_rate_limit_key(email)
    ip_limit, ip_window = _login_ip_failure_limits(request)
    account_limit, account_window, slowdown = _login_account_failure_limits()

    counts = None
    if cache_utils.redis_client is None and not _auth_requires_redis():
        # Round 11 (PERF-R11-B1-07): the attempt bump and both failure reads in ONE DB session.
        try:
            attempts, reads = await _counter_call(db_counters.bump_and_read, attempt_key,
                                                  _LOGIN_RATE_LIMIT_WINDOW_SECONDS, [ip_key, account_key])
        except Exception as exc:  # noqa: BLE001 - database trouble must not lock people out
            _safe_log(f"Rate-limit DB counter unavailable ({exc.__class__.__name__}); using this worker's count")
        else:
            if attempts > _LOGIN_RATE_LIMIT_ATTEMPTS:
                raise HTTPException(status_code=429, detail="Too many login attempts. Please try again shortly.")
            counts = (reads[ip_key], reads[account_key])
    if counts is None:
        await _check_simple_rate_limit(
            attempt_key,
            attempts_limit=_LOGIN_RATE_LIMIT_ATTEMPTS,
            window_seconds=_LOGIN_RATE_LIMIT_WINDOW_SECONDS,
            local_cache=_LOGIN_RATE_LIMIT_CACHE,
            message="Too many login attempts. Please try again shortly.",
        )
        counts = (await _read_counter(ip_key, ip_window), await _read_counter(account_key, account_window))

    state = LoginRateState()
    if counts[0] >= ip_limit:
        state.ip_blocked = True
        state.slowdown = max(state.slowdown, _LOGIN_IP_BLOCKED_SLOWDOWN_SECONDS)
    if counts[1] >= account_limit:
        state.slowdown = max(state.slowdown, max(0.0, slowdown))
    return state


async def _record_login_failure(email: str, request: Request) -> None:
    _, ip_window = _login_ip_failure_limits(request)
    _, account_window, _ = _login_account_failure_limits()
    ip_key, account_key = _login_ip_failure_key(request), _login_email_rate_limit_key(email)
    if cache_utils.redis_client is None and not _auth_requires_redis():
        try:  # Round 11 (PERF-R11-B1-07): both bumps in one DB session
            await _counter_call(db_counters.bump_many, [(ip_key, ip_window), (account_key, account_window)])
            return
        except Exception as exc:  # noqa: BLE001
            _safe_log(f"Login counter DB write error: {exc.__class__.__name__}")
    await _bump_counter(ip_key, ip_window)
    await _bump_counter(account_key, account_window)


def _login_refusal(state) -> HTTPException:
    """A wrong password (or unknown email): 401, or 429 when this network is over its limit."""
    if getattr(state, "ip_blocked", False):
        return HTTPException(status_code=429, detail="Too many failed logins from this network. Please try again later.")
    return HTTPException(status_code=401, detail="Invalid email or password")


async def _check_forgot_password_rate_limit(email: str, request: Request) -> None:
    _cleanup_local_auth_caches()
    await _check_simple_rate_limit(
        _forgot_password_rate_limit_key(email, request),
        attempts_limit=_FORGOT_PASSWORD_RATE_LIMIT_ATTEMPTS,
        window_seconds=_FORGOT_PASSWORD_RATE_LIMIT_WINDOW_SECONDS,
        local_cache=_LOGIN_RATE_LIMIT_CACHE,
        message="Too many password reset requests. Please try again later.",
    )


_REGISTER_RATE_LIMIT_ATTEMPTS = max(1, _int_env("REGISTER_RATE_LIMIT_ATTEMPTS", 20))
_REGISTER_RATE_LIMIT_WINDOW_SECONDS = max(60, _int_env("REGISTER_RATE_LIMIT_WINDOW_SECONDS", 3600))


async def _check_register_rate_limit(request: Request) -> None:
    """Round 9 (PERF-B1-09): sign-ups per client IP (default 20 / hour)."""
    _cleanup_local_auth_caches()
    digest = hashlib.sha256(_request_ip(request).encode("utf-8")).hexdigest()[:24]
    await _check_simple_rate_limit(
        f"auth:register-rate:{digest}",
        attempts_limit=_REGISTER_RATE_LIMIT_ATTEMPTS,
        window_seconds=_REGISTER_RATE_LIMIT_WINDOW_SECONDS,
        local_cache=_LOGIN_RATE_LIMIT_CACHE,
        message="Too many sign-up attempts from this network. Please try again later.",
    )


async def _clear_login_rate_limit(email: str, request: Request) -> None:
    key = _login_rate_limit_key(email, request)
    email_key = _login_email_rate_limit_key(email)
    _LOGIN_RATE_LIMIT_CACHE.pop(key, None)
    _LOGIN_RATE_LIMIT_CACHE.pop(email_key, None)
    if cache_utils.redis_client is None:
        # Round 11 (SEC-R11-B1-04): without Redis the counts live in the database; a correct
        # login now clears them there too (it only cleared this worker's memory before).
        try:
            await _counter_call(db_counters.clear, key, email_key)
        except Exception as exc:  # noqa: BLE001
            _safe_log(f"Login rate-limit DB cleanup error: {exc.__class__.__name__}")
        return
    try:
        await cache_utils.redis_client.delete(key, email_key)
    except Exception as exc:
        _safe_log(f"Login rate-limit Redis cleanup error: {exc}")


def _auth_cache_key(token: str, suffix: str = "user") -> str:
    digest = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:32]
    return f"auth:session-response:{suffix}:{digest}"


async def _get_auth_response_cache(token: str, suffix: str = "user") -> Optional[dict]:
    if _AUTH_RESPONSE_CACHE_TTL_SECONDS <= 0:
        return None
    key = _auth_cache_key(token, suffix)
    client = cache_utils._client()   # round 11 (REL-R11-A-02): skipped while the breaker is open
    if client is not None:
        try:
            cached = await asyncio.wait_for(client.get(key), timeout=cache_utils.READ_TIMEOUT_SECONDS)
            cache_utils._ok()
            return json.loads(cached) if cached else None
        except Exception as exc:
            cache_utils._failed(exc, "auth response read")
            _safe_log(f"Auth response cache read error: {exc}")

    cached_entry = _AUTH_RESPONSE_CACHE.get(key)
    if not cached_entry:
        return None
    cached_value, expires_at = cached_entry
    if expires_at <= _monotonic():
        _AUTH_RESPONSE_CACHE.pop(key, None)
        return None
    return cached_value


async def _set_auth_response_cache(token: str, value: dict, suffix: str = "user") -> None:
    if _AUTH_RESPONSE_CACHE_TTL_SECONDS <= 0:
        return
    key = _auth_cache_key(token, suffix)
    client = cache_utils._client()   # round 11 (REL-R11-A-02)
    if client is not None:
        try:
            await client.setex(
                key,
                _AUTH_RESPONSE_CACHE_TTL_SECONDS,
                json.dumps(value, default=str),
            )
            cache_utils._ok()
            return
        except Exception as exc:
            cache_utils._failed(exc, "auth response write")
            _safe_log(f"Auth response cache write error: {exc}")
    _AUTH_RESPONSE_CACHE[key] = (value, _monotonic() + _AUTH_RESPONSE_CACHE_TTL_SECONDS)


async def _clear_auth_response_cache(token: Optional[str]) -> None:
    normalized_token = (token or "").strip()
    if not normalized_token:
        return
    keys = [_auth_cache_key(normalized_token, "user"), _auth_cache_key(normalized_token, "avatar")]
    for key in keys:
        _AUTH_RESPONSE_CACHE.pop(key, None)
    if cache_utils.redis_client is None:
        return
    try:
        await cache_utils.redis_client.delete(*keys)
    except Exception as exc:
        _safe_log(f"Auth response cache cleanup error: {exc}")

def _allowed_company_domains() -> tuple[str, ...]:
    raw = (os.getenv("ALLOWED_COMPANY_EMAIL_DOMAINS") or "").strip()
    if not raw:
        return DEFAULT_ALLOWED_COMPANY_DOMAINS
    domains = []
    for part in raw.split(","):
        value = part.strip().lower()
        if not value:
            continue
        if not value.startswith("@"):
            value = f"@{value}"
        domains.append(value)
    return tuple(domains) if domains else DEFAULT_ALLOWED_COMPANY_DOMAINS


def _is_allowed_company_email(email: Optional[str]) -> bool:
    value = (email or "").strip().lower()
    if "@" not in value:
        return False
    return any(value.endswith(domain) for domain in _allowed_company_domains())


def apply_profile_update(db: Session, user: User, data: dict) -> None:
    """Round 9 (SEC-B1-02): apply an approved profile-change request. The email was
    written verbatim - mixed case / spaces made a second account for the same
    address possible (login lower-cases), an exact duplicate 500'd, and the
    company-domain rule signup enforces was skipped. Now: trimmed + lower-cased,
    company domain only, and no other live account may use it (any case)."""
    data = data or {}
    if data.get("email") is not None:
        email = f"{data.get('email') or ''}".strip().lower()
        if not email or not _is_allowed_company_email(email):
            raise HTTPException(status_code=400, detail="The new email must be a company email address")
        from services.role_service import is_reserved_super_admin_email  # round 9 (SEC-B1-03)

        if is_reserved_super_admin_email(email, user.id, db):
            raise HTTPException(status_code=400, detail="That email address is reserved")
        clash = (
            db.query(User.id)
            .filter(func.lower(func.trim(User.email)) == email, User.id != user.id, User.is_deleted == False)  # noqa: E712
            .first()
        )
        if clash:
            raise HTTPException(status_code=409, detail="Another account already uses this email address")
        user.email = email
    user.name = data.get("name", user.name)
    user.employee_id = data.get("employee_id", user.employee_id)
    user.position = data.get("position", user.position)
    user.department = data.get("department", user.department)


def _department_map_from_sources(db: Session) -> dict[str, str]:
    dept_map: dict[str, str] = {}

    managed_departments = (
        db.query(DepartmentDirectory.name)
        .filter(DepartmentDirectory.is_active == True)
        .order_by(DepartmentDirectory.name.asc())
        .all()
    )
    for row in managed_departments:
        department_value = f"{row[0] or ''}".strip()
        if department_value:
            dept_map.setdefault(department_value.lower(), department_value)

    user_departments = (
        db.query(User.department)
        .distinct()
        .filter(
            User.is_active == True,
            User.is_deleted == False,
            User.department != None,
        )
        .all()
    )
    for row in user_departments:
        department_value = f"{row[0] or ''}".strip()
        if department_value:
            dept_map.setdefault(department_value.lower(), department_value)

    for department_value in KNOWN_DEPARTMENTS:
        normalized_department = f"{department_value or ''}".strip()
        if normalized_department:
            dept_map.setdefault(normalized_department.lower(), normalized_department)

    return dept_map


def _serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "employeeId": user.employee_id,
        "position": user.position,
        "department": user.department,
        # avatar_key set = an uploaded photo (sent separately) - don't load the deferred column.
        "avatar": None if user.avatar_key or _is_base64_avatar(user.avatar) else user.avatar,
        "roles": sorted(user_role_names(user)),
        "isAdmin": user.is_admin,
        "lastLogin": user.last_login.isoformat() if user.last_login else None,
        # Deny-by-default sidebar sections (RMW Data, Buffer). The sidebar
        # reads this to decide what to render; the matching endpoints are
        # gated server-side by FeatureChecker, so this is a UI hint, not the
        # enforcement. Rides the /me response cache
        # (AUTH_RESPONSE_CACHE_TTL_SECONDS, 10s by default), which is why an
        # admin's grant shows up for the user within seconds.
        "featureAccess": feature_access_map(user),
        # Default-visible sections an admin hid for this user (False = hidden).
        "sectionVisibility": section_visibility_map(user),
    }


def _is_base64_avatar(value: Optional[str]) -> bool:
    return bool(value and value.lower().startswith("data:"))


def _normalize_avatar(avatar: Optional[str]) -> Optional[str]:
    value = (avatar or "").strip()
    if not value:
        return None
    allowed_data_prefixes = (
        "data:image/jpeg;",
        "data:image/jpg;",
        "data:image/png;",
        "data:image/webp;",
        "data:image/gif;",
    )
    if value.lower().startswith(allowed_data_prefixes):
        return value
    # Round 9 (SEC-B1-10): no external / protocol-relative / same-origin URLs - every
    # colleague who saw the avatar made a request to it (tracking, or a same-origin GET).
    return None


def _is_current_avatar_link(value: Optional[str], current_avatar: Optional[str]) -> bool:
    """The dashboard re-sending the link it was given for the user's current photo."""
    from utils.avatar_urls import AVATAR_PATH, _key_of

    value = (value or "").strip()
    current = (current_avatar or "").strip()
    return bool(value.startswith(AVATAR_PATH) and current.startswith("data:image/")
                and value[len(AVATAR_PATH):] == _key_of(current))


def _avatar_size_bytes(avatar: str) -> int:
    if not avatar.startswith("data:image/") or "," not in avatar:
        return len(avatar.encode("utf-8"))
    encoded = avatar.split(",", 1)[1].strip()
    try:
        return len(base64.b64decode(encoded, validate=True))
    except Exception:
        return len(encoded.encode("utf-8"))


def _is_truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _frontend_reset_password_url(token: str) -> str:
    configured = (
        os.getenv("PASSWORD_RESET_URL")
        or os.getenv("RESET_PASSWORD_URL")
        or ""
    ).strip()
    if configured:
        separator = "&" if "?" in configured else "?"
        return f"{configured}{separator}token={token}"

    frontend_url = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    if frontend_url:
        return f"{frontend_url}/reset-password?token={token}"

    # Never email a localhost link from production (BUG-006): a missing
    # FRONTEND_URL there is a config error, not a reason to send a dead link.
    environment = (os.getenv("ENVIRONMENT") or "").strip().lower()
    if environment == "production" or (os.getenv("RENDER") or "").strip().lower() in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=500, detail="Password reset is not configured (FRONTEND_URL is not set).")
    return f"http://localhost:5173/reset-password?token={token}"


def _send_password_reset_email(recipient_email: str, reset_link: str) -> bool:
    smtp_host = (os.getenv("SMTP_HOST") or "").strip()
    smtp_username = (os.getenv("SMTP_USERNAME") or os.getenv("SMTP_USER") or "").strip()
    smtp_password = (os.getenv("SMTP_PASSWORD") or "").strip()
    sender = (os.getenv("PASSWORD_RESET_FROM_EMAIL") or os.getenv("SMTP_FROM_EMAIL") or smtp_username).strip()
    if not smtp_host or not sender:
        return False

    smtp_port = _int_env("SMTP_PORT", 587)
    use_ssl = _is_truthy(os.getenv("SMTP_USE_SSL"))
    use_tls = _is_truthy(os.getenv("SMTP_USE_TLS")) or not use_ssl

    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient_email
    message["Subject"] = "Reset your RMW Task System password"
    message.set_content(
        "\n".join(
            [
                "We received a request to reset your RMW Task System password.",
                "",
                f"Reset your password here: {reset_link}",
                "",
                "This link expires in 1 hour. If you did not request this, you can ignore this email.",
            ]
        )
    )

    try:
        if use_ssl:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10, context=smtp_tls_context()) as smtp:  # round 9 (SEC-B5-07)
                if smtp_username and smtp_password:
                    smtp.login(smtp_username, smtp_password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as smtp:
                if use_tls:
                    smtp.starttls(context=smtp_tls_context())
                if smtp_username and smtp_password:
                    smtp.login(smtp_username, smtp_password)
                smtp.send_message(message)
        return True
    except Exception as exc:
        recipient_fingerprint = hashlib.sha256(recipient_email.encode("utf-8")).hexdigest()[:12]
        _safe_log(f"Password reset email delivery failed fingerprint={recipient_fingerprint}: {exc}")
        return False


def _resolve_cookie_policy(request: Optional[Request] = None) -> tuple[bool, str]:
    is_production = (os.getenv("ENVIRONMENT", "").strip().lower() == "production")
    configured_samesite = (os.getenv("COOKIE_SAMESITE", "").strip().lower() or None)
    cookie_secure = _is_truthy(os.getenv("COOKIE_SECURE")) or is_production

    request_scheme = ""
    request_host = ""
    origin_host = ""
    origin_scheme = ""

    if request is not None:
        request_scheme = (
            request.headers.get("x-forwarded-proto")
            or request.headers.get("x-forwarded-protocol")
            or request.url.scheme
            or ""
        ).split(",")[0].strip().lower()
        request_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip().lower()
        origin = (request.headers.get("origin") or "").strip()
        if origin:
            parsed_origin = urlparse(origin)
            origin_host = (parsed_origin.netloc or "").strip().lower()
            origin_scheme = (parsed_origin.scheme or "").strip().lower()

    is_cross_site = bool(origin_host and request_host and origin_host != request_host)
    if request_scheme == "https" or origin_scheme == "https":
        cookie_secure = True

    cookie_samesite = configured_samesite or ("none" if (cookie_secure and is_cross_site) else "lax")
    if cookie_samesite not in {"lax", "strict", "none"}:
        cookie_samesite = "none" if (cookie_secure and is_cross_site) else "lax"
    if cookie_samesite == "none" and not cookie_secure:
        cookie_secure = True

    return cookie_secure, cookie_samesite

class UserRegister(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8)  # round 9 (SEC-B1-07): one policy - 8
    name: str = Field(..., min_length=2)
    position: str = Field(default=None)
    department: str = Field(default=None)
    roles: Optional[List[str]] = None


class ApprovalDecision(BaseModel):
    notes: Optional[str] = None
    approve: bool = True


class ProfileChangeRequestPayload(BaseModel):
    name: str = Field(..., min_length=2)
    email: EmailStr
    employee_id: Optional[str] = None
    position: Optional[str] = None
    department: Optional[str] = None


class PasswordChangeRequestPayload(BaseModel):
    # Round 9 (SEC-B1-07): a borrowed / stolen session could queue a password change
    # for admin approval without knowing the password (PUT /password already asks).
    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=8)
    confirm_password: str = Field(..., min_length=8)

    @validator("confirm_password")
    def passwords_must_match(cls, value: str, values: dict) -> str:
        if value != values.get("new_password"):
            raise ValueError("Passwords do not match")
        return value

# ==================== HELPER FUNCTIONS ====================
# ARCH-008: this was a line-for-line copy of utils.permissions.get_current_user.
# Kept as a name (many routers import it from here) but it IS the shared one,
# so FastAPI resolves the session once per request whichever name a route uses.
get_current_user = _shared_get_current_user


def ensure_admin(current_user: User):
    if not has_any_role(current_user, {"admin"}):
        raise HTTPException(status_code=403, detail="Admin access required")


def generate_employee_id(db: Session) -> str:
    year = datetime.utcnow().year
    prefix = f"EMP-{year}-"
    existing_ids = [
        row[0]
        for row in db.query(User.employee_id)
        .filter(User.employee_id.like(f"{prefix}%"))
        .all()
        if row[0]
    ]

    next_sequence = 1
    for employee_id in existing_ids:
        suffix = employee_id.removeprefix(prefix)
        if not suffix.isdigit():
            continue
        next_sequence = max(next_sequence, int(suffix) + 1)

    while True:
        candidate = f"{prefix}{next_sequence:04d}"
        exists = db.query(User.id).filter(User.employee_id == candidate).first()
        if not exists:
            return candidate
        next_sequence += 1


def _lock_employee_id_generation(db: Session) -> None:
    if db.bind and db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('rmw_employee_id_generation'))"))


def _archive_deleted_user_identity(existing_user: User) -> None:
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    existing_user.email = f"deleted+{existing_user.id}.{timestamp}@archived.local"
    if existing_user.employee_id:
        existing_user.employee_id = f"{existing_user.employee_id}-DEL-{existing_user.id}-{timestamp}"


def _latest_user_request_by_type(db: Session, user_id: int, request_type: str) -> Optional[UserApprovalRequest]:
    return (
        db.query(UserApprovalRequest)
        .filter(
            UserApprovalRequest.user_id == user_id,
            UserApprovalRequest.request_type == request_type,
        )
        .order_by(UserApprovalRequest.created_at.desc())
        .first()
    )


def _create_password_change_request(db: Session, current_user: User, new_password: str) -> UserApprovalRequest:
    existing_pending = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.user_id == current_user.id,
        UserApprovalRequest.request_type == "password_change",
        UserApprovalRequest.status == "pending",
    ).first()
    if existing_pending:
        raise HTTPException(status_code=400, detail="A password change request is already pending approval")

    if verify_password(new_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="New password must be different from your current password")

    now = datetime.utcnow()
    password_hash = get_password_hash(new_password)
    try:
        request_row = UserApprovalRequest(
            user_id=current_user.id,
            request_type="password_change",
            status="pending",
            payload_json={
                "summary": "Secure password change request",
                "hasPasswordUpdate": True,
            },
            created_at=now,
        )
        db.add(request_row)
        db.flush()
        db.add(
            PendingPasswordChange(
                approval_request_id=request_row.id,
                user_id=current_user.id,
                password_hash=password_hash,
                status="pending",
                created_at=now,
                expires_at=now + timedelta(days=_int_env("PASSWORD_CHANGE_APPROVAL_EXPIRES_DAYS", 7)),
            )
        )
        db.commit()
        db.refresh(request_row)
    except SQLAlchemyError:
        db.rollback()
        raise

    push_admin_realtime_event(
        db,
        "admin_request_created",
        "New Password Change Request",
        f"{current_user.name} requested a password change.",
        {
            "requestType": "password_change",
            "requestId": request_row.id,
            "userId": current_user.id,
            "userEmail": current_user.email,
            "userName": current_user.name,
        },
    )
    return request_row


# ==================== AUTH ENDPOINTS ====================
# ==================== REGISTER ====================
@router.post("/register")
def register(
    user_data: UserRegister,
    request: Request,
    db: Session = Depends(get_operational_db)
):
    """Register a new user"""
    # Round 9 (PERF-B1-09): public endpoint - rate-limited per client IP before any
    # bcrypt or database work (it used to cost ~1 s CPU + a held DB connection per call).
    from_thread.run(_check_register_rate_limit, request)
    try:
        _safe_log(f"\nREGISTRATION ATTEMPT: {user_data.email}")

        if not _is_allowed_company_email(user_data.email):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Only company email addresses are allowed. "
                    "Use one of: @ritzmediaworld.com, @ctm.co.in, "
                    "@rmwcreative.in, @contenaissance.com"
                ),
            )
        
        normalized_email = user_data.email.strip().lower()
        user_data.email = normalized_email
        from services.role_service import is_reserved_super_admin_email  # round 9 (SEC-B1-03)

        if is_reserved_super_admin_email(normalized_email, None, db):
            raise HTTPException(status_code=400, detail="That email address is reserved")
        # Hash first (~1 s of CPU): no pooled DB connection is held while it runs.
        hashed_password = get_password_hash(user_data.password)

        # Check if user exists
        existing_user = db.query(User).filter(
            func.lower(func.trim(User.email)) == user_data.email
        ).first()
        
        if existing_user:
            if not existing_user.is_deleted:
                raise HTTPException(
                    status_code=400,
                    detail="Email already registered"
                )
            _safe_log(f"Re-registering deleted account with fresh identity: {existing_user.email}")
            stale_pending_rows = db.query(UserApprovalRequest).filter(
                UserApprovalRequest.user_id == existing_user.id,
                UserApprovalRequest.status == "pending",
            ).all()
            for row in stale_pending_rows:
                row.status = "rejected"
                row.reviewed_at = datetime.utcnow()
                row.review_notes = "Superseded by a newer signup registration."
            _archive_deleted_user_identity(existing_user)
            db.flush()

        _lock_employee_id_generation(db)

        # Create user
        # Round 9 (SEC-B1-05): self-signup grants NO roles. Only admin-level roles
        # used to be stripped, so an API caller could ask for hod/spoc/faculty and
        # the approving admin never saw it (the dashboard never sends roles and
        # the approval panel doesn't show them). An admin assigns roles after approval.
        requested_roles = []
        new_user = User(
            email=user_data.email,
            employee_id=generate_employee_id(db),
            name=user_data.name,
            hashed_password=hashed_password,
            position=user_data.position,
            department=user_data.department,
            roles_json=requested_roles,
            is_active=False,
            is_admin=False,
            created_at=datetime.utcnow()
        )
        
        db.add(new_user)
        db.flush()
        replace_user_roles(db, new_user, requested_roles)

        db.add(
            UserApprovalRequest(
                user_id=new_user.id,
                request_type="signup",
                status="pending",
                payload_json={
                    "name": new_user.name,
                    "email": new_user.email,
                    "position": new_user.position,
                    "department": new_user.department,
                    "roles": sorted(user_role_names(new_user)),
                },
                created_at=datetime.utcnow(),
            )
        )
        
        db.commit()
        db.refresh(new_user)
        created_request = db.query(UserApprovalRequest).filter(
            UserApprovalRequest.user_id == new_user.id,
            UserApprovalRequest.request_type == "signup",
        ).order_by(UserApprovalRequest.created_at.desc()).first()
        push_admin_realtime_event(
            db,
            "admin_request_created",
            "New Login Request",
            f"{new_user.name} requested signup approval.",
            {
                "requestType": "signup",
                "requestId": created_request.id if created_request else None,
                "userId": new_user.id,
                "userEmail": new_user.email,
                "userName": new_user.name,
            },
        )
        
        _safe_log(f"Registration successful: {new_user.email}")
        
        return {
            "success": True,
            "message": "Registration submitted. Admin approval required before login.",
            "user": {
                "id": new_user.id,
                "name": new_user.name,
                "email": new_user.email,
                "employeeId": new_user.employee_id,
                "position": new_user.position,
                "department": new_user.department,
                "roles": sorted(user_role_names(new_user)),
                "isAdmin": new_user.is_admin
            }
        }
        
    except HTTPException:
        raise
    except IntegrityError as e:
        db.rollback()
        _log_exception("Registration integrity error", e)
        raise HTTPException(
            status_code=409,
            detail="Registration could not be completed because a unique account value already exists. Please try again."
        )
    except Exception as e:
        db.rollback()
        _log_exception("Registration error", e)
        raise HTTPException(
            status_code=500,
            detail="An error occurred during registration"
        )


# Plain def, not async def: FastAPI then runs it in its worker threadpool, so
# the DB queries and the bcrypt check below never block the event loop. An
# async handler that waits on a full connection pool freezes every request in
# the worker - including the ones holding the connections it is waiting for.
# The async cache/rate-limit helpers still run on the loop via from_thread.run.
# The other handlers below that call from_thread.run are plain def for the
# same reason.
@router.post("/login")
def login(
    credentials: UserLoginExtended,
    request: Request,
    response: Response,
    db: Session = Depends(get_operational_db)
):
    """Login user and create session"""
    try:
        normalized_email = credentials.email.strip().lower()
        _safe_log(f"\nLOGIN ATTEMPT: {normalized_email}")
        rate_state = from_thread.run(_check_login_rate_limit, normalized_email, request)
        if rate_state.ip_blocked:
            # SEC-NEW-01: this network is over its failed-login limit, so the
            # attempt is refused outright - BEFORE any password work - even if
            # the password is correct. The counters expire on their own window
            # TTL, so the block lifts by itself. REL-NEW-01: no time.sleep
            # here (or below) - the old slowdown held a shared threadpool
            # worker for seconds per request, which let an attacker starve
            # every sync endpoint. Trusted office IPs (LOGIN_TRUSTED_IPS) get
            # a much higher limit before this triggers.
            _, ip_window = _login_ip_failure_limits(request)
            raise HTTPException(
                status_code=429,
                detail="Too many failed logins from this network. Please try again later.",
                headers={"Retry-After": str(int(ip_window))},
            )

        # Find user - only the id and hash first. Round 9 (PERF-B1-06): end the
        # read transaction so the pooled connection goes back BEFORE bcrypt
        # (~1-2 s for a wrong password); a login burst used to drain the pool.
        found = db.query(User.id, User.hashed_password).filter(
            func.lower(func.trim(User.email)) == normalized_email
        ).first()
        db.rollback()
        if not found:
            _fake_password_verify_for_timing(credentials.password)
            from_thread.run(_record_login_failure, normalized_email, request)
            raise _login_refusal(rate_state)
        # SEC-042: the password is checked FIRST, so a wrong password always gets
        # the same answer - account state (deleted, its reason, inactive, domain)
        # is only revealed to someone who knows the password.
        if not verify_password(credentials.password, found.hashed_password):
            from_thread.run(_record_login_failure, normalized_email, request)
            raise _login_refusal(rate_state)
        user = db.query(User).filter(User.id == found.id).first()
        if not user:
            raise HTTPException(status_code=401, detail="Invalid email or password")

        if user.is_deleted:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "ACCOUNT_DELETED",
                    "message": "This account has been deleted by admin.",
                    "reason": user.deleted_reason,
                    "nextAction": "Contact your admin if this is unexpected.",
                },
            )

        if not _is_allowed_company_email(user.email):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Only company email addresses are authorized to login. "
                    "Allowed: @ritzmediaworld.com, @ctm.co.in, "
                    "@rmwcreative.in, @contenaissance.com"
                ),
            )
        
        if not user.is_active:
            latest_signup_request = db.query(UserApprovalRequest).filter(
                UserApprovalRequest.user_id == user.id,
                UserApprovalRequest.request_type == "signup",
            ).order_by(UserApprovalRequest.created_at.desc()).first()
            pending_request = latest_signup_request and latest_signup_request.status == "pending"
            rejected_request = latest_signup_request and latest_signup_request.status == "rejected"
            rejection_reason = (
                (latest_signup_request.review_notes or user.rejection_reason)
                if rejected_request
                else user.rejection_reason
            )
            if pending_request:
                detail_payload = {
                    "code": "ACCOUNT_PENDING_APPROVAL",
                    "message": "Your account is pending admin approval.",
                    "reason": None,
                    "nextAction": "Please wait for approval or contact your admin.",
                }
            elif rejected_request:
                detail_payload = {
                    "code": "ACCOUNT_REJECTED",
                    "message": "Your account request was rejected.",
                    "reason": rejection_reason,
                    "nextAction": "Contact your admin to request reactivation.",
                }
            else:
                detail_payload = {
                    "code": "ACCOUNT_INACTIVE",
                    "message": "Your account is inactive.",
                    "reason": rejection_reason,
                    "nextAction": "Contact your admin to restore login access.",
                }
            raise HTTPException(
                status_code=401, 
                detail=detail_payload
            )
        
        # Create session
        session_fingerprint = create_session_fingerprint(request.headers.get("user-agent"))
        session_id = create_session_token(user.id, session_fingerprint=session_fingerprint)

        # Update last login only after session creation succeeds.
        user.last_login = datetime.utcnow()
        db.commit()
        from_thread.run(_clear_login_rate_limit, normalized_email, request)
        serialized_user = _serialize_user(user)
        from_thread.run(_set_auth_response_cache, session_id, serialized_user)

        cookie_secure, cookie_samesite = _resolve_cookie_policy(request)
        
        # Set cookie
        response.set_cookie(
            key="session_id",
            value=session_id,
            httponly=True,
            secure=cookie_secure,
            samesite=cookie_samesite,
            max_age=30 * 24 * 60 * 60,
            path="/"
        )
        
        _safe_log(f"Login successful: {user.email}")
        _safe_log(f"Cookie set: session_id={session_id[:10]}...")
        
        return {
            "success": True,
            "message": "Login successful",
            "user": serialized_user,
            "sessionToken": session_id,
        }
        
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        db.rollback()
        _log_exception("Login database error", e)
        raise HTTPException(status_code=503, detail="Auth database unavailable")
    except Exception as e:
        db.rollback()
        _log_exception("Login error", e)
        raise HTTPException(
            status_code=500,
            detail="An error occurred during login"
        )


@router.get("/me")
async def get_current_user_profile(
    request: Request,
    fresh: bool = False,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
    db: Session = Depends(get_operational_db)
):
    """Get current authenticated user

    `fresh=1` skips the short-lived response cache. The client uses it when
    it has been told its permissions changed (see the
    user_feature_access_changed realtime event) and must not be handed a
    copy of the answer from before that change.
    """
    resolved_session_id = get_request_session_token(session_id, x_session_id)
    if not resolved_session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        cached_user = None if fresh else await _get_auth_response_cache(resolved_session_id)
        if cached_user:
            await run_in_threadpool(
                verify_session_token,
                resolved_session_id,
                db,
                create_session_fingerprint(request.headers.get("user-agent")),
            )
            return {
                "success": True,
                "user": cached_user,
                "cached": True,
            }

        user = await run_in_threadpool(
            resolve_session_user,
            resolved_session_id,
            db,
            session_fingerprint=create_session_fingerprint(request.headers.get("user-agent")),
        )
        # BUG-003 (round 7): serializing lazy-loads the deferred avatar, role
        # assignments and feature grants - 3 queries that used to run on the
        # event loop on every cache miss. Off the loop like the lookup above.
        serialized_user = await run_in_threadpool(_serialize_user, user)
        await _set_auth_response_cache(resolved_session_id, serialized_user)
        
        return {
            "success": True,
            "user": serialized_user
        }
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        _log_exception("Database error getting current user", e)
        raise HTTPException(status_code=503, detail="Auth database unavailable")
    except Exception as e:
        _log_exception("Error getting current user", e)
        raise HTTPException(status_code=500, detail="Unable to verify session")


@router.get("/profile")
def get_profile(
    current_user: User = Depends(get_current_user),
):
    return {
        "success": True,
        "user": _serialize_user(current_user),
    }


@router.get("/avatar")
def get_avatar(
    request: Request,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
    db: Session = Depends(get_operational_db),
):
    resolved_session_id = get_request_session_token(session_id, x_session_id)
    if not resolved_session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    cached_avatar = from_thread.run(_get_auth_response_cache, resolved_session_id or "", "avatar")
    if cached_avatar:
        verify_session_token(
            resolved_session_id,
            db,
            create_session_fingerprint(request.headers.get("user-agent")),
        )
        return cached_avatar

    current_user = resolve_session_user(
        resolved_session_id,
        db,
        session_fingerprint=create_session_fingerprint(request.headers.get("user-agent")),
    )
    payload = {
        "success": True,
        "userId": current_user.id,
        "avatar": _own_avatar(current_user.avatar),
        "hasAvatar": bool(_own_avatar(current_user.avatar)),
    }
    if resolved_session_id:
        from_thread.run(_set_auth_response_cache, resolved_session_id, payload, "avatar")
    return payload


def _shrunk_avatar_or_400(avatar):
    """Round 11 (SEC-R11-B1-02): a photo whose pixel size is beyond the cap is refused,
    never stored as uploaded."""
    try:
        return shrink_avatar(avatar)
    except AvatarTooLarge:
        raise HTTPException(status_code=400, detail="Avatar image is too large (too many pixels) - use a smaller picture")


@router.post("/avatar")
def upload_avatar(
    payload: AvatarUpload,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    avatar = _normalize_avatar(payload.avatar)
    if not avatar:
        raise HTTPException(status_code=400, detail="A valid image is required")
    if _avatar_size_bytes(avatar) > 3_000_000:
        raise HTTPException(status_code=400, detail="Avatar image is too large")

    # Stored at most 256 px (see utils/avatar_urls.shrink_avatar).
    current_user.avatar = _shrunk_avatar_or_400(avatar)
    db.commit()
    db.refresh(current_user)
    resolved_session_id = get_request_session_token(session_id, x_session_id)
    from_thread.run(_clear_auth_response_cache, resolved_session_id)
    if resolved_session_id:
        from_thread.run(_set_auth_response_cache, resolved_session_id, _serialize_user(current_user))

    return {
        "success": True,
        "message": "Avatar updated successfully",
        "avatar": _own_avatar(current_user.avatar),
        "user": _serialize_user(current_user),
    }


@router.delete("/avatar")
def delete_avatar(
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    current_user.avatar = None
    db.commit()
    db.refresh(current_user)
    resolved_session_id = get_request_session_token(session_id, x_session_id)
    from_thread.run(_clear_auth_response_cache, resolved_session_id)
    if resolved_session_id:
        from_thread.run(_set_auth_response_cache, resolved_session_id, _serialize_user(current_user))

    return {
        "success": True,
        "message": "Avatar removed successfully",
        "avatar": None,
        "user": _serialize_user(current_user),
    }


@router.put("/profile")
def update_profile(
    payload: ProfileUpdate,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    updated = False

    if payload.avatar is not None and _is_current_avatar_link(payload.avatar, current_user.avatar):
        pass  # unchanged photo sent back as its link - keep it
    elif payload.avatar is not None:
        normalized_avatar = _normalize_avatar(payload.avatar)
        if payload.avatar and not normalized_avatar:
            raise HTTPException(status_code=400, detail="A valid avatar image is required")
        if normalized_avatar and _avatar_size_bytes(normalized_avatar) > 3_000_000:
            raise HTTPException(status_code=400, detail="Avatar image is too large")
        current_user.avatar = _shrunk_avatar_or_400(normalized_avatar)
        updated = True

    if payload.name is not None:
        next_name = payload.name.strip()
        if len(next_name) < 2:
            raise HTTPException(status_code=400, detail="Name must be at least 2 characters long")
        current_user.name = next_name
        updated = True

    if updated:
        db.commit()
        db.refresh(current_user)
        resolved_session_id = get_request_session_token(session_id, x_session_id)
        from_thread.run(_clear_auth_response_cache, resolved_session_id)
        if resolved_session_id:
            from_thread.run(_set_auth_response_cache, resolved_session_id, _serialize_user(current_user))

    return {
        "success": True,
        "message": "Profile updated successfully",
        "user": _serialize_user(current_user),
    }


@router.get("/department/{department_name}/users")
def get_users_by_department(
    department_name: str,
    role: Optional[str] = None,
    db: Session = Depends(get_operational_db),
    _current_user: User = Depends(get_current_user),
):
    """Get all active users in a specific department. Login required (SEC-002):
    it returns emails, employee ids, roles and last-login times. Only
    logged-in screens call it; the public Register page uses /departments."""
    try:
        normalized_department = (department_name or "").strip()
        if not normalized_department:
            return {
                "success": True,
                "department": "",
                "users": [],
                "count": 0
            }

        users_query = db.query(User).filter(
            func.lower(func.trim(User.department)) == normalized_department.lower(),
            User.is_active == True,
            User.is_deleted == False
        )
        if role:
            role_lower = role.lower()
            users_query = users_query.filter(
                (User.position.ilike(f"%{role_lower}%")) |
                (User.id.in_(db.query(UserRole.user_id).filter(UserRole.role == role_lower)))
            )
        users = users_query.all()
        
        return {
            "success": True,
            "department": normalized_department,
            "users": [
                {
                    "id": user.id,
                    "name": user.name,
                    "email": user.email,
                    "employeeId": user.employee_id,
                    "department": user.department,
                    "position": user.position,
                    "roles": sorted(user_role_names(user)),
                    "avatar": user_avatar_url(user),  # round 9 (SEC-B1-10, verifier): never the raw stored value
                    "lastLogin": user.last_login.isoformat() if user.last_login else None
                }
                for user in users
            ],
            "count": len(users)
        }
    except Exception as e:
        _safe_log(f"Error fetching users for department {department_name}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail="Failed to fetch department users"
        )


@router.get("/departments")
@cache_response(ttl=300, vary_by_user=False, namespace="auth_departments")
def get_all_departments(
    request: Request,
    db: Session = Depends(get_operational_db)
):
    """Get all unique departments"""
    try:
        dept_map = _department_map_from_sources(db)
        dept_list = sorted(dept_map.values())

        return {
            "success": True,
            "departments": dept_list,
            "count": len(dept_list)
        }
    except Exception as e:
        logger.exception("Error fetching departments")
        raise HTTPException(
            status_code=500,
            detail="Failed to fetch departments"
        )


@router.get("/employee-id/options")
def get_employee_id_options(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user)
):
    used = db.query(User.employee_id).filter(User.employee_id != None).order_by(User.employee_id.asc()).all()
    used_ids = [u[0] for u in used if u[0]]
    suggested = generate_employee_id(db)
    options = list(dict.fromkeys(([current_user.employee_id] if current_user.employee_id else []) + used_ids[-20:] + [suggested]))
    return {
        "success": True,
        "options": options,
        "suggested": suggested
    }


@router.post("/profile-change/request")
def request_profile_change(
    payload: ProfileChangeRequestPayload,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    existing_pending = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.user_id == current_user.id,
        UserApprovalRequest.request_type == "profile_update",
        UserApprovalRequest.status == "pending"
    ).first()
    if existing_pending:
        raise HTTPException(status_code=400, detail="A profile change request is already pending approval")

    db.add(
        UserApprovalRequest(
            user_id=current_user.id,
            request_type="profile_update",
            status="pending",
            payload_json={
                "name": payload.name,
                "email": payload.email,
                "employee_id": payload.employee_id,
                "position": payload.position,
                "department": payload.department
            },
            created_at=datetime.utcnow()
        )
    )
    db.commit()
    created_request = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.user_id == current_user.id,
        UserApprovalRequest.request_type == "profile_update",
        UserApprovalRequest.status == "pending",
    ).order_by(UserApprovalRequest.created_at.desc()).first()
    push_admin_realtime_event(
        db,
        "admin_request_created",
        "New Profile Change Request",
        f"{current_user.name} requested a profile update.",
        {
            "requestType": "profile_update",
            "requestId": created_request.id if created_request else None,
            "userId": current_user.id,
            "userEmail": current_user.email,
            "userName": current_user.name,
        },
    )
    return {"success": True, "message": "Profile change request submitted for admin approval"}


@router.get("/profile-change/latest")
def latest_profile_change_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    req = _latest_user_request_by_type(db, current_user.id, "profile_update")
    if not req:
        return {"success": True, "request": None}
    return {
        "success": True,
        "request": {
            "id": req.id,
            "status": req.status,
            "payload": sanitize_request_payload(req.request_type, req.payload_json),
            "createdAt": req.created_at.isoformat() if req.created_at else None,
            "reviewedAt": req.reviewed_at.isoformat() if req.reviewed_at else None,
            "reviewNotes": req.review_notes
        }
    }


@router.post("/password-change/request")
def request_password_change(
    payload: PasswordChangeRequestPayload,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    if not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    _create_password_change_request(db, current_user, payload.new_password)
    return {"success": True, "message": "Password change request submitted for admin approval"}


@router.get("/password-change/latest")
def latest_password_change_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    req = _latest_user_request_by_type(db, current_user.id, "password_change")
    if not req:
        return {"success": True, "request": None}
    return {
        "success": True,
        "request": {
            "id": req.id,
            "status": req.status,
            "payload": sanitize_request_payload(req.request_type, req.payload_json),
            "createdAt": req.created_at.isoformat() if req.created_at else None,
            "reviewedAt": req.reviewed_at.isoformat() if req.reviewed_at else None,
            "reviewNotes": req.review_notes,
        },
    }


@router.get("/admin/pending-signups")
def admin_pending_signups(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db)
):
    items = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.request_type == "signup",
        UserApprovalRequest.status == "pending"
    ).order_by(UserApprovalRequest.created_at.asc()).all()
    return {
        "success": True,
        "count": len(items),
        "requests": [
            {
                "id": item.id,
                "userId": item.user_id,
                "payload": item.payload_json,
                "createdAt": item.created_at.isoformat() if item.created_at else None
            }
            for item in items
        ]
    }


@router.get("/admin/pending-profile-changes")
def admin_pending_profile_changes(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db)
):
    items = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.request_type == "profile_update",
        UserApprovalRequest.status == "pending"
    ).order_by(UserApprovalRequest.created_at.asc()).all()
    return {
        "success": True,
        "count": len(items),
        "requests": [
            {
                "id": item.id,
                "userId": item.user_id,
                "payload": item.payload_json,
                "createdAt": item.created_at.isoformat() if item.created_at else None
            }
            for item in items
        ]
    }


@router.get("/admin/pending-password-changes")
def admin_pending_password_changes(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db)
):
    items = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.request_type == "password_change",
        UserApprovalRequest.status == "pending"
    ).order_by(UserApprovalRequest.created_at.asc()).all()
    return {
        "success": True,
        "count": len(items),
        "requests": [
            {
                "id": item.id,
                "userId": item.user_id,
                "payload": sanitize_request_payload(item.request_type, item.payload_json),
                "createdAt": item.created_at.isoformat() if item.created_at else None
            }
            for item in items
        ]
    }


@router.post("/admin/requests/{request_id}/review")
def admin_review_request(
    request_id: int,
    decision: ApprovalDecision,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db)
):
    try:
        req = (
            db.query(UserApprovalRequest)
            .filter(UserApprovalRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=404, detail="Approval request not found")
        if req.status != "pending":
            raise HTTPException(status_code=400, detail="Request already reviewed")

        user = db.query(User).filter(User.id == req.user_id).with_for_update().first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        req.status = "approved" if decision.approve else "rejected"
        req.reviewed_at = datetime.utcnow()
        req.reviewed_by = current_user.id
        req.review_notes = decision.notes

        if decision.approve:
            if req.request_type == "signup":
                user.is_active = True
                user.approved_at = datetime.utcnow()
                user.approved_by = current_user.id
            elif req.request_type == "profile_update":
                payload = req.payload_json or {}
                apply_profile_update(db, user, payload)  # round 9 (SEC-B1-02)
            elif req.request_type == "password_change":
                pending_password = pending_password_change_for_request(db, req)
                if not pending_password or pending_password.status != "pending":
                    raise HTTPException(status_code=400, detail="Password change request is missing password data")
                if pending_password.expires_at and pending_password.expires_at < datetime.utcnow():
                    # Round 9 (BUG-B1-07): keep the outcome - the raise below used to be
                    # rolled back, so the request stayed 'pending' and kept failing.
                    pending_password.status = "expired"
                    pending_password.consumed_at = datetime.utcnow()
                    req.status = "rejected"
                    req.review_notes = "Expired before it was approved - the user can submit a new request"
                    db.commit()
                    raise HTTPException(status_code=400, detail="Password change request has expired")
                user.hashed_password = pending_password.password_hash
                pending_password.status = "approved"
                pending_password.consumed_at = datetime.utcnow()
                revoke_user_sessions(db, user.id)
        elif req.request_type == "password_change":
            pending_password = pending_password_change_for_request(db, req)
            if pending_password and pending_password.status == "pending":
                pending_password.status = "rejected"
                pending_password.consumed_at = datetime.utcnow()

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        _log_exception("Approval review integrity error", exc)
        raise HTTPException(status_code=409, detail="Approval could not be completed because of a duplicate value")
    except SQLAlchemyError as exc:
        db.rollback()
        _log_exception("Approval review database error", exc)
        raise HTTPException(status_code=503, detail="Approval database unavailable")

    push_admin_realtime_event(
        db,
        "admin_request_reviewed",
        "Request Reviewed",
        f"{req.request_type} request was {req.status}.",
        {
            "requestType": req.request_type,
            "requestId": req.id,
            "status": req.status,
            "userId": user.id,
            "userEmail": user.email,
            "reviewedBy": current_user.id,
        },
    )
    return {"success": True, "message": f"Request {req.status}"}


@router.post("/logout", response_model=MessageResponse)
async def logout(
    request: Request,
    response: Response, 
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
):
    """Logout user"""
    resolved_session_id = get_request_session_token(session_id, x_session_id)
    # Round 9 (SEC-B1-11): only a token this server signed (and not expired) is
    # recorded as revoked - anything else is already refused everywhere, and
    # storing it let anonymous callers grow the revocation stores without bound.
    if resolved_session_id and is_genuine_session_token(resolved_session_id):
        # SEC-041: durable, so the token can't come back after a restart, on
        # another worker or once Redis evicts its key. Written FIRST (round 7):
        # during a Redis outage invalidate_session used to fail with a 500
        # before this row existed, leaving the token valid. Both off the event
        # loop (invalidate_session makes blocking Redis calls).
        await run_in_threadpool(persist_session_revocation, resolved_session_id)
        try:
            await run_in_threadpool(invalidate_session, resolved_session_id)
        except Exception as exc:  # noqa: BLE001 - the database revocation already holds
            _safe_log(f"Logout: Redis/memory revocation failed ({exc.__class__.__name__}); DB revocation applies")
        await _clear_auth_response_cache(resolved_session_id)
    
    cookie_secure, cookie_samesite = _resolve_cookie_policy(request)

    response.delete_cookie(
        key="session_id",
        path="/",
        secure=cookie_secure,
        samesite=cookie_samesite,
    )
    return {"message": "Logged out successfully"}


@router.put("/password", response_model=MessageResponse)
def update_password(
    password_data: PasswordUpdate,
    response: Response,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db)
):
    """Submit a password change request for admin approval"""
    if not verify_password(password_data.current_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    _create_password_change_request(db, current_user, password_data.new_password)
    return {"message": "Password change request submitted for admin approval."}


@router.post("/forgot-password", response_model=MessageResponse)
def forgot_password(
    request: Request,
    background_tasks: BackgroundTasks,
    payload: ForgotPasswordRequest, 
    db: Session = Depends(get_operational_db)
):
    """Request password reset"""
    normalized_email = payload.email.strip().lower()
    from_thread.run(_check_forgot_password_rate_limit, normalized_email, request)
    user = db.query(User).filter(
        func.lower(func.trim(User.email)) == normalized_email
    ).first()
    
    if user:
        token = create_reset_token(normalized_email, user.hashed_password)
        reset_link = _frontend_reset_password_url(token)
        token_fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
        background_tasks.add_task(_send_password_reset_email, normalized_email, reset_link)
        _safe_log(f"Password reset token created for user_id={user.id} fingerprint={token_fingerprint}")
    
    return {"message": "If that email exists, we sent a password reset link"}


@router.post("/reset-password", response_model=MessageResponse)
def reset_password(
    request: ResetPasswordRequest, 
    db: Session = Depends(get_operational_db)
):
    """Reset password using token"""
    email = verify_reset_token(request.token)
    
    user = db.query(User).filter(
        func.lower(func.trim(User.email)) == (email or "").strip().lower()
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # Round 9 (SEC-B1-01): the link only works for the password it was issued
    # for - a used (or older) link is refused after any password change.
    if not reset_token_matches_password(request.token, user.hashed_password):
        raise HTTPException(status_code=400, detail="This reset link was already used or is no longer valid")

    try:
        user.hashed_password = get_password_hash(request.new_password)
        revoke_user_sessions(db, user.id)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        _log_exception("Password reset database error", exc)
        raise HTTPException(status_code=503, detail="Password reset database unavailable")
    
    invalidate_reset_token(request.token)
    
    return {"message": "Password reset successfully"}

