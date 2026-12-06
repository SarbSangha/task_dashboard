"""Every lifecycle in RMW Eye, declared once (see core.py for the fields).

How each declaration was derived (2026-11): the states from the model
enums/constants and from the distinct values the columns hold; the
transitions from the guards in the code that assigns them. Where the code
does not guard the source state, that is said in `notes` rather than
invented: transitions=ANY means "not specified yet", not "anything is right".

To change a lifecycle: change it here first, then the code. `python -m
state_machines` regenerates docs/state-machines.md and .json from this file.
"""

from __future__ import annotations

from .core import ANY, Machine, register

# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #
TASK = register(Machine(
    name="task",
    description="A task from draft to done (tasks.status, models_new.TaskStatus).",
    states=("draft", "pending", "forwarded", "assigned", "in_progress", "submitted", "under_review",
            "need_improvement", "approved", "rejected", "completed", "cancelled"),
    initial=("draft", "pending", "assigned"),
    terminal=("rejected", "cancelled"),
    transitions={
        "draft": {"pending", "assigned", "cancelled"},
        "pending": {"assigned", "in_progress", "forwarded", "submitted", "need_improvement", "approved",
                    "completed", "rejected", "cancelled"},
        "forwarded": {"assigned", "in_progress", "forwarded", "need_improvement", "approved", "completed",
                      "cancelled", "pending"},
        "assigned": {"in_progress", "forwarded", "submitted", "need_improvement", "approved", "completed",
                     "cancelled", "pending"},
        "in_progress": {"submitted", "assigned", "forwarded", "need_improvement", "approved", "completed",
                        "cancelled", "pending"},
        "submitted": {"in_progress", "assigned", "approved", "completed", "need_improvement", "rejected",
                      "cancelled", "pending"},
        "under_review": {"approved", "completed", "need_improvement", "rejected", "cancelled"},
        "need_improvement": {"in_progress", "assigned", "submitted", "forwarded", "approved", "completed",
                             "cancelled", "pending"},
        "approved": {"completed", "forwarded", "need_improvement", "cancelled", "rejected"},
        "completed": {"need_improvement", "approved", "forwarded"},
    },
    bindings=(("Task", "status"),),
    labels={"need_improvement": "Needs improvement", "in_progress": "In progress", "under_review": "Under review"},
    notes=("Guarded today: start (from pending/forwarded/assigned/need_improvement/in_progress), submit (from "
           "in_progress), revoke (not from completed/cancelled/rejected). NOT guarded on the source state: approve, "
           "request improvement, assign, forward (permission checks only), which is why those targets appear from "
           "most states, including out of 'completed'. A workflow task's status is recomputed from its stages "
           "(tasks_router._sync_workflow_task_status), so it can also step back to 'assigned'/'pending'. "
           "'under_review' is declared in the enum but nothing sets it."),
))

TASK_WORKFLOW = register(Machine(
    name="task_workflow",
    description="A multi-stage task's overall position (tasks.workflow_status). Null for tasks without stages.",
    states=("not_started", "active", "waiting_approval", "revision_requested", "completed", "blocked"),
    initial=("not_started", "active"),
    transitions=ANY,
    nullable=True,
    bindings=(("Task", "workflow_status"),),
    notes=("Derived, never set by hand: recomputed from the task's stages after every stage change, so any value "
           "may follow any other. 'blocked' is declared but nothing sets it."),
))

TASK_STAGE = register(Machine(
    name="task_stage",
    description="One stage of a workflow task (task_stages.status).",
    states=("not_started", "active", "submitted", "approved", "revision_requested", "completed", "blocked"),
    initial=("not_started", "active"),
    transitions={
        "not_started": {"active"},
        "active": {"submitted", "completed", "revision_requested"},
        "submitted": {"completed", "revision_requested"},
        "revision_requested": {"active", "submitted", "completed"},
        "completed": {"revision_requested"},
    },
    bindings=(("TaskStage", "status"),),
    notes=("The only fully guarded lifecycle in the app (see _submit/_approve/_request_improvement/"
           "_start_workflow_stage). completed -> revision_requested happens only for the final stage while its "
           "result is pending. 'approved' and 'blocked' are declared in the enum but nothing sets them."),
))

USER_ACTIVITY = register(Machine(
    name="user_activity",
    description="A person's presence (user_activities.status), reported by their browser.",
    states=("ACTIVE", "IDLE", "AWAY", "OFFLINE"),
    # One row per person per day, created by whatever the browser reports first:
    # a tab left open overnight sends AWAY/IDLE after midnight, a sign-out
    # OFFLINE (routers/activity_router.get_or_create_today_activity). Any state
    # is a valid start, as any is a valid next.
    initial=("ACTIVE", "IDLE", "AWAY", "OFFLINE"),
    transitions=ANY,
    bindings=(("UserActivity", "status"),),
    labels={"ACTIVE": "Active", "IDLE": "Idle", "AWAY": "Away", "OFFLINE": "Offline"},
))

