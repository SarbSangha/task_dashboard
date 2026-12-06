"""Race-safe insert of chat read receipts (BUG-011 in AUDIT_REPORT.md).

The client sends "delivered" and "read" at the same moment, so two requests can
both see "no receipt yet" and both insert the same (scope, message_id, user_id)
-> unique violation -> HTTP 500. Inserts run in a savepoint; on a clash the
receipt the other request just created is updated instead.
"""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models_new import ChatMessageReadReceipt


def insert_receipts_safely(db: Session, rows: list, *, scope: str, user_id: int, now, mark_seen: bool) -> None:
    if not rows:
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
