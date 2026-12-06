from datetime import datetime
from typing import List, Optional

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import defer, Session, selectinload

from database_config import get_operational_db
from models_new import DepartmentDirectory, User, UserApprovalRequest
from auth import get_password_hash, revoke_user_sessions
from services.admin_workflow_service import (
    invalidate_admin_user_ids_cache,
    pending_password_change_for_request,
    push_admin_realtime_event,
    sanitize_request_payload,
)
from services.feature_access_service import (
    FEATURE_LABELS,
    GATED_FEATURES,
    feature_access_map,
    is_feature_exempt,
    normalize_feature,
    notify_feature_access_changed,
    set_feature_access,
    SECTION_LABELS,
    normalize_section,
    section_visibility_map,
    set_section_visible,
)
from services.role_service import ADMIN_ROLE, grant_role, is_super_admin, revoke_role, user_role_names
from services.tool_access_cleanup import release_tool_access
from utils.cache import invalidate_pattern
from utils.datetime_utils import serialize_utc_datetime
from utils.permissions import has_any_role, require_admin


router = APIRouter(prefix="/api/admin", tags=["Admin"])
AUTH_DEPARTMENTS_CACHE_PATTERN = "cache:auth_departments:*"


class RejectPayload(BaseModel):
    reason: str = Field(..., min_length=2)


class ReviewPayload(BaseModel):
    approve: bool = True
    notes: Optional[str] = None


class DeleteUserPayload(BaseModel):
    reason: Optional[str] = None


class AdminPasswordChangePayload(BaseModel):
    new_password: str = Field(..., min_length=8)


class DepartmentCreatePayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)


class WorkplacePolicyPayload(BaseModel):
    enforce_active_task_policy: bool


class BulkWorkplacePolicyPayload(BaseModel):
    user_ids: List[int] = Field(..., min_length=1)
    enforce_active_task_policy: bool


class AdminAccessPayload(BaseModel):
    enabled: bool


# Positions the signup form offers; Position drives the hod/spoc/faculty roles
# (utils/permissions.resolve_roles), so it is a closed list here too.
ADMIN_EDITABLE_POSITIONS = ("NORMAL", "HOD", "SPOC", "FACULTY")


class AdminUserProfilePayload(BaseModel):
    # Every field optional: only the ones sent are changed.
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    email: Optional[EmailStr] = None
    employee_id: Optional[str] = Field(default=None, max_length=60)
    department: Optional[str] = Field(default=None, max_length=120)
    position: Optional[str] = Field(default=None, max_length=40)


class FeatureAccessPayload(BaseModel):
    feature: str = Field(..., min_length=1, max_length=80)
    enabled: bool


class BulkFeatureAccessPayload(BaseModel):
    user_ids: List[int] = Field(..., min_length=1)
    feature: str = Field(..., min_length=1, max_length=80)
    enabled: bool


def _serialize_user(user: User, approval_status: str) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "employeeId": user.employee_id,
        "department": user.department,
        "position": user.position,
        "roles": sorted(user_role_names(user)),
        "isActive": user.is_active,
        "isDeleted": bool(getattr(user, "is_deleted", False)),
        "isAdmin": has_any_role(user, {ADMIN_ROLE}),
        "isSuperAdmin": is_super_admin(user),
        "approvalStatus": approval_status,
        "approvedBy": user.approved_by,
        "approvedAt": serialize_utc_datetime(user.approved_at),
        "rejectionReason": user.rejection_reason,
        "deletedBy": user.deleted_by,
        "deletedAt": serialize_utc_datetime(user.deleted_at),
        "deletedReason": user.deleted_reason,
        "createdAt": serialize_utc_datetime(user.created_at),
        "lastLogin": serialize_utc_datetime(user.last_login),
        "enforceActiveTaskPolicy": bool(getattr(user, "enforce_active_task_policy", False)),
        # {"rmw_data": bool, "buffer": bool} - reads True for every feature on
        # admins, who bypass the grant table entirely.
        "featureAccess": feature_access_map(user),
        # Default-visible sidebar sections; False where an admin hid one.
        "sectionVisibility": section_visibility_map(user),
        "isFeatureExempt": is_feature_exempt(user),
    }


