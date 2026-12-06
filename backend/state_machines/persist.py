"""Saves what observe.py sees, so lifecycle problems can be reviewed and fixed.

observe.py used to keep its findings only in process memory: gone on every
restart/deploy, separate per worker, and with no way to tell WHICH row or
WHICH code did it. This module keeps a durable log in the
`state_machine_issues` table - one row per distinct problem
(machine, problem, from, to, column) - with:

  * count, first_seen_at, last_seen_at
  * up to MAX_SAMPLES row ids it happened to (the primary key; "new" for a
    row not inserted yet)
  * up to MAX_LOCATIONS places in OUR code that made the write (file:line in
    function) - the thing you actually need to fix it
  * a review state: open / resolved (with who, when, a note). A resolved
    problem that happens again is reopened automatically.

Cost to the app: the observer's listener only adds to an in-memory buffer
(no database work inside a status write). A daemon thread writes the buffer
every FLUSH_SECONDS with its own session, and the admin API flushes before
reading. The buffer is bounded (MAX_PENDING_KEYS distinct problems), so a
database outage can never grow memory without limit; anything over the bound
is counted in `dropped`.

Switches: STATE_MACHINE_PERSIST=off (keep memory-only behaviour),
STATE_MACHINE_FLUSH_SECONDS (default 30). The table is created on first use.
"""

from __future__ import annotations

import atexit
import logging
import os
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

from sqlalchemy import JSON, Column, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy import inspect as sa_inspect

from database_config import Base
from utils.lazy_tables import create_tables

logger = logging.getLogger("state_machines")

MAX_PENDING_KEYS = 500
MAX_SAMPLES = 10
MAX_LOCATIONS = 5
LOCATION_LOOKUPS_PER_KEY = 25        # per flush window: stack walks are cheap, but not free
_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
_SKIP_IN_STACK = (os.sep + "state_machines" + os.sep, os.sep + "site-packages" + os.sep, os.sep + "venv" + os.sep)


class StateMachineIssue(Base):
    __tablename__ = "state_machine_issues"
    __table_args__ = (
        UniqueConstraint("machine", "problem", "from_state", "to_state", "column_name", name="uq_state_machine_issue"),
    )

    id = Column(Integer, primary_key=True, index=True)
    machine = Column(String(80), nullable=False, index=True)
    problem = Column(String(40), nullable=False)          # unknown_state | illegal_transition | leaves_terminal
    from_state = Column(String(120), nullable=False)      # "(new)" for a new row, "?" when not loaded
    to_state = Column(String(120), nullable=False)        # "(null)" for None
    column_name = Column(String(160), nullable=False)     # "Model.column"
    detail = Column(Text)
    count = Column(Integer, nullable=False, default=0)
    first_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    sample_row_ids = Column(JSON)                         # ["123", "new", ...]
    code_locations = Column(JSON)                         # ["routers/x.py:120 in fn", ...]
    status = Column(String(16), nullable=False, default="open", index=True)   # open | resolved
    resolved_at = Column(DateTime)
    resolved_by = Column(Integer)
    resolution_note = Column(Text)
    reopened_count = Column(Integer, nullable=False, default=0)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "machine": self.machine, "problem": self.problem,
            "from": self.from_state, "to": self.to_state, "column": self.column_name,
            "detail": self.detail or "", "count": int(self.count or 0),
            "firstSeenAt": _iso(self.first_seen_at), "lastSeenAt": _iso(self.last_seen_at),
            "sampleRowIds": list(self.sample_row_ids or []), "codeLocations": list(self.code_locations or []),
            "status": self.status, "resolvedAt": _iso(self.resolved_at), "resolvedBy": self.resolved_by,
            "resolutionNote": self.resolution_note or "", "reopenedCount": int(self.reopened_count or 0),
        }


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() + "Z" if value else None


# --------------------------------------------------------------------------- #
# buffer (written by the observer, inside status writes: memory only)
# --------------------------------------------------------------------------- #
_lock = threading.Lock()
_pending: dict = {}           # key -> {"count", "first", "last", "detail", "rows", "locations", "lookups"}
_dropped = 0
_flusher: Optional[threading.Thread] = None
_flush_lock = threading.Lock()   # one flush at a time (thread, API, atexit)
_table_ready = False
_last_error: Optional[str] = None


def _running_tests() -> bool:
    """A backend/tests script (python tests/x.py) or pytest. Their deliberate
    bad transitions must not land in the real Lifecycle Issues list, which
    happened when tests/state_machines_smoke.py imported main and its .env."""
    import sys

    if "pytest" in sys.modules:
        return True
    script = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    tests_dir = Path(_BACKEND_DIR) / "tests"
    return bool(script and tests_dir in script.parents)


def enabled() -> bool:
    """On by default for the app; off by default for tests (a test that checks
    persistence sets STATE_MACHINE_PERSIST=on against its own throwaway database)."""
    raw = (os.getenv("STATE_MACHINE_PERSIST") or "").strip().lower()
    if raw:
        return raw not in ("off", "0", "false", "no")
    return not _running_tests()


