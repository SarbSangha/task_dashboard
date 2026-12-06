"""Request guards for the capture endpoints (/api/providers/...), applied in
main.py as one ASGI middleware. The capture code itself is not changed: these
guards only decide whether a request reaches it.

SEC-026 - body size limit. The capture routes parse the whole JSON body (and
a base64-decoded copy of any media in it) before any size or login check, so a
few huge anonymous POSTs could run the server out of memory. Every write to
/api/providers/... now has a body limit, checked from Content-Length before
anything is read, and counted while a chunked body streams in. Each limit sits
ABOVE the size the route itself already refuses (e.g. 100 MB of media is about
134 MB of base64), so nothing the server accepts today is refused. Event
batches have no cap of their own; 64 MB is far beyond a real 200-event batch.
Too large -> 413, logged with the path and size.

CHK-005 - concurrency cap for capture backlog uploads. Each POST
.../capture/events normalizes up to 200 events on one DB connection. When many
extensions flush their queues at once (Monday morning, after an outage) they
could take the whole connection pool and stall login and tasks. Only
CAPTURE_INGEST_MAX_CONCURRENT event batches run at once per worker (default 6);
the rest wait up to CAPTURE_INGEST_QUEUE_SECONDS (default 15) for a turn, then
get 503 + Retry-After. Waiting costs no thread and no DB connection. Every
extension capture queue keeps a batch that failed for any reason and retries it
later (lossless queue, events deduplicated by client_event_id), so a 503 delays
capture, never loses it.

Kill switch: CAPTURE_GUARD_DISABLED=true turns both guards off.
"""

import asyncio
import json
import os
import re

from fastapi import HTTPException


MB = 1024 * 1024
PREFIX = "/api/providers/"
WRITE_METHODS = {"POST", "PUT", "PATCH"}

# Claude Code OTLP already reads its body in chunks to its own 10 MB limit
# after checking the token (SEC-010) - leave it exactly as it is.
EXCLUDED = re.compile(r"^/api/providers/claude-code/otlp/")

# Single-item media uploads: (path pattern, limit). Each limit is above the
# route's own cap after base64 / multipart overhead, plus room for the other
# fields in the body.
_MEDIA_LIMITS = [
    # 100 MB media cap (MAX_DOWNLOAD_MEDIA_BYTES / MAX_ADAPTATION_MEDIA_BYTES), base64 in JSON
    (re.compile(r"^/api/providers/(envato|epidemicsound|splice)/capture/download-media/?$"), 140 * MB),
    (re.compile(r"^/api/providers/epidemicsound/capture/adaptation-media/?$"), 140 * MB),
    # 25 MB audio / media cap (MAX_AUDIO_BYTES, chatgpt MAX_MEDIA_BYTES), base64 in JSON
    (re.compile(r"^/api/providers/(elevenlabs|suno)/capture/audio/?$"), 40 * MB),
    (re.compile(r"^/api/providers/chatgpt/capture/media/?$"), 40 * MB),
    # 8 MB attachment cap (MAX_ATTACHMENT_BYTES), data: URL in JSON
    (re.compile(r"^/api/providers/(chatgpt|claude)/capture/attachments/?$"), 24 * MB),
    # Flow asset upload: 150 MB file (MAX_UPLOAD_BYTES), multipart
    (re.compile(r"^/api/providers/flow/capture/assets/(?!needed/?$)[^/]+/?$"), 160 * MB),
    # Admin media upload on a generation card: 90 MB file (ADMIN_MEDIA_MAX_BYTES), multipart
    (re.compile(r"^/api/providers/[^/]+/generations/[^/]+/media/?$"), 100 * MB),
]

