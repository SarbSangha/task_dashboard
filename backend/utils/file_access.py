"""Round 9 (SEC-B1-04): who may open which stored file through /api/files/*.

Before this, any signed-in employee could open / download / thumbnail ANY key in
the shared R2 bucket (other people's task files, DMs, ChatGPT / Claude captures,
provider mirrors) just by knowing or being forwarded its path.

Rule (product decision 2026-11-29): a file can be opened by the people who can
see the record it belongs to on that record's normal screen; admins can open
everything; whoever uploaded a file can always open it.

    task-attachments/<ts>/tool-captures/...  Kling capture videos -> any signed-in user
                                              (generation records are shown to every user)
    task-attachments/...                      uploader (signed), or a record holding the key:
                                              task (creator / submitter / active participant /
                                              active stage assignee / super_admin, hod, faculty -
                                              the workflow rule) - plus RMW Data users for a
                                              normal task's own files (that screen lists every
                                              task's files); stage submission / comment on such
                                              a task; DM you sent or received; message in a group
                                              you are an active member of; Buffer self-upload
                                              (Buffer access); archived task you created / took
                                              part in
    kling-admin-uploads/...                   any signed-in user (Kling generation screens)
    chatgpt-capture/, claude-capture/         admins + the person who captured it
    chatgpt-media/                            admins (the only screens that show it)
    <provider>-mirror/, <provider>-admin-uploads/
                                              admins + Buffer users for rows linked to the Buffer client
    thumbnails/w<N>/<source>.webp             same as <source>
    anything else                             admins

A refusal is a 404 (the file's existence is not revealed). Allowed answers are
cached per (user, key) for FILE_ACCESS_CACHE_SECONDS (default 600), and a record
that grants access also grants every other file in that record (one lookup for a
folder download).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from typing import Iterable, Optional

from sqlalchemy import Text, cast, or_, text
from sqlalchemy.exc import OperationalError

_THUMB_RE = re.compile(r"^thumbnails/w\d+/(.+)\.webp$")
_TOOL_CAPTURE_RE = re.compile(r"^task-attachments/\d+/tool-captures/")
_MIRROR_RE = re.compile(r"^([a-z0-9]+(?:-adaptation)?)-(mirror|admin-uploads)/")
ADMIN_ROLES = {"admin", "super_admin"}
WORKFLOW_VIEW_ROLES = {"super_admin", "hod", "faculty"}  # tasks_router._workflow_visibility_allowed

_cache: dict = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- uploader signature
def _secret() -> bytes:
    secret = (os.getenv("SECRET_KEY") or "").strip() or "rmw-dev-secret-key-change-me"  # same fallback as auth.py
    return hashlib.sha256(("file-uploader:" + secret).encode("utf-8")).digest()


def upload_signature(user_id: int, key: str) -> str:
    """Proof that `user_id` uploaded `key` - put on the upload's attachment record
    and sent back as ?sig= so a just-uploaded file previews before it is attached
    to any task / message. Bound to the user, so it is useless to anyone else."""
    return hmac.new(_secret(), f"{int(user_id)}:{key}".encode("utf-8"), hashlib.sha256).hexdigest()[:40]


def signature_matches(user_id: int, key: str, sig: Optional[str]) -> bool:
    if not sig:
        return False
    # bytes, not str: compare_digest raises TypeError on non-ASCII text (a 500 from ?sig=).
    return hmac.compare_digest(upload_signature(user_id, key).encode(), str(sig).strip().encode("utf-8", "replace"))


# ---------------------------------------------------------------- cache
def _cache_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("FILE_ACCESS_CACHE_SECONDS") or 600))
    except ValueError:
        return 600.0


def _cached(user_id: int, key: str) -> bool:
    with _cache_lock:
        expiry = _cache.get((user_id, key))
    return bool(expiry and expiry > time.monotonic())


_denied: dict = {}


def _denied_recently(user_id: int, key: str) -> bool:
    with _cache_lock:
        expiry = _denied.get((user_id, key))
    return bool(expiry and expiry > time.monotonic())


def _remember_denied(user_id: int, key: str) -> None:
    """Refusals are cached briefly (60 s) so retries / loops don't re-run the scans."""
    with _cache_lock:
        if len(_denied) > 50_000:
            _denied.clear()
        _denied[(user_id, key)] = time.monotonic() + 60


