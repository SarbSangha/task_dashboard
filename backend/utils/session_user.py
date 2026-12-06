"""One optional-session dependency for routers that answer 401 themselves
(tasks, drafts, archive, activity) - CHK-001 in AUDIT_REPORT.md.

The four routers each had a copy that wrapped resolve_session_user in a bare
`except: return None`. A database pool timeout or a Redis blip therefore
became "not logged in" -> HTTP 401, and the dashboard logs the user out on any
401: one overload turned into a mass logout and a re-login stampede that made
the overload worse.

This version returns None only for a real authentication failure (no token,
or an HTTPException 401 from the session check). Everything else - pool
exhaustion, Redis unavailable, database errors - propagates to main.py's
handlers, which answer 503 + Retry-After. It also checks the session
fingerprint like routers.auth_router.get_current_user (SEC-056).
"""

from typing import Optional

from fastapi import Cookie, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from auth import create_session_fingerprint, get_request_session_token, resolve_session_user
from database_config import get_operational_db
from models_new import User


def get_optional_session_user(
    request: Request,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
    db: Session = Depends(get_operational_db),
) -> Optional[User]:
    resolved_session_id = get_request_session_token(session_id, x_session_id)
    if not resolved_session_id:
        return None
    try:
        return resolve_session_user(
            resolved_session_id,
            db,
            session_fingerprint=create_session_fingerprint(request.headers.get("user-agent")),
            raise_on_missing=False,
        )
    except HTTPException as exc:
        if exc.status_code == 401:
            return None
        raise
