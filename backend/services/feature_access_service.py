"""Per-user access to sidebar sections that are hidden unless granted.

Two things make this different from utils/permissions.py role checks:

* it is **deny-by-default** - a user sees a gated section only if an admin
  created a `user_feature_access` row for them, so a brand new account and a
  revoked account look identical (no row);
* it is **per user, not per role** - the whole point is granting Buffer to
  one person in a department without granting it to the department.

Admins bypass the table completely, matching how the workplace policy
refuses to apply to administrators - it keeps an admin from hiding the
admin-facing sections from themselves.
"""

import logging
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from models_new import User, UserFeatureAccess
from utils.permissions import has_any_role


#: Canonical feature keys. The frontend mirrors these in
#: my-dashboard/src/hooks/usePermissions.js - keep the two lists in step.
FEATURE_RMW_DATA = "rmw_data"
FEATURE_BUFFER = "buffer"
#: Unlike the two above (which hide a whole sidebar section), this one gates
#: a write capability *within* an already-visible section: viewing the
#: Buffer tab's Purpose Sheet only needs FEATURE_BUFFER, but creating a
#: purpose or editing a row's Audio Name/Client/Editor Name additionally
#: needs this grant (see buffer_router.py's Purpose Sheet section). Reuses
#: this same deny-by-default per-user table rather than inventing a second
#: grant mechanism - the "does this user see X" and "can this user edit X"
#: questions are both "was this specific person granted a specific thing",
#: which is exactly what this table already answers.
FEATURE_BUFFER_SHEET_EDIT = "buffer_sheet_edit"

#: Gates the Testing Report sidebar section (Credit Consumption Report
#: export) and its endpoints in routers/credit_report_router.py.
FEATURE_CREDIT_REPORT = "credit_report"
#: Gates the whole Sheets sidebar section: registered sheets
#: (routers/sheets_router.py, where per-sheet assignment then decides which
#: sheets a person sees) and the raw Sheet Activity log
#: (routers/sheet_activity_router.py).
FEATURE_SHEET_ACTIVITY = "sheet_activity"
#: Within the Sheets section: may register new sheets ("Add a sheet"). The
#: person who adds a sheet is made its member with every per-sheet
#: permission; anything else about who sees it stays with admins
#: (routers/sheets_router.py, Admin Queue -> Sheet Access).
FEATURE_SHEETS_ADD = "sheets_add"
#: Gates the AI Library sidebar section: drag-and-drop uploads that go
#: straight from the browser to the connected Google Drive, plus the upload
#: history (routers/ai_library_router.py).
FEATURE_AI_LIBRARY = "ai_library"
#: Gates the RMW AI chatbot (the floating assistant and its /api/assistant
#: endpoints, routers/assistant_router.py): each question costs an AI call.
FEATURE_RMW_AI = "rmw_ai"

GATED_FEATURES: tuple[str, ...] = (
    FEATURE_RMW_DATA,
    FEATURE_BUFFER,
    FEATURE_BUFFER_SHEET_EDIT,
    FEATURE_CREDIT_REPORT,
    FEATURE_SHEET_ACTIVITY,
    FEATURE_SHEETS_ADD,
    FEATURE_AI_LIBRARY,
    FEATURE_RMW_AI,
)

logger = logging.getLogger(__name__)

#: Labels used in admin notifications/audit text.
FEATURE_LABELS = {
    FEATURE_RMW_DATA: "RMW Data",
    FEATURE_BUFFER: "Buffer",
    FEATURE_BUFFER_SHEET_EDIT: "Purpose Sheet Editing",
    FEATURE_CREDIT_REPORT: "Credit Report",
    FEATURE_SHEET_ACTIVITY: "Sheets",
    FEATURE_SHEETS_ADD: "Add Sheets",
    FEATURE_AI_LIBRARY: "AI Library",
    FEATURE_RMW_AI: "RMW AI",
}


#: Sidebar sections everyone sees by default, which an admin can hide from
#: one person (the inverse of GATED_FEATURES: allow-by-default). Stored in
#: the same user_feature_access table as a `hidden:<section>` row so no
#: schema change is needed; normalize_feature() never matches that prefix,
#: so these rows can never be mistaken for a grant. This only decides what
#: the sidebar draws and which routes the frontend opens - the underlying
#: task/message APIs stay available, since other flows (assignments,
#: notifications) depend on them.
SECTION_TRACKING = "tracking"
SECTION_CREATE_TASK = "create_task"
SECTION_INBOX = "inbox"
SECTION_OUTBOX = "outbox"
SECTION_WORKSPACE = "workspace"
SECTION_MESSAGES = "messages"

HIDEABLE_SECTIONS: tuple[str, ...] = (
    SECTION_TRACKING,
    SECTION_CREATE_TASK,
    SECTION_INBOX,
    SECTION_OUTBOX,
    SECTION_WORKSPACE,
    SECTION_MESSAGES,
)

SECTION_LABELS = {
    SECTION_TRACKING: "Tracking",
    SECTION_CREATE_TASK: "Create Task",
    SECTION_INBOX: "Inbox",
    SECTION_OUTBOX: "Outbox",
    SECTION_WORKSPACE: "Workspace",
    SECTION_MESSAGES: "Messages",
}

HIDDEN_SECTION_PREFIX = "hidden:"


def normalize_section(section: object) -> str:
    value = str(section or "").strip().lower()
    return value if value in HIDEABLE_SECTIONS else ""