def _remember(user_id: int, keys: Iterable[str]) -> None:
    ttl = _cache_seconds()
    if ttl <= 0:
        return
    expiry = time.monotonic() + ttl
    with _cache_lock:
        if len(_cache) > 50_000:  # bounded: drop expired, else the oldest half
            now = time.monotonic()
            stale = [k for k, v in _cache.items() if v <= now] or list(_cache)[:25_000]
            for k in stale:
                _cache.pop(k, None)
        for key in keys:
            if key:
                _cache[(user_id, key)] = expiry


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _denied.clear()


def _sane_key(key: str) -> bool:
    """No '.', '..' or empty segments: 'kling-admin-uploads/../chatgpt-capture/x'
    must not pass a prefix rule (fix-check batch 5)."""
    return bool(key) and "\\" not in key and all(part not in ("", ".", "..") for part in key.split("/"))


# ---------------------------------------------------------------- helpers
def source_key(key: str) -> str:
    match = _THUMB_RE.match(key or "")
    return match.group(1) if match else key


def is_admin(user) -> bool:
    if getattr(user, "is_admin", False):
        return True
    from utils.permissions import has_any_role

    return has_any_role(user, ADMIN_ROLES)


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _contains(column, key: str):
    """JSON column (as text) holding `key` - also in its \\u-escaped form, since
    json.dumps writes non-ASCII file names that way."""
    needles = {key, json.dumps(key)[1:-1]}
    text_col = cast(column, Text)
    return or_(*[text_col.like(f"%{_like_escape(n)}%", escape="\\") for n in needles])


# ---------------------------------------------------------------- record checks
def _task_visible(db, user, task) -> bool:
    from models_new import TaskParticipant, TaskStage, TaskStageAssignee
    from utils.permissions import has_any_role

    if task.creator_id == user.id or task.submitted_by == user.id:
        return True
    if has_any_role(user, WORKFLOW_VIEW_ROLES):
        return True
    if db.query(TaskParticipant.id).filter(
        TaskParticipant.task_id == task.id, TaskParticipant.user_id == user.id, TaskParticipant.is_active == True  # noqa: E712
    ).first():
        return True
    return bool(
        db.query(TaskStageAssignee.id)
        .join(TaskStage, TaskStage.id == TaskStageAssignee.stage_id)
        .filter(TaskStage.task_id == task.id, TaskStageAssignee.user_id == user.id, TaskStageAssignee.is_active == True)  # noqa: E712
        .first()
    )


def _list_keys(items) -> set:
    """Stored-file keys of an attachment LIST - exactly what verify_attachments
    checks at save time (path / storagePath / key and our own R2 url), never text
    found elsewhere in a record (links, names, other metadata)."""
    keys: set = set()
    for item in items if isinstance(items, list) else []:
        keys.update(_attachment_keys(item))
    return keys


def _task_attachment_lists(meta) -> list:
    meta = meta if isinstance(meta, dict) else {}
    lists = [meta.get("attachments"), meta.get("resultAttachments")]
    submissions = meta.get("workerSubmissions")
    if isinstance(submissions, dict):
        lists += [entry.get("attachments") for entry in submissions.values() if isinstance(entry, dict)]
    return lists


def _task_keys(meta) -> set:
    keys: set = set()
    for items in _task_attachment_lists(meta):
        keys |= _list_keys(items)
    return keys


def _grant(keys: set, key: str) -> Optional[set]:
    """The record grants `key` only if it is one of its real attachments; then
    its other task files come along (one lookup per folder download)."""
    if key not in keys:
        return None
    return {k for k in keys if k.startswith("task-attachments/")} | {key}


