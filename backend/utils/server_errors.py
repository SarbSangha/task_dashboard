"""Server error log (Admin Queue -> Server Errors).

Before this, a crash on the server was only printed to the console (gone with
the next deploy, invisible from the dashboard), and the browser got the raw
exception text back - which could carry SQL, table names and values.

Now every request that
  * crashes (an unhandled exception -> 500)            kind "error"
  * answers with any other 5xx (502 from a tool, 503)   kind "status"
  * takes longer than SLOW_REQUEST_LOG_MS (3 s)         kind "slow"
is grouped into one row per distinct problem in `server_error_log`:
kind + method + route (/api/tasks/{task_id}, not the real id) + error type +
the place in OUR code it came from. Each row keeps the count, first/last seen,
the latest (cleaned) message, the app's own stack frames, the slowest time,
up to MAX_SAMPLES user ids and reference codes, and a review state (open /
resolved with who, when, a note) - a resolved problem that happens again
reopens by itself.

The browser now gets "Something went wrong on the server (ref ERR-7K3QX2)"
instead of the exception; the same reference is on the row, so a user's
screenshot leads straight to it.

Never stored: request bodies, query strings, headers, cookies, tokens.
Messages are cleaned (emails, long tokens, connection-string passwords,
SQL parameter lists and quoted values are masked) and cut to 500 characters.

Cost to a request: recording only adds to an in-memory buffer; a daemon
thread writes it every SERVER_ERROR_FLUSH_SECONDS (default 15) with its own
session, and the admin API flushes before reading. The buffer is bounded
(MAX_PENDING_KEYS); anything over it is counted in `dropped`. The user id is
read from the signed session token - no database or network call.

Switches: SERVER_ERROR_LOG=off, SERVER_ERROR_FLUSH_SECONDS, SLOW_REQUEST_LOG_MS.
Off by default inside test scripts (a test turns it on with its own database).
The table is created on first use.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import re
import secrets
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

from sqlalchemy import JSON, Column, DateTime, Integer, String, Text

from database_config import Base
from utils.lazy_tables import create_tables

logger = logging.getLogger("server_errors")

MAX_PENDING_KEYS = 300
MAX_SAMPLES = 10
MAX_STACK = 12
MESSAGE_LIMIT = 500
_BACKEND_DIR = Path(__file__).resolve().parents[1]
_SKIP_PARTS = ("site-packages", "venv", ".venv", "lib" + os.sep + "python")
_REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # no 0/O/1/I - read off screenshots


class ServerErrorLog(Base):
    __tablename__ = "server_error_log"

    id = Column(Integer, primary_key=True, index=True)
    fingerprint = Column(String(64), nullable=False, unique=True)
    kind = Column(String(12), nullable=False, index=True)          # error | status | slow
    method = Column(String(10), nullable=False)
    route = Column(String(300), nullable=False)                    # path template, never the real ids
    error_type = Column(String(160))                               # "KeyError", "HTTP 502", "slow"
    message = Column(Text)                                         # latest, cleaned
    code_location = Column(String(300))                            # innermost frame in our code
    stack = Column(JSON)                                           # our frames only, outermost first
    last_status = Column(Integer)
    count = Column(Integer, nullable=False, default=0)
    max_elapsed_ms = Column(Integer)
    total_elapsed_ms = Column(Integer)
    first_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    sample_user_ids = Column(JSON)
    sample_refs = Column(JSON)                                     # newest last
    status = Column(String(16), nullable=False, default="open", index=True)   # open | resolved
    resolved_at = Column(DateTime)
    resolved_by = Column(Integer)
    resolution_note = Column(Text)
    reopened_count = Column(Integer, nullable=False, default=0)

    def to_dict(self) -> dict:
        count = int(self.count or 0)
        return {
            "id": self.id, "kind": self.kind, "method": self.method, "route": self.route,
            "errorType": self.error_type or "", "message": self.message or "",
            "codeLocation": self.code_location or "", "stack": list(self.stack or []),
            "lastStatus": self.last_status, "count": count,
            "maxElapsedMs": self.max_elapsed_ms,
            "avgElapsedMs": int((self.total_elapsed_ms or 0) / count) if count and self.total_elapsed_ms else None,
            "firstSeenAt": _iso(self.first_seen_at), "lastSeenAt": _iso(self.last_seen_at),
            "sampleUserIds": list(self.sample_user_ids or []), "sampleRefs": list(self.sample_refs or []),
            "status": self.status, "resolvedAt": _iso(self.resolved_at), "resolvedBy": self.resolved_by,
            "resolutionNote": self.resolution_note or "", "reopenedCount": int(self.reopened_count or 0),
        }


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() + "Z" if value else None


# --------------------------------------------------------------------------- #
# switches
# --------------------------------------------------------------------------- #
def _running_tests() -> bool:
    if "pytest" in sys.modules:
        return True
    script = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    return bool(script and (_BACKEND_DIR / "tests") in script.parents)


def enabled() -> bool:
    raw = (os.getenv("SERVER_ERROR_LOG") or "").strip().lower()
    if raw:
        return raw not in ("off", "0", "false", "no")
    return not _running_tests()


def flush_seconds() -> float:
    try:
        return max(0.05, float(os.getenv("SERVER_ERROR_FLUSH_SECONDS") or 15))
    except ValueError:
        return 15.0


def slow_request_ms() -> int:
    try:
        return max(1000, int(os.getenv("SLOW_REQUEST_LOG_MS") or 3000))
    except ValueError:
        return 3000


# --------------------------------------------------------------------------- #
# cleaning: nothing personal or secret leaves the request
# --------------------------------------------------------------------------- #
_CLEANERS = (
    (re.compile(r"\[parameters:.*?\](?=\s|$)", re.S), "[parameters: …]"),            # SQLAlchemy bound values
    (re.compile(r"\[SQL:.*?\]", re.S), "[SQL: …]"),
    (re.compile(r"(\w+://)[^:/@\s]+:[^@\s]+@"), r"\1***:***@"),                      # user:password@host
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"(?i)\b(token|secret|password|passwd|pwd|api[_-]?key|session(?:_id)?)\b(\s*[=:]\s*)[^\s,;]+"),
     r"\1\2<redacted>"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer <redacted>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<redacted>"),                          # long tokens / keys
    (re.compile(r"(DETAIL:\s+Key \([^)]*\)=)\([^)]*\)"), r"\1(…)"),                  # Postgres "Key (email)=(x)"
    (re.compile(r"'[^'\n]{41,}'"), "'…'"),                                           # long quoted values
)


def clean_message(text: str) -> str:
    out = f"{text or ''}"
    for pattern, replacement in _CLEANERS:
        out = pattern.sub(replacement, out)
    out = re.sub(r"\s+", " ", out).strip()
    return out[:MESSAGE_LIMIT]


def _our_frames(tb) -> list:
    frames = []
    for frame in traceback.extract_tb(tb):
        path = Path(frame.filename)
        try:
            rel = path.resolve().relative_to(_BACKEND_DIR)
        except (ValueError, OSError):
            continue
        rel_text = str(rel).replace("\\", "/")
        if any(part in rel_text for part in ("site-packages", "venv/", ".venv/")):
            continue
        frames.append(f"{rel_text}:{frame.lineno} in {frame.name}")
    return frames[-MAX_STACK:]


def route_template(request) -> str:
    """/api/tasks/{task_id} rather than /api/tasks/4821 - groups by endpoint
    and keeps ids out of the log."""
    route = request.scope.get("route") if hasattr(request, "scope") else None
    path = getattr(route, "path", None) or getattr(route, "path_format", None)
    if path:
        return path[:300]
    raw = request.url.path if hasattr(request, "url") else "/"
    parts = []
    for part in raw.split("/"):
        if re.fullmatch(r"\d+", part) or re.fullmatch(r"[0-9a-fA-F-]{16,}", part) or len(part) > 40:
            parts.append("{id}")
        else:
            parts.append(part)
    return "/".join(parts)[:300] or "/"


def user_id_from_request(request) -> Optional[int]:
    """The signed session's user id - pure computation, no database or Redis."""
    try:
        state_id = getattr(request.state, "rmw_user_id", None)
        if state_id:
            return int(state_id)
    except Exception:  # noqa: BLE001
        pass
    token = (request.headers.get("x-session-id") or request.cookies.get("session_id") or "").strip()
    if not token or len(token) > 4000:
        return None
    try:
        from auth import SESSION_MAX_AGE_SECONDS, _get_session_serializer

        payload = _get_session_serializer().loads(token, max_age=SESSION_MAX_AGE_SECONDS)
        return int(payload.get("user_id")) if isinstance(payload, dict) and payload.get("user_id") else None
    except Exception:  # noqa: BLE001 - not a signed token (Redis/memory session) or expired
        return None


