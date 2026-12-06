import re
import asyncio
import hashlib
import json
import logging
import os
import time
from functools import wraps

from fastapi import Request
from starlette.concurrency import run_in_threadpool

try:
    import redis.asyncio as redis
except ImportError:  # pragma: no cover - graceful fallback when dependency is absent
    redis = None

try:
    import httpx
except ImportError:  # pragma: no cover - graceful fallback when dependency is absent
    httpx = None


logger = logging.getLogger(__name__)
redis_client = None

# Round 11 (REL-R11-A-02): a circuit breaker. A Redis that is reachable but not answering
# (fork for BGSAVE, swapping, fail-over, a network black hole) cost every cached GET up to
# 3 x 2 s and every task write 9 x 2 s - with no breaker the worker froze. After
# BREAKER_FAILURES consecutive errors the cache is skipped for BREAKER_OPEN_SECONDS, then one
# call probes again. Reads also get a short own deadline (a cache miss is cheap).
BREAKER_FAILURES = 3
BREAKER_OPEN_SECONDS = float(os.getenv("REDIS_CACHE_BREAKER_SECONDS") or 30)
READ_TIMEOUT_SECONDS = float(os.getenv("REDIS_CACHE_READ_TIMEOUT_SECONDS") or 0.5)
_breaker = {"failures": 0, "open_until": 0.0}


def _client():
    """The Redis client, or None while the breaker is open."""
    if redis_client is None:
        return None
    if _breaker["open_until"] and time.monotonic() < _breaker["open_until"]:
        return None
    return redis_client


def _ok() -> None:
    _breaker["failures"] = 0
    _breaker["open_until"] = 0.0


def _failed(exc: BaseException, what: str) -> None:
    _breaker["failures"] += 1
    if _breaker["failures"] >= BREAKER_FAILURES:
        _breaker["open_until"] = time.monotonic() + BREAKER_OPEN_SECONDS
        _breaker["failures"] = 0
        logger.warning("Redis cache: %s failed (%s) - skipping the cache for %.0f s", what, exc, BREAKER_OPEN_SECONDS)
    else:
        logger.warning("Redis cache: %s failed: %s", what, exc)