# Round 9 (SEC-B6-24, ROOT-8): JSON routes OUTSIDE /api/providers that parsed an
# unbounded body before any check. The RMW AI chat sends at most 20 turns
# (<= ~0.8 MB), so 2 MB is generous. Limited only - no concurrency gate.
_OTHER_LIMITS = [
    (re.compile(r"^/api/assistant/"), 2 * MB),
    (re.compile(r"^/api/reports/library"), 16 * MB),  # round 9 (PERF-B5-06): report HTML snapshots
    # Round 11 (SEC-R11-B3-05, SEC-026 follow-up): the extension's ticket-authenticated JSON
    # routes (usage-event, session status / release, balances, subscriptions, OTP ...) have no
    # auth dependency - the ticket is checked inside the handler, AFTER pydantic parsed the
    # whole body. A usage event with a prompt is a few KB; 1 MB is generous.
    (re.compile(r"^/api/it-tools/extension/"), 1 * MB),
    # Round 11 (SEC-R11-B6-02, SEC-059 regression): the Apps Script webhooks - any non-empty
    # secret header passed the early check and the whole body was read / parsed before the
    # per-sheet key could be verified. Refused on Content-Length and counted while streaming.
    (re.compile(r"^/api/sheet-activity/?$"), 2 * MB),
    (re.compile(r"^/api/sheets/ranking-results/?$"), 8 * MB),
    # The public auth routes (login, register, forgot-password, avatar <= 3 MB base64 ~ 4 MB).
    (re.compile(r"^/api/auth/"), 6 * MB),
]


def other_body_limit(path: str):
    for pattern, limit in _OTHER_LIMITS:
        if pattern.match(path):
            return limit
    return None


# Batch uploads from the extensions' lossless capture queues.
INGEST = re.compile(r"^/api/providers/[^/]+/capture/events/?$")

# Round 9 (CHK-ALL-01): the size limit alone still let a handful of parallel
# 140 MB media pushes (parsed fully into memory BEFORE the route's login check)
# exhaust a worker's memory. The single-item media routes now also take a slot:
# at most CAPTURE_MEDIA_MAX_CONCURRENT (default 3) per worker; others wait up to
# CAPTURE_MEDIA_QUEUE_SECONDS (default 60) - no thread, no DB connection, the
# body not read yet - then 503. Real pushes are rare and short, so they queue
# rather than fail; a push that still gets 503 re-fires on the next download.
# kind -> (slots env, default slots, queue env, default queue seconds)
_GATES = {
    "ingest": ("CAPTURE_INGEST_MAX_CONCURRENT", 6, "CAPTURE_INGEST_QUEUE_SECONDS", 15),
    "media": ("CAPTURE_MEDIA_MAX_CONCURRENT", 3, "CAPTURE_MEDIA_QUEUE_SECONDS", 60),
    # Fix-check (round 9): pushes with no session header/cookie (e.g. a Flow
    # upload that authenticates by ticket inside the body) share ONE separate
    # slot, so anonymous uploads can never occupy the slots real pushes use.
    "media_anon": ("CAPTURE_MEDIA_ANON_MAX_CONCURRENT", 1, "CAPTURE_MEDIA_QUEUE_SECONDS", 60),
}


def _has_session_hint(scope) -> bool:
    """A server-SIGNED session token in X-Session-Id or the session_id cookie
    (fix-check: any made-up header used to count). Signature check only - no DB."""
    from auth import is_genuine_session_token  # lazy: auth pulls in the DB layer

    for name, value in scope.get("headers") or ():
        if name == b"x-session-id" and is_genuine_session_token(value.decode("latin-1").strip()):
            return True
        if name == b"cookie":
            for part in value.decode("latin-1").split(";"):
                key, _, token = part.strip().partition("=")
                if key == "session_id" and is_genuine_session_token(token.strip().strip('"')):
                    return True
    return False


class _BodyTimeout(HTTPException):
    def __init__(self):
        super().__init__(status_code=408, detail="The upload was too slow and was stopped")


def is_media_path(path: str) -> bool:
    return any(pattern.match(path) for pattern, _limit in _MEDIA_LIMITS)


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


def _disabled() -> bool:
    return (os.getenv("CAPTURE_GUARD_DISABLED") or "").strip().lower() in {"1", "true", "yes", "on"}


def body_limit_for(path: str) -> int:
    for pattern, limit in _MEDIA_LIMITS:
        if pattern.match(path):
            return limit
    # Everything else (event batches, cursors, health, Cursor CSV <= 25 MB ...)
    return _env_int("CAPTURE_MAX_BODY_MB", 64, 8) * MB