def _task_attachment_grant(db, user, key: str) -> Optional[set]:
    """Keys granted by the first record holding `key` that `user` may see, else None."""
    from models_new import (
        BufferSelfUpload, DirectMessage, GroupChatMember, GroupChatMessage, Task, TaskComment, TaskParticipant,
        TaskStage, TaskStageAssignee, TaskStageSubmission, TaskStatus,
    )
    from services.feature_access_service import FEATURE_BUFFER, FEATURE_RMW_DATA, has_feature_access
    from utils.permissions import has_any_role

    # Cheapest first: rows filtered by the user before the text match.
    for (items,) in (
        db.query(DirectMessage.attachments_json)
        .filter(or_(DirectMessage.sender_id == user.id, DirectMessage.recipient_id == user.id),
                DirectMessage.deleted_at.is_(None), _contains(DirectMessage.attachments_json, key))
        .limit(25)
    ):
        granted = _grant(_list_keys(items), key)
        if granted:
            return granted
    member_groups = db.query(GroupChatMember.group_id).filter(
        GroupChatMember.user_id == user.id, GroupChatMember.is_active == True  # noqa: E712
    )
    for (items,) in (
        db.query(GroupChatMessage.attachments_json)
        .filter(GroupChatMessage.group_id.in_(member_groups), GroupChatMessage.deleted_at.is_(None),
                _contains(GroupChatMessage.attachments_json, key))
        .limit(25)
    ):
        granted = _grant(_list_keys(items), key)
        if granted:
            return granted

    rmw = has_feature_access(user, FEATURE_RMW_DATA)
    sees_all_tasks = has_any_role(user, WORKFLOW_VIEW_ROLES)
    # An ordinary user can only see tasks they are linked to: match among those
    # (index-driven) instead of scanning every task's JSON.
    linked = (
        db.query(TaskParticipant.task_id).filter(TaskParticipant.user_id == user.id, TaskParticipant.is_active == True)  # noqa: E712
        .union(db.query(TaskStage.task_id).join(TaskStageAssignee, TaskStageAssignee.stage_id == TaskStage.id)
               .filter(TaskStageAssignee.user_id == user.id, TaskStageAssignee.is_active == True))  # noqa: E712
    )
    own_tasks = db.query(Task.id).filter(or_(Task.creator_id == user.id, Task.submitted_by == user.id, Task.id.in_(linked)))
    # Round 11 (PERF-R11-B1-04): a text search over JSON can't use an index; for the people who
    # may see every task it is bounded by a statement timeout instead of running to the end.
    _scan_timeout(db)
    task_query = db.query(Task).filter(_contains(Task.metadata_json, key))
    if not rmw and not sees_all_tasks:
        task_query = task_query.filter(Task.id.in_(own_tasks))
    for task in task_query.limit(25).all():
        if task.is_deleted:
            continue
        meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
        keys = _task_keys(meta)
        if key not in keys:
            continue
        on_rmw_screen = (
            rmw and task.status != TaskStatus.DRAFT
            and key in (_list_keys(meta.get("attachments")) | _list_keys(meta.get("resultAttachments")))
        )
        if on_rmw_screen or _task_visible(db, user, task):
            return _grant(keys, key)
    # Round 11 (PERF-R11-B1-04): these scanned EVERY stage submission and comment (no user filter)
    # on each uncached file open; a submission / comment only grants access through a task the
    # user can see, so for ordinary users only their tasks' rows are searched (index-driven).
    stage_query = (
        db.query(TaskStageSubmission.attachments_json, TaskStage.task_id)
        .join(TaskStage, TaskStage.id == TaskStageSubmission.stage_id)
        .filter(_contains(TaskStageSubmission.attachments_json, key))
    )
    comment_query = db.query(TaskComment.attachments_json, TaskComment.task_id).filter(
        _contains(TaskComment.attachments_json, key))
    if not sees_all_tasks:
        stage_query = stage_query.filter(TaskStage.task_id.in_(own_tasks))
        comment_query = comment_query.filter(TaskComment.task_id.in_(own_tasks))
    try:
        stage_rows = stage_query.limit(25).all()
        comment_rows = comment_query.limit(25).all()
    except OperationalError:  # the statement timeout above: treat as "no grant here"
        db.rollback()
        stage_rows, comment_rows = [], []
    for items, task_id in list(stage_rows) + list(comment_rows):
        keys = _list_keys(items)
        if key not in keys:
            continue
        task = db.get(Task, task_id)
        if task is not None and not task.is_deleted and _task_visible(db, user, task):
            return _grant(keys, key)

    if has_feature_access(user, FEATURE_BUFFER) and db.query(BufferSelfUpload.id).filter(BufferSelfUpload.file_path == key).first():
        return {key}
    return _archived_task_grant(user, key)