def hidden_sections(user: Optional[User]) -> list[str]:
    """Default-visible sections hidden for this user. Admins hide nothing."""
    if not user or is_feature_exempt(user):
        return []
    hidden = set()
    for grant in getattr(user, "feature_grants", None) or []:
        key = str(getattr(grant, "feature", "") or "")
        if key.startswith(HIDDEN_SECTION_PREFIX):
            section = normalize_section(key[len(HIDDEN_SECTION_PREFIX):])
            if section:
                hidden.add(section)
    return [s for s in HIDEABLE_SECTIONS if s in hidden]


def section_visibility_map(user: Optional[User]) -> dict:
    """`{"inbox": True, ...}` - False only where an admin hid the section."""
    hidden = set(hidden_sections(user))
    return {section: section not in hidden for section in HIDEABLE_SECTIONS}


def set_section_visible(
    db: Session,
    user: User,
    section: str,
    visible: bool,
    granted_by: Optional[int] = None,
) -> bool:
    """Delete or create the `hidden:` row. Does not commit."""
    normalized = normalize_section(section)
    if not normalized:
        raise ValueError(f"Unknown section: {section!r}")
    key = f"{HIDDEN_SECTION_PREFIX}{normalized}"
    existing = (
        db.query(UserFeatureAccess)
        .filter(UserFeatureAccess.user_id == user.id, UserFeatureAccess.feature == key)
        .first()
    )
    if not visible and not existing:
        db.add(UserFeatureAccess(user_id=user.id, feature=key, granted_by=granted_by))
    elif visible and existing:
        db.delete(existing)
    return bool(visible)


def normalize_feature(feature: object) -> str:
    value = str(feature or "").strip().lower()
    return value if value in GATED_FEATURES else ""


def normalize_features(features: Optional[Iterable[object]]) -> list[str]:
    seen = {normalize_feature(f) for f in (features or [])}
    seen.discard("")
    return [f for f in GATED_FEATURES if f in seen]


def is_feature_exempt(user: Optional[User]) -> bool:
    """Admins are never gated by this table."""
    return bool(user) and has_any_role(user, {"admin"})


def granted_features(user: Optional[User]) -> list[str]:
    """Features this user may see, honouring the admin bypass.

    Reads the already-loaded `feature_grants` relationship so serializing a
    page of users does not fire a query per row.
    """
    if not user:
        return []
    if is_feature_exempt(user):
        return list(GATED_FEATURES)

    granted = set()
    for grant in getattr(user, "feature_grants", None) or []:
        feature = normalize_feature(getattr(grant, "feature", ""))
        if feature:
            granted.add(feature)
    return [f for f in GATED_FEATURES if f in granted]


def feature_access_map(user: Optional[User]) -> dict:
    """`{"rmw_data": bool, "buffer": bool}` - the shape the frontend reads."""
    granted = set(granted_features(user))
    return {feature: feature in granted for feature in GATED_FEATURES}


def has_feature_access(user: Optional[User], feature: str) -> bool:
    normalized = normalize_feature(feature)
    if not normalized:
        return False
    return normalized in set(granted_features(user))


def notify_feature_access_changed(
    user_ids: Iterable[int],
    feature: str,
    enabled: bool,
    message: Optional[str] = None,
) -> None:
    """Tell the affected users their sidebar changed, so they need not reload.

    AuthContext.checkAuth() runs once on mount and is never re-run on a
    timer, so without this a revoked user keeps seeing the sidebar entry
    until they refresh the page - clicking it would open a panel whose API
    calls now 403. The data is safe either way (FeatureChecker reads the
    table live, with no caching), but the stale menu item is a visible bug.

    Best-effort by design: this is a UI nudge, not the enforcement, so a
    full queue or a disconnected socket is logged and swallowed rather than
    failing the admin's write, which has already been committed. That is
    also why the import below is inside the guard - it is deferred to call
    time to avoid a circular import, and a failure there would otherwise
    surface to the admin as a 500 on a grant that actually succeeded.
    """
    try:
        from routers.tasks_router import notification_dispatcher
    except Exception:  # pragma: no cover - depends on runtime infra
        logger.exception("Notification dispatcher unavailable; skipping feature access notice")
        return

    payload = {
        "eventType": "user_feature_access_changed",
        "title": "Section access updated",
        "message": message or (
            f"{FEATURE_LABELS.get(feature, feature)} was "
            f"{'granted to' if enabled else 'removed from'} your account."
        ),
        "metadata": {"feature": feature, "enabled": bool(enabled)},
    }
    # Round 11 (REL-R11-B2-05): one batched hand-off for every recipient of the identical notice.
    recipients = [int(user_id) for user_id in user_ids]
    try:
        notification_dispatcher.enqueue_many([(user_id, payload) for user_id in recipients])
    except Exception:  # pragma: no cover - depends on runtime infra
        logger.exception("Failed to notify %s users of a feature access change", len(recipients))


def set_feature_access(
    db: Session,
    user: User,
    feature: str,
    enabled: bool,
    granted_by: Optional[int] = None,
) -> bool:
    """Create or delete the grant row. Returns the resulting state.

    Does not commit - the caller owns the transaction so a bulk update stays
    a single commit.
    """
    normalized = normalize_feature(feature)
    if not normalized:
        raise ValueError(f"Unknown feature: {feature!r}")

    existing = (
        db.query(UserFeatureAccess)
        .filter(
            UserFeatureAccess.user_id == user.id,
            UserFeatureAccess.feature == normalized,
        )
        .first()
    )

    if enabled and not existing:
        db.add(
            UserFeatureAccess(
                user_id=user.id,
                feature=normalized,
                granted_by=granted_by,
            )
        )
    elif not enabled and existing:
        db.delete(existing)

    return bool(enabled)
