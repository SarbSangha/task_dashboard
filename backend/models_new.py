# models_new.py - New Database Models
from sqlalchemy import Column, Integer, String, Text, DateTime, Date, Boolean, ForeignKey, JSON, Float, Numeric, Enum as SQLEnum, Index, UniqueConstraint, CheckConstraint, text
from sqlalchemy.orm import deferred, relationship
from datetime import datetime
from database_config import Base, ArchiveBase, Money
import enum
from typing import Optional
from utils import admin_card_credits  # noqa: F401 - registers the hook holding admin-entered credits
from utils import r2_storage
from utils.datetime_utils import serialize_utc_datetime


# ==================== ENUMS ====================
def enum_values(enum_cls):
    return [member.value for member in enum_cls]


class TaskStatus(enum.Enum):
    DRAFT = "draft"
    PENDING = "pending"
    FORWARDED = "forwarded"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    UNDER_REVIEW = "under_review"
    NEED_IMPROVEMENT = "need_improvement"
    APPROVED = "approved"
    REJECTED = "rejected"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class TaskWorkflowStatus(enum.Enum):
    NOT_STARTED = "not_started"
    ACTIVE = "active"
    WAITING_APPROVAL = "waiting_approval"
    REVISION_REQUESTED = "revision_requested"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class TaskStageStatus(enum.Enum):
    NOT_STARTED = "not_started"
    ACTIVE = "active"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REVISION_REQUESTED = "revision_requested"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class ParticipantRole(enum.Enum):
    CREATOR = "creator"
    ASSIGNEE = "assignee"
    REVIEWER = "reviewer"
    APPROVER = "approver"
    OBSERVER = "observer"
    HOD = "hod"
    SPOC = "spoc"
    FACULTY = "faculty"
    EMPLOYEE = "employee"