# --------------------------------------------------------------------------- #
# Accounts & admin queue
# --------------------------------------------------------------------------- #
USER_APPROVAL = register(Machine(
    name="user_approval_request",
    description="A sign-up waiting for an administrator (user_approval_requests.status).",
    states=("pending", "approved", "rejected"),
    initial=("pending",),
    terminal=("approved", "rejected"),
    transitions={"pending": {"approved", "rejected"}},
    bindings=(("UserApprovalRequest", "status"),),
))

PASSWORD_CHANGE = register(Machine(
    name="pending_password_change",
    description="A password change waiting for approval (pending_password_changes.status).",
    states=("pending", "approved", "rejected", "expired"),
    initial=("pending",),
    terminal=("approved", "rejected", "expired"),
    transitions={"pending": {"approved", "rejected", "expired"}},
    bindings=(("PendingPasswordChange", "status"),),
))

NOTIFICATION_OUTBOX = register(Machine(
    name="notification_outbox",
    description="A notification waiting to be sent (notification_outbox.status).",
    states=("pending", "dispatched", "failed"),
    initial=("pending",),
    terminal=("dispatched",),
    transitions={"pending": {"dispatched", "failed"}, "failed": {"dispatched"}},
    bindings=(("NotificationOutbox", "status"),),
))

AI_LIBRARY_UPLOAD = register(Machine(
    name="ai_library_upload",
    description="A file being added to the AI Library (ai_library_uploads.status).",
    states=("pending", "complete", "failed"),
    initial=("pending",),
    transitions={"pending": {"complete", "failed"}, "failed": {"complete"}},
    bindings=(("AiLibraryUpload", "status"),),
    labels={"complete": "Uploaded", "pending": "Incomplete"},
))

# --------------------------------------------------------------------------- #
# AI tools
# --------------------------------------------------------------------------- #
IT_TOOL = register(Machine(
    name="it_tool",
    description="A tool in the tool vault (it_portal_tools.status).",
    states=("active", "deleted"),
    initial=("active",),
    transitions=ANY,
    open=True,
    bindings=(("ITPortalTool", "status"),),
    notes="Open: PUT /api/it-tools/tools/{id} stores whatever status text the admin form sends.",
))

TOOL_USAGE_EVENT = register(Machine(
    name="tool_usage_event",
    description="One captured generation on its way to a settled credit cost (it_portal_tool_usage_events.status).",
    states=("captured", "submitted", "queued", "processing", "reconciling", "failed", "settled"),
    initial=("captured", "submitted"),
    transitions=ANY,
    open=True,
    bindings=(("ITPortalToolUsageEvent", "status"),),
    notes=("Moves forward only, by rank: captured < submitted < queued < processing < failed < settled "
           "(it_tools_router.USAGE_STATUS_RANK / _choose_usage_status). 'reconciling' is written by the browser "
           "extension and has no rank. Vendor words are canonicalised first (completed -> settled, error -> failed)."),
))

RECOVERY_AUDIT = register(Machine(
    name="recovery_audit",
    description="One run of a history-recovery job (…_recovery_audits.status).",
    states=("started", "completed", "failed"),
    initial=("started",),
    terminal=("completed", "failed"),
    transitions={"started": {"completed", "failed"}},
    bindings=(("GenerationRecoveryAudit", "status"), ("FreepikRecoveryAudit", "status"),
              ("HeygenRecoveryAudit", "status"), ("HiggsfieldRecoveryAudit", "status"),
              ("EnvatoRecoveryAudit", "status"), ("ConversationRecoveryAudit", "status")),
))

SYNC_CURSOR = register(Machine(
    name="sync_cursor",
    description="A provider's history sync for one account (…_sync_cursors.status).",
    states=("idle", "running", "failed"),
    initial=("idle",),
    transitions=ANY,
    bindings=(("FreepikSyncCursor", "status"), ("HeygenSyncCursor", "status"),
              ("HiggsfieldSyncCursor", "status"), ("EnvatoSyncCursor", "status")),
    notes="Set from the extension's report; any value outside these three is stored as 'idle'.",
))

OWNERSHIP = register(Machine(
    name="ownership",
    description="Whether a captured output has been attributed to a person (ownership_status on every capture table).",
    states=("unknown", "resolved"),
    initial=("unknown", "resolved"),
    transitions={"unknown": {"resolved"}, "resolved": {"unknown"}},
    bindings=(("GenerationRecord", "ownership_status"), ("ConversationRecord", "ownership_status"),
              ("FreepikGeneration", "ownership_status"), ("FreepikDownload", "ownership_status"),
              ("FreepikSearchQuery", "ownership_status"), ("HeygenGeneration", "ownership_status"),
              ("HiggsfieldGeneration", "ownership_status"), ("EnvatoGeneration", "ownership_status"),
              ("EnvatoDownload", "ownership_status"), ("FlowGeneration", "ownership_status"),
              ("ElevenlabsGeneration", "ownership_status"), ("SunoGeneration", "ownership_status"),
              ("EpidemicDownload", "ownership_status"), ("EpidemicAdaptation", "ownership_status"),
              ("SpliceDownload", "ownership_status"), ("GrammarlyDocSession", "ownership_status")),
    labels={"unknown": "Unattributed", "resolved": "Attributed"},
    notes=("One machine, until now re-declared as OWNERSHIP_STATUS_* in 13 provider constants files. "
           "resolved -> unknown (un-assign) exists only for Kling (generation_records_router)."),
))

