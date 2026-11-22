"""Create tables on first use, safely across processes.

Routers whose tables are created lazily (production runs with startup schema
sync off) used to guard ``Table.create(checkfirst=True)`` with a
``threading.Lock``. That only serialises threads inside ONE process. When two
server processes handle their first request at the same moment, both see "no
table", both run CREATE TABLE, and Postgres rejects the loser with::

    UniqueViolation: duplicate key value violates unique constraint
    "pg_type_typname_nsp_index"

``create_tables`` fixes that two ways:

* On Postgres it holds a transaction-scoped advisory lock while checking and
  creating, so only one process at a time runs the DDL; the others wait,
  then find the tables already there.
* As a fallback (other databases, or anything the lock does not cover), a
  create error is ignored when every table turns out to exist afterwards.
"""
from __future__ import annotations

import zlib
from typing import Iterable

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError


def _lock_key(tables) -> int:
    names = ",".join(sorted(t.name for t in tables))
    # Signed 32-bit, well inside pg_advisory_xact_lock's bigint range.
    return zlib.crc32(f"lazy_tables:{names}".encode()) - 2**31


def create_tables(bind, tables: Iterable) -> None:
    """Create each table (``Table`` objects, in dependency order) if missing."""
    tables = list(tables)
    engine = getattr(bind, "engine", bind)
    try:
        with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _lock_key(tables)})
            for table in tables:
                table.create(bind=conn, checkfirst=True)
    except DBAPIError:
        # Another process won a race the lock did not cover - fine as long as
        # the tables now exist; otherwise it is a real error.
        inspector = sa_inspect(engine)
        if not all(inspector.has_table(t.name, schema=t.schema) for t in tables):
            raise
