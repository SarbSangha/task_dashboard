"""
Direct sign-in exceptions (admin-controlled, per user + per tool).

Normally the browser extension only auto-fills a tool's credentials when the
tool was opened from the dashboard's Launch button: that click mints a signed
extension ticket + usage-tracking ticket (it_tools_router.launch_tool) and the
extension refuses to fill without one.

An admin can grant a specific user a "direct sign-in" exception for a specific
tool they are already assigned to. When that user opens the tool directly
(typed URL, bookmark, new tab), the extension asks this router for a launch;
if the grant is active, this router mints exactly the same tickets the
dashboard Launch button would. Everything downstream - credential fill,
session clearing, usage/generation capture - then runs unchanged, because it
cannot tell the difference from a dashboard launch.

Self-contained on purpose: the table is defined here (not in models_new.py)
and created on first use, and every rule about tickets, assignment and
single-seat locking is reused from it_tools_router rather than duplicated.
"""
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import defer, Session

from database_config import Base, get_operational_db
from models_new import ITPortalTool, ITPortalToolCredential, User
from utils.lazy_tables import create_tables
from routers.it_tools_router import (
    EXTENSION_AUTOFILL_TICKET_TTL_SEC,
    USAGE_TRACKING_TICKET_TTL_SEC,
    ExtensionCredentialPayload,
    _add_audit,
    _canonical_tool_slug_for_tool,
    _find_extension_tool,
    _resolve_tool_credential,
    _sign_ticket,
    _single_seat_lock_holder_id,
    _tool_uses_extension_autofill,
)
from services.workplace_access_service import (
    get_current_user_with_workplace_tools_access,
    require_admin_with_workplace_tools_access,
)


router = APIRouter(prefix="/api/it-tools/direct-signin", tags=["IT Tools - Direct Sign-in"])

# Expiry dates are entered by admins in India; evaluate them on IST so a grant
# "valid through 2026-11-30" really lasts until midnight IST, whatever the
# server's own timezone is.
_IST_OFFSET = timedelta(hours=5, minutes=30)


class ITPortalToolDirectSignin(Base):
    __tablename__ = "it_portal_tool_direct_signin"
    __table_args__ = (UniqueConstraint("tool_id", "user_id", name="uq_direct_signin_tool_user"),)

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    enabled = Column(Boolean, nullable=False, default=True)
    expires_on = Column(Date, nullable=True)  # inclusive, IST; NULL = until revoked
    note = Column(Text)
    granted_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


_table_ready = False
_table_lock = threading.Lock()


def _ensure_table(db: Session) -> None:
    global _table_ready
    if _table_ready:
        return
    with _table_lock:
        if not _table_ready:
            create_tables(db.get_bind(), [ITPortalToolDirectSignin.__table__])
            _table_ready = True


def _today_ist() -> date:
    return (datetime.utcnow() + _IST_OFFSET).date()


def _grant_is_active(grant: Optional[ITPortalToolDirectSignin]) -> bool:
    if not grant or not grant.enabled:
        return False
    return grant.expires_on is None or grant.expires_on >= _today_ist()


def _get_grant(db: Session, tool_id: int, user_id: int) -> Optional[ITPortalToolDirectSignin]:
    return (
        db.query(ITPortalToolDirectSignin)
        .filter(ITPortalToolDirectSignin.tool_id == tool_id, ITPortalToolDirectSignin.user_id == user_id)
        .first()
    )


def _serialize_grant(grant: ITPortalToolDirectSignin, tool: Optional[ITPortalTool], user: Optional[User]) -> dict:
    return {
        "id": grant.id,
        "toolId": grant.tool_id,
        "toolName": tool.name if tool else None,
        "userId": grant.user_id,
        "userName": user.name if user else None,
        "userEmail": user.email if user else None,
        "enabled": bool(grant.enabled),
        "expiresOn": grant.expires_on.isoformat() if grant.expires_on else None,
        "active": _grant_is_active(grant),
        "note": grant.note or "",
        "updatedAt": grant.updated_at.isoformat() if grant.updated_at else None,
    }


# ---------------------------------------------------------------- admin ---


class DirectSigninGrantPayload(BaseModel):
    tool_id: int
    user_id: int
    enabled: bool = True
    expires_on: Optional[date] = None
    note: Optional[str] = Field(None, max_length=500)


