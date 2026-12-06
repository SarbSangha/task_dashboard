"""Who may push media bytes / a media URL for a captured generation or download
(SEC-029 in AUDIT_REPORT.md).

The media-push endpoints (/capture/audio, /capture/download-media,
/capture/adaptation-media) had no authentication at all: anyone who knew or
guessed a clip / event id could store arbitrary bytes as that generation's
asset and set its media URL. They now require the dashboard session (the
extension already sends X-Session-Id + cookies on every push), and the caller
must be the row's owner, an admin, or someone assigned to that tool - the last
case keeps shared company accounts working (a teammate playing a clip in the
shared account pushes it for the original capturer).
"""

from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models_new import User


def ensure_can_push_media(db: Session, user: User, *, tool_id: Optional[int], owner_user_id: Optional[int]) -> None:
    # Round 9 (SEC-B4-06): an unowned row (ownership not resolved yet - common for
    # shared-account captures) used to accept media from ANY logged-in employee.
    # Now it needs the same tool assignment as someone else's row.
    if owner_user_id == user.id or getattr(user, "is_admin", False):
        return
    if tool_id:
        from routers.it_tools_router import _resolve_tool_credential

        if _resolve_tool_credential(db, tool_id, user.id) is not None:
            return
    raise HTTPException(status_code=403, detail="You can only add media for your own captures or tools assigned to you")


def find_capture_event(db: Session, model, *, provider: str, client_event_id: str, tool, user: User):
    """Round 9 (PERF-B4-07): the media-push lookup used client_event_id alone, which
    the only index (provider, credential_id, client_event_id) cannot seek - a scan per
    download push. Try the full key (the caller's own account) first; fall back to the
    old lookup so a push from a teammate on another account still finds its event."""
    if tool is not None:
        from routers.it_tools_router import _resolve_tool_credential

        credential = _resolve_tool_credential(db, tool.id, user.id)
        if credential is not None:
            event = (
                db.query(model)
                .filter(model.provider == provider, model.credential_id == credential.id,
                        model.client_event_id == client_event_id)
                .order_by(model.id.desc())
                .first()
            )
            if event is not None:
                return event
    return db.query(model).filter(model.client_event_id == client_event_id).order_by(model.id.desc()).first()