def _serialize_department(department: DepartmentDirectory, member_count: int = 0) -> dict:
    return {
        "id": department.id,
        "name": department.name,
        "isActive": bool(department.is_active),
        "memberCount": int(member_count or 0),
        "createdAt": serialize_utc_datetime(department.created_at),
        "updatedAt": serialize_utc_datetime(department.updated_at),
    }


def _get_signup_request(db: Session, user_id: int) -> Optional[UserApprovalRequest]:
    return (
        db.query(UserApprovalRequest)
        .filter(
            UserApprovalRequest.user_id == user_id,
            UserApprovalRequest.request_type == "signup",
        )
        .order_by(UserApprovalRequest.created_at.desc())
        .first()
    )


def _guard_super_admin(target: User, current_user: User, action: str) -> None:
    if is_super_admin(target) and target.id != current_user.id:
        raise HTTPException(status_code=403, detail=f"The super admin account cannot be {action}")


def _archive_deleted_user_identity(user: User) -> None:
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    if user.email and "@archived.local" not in user.email:
        user.email = f"deleted+{user.id}.{timestamp}@archived.local"
    if user.employee_id and "-DEL-" not in user.employee_id:
        user.employee_id = f"{user.employee_id}-DEL-{user.id}-{timestamp}"


@router.get("/pending-signups")
def pending_signups(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    users = []
    rows = (
        db.query(UserApprovalRequest, User)
        .join(User, User.id == UserApprovalRequest.user_id)
        .filter(
            UserApprovalRequest.request_type == "signup",
            UserApprovalRequest.status == "pending",
            User.is_deleted == False,
        )
        .order_by(UserApprovalRequest.created_at.asc())
        .all()
    )

    for req, user in rows:
        item = _serialize_user(user, "pending")
        item["requestId"] = req.id
        item["requestCreatedAt"] = serialize_utc_datetime(req.created_at)
        users.append(item)

    return {"success": True, "count": len(users), "users": users}


@router.get("/requests/pending")
def pending_requests(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    rows = (
        db.query(UserApprovalRequest, User)
        .join(User, User.id == UserApprovalRequest.user_id)
        .filter(UserApprovalRequest.status == "pending")
        .filter(User.is_deleted == False)
        .order_by(UserApprovalRequest.created_at.asc())
        .all()
    )
    items = []
    for req, user in rows:
        items.append(
            {
                "requestId": req.id,
                "requestType": req.request_type,
                "status": req.status,
                "payload": sanitize_request_payload(req.request_type, req.payload_json),
                "createdAt": serialize_utc_datetime(req.created_at),
                "user": _serialize_user(user, req.status),
            }
        )
    return {"success": True, "count": len(items), "requests": items}


@router.post("/approve-user/{user_id}")
def approve_user(
    user_id: int,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot approve a deleted user")

    user.is_active = True
    user.approved_by = current_user.id
    user.approved_at = datetime.utcnow()
    user.rejection_reason = None

    req = _get_signup_request(db, user_id)
    if req and req.status == "pending":
        req.status = "approved"
        req.reviewed_by = current_user.id
        req.reviewed_at = datetime.utcnow()
        req.review_notes = "Approved by admin"

    db.commit()
    db.refresh(user)
    return {"success": True, "message": "User approved", "user": _serialize_user(user, "approved")}


@router.post("/reject-user/{user_id}")
def reject_user(
    user_id: int,
    payload: RejectPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot reject a deleted user")
    # Round 9 (SEC-B1-09): same protection as deactivate-user - reject-user could
    # switch off the super admin, and left the rejected user's sessions working.
    if is_super_admin(user):
        raise HTTPException(status_code=403, detail="The super admin account cannot be rejected")

    user.is_active = False
    user.rejection_reason = payload.reason
    revoke_user_sessions(db, user.id)

    req = _get_signup_request(db, user_id)
    if req and req.status == "pending":
        req.status = "rejected"
        req.reviewed_by = current_user.id
        req.reviewed_at = datetime.utcnow()
        req.review_notes = payload.reason

    db.commit()
    db.refresh(user)
    return {"success": True, "message": "User rejected", "user": _serialize_user(user, "rejected")}


@router.post("/requests/{request_id}/review")
def review_request(
    request_id: int,
    payload: ReviewPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    try:
        req = (
            db.query(UserApprovalRequest)
            .filter(UserApprovalRequest.id == request_id)
            .with_for_update()
            .first()
        )
        if not req:
            raise HTTPException(status_code=404, detail="Request not found")
        if req.status != "pending":
            raise HTTPException(status_code=400, detail="Request already reviewed")

        user = db.query(User).filter(User.id == req.user_id).with_for_update().first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if user.is_deleted:
            raise HTTPException(status_code=400, detail="Cannot review requests for deleted users")

        req.status = "approved" if payload.approve else "rejected"
        req.reviewed_at = datetime.utcnow()
        req.reviewed_by = current_user.id
        req.review_notes = payload.notes

        if payload.approve:
            if req.request_type == "signup":
                user.is_active = True
                user.approved_by = current_user.id
                user.approved_at = datetime.utcnow()
                user.rejection_reason = None
            elif req.request_type == "profile_update":
                from routers.auth_router import apply_profile_update  # round 9 (SEC-B1-02); lazy import

                apply_profile_update(db, user, req.payload_json or {})
            elif req.request_type == "password_change":
                pending_password = pending_password_change_for_request(db, req)
                if not pending_password or pending_password.status != "pending":
                    raise HTTPException(status_code=400, detail="Password change request is missing password data")
                if pending_password.expires_at and pending_password.expires_at < datetime.utcnow():
                    # Round 9 (BUG-B1-07): keep the outcome - the raise below used to be
                    # rolled back, so the request stayed 'pending' and kept failing.
                    pending_password.status = "expired"
                    pending_password.consumed_at = datetime.utcnow()
                    req.status = "rejected"
                    req.review_notes = "Expired before it was approved - the user can submit a new request"
                    db.commit()
                    raise HTTPException(status_code=400, detail="Password change request has expired")
                user.hashed_password = pending_password.password_hash
                pending_password.status = "approved"
                pending_password.consumed_at = datetime.utcnow()
                revoke_user_sessions(db, user.id)
        else:
            if req.request_type == "password_change":
                pending_password = pending_password_change_for_request(db, req)
                if pending_password and pending_password.status == "pending":
                    pending_password.status = "rejected"
                    pending_password.consumed_at = datetime.utcnow()
            if req.request_type == "signup":
                # Fix-check (round 9, SEC-B1-09): the same protection as
                # reject-user / deactivate-user - rejecting a (stale) signup
                # request must not switch off the super admin.
                if is_super_admin(user):
                    raise HTTPException(status_code=403, detail="The super admin account cannot be rejected")
                user.is_active = False
                user.rejection_reason = payload.notes or "Request rejected by admin"
                revoke_user_sessions(db, user.id)

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Request review could not be completed because of a duplicate value")
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=503, detail="Request review database unavailable")

    push_admin_realtime_event(
        db,
        "admin_request_reviewed",
        "Request Reviewed",
        f"{req.request_type} request was {req.status}.",
        {
            "requestType": req.request_type,
            "requestId": req.id,
            "status": req.status,
            "userId": user.id,
            "userEmail": user.email,
            "reviewedBy": current_user.id,
        },
    )
    return {"success": True, "message": f"Request {req.status}"}


@router.post("/deactivate-user/{user_id}")
def deactivate_user(
    user_id: int,
    payload: Optional[RejectPayload] = None,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="User account is deleted")
    if is_super_admin(user):
        raise HTTPException(status_code=403, detail="The super admin account cannot be deactivated")
    # Round 11 (BUG-R11-F3-04): the same rules as the Login Access row buttons, enforced here -
    # the bulk "Disable Login" sent every selected row, so an admin could lock out themselves
    # and the other admins in one click.
    if user.id == current_user.id:
        raise HTTPException(status_code=400, detail="You can't remove your own login access")
    if (getattr(user, "is_admin", False) or ADMIN_ROLE in user_role_names(user)) and not is_super_admin(current_user):
        raise HTTPException(status_code=403, detail="Remove this person's admin access before disabling their login")
    user.is_active = False
    if payload and payload.reason:
        user.rejection_reason = payload.reason
    revoke_user_sessions(db, user.id)
    # Round 9 (SEC-B3-06): free any single-seat tool lock they hold (seats are kept -
    # deactivation can be undone - but the lock must not block colleagues).
    from models_new import ITPortalTool

    for tool in db.query(ITPortalTool).filter(ITPortalTool.active_session_user_id == user.id).all():
        tool.active_session_user_id = None
        tool.active_session_started_at = None
        tool.active_session_heartbeat_at = None
    db.commit()
    push_admin_realtime_event(
        db,
        "admin_user_access_changed",
        "Login Access Removed",
        f"Login access removed for {user.name}.",
        {
            "userId": user.id,
            "userEmail": user.email,
            "userName": user.name,
            "isActive": False,
            "reason": payload.reason if payload and payload.reason else None,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "message": "User login access removed"}


@router.post("/activate-user/{user_id}")
def activate_user(
    user_id: int,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot restore login for deleted account")
    user.is_active = True
    user.rejection_reason = None
    # Fix-check (round 9): restoring access also closes a still-pending signup
    # request, so it can't be "rejected" later and switch the account off again.
    req = _get_signup_request(db, user_id)
    if req and req.status == "pending":
        req.status = "approved"
        req.reviewed_by = current_user.id
        req.reviewed_at = datetime.utcnow()
        req.review_notes = "Closed: login access restored by admin"
    db.commit()
    push_admin_realtime_event(
        db,
        "admin_user_access_changed",
        "Login Access Restored",
        f"Login access restored for {user.name}.",
        {
            "userId": user.id,
            "userEmail": user.email,
            "userName": user.name,
            "isActive": True,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "message": "User login access restored"}


@router.post("/delete-user/{user_id}")
def delete_user_account(
    user_id: int,
    payload: Optional[DeleteUserPayload] = None,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="User is already deleted")
    if is_super_admin(user):
        raise HTTPException(status_code=403, detail="The super admin account cannot be deleted")

    user.is_deleted = True
    user.is_active = False
    user.deleted_at = datetime.utcnow()
    user.deleted_by = current_user.id
    user.deleted_reason = (payload.reason.strip() if payload and payload.reason else None) or "Deleted by admin"
    user.rejection_reason = user.deleted_reason
    _archive_deleted_user_identity(user)

    pending_rows = db.query(UserApprovalRequest).filter(
        UserApprovalRequest.user_id == user.id,
        UserApprovalRequest.status == "pending",
    ).all()
    for row in pending_rows:
        row.status = "rejected"
        row.reviewed_at = datetime.utcnow()
        row.reviewed_by = current_user.id
        row.review_notes = f"Account deleted by admin. {user.deleted_reason}"

    # Their tool seats and single-seat locks go with the account.
    release_tool_access(db, user.id, current_user.id)
    revoke_user_sessions(db, user.id)
    db.commit()
    push_admin_realtime_event(
        db,
        "admin_user_deleted",
        "User Account Deleted",
        f"{user.name} account was deleted.",
        {
            "userId": user.id,
            "userEmail": user.email,
            "userName": user.name,
            "deletedAt": serialize_utc_datetime(user.deleted_at),
            "deletedReason": user.deleted_reason,
            "deletedBy": current_user.id,
        },
    )
    return {"success": True, "message": "User account deleted permanently"}


@router.post("/users/{user_id}/password")
def admin_change_user_password(
    user_id: int,
    payload: AdminPasswordChangePayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot change password for a deleted account")
    _guard_super_admin(user, current_user, "reset by another admin")

    user.hashed_password = get_password_hash(payload.new_password)
    revoke_user_sessions(db, user.id)
    db.commit()

    push_admin_realtime_event(
        db,
        "admin_user_password_changed",
        "User Password Changed",
        f"Password updated for {user.name}.",
        {
            "userId": user.id,
            "userEmail": user.email,
            "userName": user.name,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "message": "User password updated successfully"}


@router.post("/users/{user_id}/admin-access")
def set_user_admin_access(
    user_id: int,
    payload: AdminAccessPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot change admin access for a deleted account")

    if payload.enabled:
        if not user.is_active:
            raise HTTPException(status_code=400, detail="Restore login access before granting admin access")
        user.is_admin = True
        grant_role(db, user, ADMIN_ROLE)
    else:
        if is_super_admin(user):
            raise HTTPException(status_code=403, detail="Admin access cannot be removed from the super admin")
        if user.id == current_user.id:
            raise HTTPException(status_code=400, detail="You cannot remove your own admin access")
        user.is_admin = False
        # "root" was only ever handed out alongside admin by the bootstrap.
        revoke_role(db, user, ADMIN_ROLE)
        revoke_role(db, user, "root")

    db.commit()
    db.refresh(user)
    invalidate_admin_user_ids_cache()
    push_admin_realtime_event(
        db,
        "admin_user_role_changed",
        "Admin Access Granted" if payload.enabled else "Admin Access Removed",
        f"Admin access {'granted to' if payload.enabled else 'removed from'} {user.name}.",
        {
            "userId": user.id,
            "userEmail": user.email,
            "userName": user.name,
            "isAdmin": payload.enabled,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "user": _serialize_user(user, "approved" if user.is_active else "pending")}


@router.patch("/users/workplace-policy/bulk")
def bulk_set_workplace_policy(
    payload: BulkWorkplacePolicyPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    if not payload.user_ids:
        raise HTTPException(status_code=400, detail="No user IDs provided")
    rows = (
        db.query(User).options(defer(User.avatar))
        .filter(
            User.id.in_(payload.user_ids),
            User.is_deleted == False,
        )
        .all()
    )
    updated = []
    skipped = []
    for u in rows:
        if has_any_role(u, {"admin"}):
            skipped.append(u.id)
            continue
        u.enforce_active_task_policy = payload.enforce_active_task_policy
        updated.append(u.id)
    db.commit()
    push_admin_realtime_event(
        db,
        "admin_user_policy_changed",
        "Workplace Policy Bulk Update",
        f"Policy {'enabled' if payload.enforce_active_task_policy else 'disabled'} for {len(updated)} user(s).",
        {
            "updatedUserIds": updated,
            "skippedUserIds": skipped,
            "enforceActiveTaskPolicy": payload.enforce_active_task_policy,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "updatedCount": len(updated), "skippedCount": len(skipped)}


@router.patch("/users/{user_id}/workplace-policy")
def set_user_workplace_policy(
    user_id: int,
    payload: WorkplacePolicyPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot update policy for a deleted account")
    if has_any_role(user, {"admin"}):
        raise HTTPException(status_code=400, detail="Workplace policy cannot be applied to administrators")
    user.enforce_active_task_policy = payload.enforce_active_task_policy
    db.commit()
    db.refresh(user)
    push_admin_realtime_event(
        db,
        "admin_user_policy_changed",
        "Workplace Policy Updated",
        f"Workplace access policy {'enabled' if payload.enforce_active_task_policy else 'disabled'} for {user.name}.",
        {
            "userId": user.id,
            "userName": user.name,
            "enforceActiveTaskPolicy": payload.enforce_active_task_policy,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "user": _serialize_user(user, "approved" if user.is_active else "pending")}


def _commit_feature_access(db: Session, apply_changes) -> None:
    """Commit grant changes, converging if another admin raced us.

    (user_id, feature) is unique, so two admins granting the same section
    to the same person at the same moment turn one of the inserts into an
    IntegrityError - a 500 for whoever lost. Re-running the apply step
    after a rollback converges instead: the second pass re-reads, finds the
    row the other transaction committed, and becomes a no-op. Both admins
    then see the state they asked for.
    """
    try:
        apply_changes()
        db.commit()
    except IntegrityError:
        db.rollback()
        apply_changes()
        db.commit()


@router.get("/feature-access/catalog")
def feature_access_catalog(_: User = Depends(require_admin)):
    """The gated sections the Section Access tab renders columns for.

    Served rather than hardcoded in the frontend so adding a feature to
    GATED_FEATURES surfaces it in the admin UI without a frontend change.
    """
    return {
        "success": True,
        "features": [
            {"key": key, "label": FEATURE_LABELS.get(key, key)}
            for key in GATED_FEATURES
        ],
    }


class SectionVisibilityPayload(BaseModel):
    section: str
    visible: bool


@router.patch("/users/{user_id}/section-visibility")
def set_user_section_visibility(
    user_id: int,
    payload: SectionVisibilityPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    """Show or hide a default-visible sidebar section for one user."""
    section = normalize_section(payload.section)
    if not section:
        raise HTTPException(status_code=400, detail=f"Unknown section: {payload.section}")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot update sections for a deleted account")
    if is_feature_exempt(user):
        raise HTTPException(status_code=400, detail="Administrators always see every section")

    _commit_feature_access(
        db,
        lambda: set_section_visible(db, user, section, payload.visible, granted_by=current_user.id),
    )
    db.refresh(user)

    label = SECTION_LABELS.get(section, section)
    notify_feature_access_changed(
        [user.id],
        f"hidden:{section}",
        payload.visible,
        message=f"{label} was {'added to' if payload.visible else 'removed from'} your sidebar.",
    )
    push_admin_realtime_event(
        db,
        "admin_user_feature_access_changed",
        "Sidebar Updated",
        f"{label} {'shown to' if payload.visible else 'hidden from'} {user.name}.",
        {
            "userId": user.id,
            "userName": user.name,
            "section": section,
            "visible": payload.visible,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "user": _serialize_user(user, "approved" if user.is_active else "pending")}


@router.patch("/users/{user_id}/feature-access")
def set_user_feature_access(
    user_id: int,
    payload: FeatureAccessPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    feature = normalize_feature(payload.feature)
    if not feature:
        raise HTTPException(status_code=400, detail=f"Unknown section: {payload.feature}")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Cannot update section access for a deleted account")
    if is_feature_exempt(user):
        raise HTTPException(
            status_code=400,
            detail="Administrators always have access to every section",
        )

    _commit_feature_access(
        db,
        lambda: set_feature_access(db, user, feature, payload.enabled, granted_by=current_user.id),
    )
    db.refresh(user)
    notify_feature_access_changed([user.id], feature, payload.enabled)

    label = FEATURE_LABELS.get(feature, feature)
    push_admin_realtime_event(
        db,
        "admin_user_feature_access_changed",
        "Section Access Updated",
        f"{label} access {'granted to' if payload.enabled else 'revoked for'} {user.name}.",
        {
            "userId": user.id,
            "userName": user.name,
            "feature": feature,
            "enabled": payload.enabled,
            "updatedBy": current_user.id,
        },
    )
    return {"success": True, "user": _serialize_user(user, "approved" if user.is_active else "pending")}


@router.post("/users/feature-access/bulk")
def bulk_set_feature_access(
    payload: BulkFeatureAccessPayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    feature = normalize_feature(payload.feature)
    if not feature:
        raise HTTPException(status_code=400, detail=f"Unknown section: {payload.feature}")
    if not payload.user_ids:
        raise HTTPException(status_code=400, detail="No user IDs provided")

    rows = (
        db.query(User).options(defer(User.avatar))
        .filter(User.id.in_(payload.user_ids), User.is_deleted == False)
        .all()
    )

    updated = []
    skipped = []

    def _apply():
        updated.clear()
        skipped.clear()
        for user in rows:
            # Admins are skipped rather than rejected so a "select all" bulk
            # action still applies to everyone it legitimately can.
            if is_feature_exempt(user):
                skipped.append(user.id)
                continue
            set_feature_access(db, user, feature, payload.enabled, granted_by=current_user.id)
            updated.append(user.id)

    _commit_feature_access(db, _apply)
    notify_feature_access_changed(updated, feature, payload.enabled)

    label = FEATURE_LABELS.get(feature, feature)
    push_admin_realtime_event(
        db,
        "admin_user_feature_access_changed",
        "Section Access Bulk Update",
        f"{label} access {'granted to' if payload.enabled else 'revoked for'} {len(updated)} user(s).",
        {
            "updatedUserIds": updated,
            "skippedUserIds": skipped,
            "feature": feature,
            "enabled": payload.enabled,
            "updatedBy": current_user.id,
        },
    )
    return {
        "success": True,
        "updatedCount": len(updated),
        "skippedCount": len(skipped),
        "feature": feature,
        "enabled": payload.enabled,
    }


@router.get("/deleted-users")
def deleted_users(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    # Same eager load as /all-users: _serialize_user touches role_assignments
    # and feature_grants on every row.
    rows = (
        db.query(User)
        .options(selectinload(User.role_assignments), selectinload(User.feature_grants))
        .filter(User.is_deleted == True)
        .order_by(User.deleted_at.desc(), User.created_at.desc())
        .all()
    )
    return {
        "success": True,
        "count": len(rows),
        "users": [_serialize_user(user, "deleted") for user in rows],
    }


@router.get("/all-users")
def all_users(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    # Eager-load the two collections _serialize_user touches per row
    # (role_assignments via user_role_names, feature_grants via
    # feature_access_map) - lazy loading them here is one query per user.
    users = (
        db.query(User)
        .options(selectinload(User.role_assignments), selectinload(User.feature_grants))
        .order_by(User.is_deleted.asc(), User.created_at.desc())
        .all()
    )
    signup_requests = (
        db.query(UserApprovalRequest)
        .filter(UserApprovalRequest.request_type == "signup")
        .order_by(UserApprovalRequest.user_id.asc(), UserApprovalRequest.created_at.desc())
        .all()
    )
    latest_signup_by_user: dict[int, UserApprovalRequest] = {}
    for req in signup_requests:
        latest_signup_by_user.setdefault(req.user_id, req)

    data = []
    for user in users:
        req = latest_signup_by_user.get(user.id)
        status = "deleted" if user.is_deleted else ("approved" if user.is_active else "pending")
        if req and req.status in {"pending", "rejected", "approved"}:
            status = req.status
        if user.is_deleted:
            status = "deleted"
        data.append(_serialize_user(user, status))
    return {"success": True, "count": len(data), "users": data}


@router.get("/departments")
def list_departments(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    departments = (
        db.query(DepartmentDirectory)
        .filter(DepartmentDirectory.is_active == True)
        .order_by(DepartmentDirectory.name.asc())
        .all()
    )
    normalized_names = [f"{department.name or ''}".strip().lower() for department in departments]
    member_counts = {}
    if normalized_names:
        counts = (
            db.query(func.lower(func.trim(User.department)).label("department_key"), func.count(User.id))
            .filter(
                User.is_deleted == False,
                User.department != None,
                func.lower(func.trim(User.department)).in_(normalized_names),
            )
            .group_by(func.lower(func.trim(User.department)))
            .all()
        )
        member_counts = {row[0]: int(row[1] or 0) for row in counts}

    return {
        "success": True,
        "count": len(departments),
        "departments": [
            _serialize_department(
                department,
                member_counts.get(f"{department.name or ''}".strip().lower(), 0),
            )
            for department in departments
        ],
    }


# Plain def so the DB work runs in FastAPI's threadpool instead of blocking the
# event loop (see login in auth_router.py); the async cache invalidation still
# runs on the loop via from_thread.run.
@router.post("/departments")
def create_department(
    payload: DepartmentCreatePayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    name = (payload.name or "").strip()
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Department name must be at least 2 characters long")

    existing = (
        db.query(DepartmentDirectory)
        .filter(func.lower(func.trim(DepartmentDirectory.name)) == name.lower())
        .first()
    )
    if existing:
        if existing.is_active:
            raise HTTPException(status_code=409, detail="Department already exists")
        existing.name = name
        existing.is_active = True
        existing.updated_by = current_user.id
        existing.updated_at = datetime.utcnow()
        department = existing
    else:
        department = DepartmentDirectory(
            name=name,
            is_active=True,
            created_by=current_user.id,
            updated_by=current_user.id,
        )
        db.add(department)

    db.commit()
    db.refresh(department)
    from_thread.run(invalidate_pattern, AUTH_DEPARTMENTS_CACHE_PATTERN)
    return {
        "success": True,
        "message": "Department added successfully",
        "department": _serialize_department(department, 0),
    }


# Caches whose responses embed user names/emails/departments.
USER_DIRECTORY_CACHE_PATTERNS = (
    "cache:group_users:*",
    "cache:groups_mine:*",
    AUTH_DEPARTMENTS_CACHE_PATTERN,
)


@router.patch("/users/{user_id}/profile")
def admin_update_user_profile(
    user_id: int,
    payload: AdminUserProfilePayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    """Admin edits another user's profile directly (no approval round-trip)."""
    user = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_deleted:
        raise HTTPException(status_code=400, detail="Deleted accounts cannot be edited")
    _guard_super_admin(user, current_user, "edited by another admin")

    sent = payload.model_dump(exclude_unset=True)
    changes: dict[str, dict] = {}

    def record(field: str, column: str, value) -> None:
        current = getattr(user, column)
        if (current or None) != (value or None):
            changes[field] = {"from": current, "to": value}
            setattr(user, column, value)

    if "name" in sent:
        name = (payload.name or "").strip()
        if len(name) < 2:
            raise HTTPException(status_code=400, detail="Name must be at least 2 characters")
        record("name", "name", name)

    if "email" in sent:
        if not payload.email:
            raise HTTPException(status_code=400, detail="Email is required")
        email = str(payload.email).strip().lower()
        # Round 11 (SEC-R11-B1-06): the same rules as a self-service email change - never the
        # address startup grants super admin to, only company domains, and "taken" compared
        # the way startup compares (trimmed, lower-case).
        from routers.auth_router import _is_allowed_company_email
        from services.role_service import is_reserved_super_admin_email

        if (email or "").strip().lower() != (user.email or "").strip().lower():
            if is_reserved_super_admin_email(email, user.id, db):
                raise HTTPException(status_code=403, detail="This email address is reserved")
            if not _is_allowed_company_email(email):
                raise HTTPException(status_code=400, detail="Use a company email address")
        taken = (
            db.query(User.id)
            .filter(func.lower(func.trim(User.email)) == email, User.id != user.id)
            .first()
        )
        if taken:
            raise HTTPException(status_code=409, detail="Another account already uses this email")
        record("email", "email", email)

    if "employee_id" in sent:
        employee_id = (payload.employee_id or "").strip() or None
        if employee_id:
            taken = (
                db.query(User.id)
                .filter(func.lower(User.employee_id) == employee_id.lower(), User.id != user.id)
                .first()
            )
            if taken:
                raise HTTPException(status_code=409, detail="Another account already uses this employee ID")
        record("employeeId", "employee_id", employee_id)

    if "position" in sent:
        position = (payload.position or "").strip().upper()
        if position not in ADMIN_EDITABLE_POSITIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Position must be one of: {', '.join(ADMIN_EDITABLE_POSITIONS)}",
            )
        record("position", "position", position)

    if "department" in sent:
        department = (payload.department or "").strip()
        if department:
            match = (
                db.query(DepartmentDirectory)
                .filter(
                    DepartmentDirectory.is_active == True,
                    func.lower(func.trim(DepartmentDirectory.name)) == department.lower(),
                )
                .first()
            )
            if not match:
                raise HTTPException(status_code=400, detail=f"Unknown department: {department}")
            department = match.name
        # Position is applied above, so this already sees the new value.
        elif (user.position or "").upper() != "FACULTY":
            raise HTTPException(status_code=400, detail="Department is required unless the position is Faculty")
        record("department", "department", department or None)

    if not changes:
        return {
            "success": True,
            "message": "No changes",
            "changes": {},
            "user": _serialize_user(user, "approved" if user.is_active else "pending"),
        }

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="That email or employee ID is already in use")
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=503, detail="Profile update database unavailable")
    db.refresh(user)

    for pattern in USER_DIRECTORY_CACHE_PATTERNS:
        try:
            from_thread.run(invalidate_pattern, pattern)
        except Exception:
            pass
    invalidate_admin_user_ids_cache()

    push_admin_realtime_event(
        db,
        "admin_user_profile_updated",
        "User Profile Updated",
        f"Profile updated for {user.name} ({', '.join(changes)}).",
        {
            "userId": user.id,
            "userEmail": user.email,
            "userName": user.name,
            "changedFields": sorted(changes),
            "updatedBy": current_user.id,
        },
    )
    return {
        "success": True,
        "message": "Profile updated",
        "changes": {key: {"from": value["from"], "to": value["to"]} for key, value in changes.items()},
        "user": _serialize_user(user, "approved" if user.is_active else "pending"),
    }