@router.get("/grants")
def list_direct_signin_grants(
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    """Grants plus, per extension-autofill tool, the users currently assigned
    to it (the only users a grant can be given to)."""
    _ensure_table(db)
    tools = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.is_active == True)  # noqa: E712
        .order_by(ITPortalTool.name.asc())
        .all()
    )
    tools = [tool for tool in tools if _tool_uses_extension_autofill(tool)]
    tool_ids = [tool.id for tool in tools]

    assigned_rows = []
    if tool_ids:
        assigned_rows = (
            db.query(ITPortalToolCredential.tool_id, ITPortalToolCredential.user_id)
            .filter(
                ITPortalToolCredential.tool_id.in_(tool_ids),
                ITPortalToolCredential.scope == "user",
                ITPortalToolCredential.user_id.isnot(None),
                ITPortalToolCredential.is_active == True,  # noqa: E712
            )
            .distinct()
            .all()
        )
    grants = db.query(ITPortalToolDirectSignin).all()

    user_ids = {row.user_id for row in assigned_rows} | {grant.user_id for grant in grants}
    users = {user.id: user for user in db.query(User).options(defer(User.avatar)).filter(User.id.in_(user_ids)).all()} if user_ids else {}
    tools_by_id = {tool.id: tool for tool in tools}

    assigned_by_tool: dict[int, list[dict]] = {}
    for row in assigned_rows:
        user = users.get(row.user_id)
        if not user:
            continue
        assigned_by_tool.setdefault(row.tool_id, []).append(
            {"id": user.id, "name": user.name, "email": user.email, "isActive": bool(user.is_active)}
        )

    return {
        "success": True,
        "tools": [
            {
                "id": tool.id,
                "name": tool.name,
                "slug": _canonical_tool_slug_for_tool(tool),
                "assignedUsers": sorted(assigned_by_tool.get(tool.id, []), key=lambda item: (item["name"] or "").lower()),
            }
            for tool in tools
        ],
        "grants": [
            _serialize_grant(grant, tools_by_id.get(grant.tool_id) or db.get(ITPortalTool, grant.tool_id), users.get(grant.user_id))
            for grant in sorted(grants, key=lambda item: item.updated_at or datetime.min, reverse=True)
        ],
    }