ASSET_MIRROR = register(Machine(
    name="asset_mirror",
    description="RMW Eye's own copy of a captured output file (asset_mirror_status on the capture tables).",
    states=("pending", "mirrored", "failed", "skipped"),
    initial=("pending",),
    transitions={
        "pending": {"mirrored", "failed", "skipped"},
        "failed": {"pending", "mirrored"},
        "skipped": {"pending", "mirrored"},
        "mirrored": {"pending"},
    },
    bindings=(("FreepikGeneration", "asset_mirror_status"), ("HeygenGeneration", "asset_mirror_status"),
              ("FlowGeneration", "asset_mirror_status"), ("ElevenlabsGeneration", "asset_mirror_status"),
              ("SunoGeneration", "asset_mirror_status"), ("EnvatoDownload", "asset_mirror_status"),
              ("EpidemicDownload", "asset_mirror_status"), ("EpidemicAdaptation", "asset_mirror_status"),
              ("SpliceDownload", "asset_mirror_status")),
    labels={"mirrored": "Saved", "pending": "Waiting", "skipped": "Skipped"},
    notes=("The mirror workers pick up 'pending' only. failed/skipped go back to 'pending' when a fresh source "
           "link is captured; mirrored -> pending only when the saved copy's key is missing (Freepik)."),
))

CAPTURE = register(Machine(
    name="capture",
    description="Where a captured generation/conversation is in the vendor's own pipeline, mapped to our words "
                "(capture_status).",
    states=("active", "processing", "completed", "failed"),
    initial=("active", "processing", "completed"),
    transitions=ANY,
    open=True,
    bindings=(("GenerationRecord", "capture_status"), ("ConversationRecord", "capture_status")),
))

CONVERSATION_MEDIA = register(Machine(
    name="conversation_media_asset",
    description="A file attached to a captured chat being saved (conversation_media_assets.status).",
    states=("pending", "stored", "failed"),
    initial=("pending", "failed"),
    transitions={"pending": {"stored", "failed"}, "failed": {"pending", "stored"}, "stored": {"pending"}},
    bindings=(("ConversationMediaAsset", "status"),),
))

GRAMMARLY_SESSION = register(Machine(
    name="grammarly_doc_session",
    description="One editing session in a Grammarly document (grammarly_doc_sessions.status).",
    states=("open", "ended", "stale"),
    initial=("open", "ended"),
    transitions={"open": {"ended", "stale"}, "stale": {"ended", "open"}},
    bindings=(("GrammarlyDocSession", "status"),),
    notes="'stale': never got a close event; a reconciler capped its duration. Late heartbeats still update an ended session's times.",
))

EPIDEMIC_ADAPTATION = register(Machine(
    name="epidemic_adaptation",
    description="An Epidemic Sound adaptation (epidemic_adaptations.status), the vendor's three states.",
    states=("draft", "pending", "completed"),
    initial=("draft", "pending", "completed"),
    transitions=ANY,
    nullable=True,
    bindings=(("EpidemicAdaptation", "status"),),
))

# --------------------------------------------------------------------------- #
# Vendor statuses: stored as the tool reports them. Declared so they are
# visible and their known values documented; never ours to constrain.
# --------------------------------------------------------------------------- #
VENDOR_GENERATION = register(Machine(
    name="vendor_generation_status",
    description="A generation's status in the vendor's own words (…_generations.status).",
    states=("draft", "queued", "submitted", "running", "processing", "streaming", "generating_music",
            "complete", "completed", "finalized", "failed"),
    transitions=ANY,
    open=True,
    nullable=True,
    bindings=(("FreepikGeneration", "status"), ("HeygenGeneration", "status"), ("HiggsfieldGeneration", "status"),
              ("FlowGeneration", "status"), ("ElevenlabsGeneration", "status"), ("SunoGeneration", "status"),
              ("FigmaPrompt", "status")),
    notes=("Open: each tool has its own vocabulary (Suno: queued/submitted/running/streaming/complete; HeyGen: "
           "draft/processing/completed; ElevenLabs: generating_music/completed/finalized). The Usage & Spend "
           "report reads these through utils/credit_report/facts.charge_status (Charged / Pending / Failed)."),
))

CONTENT_REQUEST = register(Machine(
    name="content_request",
    description="A row of a tracked Google Sheet (content_requests.status): whatever the sheet says.",
    states=("In Progress", "Delivered"),
    transitions=ANY,
    open=True,
    nullable=True,
    bindings=(("ContentRequest", "status"),),
))