def _normalize_namespace(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return "default"
    normalized = "".join(ch if ch.isalnum() else "_" for ch in raw)
    return normalized.strip("_") or "default"


def _resolve_request(args, kwargs):
    request = kwargs.get("request")
    if isinstance(request, Request):
        return request

    for arg in args:
        if isinstance(arg, Request):
            return arg
    return None


def _build_cache_key(
    request: Request,
    vary_by_user: bool,
    namespace: str | None = None,
    user_id=None,
) -> str:
    key_parts = [request.url.path, str(sorted(request.query_params.items()))]
    if vary_by_user:
        # Round 11 (SEC-R11-B6-08): keyed on the identity auth actually resolved. The key used the
        # session_id COOKIE first while auth uses the X-Session-Id header first, so two users in
        # one browser (one per tab) were served each other's cached tasks / inbox / outbox.
        if user_id is not None:
            key_parts.append(f"user:{user_id}")
        else:
            session_token = (
                (request.headers.get("X-Session-Id") or "").strip()
                or (request.cookies.get("session_id") or "").strip()
                or "anon"
            )
            key_parts.append(session_token)
    digest = hashlib.sha256(":".join(key_parts).encode("utf-8")).hexdigest()[:20]
    resolved_namespace = _normalize_namespace(namespace or request.url.path)
    return f"cache:{resolved_namespace}:{digest}"


async def init_redis(url: str | None = None):
    global redis_client

    configured_url = os.getenv("REDIS_URL")
    if url is not None:
        redis_url = url.strip()
    elif configured_url is not None:
        redis_url = configured_url.strip()
    else:
        redis_url = "redis://localhost:6379"
    if not redis_url or redis is None:
        if redis is None:
            logger.warning("Redis dependency is not installed; response caching is disabled.")
        redis_client = None
        return None

    try:
        # Round 9 (REL-B6-02): without timeouts a Redis that hangs (instead of
        # closing the connection) stalled login (its rate limit), every cached GET
        # and /api/health forever. Same 2 s budget as auth.py's client; every
        # caller already treats a Redis error as "no cache" / falls back.
        timeout = float(os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS") or 2)
        client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
        )
        await client.ping()
        redis_client = client
        logger.info("Redis cache connected.")
        return redis_client
    except Exception as exc:  # pragma: no cover - depends on runtime infra
        logger.warning("Redis unavailable; response caching disabled: %s", exc)
        redis_client = None
        return None


async def close_redis():
    global redis_client

    if redis_client is None:
        return

    try:
        await redis_client.aclose()
    except Exception as exc:  # pragma: no cover - depends on runtime infra
        logger.warning("Error while closing Redis client: %s", exc)
    finally:
        redis_client = None


_NAMESPACE_PATTERN = re.compile(r"^cache:([^:*]+):\*$")


def _version_key(namespace: str) -> str:
    return f"cache:ver:{namespace}"


async def invalidate_pattern(pattern: str):
    """Invalidate cached responses matching a pattern.

    PERF-009: a whole-namespace pattern ("cache:<ns>:*") is now one O(1) INCR of
    that namespace's version - cache_response keys include the version, so
    every older entry stops being used and simply expires by its TTL. Every
    task change used to run 9 full-keyspace SCANs inline. Other patterns still
    SCAN."""
    await invalidate_patterns(pattern)


async def invalidate_patterns(*patterns: str):
    """invalidate_pattern for several patterns: every whole-namespace version bump goes out as
    ONE pipelined round trip (round 11, REL-R11-A-02 - a task write used to wait for 9 serial
    INCRs). Skipped while the breaker is open."""
    client = _client()
    if client is None:
        return
    versions, others = [], []
    for pattern in patterns:
        match = _NAMESPACE_PATTERN.match(pattern or "")
        (versions if match else others).append(_version_key(match.group(1)) if match else pattern)
    if versions:
        try:
            pipe = client.pipeline(transaction=False)
            for key in versions:
                pipe.incr(key)
            await pipe.execute()
            _ok()
        except Exception as exc:  # pragma: no cover - depends on runtime infra
            _failed(exc, f"version bump of {len(versions)} namespace(s)")
            return
    for pattern in others:
        keys = []
        try:
            async for key in client.scan_iter(match=pattern):
                keys.append(key)
            if keys:
                await client.delete(*keys)
            _ok()
        except Exception as exc:  # pragma: no cover - depends on runtime infra
            _failed(exc, f"invalidation of {pattern}")
            return


async def purge_edge_cache(
    patterns: list[str],
    worker_purge_url: str | None = None,
    secret: str | None = None,
):
    """Call a purge endpoint on the Cloudflare Worker."""
    normalized_patterns = []
    for pattern in patterns or []:
        value = f"{pattern or ''}".strip()
        if value and value not in normalized_patterns:
            normalized_patterns.append(value)

    resolved_url = (worker_purge_url or os.getenv("EDGE_CACHE_PURGE_URL") or "").strip()
    resolved_secret = (secret or os.getenv("EDGE_CACHE_PURGE_SECRET") or "").strip()

    if httpx is None or not resolved_url or not resolved_secret or not normalized_patterns:
        return False

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.post(
                resolved_url,
                json={"patterns": normalized_patterns},
                headers={"X-Purge-Secret": resolved_secret},
            )
            response.raise_for_status()
        return True
    except Exception as exc:  # pragma: no cover - depends on runtime infra
        logger.warning("Edge cache purge failed: %s", exc)
        return False


def cache_response(
    ttl: int = 120,
    vary_by_user: bool = True,
    namespace: str | None = None,
):
    """Cache FastAPI GET endpoint responses in Redis when available.

    Works with both `async def` and plain `def` endpoint functions - sync
    functions run via run_in_threadpool (same as FastAPI's own dispatch for
    a sync path operation) so they never block the event loop here either.
    """

    def decorator(func):
        is_coroutine = asyncio.iscoroutinefunction(func)

        async def _call(*args, **kwargs):
            if is_coroutine:
                return await func(*args, **kwargs)
            return await run_in_threadpool(func, *args, **kwargs)

        @wraps(func)
        async def wrapper(*args, **kwargs):
            request = _resolve_request(args, kwargs)
            if request is None:
                return await _call(*args, **kwargs)
            # SEC-035: a shared (vary_by_user=False) cache hit returned before
            # the handler's own "if not current_user: 401" ran, so anyone got the
            # cached data. When the endpoint's auth dependency resolved no user,
            # skip the cache and let the handler answer.
            if "current_user" in kwargs and kwargs["current_user"] is None:
                return await _call(*args, **kwargs)

            current_user = kwargs.get("current_user")
            key = _build_cache_key(request, vary_by_user, namespace=namespace,
                                   user_id=getattr(current_user, "id", None))
            client = _client()
            if client is None:
                return await _call(*args, **kwargs)
            try:
                # Version and entry in one round trip, with a short deadline of its own.
                version = await asyncio.wait_for(
                    client.get(_version_key(_normalize_namespace(namespace or request.url.path))),
                    timeout=READ_TIMEOUT_SECONDS)
                key = f"{key}:v{(version.decode() if isinstance(version, bytes) else version) or 0}"
                cached = await asyncio.wait_for(client.get(key), timeout=READ_TIMEOUT_SECONDS)
                _ok()
                if cached:
                    return json.loads(cached)
            except Exception as exc:  # noqa: BLE001 - a cache problem is a cache miss
                _failed(exc, "read")
                return await _call(*args, **kwargs)

            result = await _call(*args, **kwargs)

            client = _client()
            if client is not None:
                try:
                    await client.setex(key, ttl, json.dumps(result, default=str))
                    _ok()
                except Exception as exc:  # pragma: no cover - depends on runtime infra
                    _failed(exc, "write")

            return result

        return wrapper

    return decorator
