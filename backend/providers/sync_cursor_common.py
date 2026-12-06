"""Round 9 (BUG-B4-04): the providers' sync-cursor get_or_create was check-then-
insert with no conflict handling - two first reports for the same shared account
at once hit the unique index, and an unknown credential_id hit the foreign key;
both were 500s. Shared by heygen / freepik / envato / higgsfield sync.py."""
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError


def create_cursor_safely(db, model, *, credential_id: int, status: str):
    from models_new import ITPortalToolCredential

    if db.query(ITPortalToolCredential.id).filter(ITPortalToolCredential.id == credential_id).first() is None:
        raise HTTPException(status_code=404, detail="Unknown tool account")
    try:
        with db.begin_nested():
            cursor = model(credential_id=credential_id, status=status)
            db.add(cursor)
            db.flush()
    except IntegrityError:
        # Another request created it first - use that row.
        cursor = db.query(model).filter(model.credential_id == credential_id).first()
        if cursor is None:
            raise
    db.commit()
    db.refresh(cursor)
    return cursor