@router.put("/grants")
def upsert_direct_signin_grant(
    payload: DirectSigninGrantPayload,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    _ensure_table(db)
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == payload.tool_id, ITPortalTool.is_active == True).first()  # noqa: E712
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")
    if not _tool_uses_extension_autofill(tool):
        raise HTTPException(status_code=400, detail="This tool does not use extension auto-fill")
    user = db.query(User).filter(User.id == payload.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if payload.enabled and not _resolve_tool_credential(db, tool.id, user.id):
        raise HTTPException(status_code=400, detail=f"{user.name} is not assigned to {tool.name}. Assign the tool first.")

    grant = _get_grant(db, tool.id, user.id)
    if not grant:
        # Round 9 (BUG-B1-10): a double-click / two admins at once both inserted and
        # the second hit uq_direct_signin_tool_user (500). Insert in a savepoint; on a
        # conflict use the row the other request just created.
        from sqlalchemy.exc import IntegrityError

        try:
            with db.begin_nested():
                grant = ITPortalToolDirectSignin(tool_id=tool.id, user_id=user.id)
                db.add(grant)
                db.flush()
        except IntegrityError:
            grant = _get_grant(db, tool.id, user.id)
            if grant is None:
                raise
    grant.enabled = payload.enabled
    grant.expires_on = payload.expires_on
    grant.note = (payload.note or "").strip() or None
    grant.granted_by = current_user.id
    grant.updated_at = datetime.utcnow()

    _add_audit(
        db,
        actor_id=current_user.id,
        action="direct_signin_granted" if payload.enabled else "direct_signin_disabled",
        tool_id=tool.id,
        target_user_id=user.id,
        details={"expiresOn": payload.expires_on.isoformat() if payload.expires_on else None, "note": grant.note},
    )
    db.commit()
    db.refresh(grant)
    return {"success": True, "grant": _serialize_grant(grant, tool, user)}


@router.delete("/grants/{grant_id}")
def delete_direct_signin_grant(
    grant_id: int,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    _ensure_table(db)
    grant = db.query(ITPortalToolDirectSignin).filter(ITPortalToolDirectSignin.id == grant_id).first()
    if not grant:
        raise HTTPException(status_code=404, detail="Grant not found")
    _add_audit(
        db,
        actor_id=current_user.id,
        action="direct_signin_revoked",
        tool_id=grant.tool_id,
        target_user_id=grant.user_id,
        details={},
    )
    db.delete(grant)
    db.commit()
    return {"success": True}


# ------------------------------------------------------------ extension ---


class DirectSigninExtensionPayload(BaseModel):
    tool_slug: Optional[str] = Field(None, max_length=140)
    hostname: Optional[str] = Field(None, max_length=255)
    page_url: Optional[str] = Field(None, max_length=2000)


def _resolve_tool_for_extension(db: Session, payload: DirectSigninExtensionPayload) -> ITPortalTool:
    tool = _find_extension_tool(
        db,
        ExtensionCredentialPayload(tool_slug=payload.tool_slug, hostname=payload.hostname, page_url=payload.page_url),
    )
    if not tool or not _tool_uses_extension_autofill(tool):
        raise HTTPException(status_code=404, detail="No matching tool found for this page")
    return tool


@router.post("/extension/check")
def check_direct_signin(
    payload: DirectSigninExtensionPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    """Cheap, side-effect-free: does this user have an active exception for
    this tool? Used before reusing another open tab's launch."""
    _ensure_table(db)
    tool = _resolve_tool_for_extension(db, payload)
    allowed = _grant_is_active(_get_grant(db, tool.id, current_user.id)) and bool(
        _resolve_tool_credential(db, tool.id, current_user.id)
    )
    return {"success": True, "allowed": allowed, "toolId": tool.id}


@router.post("/extension/launch")
def direct_signin_launch(
    payload: DirectSigninExtensionPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    """Mints the same tickets as POST /api/it-tools/tools/{id}/launch, for a
    user holding an active direct sign-in exception for this tool."""
    _ensure_table(db)
    resolved = _resolve_tool_for_extension(db, payload)
    # Same row lock as launch_tool, so a direct sign-in and a dashboard launch
    # of a single-seat tool can't both win the seat.
    tool = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.id == resolved.id, ITPortalTool.is_active == True)  # noqa: E712
        .with_for_update()
        .first()
    )
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")

    if not _grant_is_active(_get_grant(db, tool.id, current_user.id)):
        raise HTTPException(status_code=403, detail="Launch this tool from the dashboard before auto-fill can run")

    credential = _resolve_tool_credential(db, tool.id, current_user.id)
    if not credential:
        raise HTTPException(status_code=403, detail="You are not assigned to this tool.")

    if tool.single_seat:
        holder_id = _single_seat_lock_holder_id(tool)
        if holder_id and holder_id != current_user.id:
            holder = db.query(User).filter(User.id == holder_id).first()
            holder_label = (holder.name or holder.email) if holder else "another user"
            raise HTTPException(
                status_code=409,
                detail=f"{tool.name} is currently in use by {holder_label}. Ask them to close it, or wait until they're done.",
            )
        tool.active_session_user_id = current_user.id
        tool.active_session_started_at = datetime.utcnow()
        tool.active_session_heartbeat_at = None

    now = int(time.time())
    extension_ticket_expires_at = now + EXTENSION_AUTOFILL_TICKET_TTL_SEC
    usage_tracking_ticket_expires_at = now + USAGE_TRACKING_TICKET_TTL_SEC
    extension_ticket = _sign_ticket(
        {"kind": "extension_autofill", "toolId": tool.id, "userId": current_user.id, "iat": now, "exp": extension_ticket_expires_at}
    )
    usage_tracking_ticket = _sign_ticket(
        {"kind": "tool_usage_tracking", "toolId": tool.id, "userId": current_user.id, "iat": now, "exp": usage_tracking_ticket_expires_at}
    )

    # Recorded as a normal launch so it shows in launch history / reports,
    # tagged with where it came from.
    _add_audit(
        db,
        actor_id=current_user.id,
        action="tool_launched",
        tool_id=tool.id,
        credential_id=credential.id,
        target_user_id=credential.user_id,
        details={
            "launchMode": tool.launch_mode,
            "effectiveLaunchMode": "extension_autofill",
            "credentialScope": credential.scope,
            "launchSource": "direct_signin",
            "pageUrl": (payload.page_url or "")[:500],
        },
    )
    db.commit()

    return {
        "success": True,
        "toolId": tool.id,
        "toolSlug": _canonical_tool_slug_for_tool(tool),
        # Which saved login this launch signs in with, so the extension can
        # keep a session that same login already has open instead of
        # wiping it for a "fresh" one (background-direct-signin.js).
        "credentialId": credential.id,
        "extensionTicket": extension_ticket,
        "extensionTicketExpiresAt": extension_ticket_expires_at,
        "usageTrackingTicket": usage_tracking_ticket,
        "usageTrackingTicketExpiresAt": usage_tracking_ticket_expires_at,
        "serverTime": now,
    }