def new_reference() -> str:
    return "ERR-" + "".join(secrets.choice(_REF_ALPHABET) for _ in range(6))


# --------------------------------------------------------------------------- #
# buffer (memory only, inside the request)
# --------------------------------------------------------------------------- #
_lock = threading.Lock()
_pending: dict = {}
_dropped = 0
_flusher: Optional[threading.Thread] = None
_flush_lock = threading.Lock()
_table_ready = False
_last_error: Optional[str] = None


def _fingerprint(kind: str, method: str, route: str, error_type: str, location: str) -> str:
    raw = "|".join((kind, method, route, error_type or "", location or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _add(*, kind: str, method: str, route: str, error_type: str, message: str, location: str,
         stack: list, status_code: Optional[int], elapsed_ms: Optional[int], user_id: Optional[int],
         reference: Optional[str]) -> None:
    global _dropped
    if not enabled():
        return
    key = _fingerprint(kind, method, route, error_type, location)
    now = datetime.utcnow()
    with _lock:
        entry = _pending.get(key)
        if entry is None:
            if len(_pending) >= MAX_PENDING_KEYS:
                _dropped += 1
                return
            entry = _pending[key] = {
                "kind": kind, "method": method, "route": route, "error_type": error_type,
                "location": location, "stack": stack, "message": message, "status": status_code,
                "count": 0, "first": now, "last": now, "max_ms": None, "total_ms": 0,
                "users": [], "refs": [],
            }
        entry["count"] += 1
        entry["last"] = now
        entry["message"] = message or entry["message"]
        entry["status"] = status_code or entry["status"]
        if stack:
            entry["stack"] = stack
        if elapsed_ms is not None:
            entry["max_ms"] = max(entry["max_ms"] or 0, elapsed_ms)
            entry["total_ms"] += elapsed_ms
        if user_id and user_id not in entry["users"] and len(entry["users"]) < MAX_SAMPLES:
            entry["users"].append(user_id)
        if reference:
            entry["refs"] = (entry["refs"] + [reference])[-MAX_SAMPLES:]
    _ensure_flusher()


def record_exception(request, exc: BaseException, *, elapsed_ms: Optional[int] = None) -> str:
    """A crash. Returns the reference code to show the user. Never raises."""
    reference = new_reference()
    try:
        frames = _our_frames(exc.__traceback__)
        _add(kind="error", method=request.method, route=route_template(request),
             error_type=type(exc).__name__[:160], message=clean_message(str(exc)),
             location=frames[-1] if frames else "", stack=frames, status_code=500,
             elapsed_ms=elapsed_ms, user_id=user_id_from_request(request), reference=reference)
    except Exception:  # noqa: BLE001 - the error log must never cause an error
        logger.debug("server error not recorded", exc_info=True)
    return reference


def record_response(request, status_code: int, elapsed_ms: int) -> None:
    """A handled 5xx answer, or a slow request. Never raises."""
    try:
        if status_code >= 500:
            _add(kind="status", method=request.method, route=route_template(request),
                 error_type=f"HTTP {status_code}", message="", location="", stack=[],
                 status_code=status_code, elapsed_ms=elapsed_ms, user_id=user_id_from_request(request),
                 reference=None)
        elif elapsed_ms >= slow_request_ms():
            _add(kind="slow", method=request.method, route=route_template(request),
                 error_type="slow", message="", location="", stack=[], status_code=status_code,
                 elapsed_ms=elapsed_ms, user_id=user_id_from_request(request), reference=None)
    except Exception:  # noqa: BLE001
        logger.debug("server response not recorded", exc_info=True)


def pending_count() -> int:
    with _lock:
        return len(_pending)


def stats() -> dict:
    with _lock:
        return {"enabled": enabled(), "pending": len(_pending), "dropped": _dropped,
                "flushSeconds": flush_seconds(), "slowMs": slow_request_ms(), "lastError": _last_error}


# --------------------------------------------------------------------------- #
# flushing (own session, never inside a request)
# --------------------------------------------------------------------------- #
def ensure_table(bind) -> None:
    global _table_ready
    if not _table_ready:
        create_tables(bind, [ServerErrorLog.__table__])
        _table_ready = True


def _merge(current, extra, limit, keep_newest=False):
    out = list(current or [])
    for item in extra:
        if item not in out:
            out.append(item)
    return out[-limit:] if keep_newest else out[:limit]


def _put_back(items: dict) -> None:
    global _dropped
    with _lock:
        for key, item in items.items():
            entry = _pending.get(key)
            if entry is None:
                if len(_pending) >= MAX_PENDING_KEYS:
                    _dropped += 1
                    continue
                _pending[key] = item
                continue
            entry["count"] += item["count"]
            entry["first"] = min(entry["first"], item["first"])
            entry["last"] = max(entry["last"], item["last"])
            entry["total_ms"] += item["total_ms"]
            if item["max_ms"] is not None:
                entry["max_ms"] = max(entry["max_ms"] or 0, item["max_ms"])
            entry["users"] = _merge(entry["users"], item["users"], MAX_SAMPLES)
            entry["refs"] = _merge(item["refs"], entry["refs"], MAX_SAMPLES, keep_newest=True)


def flush_now(session_factory=None) -> int:
    """Write the buffer. Returns how many problems were saved. Never raises:
    on failure the items go back into the buffer for the next try."""
    global _last_error
    if not enabled():
        return 0
    with _flush_lock:
        with _lock:
            if not _pending:
                return 0
            items = dict(_pending)
            _pending.clear()
        if session_factory is None:
            import database_config
            session_factory = database_config.OperationalSessionLocal
        db = None
        try:
            db = session_factory()
            ensure_table(db.get_bind())
            for key, item in items.items():
                row = db.query(ServerErrorLog).filter(ServerErrorLog.fingerprint == key).first()
                if row is None:
                    row = ServerErrorLog(fingerprint=key, kind=item["kind"], method=item["method"],
                                         route=item["route"], error_type=item["error_type"],
                                         code_location=item["location"] or None, count=0, total_elapsed_ms=0,
                                         first_seen_at=item["first"], sample_user_ids=[], sample_refs=[],
                                         status="open", reopened_count=0)
                    db.add(row)
                elif row.status == "resolved":
                    row.status, row.reopened_count = "open", int(row.reopened_count or 0) + 1
                row.count = int(row.count or 0) + item["count"]
                row.first_seen_at = min(row.first_seen_at or item["first"], item["first"])
                row.last_seen_at = max(row.last_seen_at or item["last"], item["last"])
                if item["message"]:
                    row.message = item["message"]
                if item["stack"]:
                    row.stack = item["stack"]
                row.last_status = item["status"] or row.last_status
                if item["max_ms"] is not None:
                    row.max_elapsed_ms = max(row.max_elapsed_ms or 0, item["max_ms"])
                row.total_elapsed_ms = int(row.total_elapsed_ms or 0) + int(item["total_ms"] or 0)
                row.sample_user_ids = _merge(row.sample_user_ids, item["users"], MAX_SAMPLES)
                row.sample_refs = _merge(row.sample_refs, item["refs"], MAX_SAMPLES, keep_newest=True)
            db.commit()
            _last_error = None
            return len(items)
        except Exception as exc:  # noqa: BLE001 - logging must never take the app down
            if db is not None:
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
            message = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:300]
            if message != _last_error:
                logger.warning("server errors not saved yet (will retry): %s", clean_message(message))
            _last_error = clean_message(message)
            _put_back(items)
            return 0
        finally:
            if db is not None:
                db.close()


def _flush_loop() -> None:
    import time
    while True:
        time.sleep(flush_seconds())
        flush_now()


def _ensure_flusher() -> None:
    global _flusher
    if _flusher is not None and _flusher.is_alive():
        return
    with _lock:
        if _flusher is not None and _flusher.is_alive():
            return
        _flusher = threading.Thread(target=_flush_loop, name="server-error-log", daemon=True)
        _flusher.start()


atexit.register(flush_now)
