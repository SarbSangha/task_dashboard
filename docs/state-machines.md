# State machines

Generated from `backend/state_machines/catalog.py` by `python -m state_machines`. Do not edit by hand:
change the catalog and regenerate.

Every lifecycle in RMW Eye is declared there once. The server watches the bound columns
(`backend/state_machines/observe.py`) and logs any write a declaration does not allow; it blocks nothing
unless a machine is named in `STATE_MACHINE_ENFORCE`. Live view: `GET /api/state-machines`.

| Machine | States | Transitions | Columns |
|---|---|---|---|
| [task](#task) | 12 | specified | 1 |
| [task_workflow](#task_workflow) | 6 | any to any (not specified) | 1 |
| [task_stage](#task_stage) | 7 | specified | 1 |
| [user_activity](#user_activity) | 4 | any to any (not specified) | 1 |
| [user_approval_request](#user_approval_request) | 3 | specified | 1 |
| [pending_password_change](#pending_password_change) | 4 | specified | 1 |
| [notification_outbox](#notification_outbox) | 3 | specified | 1 |
| [ai_library_upload](#ai_library_upload) | 3 | specified | 1 |
| [it_tool](#it_tool) | 2 | open (vendor values) | 1 |
| [tool_usage_event](#tool_usage_event) | 7 | open (vendor values) | 1 |
| [recovery_audit](#recovery_audit) | 3 | specified | 6 |
| [sync_cursor](#sync_cursor) | 3 | any to any (not specified) | 4 |
| [ownership](#ownership) | 2 | specified | 16 |
| [asset_mirror](#asset_mirror) | 4 | specified | 9 |
| [capture](#capture) | 4 | open (vendor values) | 2 |
| [conversation_media_asset](#conversation_media_asset) | 3 | specified | 1 |
| [grammarly_doc_session](#grammarly_doc_session) | 3 | specified | 1 |
| [epidemic_adaptation](#epidemic_adaptation) | 3 | any to any (not specified) | 1 |
| [vendor_generation_status](#vendor_generation_status) | 11 | open (vendor values) | 7 |
| [content_request](#content_request) | 2 | open (vendor values) | 1 |

## task

A task from draft to done (tasks.status, models_new.TaskStatus).

- **Columns:** `Task.status`
- **States:** `draft` (initial), `pending` (initial), `forwarded`, `assigned` (initial), `in_progress`, `submitted`, `under_review`, `need_improvement`, `approved`, `rejected` (terminal), `completed`, `cancelled` (terminal)
- **Notes:** Guarded today: start (from pending/forwarded/assigned/need_improvement/in_progress), submit (from in_progress), revoke (not from completed/cancelled/rejected). NOT guarded on the source state: approve, request improvement, assign, forward (permission checks only), which is why those targets appear from most states, including out of 'completed'. A workflow task's status is recomputed from its stages (tasks_router._sync_workflow_task_status), so it can also step back to 'assigned'/'pending'. 'under_review' is declared in the enum but nothing sets it.

```mermaid
stateDiagram-v2
    state "draft" as s_draft
    state "pending" as s_pending
    state "forwarded" as s_forwarded
    state "assigned" as s_assigned
    state "In progress" as s_in_progress
    state "submitted" as s_submitted
    state "Under review" as s_under_review
    state "Needs improvement" as s_need_improvement
    state "approved" as s_approved
    state "rejected" as s_rejected
    state "completed" as s_completed
    state "cancelled" as s_cancelled
    [*] --> s_draft
    [*] --> s_pending
    [*] --> s_assigned
    s_draft --> s_pending
    s_draft --> s_assigned
    s_draft --> s_cancelled
    s_pending --> s_forwarded
    s_pending --> s_assigned
    s_pending --> s_in_progress
    s_pending --> s_submitted
    s_pending --> s_need_improvement
    s_pending --> s_approved
    s_pending --> s_rejected
    s_pending --> s_completed
    s_pending --> s_cancelled
    s_forwarded --> s_pending
    s_forwarded --> s_assigned
    s_forwarded --> s_in_progress
    s_forwarded --> s_need_improvement
    s_forwarded --> s_approved
    s_forwarded --> s_completed
    s_forwarded --> s_cancelled
    s_assigned --> s_pending
    s_assigned --> s_forwarded
    s_assigned --> s_in_progress
    s_assigned --> s_submitted
    s_assigned --> s_need_improvement
    s_assigned --> s_approved
    s_assigned --> s_completed
    s_assigned --> s_cancelled
    s_in_progress --> s_pending
    s_in_progress --> s_forwarded
    s_in_progress --> s_assigned
    s_in_progress --> s_submitted
    s_in_progress --> s_need_improvement
    s_in_progress --> s_approved
    s_in_progress --> s_completed
    s_in_progress --> s_cancelled
    s_submitted --> s_pending
    s_submitted --> s_assigned
    s_submitted --> s_in_progress
    s_submitted --> s_need_improvement
    s_submitted --> s_approved
    s_submitted --> s_rejected
    s_submitted --> s_completed
    s_submitted --> s_cancelled
    s_under_review --> s_need_improvement
    s_under_review --> s_approved
    s_under_review --> s_rejected
    s_under_review --> s_completed
    s_under_review --> s_cancelled
    s_need_improvement --> s_pending
    s_need_improvement --> s_forwarded
    s_need_improvement --> s_assigned
    s_need_improvement --> s_in_progress
    s_need_improvement --> s_submitted
    s_need_improvement --> s_approved
    s_need_improvement --> s_completed
    s_need_improvement --> s_cancelled
    s_approved --> s_forwarded
    s_approved --> s_need_improvement
    s_approved --> s_rejected
    s_approved --> s_completed
    s_approved --> s_cancelled
    s_completed --> s_forwarded
    s_completed --> s_need_improvement
    s_completed --> s_approved
    s_rejected --> [*]
    s_cancelled --> [*]
```

## task_workflow

A multi-stage task's overall position (tasks.workflow_status). Null for tasks without stages.

- **Columns:** `Task.workflow_status`
- **States:** `not_started` (initial), `active` (initial), `waiting_approval`, `revision_requested`, `completed`, `blocked`; null allowed
- **Notes:** Derived, never set by hand: recomputed from the task's stages after every stage change, so any value may follow any other. 'blocked' is declared but nothing sets it.

Transitions are not specified: any declared state may follow any other.

## task_stage

One stage of a workflow task (task_stages.status).

- **Columns:** `TaskStage.status`
- **States:** `not_started` (initial), `active` (initial), `submitted`, `approved`, `revision_requested`, `completed`, `blocked`
- **Notes:** The only fully guarded lifecycle in the app (see _submit/_approve/_request_improvement/_start_workflow_stage). completed -> revision_requested happens only for the final stage while its result is pending. 'approved' and 'blocked' are declared in the enum but nothing sets them.

```mermaid
stateDiagram-v2
    state "not_started" as s_not_started
    state "active" as s_active
    state "submitted" as s_submitted
    state "approved" as s_approved
    state "revision_requested" as s_revision_requested
    state "completed" as s_completed
    state "blocked" as s_blocked
    [*] --> s_not_started
    [*] --> s_active
    s_not_started --> s_active
    s_active --> s_submitted
    s_active --> s_revision_requested
    s_active --> s_completed
    s_submitted --> s_revision_requested
    s_submitted --> s_completed
    s_revision_requested --> s_active
    s_revision_requested --> s_submitted
    s_revision_requested --> s_completed
    s_completed --> s_revision_requested
```

## user_activity

A person's presence (user_activities.status), reported by their browser.

- **Columns:** `UserActivity.status`
- **States:** `ACTIVE` (initial), `IDLE`, `AWAY`, `OFFLINE`

Transitions are not specified: any declared state may follow any other.

## user_approval_request

A sign-up waiting for an administrator (user_approval_requests.status).

- **Columns:** `UserApprovalRequest.status`
- **States:** `pending` (initial), `approved` (terminal), `rejected` (terminal)

```mermaid
stateDiagram-v2
    state "pending" as s_pending
    state "approved" as s_approved
    state "rejected" as s_rejected
    [*] --> s_pending
    s_pending --> s_approved
    s_pending --> s_rejected
    s_approved --> [*]
    s_rejected --> [*]
```

## pending_password_change

A password change waiting for approval (pending_password_changes.status).

- **Columns:** `PendingPasswordChange.status`
- **States:** `pending` (initial), `approved` (terminal), `rejected` (terminal), `expired` (terminal)

```mermaid
stateDiagram-v2
    state "pending" as s_pending
    state "approved" as s_approved
    state "rejected" as s_rejected
    state "expired" as s_expired
    [*] --> s_pending
    s_pending --> s_approved
    s_pending --> s_rejected
    s_pending --> s_expired
    s_approved --> [*]
    s_rejected --> [*]
    s_expired --> [*]
```

## notification_outbox

A notification waiting to be sent (notification_outbox.status).

- **Columns:** `NotificationOutbox.status`
- **States:** `pending` (initial), `dispatched` (terminal), `failed`

```mermaid
stateDiagram-v2
    state "pending" as s_pending
    state "dispatched" as s_dispatched
    state "failed" as s_failed
    [*] --> s_pending
    s_pending --> s_dispatched
    s_pending --> s_failed
    s_failed --> s_dispatched
    s_dispatched --> [*]
```

## ai_library_upload

A file being added to the AI Library (ai_library_uploads.status).

- **Columns:** `AiLibraryUpload.status`
- **States:** `pending` (initial), `complete`, `failed`

```mermaid
stateDiagram-v2
    state "Incomplete" as s_pending
    state "Uploaded" as s_complete
    state "failed" as s_failed
    [*] --> s_pending
    s_pending --> s_complete
    s_pending --> s_failed
    s_failed --> s_complete
```

## it_tool

A tool in the tool vault (it_portal_tools.status).

- **Columns:** `ITPortalTool.status`
- **States:** `active` (initial), `deleted`
- **Notes:** Open: PUT /api/it-tools/tools/{id} stores whatever status text the admin form sends.

Transitions are not specified: any declared state may follow any other, and values outside the list are expected.

## tool_usage_event

One captured generation on its way to a settled credit cost (it_portal_tool_usage_events.status).

- **Columns:** `ITPortalToolUsageEvent.status`
- **States:** `captured` (initial), `submitted` (initial), `queued`, `processing`, `reconciling`, `failed`, `settled`
- **Notes:** Moves forward only, by rank: captured < submitted < queued < processing < failed < settled (it_tools_router.USAGE_STATUS_RANK / _choose_usage_status). 'reconciling' is written by the browser extension and has no rank. Vendor words are canonicalised first (completed -> settled, error -> failed).

Transitions are not specified: any declared state may follow any other, and values outside the list are expected.

## recovery_audit

One run of a history-recovery job (…_recovery_audits.status).

- **Columns:** `GenerationRecoveryAudit.status`, `FreepikRecoveryAudit.status`, `HeygenRecoveryAudit.status`, `HiggsfieldRecoveryAudit.status`, `EnvatoRecoveryAudit.status`, `ConversationRecoveryAudit.status`
- **States:** `started` (initial), `completed` (terminal), `failed` (terminal)

```mermaid
stateDiagram-v2
    state "started" as s_started
    state "completed" as s_completed
    state "failed" as s_failed
    [*] --> s_started
    s_started --> s_completed
    s_started --> s_failed
    s_completed --> [*]
    s_failed --> [*]
```

## sync_cursor

A provider's history sync for one account (…_sync_cursors.status).

- **Columns:** `FreepikSyncCursor.status`, `HeygenSyncCursor.status`, `HiggsfieldSyncCursor.status`, `EnvatoSyncCursor.status`
- **States:** `idle` (initial), `running`, `failed`
- **Notes:** Set from the extension's report; any value outside these three is stored as 'idle'.

Transitions are not specified: any declared state may follow any other.

## ownership

Whether a captured output has been attributed to a person (ownership_status on every capture table).

- **Columns:** `GenerationRecord.ownership_status`, `ConversationRecord.ownership_status`, `FreepikGeneration.ownership_status`, `FreepikDownload.ownership_status`, `FreepikSearchQuery.ownership_status`, `HeygenGeneration.ownership_status`, `HiggsfieldGeneration.ownership_status`, `EnvatoGeneration.ownership_status`, `EnvatoDownload.ownership_status`, `FlowGeneration.ownership_status`, `ElevenlabsGeneration.ownership_status`, `SunoGeneration.ownership_status`, `EpidemicDownload.ownership_status`, `EpidemicAdaptation.ownership_status`, `SpliceDownload.ownership_status`, `GrammarlyDocSession.ownership_status`
- **States:** `unknown` (initial), `resolved` (initial)
- **Notes:** One machine, until now re-declared as OWNERSHIP_STATUS_* in 13 provider constants files. resolved -> unknown (un-assign) exists only for Kling (generation_records_router).

```mermaid
stateDiagram-v2
    state "Unattributed" as s_unknown
    state "Attributed" as s_resolved
    [*] --> s_unknown
    [*] --> s_resolved
    s_unknown --> s_resolved
    s_resolved --> s_unknown
```

## asset_mirror

RMW Eye's own copy of a captured output file (asset_mirror_status on the capture tables).

- **Columns:** `FreepikGeneration.asset_mirror_status`, `HeygenGeneration.asset_mirror_status`, `FlowGeneration.asset_mirror_status`, `ElevenlabsGeneration.asset_mirror_status`, `SunoGeneration.asset_mirror_status`, `EnvatoDownload.asset_mirror_status`, `EpidemicDownload.asset_mirror_status`, `EpidemicAdaptation.asset_mirror_status`, `SpliceDownload.asset_mirror_status`
- **States:** `pending` (initial), `mirrored`, `failed`, `skipped`
- **Notes:** The mirror workers pick up 'pending' only. failed/skipped go back to 'pending' when a fresh source link is captured; mirrored -> pending only when the saved copy's key is missing (Freepik).

```mermaid
stateDiagram-v2
    state "Waiting" as s_pending
    state "Saved" as s_mirrored
    state "failed" as s_failed
    state "Skipped" as s_skipped
    [*] --> s_pending
    s_pending --> s_mirrored
    s_pending --> s_failed
    s_pending --> s_skipped
    s_mirrored --> s_pending
    s_failed --> s_pending
    s_failed --> s_mirrored
    s_skipped --> s_pending
    s_skipped --> s_mirrored
```

## capture

Where a captured generation/conversation is in the vendor's own pipeline, mapped to our words (capture_status).

- **Columns:** `GenerationRecord.capture_status`, `ConversationRecord.capture_status`
- **States:** `active` (initial), `processing` (initial), `completed` (initial), `failed`

Transitions are not specified: any declared state may follow any other, and values outside the list are expected.

## conversation_media_asset

A file attached to a captured chat being saved (conversation_media_assets.status).

- **Columns:** `ConversationMediaAsset.status`
- **States:** `pending` (initial), `stored`, `failed` (initial)

```mermaid
stateDiagram-v2
    state "pending" as s_pending
    state "stored" as s_stored
    state "failed" as s_failed
    [*] --> s_pending
    [*] --> s_failed
    s_pending --> s_stored
    s_pending --> s_failed
    s_stored --> s_pending
    s_failed --> s_pending
    s_failed --> s_stored
```

## grammarly_doc_session

One editing session in a Grammarly document (grammarly_doc_sessions.status).

- **Columns:** `GrammarlyDocSession.status`
- **States:** `open` (initial), `ended` (initial), `stale`
- **Notes:** 'stale': never got a close event; a reconciler capped its duration. Late heartbeats still update an ended session's times.

```mermaid
stateDiagram-v2
    state "open" as s_open
    state "ended" as s_ended
    state "stale" as s_stale
    [*] --> s_open
    [*] --> s_ended
    s_open --> s_ended
    s_open --> s_stale
    s_stale --> s_open
    s_stale --> s_ended
```

## epidemic_adaptation

An Epidemic Sound adaptation (epidemic_adaptations.status), the vendor's three states.

- **Columns:** `EpidemicAdaptation.status`
- **States:** `draft` (initial), `pending` (initial), `completed` (initial); null allowed

Transitions are not specified: any declared state may follow any other.

## vendor_generation_status

A generation's status in the vendor's own words (…_generations.status).

- **Columns:** `FreepikGeneration.status`, `HeygenGeneration.status`, `HiggsfieldGeneration.status`, `FlowGeneration.status`, `ElevenlabsGeneration.status`, `SunoGeneration.status`, `FigmaPrompt.status`
- **States:** `draft`, `queued`, `submitted`, `running`, `processing`, `streaming`, `generating_music`, `complete`, `completed`, `finalized`, `failed`; null allowed
- **Notes:** Open: each tool has its own vocabulary (Suno: queued/submitted/running/streaming/complete; HeyGen: draft/processing/completed; ElevenLabs: generating_music/completed/finalized). The Usage & Spend report reads these through utils/credit_report/facts.charge_status (Charged / Pending / Failed).

Transitions are not specified: any declared state may follow any other, and values outside the list are expected.

## content_request

A row of a tracked Google Sheet (content_requests.status): whatever the sheet says.

- **Columns:** `ContentRequest.status`
- **States:** `In Progress`, `Delivered`; null allowed

Transitions are not specified: any declared state may follow any other, and values outside the list are expected.