def flush_seconds() -> float:
    try:
        return max(0.05, float(os.getenv("STATE_MACHINE_FLUSH_SECONDS") or 30))
    except ValueError:
        return 30.0


def _row_id(target) -> str:
    """The row's primary key WITHOUT touching the database (no lazy load)."""
    try:
        identity = sa_inspect(target).identity
    except Exception:  # noqa: BLE001
        return "?"
    if not identity:
        return "new"
    return ",".join(str(part) for part in identity)


def _code_location() -> Optional[str]:
    """The innermost frame in this app's own code that made the write."""
    for frame in reversed(traceback.extract_stack(limit=60)[:-3]):
        name = frame.filename
        if not name.startswith(_BACKEND_DIR) or any(part in name for part in _SKIP_IN_STACK):
            continue
        rel = name[len(_BACKEND_DIR):].lstrip("\\/").replace("\\", "/")
        return f"{rel}:{frame.lineno} in {frame.name}"
    return None


def record(key: tuple, detail: str, target) -> None:
    """Called by the observer for every write a machine does not allow."""
    global _dropped
    if not enabled():
        return
    now = datetime.utcnow()
    row_id = _row_id(target)
    with _lock:
        entry = _pending.get(key)
        if entry is None:
            if len(_pending) >= MAX_PENDING_KEYS:
                _dropped += 1
                return
            entry = _pending[key] = {"count": 0, "first": now, "last": now, "detail": detail,
                                     "rows": [], "locations": [], "lookups": 0}
        entry["count"] += 1
        entry["last"] = now
        if row_id not in entry["rows"] and len(entry["rows"]) < MAX_SAMPLES:
            entry["rows"].append(row_id)
        want_location = len(entry["locations"]) < MAX_LOCATIONS and entry["lookups"] < LOCATION_LOOKUPS_PER_KEY
        if want_location:
            entry["lookups"] += 1
    if want_location:
        location = _code_location()
        if location:
            with _lock:
                if location not in entry["locations"] and len(entry["locations"]) < MAX_LOCATIONS:
                    entry["locations"].append(location)
    _ensure_flusher()


def pending_count() -> int:
    with _lock:
        return len(_pending)


def stats() -> dict:
    with _lock:
        return {"persist": enabled(), "pending": len(_pending), "dropped": _dropped,
                "flushSeconds": flush_seconds(), "lastError": _last_error}


# --------------------------------------------------------------------------- #
# flushing (own session, never inside a request's write)
# --------------------------------------------------------------------------- #
def ensure_table(bind) -> None:
    global _table_ready
    if not _table_ready:
        create_tables(bind, [StateMachineIssue.__table__])
        _table_ready = True


def _merge_list(current, extra, limit):
    out = list(current or [])
    for item in extra:
        if item not in out and len(out) < limit:
            out.append(item)
    return out


def _put_back(items: dict) -> None:
    """Return unsaved items to the buffer (still bounded)."""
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
            entry["rows"] = _merge_list(entry["rows"], item["rows"], MAX_SAMPLES)
            entry["locations"] = _merge_list(entry["locations"], item["locations"], MAX_LOCATIONS)


def flush_now(session_factory=None) -> int:
    """Write the buffer to the table. Returns how many problems were saved.
    Never raises: on failure the items go back into the buffer for next time."""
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
            for (machine, problem, old, new, where), item in items.items():
                row = (db.query(StateMachineIssue)
                       .filter_by(machine=machine, problem=problem, from_state=old, to_state=new, column_name=where)
                       .first())
                if row is None:
                    row = StateMachineIssue(machine=machine, problem=problem, from_state=old, to_state=new,
                                            column_name=where, count=0, first_seen_at=item["first"],
                                            sample_row_ids=[], code_locations=[], status="open", reopened_count=0)
                    db.add(row)
                elif row.status == "resolved":
                    # It happened again after someone marked it fixed.
                    row.status, row.reopened_count = "open", int(row.reopened_count or 0) + 1
                row.count = int(row.count or 0) + item["count"]
                row.first_seen_at = min(row.first_seen_at or item["first"], item["first"])
                row.last_seen_at = max(row.last_seen_at or item["last"], item["last"])
                row.detail = item["detail"]
                row.sample_row_ids = _merge_list(row.sample_row_ids, item["rows"], MAX_SAMPLES)
                row.code_locations = _merge_list(row.code_locations, item["locations"], MAX_LOCATIONS)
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
                logger.warning("state machine issues not saved yet (will retry): %s", message)
            _last_error = message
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
    """Start the background writer the first time there is something to write."""
    global _flusher
    if _flusher is not None and _flusher.is_alive():
        return
    with _lock:
        if _flusher is not None and _flusher.is_alive():
            return
        _flusher = threading.Thread(target=_flush_loop, name="state-machine-issues", daemon=True)
        _flusher.start()


atexit.register(flush_now)