def _scan_timeout(db) -> None:
    """Round 11 (PERF-R11-B1-04): bound this transaction's JSON text searches (Postgres only)."""
    try:
        if db.get_bind().dialect.name == "postgresql":
            ms = max(200, int(os.getenv("FILE_ACCESS_SCAN_TIMEOUT_MS") or 3000))
            db.execute(text(f"SET LOCAL statement_timeout = {ms}"))
    except Exception:  # noqa: BLE001 - a missing timeout must not deny access
        pass


def _archived_task_grant(user, key: str) -> Optional[set]:
    try:
        from database_config import ArchiveSessionLocal
        from models_new import ArchivedTask
    except Exception:  # noqa: BLE001 - no archive DB configured
        return None
    try:
        with ArchiveSessionLocal() as archive_db:
            for (task_data,) in archive_db.query(ArchivedTask.task_data).filter(_contains(ArchivedTask.task_data, key)).limit(25):
                data = task_data if isinstance(task_data, dict) else {}
                keys = _task_keys(data)
                for nested in ("metadata", "metadataJson", "metadata_json"):
                    keys |= _task_keys(data.get(nested))
                if key not in keys:
                    continue
                participant_ids = {p.get("userId") for p in (data.get("participants") or []) if isinstance(p, dict)}
                if user.id == data.get("creatorId") or user.id in participant_ids:  # archive_router's rule
                    return _grant(keys, key)
    except Exception:  # noqa: BLE001 - an unreachable archive DB must not break live files
        return None
    return None


def _capture_grant(db, user, key: str) -> Optional[set]:
    from providers.chatgpt.models import ConversationCaptureAttachment

    row = db.query(ConversationCaptureAttachment.id).filter(
        ConversationCaptureAttachment.storage_path == key, ConversationCaptureAttachment.user_id == user.id
    ).first()
    return {key} if row else None


def _buffer_provider_grant(db, user, key: str) -> Optional[set]:
    """Provider mirrors / admin card media are shown (outside admin screens) only
    by the Buffer feed, for rows linked to the Buffer client."""
    from services.feature_access_service import FEATURE_BUFFER, has_feature_access

    if not has_feature_access(user, FEATURE_BUFFER):
        return None
    from models_new import GenerationClient
    from providers.elevenlabs.models import ElevenlabsGeneration
    from providers.envato.models import EnvatoDownload, EnvatoGeneration
    from providers.epidemicsound.models import EpidemicAdaptation, EpidemicDownload
    from providers.flow.models import FlowGeneration
    from providers.freepik.models import FreepikDownload, FreepikGeneration
    from providers.heygen.models import HeygenGeneration
    from providers.higgsfield.models import HiggsfieldGeneration
    from providers.splice.models import SpliceDownload
    from providers.suno.models import SunoGeneration
    from routers.buffer_router import BUFFER_CLIENT_NAME

    client = db.query(GenerationClient.id).filter(GenerationClient.name.ilike(BUFFER_CLIENT_NAME)).first()
    if not client:
        return None
    for model in (EnvatoGeneration, EnvatoDownload, FreepikGeneration, FreepikDownload, ElevenlabsGeneration, FlowGeneration,
                  HeygenGeneration, HiggsfieldGeneration, SunoGeneration, EpidemicDownload, EpidemicAdaptation, SpliceDownload):
        if not hasattr(model, "linked_client_id"):
            continue
        matches = []
        for column in ("mirrored_asset_key", "mirrored_thumbnail_key"):
            if hasattr(model, column):
                matches.append(getattr(model, column) == key)
        if hasattr(model, "admin_edit_json"):
            matches.append(_contains(model.admin_edit_json, key))
        if matches and db.query(model.id).filter(model.linked_client_id == client[0], or_(*matches)).first():
            return {key}
    return None