class Priority(enum.Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class ActivityStatus(enum.Enum):
    ACTIVE = "ACTIVE"
    IDLE = "IDLE"
    AWAY = "AWAY"
    OFFLINE = "OFFLINE"


# ==================== OPERATIONAL DATABASE MODELS ====================

class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    employee_id = Column(String, unique=True, index=True)
    name = Column(String, nullable=False)
    hashed_password = Column(String, nullable=False)
    department = Column(String)
    position = Column(String)
    # Base64 data URL of an uploaded photo (an old one can be MBs). Round 11 follow-up: deferred -
    # every query(User) (the signed-in user on each request, user lists, admin pages) used to
    # load it; /api/admin/all-users moved 2.7 MB for two photos. Links are built from
    # avatar_key (utils.avatar_urls.user_avatar_url); the column loads only where it is read.
    avatar = deferred(Column(Text))
    # Round 11 (BUG-R11-B1-06 / SEC-R11-B1-10): the /api/avatars/<key> link's key for an uploaded
    # photo, kept in step with `avatar` by the listener at the end of this module, so the image
    # endpoint finds the photo by an index instead of rescanning every user's photo.
    avatar_key = Column(String(32), index=True)
    roles_json = Column(JSON)  # Optional explicit role list for multi-role users
    is_active = Column(Boolean, default=True)
    is_deleted = Column(Boolean, default=False, index=True)
    mfa_enabled = Column(Boolean, default=False)  # ← ADD THIS
    is_admin = Column(Boolean, default=False, index=True)
    enforce_active_task_policy = Column(Boolean, default=False, nullable=False)
    rejection_reason = Column(Text)
    deleted_reason = Column(Text)
    deleted_at = Column(DateTime)
    deleted_by = Column(Integer, ForeignKey("users.id"))
    approved_by = Column(Integer, ForeignKey("users.id"))
    approved_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_login = Column(DateTime)
    session_revoked_at = Column(DateTime, index=True)
    
    # Relationships
    created_tasks = relationship("Task", foreign_keys="Task.creator_id", back_populates="creator")
    participations = relationship("TaskParticipant", back_populates="user")
    comments = relationship("TaskComment", back_populates="user")
    role_assignments = relationship("UserRole", back_populates="user", cascade="all, delete-orphan")
    feature_grants = relationship(
        "UserFeatureAccess",
        foreign_keys="UserFeatureAccess.user_id",
        back_populates="user",
        cascade="all, delete-orphan",
    )


class UserRole(Base):
    __tablename__ = "user_roles"
    __table_args__ = (
        UniqueConstraint("user_id", "role", name="uq_user_roles_user_role"),
        Index("ix_user_roles_role_user_id", "role", "user_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(80), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    user = relationship("User", back_populates="role_assignments")


class UserFeatureAccess(Base):
    """Per-user grants for sidebar sections that are hidden by default.

    Deliberately a row-per-grant table keyed by a feature string rather than
    another boolean column on `users` (the shape
    `enforce_active_task_policy` uses): the set of gated sections is expected
    to grow, and a new one should not need a schema migration. A row's
    presence IS the grant - revoking deletes the row - so "no row" and
    "never granted" are the same state, which is what deny-by-default means.
    Admins bypass this table entirely; see services/feature_access_service.py.
    """
    __tablename__ = "user_feature_access"
    __table_args__ = (
        UniqueConstraint("user_id", "feature", name="uq_user_feature_access_user_feature"),
        Index("ix_user_feature_access_feature_user_id", "feature", "user_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    feature = Column(String(80), nullable=False, index=True)
    granted_by = Column(Integer, ForeignKey("users.id"))
    granted_at = Column(DateTime, default=datetime.utcnow, index=True)

    user = relationship("User", foreign_keys=[user_id], back_populates="feature_grants")


class DepartmentDirectory(Base):
    __tablename__ = "department_directory"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, unique=True, index=True)
    is_active = Column(Boolean, default=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"))
    updated_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class GenerationClient(Base):
    """Admin-curated, global list of clients a generation can be attributed
    to - deliberately separate from GenerationProject (that model is
    per-owner_user_id, a personal project folder, not a shared admin list)
    and from Task (clients are picked independently, not derived from a
    task). See utils/client_gate.py for the picker/validation logic that
    consumes this."""
    __tablename__ = "generation_clients"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, unique=True, index=True)
    is_active = Column(Boolean, default=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"))
    updated_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class BufferSelfUpload(Base):
    """A file a user manually uploads straight into the Buffer feed, for
    something they did that no provider's own capture flow could tag with
    the Buffer GenerationClient - e.g. work done outside any tool this
    codebase tracks, or a result the extension's capture missed. The actual
    bytes go through the same presigned R2 upload flow as every other
    attachment in this app (see routers/upload.py's /api/uploads/presign);
    this table only records the resulting attachment metadata plus who
    uploaded it, and gets fanned into the merged feed by
    utils/buffer_feed.py alongside every provider's own captured rows.

    Unlike every other source buffer_feed.py reads from, there is no other
    GenerationClient a self-upload could belong to - it only ever exists to
    show up in Buffer - so this table deliberately has no linked_client_id
    column; every row here is implicitly Buffer content."""
    __tablename__ = "buffer_self_uploads"
    __table_args__ = (
        Index("ix_buffer_self_uploads_owner_created_at", "owner_user_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String, nullable=True)
    # Comma-separated, same lightweight free-text convention as the rest of
    # this codebase's few tag-ish fields - not worth a normalized tags table
    # for a per-upload label list nobody queries by tag yet.
    tags = Column(String, nullable=True)
    media_type = Column(String(20), nullable=False, default="other")
    asset_url = Column(String, nullable=False)
    file_path = Column(String, nullable=True)
    mime_type = Column(String(255), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    original_filename = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class BufferSelfUploadDownload(Base):
    """One row per time someone downloads a Buffer self-upload - captures
    who downloaded it and, since a self-upload has no client of its own (see
    BufferSelfUpload's docstring), which REAL client and purpose the
    download is actually for. Mirrors why every provider's Generate/Download
    action is gated behind the Task/Client picker (utils/client_gate.py) -
    same accountability, just recorded after the fact here since the upload
    itself predates any particular use of it, unlike a live generation.

    client_name is free text, not a GenerationClient FK - same posture as
    Task.customer_name, which lets the picker's typed-in value differ from
    the curated list without failing the download."""
    __tablename__ = "buffer_self_upload_downloads"
    __table_args__ = (
        Index("ix_buffer_self_upload_downloads_upload_created_at", "upload_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    upload_id = Column(Integer, ForeignKey("buffer_self_uploads.id", ondelete="CASCADE"), nullable=False, index=True)
    downloaded_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    client_name = Column(String, nullable=False)
    purpose = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class BufferSheetPurpose(Base):
    """One event/campaign group in the Buffer tab's "Purpose Sheet" (e.g.
    "Janmashtami", "Teacher's Day") - the colored header block the team used
    to track by hand in a spreadsheet: which audio was made for which
    occasion, for which client, by which editor. Deliberately separate from
    GenerationClient (that's the real, curated client picker every
    provider's capture flow gates Generate/Download behind - see
    utils/client_gate.py); a purpose here is an occasion a batch of work is
    for, not a client, and rows under it get filled in progressively as work
    is assigned, so this needs its own plannable rows rather than reusing
    BufferSelfUploadDownload (that table only ever records a download that
    already happened, with every field required - it can't hold a half-empty
    row for something not started yet)."""
    __tablename__ = "buffer_sheet_purposes"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    # Hex color for this group's header bar/row, both in the UI and the
    # xlsx export - assigned round-robin from a fixed palette at creation
    # time (see PURPOSE_COLOR_PALETTE in routers/buffer_router.py) so every
    # group is visually distinct without the person creating it having to
    # pick one.
    color = Column(String(7), nullable=False, default="#22D3EE")
    sort_order = Column(Integer, nullable=False, default=0, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class BufferSheetRow(Base):
    """One row under a BufferSheetPurpose group - Audio Name / Client /
    Editor Name, matching the reference sheet's columns exactly. Client and
    editor are free text (same posture as BufferSelfUploadDownload.client_name
    and Task.customer_name), not FKs to GenerationClient/User, since rows are
    filled in over time - most start with only an audio name and get a
    client/editor added later - and an editor name here isn't necessarily a
    system User."""
    __tablename__ = "buffer_sheet_rows"
    __table_args__ = (
        Index("ix_buffer_sheet_rows_purpose_sort", "purpose_id", "sort_order"),
    )

    id = Column(Integer, primary_key=True, index=True)
    purpose_id = Column(Integer, ForeignKey("buffer_sheet_purposes.id", ondelete="CASCADE"), nullable=False, index=True)
    audio_name = Column(String, nullable=False)
    client_name = Column(String, nullable=True)
    editor_name = Column(String, nullable=True)
    sort_order = Column(Integer, nullable=False, default=0, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Task(Base):
    __tablename__ = "tasks"
    
    # Core Fields
    id = Column(Integer, primary_key=True, index=True)
    task_number = Column(String, unique=True, index=True)  # Generated on assignment
    task_id_project_hex = Column(String)
    task_id_customer_hex = Column(String)
    project_id = Column(String, index=True)
    project_id_raw = Column(String)
    project_id_hex = Column(String)
    title = Column(String, nullable=False)
    description = Column(Text)
    
    # Categorization
    project_name = Column(String)
    task_type = Column(String, default="task")
    task_tag = Column(String)
    priority = Column(
        SQLEnum(
            Priority,
            name="priority",
            values_callable=enum_values,
            validate_strings=True,
        ),
        default=Priority.MEDIUM,
    )
    
    # Ownership & Departments
    creator_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    from_department = Column(String)
    to_department = Column(String)
    
    # Status & Workflow
    status = Column(
        SQLEnum(
            TaskStatus,
            name="task_status",
            values_callable=enum_values,
            validate_strings=True,
        ),
        default=TaskStatus.DRAFT,
        index=True,
    )
    workflow_stage = Column(String)
    workflow_enabled = Column(Boolean, default=False, nullable=False, index=True)
    workflow_status = Column(String, index=True)
    current_stage_id = Column(Integer, ForeignKey("task_stages.id"))
    current_stage_order = Column(Integer, index=True)
    current_stage_title = Column(String)
    final_approval_required = Column(Boolean, default=False, nullable=False)
    current_assignee_ids_json = Column(JSON)
    # Designated approver(s) for a plain (non-workflow) task - e.g. someone
    # who self-assigns wants a specific person, not just the creator/HOD/
    # SPOC default, to sign off on their own submission. Empty/null keeps
    # today's default behavior (see can_approve in routers/tasks_router.py).
    # Ignored for workflow tasks, which use TaskStageAssignee role="approver"
    # per stage instead - see that model's docstring.
    approver_ids_json = Column(JSON)

    # Deadlines & Timing
    deadline = Column(DateTime)
    estimated_hours = Column(Integer)
    actual_hours = Column(Integer)
    
    # Timestamps
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    started_at = Column(DateTime)
    completed_at = Column(DateTime)
    submitted_at = Column(DateTime)
    submitted_by = Column(Integer, ForeignKey("users.id"))
    
    # Soft Delete
    is_deleted = Column(Boolean, default=False, index=True)
    deleted_at = Column(DateTime)
    deleted_by = Column(Integer, ForeignKey("users.id"))
    
    # Metadata
    metadata_json = Column(JSON)  # For flexible extra data
    task_version = Column(Integer, default=1)
    result_version = Column(Integer, default=0)
    task_edit_locked = Column(Boolean, default=False)
    result_edit_locked = Column(Boolean, default=True)
    result_text = Column(Text)
    
    # Relationships
    creator = relationship("User", foreign_keys=[creator_id], back_populates="created_tasks")
    current_stage = relationship("TaskStage", foreign_keys=[current_stage_id], post_update=True)
    stages = relationship(
        "TaskStage",
        foreign_keys="TaskStage.task_id",
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskStage.stage_order",
    )
    participants = relationship("TaskParticipant", back_populates="task", cascade="all, delete-orphan")
    status_history = relationship("TaskStatusHistory", back_populates="task", cascade="all, delete-orphan")
    attachments = relationship("TaskAttachment", back_populates="task", cascade="all, delete-orphan")
    comments = relationship("TaskComment", back_populates="task", cascade="all, delete-orphan")
    
    def to_dict(self):
        return {
            "id": self.id,
            "taskNumber": self.task_number,
            "taskIdProjectHex": self.task_id_project_hex,
            "taskIdCustomerHex": self.task_id_customer_hex,
            "projectId": self.project_id,
            "projectIdRaw": self.project_id_raw,
            "projectIdHex": self.project_id_hex,
            "title": self.title,
            "description": self.description,
            "projectName": self.project_name,
            "taskType": self.task_type,
            "taskTag": self.task_tag,
            "priority": self.priority.value if self.priority else None,
            "creatorId": self.creator_id,
            "fromDepartment": self.from_department,
            "toDepartment": self.to_department,
            "status": self.status.value if self.status else None,
            "workflowStage": self.workflow_stage,
            "workflowEnabled": bool(self.workflow_enabled),
            "workflowStatus": self.workflow_status,
            "currentStageId": self.current_stage_id,
            "currentStageOrder": self.current_stage_order,
            "currentStageTitle": self.current_stage_title,
            "finalApprovalRequired": bool(self.final_approval_required),
            "deadline": serialize_utc_datetime(self.deadline),
            "createdAt": serialize_utc_datetime(self.created_at),
            "updatedAt": serialize_utc_datetime(self.updated_at),
            "startedAt": serialize_utc_datetime(self.started_at),
            "completedAt": serialize_utc_datetime(self.completed_at),
            "submittedAt": serialize_utc_datetime(self.submitted_at),
            "submittedBy": self.submitted_by,
            "taskVersion": self.task_version,
            "resultVersion": self.result_version,
            "taskEditLocked": self.task_edit_locked,
            "resultEditLocked": self.result_edit_locked,
            "isDeleted": self.is_deleted
        }


class TaskParticipant(Base):
    """Who is involved in the task and their role"""
    __tablename__ = "task_participants"
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    role = Column(
        SQLEnum(
            ParticipantRole,
            name="participant_role",
            values_callable=enum_values,
            validate_strings=True,
        ),
        nullable=False,
    )
    
    # Interaction tracking
    is_read = Column(Boolean, default=False)
    read_at = Column(DateTime)
    accepted_at = Column(DateTime)
    rejected_at = Column(DateTime)
    
    # Status
    is_active = Column(Boolean, default=True)
    removed_at = Column(DateTime)
    
    # Timestamps
    added_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    task = relationship("Task", back_populates="participants")
    user = relationship("User", back_populates="participations")
    
    def to_dict(self):
        return {
            "id": self.id,
            "taskId": self.task_id,
            "userId": self.user_id,
            "role": self.role.value,
            "isRead": self.is_read,
            "readAt": serialize_utc_datetime(self.read_at),
            "addedAt": serialize_utc_datetime(self.added_at)
        }


class TaskStatusHistory(Base):
    """Complete audit trail of status changes"""
    __tablename__ = "task_status_history"
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    
    status_from = Column(String)
    status_to = Column(String, nullable=False)
    action = Column(String, nullable=False)  # created, started, submitted, approved, etc.
    
    comments = Column(Text)
    metadata_json = Column(JSON)
    
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    
    # Relationships
    task = relationship("Task", back_populates="status_history")
    
    def to_dict(self):
        return {
            "id": self.id,
            "taskId": self.task_id,
            "userId": self.user_id,
            "statusFrom": self.status_from,
            "statusTo": self.status_to,
            "action": self.action,
            "comments": self.comments,
            "timestamp": serialize_utc_datetime(self.timestamp)
        }


class TaskAttachment(Base):
    """File attachments for tasks"""
    __tablename__ = "task_attachments"
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    uploaded_by = Column(Integer, ForeignKey("users.id"))
    
    filename = Column(String, nullable=False)
    file_url = Column(String, nullable=False)
    file_size = Column(Integer)
    file_type = Column(String)
    
    uploaded_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    task = relationship("Task", back_populates="attachments")


class TaskStage(Base):
    __tablename__ = "task_stages"
    __table_args__ = (
        UniqueConstraint("task_id", "stage_order", name="uq_task_stages_task_id_stage_order"),
        Index("ix_task_stages_task_status", "task_id", "status"),
    )

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    stage_order = Column(Integer, nullable=False)
    title = Column(String, nullable=False)
    description = Column(Text)
    status = Column(String, nullable=False, default=TaskStageStatus.NOT_STARTED.value, index=True)
    approval_required = Column(Boolean, default=False, nullable=False)
    # How designated approvers (TaskStageAssignee rows with role="approver",
    # see that model) combine - "any" (first approval completes the stage)
    # or "all" (every designated approver must approve). Ignored when the
    # stage has no designated approvers - see can_approve_stage in
    # routers/tasks_router.py for how that stays purely additive to the
    # existing creator/HOD/SPOC approval rights.
    approval_mode = Column(String(10), nullable=False, default="any", server_default=text("'any'"))
    is_final_stage = Column(Boolean, default=False, nullable=False)
    started_at = Column(DateTime)
    submitted_at = Column(DateTime)
    completed_at = Column(DateTime)
    approved_at = Column(DateTime)
    approved_by_user_id = Column(Integer, ForeignKey("users.id"))
    revision_notes = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    task = relationship("Task", foreign_keys=[task_id], back_populates="stages")
    assignees = relationship("TaskStageAssignee", back_populates="stage", cascade="all, delete-orphan")
    submissions = relationship(
        "TaskStageSubmission",
        back_populates="stage",
        cascade="all, delete-orphan",
        order_by="TaskStageSubmission.version.desc()",
    )
    comments = relationship("TaskComment", back_populates="stage")


class TaskStageAssignee(Base):
    __tablename__ = "task_stage_assignees"
    __table_args__ = (
        UniqueConstraint("stage_id", "user_id", "role", name="uq_task_stage_assignees_stage_user_role"),
        Index("ix_task_stage_assignees_stage_user", "stage_id", "user_id"),
    )

    id = Column(Integer, primary_key=True)
    stage_id = Column(Integer, ForeignKey("task_stages.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String, nullable=False, default="assignee")
    is_primary = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    assigned_at = Column(DateTime, default=datetime.utcnow, index=True)
    # Only meaningful for role="approver" rows: when this specific designated
    # approver approved the stage. Used to tell whether everyone has voted
    # yet in TaskStage.approval_mode == "all" - see _approve_workflow_stage.
    # Reset to NULL whenever the stage goes back to revision_requested so a
    # resubmission starts a fresh approval round.
    approved_at = Column(DateTime, nullable=True)

    stage = relationship("TaskStage", back_populates="assignees")
    user = relationship("User", foreign_keys=[user_id])


class TaskStageSubmission(Base):
    __tablename__ = "task_stage_submissions"
    __table_args__ = (
        UniqueConstraint("stage_id", "version", name="uq_task_stage_submissions_stage_version"),
        Index("ix_task_stage_submissions_stage_current", "stage_id", "is_current"),
        Index(
            "uq_task_stage_submissions_current_stage",
            "stage_id",
            unique=True,
            postgresql_where=text("is_current = true"),
            sqlite_where=text("is_current = 1"),
        ),
    )

    id = Column(Integer, primary_key=True)
    stage_id = Column(Integer, ForeignKey("task_stages.id"), nullable=False, index=True)
    version = Column(Integer, nullable=False, default=1)
    output_text = Column(Text)
    links_json = Column(JSON)
    attachments_json = Column(JSON)
    submitted_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    submitted_at = Column(DateTime, default=datetime.utcnow, index=True)
    is_current = Column(Boolean, default=True, nullable=False, index=True)

    stage = relationship("TaskStage", back_populates="submissions")
    submitted_by = relationship("User", foreign_keys=[submitted_by_user_id])


class TaskComment(Base):
    """Comments and notes on tasks"""
    __tablename__ = "task_comments"
    
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    stage_id = Column(Integer, ForeignKey("task_stages.id"), index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    
    comment = Column(Text, nullable=False)
    comment_type = Column(String, default="general")  # suggestion / need_improvement / approved / general
    is_internal = Column(Boolean, default=False)  # Internal notes vs public comments
    attachments_json = Column(JSON)
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, onupdate=datetime.utcnow)
    
    # Relationships
    task = relationship("Task", back_populates="comments")
    stage = relationship("TaskStage", back_populates="comments")
    user = relationship("User", back_populates="comments")


class TaskForward(Base):
    """Track forwarding chain between users/departments"""
    __tablename__ = "task_forwards"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    from_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    to_user_id = Column(Integer, ForeignKey("users.id"), index=True)
    from_department = Column(String)
    to_department = Column(String)
    reason = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class TaskNotification(Base):
    """In-app notifications for workflow actions"""
    __tablename__ = "task_notifications"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    event_type = Column(String, nullable=False, index=True)  # forwarded/assigned/approved/need_improvement/etc
    task_number = Column(String, index=True)
    project_id = Column(String, index=True)
    title = Column(String, nullable=False)
    message = Column(Text)
    is_read = Column(Boolean, default=False, index=True)
    metadata_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    read_at = Column(DateTime)


class NotificationOutbox(Base):
    """Recoverable notification delivery attempts for realtime/web-push fanout."""
    __tablename__ = "notification_outbox"
    __table_args__ = (
        Index("ix_notification_outbox_status_next_attempt", "status", "next_attempt_at"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    event_type = Column(String(120), nullable=False, index=True)
    payload_json = Column(JSON, nullable=False)
    status = Column(String(40), nullable=False, default="pending", index=True)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=10)
    last_error = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    next_attempt_at = Column(DateTime, default=datetime.utcnow, index=True)
    dispatched_at = Column(DateTime)


class WebPushSubscription(Base):
    """Browser push subscriptions scoped to a single authenticated user."""
    __tablename__ = "web_push_subscriptions"
    __table_args__ = (
        UniqueConstraint("endpoint", name="uq_web_push_subscriptions_endpoint"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    endpoint = Column(Text, nullable=False)
    p256dh = Column(Text, nullable=False)
    auth = Column(Text, nullable=False)
    expiration_time = Column(DateTime)
    user_agent = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)
    last_success_at = Column(DateTime)
    last_failure_at = Column(DateTime)
    failure_reason = Column(Text)
    is_active = Column(Boolean, default=True, nullable=False, index=True)


class TaskView(Base):
    """Seen-by entries per task"""
    __tablename__ = "task_views"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    seen_at = Column(DateTime, default=datetime.utcnow, index=True)


class TaskEditLog(Base):
    """Track task and result edits with before/after snapshots"""
    __tablename__ = "task_edit_logs"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    edit_scope = Column(String, nullable=False)  # task/result
    before_json = Column(JSON)
    after_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class IdSequence(Base):
    """Central sequence table for configurable IDs"""
    __tablename__ = "id_sequences"

    id = Column(Integer, primary_key=True)
    sequence_key = Column(String, unique=True, nullable=False, index=True)
    prefix = Column(String, nullable=False)
    year = Column(Integer, nullable=False)
    next_value = Column(Integer, nullable=False, default=1)


class UserApprovalRequest(Base):
    __tablename__ = "user_approval_requests"
    __table_args__ = (
        Index(
            "ux_user_approval_pending_user_type",
            "user_id",
            "request_type",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    request_type = Column(String, nullable=False, default="signup")  # signup/profile_update/password_change
    status = Column(String, nullable=False, default="pending", index=True)  # pending/approved/rejected
    payload_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    reviewed_at = Column(DateTime)
    reviewed_by = Column(Integer, ForeignKey("users.id"))
    review_notes = Column(Text)


class PendingPasswordChange(Base):
    __tablename__ = "pending_password_changes"
    __table_args__ = (
        UniqueConstraint("approval_request_id", name="ux_pending_password_changes_request"),
        Index("ix_pending_password_changes_status_created", "status", "created_at"),
    )

    id = Column(Integer, primary_key=True)
    approval_request_id = Column(Integer, ForeignKey("user_approval_requests.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    password_hash = Column(Text, nullable=False)
    status = Column(String, nullable=False, default="pending", index=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    expires_at = Column(DateTime, index=True)
    consumed_at = Column(DateTime)


class UserActivity(Base):
    __tablename__ = "user_activities"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    date = Column(Date, nullable=False, index=True)

    login_time = Column(DateTime)
    logout_time = Column(DateTime)
    total_session_duration = Column(Integer, default=0)  # seconds
    active_time = Column(Integer, default=0)  # seconds
    idle_time = Column(Integer, default=0)  # seconds
    away_time = Column(Integer, default=0)  # seconds

    status = Column(
        SQLEnum(
            ActivityStatus,
            name="activity_status",
            values_callable=enum_values,
            validate_strings=True,
        ),
        # Not indexed: status and last_seen change on every heartbeat, and an
        # index on either makes each heartbeat rewrite every index on the
        # table instead of updating the row in place. Readers filter by date.
        default=ActivityStatus.ACTIVE,
    )
    last_seen = Column(DateTime, default=datetime.utcnow)
    heartbeat_count = Column(Integer, default=0)
    # Today's counters per browser, so active/idle/away add up across page
    # reloads and devices instead of keeping only the largest one:
    # {device_id: [active, idle, away, last_update_epoch_s]}. The *_time
    # columns above are the sums - see routers/activity_router.py.
    device_counters_json = Column(JSON)


# ==================== IT PROFILE / TOOL VAULT MODELS ====================

class ITPortalTool(Base):
    __tablename__ = "it_portal_tools"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, index=True)
    slug = Column(String, unique=True, nullable=False, index=True)
    category = Column(String, default="General", index=True)
    description = Column(Text)
    website_url = Column(Text, nullable=False)
    login_url = Column(Text)
    icon = Column(String, default="Globe")
    launch_mode = Column(String, default="manual_credential", index=True)
    status = Column(String, default="active", index=True)
    is_active = Column(Boolean, default=True, index=True)
    metadata_json = Column(JSON)
    # Single-seat lock (e.g. Semrush only allows one signed-in session at a
    # time). When single_seat is true, launch_tool() refuses to hand out a
    # second session while active_session_user_id is set and fresh - see
    # SINGLE_SEAT_STALE_LOCK_SEC in it_tools_router.py for the safety-net
    # expiry that reclaims an abandoned lock if the release call never fires.
    single_seat = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    active_session_user_id = Column(Integer, ForeignKey("users.id"))
    active_session_started_at = Column(DateTime)
    # Last time the holder's open tab checked in (content-semrush.js polls
    # /extension/session/status). Lets a lock whose browser was quit outright
    # - no tab-close release ever fires then - expire within minutes instead
    # of waiting out the long safety net. See SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC.
    active_session_heartbeat_at = Column(DateTime)
    created_by = Column(Integer, ForeignKey("users.id"))
    updated_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ITPortalToolCredential(Base):
    __tablename__ = "it_portal_tool_credentials"

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id"), nullable=False, index=True)
    scope = Column(String, nullable=False, default="company", index=True)  # company/user
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    linked_credential_id = Column(Integer, ForeignKey("it_portal_tool_credentials.id"), index=True)
    login_method = Column(String(40), default="email_password", index=True)
    login_identifier_encrypted = Column(Text)
    # PERF-008 (round 10): keyed hash of the normalized login + the key's id, kept in sync
    # by the listener at the end of this module (utils/login_hash.py).
    login_hash = Column(String(64), index=True)
    login_hash_kid = Column(String(8))
    password_encrypted = Column(Text)
    backup_codes_encrypted = Column(Text)
    totp_secret_encrypted = Column(Text)
    api_key_encrypted = Column(Text)
    notes = Column(Text)
    renewal_date = Column(Date, index=True)
    # Tool Renew configuration (Admin Queue -> Tool Renew). These describe
    # this specific account's billing/renewal shape independently of any
    # other account on the same tool -- see utils/tool_renewal_service.py,
    # the single place that interprets them.
    credit_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    renewal_type = Column(String(20), nullable=False, default="MANUAL", server_default=text("'MANUAL'"), index=True)  # MONTHLY | QUARTERLY | HALF_YEARLY | YEARLY | CREDIT_CONSUMPTION | MANUAL | FREE | NOT_PURCHASED
    auto_renew = Column(Boolean, nullable=False, default=False, server_default=text("false"))  # only meaningful for the subscription plans (MONTHLY..YEARLY)
    credit_reset = Column(String(20), nullable=False, default="CYCLE", server_default=text("'CYCLE'"))  # CYCLE (each plan period) | MONTHLY
    purchase_date = Column(Date)
    # What this account costs, independent of the credit system -- the one
    # number a plain monthly/manual (non-credit) tool needs that ToolCreditRate
    # has no room for (it requires package_credits > 0). When credit_enabled
    # is also true, this same figure is mirrored into ToolCreditRate.package_rupees
    # so cost-per-credit and existing report costing keep working unchanged.
    tool_cost = Column(Numeric(12, 2))
    is_active = Column(Boolean, default=True, index=True)
    created_by = Column(Integer, ForeignKey("users.id"))
    updated_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ITPortalToolAudit(Base):
    __tablename__ = "it_portal_tool_audit"

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id"), index=True)
    credential_id = Column(Integer, ForeignKey("it_portal_tool_credentials.id"), index=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    target_user_id = Column(Integer, ForeignKey("users.id"), index=True)
    action = Column(String, nullable=False, index=True)
    details_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class ITPortalToolUsageEvent(Base):
    __tablename__ = "it_portal_tool_usage_events"

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id"), nullable=False, index=True)
    credential_id = Column(Integer, ForeignKey("it_portal_tool_credentials.id"), index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    event_type = Column(String, nullable=False, index=True)
    event_date = Column(Date, nullable=False, index=True)
    status = Column(String, nullable=False, default="captured", index=True)
    model_label = Column(String(255))
    duration_label = Column(String(80))
    resolution_label = Column(String(80))
    prompt_text = Column(Text)
    expected_credits = Column(Money)
    credits_before = Column(Money)
    credits_after = Column(Money)
    credits_burned = Column(Money)
    external_event_id = Column(String(160), index=True)
    generation_id = Column(String(160), index=True)
    request_id = Column(String(160), index=True)
    fingerprint = Column(String(160), index=True)
    source = Column(String(80), index=True)
    schema_version = Column(Integer)
    confidence = Column(Float)
    metadata_json = Column(JSON)
    # Task Mapping (see utils/task_gate.py) - which internal Task the user had
    # selected in the pre-generate gate at the moment they clicked Generate,
    # mirroring FreepikCaptureEvent's identical fields. linked_task_name is a
    # denormalized snapshot so reporting/audits keep a readable label even if
    # the task is later renamed or deleted (ON DELETE SET NULL on the FK).
    linked_task_id = Column(Integer, ForeignKey("tasks.id", ondelete="SET NULL"), index=True)
    linked_task_name = Column(String(255))
    # Client Mapping - independent of Task Mapping above (see utils/client_gate.py).
    linked_client_id = Column(Integer, ForeignKey("generation_clients.id", ondelete="SET NULL"), index=True)
    linked_client_name = Column(String(255))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "toolId": self.tool_id,
            "credentialId": self.credential_id,
            "userId": self.user_id,
            "eventType": self.event_type,
            "eventDate": self.event_date.isoformat() if self.event_date else None,
            "status": self.status,
            "modelLabel": self.model_label,
            "durationLabel": self.duration_label,
            "resolutionLabel": self.resolution_label,
            "promptText": self.prompt_text,
            "expectedCredits": self.expected_credits,
            "creditsBefore": self.credits_before,
            "creditsAfter": self.credits_after,
            "creditsBurned": self.credits_burned,
            "externalEventId": self.external_event_id,
            "generationId": self.generation_id,
            "requestId": self.request_id,
            "fingerprint": self.fingerprint,
            "source": self.source,
            "schemaVersion": self.schema_version,
            "confidence": self.confidence,
            "linkedTaskId": self.linked_task_id,
            "linkedTaskName": self.linked_task_name,
            "linkedClientId": self.linked_client_id,
            "linkedClientName": self.linked_client_name,
            "metadata": self.metadata_json or {},
            "createdAt": serialize_utc_datetime(self.created_at),
        }


class ToolCreditBalanceSnapshot(Base):
    """A tool account's credit balance as the tool itself reported it (Kling's
    Credit Details: remaining = membership + top-up + bonus; Freepik/Magnific's
    wallet: credits, plan, billing period), captured by the browser extension
    whenever the tool's page loads it. One tool has many accounts, so rows are
    per account. A new row is written when the balance changes; an unchanged
    report only moves last_seen_at. See utils/tool_balance.py."""
    __tablename__ = "tool_credit_balance_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id"), nullable=False, index=True)
    # The company account (a person's seat resolves to the account it is linked to).
    credential_id = Column(Integer, ForeignKey("it_portal_tool_credentials.id"), index=True)
    # How the account was worked out: explicit / account / launch / inferred (utils/tool_balance.py).
    credential_resolution = Column(String(20))
    scope = Column(String(20), default="PERSONAL")      # the tool's workspace: PERSONAL, TEAM, ...
    external_account_id = Column(String(80), index=True)  # the tool's own account id (Freepik walletId)
    total_credits = Column(Money, nullable=False)
    membership_credits = Column(Money)
    topup_credits = Column(Money)
    bonus_credits = Column(Money)
    plan_name = Column(String(80))                      # e.g. "Premium+"
    period_total_credits = Column(Money)                # credits in the current billing period
    period_spent_credits = Column(Money)                # spent so far in it
    renews_at = Column(DateTime)                        # next billing / credit reset
    soonest_expiry_at = Column(DateTime)                # first pot with credits left to expire
    soonest_expiry_credits = Column(Money)
    next_grant_at = Column(DateTime)                    # next free daily credits
    pots_json = Column(JSON)                            # [{type, name, left, granted, startsAt, expiresAt}]
    tickets_json = Column(JSON)                         # free-generation vouchers [{type, left, expiresAt}]
    reported_by = Column(Integer, ForeignKey("users.id"), index=True)
    captured_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    last_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    __table_args__ = (
        Index("ix_tool_credit_balance_snapshots_credential_seen", "credential_id", "last_seen_at"),
    )


class ToolCreditRate(Base):
    """Credit -> currency conversion rates for cost/ROI analytics.

    Rates are keyed primarily by ``credential_id`` (an IT-portal Kling account):
    different accounts buy credits at a different rupee price, so each carries its
    own rate. A record is costed by resolving the account it came from
    (``generation_records.source_usage_event_id`` -> usage event -> ``credential_id``);
    records with no linkable account fall back to the global default row
    (``credential_id``, ``tool_id`` and ``provider`` all NULL).

    Pricing is entered as a package (``package_credits`` bought for
    ``package_rupees``); ``rate_per_credit`` is the derived per-credit rate and is
    the value used for costing. A row is active on a date when
    ``effective_from <= date`` and (``effective_to`` IS NULL OR ``date <= effective_to``).
    """

    __tablename__ = "tool_credit_rates"
    __table_args__ = (
        Index("ix_tool_credit_rates_credential_effective", "credential_id", "effective_from"),
        Index("ix_tool_credit_rates_provider_effective", "provider", "effective_from"),
        Index("ix_tool_credit_rates_tool_effective", "tool_id", "effective_from"),
    )

    id = Column(Integer, primary_key=True, index=True)
    credential_id = Column(
        Integer, ForeignKey("it_portal_tool_credentials.id", ondelete="CASCADE"), index=True
    )  # the Kling account this rate applies to; NULL = global default
    provider = Column(String(40), index=True)  # e.g. 'kling'; retained for the global default row
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id", ondelete="CASCADE"), index=True)  # optional
    currency = Column(String(8), nullable=False, default="INR")
    package_credits = Column(Numeric(14, 4))  # credits bought in the package (input)
    package_rupees = Column(Numeric(14, 4))   # rupees paid for the package (input)
    rate_per_credit = Column(Numeric(12, 4), nullable=False)  # derived: package_rupees / package_credits
    effective_from = Column(
        Date, nullable=False, default=lambda: datetime.utcnow().date(), server_default=text("CURRENT_DATE")
    )
    effective_to = Column(Date)  # NULL = still current
    notes = Column(Text)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(
        DateTime, default=datetime.utcnow, nullable=False, index=True, server_default=text("CURRENT_TIMESTAMP")
    )

    def to_dict(self):
        return {
            "id": self.id,
            "credentialId": self.credential_id,
            "provider": self.provider,
            "toolId": self.tool_id,
            "currency": self.currency,
            "packageCredits": float(self.package_credits) if self.package_credits is not None else None,
            "packageRupees": float(self.package_rupees) if self.package_rupees is not None else None,
            "ratePerCredit": float(self.rate_per_credit) if self.rate_per_credit is not None else None,
            "effectiveFrom": self.effective_from.isoformat() if self.effective_from else None,
            "effectiveTo": self.effective_to.isoformat() if self.effective_to else None,
            "notes": self.notes,
            "createdBy": self.created_by,
            "createdAt": serialize_utc_datetime(self.created_at),
        }


class ToolGenerationPrice(Base):
    """Fixed credits per generation for tools that never report a cost of
    their own (Suno: one song = N credits).

    Dated, so a price change only affects generations from its date on: a
    row applies to generations whose IST date is within
    [effective_from, effective_to] (effective_to NULL = still current).
    services/generation_pricing.py stamps the price onto each generation's
    credits field, so every report reads it like a captured cost.
    """

    __tablename__ = "tool_generation_prices"
    __table_args__ = (Index("ix_tool_generation_prices_tool_effective", "tool", "effective_from"),)

    id = Column(Integer, primary_key=True, index=True)
    tool = Column(String(40), nullable=False, index=True)          # e.g. "Suno"
    credits_per_generation = Column(Integer, nullable=False)
    effective_from = Column(Date, nullable=False)
    effective_to = Column(Date)                                     # NULL = still current
    notes = Column(Text)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class GenerationProject(Base):
    __tablename__ = "generation_projects"
    __table_args__ = (
        Index(
            "ux_generation_projects_owner_normalized_name_active",
            "owner_user_id",
            "normalized_name",
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
            sqlite_where=text("archived_at IS NULL"),
        ),
        Index("ix_generation_projects_owner_updated_at", "owner_user_id", "updated_at"),
        Index("ix_generation_projects_archived_at", "archived_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    normalized_name = Column(String(200), nullable=False)
    description = Column(Text)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    updated_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False, index=True)
    archived_at = Column(DateTime)

    records = relationship("GenerationRecord", back_populates="project")

    def to_dict(self):
        return {
            "id": self.id,
            "ownerUserId": self.owner_user_id,
            "name": self.name,
            "normalizedName": self.normalized_name,
            "description": self.description,
            "createdBy": self.created_by,
            "updatedBy": self.updated_by,
            "createdAt": serialize_utc_datetime(self.created_at),
            "updatedAt": serialize_utc_datetime(self.updated_at),
            "archivedAt": serialize_utc_datetime(self.archived_at),
        }


class GenerationRecoveryAudit(Base):
    __tablename__ = "generation_recovery_audits"
    __table_args__ = (
        Index("ix_generation_recovery_audits_admin_created_at", "requested_by_admin_id", "created_at"),
        Index("ix_generation_recovery_audits_provider_action_created_at", "provider", "action_type", "created_at"),
        Index("ix_generation_recovery_audits_date_range_created_at", "date_from", "date_to", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    provider = Column(String(40), nullable=False, default="kling", index=True)
    action_type = Column(String(40), nullable=False, index=True)
    requested_by_admin_id = Column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    date_from = Column(Date, nullable=False, index=True)
    date_to = Column(Date, nullable=False, index=True)
    kling_count = Column(Integer, nullable=False, default=0)
    database_count = Column(Integer, nullable=False, default=0)
    missing_count = Column(Integer, nullable=False, default=0)
    imported_count = Column(Integer, nullable=False, default=0)
    duplicate_count = Column(Integer, nullable=False, default=0)
    status = Column(String(40), nullable=False, default="started", index=True)
    filters_json = Column(JSON)
    report_json = Column(JSON)
    error_message = Column(Text)
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    records = relationship("GenerationRecord", back_populates="recovery_audit")

    def to_dict(self):
        return {
            "id": self.id,
            "provider": self.provider,
            "actionType": self.action_type,
            "requestedByAdminId": self.requested_by_admin_id,
            "dateFrom": self.date_from.isoformat() if self.date_from else None,
            "dateTo": self.date_to.isoformat() if self.date_to else None,
            "klingCount": self.kling_count,
            "databaseCount": self.database_count,
            "missingCount": self.missing_count,
            "importedCount": self.imported_count,
            "duplicateCount": self.duplicate_count,
            "status": self.status,
            "errorMessage": self.error_message,
            "startedAt": serialize_utc_datetime(self.started_at),
            "completedAt": serialize_utc_datetime(self.completed_at),
            "createdAt": serialize_utc_datetime(self.created_at),
        }


ADMIN_VIDEO_URL_TTL_SECONDS = 6 * 60 * 60


def _admin_video_url(metadata_json) -> Optional[str]:
    """Fresh presigned URL for a video an admin uploaded onto a card (see
    routers/generation_records_router.py's upload endpoint). Kept in metadata,
    not canonical_asset_url, because capture sync rewrites that column. The
    bucket is private, so the URL is minted per response, never stored."""
    admin_video = metadata_json.get("adminVideo") if isinstance(metadata_json, dict) else None
    key = admin_video.get("key") if isinstance(admin_video, dict) else None
    if not key:
        return None
    try:
        if not r2_storage.is_configured():
            return None
        return r2_storage.generate_presigned_url(
            key, expires_in=ADMIN_VIDEO_URL_TTL_SECONDS, client=r2_storage.shared_client(), inline=True,
        )
    except Exception:
        return None


class GenerationRecord(Base):
    __tablename__ = "generation_records"
    __table_args__ = (
        CheckConstraint(
            "provider_task_id IS NOT NULL OR provider_generation_id IS NOT NULL OR canonical_asset_key IS NOT NULL",
            name="ck_generation_records_identity_present",
        ),
        Index(
            "ux_generation_records_provider_task_id",
            "provider",
            "provider_task_id",
            unique=True,
            postgresql_where=text("provider_task_id IS NOT NULL"),
            sqlite_where=text("provider_task_id IS NOT NULL"),
        ),
        Index(
            "ux_generation_records_provider_generation_id",
            "provider",
            "provider_generation_id",
            unique=True,
            postgresql_where=text("provider_generation_id IS NOT NULL"),
            sqlite_where=text("provider_generation_id IS NOT NULL"),
        ),
        Index(
            "ux_generation_records_provider_asset_key",
            "provider",
            "canonical_asset_key",
            unique=True,
            postgresql_where=text("canonical_asset_key IS NOT NULL"),
            sqlite_where=text("canonical_asset_key IS NOT NULL"),
        ),
        Index(
            "ux_generation_records_source_usage_event_id",
            "source_usage_event_id",
            unique=True,
            postgresql_where=text("source_usage_event_id IS NOT NULL"),
            sqlite_where=text("source_usage_event_id IS NOT NULL"),
        ),
        Index("ix_generation_records_owner_project_created_at", "owner_user_id", "project_id", "created_at"),
        Index("ix_generation_records_owner_status_created_at", "owner_user_id", "ownership_status", "created_at"),
        Index("ix_generation_records_project_created_at", "project_id", "created_at"),
        Index("ix_generation_records_ingestion_created_at", "ingestion_source", "created_at"),
        Index("ix_generation_records_favorite_created_at", "is_favorite", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    provider = Column(String(40), nullable=False, default="kling", index=True)
    provider_task_id = Column(String(160), index=True)
    provider_generation_id = Column(String(160), index=True)
    canonical_asset_url = Column(Text)
    canonical_asset_key = Column(String(255), index=True)
    prompt_text = Column(Text)
    model_label = Column(String(255))
    duration_label = Column(String(80))
    resolution_label = Column(String(80))
    credits_burned = Column(Money)
    # Admin-entered credits; held over credits_burned by utils/admin_card_credits.py.
    admin_credits = Column(Money)
    ingestion_source = Column(String(40), nullable=False, default="captured", index=True)
    capture_status = Column(String(40), nullable=False, default="active", index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    ownership_status = Column(String(40), nullable=False, default="unknown", index=True)
    ownership_source = Column(String(80))
    ownership_notes = Column(Text)
    assigned_by_admin_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    assigned_at = Column(DateTime)
    project_id = Column(Integer, ForeignKey("generation_projects.id", ondelete="SET NULL"), index=True)
    source_usage_event_id = Column(Integer, ForeignKey("it_portal_tool_usage_events.id", ondelete="SET NULL"), index=True)
    recovery_audit_id = Column(Integer, ForeignKey("generation_recovery_audits.id", ondelete="SET NULL"), index=True)
    recovered_by_admin_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    recovered_at = Column(DateTime)
    # Task Mapping: which internal Task (tasks.id) this generation was
    # attributed to at generate-time (see utils/task_gate.py). linked_task_name
    # is a denormalized snapshot so reporting/audits keep a readable label even
    # if the task is later renamed or deleted (ON DELETE SET NULL on the FK).
    linked_task_id = Column(Integer, ForeignKey("tasks.id", ondelete="SET NULL"), index=True)
    linked_task_name = Column(String(255))
    # Client Mapping - independent of Task Mapping above (see GenerationClient).
    linked_client_id = Column(Integer, ForeignKey("generation_clients.id", ondelete="SET NULL"), index=True)
    linked_client_name = Column(String(255))
    metadata_json = Column(JSON)
    is_favorite = Column(Boolean, nullable=False, default=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False, index=True)
    archived_at = Column(DateTime, index=True)

    project = relationship("GenerationProject", back_populates="records")
    recovery_audit = relationship("GenerationRecoveryAudit", back_populates="records")

    def to_dict(self):
        return {
            "id": self.id,
            "provider": self.provider,
            "providerTaskId": self.provider_task_id,
            "providerGenerationId": self.provider_generation_id,
            "canonicalAssetUrl": _admin_video_url(self.metadata_json) or self.canonical_asset_url,
            "capturedAssetUrl": self.canonical_asset_url,
            "canonicalAssetKey": self.canonical_asset_key,
            "promptText": self.prompt_text,
            "modelLabel": self.model_label,
            "durationLabel": self.duration_label,
            "resolutionLabel": self.resolution_label,
            "creditsBurned": self.credits_burned,
            "ingestionSource": self.ingestion_source,
            "captureStatus": self.capture_status,
            "ownerUserId": self.owner_user_id,
            "ownershipStatus": self.ownership_status,
            "ownershipSource": self.ownership_source,
            "ownershipNotes": self.ownership_notes,
            "assignedByAdminId": self.assigned_by_admin_id,
            "assignedAt": serialize_utc_datetime(self.assigned_at),
            "projectId": self.project_id,
            "sourceUsageEventId": self.source_usage_event_id,
            "recoveryAuditId": self.recovery_audit_id,
            "recoveredByAdminId": self.recovered_by_admin_id,
            "recoveredAt": serialize_utc_datetime(self.recovered_at),
            "linkedTaskId": self.linked_task_id,
            "linkedTaskName": self.linked_task_name,
            "linkedClientId": self.linked_client_id,
            "linkedClientName": self.linked_client_name,
            "metadata": self.metadata_json or {},
            "isFavorite": bool(self.is_favorite),
            "createdAt": serialize_utc_datetime(self.created_at),
            "updatedAt": serialize_utc_datetime(self.updated_at),
            "archivedAt": serialize_utc_datetime(self.archived_at),
        }


class GenerationTag(Base):
    __tablename__ = "generation_tags"
    __table_args__ = (
        UniqueConstraint("generation_id", "normalized_tag", name="ux_generation_tags_generation_normalized"),
        Index("ix_generation_tags_normalized_tag", "normalized_tag"),
        Index("ix_generation_tags_generation_id", "generation_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    generation_id = Column(Integer, ForeignKey("generation_records.id", ondelete="CASCADE"), nullable=False)
    tag = Column(String(80), nullable=False)
    normalized_tag = Column(String(80), nullable=False)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "generationId": self.generation_id,
            "tag": self.tag,
            "createdBy": self.created_by,
            "createdAt": serialize_utc_datetime(self.created_at),
        }


class GenerationCollection(Base):
    __tablename__ = "generation_collections"
    __table_args__ = (
        Index(
            "ux_generation_collections_owner_normalized_name_active",
            "owner_user_id", "normalized_name",
            unique=True,
            postgresql_where=text("archived_at IS NULL"),
            sqlite_where=text("archived_at IS NULL"),
        ),
        Index("ix_generation_collections_owner_updated_at", "owner_user_id", "updated_at"),
        Index("ix_generation_collections_archived_at", "archived_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    normalized_name = Column(String(200), nullable=False)
    description = Column(Text)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    updated_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False, index=True)
    archived_at = Column(DateTime)

    def to_dict(self):
        return {
            "id": self.id,
            "ownerUserId": self.owner_user_id,
            "name": self.name,
            "normalizedName": self.normalized_name,
            "description": self.description,
            "createdBy": self.created_by,
            "updatedBy": self.updated_by,
            "createdAt": serialize_utc_datetime(self.created_at),
            "updatedAt": serialize_utc_datetime(self.updated_at),
            "archivedAt": serialize_utc_datetime(self.archived_at),
        }


class GenerationCollectionMember(Base):
    __tablename__ = "generation_collection_members"
    __table_args__ = (
        UniqueConstraint("collection_id", "generation_id", name="ux_generation_collection_members_collection_generation"),
        Index("ix_generation_collection_members_collection_id", "collection_id"),
        Index("ix_generation_collection_members_generation_id", "generation_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    collection_id = Column(Integer, ForeignKey("generation_collections.id", ondelete="CASCADE"), nullable=False)
    generation_id = Column(Integer, ForeignKey("generation_records.id", ondelete="CASCADE"), nullable=False)
    added_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    added_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "collectionId": self.collection_id,
            "generationId": self.generation_id,
            "addedBy": self.added_by,
            "addedAt": serialize_utc_datetime(self.added_at),
        }


class GenerationProjectEvent(Base):
    """Activity log for a generation project's timeline (project_created, generation_assigned, etc.)."""
    __tablename__ = "generation_project_events"
    __table_args__ = (
        Index("ix_generation_project_events_project_created_at", "project_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("generation_projects.id", ondelete="CASCADE"), nullable=False)
    generation_id = Column(Integer, ForeignKey("generation_records.id", ondelete="SET NULL"))
    actor_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    event_type = Column(String(40), nullable=False)
    description = Column(Text)
    metadata_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "projectId": self.project_id,
            "generationId": self.generation_id,
            "actorUserId": self.actor_user_id,
            "eventType": self.event_type,
            "description": self.description,
            "metadata": self.metadata_json or {},
            "createdAt": serialize_utc_datetime(self.created_at),
        }


# NOTE: ChatGPT Capture & Conversation Intelligence models now live in
# providers/chatgpt/models.py (see providers/chatgpt/__init__.py for
# Base.metadata registration). Kept out of this file per the modular
# provider architecture: each provider owns its own models/migrations.


class ITPortalToolMailbox(Base):
    __tablename__ = "it_portal_tool_mailboxes"

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id"), nullable=False, unique=True, index=True)
    email_address = Column(String(255), nullable=False)
    app_password_encrypted = Column(Text, nullable=False)
    otp_sender_filter = Column(String(255))
    otp_subject_pattern = Column(String(255))
    otp_regex = Column(String(255), nullable=False, default=r"\b(\d{4,8})\b")
    auth_link_pattern = Column(String(255))
    auth_link_host = Column(String(255))
    mailboxes_json = Column(JSON)
    created_by = Column(Integer, ForeignKey("users.id"))
    updated_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ==================== GROUP CHAT MODELS ====================

class GroupChat(Base):
    __tablename__ = "group_chats"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, index=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_message_at = Column(DateTime, default=datetime.utcnow, index=True)
    is_archived = Column(Boolean, default=False, index=True)


class GroupChatMember(Base):
    __tablename__ = "group_chat_members"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("group_chats.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String, default="member", index=True)  # admin/member
    joined_at = Column(DateTime, default=datetime.utcnow, index=True)
    is_active = Column(Boolean, default=True, index=True)


class GroupChatMessage(Base):
    __tablename__ = "group_chat_messages"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("group_chats.id"), nullable=False, index=True)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    reply_to_message_id = Column(Integer, ForeignKey("group_chat_messages.id"), index=True)
    message = Column(Text, nullable=False)
    attachments_json = Column(JSON)
    mentions_json = Column(JSON)
    forward_metadata_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    edited_at = Column(DateTime)
    deleted_at = Column(DateTime, index=True)
    pinned_at = Column(DateTime, index=True)
    pinned_by = Column(Integer, ForeignKey("users.id"))


class DirectMessage(Base):
    __tablename__ = "direct_messages"

    id = Column(Integer, primary_key=True)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    recipient_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    reply_to_message_id = Column(Integer, ForeignKey("direct_messages.id"), index=True)
    message = Column(Text, nullable=False)
    attachments_json = Column(JSON)
    forward_metadata_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    edited_at = Column(DateTime)
    deleted_at = Column(DateTime, index=True)
    pinned_at = Column(DateTime, index=True)
    pinned_by = Column(Integer, ForeignKey("users.id"))


class ChatThreadMute(Base):
    """Per-user mute of a chat thread.

    thread_id is the group id for scope "group" and the other participant's
    user id for scope "direct" (a direct mute is one-sided).
    """
    __tablename__ = "chat_thread_mutes"
    __table_args__ = (
        UniqueConstraint("user_id", "message_scope", "thread_id", name="ux_chat_thread_mutes_user_scope_thread"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    message_scope = Column(String(20), nullable=False)
    thread_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ChatMessageReadReceipt(Base):
    __tablename__ = "chat_message_read_receipts"
    __table_args__ = (
        UniqueConstraint("message_scope", "message_id", "user_id", name="ux_chat_message_read_receipts_scope_message_user"),
        Index("ix_chat_message_read_receipts_scope_message", "message_scope", "message_id"),
        Index("ix_chat_message_read_receipts_user_scope", "user_id", "message_scope"),
    )

    id = Column(Integer, primary_key=True)
    message_scope = Column(String(20), nullable=False, index=True)
    message_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    delivered_at = Column(DateTime, index=True)
    seen_at = Column(DateTime, index=True)


class ChatMessageReaction(Base):
    __tablename__ = "chat_message_reactions"
    __table_args__ = (
        UniqueConstraint("message_scope", "message_id", "user_id", name="ux_chat_message_reactions_scope_message_user"),
        Index("ix_chat_message_reactions_scope_message", "message_scope", "message_id"),
        Index("ix_chat_message_reactions_user_scope", "user_id", "message_scope"),
    )

    id = Column(Integer, primary_key=True)
    message_scope = Column(String(20), nullable=False, index=True)
    message_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    emoji = Column(String(32), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)


# ==================== ARCHIVE DATABASE MODELS ====================

class ArchivedTask(ArchiveBase):
    """Permanent storage of all tasks (even deleted ones)"""
    __tablename__ = "archived_tasks"
    
    id = Column(Integer, primary_key=True)
    original_task_id = Column(Integer, index=True)
    task_data = Column(JSON, nullable=False)  # Complete task snapshot
    
    archived_at = Column(DateTime, default=datetime.utcnow, index=True)
    archived_by = Column(Integer)
    archive_reason = Column(String)  # deleted, completed, cancelled
    
    def to_dict(self):
        return {
            "id": self.id,
            "originalTaskId": self.original_task_id,
            "taskData": self.task_data,
            "archivedAt": serialize_utc_datetime(self.archived_at),
            "archiveReason": self.archive_reason
        }


class ActivityLog(ArchiveBase):
    """Log every single action in the system"""
    __tablename__ = "activity_log"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, index=True)
    task_id = Column(Integer, index=True)
    
    action = Column(String, nullable=False, index=True)
    entity_type = Column(String)  # task, comment, attachment, etc.
    entity_id = Column(Integer)
    
    details = Column(JSON)
    ip_address = Column(String)
    user_agent = Column(String)
    
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    
    def to_dict(self):
        return {
            "id": self.id,
            "userId": self.user_id,
            "taskId": self.task_id,
            "action": self.action,
            "details": self.details,
            "timestamp": serialize_utc_datetime(self.timestamp)
        }


# ==================== REPORT DISTRIBUTION MODELS ====================

class SavedReport(Base):
    """A report built in the Report Builder, saved to the library for reuse/export/history."""
    __tablename__ = "saved_reports"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    definition_json = Column(JSON, nullable=False)  # {branding, blocks}
    html_snapshot = Column(Text)                    # rendered HTML at save time
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    department = Column(String(255), index=True)
    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    def to_dict(self, include_definition=False):
        data = {
            "id": self.id,
            "name": self.name,
            "ownerUserId": self.owner_user_id,
            "department": self.department,
            "version": self.version,
            "createdAt": serialize_utc_datetime(self.created_at),
            "updatedAt": serialize_utc_datetime(self.updated_at),
        }
        if include_definition:
            data["definition"] = self.definition_json or {}
        return data


class CaptureNormalizeRetry(Base):
    """Round 11 (REL-R11-B4-05): a capture event whose normalization failed after its one retry,
    waiting for services/capture_retry_sweep.py to re-run it (providers/normalize_retry.py)."""
    __tablename__ = "capture_normalize_retries"
    __table_args__ = (
        UniqueConstraint("normalizer", "event_id", name="ux_capture_normalize_retries_normalizer_event"),
    )

    id = Column(Integer, primary_key=True, index=True)
    normalizer = Column(String(200), nullable=False)      # "providers.x.normalization:normalize_capture_event"
    event_model = Column(String(200), nullable=False)     # "providers.x.models:XCaptureEvent"
    event_id = Column(Integer, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text)
    next_attempt_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AppSetting(Base):
    """Small key/value store for admin-editable settings (e.g. SMTP delivery).

    Secrets inside ``value_json`` are encrypted with the same Fernet helper the
    tool credentials use — never store a password here in clear text.
    """
    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(80), nullable=False, unique=True, index=True)
    value_json = Column(JSON, nullable=False, default=dict)
    updated_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        server_default=text("CURRENT_TIMESTAMP"))
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        onupdate=datetime.utcnow, server_default=text("CURRENT_TIMESTAMP"))

    def to_dict(self):
        return {
            "key": self.key,
            "value": self.value_json or {},
            "updatedAt": serialize_utc_datetime(self.updated_at),
        }


class ReportSchedule(Base):
    """A recurring report: render + export + (optional) email on a cadence."""
    __tablename__ = "report_schedules"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    definition_json = Column(JSON, nullable=False)
    cadence = Column(String(20), nullable=False, default="weekly")  # daily|weekly|monthly
    hour_utc = Column(Integer, nullable=False, default=8)
    weekday = Column(Integer)          # 0=Mon (weekly)
    day_of_month = Column(Integer)     # 1-28 (monthly)
    recipients_json = Column(JSON)     # ["a@x.com", ...]
    formats_json = Column(JSON)        # ["pdf","xlsx"]
    active = Column(Boolean, nullable=False, default=True, index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    next_run_at = Column(DateTime, index=True)
    last_run_at = Column(DateTime)
    last_status = Column(String(40))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "cadence": self.cadence,
            "hourUtc": self.hour_utc,
            "weekday": self.weekday,
            "dayOfMonth": self.day_of_month,
            "recipients": self.recipients_json or [],
            "formats": self.formats_json or [],
            "active": bool(self.active),
            "ownerUserId": self.owner_user_id,
            "nextRunAt": serialize_utc_datetime(self.next_run_at),
            "lastRunAt": serialize_utc_datetime(self.last_run_at),
            "lastStatus": self.last_status,
            "createdAt": serialize_utc_datetime(self.created_at),
        }


class ReportAuditLog(Base):
    """Traceability for report actions: created, exported, deleted, run, sent, email_skipped."""
    __tablename__ = "report_audit_log"

    id = Column(Integer, primary_key=True, index=True)
    report_id = Column(Integer, index=True)
    schedule_id = Column(Integer, index=True)
    action = Column(String(40), nullable=False, index=True)
    format = Column(String(20))
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    detail = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "reportId": self.report_id,
            "scheduleId": self.schedule_id,
            "action": self.action,
            "format": self.format,
            "userId": self.user_id,
            "detail": self.detail,
            "createdAt": serialize_utc_datetime(self.created_at),
        }


class SheetActivity(Base):
    """One edit or structural change captured in the shared Google Sheet by
    apps-script/Code.gs (installable onEdit / onChange triggers) and POSTed
    to routers/sheet_activity_router.py.

    event_id is minted by the script, so a retry, a resend from the
    _AuditLog backup tab or a backfill can never store the same change
    twice. timestamp is when the change happened (UTC, from the script);
    received_at is when the backend stored it. user_email is NULL when Apps
    Script could not see the editor (outside the Workspace domain, consumer
    accounts) - the dashboard shows that as "Unknown user".
    """
    __tablename__ = "sheet_activity"
    __table_args__ = (
        Index("ix_sheet_activity_sheet_timestamp", "sheet_name", "timestamp"),
        Index("ix_sheet_activity_user_timestamp", "user_email", "timestamp"),
    )

    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(String(64), nullable=False, unique=True, index=True)
    timestamp = Column(DateTime, nullable=False, index=True)
    received_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    user_email = Column(String(320), index=True)
    spreadsheet_id = Column(String(128), nullable=False, index=True)
    sheet_name = Column(String(255), index=True)
    range_a1 = Column(String(64))
    row = Column(Integer)
    column = Column(Integer)
    num_rows = Column(Integer)
    num_columns = Column(Integer)
    change_type = Column(String(24), nullable=False, index=True)
    old_value = Column(Text)
    new_value = Column(Text)        # single cell value, or a JSON grid of new values for multi-cell edits
    formula = Column(Text)
    is_multi_cell = Column(Boolean, nullable=False, default=False)
    truncated = Column(Boolean, nullable=False, default=False)
    source = Column(String(20), nullable=False, default="webhook")  # webhook | resend | backfill

    def to_dict(self):
        return {
            "id": self.id,
            "eventId": self.event_id,
            "timestamp": serialize_utc_datetime(self.timestamp),
            "receivedAt": serialize_utc_datetime(self.received_at),
            "userEmail": self.user_email,
            "spreadsheetId": self.spreadsheet_id,
            "sheetName": self.sheet_name,
            "range": self.range_a1,
            "row": self.row,
            "column": self.column,
            "numRows": self.num_rows,
            "numColumns": self.num_columns,
            "changeType": self.change_type,
            "oldValue": self.old_value,
            "newValue": self.new_value,
            "formula": self.formula,
            "isMultiCell": bool(self.is_multi_cell),
            "truncated": bool(self.truncated),
            "source": self.source,
        }


# ==================== CONTENT SHEETS (Sheets section) ====================
class TrackedSheet(Base):
    """A Google Sheet registered in the Sheets section (see
    services/sheets/). Generic on purpose: columns are mapped by header name
    in mapping_json, so any sheet with any columns can be added.

    mapping_json: {"<header>": {"role": <role>, "side": "input"|"output"|"ignore"}}
        roles: topic, input, structure, status, final_link, output, row_number, request_id, ignore
    tabs_json:    [{"name": "<tab>", "tracked": bool}]
    statuses_json: {"awaiting": "Awaiting Approval", "approved": "Approved",
                    "in_progress": "In Progress", "delivered": "Delivered"}
    config_json:  {"keyColumn": "<header>"|null, "headerRow": 1, "skipExampleRows": true,
                   "stuckAwaitingHours": 48, "stuckInProgressHours": 24}
    poll_lease_until stops two backend workers polling the same sheet at once.
    """
    __tablename__ = "tracked_sheets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    # content_workflow (rows are content requests) | keyword_ranking (rows
    # are keywords, one Position / AI Overview column pair per check run).
    sheet_type = Column(String(32), nullable=False, default="content_workflow",
                        server_default="content_workflow", index=True)
    spreadsheet_id = Column(String(128), nullable=False, unique=True, index=True)
    url = Column(Text, nullable=False)
    # Where people type the input when it is not this sheet (keyword_ranking:
    # the "Keyword URL Source Sheet"). Its Sheet Activity edits name who added a keyword.
    source_spreadsheet_id = Column(String(128), index=True)
    source_url = Column(Text)
    tabs_json = Column(JSON, nullable=False, default=list)
    mapping_json = Column(JSON, nullable=False, default=dict)
    statuses_json = Column(JSON, nullable=False, default=dict)
    config_json = Column(JSON, nullable=False, default=dict)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    last_polled_at = Column(DateTime)
    last_poll_status = Column(String(20))       # ok | error
    last_poll_error = Column(Text)
    poll_lease_until = Column(DateTime)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class TrackedSheetMember(Base):
    """Which non-admin dashboard users may see a registered sheet, and what
    they may do with it. A row means the sheet's card is listed for them;
    the flags gate the card's buttons (managed in Admin Queue -> Sheet Access):

    can_open:         the in-dashboard view (requests / rankings / CSVs)
    can_open_google:  the Google Sheets link
    can_edit_settings: the sheet's Settings (tabs, columns, sync) - never
                      member assignment or deletion, which stay admin-only
    """
    __tablename__ = "tracked_sheet_members"
    __table_args__ = (UniqueConstraint("sheet_id", "user_id", name="uq_tracked_sheet_members_sheet_user"),)

    id = Column(Integer, primary_key=True, index=True)
    sheet_id = Column(Integer, ForeignKey("tracked_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    can_open = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    can_open_google = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    can_edit_settings = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    added_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SheetUserGoogleEmail(Base):
    """A dashboard user's Google account email, when it differs from their
    dashboard login email. Used to attribute sheet edits to people."""
    __tablename__ = "sheet_user_google_emails"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    google_email = Column(String(320), nullable=False, unique=True, index=True)
    updated_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class ContentRequest(Base):
    """One row of a tracked tab: a content request moving through
    (blank) -> Awaiting Approval -> Approved -> In Progress -> Delivered.

    Keyed by (sheet, tab, row_key) where row_key comes from the sheet's key
    column ("Request ID" when the Apps Script added one, else "No."), so a
    row that moves keeps its history. Stage timestamps are when the poller
    first saw each stage (accurate to one poll interval).
    """
    __tablename__ = "content_requests"
    __table_args__ = (
        UniqueConstraint("sheet_id", "tab_name", "row_key", name="uq_content_requests_sheet_tab_key"),
        Index("ix_content_requests_sheet_status", "sheet_id", "status"),
    )

    id = Column(Integer, primary_key=True, index=True)
    sheet_id = Column(Integer, ForeignKey("tracked_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    tab_name = Column(String(255), nullable=False, index=True)
    row_key = Column(String(128), nullable=False)
    row_number = Column(Integer)
    values_json = Column(JSON, nullable=False, default=dict)    # {header: current value}
    topic = Column(Text)
    status = Column(String(80), index=True)
    created_by_email = Column(String(320), index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    first_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    requested_at = Column(DateTime, index=True)                 # Topic first filled in
    awaiting_at = Column(DateTime)
    approved_at = Column(DateTime)
    in_progress_at = Column(DateTime)
    delivered_at = Column(DateTime, index=True)
    error = Column(Text)
    is_imported = Column(Boolean, nullable=False, default=False)  # already existed when the sheet was registered
    last_changed_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    removed_at = Column(DateTime)


class RequestEvent(Base):
    """The timeline of a content request: user inputs and Claude responses."""
    __tablename__ = "request_events"
    __table_args__ = (Index("ix_request_events_request_occurred", "request_id", "occurred_at"),)

    id = Column(Integer, primary_key=True, index=True)
    # content_workflow events set request_id; keyword_ranking events set
    # keyword_id; a ranking run event sets neither.
    request_id = Column(Integer, ForeignKey("content_requests.id", ondelete="CASCADE"), index=True)
    keyword_id = Column(Integer, ForeignKey("keywords.id", ondelete="CASCADE"), index=True)
    sheet_id = Column(Integer, ForeignKey("tracked_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    tab_name = Column(String(255), nullable=False)
    actor_type = Column(String(20), nullable=False, index=True)     # user | claude | seo_api | unknown | system
    actor_email = Column(String(320), index=True)
    event_type = Column(String(40), nullable=False, index=True)
    column_name = Column(String(255))
    old_value = Column(Text)
    new_value = Column(Text)
    metadata_json = Column(JSON)
    occurred_at = Column(DateTime, nullable=False, index=True)
    source = Column(String(20), nullable=False, default="poller")   # poller | import | job
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# ==================== KEYWORD RANKING (Sheets section, keyword_ranking type) ====================
class Keyword(Base):
    """One keyword row on a keyword_ranking sheet's tab (one tab per site).

    row_key = normalised keyword + occurrence number on the tab, so the
    duplicate keywords the sheet does contain stay separate rows. A keyword
    whose text changes in place keeps its id (KEYWORD_EDITED) and history.
    """
    __tablename__ = "keywords"
    __table_args__ = (
        UniqueConstraint("sheet_id", "tab_name", "row_key", name="uq_keywords_sheet_tab_key"),
        Index("ix_keywords_sheet_tab_norm", "sheet_id", "tab_name", "keyword_norm"),
    )

    id = Column(Integer, primary_key=True, index=True)
    sheet_id = Column(Integer, ForeignKey("tracked_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    tab_name = Column(String(255), nullable=False, index=True)
    row_key = Column(String(600), nullable=False)
    keyword = Column(Text, nullable=False)
    keyword_norm = Column(String(500), nullable=False, index=True)
    target_url = Column(Text)
    s_no = Column(String(40))
    row_number = Column(Integer)
    added_by_email = Column(String(320), index=True)
    added_at = Column(DateTime, index=True)          # NULL = already there when the sheet was registered
    first_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    is_imported = Column(Boolean, nullable=False, default=False)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    removed_at = Column(DateTime)


class RankingRun(Base):
    """One ranking check run on one tab: a Position / AI Overview column pair
    (importer) and/or the job's own report (POST /api/sheets/ranking-results)."""
    __tablename__ = "ranking_runs"
    __table_args__ = (
        UniqueConstraint("sheet_id", "tab_name", "run_key", name="uq_ranking_runs_sheet_tab_key"),
        Index("ix_ranking_runs_sheet_date", "sheet_id", "check_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    sheet_id = Column(Integer, ForeignKey("tracked_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    tab_name = Column(String(255), nullable=False, index=True)
    run_key = Column(String(40), nullable=False)          # check date ISO; "#2" for a second run that day
    check_date = Column(Date, nullable=False, index=True)
    label = Column(String(120))                           # header text, e.g. "21-Aug-2026 (Baseline)"
    trigger = Column(String(20), nullable=False, default="manual")  # scheduled | manual | baseline
    column_letter = Column(String(8))
    keywords_checked = Column(Integer, nullable=False, default=0)
    success_count = Column(Integer, nullable=False, default=0)
    failed_count = Column(Integer, nullable=False, default=0)
    source = Column(String(20), nullable=False, default="importer")  # importer | job
    external_run_id = Column(String(120), index=True)
    api = Column(String(80))
    location = Column(String(160))
    gl = Column(String(20))
    cost = Column(Money)
    duration_seconds = Column(Float)
    errors_json = Column(JSON)
    started_at = Column(DateTime)
    finished_at = Column(DateTime)
    first_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class RankingCheck(Base):
    """One keyword's result in one run, normalised from the wide sheet."""
    __tablename__ = "ranking_checks"
    __table_args__ = (
        UniqueConstraint("keyword_id", "run_id", name="uq_ranking_checks_keyword_run"),
        Index("ix_ranking_checks_run", "run_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    keyword_id = Column(Integer, ForeignKey("keywords.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id = Column(Integer, ForeignKey("ranking_runs.id", ondelete="CASCADE"), nullable=False)
    check_date = Column(Date, nullable=False, index=True)
    position = Column(Integer)                     # NULL unless ranked
    bucket = Column(String(24), nullable=False)    # ranked | not_in_top_<N> | failed | unparsed
    depth = Column(Integer)                        # N of "Not in Top N": how deep that run searched
    ai_state = Column(String(16), nullable=False)  # cited | not_cited | none | failed | unparsed | blank
    found_url = Column(Text)                       # from the job report only
    raw_position = Column(String(120))
    raw_ai = Column(String(120))
    raw_response = Column(JSON)                    # from the job report only, trimmed
    is_override = Column(Boolean, nullable=False, default=False)
    source = Column(String(20), nullable=False, default="importer")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class AiLibraryDriveFolder(Base):
    """Cache of the Drive folders the AI Library has created, so an upload
    does not search Drive for its date / user / client folder every time.

    Keyed by (parent, cache_key) rather than by name: cache_key is the date
    ("2026-10-23"), "user:<id>" or "client:<id>", so two people with the same
    display name get separate folders, and renaming a user does not orphan
    their folder. The folder's visible Drive name is only a label.
    """
    __tablename__ = "ai_library_drive_folders"
    __table_args__ = (
        UniqueConstraint("parent_drive_id", "cache_key", name="uq_ai_library_drive_folders_parent_key"),
    )

    id = Column(Integer, primary_key=True, index=True)
    parent_drive_id = Column(String(128), nullable=False)
    cache_key = Column(String(80), nullable=False)
    name = Column(String(255), nullable=False)
    drive_folder_id = Column(String(128), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class AiLibraryUpload(Base):
    """One file a user dropped on the AI Library page.

    The bytes never pass through this server: the router asks Drive for a
    resumable upload session and the browser sends the file straight to it
    (see routers/ai_library_router.py). This row is created as "pending"
    when the session is issued and becomes "complete" only after the server
    has looked the resulting file up on Drive itself.
    """
    __tablename__ = "ai_library_uploads"
    __table_args__ = (
        Index("ix_ai_library_uploads_user_created", "user_id", "created_at"),
        Index("ix_ai_library_uploads_client_created", "client_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    client_id = Column(Integer, ForeignKey("generation_clients.id", ondelete="SET NULL"), index=True)
    # Snapshots, so the history still reads correctly after a rename/delete.
    user_name = Column(String(255))
    client_name = Column(String(255))
    upload_date = Column(Date, nullable=False, index=True)   # IST day; also the date folder
    file_name = Column(String(500), nullable=False)
    mime_type = Column(String(255))
    size_bytes = Column(Numeric(20, 0), nullable=False)
    folder_path = Column(Text)
    drive_folder_id = Column(String(128))
    drive_file_id = Column(String(128), index=True)
    drive_web_link = Column(Text)
    status = Column(String(16), nullable=False, default="pending", index=True)  # pending | complete | failed
    error = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    completed_at = Column(DateTime)

    def to_dict(self):
        return {
            "id": self.id,
            "userId": self.user_id,
            "userName": self.user_name,
            "clientId": self.client_id,
            "clientName": self.client_name,
            "uploadDate": self.upload_date.isoformat() if self.upload_date else None,
            "fileName": self.file_name,
            "mimeType": self.mime_type,
            "sizeBytes": int(self.size_bytes or 0),
            "folderPath": self.folder_path,
            "driveFileId": self.drive_file_id,
            "driveLink": self.drive_web_link,
            "status": self.status,
            "error": self.error,
            "createdAt": serialize_utc_datetime(self.created_at),
            "completedAt": serialize_utc_datetime(self.completed_at),
        }


class AiLibraryShare(Base):
    """One AI Library file shared with one person (AI Library -> File manager
    -> Share). Only that file becomes visible to them - under "Shared with
    me", with preview - never the sharer's other uploads. Removing the row
    un-shares it; deleting either user or the upload removes it too."""
    __tablename__ = "ai_library_shares"
    __table_args__ = (
        UniqueConstraint("upload_id", "shared_with_user_id", name="uq_ai_library_share_upload_user"),
        Index("ix_ai_library_shares_with_created", "shared_with_user_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    upload_id = Column(Integer, ForeignKey("ai_library_uploads.id", ondelete="CASCADE"), nullable=False, index=True)
    shared_with_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    shared_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class AiLibraryFolderShare(Base):
    """A whole AI Library folder shared with one person. They see every file
    in it and below it - including files added later - under "Shared with
    me". `owner_scope_user_id` limits it to that uploader's files (a normal
    user can only share their own); NULL means everyone's files in the folder
    (only an admin can create that). `folder_path` is the folder's full path
    as stored on uploads ("AI Library / 2026-10-23 / chahal / Buffer")."""
    __tablename__ = "ai_library_folder_shares"
    __table_args__ = (
        Index("ix_ai_library_folder_shares_with", "shared_with_user_id", "created_at"),
        Index("ix_ai_library_folder_shares_path", "folder_path"),
    )

    id = Column(Integer, primary_key=True, index=True)
    folder_path = Column(String(1000), nullable=False)
    owner_scope_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    shared_with_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    shared_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class AiLibraryActivity(Base):
    """Admin record of AI Library access: shares and un-shares (files and
    folders), downloads and previews. Names and file names are copied in at
    the time, so the record stays readable after renames or deletions."""
    __tablename__ = "ai_library_activity"
    __table_args__ = (
        Index("ix_ai_library_activity_created", "created_at"),
        Index("ix_ai_library_activity_actor_created", "actor_user_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    action = Column(String(32), nullable=False, index=True)  # share_file|unshare_file|share_folder|unshare_folder|download|preview
    actor_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    actor_name = Column(String(255))
    upload_id = Column(Integer, ForeignKey("ai_library_uploads.id", ondelete="SET NULL"))
    file_name = Column(String(500))
    folder_path = Column(String(1000))
    owner_name = Column(String(255))           # who uploaded the file
    target_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    target_name = Column(String(255))          # who it was shared with / un-shared from
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class ToolSubscriptionSnapshot(Base):
    """A tool's own subscription as the tool reports it (plan, price, billing
    period, next charge) for one company account - read by the browser
    extension when the tool's billing page loads (Claude first; ChatGPT,
    Figma, Envato, Splice next). One row per account, updated in place; the
    account's Tool Renewals dates are synced from it (utils/tool_subscription.py)."""
    __tablename__ = "tool_subscription_snapshots"
    __table_args__ = (
        UniqueConstraint("credential_id", name="uq_tool_subscription_snapshot_credential"),
        Index("ix_tool_subscription_snapshots_tool", "tool_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id", ondelete="CASCADE"), nullable=False)
    credential_id = Column(Integer, ForeignKey("it_portal_tool_credentials.id", ondelete="CASCADE"), nullable=False)
    external_account_id = Column(String(120), index=True)   # the tool's own id (Claude organization uuid)
    resolution = Column(String(20))                         # how the account was matched: explicit / account / launch
    plan_name = Column(String(80))
    billing_interval = Column(String(20))                   # monthly / yearly / ...
    amount = Column(Numeric(12, 2))                         # price per period, in `currency`
    currency = Column(String(8))
    status = Column(String(40))                             # active / cancelled / past_due ...
    next_charge_at = Column(DateTime)
    next_charge_date = Column(Date)
    ends_at = Column(DateTime)                              # a cancelled plan's last day
    field_names = Column(JSON)                              # the response's field names (no values), for parser upkeep
    reported_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    first_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    changed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class ToolSubscriptionEvent(Base):
    """The permanent record behind ToolSubscriptionSnapshot (which only holds
    "now"): one row each time a tool's reported subscription changes - first
    seen, renewed (a billing period closed and the next began), plan / price /
    period changed, cancelled, resumed, payment overdue / paid. Never updated
    or deleted, so past billing periods stay visible after the next renewal
    (Tool Renewals -> History; utils/tool_subscription.py)."""
    __tablename__ = "tool_subscription_events"
    __table_args__ = (
        Index("ix_tool_subscription_events_credential_time", "credential_id", "observed_at"),
        Index("ix_tool_subscription_events_tool_time", "tool_id", "observed_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    tool_id = Column(Integer, ForeignKey("it_portal_tools.id", ondelete="CASCADE"), nullable=False)
    credential_id = Column(Integer, ForeignKey("it_portal_tool_credentials.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(30), nullable=False)               # first_seen / renewed / plan_changed / price_changed / ...
    observed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    plan_name = Column(String(80))                          # the subscription as it was AFTER this event
    billing_interval = Column(String(20))
    amount = Column(Numeric(12, 2))
    currency = Column(String(8))
    status = Column(String(40))
    period_start = Column(Date)                             # first_seen / renewed: the billing period it opens
    period_end = Column(Date)
    details = Column(JSON)                                  # {"from": ..., "to": ..., "estimatedStart": bool}
    reported_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))


class BackgroundJobLease(Base):
    """Which process runs a lifespan background job right now (services/job_lease.py).
    One row per job; with 2+ uvicorn workers only the lease holder runs each
    cycle, so report emails / outbox notifications / mirrors are not done twice."""
    __tablename__ = "background_job_leases"

    job = Column(String(80), primary_key=True)
    owner = Column(String(160))
    lease_until = Column(DateTime)


class RevokedSession(Base):
    """A logged-out session token (SEC-041), by SHA-256 digest - never the token.
    Revocation used to live only in process memory and an evictable Redis key,
    so after a restart, on another worker or once Redis evicted the key, the
    signed token was accepted again for up to 30 days. Checked inside the user
    lookup every authenticated request already makes (auth.py)."""
    __tablename__ = "revoked_sessions"

    token_digest = Column(String(64), primary_key=True)
    user_id = Column(Integer, index=True)
    revoked_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)


class RateLimitCounter(Base):
    """Fixed-window rate-limit counter shared by every worker (ARCH-006, round 10) - the
    fallback when Redis is not configured (utils/db_counters.py). Keys are hashes."""
    __tablename__ = "rate_limit_counters"

    key = Column(String(120), primary_key=True)
    count = Column(Integer, nullable=False, default=0)
    window_ends_at = Column(DateTime, nullable=False, index=True)


class ConsumedExtensionTicket(Base):
    """A launch ticket already used for a one-time OTP / auth-link fetch (BUG-010, round 10),
    by SHA-256 digest. The guard used to be a per-process dict: with 2 workers (or two
    requests at once - it was only marked after the mailbox poll) the same ticket fetched
    twice, and a restart forgot it. The primary key makes the claim atomic across workers;
    rows live until the ticket's own expiry."""
    __tablename__ = "consumed_extension_tickets"

    kind = Column(String(20), primary_key=True)          # "otp" | "auth_link"
    ticket_digest = Column(String(64), primary_key=True)
    user_id = Column(Integer, index=True)
    claimed_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)

# BUG-016: a task that becomes COMPLETED always gets completed_at. Several
# paths (approve_task for plain tasks among them) set the status without it,
# so completion reports that filter on completed_at undercounted. One
# attribute listener covers every path, present and future.
from sqlalchemy import event as _sa_event  # noqa: E402


@_sa_event.listens_for(Task.status, "set")
def _stamp_task_completed_at(target, value, oldvalue, initiator):  # noqa: ANN001
    if value == TaskStatus.COMPLETED and getattr(target, "completed_at", None) is None:
        target.completed_at = datetime.utcnow()


# PERF-008 (round 10): every write of a credential's login keeps its keyed login hash in
# step, so balance / subscription lookups find the account by an index instead of
# decrypting every company credential (utils/login_hash.py).
@_sa_event.listens_for(User.avatar, "set")
def _sync_user_avatar_key(target, value, oldvalue, initiator):  # noqa: ANN001
    from utils.avatar_urls import avatar_key_of

    target.avatar_key = avatar_key_of(value)


@_sa_event.listens_for(ITPortalToolCredential.login_identifier_encrypted, "set")
def _sync_credential_login_hash(target, value, oldvalue, initiator):  # noqa: ANN001
    from utils.login_hash import hash_from_encrypted

    target.login_hash, target.login_hash_kid = hash_from_encrypted(value)
