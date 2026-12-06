"""Race-safe insert of chat read receipts (BUG-011 in AUDIT_REPORT.md).

The client sends "delivered" and "read" at the same moment, so two requests can
both see "no receipt yet" and both insert the same (scope, message_id, user_id).

Round 11 (PERF-R11-B2-06): the loser of that race used to redo the whole batch one row at a
time (a SAVEPOINT + INSERT + 1-2 UPDATEs per message - 20,000 round trips for a long group
history). Receipts are now written with one INSERT ... ON CONFLICT DO UPDATE per chunk of
RECEIPT_CHUNK rows (Postgres and SQLite): a clash simply fills in the missing timestamps of
the receipt the other request created. Other databases keep the old per-row fallback.
"""

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models_new import ChatMessageReadReceipt

RECEIPT_CHUNK = 1000
_UNIQUE = ["message_scope", "message_id", "user_id"]


def _upsert_insert(db: Session):
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        return None
    return insert


def insert_receipts_safely(db: Session, rows: list, *, scope: str, user_id: int, now, mark_seen: bool) -> None:
    if not rows:
        return
    insert = _upsert_insert(db)
    if insert is not None:
        table = ChatMessageReadReceipt.__table__
        for start in range(0, len(rows), RECEIPT_CHUNK):
            stmt = insert(table).values(rows[start:start + RECEIPT_CHUNK])
            excluded = stmt.excluded
            updates = {"delivered_at": func.coalesce(table.c.delivered_at, excluded.delivered_at)}
            if mark_seen:
                updates["seen_at"] = func.coalesce(table.c.seen_at, excluded.seen_at)
            db.execute(stmt.on_conflict_do_update(index_elements=_UNIQUE, set_=updates))
        return
    try:
        with db.begin_nested():
            db.bulk_insert_mappings(ChatMessageReadReceipt, rows)
        return
    except IntegrityError:
        pass
    for values in rows:
        try:
            with db.begin_nested():
                db.bulk_insert_mappings(ChatMessageReadReceipt, [values])
            continue
        except IntegrityError:
            pass
        base = db.query(ChatMessageReadReceipt).filter(
            ChatMessageReadReceipt.message_scope == scope,
            ChatMessageReadReceipt.user_id == user_id,
            ChatMessageReadReceipt.message_id == values["message_id"],
        )
        base.filter(ChatMessageReadReceipt.delivered_at.is_(None)).update({"delivered_at": now}, synchronize_session=False)
        if mark_seen:
            base.filter(ChatMessageReadReceipt.seen_at.is_(None)).update({"seen_at": now}, synchronize_session=False)