# ---------------------------------------------------------------- entry point
def can_open(db, user, key: str, sig: Optional[str] = None) -> bool:
    """True when `user` may open stored file `key` (an R2 key, or its thumbnail)."""
    if not key or user is None:
        return False
    key = key.lstrip("/")
    base = source_key(key)
    if not _sane_key(base):
        return False
    if signature_matches(user.id, base, sig):
        return True
    if _cached(user.id, base):
        return True
    if _denied_recently(user.id, base):
        return False
    # Re-read in this session: roles / feature grants are lazy relationships and the
    # caller's user object may belong to a session that is closed or busy.
    from models_new import User

    user = db.get(User, user.id)
    if user is None or not getattr(user, "is_active", True) or getattr(user, "is_deleted", False):
        return False
    if is_admin(user):
        return True
    if _TOOL_CAPTURE_RE.match(base) or base.startswith("kling-admin-uploads/"):
        return True
    granted: Optional[set] = None
    if base.startswith("task-attachments/"):
        granted = _task_attachment_grant(db, user, base)
    elif base.startswith(("chatgpt-capture/", "claude-capture/")):
        granted = _capture_grant(db, user, base)
    elif _MIRROR_RE.match(base):
        granted = _buffer_provider_grant(db, user, base)
    if granted:
        _remember(user.id, granted)
        return True
    _remember_denied(user.id, base)
    return False


# ---------------------------------------------------------------- write-time check
def _attachment_keys(item) -> list:
    """Every stored-file key an attachment item points at: path / storagePath /
    key and our own R2 url / fileUrl - all of them, so nothing can ride along in a
    second field (fix-check batch 5 recheck)."""
    if isinstance(item, str):
        if "://" in item:
            return _url_key(item)
        return [item.strip().lstrip("/")] if "/" in item.strip() else []
    if not isinstance(item, dict):
        return []
    keys = []
    for field in ("path", "storagePath", "key"):
        value = item.get(field)
        if isinstance(value, str) and "/" in value.strip():
            keys.append(value.strip().lstrip("/"))
    for field in ("url", "fileUrl"):
        keys += _url_key(item.get(field))
    return list(dict.fromkeys(keys))


def _url_key(url) -> list:
    if not isinstance(url, str) or "://" not in url:
        return []
    from routers.upload import _extract_r2_key  # lazy: upload imports this module

    key = _extract_r2_key(None, url)
    return [key] if key else []


def verify_attachments(db, user, items) -> None:
    """Round 9 (SEC-B1-04 fix-check): a record may only reference files its writer
    uploaded (valid uploaderSig) or can already open - otherwise anyone who learnt a
    path could paste it into their own DM / draft / task and open it through that
    record. Raises 403 naming the file."""
    from fastapi import HTTPException

    for item in items or []:
        sig = item.get("uploaderSig") if isinstance(item, dict) else None
        for key in _attachment_keys(item):
            base = source_key(key)
            if signature_matches(user.id, base, sig) or can_open(db, user, base):
                continue
            name = (item.get("originalName") or item.get("filename") or item.get("name")) if isinstance(item, dict) else None
            raise HTTPException(
                status_code=403,
                detail=f"You can only attach files you uploaded or can already open ({name or base.rsplit('/', 1)[-1]}). Upload it again.",
            )
