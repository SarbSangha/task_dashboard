"""Fixed-window counters in the database (ARCH-006, round 10).

The login / forgot-password rate limits use Redis when it is configured. Without Redis
they fell back to a dict in each worker's memory, so with 2 workers every limit was
twice as loose (and a restart reset it). This is the shared fallback: one row per key,
counted with a single atomic INSERT ... ON CONFLICT DO UPDATE ... RETURNING (Postgres,
and SQLite >= 3.35 for the tests), so concurrent requests on any worker see one count.
"""

import random
from datetime import datetime, timedelta

from sqlalchemy import text

import database_config

_BUMP_SQL = text(
    "INSERT INTO rate_limit_counters (key, count, window_ends_at) VALUES (:key, 1, :ends) "
    "ON CONFLICT (key) DO UPDATE SET "
    "count = CASE WHEN rate_limit_counters.window_ends_at <= :now THEN 1 ELSE rate_limit_counters.count + 1 END, "
    "window_ends_at = CASE WHEN rate_limit_counters.window_ends_at <= :now THEN :ends "
    "ELSE rate_limit_counters.window_ends_at END "
    "RETURNING count"
)


def bump(key: str, window_seconds: int) -> int:
    """Count one hit for `key` in its current window; returns the count so far."""
    now = datetime.utcnow()
    with database_config.OperationalSessionLocal() as db:
        count = db.execute(_BUMP_SQL, {"key": key[:120], "ends": now + timedelta(seconds=window_seconds), "now": now}).scalar()
        if random.random() < 0.01:  # keep the table small: expired windows can never matter again
            db.execute(text("DELETE FROM rate_limit_counters WHERE window_ends_at <= :now"), {"now": now})
        db.commit()
        return int(count or 0)


def read(key: str) -> int:
    """The count in `key`'s current window (0 when none or expired)."""
    with database_config.OperationalSessionLocal() as db:
        value = db.execute(
            text("SELECT count FROM rate_limit_counters WHERE key = :key AND window_ends_at > :now"),
            {"key": key[:120], "now": datetime.utcnow()},
        ).scalar()
        return int(value or 0)


# Round 11 (PERF-R11-B1-07): a login used to open 3-5 separate sessions (one per bump / read),
# each a new pooler connection, one after the other. These do all of one step's counter work
# in ONE session: the attempt check, and the failure record.
_READ_MANY_SQL = text("SELECT key, count FROM rate_limit_counters WHERE key IN :keys AND window_ends_at > :now").bindparams(
    __import__("sqlalchemy").bindparam("keys", expanding=True))


def bump_and_read(bump_key: str, window_seconds: int, read_keys: list[str]) -> tuple[int, dict]:
    """Count one hit for bump_key and read the current counts of read_keys - one session.
    Returns (bump_key's count, {read key: count}) with 0 for keys that have no live window."""
    now = datetime.utcnow()
    keys = [k[:120] for k in read_keys]
    with database_config.OperationalSessionLocal() as db:
        count = db.execute(_BUMP_SQL, {"key": bump_key[:120], "ends": now + timedelta(seconds=window_seconds), "now": now}).scalar()
        rows = dict(db.execute(_READ_MANY_SQL, {"keys": keys, "now": now}).all()) if keys else {}
        db.commit()
    return int(count or 0), {k: int(rows.get(k[:120]) or 0) for k in read_keys}


def bump_many(items: list[tuple[str, int]]) -> list[int]:
    """Count one hit for each (key, window seconds) - one session."""
    now = datetime.utcnow()
    out = []
    with database_config.OperationalSessionLocal() as db:
        for key, window_seconds in items:
            out.append(int(db.execute(_BUMP_SQL, {"key": key[:120], "ends": now + timedelta(seconds=window_seconds),
                                                  "now": now}).scalar() or 0))
        db.commit()
    return out


def clear(*keys: str) -> None:
    """Forget these counters (round 11, SEC-R11-B1-04: a correct login resets them)."""
    if not keys:
        return
    stmt = text("DELETE FROM rate_limit_counters WHERE key IN :keys").bindparams(
        __import__("sqlalchemy").bindparam("keys", expanding=True))
    with database_config.OperationalSessionLocal() as db:
        db.execute(stmt, {"keys": [k[:120] for k in keys]})
        db.commit()

