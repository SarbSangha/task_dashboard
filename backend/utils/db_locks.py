"""Transaction-scoped locks for check-then-insert code paths (BUG-001 in
AUDIT_REPORT.md).

pg_advisory_xact_lock is held until the surrounding transaction commits or
rolls back, so two requests for the same key run their "look for an existing
row, else insert" one after the other instead of both inserting. Being
transaction-scoped it works through a transaction-mode pooler (Supabase /
Hyperdrive). On SQLite (local tests) it is a no-op.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session


def xact_lock(db: Session, *parts) -> None:
    """Serialize on the key built from `parts` until this transaction ends."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return
    key = ":".join("" if p is None else str(p) for p in parts)
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