class _BodyTooLarge(HTTPException):
    def __init__(self, limit: int):
        super().__init__(status_code=413, detail=f"Request body is larger than {limit // MB} MB")


async def _send_json(send, status: int, message: str, extra_headers=()) -> None:
    body = json.dumps({"success": False, "message": message, "detail": message}).encode("utf-8")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
               (b"connection", b"close"), *extra_headers]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class CaptureRequestGuard:
    """Pure ASGI middleware (no body buffering, streaming responses untouched)."""

    def __init__(self, app):
        self.app = app
        self._loop = None
        self._gates = {}

    def _slots(self, kind: str = "ingest") -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._gates = loop, {}
        if kind not in self._gates:
            env, default = _GATES[kind][0], _GATES[kind][1]
            self._gates[kind] = asyncio.Semaphore(_env_int(env, default, 1))
        return self._gates[kind]

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or _disabled():
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""
        other_limit = other_body_limit(path) if scope.get("method") in WRITE_METHODS else None
        if other_limit is None and (scope.get("method") not in WRITE_METHODS or not path.startswith(PREFIX)
                                    or EXCLUDED.match(path)):
            return await self.app(scope, receive, send)

        limit = other_limit if other_limit is not None else body_limit_for(path)
        declared = None
        for name, value in scope.get("headers") or ():
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break
        if declared is not None and declared > limit:
            print(f"Capture body refused (413): {path} content_length={declared} limit={limit}")
            return await _send_json(send, 413, f"Request body is larger than {limit // MB} MB")

        received = 0
        media = is_media_path(path)
        idle_seconds = _env_int("CAPTURE_MEDIA_IDLE_SECONDS", 30, 5)
        # The total budget starts once the request holds a slot (not during the
        # queue wait) and grows with the declared size at a modest minimum rate,
        # so a big file on a slow uplink isn't cut off; the idle limit still
        # stops a stalled / drip-fed body.
        min_rate = _env_int("CAPTURE_MEDIA_MIN_BYTES_PER_SEC", 64 * 1024, 1024)
        body_budget = max(_env_int("CAPTURE_MEDIA_BODY_SECONDS", 300, 30), int((declared or 0) / min_rate))
        deadline = None

        async def limited_receive():
            nonlocal received, deadline
            if media:
                # Fix-check (round 9): uvicorn has no body-read timeout and the
                # media slot is held while the body streams in, so a few slow
                # uploads could hold every slot forever. A media body must keep
                # flowing (CAPTURE_MEDIA_IDLE_SECONDS) and finish within
                # CAPTURE_MEDIA_BODY_SECONDS; otherwise 408 and the slot is freed.
                now = asyncio.get_running_loop().time()
                remaining = (deadline - now) if deadline is not None else body_budget
                try:
                    message = await asyncio.wait_for(receive(), timeout=max(0.1, min(idle_seconds, remaining)))
                except asyncio.TimeoutError:
                    print(f"Capture media body too slow (408): {path} after {received} bytes")
                    raise _BodyTimeout()
            else:
                message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    print(f"Capture body refused (413): {path} streamed more than {limit}")
                    raise _BodyTooLarge(limit)
            return message

        if other_limit is not None:
            return await self.app(scope, limited_receive, send)
        kind = "ingest" if INGEST.match(path) else (
            ("media" if _has_session_hint(scope) else "media_anon") if media else None)
        if kind is None:
            return await self.app(scope, limited_receive, send)

        slots = self._slots(kind)
        wait_seconds = _env_int(_GATES[kind][2], _GATES[kind][3], 1)
        try:
            await asyncio.wait_for(slots.acquire(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            print(f"Capture {kind} busy (503): {path} - all slots in use for {wait_seconds}s")
            return await _send_json(
                send, 503, "Capture upload is busy, it will be retried shortly.",
                extra_headers=[(b"retry-after", b"5")],
            )
        if media:
            deadline = asyncio.get_running_loop().time() + body_budget
        try:
            return await self.app(scope, limited_receive, send)
        finally:
            slots.release()
