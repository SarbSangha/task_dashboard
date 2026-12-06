from collections import defaultdict
import base64
import concurrent.futures
import json

from fastapi import HTTPException, Depends, Query, Cookie, Header, Request, WebSocket, WebSocketDisconnect
from utils.file_access import verify_attachments  # round 9 (SEC-B1-04)
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import defer, Session, aliased, joinedload, selectinload, load_only
from sqlalchemy import or_, and_, func, case, inspect, cast, Text as SQLText
from sqlalchemy import event as sa_event
from sqlalchemy.exc import SQLAlchemyError
from typing import Optional, List, Set, Dict
from pydantic import BaseModel, Field, field_validator
from utils.url_safety import SafeLinksModel
from datetime import datetime, timedelta, timezone
import asyncio
import time
import hashlib
import logging
import os
import re
from time import perf_counter
from urllib.parse import urlencode, urlparse

from database_config import get_operational_db, OperationalSessionLocal
from state_machines.catalog import TASK as TASK_STATUS_MACHINE, TASK_STAGE as TASK_STAGE_STATUS_MACHINE
from models_new import (
    Task,
    TaskStage,
    TaskStageAssignee,
    TaskStageSubmission,
    TaskParticipant,
    TaskStatusHistory,
    TaskComment,
    TaskForward,
    TaskNotification,
    TaskView,
    TaskEditLog,
    WebPushSubscription,
    User,
    TaskStatus,
    TaskWorkflowStatus,
    TaskStageStatus,
    Priority,
    ParticipantRole,
)
from auth import verify_session_token, get_request_session_token, resolve_session_user
from task_helpers import TaskHelpers
from utils.cache import cache_response, invalidate_pattern, invalidate_patterns
from utils.url_safety import has_script_scheme, strip_script_url
from utils.datetime_utils import normalize_deadline_to_utc_naive, normalize_to_utc_naive, serialize_utc_datetime
from utils.edge_cache import queue_edge_cache_purge
from utils.generation_gate import resolve_generation_gate_tool
from utils.notification_bus import notification_bus
from utils.task_gate import get_active_tasks_for_user
from services.role_service import user_role_names
from routers.it_tools_router import _resolve_usage_event_actor
from utils.session_user import get_optional_session_user
import functools
import anyio


def _await_from_thread(async_fn, *args, **kwargs):
    """Run an async helper (the Redis cache invalidations) from a plain `def`
    route. Those routes run in FastAPI's worker threads, so their blocking
    SQLAlchemy work no longer freezes the event loop (BUG-003): 20 handlers
    were `async def` doing synchronous DB calls on the loop, and while one
    waited for a pooled connection no other request in the worker could run -
    the likely cause of the pool-exhaustion incidents."""
    call = functools.partial(async_fn, *args, **kwargs)
    try:
        return anyio.from_thread.run(call)
    except RuntimeError:
        # Not inside an AnyIO worker thread: the handler was called directly
        # (a script or test), not through FastAPI. Run the coroutine here, or
        # schedule it if this thread already runs an event loop (best-effort
        # cache invalidation must never block or fail the write).
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(call())
        return loop.create_task(call())

try:
    from pywebpush import webpush, WebPushException
except ImportError:  # pragma: no cover - optional until dependency is installed in runtime
    webpush = None

    class WebPushException(Exception):
        response = None

TASK_ALL_CACHE_PATTERN = "cache:tasks_all:*"
TASK_ASSETS_CACHE_PATTERN = "cache:tasks_assets:*"
TASK_ASSETS_DIRECTORY_GROUPS_CACHE_PATTERN = "cache:tasks_assets_directory_groups:*"
TASK_ASSETS_DIRECTORY_FILES_CACHE_PATTERN = "cache:tasks_assets_directory_files:*"
TASK_UNREAD_CACHE_PATTERN = "cache:tasks_unread:*"
TASK_INBOX_CACHE_PATTERN = "cache:tasks_inbox:*"
TASK_OUTBOX_CACHE_PATTERN = "cache:tasks_outbox:*"
TASK_NOTIFICATIONS_CACHE_PATTERN = "cache:tasks_notifications:*"
TASK_OUTBOX_UNREAD_CACHE_PATTERN = "cache:tasks_outbox_unread:*"
EDGE_TASK_CACHE_PATTERNS = (
    "tasks_all:",
    "tasks_assets:",
    "tasks_assets_directory_groups:",
    "tasks_assets_directory_files:",
    "tasks_unread:",
    "tasks_inbox:",
    "tasks_outbox:",
    "tasks_notifications:",
    "tasks_outbox_unread:",
)


async def invalidate_task_lane_b_cache(*, include_assets: bool = True):
    # Round 11 (REL-R11-A-02): one pipelined round trip instead of up to 9 serial INCRs.
    patterns = [TASK_ALL_CACHE_PATTERN, TASK_UNREAD_CACHE_PATTERN, TASK_INBOX_CACHE_PATTERN,
                TASK_OUTBOX_CACHE_PATTERN, TASK_NOTIFICATIONS_CACHE_PATTERN, TASK_OUTBOX_UNREAD_CACHE_PATTERN]
    edge_patterns = list(EDGE_TASK_CACHE_PATTERNS)
    if include_assets:
        patterns += [TASK_ASSETS_CACHE_PATTERN, TASK_ASSETS_DIRECTORY_GROUPS_CACHE_PATTERN,
                     TASK_ASSETS_DIRECTORY_FILES_CACHE_PATTERN]
    else:
        edge_patterns = [
            pattern
            for pattern in edge_patterns
            if pattern not in {"tasks_assets:", "tasks_assets_directory_groups:", "tasks_assets_directory_files:"}
        ]
    await invalidate_patterns(*patterns)
    queue_edge_cache_purge(edge_patterns)


def _inbox_profile_logging_enabled() -> bool:
    return (os.getenv("INBOX_PROFILE_LOGGING") or "").strip().lower() in {"1", "true", "yes", "on"}


def _ws_int_env(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


class NotificationHub:
    def __init__(self):
        self.connections: dict[int, dict] = {}  # user_id -> {websocket: None}, insertion-ordered

    async def connect(self, user_id: int, websocket: WebSocket, subprotocol: Optional[str] = None) -> bool:
        """Round 9 (SEC-B2-08): bounded. Per user at most NOTIFICATION_WS_MAX_PER_USER
        sockets (default 20 - plenty of tabs); a new one closes that user's OLDEST,
        so a real new tab always works while one user can't open thousands. Per
        worker at most NOTIFICATION_WS_MAX_TOTAL (default 5000) -> refused (1013).
        Returns False when refused."""
        if self.connection_count() >= _ws_int_env("NOTIFICATION_WS_MAX_TOTAL", 5000, 100):
            await websocket.accept(subprotocol=subprotocol)
            await websocket.close(code=1013)
            return False
        await websocket.accept(subprotocol=subprotocol)
        sockets = self.connections.setdefault(user_id, {})
        sockets[websocket] = None  # dict keeps insertion order: oldest first
        limit = _ws_int_env("NOTIFICATION_WS_MAX_PER_USER", 20, 1)
        while len(sockets) > limit:
            oldest = next(iter(sockets))
            sockets.pop(oldest, None)
            try:
                await oldest.close(code=4409)  # replaced by a newer tab
            except Exception:  # noqa: BLE001 - already gone
                pass
        return True

    def disconnect(self, user_id: int, websocket: WebSocket):
        if user_id in self.connections:
            self.connections[user_id].pop(websocket, None)
            if not self.connections[user_id]:
                self.connections.pop(user_id, None)

    async def push_to_sockets(self, user_id: int, payload: dict, timeout_seconds: float = 3) -> int:
        """Send to every open socket of this user in this worker, in parallel.

        One stalled socket (a laptop that went to sleep mid-connection) used to
        hold up the user's other tabs and everything queued behind it.
        """
        sockets = list(self.connections.get(user_id, {}))
        if not sockets:
            return 0
        # Round 11 (BUG-R11-B2-03): serialised once, up front - a payload json can't encode is the
        # caller's bug and must not detach every tab of the user.
        try:
            text = json.dumps(payload, default=str)
        except (TypeError, ValueError):
            logger.exception("notification payload for user %s could not be serialised", user_id)
            return 0

        async def _send(socket: WebSocket) -> bool:
            try:
                await asyncio.wait_for(socket.send_text(text), timeout=timeout_seconds)
                return True
            except Exception:
                self.disconnect(user_id, socket)
                # Round 11 (BUG-R11-B2-03): also CLOSE it. Detached but open, the socket kept
                # answering ping/pong, so the tab never reconnected and silently got no events.
                self._close_later(socket)
                return False

        results = await asyncio.gather(*[_send(socket) for socket in sockets])
        return sum(1 for ok in results if ok)

    def connection_count(self) -> int:
        return sum(len(sockets) for sockets in self.connections.values())

    _closing: set = set()

    def _close_later(self, socket: WebSocket) -> None:
        async def _close():
            try:
                await asyncio.wait_for(socket.close(code=1011), timeout=3)
            except Exception:  # noqa: BLE001 - already gone; the receive loop ends either way
                pass

        task = asyncio.get_running_loop().create_task(_close())
        self._closing.add(task)                      # keep a reference until it finishes
        task.add_done_callback(self._closing.discard)


notification_hub = NotificationHub()


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# Realtime-only events: they keep open dashboards in sync but must never become
# a phone/OS notification. Web push with userVisibleOnly=true has to show
# something for every push, so sending these produced stray "New update"
# popups (and Chrome's "site updated in the background" notice) and made the
# real message pushes queue behind them.
SILENT_REALTIME_EVENT_TYPES = frozenset({
    "chat_typing",
    "message_read_receipt",
    "message_delivery_receipt",
    "message_updated",
    "message_deleted",
    "message_pinned",
    "message_reaction",
})


def should_send_web_push(payload: dict) -> bool:
    event_type = str(payload.get("eventType") or "").strip().lower()
    if event_type in SILENT_REALTIME_EVENT_TYPES:
        return False
    return not (payload.get("metadata") or {}).get("muted")


class NotificationDispatcher:
    def __init__(self, max_queue_size: int = 1000, worker_count: int = 2):
        # (user_id, payload, send_web_push). Only the worker that accepted the
        # event sends web push; copies received from peer workers over the
        # notification bus are socket-only, so each device buzzes once.
        self.queue: asyncio.Queue[tuple[int, dict, bool]] = asyncio.Queue(maxsize=max_queue_size)
        self.worker_count = max(1, worker_count)
        self._workers: list[asyncio.Task] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.dropped = 0
        self.failures = 0
        self.push_timeout_seconds = max(1, _int_env("NOTIFICATION_PUSH_TIMEOUT_SECONDS", 5))
        self._web_push_tasks: set[asyncio.Task] = set()
        self._web_push_slots = asyncio.Semaphore(max(1, _int_env("WEB_PUSH_CONCURRENCY", 8)))
        self.web_push_failures = 0

    def start(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._loop = loop
        self._workers = [worker for worker in self._workers if not worker.done()]
        missing_workers = self.worker_count - len(self._workers)
        if missing_workers <= 0:
            return
        starting_index = len(self._workers)
        for idx in range(starting_index, starting_index + missing_workers):
            self._workers.append(
                loop.create_task(self._worker(), name=f"notification-dispatcher-{idx}")
            )

    async def stop(self) -> None:
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []

    def _put_nowait(
        self,
        user_id: int,
        payload: dict,
        result_future: "concurrent.futures.Future[bool] | None" = None,
        send_web_push: bool = True,
    ) -> None:
        try:
            self.queue.put_nowait((user_id, payload, send_web_push))
            ok = True
        except asyncio.QueueFull:
            self.dropped += 1
            ok = False
        if result_future is not None and not result_future.done():
            result_future.set_result(ok)

    def enqueue(self, user_id: int, payload: dict) -> bool:
        # Other uvicorn workers may hold this user's socket - hand them a copy.
        try:
            notification_bus.publish(user_id, payload)
        except Exception:
            logger.exception("Notification bus publish failed for user_id=%s", user_id)
        return self._enqueue_local(user_id, payload, send_web_push=True)

    def enqueue_many(self, items) -> None:
        """Round 9 (PERF-B2-03): the after_commit fan-out (one event per participant)
        used to enqueue one by one, each waiting up to 5 s for the event loop - before
        the session even released its connection. Bus copies go out as before; the
        local puts are handed to the loop in ONE call, not waited on (drops are still
        counted in self.dropped)."""
        items = [(int(user_id), payload) for user_id, payload in items]
        if not items:
            return
        # Round 10 (REL-B2-09): batched - the recipients of one event share datagrams.
        try:
            notification_bus.publish_many(items)
        except Exception:
            logger.exception("Notification bus publish failed for %s recipients", len(items))
        self.start()
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        if on_loop:
            for user_id, payload in items:
                self._put_nowait(user_id, payload, send_web_push=True)
            return
        if self._loop is None:
            self.dropped += len(items)
            return

        def _put_all() -> None:
            for user_id, payload in items:
                self._put_nowait(user_id, payload, send_web_push=True)

        try:
            self._loop.call_soon_threadsafe(_put_all)
        except RuntimeError:
            self.dropped += len(items)

    async def deliver_from_peer(self, user_id: int, payload: dict) -> None:
        """Notification bus callback: a peer worker accepted this event."""
        self.start()
        self._put_nowait(user_id, payload, send_web_push=False)

    def _enqueue_local(self, user_id: int, payload: dict, *, send_web_push: bool) -> bool:
        self.start()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Called from a FastAPI worker thread (a sync def endpoint) or
            # asyncio.to_thread, not the event loop thread. put_nowait() can
            # wake a waiting _worker() via a Future tied to this loop, and
            # completing that Future off-thread is not safe (see
            # asyncio.BaseEventLoop.call_soon / _check_thread) - hand the
            # actual put back to the loop via call_soon_threadsafe instead.
            # A concurrent.futures.Future round-trip keeps this call's return
            # value exact (dispatch_notification_outbox_batch relies on it
            # for retry accounting), not an optimistic guess.
            if self._loop is None:
                self.dropped += 1
                return False
            result_future: concurrent.futures.Future = concurrent.futures.Future()
            try:
                self._loop.call_soon_threadsafe(self._put_nowait, user_id, payload, result_future, send_web_push)
            except RuntimeError:
                # Loop is closed (e.g. a request thread still finishing work
                # during process shutdown) - degrade the same way every other
                # failure path here does, not an unhandled exception.
                self.dropped += 1
                return False
            try:
                return result_future.result(timeout=5)
            except concurrent.futures.TimeoutError:
                return False

        try:
            self.queue.put_nowait((user_id, payload, send_web_push))
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            return False

    async def _worker(self) -> None:
        while True:
            user_id, payload, send_web_push = await self.queue.get()
            try:
                await asyncio.wait_for(
                    notification_hub.push_to_sockets(user_id, payload),
                    timeout=self.push_timeout_seconds,
                )
            except Exception:
                self.failures += 1
                logger.exception("Notification dispatch failed for user_id=%s", user_id)
            finally:
                self.queue.task_done()
            if send_web_push and should_send_web_push(payload):
                self._schedule_web_push(user_id, payload)

    def _schedule_web_push(self, user_id: int, payload: dict) -> None:
        # Round 11 (BUG-R11-B2-01): no task at all when push is off, or for a user with no active
        # subscription - a 300-member group used to start 300 push tasks (each with its own DB
        # lookup) per message, and the second message overflowed WEB_PUSH_MAX_PENDING.
        if not web_push_enabled() or not _push_subscribers.may_have(user_id):
            return
        # REL-008: bounded backlog. Each event used to start a task with no
        # limit, so a slow push service let them pile up in memory. Past the
        # cap new pushes are dropped (and counted); the in-app socket event and
        # the stored notification still arrive.
        if len(self._web_push_tasks) >= _web_push_max_pending():
            self.web_push_dropped = getattr(self, "web_push_dropped", 0) + 1
            return

        # Off the queue: a slow push service must not delay the next socket event.
        async def _run() -> None:
            async with self._web_push_slots:
                try:
                    await deliver_web_push_notifications(user_id, payload)
                except Exception:
                    self.web_push_failures += 1
                    logger.exception("Web push failed for user_id=%s", user_id)

        task = asyncio.create_task(_run())
        self._web_push_tasks.add(task)
        task.add_done_callback(self._web_push_tasks.discard)

    def status(self) -> dict:
        running_workers = [worker for worker in self._workers if not worker.done()]
        return {
            "webPushPending": len(self._web_push_tasks),
            "webPushDropped": getattr(self, "web_push_dropped", 0),
            "queued": self.queue.qsize(),
            "maxQueueSize": self.queue.maxsize,
            "workerCount": self.worker_count,
            "dropped": self.dropped,
            "failures": self.failures,
            "running": len(running_workers),
            "stopped": max(0, self.worker_count - len(running_workers)),
            "pushTimeoutSeconds": self.push_timeout_seconds,
            "webPushInFlight": len(self._web_push_tasks),
            "webPushFailures": self.web_push_failures,
            "openSockets": notification_hub.connection_count(),
            "bus": notification_bus.status(),
        }


notification_dispatcher = NotificationDispatcher(
    max_queue_size=max(100, _int_env("NOTIFICATION_QUEUE_MAX_SIZE", 1000)),
    worker_count=max(1, _int_env("NOTIFICATION_QUEUE_WORKERS", 2)),
)
logger = logging.getLogger(__name__)


def _extract_websocket_session_token(websocket: WebSocket) -> tuple[Optional[str], Optional[str]]:
    protocol_header = websocket.headers.get("sec-websocket-protocol") or ""
    offered_protocols = [
        value.strip()
        for value in protocol_header.split(",")
        if value.strip()
    ]
    for protocol in offered_protocols:
        if protocol.startswith("rmw-token."):
            return protocol.removeprefix("rmw-token.").strip() or None, "rmw-session"

    # No cookie or query-string fallback (SEC-013). The session cookie is
    # SameSite=None, so a browser attaches it even when ANOTHER website opens
    # this socket - that site could then read the user's live DMs and task
    # events. A page can only send the rmw-token subprotocol if it already
    # holds the token (the dashboard and the extension both do). Query-string
    # tokens also ended up in access logs.
    return None, None

WEB_PUSH_PUBLIC_KEY_ENV = "WEB_PUSH_PUBLIC_KEY"
WEB_PUSH_PRIVATE_KEY_ENV = "WEB_PUSH_PRIVATE_KEY"
WEB_PUSH_SUBJECT_ENV = "WEB_PUSH_SUBJECT"
WEB_PUSH_DEFAULT_CLICK_URL = "/dashboard"


def _trim_env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _web_push_public_key() -> str:
    return _trim_env(WEB_PUSH_PUBLIC_KEY_ENV)


def _web_push_private_key() -> str:
    return _trim_env(WEB_PUSH_PRIVATE_KEY_ENV)


def _web_push_subject() -> str:
    return _trim_env(WEB_PUSH_SUBJECT_ENV, "mailto:no-reply@example.com")


def web_push_enabled() -> bool:
    return bool(webpush and _web_push_public_key() and _web_push_private_key())


def _web_push_status_payload() -> dict:
    has_dependency = bool(webpush)
    has_public_key = bool(_web_push_public_key())
    has_private_key = bool(_web_push_private_key())
    enabled = bool(has_dependency and has_public_key and has_private_key)

    if enabled:
        detail = "Web push is configured on the server."
    else:
        reasons: list[str] = []
        if not has_dependency:
            reasons.append("the pywebpush runtime dependency is unavailable")
        if not has_public_key:
            reasons.append(f"{WEB_PUSH_PUBLIC_KEY_ENV} is missing")
        if not has_private_key:
            reasons.append(f"{WEB_PUSH_PRIVATE_KEY_ENV} is missing")
        if reasons:
            detail = "Web push is not ready on the server because " + ", ".join(reasons) + "."
        else:
            detail = "Web push is not ready on the server."

    return {
        "success": True,
        "enabled": enabled,
        "publicKey": _web_push_public_key() if enabled else "",
        "detail": detail,
        "checks": {
            "dependencyAvailable": has_dependency,
            "publicKeyPresent": has_public_key,
            "privateKeyPresent": has_private_key,
        },
    }


def _build_dashboard_url(panel: str = "", query: Optional[dict] = None) -> str:
    base_path = WEB_PUSH_DEFAULT_CLICK_URL
    panel_segment = f"/{panel.strip('/')}" if panel else ""
    query_string = urlencode({key: value for key, value in (query or {}).items() if value not in (None, "")})
    suffix = f"?{query_string}" if query_string else ""
    return f"{base_path}{panel_segment}{suffix}"


def _build_notification_click_url(payload: dict) -> str:
    metadata = payload.get("metadata") or {}
    event_type = str(payload.get("eventType") or "").strip().lower()
    task_id = metadata.get("taskId") or payload.get("taskId")
    group_id = metadata.get("groupId")
    message_id = metadata.get("messageId")
    sender_id = metadata.get("senderId")

    if event_type == "group_message" and group_id:
        return _build_dashboard_url("messages", {
            "tab": "groups",
            "groupId": group_id,
            "messageId": message_id,
        })

    if event_type == "direct_message" and sender_id:
        return _build_dashboard_url("messages", {
            "tab": "direct",
            "userId": sender_id,
            "messageId": message_id,
        })

    if task_id:
        return _build_dashboard_url("tracking", {"taskId": task_id})

    return _build_dashboard_url()


def _coerce_web_push_expiration(value) -> Optional[datetime]:
    if value in (None, "", 0):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    return datetime.utcfromtimestamp(numeric / 1000.0)


def _serialize_web_push_payload(payload: dict) -> str:
    metadata = dict(payload.get("metadata") or {})
    notification = {
        "title": (payload.get("title") or "New update").strip() or "New update",
        "body": (payload.get("message") or "You have a new notification.").strip() or "You have a new notification.",
        "tag": "::".join([
            str(payload.get("eventType") or "event"),
            str(payload.get("taskId") or ""),
            str(payload.get("taskNumber") or metadata.get("taskNumber") or ""),
            str(metadata.get("groupId") or ""),
            str(metadata.get("messageId") or ""),
        ]),
        "url": _build_notification_click_url(payload),
        "data": {
            "eventType": payload.get("eventType"),
            "taskId": payload.get("taskId"),
            "taskNumber": payload.get("taskNumber"),
            "projectId": payload.get("projectId"),
            "metadata": metadata,
        },
    }
    return json.dumps(notification)


def _push_failure_reason(exc: Exception) -> tuple[Optional[int], str]:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    body = ""
    if response is not None:
        try:
            body = response.text or ""
        except Exception:
            body = ""
    message = str(exc).strip() or body.strip() or "web push failed"
    return status_code, message[:500]


def _send_single_web_push(endpoint: str, p256dh: str, auth: str, payload_json: str) -> tuple[bool, Optional[int], str]:
    if not web_push_enabled():
        return False, None, "web push is not configured"
    # Round 9 (SEC-B2-06): re-check at send time - rows stored before the stricter
    # check are refused here, and 410 makes the caller delete them.
    if not _is_allowed_push_endpoint(endpoint):
        return False, 410, "not a browser push service endpoint"

    try:
        webpush(
            subscription_info={
                "endpoint": endpoint,
                "keys": {
                    "p256dh": p256dh,
                    "auth": auth,
                },
            },
            data=payload_json,
            vapid_private_key=_web_push_private_key(),
            vapid_claims={"sub": _web_push_subject()},
            ttl=30,
            # ttl above is the push service's message TTL, NOT a socket
            # timeout. Without this, pywebpush's underlying requests.post has
            # no timeout at all, so one unresponsive push endpoint pins this
            # worker thread indefinitely.
            timeout=_int_env("WEB_PUSH_HTTP_TIMEOUT_SECONDS", 10),
        )
        return True, None, ""
    except WebPushException as exc:
        status_code, reason = _push_failure_reason(exc)
        return False, status_code, reason
    except Exception as exc:  # pragma: no cover - defensive runtime guard
        return False, None, (str(exc).strip() or "web push failed")[:500]


def _web_push_max_subscriptions() -> int:
    try:
        return max(1, int(os.getenv("WEB_PUSH_MAX_SUBSCRIPTIONS_PER_USER") or 10))
    except ValueError:
        return 10


def _load_web_push_targets(user_id: int) -> list:
    db = OperationalSessionLocal()
    try:
        # Round 9 (PERF-B2-07): at most the newest N subscriptions per user - each
        # one is a thread of the shared default executor during the fan-out.
        return [
            (row.id, row.endpoint, row.p256dh, row.auth)
            for row in db.query(WebPushSubscription)
            .filter(
                WebPushSubscription.user_id == user_id,
                WebPushSubscription.is_active == True,
            )
            .order_by(WebPushSubscription.updated_at.desc(), WebPushSubscription.id.desc())
            .limit(_web_push_max_subscriptions())
            .all()
        ]
    except Exception:
        db.rollback()
        return []
    finally:
        db.close()


def _record_web_push_outcomes(outcomes: list) -> None:
    db = OperationalSessionLocal()
    try:
        now = datetime.utcnow()
        rows_by_id = {
            row.id: row
            for row in db.query(WebPushSubscription)
            .filter(WebPushSubscription.id.in_([outcome[0] for outcome in outcomes]))
            .all()
        }
        for subscription_id, ok, status_code, reason in outcomes:
            subscription = rows_by_id.get(subscription_id)
            if subscription is None:
                # Unsubscribed between the read above and now; nothing to update.
                continue
            subscription.updated_at = now
            if ok:
                subscription.last_success_at = now
                subscription.last_failure_at = None
                subscription.failure_reason = None
                subscription.is_active = True
                continue

            subscription.last_failure_at = now
            subscription.failure_reason = reason
            if status_code in {404, 410}:
                subscription.is_active = False

        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


async def deliver_web_push_notifications(user_id: int, payload: dict) -> None:
    if not web_push_enabled():
        return

    # Read targets / fan out / write results back, as three phases with NO
    # database connection held across the network calls in the middle one.
    # A single session spanning the whole fan-out (the previous shape) kept a
    # Postgres connection checked out for as long as the slowest push endpoint
    # took to answer - and pywebpush had no HTTP timeout, so "as long as" could
    # mean forever. Under NullPool (hosted Supabase pooler, see
    # database_config.py) each of those is a real connection nobody can reuse.
    # The DB phases run in the request threadpool: on the event loop, a query
    # waiting on a full connection pool would freeze every request in this
    # worker.
    targets = await run_in_threadpool(_load_web_push_targets, user_id)
    if not targets:
        return

    payload_json = _serialize_web_push_payload(payload)
    results = await asyncio.gather(
        *[
            asyncio.to_thread(
                _send_single_web_push,
                endpoint,
                p256dh,
                auth,
                payload_json,
            )
            for _subscription_id, endpoint, p256dh, auth in targets
        ],
        return_exceptions=True,
    )

    outcomes = []
    for (subscription_id, *_rest), result in zip(targets, results):
        if isinstance(result, Exception):
            outcomes.append((subscription_id, False, None, (str(result).strip() or "web push failed")[:500]))
        else:
            ok, status_code, reason = result
            outcomes.append((subscription_id, ok, status_code, reason))

    await run_in_threadpool(_record_web_push_outcomes, outcomes)


class TaskCreate(SafeLinksModel):  # rejects javascript:/data: links (SEC-015)
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    projectName: Optional[str] = None
    projectId: Optional[str] = None
    taskId: Optional[str] = None
    projectIdRaw: Optional[str] = None
    projectIdHex: Optional[str] = None
    customerName: Optional[str] = None
    taskType: str = Field(default="task")
    taskTag: Optional[str] = None
    priority: str = Field(default="medium")
    toDepartment: Optional[str] = None
    deadline: Optional[str] = None
    assigneeIds: List[int] = Field(default_factory=list)
    reference: Optional[str] = None
    links: List[str] = Field(default_factory=list)
    attachments: List[dict] = Field(default_factory=list)
    workflow: Optional["TaskWorkflowCreatePayload"] = None
    submissionMode: str = Field(default="all")
    # Designated approver(s) for a plain (non-workflow) task - any company
    # user, e.g. someone the creator wants to sign off instead of relying on
    # the default creator/HOD/SPOC approval, most useful when self-assigning
    # (see can_approve / _task_approver_ids). Ignored when workflow.enabled
    # is set - a staged task uses each stage's own approverIds instead.
    approverIds: List[int] = Field(default_factory=list)
    approvalMode: str = Field(default="any")


class TaskWorkflowStageCreatePayload(BaseModel):
    order: int = Field(..., ge=1)
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    approvalRequired: bool = False
    assigneeIds: List[int] = Field(default_factory=list)
    # Optional designated approver(s) for this stage - any company user, not
    # just people already added as receivers. Empty means "use the default
    # approval flow" (creator/HOD/SPOC/super_admin) - see can_approve_stage.
    approverIds: List[int] = Field(default_factory=list)
    approvalMode: str = Field(default="any")


class TaskWorkflowCreatePayload(BaseModel):
    enabled: bool = False
    finalApprovalRequired: bool = False
    stages: List[TaskWorkflowStageCreatePayload] = Field(default_factory=list)


class TaskUpdate(SafeLinksModel):  # rejects javascript:/data: links (SEC-015)
    title: Optional[str] = None
    description: Optional[str] = None
    projectName: Optional[str] = None
    projectId: Optional[str] = None
    taskId: Optional[str] = None
    projectIdRaw: Optional[str] = None
    projectIdHex: Optional[str] = None
    customerName: Optional[str] = None
    taskType: Optional[str] = None
    taskTag: Optional[str] = None
    priority: Optional[str] = None
    toDepartment: Optional[str] = None
    deadline: Optional[str] = None
    assigneeIds: Optional[List[int]] = None
    reference: Optional[str] = None
    links: Optional[List[str]] = None
    attachments: Optional[List[dict]] = None
    workflow: Optional["TaskWorkflowCreatePayload"] = None
    submissionMode: Optional[str] = None
    approverIds: Optional[List[int]] = None
    approvalMode: Optional[str] = None


class TaskActionPayload(SafeLinksModel):  # rejects javascript:/data: links (SEC-015)
    comments: Optional[str] = None
    result_text: Optional[str] = None
    result_links: List[str] = Field(default_factory=list)
    result_attachments: List[dict] = Field(default_factory=list)


class TaskHoldPayload(BaseModel):
    comments: Optional[str] = None
    hold_until: Optional[str] = None


class TaskAssignPayload(BaseModel):
    assignee_ids: List[int] = Field(default_factory=list)
    comments: Optional[str] = None


class TaskForwardPayload(BaseModel):
    to_department: Optional[str] = None
    to_user_id: Optional[int] = None
    to_user_ids: List[int] = Field(default_factory=list)
    comments: Optional[str] = None


class TaskCommentPayload(SafeLinksModel):  # rejects javascript:/data: links (SEC-015)
    comment: str = Field(default="")
    comment_type: str = Field(default="general")
    is_internal: bool = False
    stage_id: Optional[int] = None
    attachments: List[dict] = Field(default_factory=list)


class WebPushSubscriptionKeysPayload(BaseModel):
    p256dh: str = Field(..., min_length=1)
    auth: str = Field(..., min_length=1)


class _PushSubscribers:
    """Round 11 (BUG-R11-B2-01): which users have an active web-push subscription, per worker -
    one query at most every WEB_PUSH_SUBSCRIBERS_TTL seconds (default 60), refreshed off the
    event loop. Until the first load finishes every user counts as a possible subscriber (no
    push is ever skipped by mistake); a subscribe in this worker is added at once, one in the
    other worker within the TTL."""

    def __init__(self):
        self.user_ids: Optional[set] = None
        self.loaded_at = 0.0
        self.refreshing = False

    def _ttl(self) -> float:
        try:
            return max(5.0, float(os.getenv("WEB_PUSH_SUBSCRIBERS_TTL") or 60))
        except ValueError:
            return 60.0

    def _load(self) -> set:
        db = OperationalSessionLocal()
        try:
            return {uid for (uid,) in db.query(WebPushSubscription.user_id)
                    .filter(WebPushSubscription.is_active == True).distinct()}  # noqa: E712
        finally:
            db.close()

    def _refresh_soon(self) -> None:
        if self.refreshing:
            return
        self.refreshing = True

        async def _run():
            try:
                self.user_ids = await run_in_threadpool(self._load)
                self.loaded_at = time.monotonic()
            except Exception:  # noqa: BLE001 - keep the previous answer; retry on the next event
                logger.exception("Web push subscriber list refresh failed")
            finally:
                self.refreshing = False

        try:
            asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            self.refreshing = False

    def may_have(self, user_id: int) -> bool:
        if self.user_ids is None or time.monotonic() - self.loaded_at > self._ttl():
            self._refresh_soon()
        return self.user_ids is None or int(user_id) in self.user_ids

    def added(self, user_id: int) -> None:
        if self.user_ids is not None:
            self.user_ids.add(int(user_id))


_push_subscribers = _PushSubscribers()


def _web_push_max_pending() -> int:
    try:
        return max(10, int(os.getenv("WEB_PUSH_MAX_PENDING") or 500))
    except ValueError:
        return 500


# SEC-055: browsers only hand out push endpoints on these services. Anything
# else (an internal URL, a cloud-metadata address) made the server POST to it.
_PUSH_SERVICE_HOST_SUFFIXES = (
    "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com",
    "push.apple.com", "push.api.chromium.org",
)


def _is_allowed_push_endpoint(endpoint: str) -> bool:
    """Round 9 (SEC-B2-06): urlparse and the HTTP stack (urllib3/requests, used by
    pywebpush) disagree on odd URLs - "https://evil.com" + backslash +
    "@fcm.googleapis.com/x" passed as fcm.googleapis.com but was SENT to evil.com. Real browser push
    endpoints never carry user-info, backslashes, whitespace or control
    characters, so those are refused, and both parsers must agree on the host."""
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return False
    if any(c in endpoint for c in "@\\") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in endpoint):
        return False
    try:
        parsed = urlparse(endpoint)
        from urllib3.util import parse_url

        sent_to = parse_url(endpoint)
    except Exception:  # noqa: BLE001 - unparsable is not a push endpoint
        return False
    host = (parsed.hostname or "").lower()
    if (sent_to.host or "").lower() != host or (sent_to.scheme or "").lower() != "https" or sent_to.auth:
        return False
    return parsed.scheme == "https" and any(host == s or host.endswith("." + s) for s in _PUSH_SERVICE_HOST_SUFFIXES)


class WebPushSubscriptionPayload(BaseModel):
    endpoint: str = Field(..., min_length=1)

    @field_validator("endpoint")
    @classmethod
    def _known_push_service(cls, value: str) -> str:
        if not _is_allowed_push_endpoint(value):
            raise ValueError("Not a browser push service endpoint")
        return value

    expirationTime: Optional[float] = None
    keys: WebPushSubscriptionKeysPayload


class WebPushSubscriptionUpsertPayload(BaseModel):
    subscription: WebPushSubscriptionPayload


class WebPushSubscriptionDeletePayload(BaseModel):
    endpoint: str = Field(..., min_length=1)


def _normalize_task_comment_attachments(items: List[dict]) -> List[dict]:
    normalized: List[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        normalized_item = {
            "filename": item.get("filename") or item.get("name") or None,
            "originalName": item.get("originalName") or item.get("filename") or item.get("name") or None,
            "relativePath": item.get("relativePath") or None,
            "path": item.get("path") or None,
            "url": strip_script_url(item.get("url")) or None,
            "mimetype": item.get("mimetype") or item.get("type") or None,
            "size": item.get("size") or None,
            "storage": item.get("storage") or None,
        }
        if normalized_item["url"] or normalized_item["path"] or normalized_item["filename"]:
            normalized.append(normalized_item)
    return normalized


class ProjectIdGeneratePayload(BaseModel):
    project_name: str = Field(..., min_length=1)
    customer_name: str = Field(default="")
    date: Optional[str] = None


class TaskIdGeneratePayload(BaseModel):
    project_name: str = Field(..., min_length=1)
    customer_name: str = Field(default="")
    date: Optional[str] = None


class ResultEditPayload(SafeLinksModel):  # rejects javascript:/data: links (SEC-015)
    result_text: str = Field(default="")
    comments: Optional[str] = None
    result_links: List[str] = Field(default_factory=list)
    result_attachments: List[dict] = Field(default_factory=list)


class TaskStageUpdatePayload(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = None
    approval_required: Optional[bool] = None
    assignee_ids: Optional[List[int]] = None
    approver_ids: Optional[List[int]] = None
    approval_mode: Optional[str] = None


if hasattr(TaskCreate, "model_rebuild"):
    TaskCreate.model_rebuild()
else:
    TaskCreate.update_forward_refs()

if hasattr(TaskUpdate, "model_rebuild"):
    TaskUpdate.model_rebuild()
else:
    TaskUpdate.update_forward_refs()


def parse_deadline(deadline_str: Optional[str]) -> Optional[datetime]:
    if not deadline_str:
        return None
    for parser in (
        lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")),
        lambda x: datetime.strptime(x, "%Y-%m-%dT%H:%M"),
    ):
        try:
            return normalize_deadline_to_utc_naive(parser(deadline_str))
        except Exception:
            continue
    return None


def validate_deadline(deadline: Optional[datetime], *, created_at: Optional[datetime] = None, now: Optional[datetime] = None) -> None:
    if deadline is None:
        return
    # Deadline inputs can arrive with timezone offsets while older database
    # rows may be offset-naive. Normalize all comparison values before checking.
    deadline = normalize_to_utc_naive(deadline)
    created_at = normalize_to_utc_naive(created_at)
    now = normalize_to_utc_naive(now or datetime.utcnow())
    if created_at and deadline < created_at:
        raise HTTPException(status_code=400, detail="Deadline cannot be before the task creation date.")
    if deadline < now - timedelta(minutes=1):
        raise HTTPException(status_code=400, detail="Deadline cannot be in the past.")


def payload_field_was_set(payload: BaseModel, field_name: str) -> bool:
    fields_set = getattr(payload, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(payload, "__fields_set__", set())
    return field_name in fields_set


def _raise_task_error(exc: Exception) -> None:
    """MNT-004: task handlers turned EVERY exception into HTTP 400 with the raw
    exception text (SQL, table and column names) - and a pool timeout into a
    '400 bad request' the client never retried. Now: a unique-constraint
    clash is a 409 with a fixed message, a ValueError keeps its message as a
    400, and everything else (database, pool, unexpected) goes to main.py's
    handlers (503 + Retry-After, or 500 with a reference code, details logged)."""
    from sqlalchemy.exc import IntegrityError

    if isinstance(exc, IntegrityError):
        raise HTTPException(status_code=409, detail="This change conflicts with another one made at the same time. Refresh and try again.") from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


def _reject_script_links(links: List[str], strict: bool = True) -> List[str]:
    # javascript:/data:/vbscript: links would run in the dashboard when
    # clicked (SEC-015). Plain or scheme-less links ("www.site.com/x") are fine.
    # strict=True (new input): refuse with 422. strict=False (links already
    # stored on a task): drop them so an old bad link can't block an edit.
    bad = [link for link in links if has_script_scheme(link)]
    if bad and strict:
        raise HTTPException(status_code=422, detail="Links must be web addresses (http:// or https://).")
    return [link for link in links if link not in bad]


def normalize_task_links(links: Optional[List[str]]) -> List[str]:
    return _reject_script_links([str(x).strip() for x in (links or []) if str(x).strip()])


def normalize_task_attachments(attachments: Optional[List[dict]]) -> List[dict]:
    return [
        {
            "filename": item.get("filename"),
            "originalName": item.get("originalName"),
            "relativePath": item.get("relativePath"),
            "path": item.get("path"),
            "url": strip_script_url(item.get("url")),
            "mimetype": item.get("mimetype"),
            "size": item.get("size"),
            "storage": item.get("storage"),
        }
        for item in (attachments or [])
        if isinstance(item, dict)
    ]


def slug_text(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value or "")


def to_hex4(value: str) -> str:
    cleaned = slug_text(value)[:4] or "NONE"
    return cleaned.encode("utf-8").hex().upper()[:4]


def role_set(user: User) -> Set[str]:
    roles = user_role_names(user)
    if user and (user.is_admin or "admin" in roles):
        roles.add("admin")
        roles.add("super_admin")

    position = (user.position or "").lower() if user else ""
    mapped = {
        "head of department": "hod",
        "hod": "hod",
        "spoc": "spoc",
        "faculty": "faculty",
        "employee": "employee",
        "normal employee": "employee",
    }
    for key, value in mapped.items():
        # SEC-058: match whole words, not substrings - a position like
        # "Methodology Lead" must not grant "hod".
        if re.search(r"\b" + re.escape(key) + r"\b", position):
            roles.add(value)

    if not roles:
        roles.add("employee")
    return roles


def has_any_role(user: User, allowed: Set[str]) -> bool:
    return len(role_set(user).intersection(allowed)) > 0


APPROVABLE_TASK_STATUSES = {TaskStatus.SUBMITTED, TaskStatus.UNDER_REVIEW, TaskStatus.APPROVED}


def _legacy_hod_approval_needs_repair(task: Task) -> bool:
    if _is_workflow_task(task):
        return False
    if task.status != TaskStatus.FORWARDED:
        return False
    if (task.workflow_stage or "").strip().lower() != "hod_approved":
        return False
    return bool(task.submitted_at or task.submitted_by or task.result_text)


def _repair_legacy_hod_approval_if_needed(task: Task) -> bool:
    if not _legacy_hod_approval_needs_repair(task):
        return False
    task.status = TaskStatus.APPROVED
    return True


def task_is_ready_for_approval(task: Task) -> bool:
    if _legacy_hod_approval_needs_repair(task):
        return True
    workflow_meta = dict(task.metadata_json or {})
    if _is_workflow_task(task):
        if _workflow_submission_needs_repair(task):
            return True
        if task.status not in APPROVABLE_TASK_STATUSES:
            return False
        return (
            (task.workflow_status or "").strip().lower() == TaskWorkflowStatus.WAITING_APPROVAL.value
            or bool(workflow_meta.get(WORKFLOW_FINAL_PENDING_META_KEY))
        )
    return task.status in APPROVABLE_TASK_STATUSES


def _is_active_assignee(task: Task, user_id: Optional[int]) -> bool:
    if not user_id:
        return False
    try:
        participants = task.participants or []
    except SQLAlchemyError:
        return False
    return any(
        participant.user_id == user_id
        and participant.role == ParticipantRole.ASSIGNEE
        and participant.is_active
        for participant in participants
    )


def can_approve(user: User, task: Task) -> bool:
    if not task_is_ready_for_approval(task):
        return False

    roles = role_set(user)
    legacy_hod_approval_ready = _legacy_hod_approval_needs_repair(task)
    workflow_meta = dict(task.metadata_json or {})
    workflow_waiting_approval = _is_workflow_task(task) and (
        (task.workflow_status or "").strip().lower() == TaskWorkflowStatus.WAITING_APPROVAL.value
        or bool(workflow_meta.get(WORKFLOW_FINAL_PENDING_META_KEY))
        or _workflow_submission_needs_repair(task)
    )
    if "super_admin" in roles:
        return True
    designated_approver_ids = _task_approver_ids(task)
    # Naming a specific approver for a plain task hands that task's sign-off
    # to that person alone. Without this, whoever actually did the work
    # could still approve their own submission just by separately holding a
    # creator/HOD/SPOC role - e.g. an HOD assigned (not self-assigned) a
    # task by someone else, who then uses their HOD tier to rubber-stamp
    # their own result even though a different approver was named. Only
    # super_admin (above) overrides this.
    self_review_delegated = (
        not _is_workflow_task(task)
        and bool(designated_approver_ids)
        and user.id not in designated_approver_ids
        and _is_active_assignee(task, user.id)
    )
    if self_review_delegated:
        return False
    if user.id == task.creator_id and (
        workflow_waiting_approval
        or legacy_hod_approval_ready
        or task.status in APPROVABLE_TASK_STATUSES
    ):
        return True
    if "spoc" in roles and user.department == task.to_department and task.status in APPROVABLE_TASK_STATUSES:
        return True
    if "hod" in roles and task.status in APPROVABLE_TASK_STATUSES:
        return True
    # A plain task's designated approver(s) - additive, same as
    # can_approve_stage's workflow-stage equivalent below: someone who
    # self-assigns (or any creator) can name a specific person to sign off
    # instead of relying only on the default creator/HOD/SPOC tiers.
    if user.id in designated_approver_ids:
        return True
    return False


def can_approve_stage(user: User, task: Task, stage: Optional["TaskStage"]) -> bool:
    """Stage-aware approval gate. Purely additive to can_approve: the
    default creator/HOD/SPOC/super_admin rule always wins first, and a
    stage's designated approvers (TaskStageAssignee rows with
    role=WORKFLOW_APPROVER_ROLE - see _stage_approver_ids) are only ever an
    extra path on top of that, never a restriction - per the product
    decision that designating approvers hands out additional approval
    rights without taking any away."""
    if can_approve(user, task):
        return True
    if not stage or not task_is_ready_for_approval(task):
        return False
    return user.id in _stage_approver_ids(stage)


def can_assign(user: User, task: Task) -> bool:
    roles = role_set(user)
    return "super_admin" in roles or ("hod" in roles and user.department == task.to_department)


WORKFLOW_ASSIGNEE_ROLE = "assignee"
# Designated stage approver - a TaskStageAssignee row with this role is an
# additional person (any company user, not just a stage assignee) who may
# approve that specific stage - see can_approve_stage.
WORKFLOW_APPROVER_ROLE = "approver"
WORKFLOW_SUMMARY_APPROVAL_META_KEY = "workflowCurrentStageApprovalRequired"
WORKFLOW_SUMMARY_ASSIGNEE_NAMES_META_KEY = "workflowCurrentStageAssigneeNames"
WORKFLOW_FINAL_PENDING_META_KEY = "workflowFinalApprovalPending"


def _is_workflow_task(task: Task) -> bool:
    return bool(
        task.workflow_enabled
        or task.current_stage_id
        or task.current_stage_order
        or (task.current_stage_title or "").strip()
        or (task.workflow_status or "").strip()
        or bool(task.final_approval_required)
    )


def _workflow_submission_needs_repair(task: Task) -> bool:
    if not _is_workflow_task(task):
        return False
    if task.status != TaskStatus.SUBMITTED:
        return False
    if not (task.current_stage_id or task.current_stage_order):
        return False
    return (task.workflow_stage or "").strip().lower() == "submitted_to_spoc"


def _repair_workflow_submission_if_needed(
    task: Task,
    db: Session,
    *,
    now: Optional[datetime] = None,
) -> Optional[TaskStage]:
    if not _workflow_submission_needs_repair(task):
        return None

    now = now or datetime.utcnow()
    stage = _get_task_workflow_stage(task.current_stage_id, task.id, db) if task.current_stage_id else _get_current_workflow_stage(task, db)
    if not stage or not stage.approval_required:
        return None
    if stage.status == TaskStageStatus.SUBMITTED.value:
        _sync_task_workflow_summary(task, db, now=now)
        return stage
    if stage.status not in {TaskStageStatus.ACTIVE.value, TaskStageStatus.REVISION_REQUESTED.value}:
        return None

    current_submission = (
        db.query(TaskStageSubmission)
        .filter(TaskStageSubmission.stage_id == stage.id, TaskStageSubmission.is_current == True)
        .first()
    )
    meta = dict(task.metadata_json or {})
    if not current_submission:
        latest_version = (
            db.query(func.max(TaskStageSubmission.version))
            .filter(TaskStageSubmission.stage_id == stage.id)
            .scalar()
            or 0
        )
        version = max(latest_version, int(task.result_version or 0))
        if version <= 0:
            version = latest_version + 1 if latest_version else 1
        elif version <= latest_version:
            version = latest_version + 1

        submission_user_id = task.submitted_by or next(iter(_stage_assignee_ids(stage)), None) or task.creator_id
        current_submission = TaskStageSubmission(
            stage_id=stage.id,
            version=version,
            output_text=task.result_text,
            links_json=meta.get("resultLinks", []) or [],
            attachments_json=meta.get("resultAttachments", []) or [],
            submitted_by_user_id=submission_user_id,
            submitted_at=task.submitted_at or now,
            is_current=True,
        )
        db.add(current_submission)

    stage.submitted_at = current_submission.submitted_at or task.submitted_at or now
    stage.revision_notes = None
    stage.status = TaskStageStatus.SUBMITTED.value
    task.result_version = current_submission.version
    task.submitted_at = current_submission.submitted_at
    task.submitted_by = current_submission.submitted_by_user_id
    task.updated_at = now
    _sync_task_workflow_summary(task, db, now=now)
    return stage


def _stage_assignee_ids(stage: Optional[TaskStage]) -> List[int]:
    if not stage:
        return []
    return [
        assignee.user_id
        for assignee in (stage.assignees or [])
        if assignee.is_active and assignee.role == WORKFLOW_ASSIGNEE_ROLE
    ]


def _stage_assignee_names(stage: Optional[TaskStage]) -> List[str]:
    if not stage:
        return []
    names = []
    for assignee in stage.assignees or []:
        if not assignee.is_active or assignee.role != WORKFLOW_ASSIGNEE_ROLE or not assignee.user:
            continue
        names.append(assignee.user.name)
    return names


def _stage_approver_ids(stage: Optional[TaskStage]) -> List[int]:
    if not stage:
        return []
    return [
        assignee.user_id
        for assignee in (stage.assignees or [])
        if assignee.is_active and assignee.role == WORKFLOW_APPROVER_ROLE
    ]


def _stage_approver_names(stage: Optional[TaskStage]) -> List[str]:
    if not stage:
        return []
    names = []
    for assignee in stage.assignees or []:
        if not assignee.is_active or assignee.role != WORKFLOW_APPROVER_ROLE or not assignee.user:
            continue
        names.append(assignee.user.name)
    return names


def _normalize_approval_mode(value: Optional[str]) -> str:
    return "all" if f"{value or ''}".strip().lower() == "all" else "any"


def _normalize_stage_payload(
    stage_payloads: List[TaskWorkflowStageCreatePayload],
) -> List[TaskWorkflowStageCreatePayload]:
    ordered = sorted(stage_payloads, key=lambda stage: (stage.order, stage.title.lower(), len(stage.assigneeIds or [])))
    normalized: List[TaskWorkflowStageCreatePayload] = []
    seen_orders: Set[int] = set()
    for stage in ordered:
        if stage.order in seen_orders:
            raise HTTPException(status_code=400, detail="Workflow stages must have unique order values")
        seen_orders.add(stage.order)
        if not stage.assigneeIds:
            raise HTTPException(status_code=400, detail=f"Stage {stage.order} must have at least one assignee")
        normalized.append(stage)
    return normalized


def _workflow_visibility_allowed(task: Task, current_user: User, db: Session) -> bool:
    return (
        current_user.id == task.creator_id
        or user_is_participant(task.id, current_user.id, None, db)
        or has_any_role(current_user, {"super_admin", "hod", "faculty"})
    )


def _get_task_workflow_stages(task_id: int, db: Session) -> List[TaskStage]:
    return (
        db.query(TaskStage)
        .options(
            selectinload(TaskStage.assignees).joinedload(TaskStageAssignee.user),
        )
        .filter(TaskStage.task_id == task_id)
        .order_by(TaskStage.stage_order.asc(), TaskStage.id.asc())
        .all()
    )


def _get_task_workflow_stage(stage_id: int, task_id: int, db: Session) -> TaskStage:
    stage = (
        db.query(TaskStage)
        .options(selectinload(TaskStage.assignees).joinedload(TaskStageAssignee.user))
        .filter(TaskStage.id == stage_id, TaskStage.task_id == task_id)
        .first()
    )
    if not stage:
        raise HTTPException(status_code=404, detail="Task stage not found")
    return stage


def _get_current_stage_submission_map(stage_ids: List[int], db: Session) -> Dict[int, TaskStageSubmission]:
    if not stage_ids:
        return {}
    rows = (
        db.query(TaskStageSubmission)
        .options(joinedload(TaskStageSubmission.submitted_by))
        .filter(
            TaskStageSubmission.stage_id.in_(stage_ids),
            TaskStageSubmission.is_current == True,
        )
        .all()
    )
    return {row.stage_id: row for row in rows}


def _workflow_stage_view_rank(stage_status: str) -> int:
    status = (stage_status or "").strip().lower()
    ranks = {
        TaskStageStatus.REVISION_REQUESTED.value: 0,
        TaskStageStatus.ACTIVE.value: 1,
        TaskStageStatus.SUBMITTED.value: 2,
        TaskStageStatus.NOT_STARTED.value: 3,
        TaskStageStatus.APPROVED.value: 4,
        TaskStageStatus.COMPLETED.value: 5,
        TaskStageStatus.BLOCKED.value: 6,
    }
    return ranks.get(status, 99)


def _workflow_stage_view_status(stage: TaskStage, current_submission: Optional[TaskStageSubmission]) -> str:
    stage_status = (stage.status or "").strip().lower()
    if stage_status == TaskStageStatus.REVISION_REQUESTED.value:
        return TaskStatus.NEED_IMPROVEMENT.value
    if stage_status == TaskStageStatus.ACTIVE.value:
        return TaskStatus.IN_PROGRESS.value if stage.started_at else TaskStatus.PENDING.value
    if stage_status == TaskStageStatus.NOT_STARTED.value:
        return TaskStatus.PENDING.value
    if stage_status == TaskStageStatus.BLOCKED.value:
        return TaskStatus.PENDING.value
    if stage_status in {
        TaskStageStatus.SUBMITTED.value,
        TaskStageStatus.APPROVED.value,
        TaskStageStatus.COMPLETED.value,
    }:
        return TaskStatus.SUBMITTED.value if current_submission or stage.submitted_at else TaskStatus.COMPLETED.value
    return stage_status or TaskStatus.PENDING.value


def _serialize_workflow_stage_view(
    stage: TaskStage,
    current_submission: Optional[TaskStageSubmission],
) -> dict:
    return {
        "stageId": stage.id,
        "stageOrder": stage.stage_order,
        "stageTitle": stage.title,
        "stageStatus": stage.status,
        "status": _workflow_stage_view_status(stage, current_submission),
        "startedAt": serialize_utc_datetime(stage.started_at),
        "submittedAt": serialize_utc_datetime(
            current_submission.submitted_at if current_submission else stage.submitted_at
        ),
        "completedAt": serialize_utc_datetime(stage.completed_at),
        "submittedBy": current_submission.submitted_by_user_id if current_submission else None,
    }


def _select_workflow_stage_view(rows: List[tuple]) -> Optional[dict]:
    best_stage = None
    best_submission = None
    best_key = None
    for stage, current_submission in rows:
        key = (
            _workflow_stage_view_rank(stage.status),
            stage.stage_order or 0,
            stage.id or 0,
        )
        if best_key is None or key < best_key:
            best_key = key
            best_stage = stage
            best_submission = current_submission
    if not best_stage:
        return None
    return _serialize_workflow_stage_view(best_stage, best_submission)


def _get_viewer_workflow_stage_view(task: Task, user: User, db: Session) -> Optional[dict]:
    if not _is_workflow_task(task) or user.id == task.creator_id:
        return None
    rows = (
        db.query(TaskStage, TaskStageSubmission)
        .join(
            TaskStageAssignee,
            and_(
                TaskStageAssignee.stage_id == TaskStage.id,
                TaskStageAssignee.user_id == user.id,
                TaskStageAssignee.is_active == True,
                TaskStageAssignee.role == WORKFLOW_ASSIGNEE_ROLE,
            ),
        )
        .outerjoin(
            TaskStageSubmission,
            and_(
                TaskStageSubmission.stage_id == TaskStage.id,
                TaskStageSubmission.is_current == True,
            ),
        )
        .filter(TaskStage.task_id == task.id)
        .order_by(TaskStage.stage_order.asc(), TaskStage.id.asc())
        .all()
    )
    return _select_workflow_stage_view(rows)


def _serialize_task_comment(comment: TaskComment, user: Optional[User]) -> dict:
    return {
        "id": comment.id,
        "taskId": comment.task_id,
        "stageId": comment.stage_id,
        "comment": comment.comment,
        "commentType": comment.comment_type or "general",
        "isInternal": bool(comment.is_internal),
        "createdAt": serialize_utc_datetime(comment.created_at),
        "updatedAt": serialize_utc_datetime(comment.updated_at),
        "user": {
            "id": user.id if user else None,
            "name": user.name if user else "Unknown",
            "role": ", ".join(sorted(role_set(user))) if user else "unknown",
            "department": user.department if user else None,
        },
    }


def _get_stage_comments_map(task_id: int, stage_ids: List[int], db: Session) -> Dict[int, List[dict]]:
    comments_by_stage: Dict[int, List[dict]] = defaultdict(list)
    if not stage_ids:
        return comments_by_stage

    rows = (
        db.query(TaskComment, User)
        .join(User, User.id == TaskComment.user_id)
        .filter(
            TaskComment.task_id == task_id,
            TaskComment.stage_id.in_(stage_ids),
        )
        .order_by(TaskComment.created_at.asc(), TaskComment.id.asc())
        .all()
    )
    for comment, user in rows:
        comments_by_stage[comment.stage_id].append(_serialize_task_comment(comment, user))
    return comments_by_stage


def _get_stage_history_map(task_id: int, stage_ids: List[int], db: Session) -> Dict[int, List[dict]]:
    history_by_stage: Dict[int, List[dict]] = defaultdict(list)
    if not stage_ids:
        return history_by_stage

    rows = (
        db.query(TaskStatusHistory, User)
        .outerjoin(User, User.id == TaskStatusHistory.user_id)
        .filter(TaskStatusHistory.task_id == task_id)
        .order_by(TaskStatusHistory.timestamp.asc(), TaskStatusHistory.id.asc())
        .all()
    )
    valid_stage_ids = set(stage_ids)
    for entry, user in rows:
        meta = entry.metadata_json if isinstance(entry.metadata_json, dict) else {}
        stage_id = meta.get("stageId")
        if stage_id not in valid_stage_ids:
            continue
        history_by_stage[stage_id].append(
            {
                "id": entry.id,
                "action": entry.action,
                "statusFrom": entry.status_from,
                "statusTo": entry.status_to,
                "comments": entry.comments,
                "timestamp": serialize_utc_datetime(entry.timestamp),
                "user": {
                    "id": user.id if user else None,
                    "name": user.name if user else "Unknown",
                    "role": ", ".join(sorted(role_set(user))) if user else "unknown",
                    "department": user.department if user else None,
                },
            }
        )
    return history_by_stage


def _build_stage_event_log(stage: TaskStage, current_submission: Optional[TaskStageSubmission], history_entries: Optional[List[dict]] = None) -> List[dict]:
    events: List[dict] = []
    if stage.started_at:
        events.append(
            {
                "id": f"started-{stage.id}",
                "action": "stage_started",
                "label": "Stage started",
                "timestamp": serialize_utc_datetime(stage.started_at),
                "comments": None,
            }
        )
    if current_submission and current_submission.submitted_at:
        events.append(
            {
                "id": f"submission-{current_submission.id}",
                "action": "stage_submitted",
                "label": f"Submission v{current_submission.version}",
                "timestamp": serialize_utc_datetime(current_submission.submitted_at),
                "comments": current_submission.output_text,
            }
        )
    if stage.submitted_at:
        events.append(
            {
                "id": f"submitted-{stage.id}",
                "action": "waiting_approval",
                "label": "Submitted for approval",
                "timestamp": serialize_utc_datetime(stage.submitted_at),
                "comments": None,
            }
        )
    if stage.approved_at:
        events.append(
            {
                "id": f"approved-{stage.id}",
                "action": "stage_approved",
                "label": "Stage approved",
                "timestamp": serialize_utc_datetime(stage.approved_at),
                "comments": None,
            }
        )
    if stage.completed_at:
        events.append(
            {
                "id": f"completed-{stage.id}",
                "action": "stage_completed",
                "label": "Stage completed",
                "timestamp": serialize_utc_datetime(stage.completed_at),
                "comments": None,
            }
        )
    if stage.revision_notes:
        events.append(
            {
                "id": f"revision-{stage.id}",
                "action": "revision_requested",
                "label": "Revision requested",
                "timestamp": serialize_utc_datetime(stage.updated_at),
                "comments": stage.revision_notes,
            }
        )

    for entry in history_entries or []:
        events.append(
            {
                "id": f"history-{entry['id']}",
                "action": entry["action"],
                "label": entry["action"].replace("_", " "),
                "timestamp": entry["timestamp"],
                "comments": entry.get("comments"),
                "user": entry.get("user"),
            }
        )

    deduped = {}
    for event in events:
        deduped[event["id"]] = event
    return sorted(
        deduped.values(),
        key=lambda item: item.get("timestamp") or "",
        reverse=True,
    )


def _is_active_stage_assignee(stage_id: int, user_id: int, db: Session) -> bool:
    return (
        db.query(TaskStageAssignee)
        .filter(
            TaskStageAssignee.stage_id == stage_id,
            TaskStageAssignee.user_id == user_id,
            TaskStageAssignee.is_active == True,
            TaskStageAssignee.role == WORKFLOW_ASSIGNEE_ROLE,
        )
        .first()
        is not None
    )


def _set_task_workflow_summary_meta(task: Task, current_stage: Optional[TaskStage]) -> None:
    meta = dict(task.metadata_json or {})
    meta[WORKFLOW_SUMMARY_APPROVAL_META_KEY] = bool(current_stage.approval_required) if current_stage else False
    meta[WORKFLOW_SUMMARY_ASSIGNEE_NAMES_META_KEY] = _stage_assignee_names(current_stage)
    task.metadata_json = meta


def _sync_task_workflow_summary(task: Task, db: Session, *, now: Optional[datetime] = None) -> List[TaskStage]:
    now = now or datetime.utcnow()
    stages = _get_task_workflow_stages(task.id, db)
    # BUG-017 (round 7): revoke/cancel/reject leave the stages ACTIVE, and this
    # recomputes the status from the stages - it used to overwrite CANCELLED
    # and reopen a revoked task. A cancelled or rejected task stays that way.
    if task.status in (TaskStatus.CANCELLED, TaskStatus.REJECTED):
        return stages
    meta = dict(task.metadata_json or {})
    final_pending = bool(meta.get(WORKFLOW_FINAL_PENDING_META_KEY))

    revision_stage = next((stage for stage in stages if stage.status == TaskStageStatus.REVISION_REQUESTED.value), None)
    submitted_stage = next((stage for stage in stages if stage.status == TaskStageStatus.SUBMITTED.value), None)
    active_stage = next((stage for stage in stages if stage.status == TaskStageStatus.ACTIVE.value), None)
    current_stage: Optional[TaskStage] = None

    if revision_stage:
        current_stage = revision_stage
        task.workflow_status = TaskWorkflowStatus.REVISION_REQUESTED.value
        task.status = TaskStatus.NEED_IMPROVEMENT
        task.workflow_stage = f"workflow_stage_{revision_stage.stage_order}_revision"
    elif submitted_stage:
        current_stage = submitted_stage
        task.workflow_status = TaskWorkflowStatus.WAITING_APPROVAL.value
        task.status = TaskStatus.SUBMITTED
        task.workflow_stage = f"workflow_stage_{submitted_stage.stage_order}_waiting_approval"
    elif active_stage:
        current_stage = active_stage
        task.workflow_status = TaskWorkflowStatus.ACTIVE.value
        task.status = TaskStatus.IN_PROGRESS if active_stage.started_at else TaskStatus.ASSIGNED
        task.workflow_stage = f"workflow_stage_{active_stage.stage_order}_active"
        if active_stage.started_at and not task.started_at:
            task.started_at = active_stage.started_at
    elif stages and all(stage.status == TaskStageStatus.COMPLETED.value for stage in stages):
        if final_pending:
            current_stage = stages[-1]
            task.workflow_status = TaskWorkflowStatus.WAITING_APPROVAL.value
            task.status = TaskStatus.SUBMITTED
            task.workflow_stage = "workflow_final_waiting_approval"
        else:
            task.workflow_status = TaskWorkflowStatus.COMPLETED.value
            task.status = TaskStatus.COMPLETED
            task.workflow_stage = "workflow_completed"
            task.current_stage_id = None
            task.current_stage_order = None
            task.current_stage_title = None
            task.current_assignee_ids_json = []
            _set_task_workflow_summary_meta(task, None)
            if not task.completed_at:
                task.completed_at = now
            return stages
    else:
        current_stage = stages[0] if stages else None
        task.workflow_status = TaskWorkflowStatus.NOT_STARTED.value if stages else None
        task.status = TaskStatus.PENDING
        task.workflow_stage = "workflow_not_started" if stages else task.workflow_stage

    task.current_stage_id = current_stage.id if current_stage else None
    task.current_stage_order = current_stage.stage_order if current_stage else None
    task.current_stage_title = current_stage.title if current_stage else None
    task.current_assignee_ids_json = _stage_assignee_ids(current_stage)
    _set_task_workflow_summary_meta(task, current_stage)
    if task.workflow_status != TaskWorkflowStatus.COMPLETED.value:
        task.completed_at = None
    return stages


def _activate_next_workflow_stage(task: Task, stages: List[TaskStage], current_stage_id: int, now: datetime) -> Optional[TaskStage]:
    current_index = next((index for index, stage in enumerate(stages) if stage.id == current_stage_id), -1)
    if current_index == -1:
        return None
    if current_index + 1 >= len(stages):
        return None
    next_stage = stages[current_index + 1]
    if next_stage.status == TaskStageStatus.NOT_STARTED.value:
        next_stage.status = TaskStageStatus.ACTIVE.value
        next_stage.updated_at = now
    return next_stage


def _set_stage_current_submission(
    stage: TaskStage,
    payload: TaskActionPayload,
    current_user: User,
    db: Session,
    *,
    now: Optional[datetime] = None,
) -> TaskStageSubmission:
    now = now or datetime.utcnow()
    (
        db.query(TaskStageSubmission)
        .filter(
            TaskStageSubmission.stage_id == stage.id,
            TaskStageSubmission.is_current == True,
        )
        .update({TaskStageSubmission.is_current: False}, synchronize_session=False)
    )
    latest_version = (
        db.query(func.max(TaskStageSubmission.version))
        .filter(TaskStageSubmission.stage_id == stage.id)
        .scalar()
        or 0
    )
    verify_attachments(db, current_user, payload.result_attachments)  # round 9 (SEC-B1-04): only files you uploaded or can already open
    submission = TaskStageSubmission(
        stage_id=stage.id,
        version=latest_version + 1,
        output_text=payload.result_text,
        links_json=[str(x).strip() for x in (payload.result_links or []) if str(x).strip()],
        attachments_json=[
            {
                "filename": item.get("filename"),
                "originalName": item.get("originalName"),
                "relativePath": item.get("relativePath"),
                "path": item.get("path"),
                "url": item.get("url"),
                "mimetype": item.get("mimetype"),
                "size": item.get("size"),
                "storage": item.get("storage"),
            }
            for item in (payload.result_attachments or [])
            if isinstance(item, dict)
        ],
        submitted_by_user_id=current_user.id,
        submitted_at=now,
        is_current=True,
    )
    db.add(submission)
    stage.updated_at = now
    return submission


def _mirror_submission_to_task(task: Task, submission: TaskStageSubmission) -> None:
    meta = dict(task.metadata_json or {})
    task.result_text = submission.output_text
    meta["resultLinks"] = submission.links_json or []
    meta["resultAttachments"] = submission.attachments_json or []
    task.metadata_json = meta


def _serialize_task_stage(
    stage: TaskStage,
    current_submission: Optional[TaskStageSubmission],
    comments: Optional[List[dict]] = None,
    history_entries: Optional[List[dict]] = None,
) -> dict:
    return {
        "id": stage.id,
        "order": stage.stage_order,
        "title": stage.title,
        "description": stage.description,
        "status": stage.status,
        "approvalRequired": bool(stage.approval_required),
        "approvalMode": _normalize_approval_mode(stage.approval_mode),
        "isFinalStage": bool(stage.is_final_stage),
        "startedAt": serialize_utc_datetime(stage.started_at),
        "submittedAt": serialize_utc_datetime(stage.submitted_at),
        "completedAt": serialize_utc_datetime(stage.completed_at),
        "approvedAt": serialize_utc_datetime(stage.approved_at),
        "approvedByUserId": stage.approved_by_user_id,
        "revisionNotes": stage.revision_notes,
        "assignees": [
            {
                "id": assignee.user_id,
                "name": assignee.user.name if assignee.user else "Unknown",
                "department": assignee.user.department if assignee.user else None,
                "role": assignee.role,
                "isPrimary": bool(assignee.is_primary),
                "approvedAt": serialize_utc_datetime(assignee.approved_at),
            }
            for assignee in (stage.assignees or [])
            if assignee.is_active
        ],
        "currentSubmission": {
            "id": current_submission.id,
            "version": current_submission.version,
            "outputText": current_submission.output_text,
            "links": current_submission.links_json or [],
            "attachments": current_submission.attachments_json or [],
            "submittedByUserId": current_submission.submitted_by_user_id,
            "submittedByName": current_submission.submitted_by.name if current_submission.submitted_by else "Unknown",
            "submittedAt": serialize_utc_datetime(current_submission.submitted_at),
        }
        if current_submission
        else None,
        "comments": comments or [],
        "history": history_entries or [],
        "eventLog": _build_stage_event_log(stage, current_submission, history_entries),
    }


def _serialize_task_workflow_stages_for_edit(task: Task) -> List[dict]:
    stages = sorted(
        [stage for stage in (task.stages or []) if stage],
        key=lambda stage: (stage.stage_order or 0, stage.id or 0),
    )
    return [
        {
            "id": stage.id,
            "order": stage.stage_order,
            "title": stage.title,
            "description": stage.description,
            "approvalRequired": bool(stage.approval_required),
            "approvalMode": _normalize_approval_mode(stage.approval_mode),
            "status": stage.status,
            "assigneeIds": [
                assignee.user_id
                for assignee in (stage.assignees or [])
                if assignee.is_active and assignee.role == WORKFLOW_ASSIGNEE_ROLE
            ],
            "approverIds": [
                assignee.user_id
                for assignee in (stage.assignees or [])
                if assignee.is_active and assignee.role == WORKFLOW_APPROVER_ROLE
            ],
            "assignees": [
                {
                    "id": assignee.user_id,
                    "name": assignee.user.name if assignee.user else "Unknown",
                    "department": assignee.user.department if assignee.user else None,
                    "role": assignee.role,
                    "isPrimary": bool(assignee.is_primary),
                }
                for assignee in (stage.assignees or [])
                if assignee.is_active and assignee.role == WORKFLOW_ASSIGNEE_ROLE
            ],
            "approvers": [
                {
                    "id": assignee.user_id,
                    "name": assignee.user.name if assignee.user else "Unknown",
                    "department": assignee.user.department if assignee.user else None,
                }
                for assignee in (stage.assignees or [])
                if assignee.is_active and assignee.role == WORKFLOW_APPROVER_ROLE
            ],
        }
        for stage in stages
    ]


# Shared dependency (utils/session_user.py): only a real auth failure means
# "no user"; pool/Redis errors now reach the 503 handlers instead of
# turning into 401s that log everyone out (CHK-001).
get_current_user_from_session = get_optional_session_user

def _status_filter(value: str) -> TaskStatus:
    """Round 9 (BUG-B2-05): ?status= reached a validate_strings Enum column - a name
    ('SUBMITTED'), 'all' or a typo raised a LookupError 500. Accept the value or the
    name; anything else is a 400."""
    raw = (value or "").strip()
    try:
        return TaskStatus(raw.lower())
    except ValueError:
        pass
    try:
        return TaskStatus[raw.upper()]
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Unknown task status: {raw[:40]}")


def require_rmw_data_access(
    current_user: Optional[User] = Depends(get_current_user_from_session),
) -> User:
    """Gate the RMW Data (Trendings) asset endpoints on the per-user grant.

    Must be a dependency rather than a check inside the handler body: those
    endpoints are wrapped in @cache_response(vary_by_user=False), which
    returns the cached payload before the body ever runs, so a body-level
    check would be skipped on every cache hit - and with one shared cache
    key, the first allowed caller would warm a response that everyone else
    could then read. FastAPI resolves dependencies before invoking the
    wrapper, and de-duplicates get_current_user_from_session within a
    request, so this costs no extra session lookup.
    """
    from services.feature_access_service import FEATURE_RMW_DATA, has_feature_access

    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not has_feature_access(current_user, FEATURE_RMW_DATA):
        raise HTTPException(
            status_code=403,
            detail="You do not have access to RMW Data. Ask an administrator to grant it.",
        )
    return current_user


def add_history(
    db: Session,
    task: Task,
    user_id: int,
    action: str,
    status_to: str,
    comments: Optional[str] = None,
    metadata_json: Optional[dict] = None,
):
    db.add(
        TaskStatusHistory(
            task_id=task.id,
            user_id=user_id,
            status_from=task.status.value if task.status else None,
            status_to=status_to,
            action=action,
            comments=comments,
            metadata_json=metadata_json,
            timestamp=datetime.utcnow(),
        )
    )


def create_notification(
    db: Session,
    task: Task,
    user_id: int,
    event_type: str,
    title: str,
    message: str,
    actor: Optional[User] = None,
    metadata_json: Optional[dict] = None,
):
    meta = dict(metadata_json or {})
    meta.setdefault("taskNumber", task.task_number)
    meta.setdefault("projectId", task.project_id)
    meta.setdefault("taskType", task.task_type)
    if actor:
        actor_roles = ", ".join(sorted(role_set(actor)))
        meta.setdefault("actorName", actor.name)
        meta.setdefault("actorRole", actor_roles)
        meta.setdefault("actorDepartment", actor.department)
    db.add(
        TaskNotification(
            task_id=task.id,
            user_id=user_id,
            event_type=event_type,
            title=title,
            message=message,
            task_number=task.task_number,
            project_id=task.project_id,
            metadata_json=meta,
            created_at=datetime.utcnow(),
        )
    )
    if actor:
        actor_desc = f"{actor.name} ({', '.join(sorted(role_set(actor)))}, {actor.department or 'N/A'})"
        meta.setdefault("actorDescription", actor_desc)

    _enqueue_after_commit(
        db,
        user_id,
        {
            "eventType": event_type,
            "title": title,
            "message": message,
            "taskId": task.id,
            "taskNumber": task.task_number,
            "projectId": task.project_id,
            "metadata": meta,
        },
    )


_PENDING_REALTIME_KEY = "rmw_pending_realtime"


def _enqueue_after_commit(db: Session, user_id: int, payload: dict) -> None:
    """BUG-018: realtime pushes went out BEFORE the transaction committed, so a
    request that then failed and rolled back had already told people about a
    task change that never happened. Buffer them on the session and send them
    only once the commit succeeds; a rollback drops them."""
    pending = db.info.setdefault(_PENDING_REALTIME_KEY, [])
    pending.append((user_id, payload))
    if not db.info.get("rmw_realtime_hooked"):
        db.info["rmw_realtime_hooked"] = True
        sa_event.listen(db, "after_commit", _send_pending_realtime)
        sa_event.listen(db, "after_rollback", _drop_pending_realtime)


def _send_pending_realtime(session) -> None:
    pending = session.info.pop(_PENDING_REALTIME_KEY, [])
    try:
        notification_dispatcher.enqueue_many(pending)  # round 9 (PERF-B2-03): one hand-off, no per-item wait
    except Exception as exc:  # noqa: BLE001 - a push must never fail the request
        print(f"Realtime notification enqueue failed: {exc}")


def _drop_pending_realtime(session) -> None:
    session.info.pop(_PENDING_REALTIME_KEY, None)


def post_system_comment(db: Session, task: Task, user_id: int, comment: str, comment_type: str):
    db.add(
        TaskComment(
            task_id=task.id,
            user_id=user_id,
            comment=comment,
            comment_type=comment_type,
            is_internal=False,
            created_at=datetime.utcnow(),
        )
    )


def mark_seen(db: Session, task_id: int, user_id: int):
    # Round 9 (BUG-B2-06): task_views has no unique (task_id, user_id) - two first
    # opens at once (mark-seen + comments) both inserted. Fold any duplicates here;
    # readers show each person once (_dedupe_views).
    rows = (
        db.query(TaskView)
        .filter(TaskView.task_id == task_id, TaskView.user_id == user_id)
        .order_by(TaskView.id.asc())
        .all()
    )
    if rows:
        rows[0].seen_at = datetime.utcnow()
        for extra in rows[1:]:
            db.delete(extra)
    else:
        db.add(TaskView(task_id=task_id, user_id=user_id, seen_at=datetime.utcnow()))


def _dedupe_views(rows):
    """One (view, user) per (task, person): the latest view wins."""
    latest = {}
    for view, user in rows:
        key = (view.task_id, view.user_id)
        kept = latest.get(key)
        if kept is None or (view.seen_at or datetime.min) > (kept[0].seen_at or datetime.min):
            latest[key] = (view, user)
    return list(latest.values())


def user_is_participant(task_id: int, user_id: int, role: Optional[ParticipantRole], db: Session) -> bool:
    q = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task_id,
        TaskParticipant.user_id == user_id,
        TaskParticipant.is_active == True,
    )
    if role is not None:
        q = q.filter(TaskParticipant.role == role)
    return q.first() is not None


def hod_spoc_in_scope(user: User, task: Task, db: Session) -> bool:
    """Round 9 product rule (user decision 2026-11-29; SEC-B2-01, BUG-B2-12): an
    HOD/SPOC may edit workflow stages and forward only tasks of their OWN
    department (sent to it or coming from it) or tasks they take part in.
    Approving tasks of every department (SEC-034) stays as accepted."""
    department = (getattr(user, "department", None) or "").strip().lower()
    if department and department in {
        (task.to_department or "").strip().lower(),
        (task.from_department or "").strip().lower(),
    }:
        return True
    return user_is_participant(task.id, user.id, None, db)


def ensure_participant(db: Session, task_id: int, user_id: int, role: ParticipantRole):
    p = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task_id,
        TaskParticipant.user_id == user_id,
        TaskParticipant.role == role,
    ).first()
    if p:
        p.is_active = True
        return
    db.add(
        TaskParticipant(
            task_id=task_id,
            user_id=user_id,
            role=role,
            is_read=False,
            is_active=True,
            added_at=datetime.utcnow(),
        )
    )


_PARTICIPATION_PRIORITY = {
    ParticipantRole.ASSIGNEE: 0,
    ParticipantRole.CREATOR: 1,
    ParticipantRole.SPOC: 2,
    ParticipantRole.HOD: 3,
    ParticipantRole.APPROVER: 4,
    ParticipantRole.REVIEWER: 5,
    ParticipantRole.FACULTY: 6,
    ParticipantRole.EMPLOYEE: 7,
    ParticipantRole.OBSERVER: 8,
}


def _select_primary_participation(participations: List[TaskParticipant]) -> Optional[TaskParticipant]:
    if not participations:
        return None
    return min(
        participations,
        key=lambda participation: (
            _PARTICIPATION_PRIORITY.get(participation.role, 999),
            participation.id or 0,
        ),
    )


TASK_DETAIL_EDITABLE_STATUSES = {
    TaskStatus.PENDING,
    TaskStatus.FORWARDED,
    TaskStatus.ASSIGNED,
    TaskStatus.IN_PROGRESS,
    TaskStatus.NEED_IMPROVEMENT,
}


TASK_TERMINAL_STATUSES = {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.REJECTED}


def _ensure_task_not_terminal(task: Task) -> None:
    """BUG-017 (round 7): no stage work on a completed, cancelled or rejected task."""
    if task.status in TASK_TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="This task is closed; its workflow stages can't be changed.")
TASK_HOLD_META_KEY = "hold"
TASK_SUBMISSION_MODE_META_KEY = "submissionMode"
TASK_WORKER_SUBMISSIONS_META_KEY = "workerSubmissions"
TASK_WORKER_PROGRESS_META_KEY = "workerProgress"
TASK_SUBMISSION_MODE_ANY = "any"
TASK_SUBMISSION_MODE_ALL = "all"

# Designated approver(s) for a plain (non-workflow) task - approvalMode
# mirrors submissionMode's any/all shape above, but governs who may approve
# the task once submitted (see can_approve) rather than who must submit it.
# approvalVotes tracks individual votes for "all" mode the same way
# workerSubmissions tracks individual worker submissions above - there is no
# TaskStage to hang per-approver rows off of for a plain task, so this
# lives in metadata_json like every other per-task ad-hoc tracking field
# here, not a new table.
TASK_APPROVAL_MODE_META_KEY = "approvalMode"
TASK_APPROVAL_VOTES_META_KEY = "approvalVotes"


def _normalize_task_submission_mode(value: Optional[str]) -> str:
    normalized = f"{value or ''}".strip().lower().replace("-", "_")
    if normalized in {"all", "all_assignees", "all_workers", "everyone", "every_assignee"}:
        return TASK_SUBMISSION_MODE_ALL
    return TASK_SUBMISSION_MODE_ANY


def _get_task_submission_mode(task: Task) -> str:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    return _normalize_task_submission_mode(meta.get(TASK_SUBMISSION_MODE_META_KEY))


def _normalize_task_approval_mode(value: Optional[str]) -> str:
    return "all" if f"{value or ''}".strip().lower() == "all" else "any"


def _get_task_approval_mode(task: Task) -> str:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    return _normalize_task_approval_mode(meta.get(TASK_APPROVAL_MODE_META_KEY))


def _task_approver_ids(task: Task) -> List[int]:
    ids = task.approver_ids_json if isinstance(task.approver_ids_json, list) else []
    return [int(user_id) for user_id in ids if user_id]


def _effective_required_approver_ids(task: Task) -> Set[int]:
    """Who "require every approver" actually binds for this task: the
    stored designated approvers, plus the creator - even when the creator
    is HOD/admin and so isn't written into approver_ids_json (see
    create_task's auto-add). That's a storage detail, not an exemption from
    a requirement the creator turned on themselves. Used by both
    approve_task (to gate completion) and task serialization (to show
    progress) so the two can never disagree.

    Exception: a creator who is themselves an active assignee (a
    self-assigned task) has no vote path at all - can_approve's
    self_review_delegated rule refuses them because sign-off was
    delegated to the named approver(s). Requiring their vote anyway
    would deadlock the task at SUBMITTED forever, so the creator is
    only folded in when they are not the task's own worker (mirroring
    create_task's storage rule, which likewise only auto-adds the
    creator as an approver when they are not an assignee)."""
    designated = set(_task_approver_ids(task))
    if (
        _get_task_approval_mode(task) == "all"
        and designated
        and not _is_active_assignee(task, task.creator_id)
    ):
        designated = designated | {task.creator_id}
    return designated


def _task_approval_votes(task: Task) -> Set[int]:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    votes = meta.get(TASK_APPROVAL_VOTES_META_KEY)
    return {int(user_id) for user_id in votes if user_id} if isinstance(votes, list) else set()


def _record_task_approval_vote(task: Task, user_id: int) -> Set[int]:
    meta = dict(task.metadata_json or {})
    votes = _task_approval_votes(task)
    votes.add(int(user_id))
    meta[TASK_APPROVAL_VOTES_META_KEY] = sorted(votes)
    task.metadata_json = meta
    return votes


def _clear_task_approval_votes(task: Task) -> None:
    meta = dict(task.metadata_json or {})
    if TASK_APPROVAL_VOTES_META_KEY in meta:
        meta[TASK_APPROVAL_VOTES_META_KEY] = []
        task.metadata_json = meta


def _normalize_result_links(items: Optional[List[str]], strict: bool = True) -> List[str]:
    return _reject_script_links([str(x).strip() for x in (items or []) if str(x).strip()], strict=strict)


def _normalize_result_attachments(items: Optional[List[dict]]) -> List[dict]:
    normalized_attachments = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        normalized_attachments.append(
            {
                "filename": item.get("filename"),
                "originalName": item.get("originalName"),
                "relativePath": item.get("relativePath"),
                "path": item.get("path"),
                "url": strip_script_url(item.get("url")),
                "mimetype": item.get("mimetype"),
                "size": item.get("size"),
                "storage": item.get("storage"),
            }
        )
    return normalized_attachments


def _task_worker_submissions(task: Task) -> dict:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    submissions = meta.get(TASK_WORKER_SUBMISSIONS_META_KEY)
    return submissions if isinstance(submissions, dict) else {}


def _task_worker_progress(task: Task) -> dict:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    progress = meta.get(TASK_WORKER_PROGRESS_META_KEY)
    return progress if isinstance(progress, dict) else {}


def _task_worker_has_submitted(task: Task, user_id: int) -> bool:
    submission = _task_worker_submissions(task).get(str(int(user_id or 0)))
    return isinstance(submission, dict) and f"{submission.get('status') or ''}".lower() == "submitted"


def _task_worker_has_started(task: Task, user_id: int) -> bool:
    progress = _task_worker_progress(task).get(str(int(user_id or 0)))
    return isinstance(progress, dict) and f"{progress.get('status') or ''}".lower() in {"in_progress", "submitted"}


def _is_creator_assignee(
    task: Task,
    user_id: Optional[int],
    db: Session,
    my_participation: Optional[TaskParticipant] = None,
) -> bool:
    if not task or not user_id or int(user_id) != int(task.creator_id or 0):
        return False
    if my_participation is not None:
        return bool(
            my_participation.is_active == True
            and my_participation.role == ParticipantRole.ASSIGNEE
        )
    return user_is_participant(task.id, int(user_id), ParticipantRole.ASSIGNEE, db)


def _record_task_worker_started(task: Task, current_user: User, now: datetime) -> dict:
    meta = dict(task.metadata_json or {})
    progress = dict(meta.get(TASK_WORKER_PROGRESS_META_KEY) or {})
    started = {
        "status": "in_progress",
        "startedByUserId": current_user.id,
        "startedByName": current_user.name,
        "startedByDepartment": current_user.department,
        "startedAt": serialize_utc_datetime(now),
    }
    progress[str(current_user.id)] = started
    meta[TASK_WORKER_PROGRESS_META_KEY] = progress
    task.metadata_json = meta
    return started


def _repair_task_worker_progress_from_history(task: Task, db: Session) -> bool:
    if _is_workflow_task(task) or task.status != TaskStatus.IN_PROGRESS:
        return False
    meta = dict(task.metadata_json or {})
    progress = dict(meta.get(TASK_WORKER_PROGRESS_META_KEY) or {})
    if progress:
        return False

    started_rows = (
        db.query(TaskStatusHistory, User)
        .outerjoin(User, User.id == TaskStatusHistory.user_id)
        .filter(
            TaskStatusHistory.task_id == task.id,
            TaskStatusHistory.action.in_(["started", "start", "start_work", "work_started"]),
            TaskStatusHistory.user_id.isnot(None),
        )
        .order_by(TaskStatusHistory.timestamp.asc())
        .all()
    )
    if not started_rows:
        return False

    for history, user in started_rows:
        user_id = int(history.user_id or 0)
        if not user_id:
            continue
        progress[str(user_id)] = {
            "status": "in_progress",
            "startedByUserId": user_id,
            "startedByName": user.name if user else "Unknown",
            "startedByDepartment": user.department if user else None,
            "startedAt": serialize_utc_datetime(history.timestamp),
        }

    if not progress:
        return False
    meta[TASK_WORKER_PROGRESS_META_KEY] = progress
    task.metadata_json = meta
    return True


def _record_task_worker_submission(
    task: Task,
    current_user: User,
    payload: TaskActionPayload,
    now: datetime,
    *,
    sync_global_result: bool = True,
) -> dict:
    meta = dict(task.metadata_json or {})
    submissions = dict(meta.get(TASK_WORKER_SUBMISSIONS_META_KEY) or {})
    links = _normalize_result_links(payload.result_links)
    attachments = _normalize_result_attachments(payload.result_attachments)
    submission = {
        "status": "submitted",
        "outputText": payload.result_text,
        "links": links,
        "attachments": attachments,
        "submittedByUserId": current_user.id,
        "submittedByName": current_user.name,
        "submittedByDepartment": current_user.department,
        "submittedAt": serialize_utc_datetime(now),
    }
    submissions[str(current_user.id)] = submission
    progress = dict(meta.get(TASK_WORKER_PROGRESS_META_KEY) or {})
    existing_progress = progress.get(str(current_user.id)) if isinstance(progress.get(str(current_user.id)), dict) else {}
    progress[str(current_user.id)] = {
        **existing_progress,
        "status": "submitted",
        "submittedAt": serialize_utc_datetime(now),
    }
    meta[TASK_WORKER_SUBMISSIONS_META_KEY] = submissions
    meta[TASK_WORKER_PROGRESS_META_KEY] = progress
    meta["lastWorkerSubmission"] = submission
    task.metadata_json = meta
    if sync_global_result:
        meta["resultLinks"] = links
        meta["resultAttachments"] = attachments
        task.metadata_json = meta
        task.result_text = payload.result_text
    task.result_version = (task.result_version or 0) + 1
    return submission


def _build_worker_submission_summary(
    task: Task,
    assigned_to: List[dict],
    current_user: Optional[User] = None,
) -> dict:
    submissions = _task_worker_submissions(task)
    progress_by_user = _task_worker_progress(task)
    workers = []
    viewer_user_id = current_user.id if current_user else None
    viewer_submitted = False
    viewer_started = False
    viewer_submission = None
    for worker in assigned_to or []:
        user_id = worker.get("id")
        submission = submissions.get(str(int(user_id or 0))) if user_id else None
        progress = progress_by_user.get(str(int(user_id or 0))) if user_id else None
        is_submitted = isinstance(submission, dict) and submission.get("status") == "submitted"
        has_started = bool(
            is_submitted
            or (isinstance(progress, dict) and f"{progress.get('status') or ''}".lower() in {"in_progress", "submitted"})
        )
        status = "submitted" if is_submitted else ("in_progress" if has_started else "pending")
        if viewer_user_id and user_id and int(user_id) == int(viewer_user_id):
            viewer_submitted = bool(is_submitted)
            viewer_started = bool(has_started)
            viewer_submission = submission if is_submitted else None
        workers.append(
            {
                "id": user_id,
                "name": worker.get("name") or "Unknown",
                "department": worker.get("department"),
                "role": worker.get("role"),
                "status": status,
                "submitted": bool(is_submitted),
                "started": bool(has_started),
                "startedAt": progress.get("startedAt") if isinstance(progress, dict) else None,
                "submittedAt": submission.get("submittedAt") if is_submitted else None,
                "submission": submission if is_submitted else None,
            }
        )
    submitted_count = sum(1 for worker in workers if worker["submitted"])
    submission_mode = _get_task_submission_mode(task)
    required_count = len(workers) if submission_mode == TASK_SUBMISSION_MODE_ALL else min(1, len(workers))
    is_complete = submitted_count >= required_count if workers else bool(task.submitted_at)
    if submission_mode == TASK_SUBMISSION_MODE_ANY and task.submitted_at:
        is_complete = True
    return {
        "mode": submission_mode,
        "total": len(workers),
        "submitted": submitted_count,
        "pending": max(0, len(workers) - submitted_count),
        "required": required_count,
        "viewerStarted": viewer_started,
        "viewerSubmitted": viewer_submitted,
        "viewerSubmission": viewer_submission,
        "workers": workers,
        "complete": is_complete,
    }


def _parse_task_hold_until(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid hold-until datetime")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _task_hold_info(task: Task, *, now: Optional[datetime] = None) -> dict:
    hold = {}
    if isinstance(task.metadata_json, dict):
        raw_hold = task.metadata_json.get(TASK_HOLD_META_KEY)
        if isinstance(raw_hold, dict):
            hold = raw_hold
    hold_until = _parse_task_hold_until(hold.get("until"))
    current_time = now or datetime.utcnow()
    active = bool(hold.get("active")) and not (hold_until and hold_until <= current_time)
    return {
        "active": active,
        "heldById": hold.get("heldById"),
        "heldBy": hold.get("heldBy"),
        "heldAt": hold.get("heldAt"),
        "until": serialize_utc_datetime(hold_until) if hold_until else None,
        "reason": hold.get("reason"),
        "autoExpired": bool(hold.get("active")) and bool(hold_until and hold_until <= current_time),
        "unheldAt": hold.get("unheldAt"),
        "unheldBy": hold.get("unheldBy"),
    }


def is_task_hold_active(task: Task, *, now: Optional[datetime] = None) -> bool:
    return bool(_task_hold_info(task, now=now).get("active"))


def can_hold_task(user: User, task: Task) -> bool:
    return bool(
        user
        and user.id == task.creator_id
        and task.status not in TASK_TERMINAL_STATUSES
        and not is_task_hold_active(task)
    )


def can_unhold_task(user: User, task: Task) -> bool:
    return bool(
        user
        and user.id == task.creator_id
        and task.status not in TASK_TERMINAL_STATUSES
        and is_task_hold_active(task)
    )


def ensure_task_not_held(task: Task) -> None:
    if is_task_hold_active(task):
        raise HTTPException(status_code=400, detail="Task is currently on hold")


def can_edit_task_details(user: User, task: Task) -> bool:
    return bool(
        user
        and user.id == task.creator_id
        and not task.task_edit_locked
        and task.status in TASK_DETAIL_EDITABLE_STATUSES
    )


def can_revoke_task(user: User, task: Task) -> bool:
    return bool(
        user
        and user.id == task.creator_id
        and task.status not in TASK_TERMINAL_STATUSES
    )


def compute_available_actions(
    task: Task,
    user: User,
    db: Session,
    my_participation: Optional[TaskParticipant] = None,
) -> List[str]:
    if task.status == TaskStatus.CANCELLED:
        return []

    is_creator = user.id == task.creator_id
    is_held = is_task_hold_active(task)

    if _is_workflow_task(task):
        actions = ["chat"]
        current_assignee_ids = {
            int(user_id)
            for user_id in (task.current_assignee_ids_json or [])
            if f"{user_id}".strip().isdigit()
        }
        is_current_stage_assignee = user.id in current_assignee_ids
        workflow_status = (task.workflow_status or "").strip().lower()

        if is_held:
            if can_unhold_task(user, task):
                actions.append("unhold_task")
        elif can_hold_task(user, task):
            actions.append("hold_task")

        if not is_held and is_current_stage_assignee and workflow_status in {
            TaskWorkflowStatus.ACTIVE.value,
            TaskWorkflowStatus.REVISION_REQUESTED.value,
        }:
            if task.status in {TaskStatus.ASSIGNED, TaskStatus.PENDING, TaskStatus.NEED_IMPROVEMENT}:
                actions.append("start")
            if task.status == TaskStatus.IN_PROGRESS:
                actions.append("submit")

        if not is_held and can_approve(user, task) and (
            workflow_status == TaskWorkflowStatus.WAITING_APPROVAL.value
            or _workflow_submission_needs_repair(task)
        ):
            actions.extend(["approve", "need_improvement"])

        if _can_withdraw_improvement(task, user):
            actions.append("withdraw_improvement")

        if can_revoke_task(user, task):
            actions.append("revoke_task")
        if can_edit_task_details(user, task):
            actions.append("edit_task")

        deduped = []
        for action in actions:
            if action not in deduped:
                deduped.append(action)
        return deduped

    roles = role_set(user)
    actions = ["chat"]
    if my_participation is not None:
        is_assignee = (
            my_participation.is_active == True
            and my_participation.role == ParticipantRole.ASSIGNEE
        )
    else:
        is_assignee = user_is_participant(task.id, user.id, ParticipantRole.ASSIGNEE, db)
    is_creator_assignee = _is_creator_assignee(task, user.id, db, my_participation=my_participation)

    if is_held:
        if can_unhold_task(user, task):
            actions.append("unhold_task")
    elif can_hold_task(user, task):
        actions.append("hold_task")

    if not is_held and has_any_role(user, {"hod", "super_admin"}):
        # Round 9: same rule as forward_task - an HOD only forwards own-department tasks.
        may_forward_here = has_any_role(user, {"super_admin"}) or hod_spoc_in_scope(user, task, db)
        if task.status in {TaskStatus.SUBMITTED, TaskStatus.UNDER_REVIEW}:
            # Gated through can_approve so an HOD/super_admin who is also
            # this task's assignee - and so would be signing off on their
            # own submitted work - doesn't get the button when a different
            # approver was specifically named for it (see can_approve's
            # self_review_delegated check).
            if can_approve(user, task):
                actions.extend(["approve", "need_improvement"])
            if may_forward_here:
                actions.append("forward")
        elif task.status == TaskStatus.APPROVED and may_forward_here:
            actions.append("forward")
        if can_assign(user, task):
            actions.append("assign")

    if not is_held and "spoc" in roles and user.department == task.to_department:
        if task.status in {TaskStatus.SUBMITTED, TaskStatus.UNDER_REVIEW}:
            if can_approve(user, task):
                actions.extend(["approve", "need_improvement"])
            actions.append("forward")
        elif task.status == TaskStatus.APPROVED:
            actions.append("forward")

    # A plain task's designated approver(s) who aren't otherwise covered by
    # the creator/HOD/SPOC branches above (e.g. an approver named who holds
    # none of those roles) still need the button to actually approve.
    if not is_held and user.id in _task_approver_ids(task) and can_approve(user, task):
        actions.extend(["approve", "need_improvement"])

    if not is_held and is_assignee:
        if task.status in {TaskStatus.PENDING, TaskStatus.FORWARDED, TaskStatus.ASSIGNED, TaskStatus.NEED_IMPROVEMENT}:
            actions.append("start")
        if task.status == TaskStatus.IN_PROGRESS:
            if not _task_worker_has_started(task, user.id):
                actions.append("start")
            elif _task_worker_has_submitted(task, user.id):
                actions.append("edit_submit")
            elif _get_task_submission_mode(task) != TASK_SUBMISSION_MODE_ALL or not _task_worker_has_submitted(task, user.id):
                actions.append("submit")
        if (
            task.status == TaskStatus.SUBMITTED
            and _task_worker_has_submitted(task, user.id)
            and (
                not task.submitted_by
                or int(task.submitted_by) == int(user.id)
                or is_creator_assignee
            )
        ):
            actions.append("edit_submit")
        if task.status == TaskStatus.NEED_IMPROVEMENT:
            actions.append("edit_result")

    # Only the reviewer who asked for the improvement, and only while the
    # employee hasn't acted on it yet (see _improvement_withdrawal_block_reason).
    if _can_withdraw_improvement(task, user):
        actions.append("withdraw_improvement")

    if is_creator:
        if can_revoke_task(user, task):
            actions.append("revoke_task")
        if can_edit_task_details(user, task):
            actions.append("edit_task")
        # Gated through can_approve (not a bare status check) so a creator
        # who self-assigned and named a designated approver doesn't still
        # get shown an Approve/Need Improvement button that the actual
        # permission check (can_approve) would then 403 on.
        if not is_held and task.status in {TaskStatus.SUBMITTED, TaskStatus.APPROVED} and can_approve(user, task):
            actions.extend(["approve", "need_improvement"])

    # Once someone has cast their vote in an in-progress "require all"
    # round, their part is done - hide Approve/Need Improvement so they
    # aren't shown a button that would just silently re-record the same
    # vote. This overrides every branch above, including super_admin's
    # unconditional access, since a blanket role override otherwise leaves
    # the button visible even after that specific person has already acted.
    if not _is_workflow_task(task):
        required_approver_ids = _effective_required_approver_ids(task)
        already_voted = (
            len(required_approver_ids) > 1
            and user.id in required_approver_ids
            and user.id in _task_approval_votes(task)
        )
        if already_voted:
            actions = [action for action in actions if action not in {"approve", "need_improvement"}]

    deduped = []
    for action in actions:
        if action not in deduped:
            deduped.append(action)
    return deduped


def _task_list_loader_options():
    return (
        load_only(
            Task.id,
            Task.task_number,
            Task.task_id_project_hex,
            Task.task_id_customer_hex,
            Task.project_id,
            Task.project_id_raw,
            Task.project_id_hex,
            Task.title,
            Task.description,
            Task.project_name,
            Task.task_type,
            Task.task_tag,
            Task.priority,
            Task.creator_id,
            Task.from_department,
            Task.to_department,
            Task.status,
            Task.workflow_stage,
            Task.workflow_enabled,
            Task.workflow_status,
            Task.current_stage_id,
            Task.current_stage_order,
            Task.current_stage_title,
            Task.final_approval_required,
            Task.current_assignee_ids_json,
            Task.deadline,
            Task.created_at,
            Task.updated_at,
            Task.started_at,
            Task.completed_at,
            Task.submitted_at,
            Task.submitted_by,
            Task.metadata_json,
            Task.task_version,
            Task.result_version,
            Task.result_text,
            Task.task_edit_locked,
            Task.result_edit_locked,
            Task.is_deleted,
        ),
        joinedload(Task.creator).load_only(User.id, User.name, User.department),
        selectinload(Task.participants)
        .load_only(
            TaskParticipant.id,
            TaskParticipant.task_id,
            TaskParticipant.user_id,
            TaskParticipant.role,
            TaskParticipant.is_read,
            TaskParticipant.is_active,
        )
        .joinedload(TaskParticipant.user)
        .load_only(User.id, User.name, User.department),
    )


def _workflow_task_loader_options():
    return (
        load_only(
            Task.id,
            Task.task_number,
            Task.title,
            Task.project_name,
            Task.priority,
            Task.creator_id,
            Task.status,
            Task.workflow_stage,
            Task.workflow_enabled,
            Task.workflow_status,
            Task.current_stage_id,
            Task.current_stage_order,
            Task.current_stage_title,
            Task.final_approval_required,
            Task.current_assignee_ids_json,
            Task.deadline,
            Task.created_at,
            Task.updated_at,
            Task.metadata_json,
            Task.result_text,
            Task.task_edit_locked,
            Task.result_edit_locked,
        ),
        joinedload(Task.creator).load_only(User.id, User.name, User.department),
    )


def serialize_task(task: Task, db: Session, current_user: Optional[User] = None) -> dict:
    return serialize_task_with_context(task, db, current_user=current_user, context=None)


def _serialize_task_list_base(task: Task) -> dict:
    hold_info = _task_hold_info(task)
    return {
        "id": task.id,
        "taskNumber": task.task_number,
        "taskIdProjectHex": task.task_id_project_hex,
        "taskIdCustomerHex": task.task_id_customer_hex,
        "projectId": task.project_id,
        "projectIdRaw": task.project_id_raw,
        "projectIdHex": task.project_id_hex,
        "title": task.title,
        "description": task.description,
        "projectName": task.project_name,
        "taskType": task.task_type,
        "taskTag": task.task_tag,
        "priority": task.priority.value if task.priority else None,
        "creatorId": task.creator_id,
        "fromDepartment": task.from_department,
        "toDepartment": task.to_department,
        "status": task.status.value if task.status else None,
        "workflowStage": task.workflow_stage,
        "workflowEnabled": _is_workflow_task(task),
        "workflowStatus": task.workflow_status,
        "currentStageId": task.current_stage_id,
        "currentStageOrder": task.current_stage_order,
        "currentStageTitle": task.current_stage_title,
        "finalApprovalRequired": bool(task.final_approval_required),
        "deadline": serialize_utc_datetime(task.deadline),
        "createdAt": serialize_utc_datetime(task.created_at),
        "updatedAt": serialize_utc_datetime(task.updated_at),
        "startedAt": serialize_utc_datetime(task.started_at),
        "completedAt": serialize_utc_datetime(task.completed_at),
        "submittedAt": serialize_utc_datetime(task.submitted_at),
        "submittedBy": task.submitted_by,
        "taskVersion": task.task_version,
        "resultVersion": task.result_version,
        "resultText": task.result_text,
        "taskEditLocked": bool(task.task_edit_locked),
        "resultEditLocked": bool(task.result_edit_locked),
        "isHeld": bool(hold_info.get("active")),
        "holdInfo": hold_info,
        "isDeleted": task.is_deleted,
    }


def _serialize_task_workflow_summary(task: Task) -> dict:
    meta = task.metadata_json or {}
    creator = task.creator if "creator" not in inspect(task).unloaded else None
    hold_info = _task_hold_info(task)
    return {
        "id": task.id,
        "taskNumber": task.task_number,
        "title": task.title,
        "projectName": task.project_name,
        "priority": task.priority.value if task.priority else None,
        "status": task.status.value if task.status else None,
        "workflowStage": task.workflow_stage,
        "workflowEnabled": _is_workflow_task(task),
        "workflowStatus": task.workflow_status,
        "currentStageId": task.current_stage_id,
        "currentStageOrder": task.current_stage_order,
        "currentStageTitle": task.current_stage_title,
        "finalApprovalRequired": bool(task.final_approval_required),
        "deadline": serialize_utc_datetime(task.deadline),
        "createdAt": serialize_utc_datetime(task.created_at),
        "updatedAt": serialize_utc_datetime(task.updated_at),
        "resultText": task.result_text,
        "customerName": meta.get("customerName"),
        "reference": meta.get("reference"),
        "currentStageAssigneeIds": task.current_assignee_ids_json or [],
        "currentStageApprovalRequired": bool(meta.get(WORKFLOW_SUMMARY_APPROVAL_META_KEY)),
        "currentStageAssigneeNames": meta.get(WORKFLOW_SUMMARY_ASSIGNEE_NAMES_META_KEY, []),
        "isHeld": bool(hold_info.get("active")),
        "holdInfo": hold_info,
        "creator": {
            "id": creator.id if creator else task.creator_id,
            "name": creator.name if creator else "Unknown",
            "department": creator.department if creator else None,
        },
    }


def build_task_serialization_context(
    tasks: List[Task],
    db: Session,
    current_user: Optional[User] = None,
    *,
    include_comment_counts: bool = True,
    include_forward_history: bool = True,
    include_seen_by: bool = True,
) -> dict:
    task_ids = [task.id for task in tasks]
    if not task_ids:
        return {
            "creators": {},
            "participants_by_task": {},
            "comment_counts": {},
            "forwards_by_task": {},
            "user_lookup": {},
            "seen_by_by_task": {},
            "my_participation_by_task": {},
            "viewer_workflow_stage_by_task": {},
        }

    creators = {}
    creator_ids = set()
    for task in tasks:
        if "creator" not in inspect(task).unloaded:
            if task.creator:
                creators[task.creator.id] = task.creator
        elif task.creator_id:
            creator_ids.add(task.creator_id)

    if creator_ids:
        creators.update(
            {
                user.id: user
                for user in db.query(User).options(defer(User.avatar))
                .options(load_only(User.id, User.name, User.department))
                .filter(User.id.in_(creator_ids))
                .all()
            }
        )

    participants_by_task = defaultdict(list)
    user_lookup = dict(creators)
    missing_participant_task_ids = []
    for task in tasks:
        if "participants" in inspect(task).unloaded:
            missing_participant_task_ids.append(task.id)
            continue
        for participant in task.participants or []:
            if not participant.is_active:
                continue
            participant_user = None
            if "user" not in inspect(participant).unloaded:
                participant_user = participant.user
            participants_by_task[participant.task_id].append((participant, participant_user))
            if participant_user:
                user_lookup[participant_user.id] = participant_user

    if missing_participant_task_ids:
        participant_rows = (
            db.query(TaskParticipant, User)
            .join(User, User.id == TaskParticipant.user_id)
            .filter(
                TaskParticipant.task_id.in_(missing_participant_task_ids),
                TaskParticipant.is_active == True,
            )
            .all()
        )
        for participant, user in participant_rows:
            participants_by_task[participant.task_id].append((participant, user))
            user_lookup[user.id] = user

    comment_counts = {}
    if include_comment_counts:
        comment_counts = {
            task_id: count
            for task_id, count in (
                db.query(TaskComment.task_id, func.count(TaskComment.id))
                .filter(TaskComment.task_id.in_(task_ids))
                .group_by(TaskComment.task_id)
                .all()
            )
        }

    forward_rows = []
    if include_forward_history:
        forward_rows = (
            db.query(TaskForward)
            .options(
                load_only(
                    TaskForward.id,
                    TaskForward.task_id,
                    TaskForward.from_user_id,
                    TaskForward.to_user_id,
                    TaskForward.from_department,
                    TaskForward.to_department,
                    TaskForward.reason,
                    TaskForward.created_at,
                )
            )
            .filter(TaskForward.task_id.in_(task_ids))
            .order_by(TaskForward.task_id.asc(), TaskForward.created_at.asc(), TaskForward.id.asc())
            .all()
        )
    forwards_by_task = defaultdict(list)
    forward_user_ids = set()
    for forward in forward_rows:
        forwards_by_task[forward.task_id].append(forward)
        if forward.from_user_id:
            forward_user_ids.add(forward.from_user_id)
        if forward.to_user_id:
            forward_user_ids.add(forward.to_user_id)

    missing_user_ids = [user_id for user_id in forward_user_ids if user_id not in user_lookup]
    if include_forward_history and missing_user_ids:
        for user in (
            db.query(User).options(defer(User.avatar))
            .options(load_only(User.id, User.name, User.department))
            .filter(User.id.in_(missing_user_ids))
            .all()
        ):
            user_lookup[user.id] = user

    seen_by_rows = []
    if include_seen_by:
        try:
            seen_by_rows = _dedupe_views(
                db.query(TaskView, User)
                .join(User, User.id == TaskView.user_id)
                .filter(TaskView.task_id.in_(task_ids))
                .all()
            )
        except SQLAlchemyError:
            seen_by_rows = []

    seen_by_by_task = defaultdict(list)
    for view, user in seen_by_rows:
        seen_by_by_task[view.task_id].append((view, user))
        user_lookup[user.id] = user

    my_participation_by_task = {}
    viewer_workflow_stage_by_task = {}
    if current_user:
        for task_id, participants in participants_by_task.items():
            current_user_participations = []
            for participation, _participant_user in participants:
                if participation.user_id == current_user.id:
                    current_user_participations.append(participation)
            primary_participation = _select_primary_participation(current_user_participations)
            if primary_participation:
                my_participation_by_task[task_id] = primary_participation

        workflow_task_ids = [
            task.id
            for task in tasks
            if task.creator_id != current_user.id and _is_workflow_task(task)
        ]
        if workflow_task_ids:
            workflow_stage_rows = (
                db.query(TaskStage, TaskStageSubmission)
                .join(
                    TaskStageAssignee,
                    and_(
                        TaskStageAssignee.stage_id == TaskStage.id,
                        TaskStageAssignee.user_id == current_user.id,
                        TaskStageAssignee.is_active == True,
                        TaskStageAssignee.role == WORKFLOW_ASSIGNEE_ROLE,
                    ),
                )
                .outerjoin(
                    TaskStageSubmission,
                    and_(
                        TaskStageSubmission.stage_id == TaskStage.id,
                        TaskStageSubmission.is_current == True,
                    ),
                )
                .filter(TaskStage.task_id.in_(workflow_task_ids))
                .order_by(TaskStage.task_id.asc(), TaskStage.stage_order.asc(), TaskStage.id.asc())
                .all()
            )
            workflow_rows_by_task = defaultdict(list)
            for stage, current_submission in workflow_stage_rows:
                workflow_rows_by_task[stage.task_id].append((stage, current_submission))
            viewer_workflow_stage_by_task = {
                task_id: stage_view
                for task_id, rows in workflow_rows_by_task.items()
                for stage_view in [_select_workflow_stage_view(rows)]
                if stage_view
            }

    return {
        "creators": creators,
        "participants_by_task": participants_by_task,
        "comment_counts": comment_counts,
        "forwards_by_task": forwards_by_task,
        "user_lookup": user_lookup,
        "seen_by_by_task": seen_by_by_task,
        "my_participation_by_task": my_participation_by_task,
        "viewer_workflow_stage_by_task": viewer_workflow_stage_by_task,
    }


def serialize_task_with_context(
    task: Task,
    db: Session,
    current_user: Optional[User] = None,
    context: Optional[dict] = None,
) -> dict:
    has_context = context is not None
    _repair_task_worker_progress_from_history(task, db)
    task_dict = _serialize_task_list_base(task)
    meta = task.metadata_json or {}
    task_dict["customerName"] = meta.get("customerName")
    task_dict["reference"] = meta.get("reference")
    task_dict["lastApproverName"] = meta.get("lastApproverName")
    task_dict["lastApproverRole"] = meta.get("lastApproverRole")
    task_dict["links"] = meta.get("links", [])
    task_dict["attachments"] = meta.get("attachments", [])
    task_dict["resultText"] = task.result_text
    task_dict["resultLinks"] = meta.get("resultLinks", [])
    task_dict["resultAttachments"] = meta.get("resultAttachments", [])
    task_dict["submissionMode"] = _get_task_submission_mode(task)
    task_dict["approverIds"] = _task_approver_ids(task)
    task_dict["approvalMode"] = _get_task_approval_mode(task)
    task_dict["approvalVotes"] = sorted(_task_approval_votes(task))
    task_dict["revocation"] = meta.get("revocation")
    task_dict["currentStageAssigneeIds"] = task.current_assignee_ids_json or []
    task_dict["currentStageApprovalRequired"] = bool(meta.get(WORKFLOW_SUMMARY_APPROVAL_META_KEY))
    task_dict["currentStageAssigneeNames"] = meta.get(WORKFLOW_SUMMARY_ASSIGNEE_NAMES_META_KEY, [])
    task_dict["workflowStages"] = _serialize_task_workflow_stages_for_edit(task) if _is_workflow_task(task) else []
    creators = (context or {}).get("creators") or {}
    creator = creators.get(task.creator_id)
    if creator is None and "creator" not in inspect(task).unloaded:
        creator = task.creator
    if creator is None:
        creator = db.query(User).filter(User.id == task.creator_id).first()
    task_dict["creator"] = {
        "id": creator.id if creator else None,
        "name": creator.name if creator else "Unknown",
        "department": creator.department if creator else None,
    }

    participants_by_task = (context or {}).get("participants_by_task") or {}
    participants = participants_by_task.get(task.id, []) if has_context else None
    if not has_context:
        if "participants" not in inspect(task).unloaded:
            participants = []
            for participant in task.participants or []:
                if not participant.is_active:
                    continue
                participant_user = participant.user if "user" not in inspect(participant).unloaded else None
                participants.append((participant, participant_user))
        else:
            participants = db.query(TaskParticipant).join(User, User.id == TaskParticipant.user_id).filter(
                TaskParticipant.task_id == task.id,
                TaskParticipant.is_active == True,
            ).all()
    assigned_to = []
    approvers = []
    for participant_row in participants:
        participant = participant_row if isinstance(participant_row, TaskParticipant) else participant_row[0]
        participant_user = None
        if isinstance(participant_row, TaskParticipant):
            participant_user = participant.user
        else:
            participant_user = participant_row[1]
        if not participant_user:
            continue
        if participant.role == ParticipantRole.APPROVER:
            approvers.append(
                {
                    "id": participant_user.id,
                    "name": participant_user.name,
                    "department": participant_user.department,
                }
            )
        if participant.role != ParticipantRole.ASSIGNEE:
            continue
        assigned_to.append(
            {
                "id": participant_user.id,
                "name": participant_user.name,
                "department": participant_user.department,
                "role": participant.role.value,
            }
        )
    task_dict["assignedTo"] = assigned_to
    # Resolved names for the plain-task designated approvers (approverIds
    # above is bare ids for permission checks) - lets the edit form show
    # existing approvers by name before any department gets browsed.
    task_dict["approvers"] = approvers
    # Who "require every approver" actually binds (see
    # _effective_required_approver_ids) with each one's vote status, so the
    # UI can show "Approved by X - waiting on Y" instead of just "Submitted"
    # while a multi-approver "all" vote is in progress. Includes the
    # creator even when they're HOD/admin and so aren't a TaskParticipant
    # APPROVER row.
    required_approver_ids = _effective_required_approver_ids(task) if not _is_workflow_task(task) else set()
    if len(required_approver_ids) > 1:
        approver_name_by_id = {approver["id"]: approver["name"] for approver in approvers}
        if creator and creator.id in required_approver_ids:
            approver_name_by_id.setdefault(creator.id, creator.name)
        voted_ids = _task_approval_votes(task)
        task_dict["requiredApprovers"] = [
            {
                "id": approver_id,
                "name": approver_name_by_id.get(approver_id, f"User #{approver_id}"),
                "approved": approver_id in voted_ids,
            }
            for approver_id in sorted(required_approver_ids)
        ]
    else:
        task_dict["requiredApprovers"] = []
    task_dict["workerSubmissions"] = _build_worker_submission_summary(task, assigned_to, current_user)

    comment_counts = (context or {}).get("comment_counts") or {}
    comments_count = comment_counts.get(task.id, 0) if has_context else None
    if not has_context:
        comments_count = db.query(TaskComment).filter(TaskComment.task_id == task.id).count()

    forwards_by_task = (context or {}).get("forwards_by_task") or {}
    forwards = forwards_by_task.get(task.id, []) if has_context else None
    if not has_context:
        forwards = (
            db.query(TaskForward)
            .filter(TaskForward.task_id == task.id)
            .order_by(TaskForward.created_at.asc())
            .all()
        )
    forward_history = []
    user_lookup = (context or {}).get("user_lookup") or {}
    for fwd in forwards:
        from_user = user_lookup.get(fwd.from_user_id)
        to_user = user_lookup.get(fwd.to_user_id) if fwd.to_user_id else None
        if from_user is None and fwd.from_user_id:
            from_user = db.query(User).filter(User.id == fwd.from_user_id).first()
        if to_user is None and fwd.to_user_id:
            to_user = db.query(User).filter(User.id == fwd.to_user_id).first()
        forward_history.append(
            {
                "id": fwd.id,
                "fromUser": from_user.name if from_user else "Unknown",
                "toUser": to_user.name if to_user else None,
                "fromDepartment": fwd.from_department,
                "toDepartment": fwd.to_department,
                "reason": fwd.reason,
                "createdAt": serialize_utc_datetime(fwd.created_at),
            }
        )
    seen_by_by_task = (context or {}).get("seen_by_by_task") or {}
    seen_by_rows = seen_by_by_task.get(task.id, []) if has_context else None
    if not has_context:
        try:
            seen_by_rows = _dedupe_views(
                db.query(TaskView, User)
                .join(User, User.id == TaskView.user_id)
                .filter(TaskView.task_id == task.id)
                .all()
            )
        except SQLAlchemyError:
            # Backward compatibility if migration has not run yet.
            seen_by_rows = []
    task_dict["chatCount"] = comments_count
    task_dict["forwardHistory"] = forward_history
    task_dict["lastForwardedBy"] = forward_history[-1]["fromUser"] if forward_history else None
    task_dict["editCount"] = max(0, (task.task_version or 1) - 1)
    task_dict["seenBy"] = [
        {
            "id": user.id,
            "name": user.name,
            "department": user.department,
            "seenAt": serialize_utc_datetime(view.seen_at),
        }
        for view, user in seen_by_rows
    ]

    if current_user:
        current_user_has_seen = any(
            user.id == current_user.id
            for _view, user in (seen_by_rows or [])
        )
        my_participation_by_task = (context or {}).get("my_participation_by_task") or {}
        my_participation = my_participation_by_task.get(task.id) if has_context else None
        if not has_context:
            my_participation_rows = db.query(TaskParticipant).filter(
                TaskParticipant.task_id == task.id,
                TaskParticipant.user_id == current_user.id,
                TaskParticipant.is_active == True,
            ).all()
            my_participation = _select_primary_participation(my_participation_rows)
        task_dict["isRead"] = bool((my_participation and my_participation.is_read) or current_user_has_seen)
        task_dict["myRole"] = my_participation.role.value if my_participation else "creator"
        task_dict["availableActions"] = compute_available_actions(
            task,
            current_user,
            db,
            my_participation=my_participation,
        )
        task_dict["isCreator"] = current_user.id == task.creator_id
        task_dict["canEditTask"] = can_edit_task_details(current_user, task)
        task_dict["canRevokeTask"] = can_revoke_task(current_user, task)
        task_dict["canHoldTask"] = can_hold_task(current_user, task)
        task_dict["canUnholdTask"] = can_unhold_task(current_user, task)
        task_dict["mySystemRoles"] = sorted(list(role_set(current_user)))

        viewer_workflow_stage_by_task = (context or {}).get("viewer_workflow_stage_by_task") or {}
        viewer_workflow_stage = viewer_workflow_stage_by_task.get(task.id) if has_context else None
        if viewer_workflow_stage is None and not has_context and _is_workflow_task(task):
            viewer_workflow_stage = _get_viewer_workflow_stage_view(task, current_user, db)
        if viewer_workflow_stage and task.status not in {
            TaskStatus.COMPLETED,
            TaskStatus.CANCELLED,
            TaskStatus.REJECTED,
        }:
            task_dict["globalStatus"] = task_dict.get("status")
            task_dict["status"] = viewer_workflow_stage["status"]
            task_dict["viewerWorkflowStage"] = viewer_workflow_stage
            if viewer_workflow_stage.get("submittedAt"):
                task_dict["submittedAt"] = viewer_workflow_stage["submittedAt"]
            if viewer_workflow_stage.get("submittedBy") is not None:
                task_dict["submittedBy"] = viewer_workflow_stage["submittedBy"]

    return task_dict


def serialize_task_list(
    tasks: List[Task],
    db: Session,
    current_user: Optional[User] = None,
    **context_options,
) -> List[dict]:
    context = build_task_serialization_context(tasks, db, current_user=current_user, **context_options)
    return [
        serialize_task_with_context(task, db, current_user=current_user, context=context)
        for task in tasks
    ]


ASSET_MEDIA_TYPES = {"all", "text", "image", "video", "music", "link", "pdf"}
ASSET_SORT_OPTIONS = {"latest", "top"}
ASSET_PRIORITY_RANK = {
    "urgent": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}
ASSET_EXTENSION_MAP = {
    "image": {"jpg", "jpeg", "png", "gif", "webp", "svg", "bmp"},
    "video": {"mp4", "mov", "avi", "mkv", "webm"},
    "music": {"mp3", "wav", "m4a", "aac", "ogg", "flac"},
    "text": {"txt", "pdf", "doc", "docx", "csv", "md", "json", "xml"},
}


def _detect_asset_media_type(item: dict) -> str:
    mime = f"{item.get('mimetype') or ''}".lower()
    if mime == "text/link":
        return "link"
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "music"
    if mime.startswith("text/"):
        return "text"

    source = f"{item.get('url') or item.get('filename') or item.get('originalName') or ''}".lower()
    ext = source.split(".")[-1] if "." in source else ""
    if ext == "pdf":
        return "pdf"
    if ext in ASSET_EXTENSION_MAP["image"]:
        return "image"
    if ext in ASSET_EXTENSION_MAP["video"]:
        return "video"
    if ext in ASSET_EXTENSION_MAP["music"]:
        return "music"
    return "text"


def _build_task_assets(task: Task, creator: Optional[User], submitter: Optional[User]) -> List[dict]:
    def value(record, key, default=None):
        if record is None:
            return default
        if isinstance(record, dict):
            return record.get(key, default)
        return getattr(record, key, default)

    meta = value(task, "metadata_json", {}) or {}
    task_title = value(task, "title", "Untitled task") or "Untitled task"
    task_number = value(task, "task_number", "N/A") or "N/A"
    task_description = value(task, "description", "") or ""
    task_result_text = value(task, "result_text", "") or ""
    task_reference = meta.get("reference") or ""
    customer_name = meta.get("customerName") or ""
    project_name = value(task, "project_name", "") or ""
    priority_value = value(task, "priority")
    priority = priority_value.value if priority_value else "medium"
    created_at = serialize_utc_datetime(value(task, "created_at"))
    updated_at = serialize_utc_datetime(value(task, "updated_at"))
    created_by_id = value(creator, "id")
    created_by_name = value(creator, "name")
    created_by_department = value(creator, "department")
    submitted_by_id = value(submitter, "id")
    submitted_by_name = value(submitter, "name")
    submitted_by_department = value(submitter, "department")

    assets = []

    def append_asset(raw_asset: dict, stage: str, uploader: Optional[User] = None):
        item = raw_asset or {}
        filename = item.get("filename") or item.get("originalName") or item.get("url") or "Untitled"
        uploader_record = uploader or creator
        asset = {
            "id": f"{value(task, 'id')}-{stage}-{item.get('path') or item.get('url') or item.get('filename') or len(assets)}",
            "taskId": value(task, "id"),
            "taskTitle": task_title,
            "taskNumber": task_number,
            "taskDescription": task_description,
            "taskResultText": task_result_text,
            "taskReference": task_reference,
            "customerName": customer_name,
            "stage": stage,
            "filename": filename,
            "originalName": item.get("originalName") or item.get("filename") or filename,
            "relativePath": item.get("relativePath"),
            "path": item.get("path"),
            "url": item.get("url"),
            "mimetype": item.get("mimetype"),
            "size": item.get("size"),
            "createdAt": created_at,
            "updatedAt": updated_at,
            "priority": priority,
            "projectName": project_name,
            "createdById": created_by_id,
            "createdByName": created_by_name,
            "createdByDepartment": created_by_department,
            "uploadedById": value(uploader_record, "id"),
            "uploadedByName": value(uploader_record, "name"),
            "uploadedByDepartment": value(uploader_record, "department"),
            "fromDepartment": value(task, "from_department"),
            "toDepartment": value(task, "to_department"),
            "submittedById": submitted_by_id,
            "submittedByName": submitted_by_name,
            "submittedByDepartment": submitted_by_department,
        }
        asset["mediaType"] = _detect_asset_media_type(asset)
        assets.append(asset)

    input_attachments = meta.get("attachments") if isinstance(meta.get("attachments"), list) else []
    result_attachments = meta.get("resultAttachments") if isinstance(meta.get("resultAttachments"), list) else []
    input_links = meta.get("links") if isinstance(meta.get("links"), list) else []
    result_links = meta.get("resultLinks") if isinstance(meta.get("resultLinks"), list) else []
    result_uploader = submitter or creator

    for attachment in input_attachments:
        if isinstance(attachment, str):
            append_asset({"url": attachment}, "input", creator)
        elif isinstance(attachment, dict):
            append_asset(attachment, "input", creator)

    for attachment in result_attachments:
        if isinstance(attachment, str):
            append_asset({"url": attachment}, "result", result_uploader)
        elif isinstance(attachment, dict):
            append_asset(attachment, "result", result_uploader)

    for url in input_links:
        if url:
            append_asset({"url": url, "mimetype": "text/link"}, "input-link", creator)

    for url in result_links:
        if url:
            append_asset({"url": url, "mimetype": "text/link"}, "result-link", result_uploader)

    if task_description:
        append_asset({"filename": "Task description", "mimetype": "text/plain"}, "input-text", creator)
    if task_result_text:
        append_asset({"filename": "Result text", "mimetype": "text/plain"}, "result-text", result_uploader)

    return assets


def _asset_matches_filters(
    asset: dict,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
) -> bool:
    if media_type != "all" and asset.get("mediaType") != media_type:
        return False

    if department:
        target = department.strip().lower()
        if target and not any(
            f"{value or ''}".strip().lower() == target
            for value in (
                asset.get("uploadedByDepartment"),
                asset.get("createdByDepartment"),
                asset.get("fromDepartment"),
                asset.get("toDepartment"),
            )
        ):
            return False

    q = f"{query or ''}".strip().lower()
    if not q:
        return True

    haystacks = [
        asset.get("filename"),
        asset.get("originalName"),
        asset.get("taskTitle"),
        asset.get("taskNumber"),
        asset.get("projectName"),
        asset.get("taskDescription"),
        asset.get("taskResultText"),
        asset.get("taskReference"),
        asset.get("customerName"),
        asset.get("createdByName"),
        asset.get("submittedByName"),
        asset.get("url"),
    ]
    return any(q in f"{value or ''}".lower() for value in haystacks)


DIRECTORY_GROUP_BY_OPTIONS = {"uploader", "date", "project"}


def _task_asset_uploader_group(asset: dict) -> dict:
    label = (
        f"{asset.get('uploadedByName') or asset.get('createdByName') or asset.get('submittedByName') or 'Unknown uploader'}".strip()
        or "Unknown uploader"
    )
    group_key = (
        asset.get("uploadedById")
        or asset.get("createdById")
        or asset.get("submittedById")
        or label.lower()
    )
    return {
        "criterion": "uploader",
        "key": f"uploader:{group_key}",
        "groupKey": f"{group_key}",
        "label": label,
    }


def _task_asset_date_group(asset: dict) -> dict:
    source = asset.get("updatedAt") or asset.get("createdAt")
    date_key = "unknown-date"
    if source:
        try:
            parsed = datetime.fromisoformat(f"{source}".replace("Z", "+00:00"))
            date_key = parsed.date().isoformat()
        except Exception:
            date_key = "unknown-date"

    if date_key == "unknown-date":
        label = "Unknown Date"
    else:
        try:
            parsed = datetime.fromisoformat(f"{date_key}T00:00:00")
            label = f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}"
        except Exception:
            label = date_key

    return {
        "criterion": "date",
        "key": f"date:{date_key}",
        "groupKey": date_key,
        "label": label,
    }


def _task_asset_project_group(asset: dict) -> dict:
    label = f"{asset.get('projectName') or 'Unassigned Project'}".strip() or "Unassigned Project"
    group_key = label.lower()
    return {
        "criterion": "project",
        "key": f"project:{group_key}",
        "groupKey": group_key,
        "label": label,
    }


def _task_asset_directory_group(asset: dict, criterion: str) -> dict:
    normalized_criterion = (criterion or "").strip().lower()
    if normalized_criterion == "uploader":
        return _task_asset_uploader_group(asset)
    if normalized_criterion == "date":
        return _task_asset_date_group(asset)
    if normalized_criterion == "project":
        return _task_asset_project_group(asset)
    raise HTTPException(status_code=400, detail="Invalid directory group criterion")


def _asset_matches_directory_path(
    asset: dict,
    *,
    uploader_key: Optional[str] = None,
    date_key: Optional[str] = None,
    project_key: Optional[str] = None,
) -> bool:
    normalized_uploader_key = f"{uploader_key or ''}".strip()
    normalized_date_key = f"{date_key or ''}".strip()
    normalized_project_key = f"{project_key or ''}".strip().lower()

    if normalized_uploader_key:
        if _task_asset_uploader_group(asset)["groupKey"] != normalized_uploader_key:
            return False
    if normalized_date_key:
        if _task_asset_date_group(asset)["groupKey"] != normalized_date_key:
            return False
    if normalized_project_key:
        if _task_asset_project_group(asset)["groupKey"] != normalized_project_key:
            return False
    return True


def _sort_directory_group_items(items: List[dict], criterion: str) -> List[dict]:
    normalized_criterion = (criterion or "").strip().lower()
    if normalized_criterion == "date":
        return sorted(items, key=lambda item: f"{item.get('groupKey') or ''}", reverse=True)
    return sorted(items, key=lambda item: f"{item.get('label') or ''}".lower())


def _unpack_task_asset_row(row) -> tuple[Task, Optional[dict], Optional[dict]]:
    task, creator_user_id, creator_user_name, creator_user_department, submitter_user_id, submitter_user_name, submitter_user_department = row
    creator = {
        "id": creator_user_id,
        "name": creator_user_name,
        "department": creator_user_department,
    } if creator_user_id else None
    submitter = {
        "id": submitter_user_id,
        "name": submitter_user_name,
        "department": submitter_user_department,
    } if submitter_user_id else None
    return task, creator, submitter


def _task_row_batches(base_query, start: int, size: int):
    """Round 11 (PERF-R11-B2-06s): the Databank rows of ONE streamed query (server-side cursor),
    handed out in batches. Each page used to be its own SELECT DISTINCT ... ORDER BY ... OFFSET n,
    so a scan of N tasks ran ~N/40 full sorts (quadratic) while holding a pool connection."""
    query = base_query.offset(start) if start else base_query
    result = iter(query.yield_per(size))
    batch = []
    try:
        for row in result:
            batch.append(row)
            if len(batch) >= size:
                yield batch
                batch = []
        if batch:
            yield batch
    finally:
        close = getattr(result, "close", None)
        if close is not None:
            close()


def _iter_matching_task_assets(
    base_query,
    *,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
    uploader_key: Optional[str] = None,
    date_key: Optional[str] = None,
    project_key: Optional[str] = None,
    chunk_size: int = 200,
):
    task_offset = 0
    for rows in _task_row_batches(base_query, task_offset, chunk_size):  # round 11 (PERF-R11-B2-06s)

        task_offset += len(rows)
        for row in rows:
            task, creator, submitter = _unpack_task_asset_row(row)
            for asset in _build_task_assets(task, creator, submitter):
                if not _asset_matches_filters(asset, media_type, department, query):
                    continue
                if not _asset_matches_directory_path(
                    asset,
                    uploader_key=uploader_key,
                    date_key=date_key,
                    project_key=project_key,
                ):
                    continue
                yield asset


def _list_task_asset_directory_groups(
    db: Session,
    *,
    current_user: User,
    group_by: str,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
    sort_by: str,
    uploader_key: Optional[str] = None,
    date_key: Optional[str] = None,
    project_key: Optional[str] = None,
) -> dict:
    normalized_group_by = (group_by or "").strip().lower()
    if normalized_group_by not in DIRECTORY_GROUP_BY_OPTIONS:
        raise HTTPException(status_code=400, detail="Invalid directory group criterion")

    base_query = _task_assets_visibility_query(
        db,
        current_user=current_user,
        department=department,
        query=query,
        sort_by=sort_by,
        apply_sort=False,
    )

    grouped_items: Dict[str, dict] = {}
    for asset in _iter_matching_task_assets(
        base_query,
        media_type=media_type,
        department=department,
        query=query,
        uploader_key=uploader_key,
        date_key=date_key,
        project_key=project_key,
    ):
        group = _task_asset_directory_group(asset, normalized_group_by)
        existing = grouped_items.get(group["key"])
        if not existing:
            grouped_items[group["key"]] = {
                **group,
                "assetCount": 1,
            }
            continue
        existing["assetCount"] += 1

    items = _sort_directory_group_items(list(grouped_items.values()), normalized_group_by)
    return {
        "groupBy": normalized_group_by,
        "items": items,
        "count": len(items),
    }


def _list_task_asset_directory_files(
    db: Session,
    *,
    current_user: User,
    offset: int,
    limit: int,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
    sort_by: str,
    uploader_key: Optional[str] = None,
    date_key: Optional[str] = None,
    project_key: Optional[str] = None,
) -> dict:
    base_query = _task_assets_visibility_query(
        db,
        current_user=current_user,
        department=department,
        query=query,
        sort_by=sort_by,
    )

    page_assets: List[dict] = []
    matched_assets = 0
    has_more = False

    for asset in _iter_matching_task_assets(
        base_query,
        media_type=media_type,
        department=department,
        query=query,
        uploader_key=uploader_key,
        date_key=date_key,
        project_key=project_key,
    ):
        if matched_assets < offset:
            matched_assets += 1
            continue
        if len(page_assets) < limit:
            page_assets.append(asset)
            matched_assets += 1
            continue
        has_more = True
        break

    return {
        "data": page_assets,
        "count": len(page_assets),
        "offset": offset,
        "limit": limit,
        "hasMore": has_more,
        "nextOffset": offset + len(page_assets) if has_more else None,
    }


def _task_asset_order_clause(sort_by: str):
    if sort_by == "top":
        return (
            case(
                (Task.priority == Priority.URGENT, 4),
                (Task.priority == Priority.HIGH, 3),
                (Task.priority == Priority.MEDIUM, 2),
                else_=1,
            ).desc(),
            Task.updated_at.desc(),
            Task.id.desc(),
        )
    return (Task.updated_at.desc(), Task.id.desc())


def _build_task_assets_cursor_signature(
    *,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
    sort_by: str,
) -> str:
    payload = {
        "mediaType": media_type,
        "department": (department or "").strip().lower(),
        "query": (query or "").strip().lower(),
        "sort": sort_by,
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _encode_task_assets_cursor(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


def _decode_task_assets_cursor(cursor: Optional[str]) -> Optional[dict]:
    normalized = f"{cursor or ''}".strip()
    if not normalized:
        return None
    padded = normalized + "=" * (-len(normalized) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8")
        payload = json.loads(decoded)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid Databank cursor") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid Databank cursor")
    return payload


def _task_assets_visibility_query(
    db: Session,
    *,
    current_user: User,
    department: Optional[str],
    query: Optional[str],
    sort_by: str,
    apply_sort: bool = True,
):
    creator_alias = aliased(User)
    submitter_alias = aliased(User)

    task_query = (
        db.query(
            Task,
            creator_alias.id.label("creator_user_id"),
            creator_alias.name.label("creator_user_name"),
            creator_alias.department.label("creator_user_department"),
            submitter_alias.id.label("submitter_user_id"),
            submitter_alias.name.label("submitter_user_name"),
            submitter_alias.department.label("submitter_user_department"),
        )
        .options(
            load_only(
                Task.id,
                Task.task_number,
                Task.title,
                Task.description,
                Task.result_text,
                Task.project_name,
                Task.priority,
                Task.created_at,
                Task.updated_at,
                Task.from_department,
                Task.to_department,
                Task.metadata_json,
                Task.creator_id,
                Task.submitted_by,
                Task.status,
            )
        )
        .join(creator_alias, creator_alias.id == Task.creator_id)
        .outerjoin(submitter_alias, submitter_alias.id == Task.submitted_by)
        .filter(
            Task.is_deleted == False,
            Task.status != TaskStatus.DRAFT,
        )
        .distinct()
    )

    if apply_sort:
        task_query = task_query.order_by(*_task_asset_order_clause(sort_by))

    if department and department != "all_departments":
        task_query = task_query.filter(
            or_(
                creator_alias.department == department,
                Task.from_department == department,
                Task.to_department == department,
            )
        )

    normalized_query = f"{query or ''}".strip()
    if normalized_query:
        like_q = f"%{normalized_query}%"
        task_query = task_query.filter(
            or_(
                Task.title.ilike(like_q),
                Task.description.ilike(like_q),
                Task.result_text.ilike(like_q),
                Task.task_number.ilike(like_q),
                Task.project_name.ilike(like_q),
                creator_alias.name.ilike(like_q),
                submitter_alias.name.ilike(like_q),
                cast(Task.metadata_json, SQLText).ilike(like_q),
            )
        )

    return task_query


def _list_assets_from_tasks(
    db: Session,
    *,
    current_user: User,
    offset: int,
    limit: int,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
    sort_by: str,
    cursor: Optional[str] = None,
    include_totals: bool = False,
) -> dict:
    base_query = _task_assets_visibility_query(
        db,
        current_user=current_user,
        department=department,
        query=query,
        sort_by=sort_by,
    )

    cursor_payload = _decode_task_assets_cursor(cursor)
    expected_signature = _build_task_assets_cursor_signature(
        media_type=media_type,
        department=department,
        query=query,
        sort_by=sort_by,
    )

    use_cursor = bool(cursor_payload)
    page_assets = []
    matched_assets = 0
    chunk_size = max(limit, 40)
    has_more = False
    next_cursor = None

    if use_cursor:
        if cursor_payload.get("signature") != expected_signature:
            raise HTTPException(status_code=400, detail="Databank cursor does not match the current filters")

        task_offset = max(int(cursor_payload.get("taskOffset") or 0), 0)
        resume_asset_index = max(int(cursor_payload.get("assetIndex") or 0), 0)

        for rows in _task_row_batches(base_query, task_offset, chunk_size):  # round 11 (PERF-R11-B2-06s)

            for row_index, row in enumerate(rows):
                task, creator_user_id, creator_user_name, creator_user_department, submitter_user_id, submitter_user_name, submitter_user_department = row
                creator = {
                    "id": creator_user_id,
                    "name": creator_user_name,
                    "department": creator_user_department,
                } if creator_user_id else None
                submitter = {
                    "id": submitter_user_id,
                    "name": submitter_user_name,
                    "department": submitter_user_department,
                } if submitter_user_id else None
                absolute_task_offset = task_offset + row_index
                matching_assets = [
                    asset
                    for asset in _build_task_assets(task, creator, submitter)
                    if _asset_matches_filters(asset, media_type, department, query)
                ]
                start_index = resume_asset_index if row_index == 0 else 0

                for asset_index in range(start_index, len(matching_assets)):
                    if len(page_assets) < limit:
                        page_assets.append(matching_assets[asset_index])
                        continue

                    has_more = True
                    next_cursor = _encode_task_assets_cursor({
                        "signature": expected_signature,
                        "taskOffset": absolute_task_offset,
                        "assetIndex": asset_index,
                    })
                    break

                if has_more:
                    break

            if has_more:
                break

            task_offset += len(rows)
            resume_asset_index = 0
    else:
        task_offset = 0

        for rows in _task_row_batches(base_query, task_offset, chunk_size):  # round 11 (PERF-R11-B2-06s)

            batch_start_offset = task_offset
            task_offset += len(rows)
            for row_index, row in enumerate(rows):
                task, creator_user_id, creator_user_name, creator_user_department, submitter_user_id, submitter_user_name, submitter_user_department = row
                creator = {
                    "id": creator_user_id,
                    "name": creator_user_name,
                    "department": creator_user_department,
                } if creator_user_id else None
                submitter = {
                    "id": submitter_user_id,
                    "name": submitter_user_name,
                    "department": submitter_user_department,
                } if submitter_user_id else None
                absolute_task_offset = batch_start_offset + row_index
                matching_assets = _build_task_assets(task, creator, submitter)
                for asset_index, asset in enumerate(matching_assets):
                    if not _asset_matches_filters(asset, media_type, department, query):
                        continue

                    if matched_assets < offset:
                        matched_assets += 1
                        continue

                    if len(page_assets) < limit:
                        page_assets.append(asset)
                        matched_assets += 1
                        continue

                    has_more = True
                    next_cursor = _encode_task_assets_cursor({
                        "signature": expected_signature,
                        "taskOffset": absolute_task_offset,
                        "assetIndex": asset_index,
                    })
                    break

                if has_more:
                    break

            if has_more:
                break

    return {
        "data": page_assets,
        "count": len(page_assets),
        "offset": offset,
        "limit": limit,
        "hasMore": has_more,
        "nextCursor": next_cursor,
        "nextOffset": offset + len(page_assets) if has_more else None,
        "totalMatchingReferences": _count_matching_task_assets(
            base_query,
            media_type=media_type,
            department=department,
            query=query,
        ) if include_totals else None,
    }


def _count_matching_task_assets(
    base_query,
    *,
    media_type: str,
    department: Optional[str],
    query: Optional[str],
) -> int:
    total_matches = 0
    task_offset = 0
    chunk_size = 200

    for rows in _task_row_batches(base_query, task_offset, chunk_size):  # round 11 (PERF-R11-B2-06s)

        task_offset += len(rows)
        for row in rows:
            task, creator_user_id, creator_user_name, creator_user_department, submitter_user_id, submitter_user_name, submitter_user_department = row
            creator = {
                "id": creator_user_id,
                "name": creator_user_name,
                "department": creator_user_department,
            } if creator_user_id else None
            submitter = {
                "id": submitter_user_id,
                "name": submitter_user_name,
                "department": submitter_user_department,
            } if submitter_user_id else None

            total_matches += sum(
                1
                for asset in _build_task_assets(task, creator, submitter)
                if _asset_matches_filters(asset, media_type, department, query)
            )

    return total_matches


def validate_project_id(
    project_id: str = Query(..., min_length=4),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    existing = (
        db.query(Task)
        .filter(Task.project_id == project_id.strip(), Task.is_deleted == False)
        .order_by(Task.created_at.desc())
        .first()
    )
    return {
        "success": True,
        "exists": existing is not None,
        "message": "Project ID found" if existing else "Project ID not found. Generate a new one or check the ID.",
        "project": {
            "projectId": existing.project_id,
            "projectName": existing.project_name,
        }
        if existing
        else None,
    }


def generate_project_id(
    payload: ProjectIdGeneratePayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    date_part = payload.date or datetime.utcnow().strftime("%Y%m%d")
    prefix = f"PROJ-{to_hex4(payload.project_name)}-{date_part}-{to_hex4(payload.customer_name)}"

    candidate = prefix
    suffix = 1
    while db.query(Task).filter(Task.project_id == candidate).first():
        candidate = f"{prefix}-{suffix:02d}"
        suffix += 1

    raw = f"{payload.project_name}{date_part}{payload.customer_name}"
    raw_hex = hashlib.sha1(raw.encode("utf-8")).hexdigest().upper()[:16]

    return {
        "success": True,
        "projectId": candidate,
        "projectIdRaw": raw,
        "projectIdHex": raw_hex,
    }


def validate_task_id(
    task_id: str = Query(..., min_length=4),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    existing = db.query(Task).filter(Task.task_number == task_id.strip(), Task.is_deleted == False).first()
    return {
        "success": True,
        "exists": existing is not None,
        "message": "Task ID found" if existing else "Task ID not found. Generate a new one or check the ID.",
    }


def generate_task_id(
    payload: TaskIdGeneratePayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    date_part = payload.date or datetime.utcnow().strftime("%Y%m%d")
    project_hex = to_hex4(payload.project_name)
    customer_hex = to_hex4(payload.customer_name)
    prefix = f"TASK-{project_hex}-{date_part}-{customer_hex}"
    candidate = prefix
    suffix = 1
    while db.query(Task).filter(Task.task_number == candidate).first():
        candidate = f"{prefix}-{suffix:02d}"
        suffix += 1

    return {
        "success": True,
        "taskId": candidate,
        "taskIdProjectHex": project_hex,
        "taskIdCustomerHex": customer_hex,
    }


def create_task(
    task_data: TaskCreate,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    verify_attachments(db, current_user, task_data.attachments)  # round 9 (SEC-B1-04): only files you uploaded or can already open

    try:
        now = datetime.utcnow()
        deadline = parse_deadline(task_data.deadline)
        if task_data.deadline and deadline is None:
            raise HTTPException(status_code=400, detail="Invalid deadline date.")
        validate_deadline(deadline, created_at=now, now=now)
        workflow_config = (
            task_data.workflow
            if task_data.workflow and task_data.workflow.enabled and task_data.workflow.stages
            else None
        )
        normalized_workflow_stages = (
            _normalize_stage_payload(task_data.workflow.stages)
            if workflow_config
            else []
        )
        workflow_stage_assignee_ids = sorted(
            {
                assignee_id
                for stage in normalized_workflow_stages
                for assignee_id in (stage.assigneeIds or [])
            }
        )
        initial_stage_payload = normalized_workflow_stages[0] if normalized_workflow_stages else None

        priority_map = {
            "low": Priority.LOW,
            "medium": Priority.MEDIUM,
            "high": Priority.HIGH,
            "urgent": Priority.URGENT,
        }
        priority = priority_map.get((task_data.priority or "medium").lower(), Priority.MEDIUM)

        if task_data.projectId and not (task_data.projectIdRaw or task_data.projectIdHex):
            existing = db.query(Task).filter(Task.project_id == task_data.projectId).first()
            if not existing:
                raise HTTPException(status_code=400, detail="Project ID not found. Generate a new one or check the ID.")

        if task_data.taskId:
            exists_task_id = db.query(Task).filter(Task.task_number == task_data.taskId).first()
            if exists_task_id:
                raise HTTPException(status_code=400, detail="Task ID already exists. Use a different ID.")
        else:
            date_part = datetime.utcnow().strftime("%Y%m%d")
            task_project_hex = to_hex4(task_data.projectName or task_data.title)
            task_customer_hex = to_hex4(task_data.customerName or current_user.name or "user")
            candidate = f"TASK-{task_project_hex}-{date_part}-{task_customer_hex}"
            suffix = 1
            while db.query(Task).filter(Task.task_number == candidate).first():
                candidate = f"TASK-{task_project_hex}-{date_part}-{task_customer_hex}-{suffix:02d}"
                suffix += 1
            task_data.taskId = candidate

        initial_assignee_ids = (
            workflow_stage_assignee_ids
            if workflow_config
            else sorted({user_id for user_id in (task_data.assigneeIds or []) if user_id})
        )
        non_workflow_assignee_users_by_id = {}
        if not workflow_config and initial_assignee_ids:
            non_workflow_assignee_users = (
                db.query(User).options(defer(User.avatar))
                .filter(User.id.in_(initial_assignee_ids), User.is_active == True)
                .all()
            )
            non_workflow_assignee_users_by_id = {user.id: user for user in non_workflow_assignee_users}
            missing_assignee_ids = sorted(set(initial_assignee_ids) - set(non_workflow_assignee_users_by_id))
            if missing_assignee_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Assignees not found or inactive: {', '.join(str(user_id) for user_id in missing_assignee_ids)}",
                )

        # Designated approver(s) only apply to a plain task - a staged
        # workflow task uses each stage's own approverIds instead (see
        # TaskWorkflowStageCreatePayload).
        initial_approver_ids = (
            []
            if workflow_config
            else sorted({user_id for user_id in (task_data.approverIds or []) if user_id})
        )
        if initial_approver_ids:
            approver_users_by_id = {
                user.id: user
                for user in db.query(User).options(defer(User.avatar)).filter(User.id.in_(initial_approver_ids), User.is_active == True).all()
            }
            missing_approver_ids = sorted(set(initial_approver_ids) - set(approver_users_by_id))
            if missing_approver_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Approvers not found or inactive: {', '.join(str(user_id) for user_id in missing_approver_ids)}",
                )

        # Self-assigning without naming an approver lets a task's creator
        # approve their own submitted work (see the creator branch of
        # can_approve). HOD/super_admin are trusted to self-approve; anyone
        # else self-assigning must delegate sign-off to a designated approver.
        if (
            not workflow_config
            and current_user.id in initial_assignee_ids
            and not initial_approver_ids
            and not has_any_role(current_user, {"super_admin", "hod"})
        ):
            raise HTTPException(
                status_code=400,
                detail="Select an approver before assigning this task to yourself.",
            )

        # Mirror image of the self-assign rule above: a plain (non-HOD/
        # admin) creator who assigns the work to someone else keeps their
        # default approve right regardless, but is now explicitly one of
        # this task's designated approvers too. This has no effect on its
        # own (their approval still completes the task solo, same as
        # always) - it only matters once "require every approver" is
        # turned on, at which point the creator becomes a real required
        # vote alongside whoever else was named, instead of that toggle
        # only ever being able to govern people other than the creator.
        if (
            not workflow_config
            and current_user.id not in initial_assignee_ids
            and not has_any_role(current_user, {"super_admin", "hod"})
        ):
            initial_approver_ids = sorted(set(initial_approver_ids) | {current_user.id})

        # Request Type is no longer a manual choice - it's derived from how
        # the task is assigned. Self-assigning with a designated approver
        # means someone else's inbox card for this task is purely an
        # approval request, not work of their own, so it's labelled
        # accordingly; everything else is a plain task.
        effective_task_type = (
            "task_approval"
            if not workflow_config and current_user.id in initial_assignee_ids and initial_approver_ids
            else "task"
        )

        metadata_json = {
            "customerName": task_data.customerName,
            "suggestedAssigneeIds": initial_assignee_ids,
            TASK_SUBMISSION_MODE_META_KEY: _normalize_task_submission_mode(task_data.submissionMode),
            TASK_APPROVAL_MODE_META_KEY: _normalize_task_approval_mode(task_data.approvalMode),
            TASK_APPROVAL_VOTES_META_KEY: [],
            TASK_WORKER_SUBMISSIONS_META_KEY: {},
            TASK_WORKER_PROGRESS_META_KEY: {},
            "reference": (task_data.reference or "").strip() or None,
            "links": [str(x).strip() for x in (task_data.links or []) if str(x).strip()],
            "attachments": [
                {
                    "filename": item.get("filename"),
                    "originalName": item.get("originalName"),
                    "relativePath": item.get("relativePath"),
                    "path": item.get("path"),
                    "url": item.get("url"),
                    "mimetype": item.get("mimetype"),
                    "size": item.get("size"),
                    "storage": item.get("storage"),
                }
                for item in (task_data.attachments or [])
                if isinstance(item, dict)
            ],
            WORKFLOW_FINAL_PENDING_META_KEY: False,
            WORKFLOW_SUMMARY_APPROVAL_META_KEY: bool(initial_stage_payload.approvalRequired) if initial_stage_payload else False,
            WORKFLOW_SUMMARY_ASSIGNEE_NAMES_META_KEY: [],
        }

        new_task = Task(
            task_number=task_data.taskId,
            task_id_project_hex=to_hex4(task_data.projectName or task_data.title),
            task_id_customer_hex=to_hex4(task_data.customerName or current_user.name or "user"),
            title=task_data.title,
            description=task_data.description,
            project_name=task_data.projectName,
            project_id=(task_data.projectId or "").strip() or None,
            project_id_raw=task_data.projectIdRaw,
            project_id_hex=task_data.projectIdHex,
            task_type=effective_task_type,
            task_tag=task_data.taskTag,
            priority=priority,
            creator_id=current_user.id,
            from_department=current_user.department,
            to_department=task_data.toDepartment,
            status=TaskStatus.PENDING,
            workflow_stage="pending_creator_hod" if not workflow_config else "workflow_stage_1_active",
            workflow_enabled=bool(workflow_config),
            workflow_status=TaskWorkflowStatus.ACTIVE.value if workflow_config else None,
            current_stage_order=initial_stage_payload.order if initial_stage_payload else None,
            current_stage_title=initial_stage_payload.title if initial_stage_payload else None,
            final_approval_required=bool(workflow_config.finalApprovalRequired) if workflow_config else False,
            current_assignee_ids_json=sorted({user_id for user_id in ((initial_stage_payload.assigneeIds if initial_stage_payload else []) or []) if user_id}),
            approver_ids_json=initial_approver_ids,
            deadline=deadline,
            task_edit_locked=False,
            result_edit_locked=True,
            metadata_json=metadata_json,
            created_at=now,
            updated_at=now,
        )

        db.add(new_task)
        db.flush()

        ensure_participant(db, new_task.id, current_user.id, ParticipantRole.CREATOR)

        for approver_id in initial_approver_ids:
            ensure_participant(db, new_task.id, approver_id, ParticipantRole.APPROVER)

        if workflow_config:
            assignee_users = (
                db.query(User).options(defer(User.avatar))
                .filter(User.id.in_(workflow_stage_assignee_ids), User.is_active == True)
                .all()
            ) if workflow_stage_assignee_ids else []
            assignee_users_by_id = {user.id: user for user in assignee_users}
            missing_assignee_ids = sorted(set(workflow_stage_assignee_ids) - set(assignee_users_by_id))
            if missing_assignee_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Workflow assignees not found or inactive: {', '.join(str(user_id) for user_id in missing_assignee_ids)}",
                )

            created_stages: List[TaskStage] = []
            for index, stage_payload in enumerate(normalized_workflow_stages):
                stage = TaskStage(
                    task_id=new_task.id,
                    stage_order=stage_payload.order,
                    title=stage_payload.title,
                    description=stage_payload.description,
                    status=TaskStageStatus.ACTIVE.value if index == 0 else TaskStageStatus.NOT_STARTED.value,
                    approval_required=bool(stage_payload.approvalRequired),
                    approval_mode=_normalize_approval_mode(stage_payload.approvalMode),
                    is_final_stage=index == len(normalized_workflow_stages) - 1,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
                db.add(stage)
                db.flush()

                for assignee_index, assignee_id in enumerate(sorted(set(stage_payload.assigneeIds or []))):
                    db.add(
                        TaskStageAssignee(
                            stage_id=stage.id,
                            user_id=assignee_id,
                            role=WORKFLOW_ASSIGNEE_ROLE,
                            is_primary=assignee_index == 0,
                            is_active=True,
                            assigned_at=datetime.utcnow(),
                        )
                    )
                    ensure_participant(db, new_task.id, assignee_id, ParticipantRole.ASSIGNEE)
                for approver_id in sorted(set(stage_payload.approverIds or [])):
                    db.add(
                        TaskStageAssignee(
                            stage_id=stage.id,
                            user_id=approver_id,
                            role=WORKFLOW_APPROVER_ROLE,
                            is_primary=False,
                            is_active=True,
                            assigned_at=datetime.utcnow(),
                        )
                    )
                    ensure_participant(db, new_task.id, approver_id, ParticipantRole.APPROVER)
                created_stages.append(stage)

            db.flush()
            _sync_task_workflow_summary(new_task, db)

            for assignee_id in (new_task.current_assignee_ids_json or []):
                create_notification(
                    db,
                    new_task,
                    assignee_id,
                    "workflow_stage_assigned",
                    f"Stage {new_task.current_stage_order} assigned: {new_task.current_stage_title}",
                    "You have been assigned the current active workflow stage.",
                    actor=current_user,
                    metadata_json={
                        "stageOrder": new_task.current_stage_order,
                        "stageTitle": new_task.current_stage_title,
                        "workflowEvent": "stage_assigned",
                    },
                )

            # Designated stage approvers get told too. Without this they were
            # the only people added to a task who received nothing at all:
            # ensure_participant above puts the task in their Inbox list, but
            # with no notification there is no bell entry and no unread badge,
            # so in practice the task went unnoticed. The plain-task branch
            # below has always sent its approvers task_approver_designated;
            # this is the staged-workflow twin of it, named per stage because
            # a workflow can designate a different approver for each one.
            for stage_index, stage in enumerate(created_stages):
                stage_payload = normalized_workflow_stages[stage_index]
                for approver_id in sorted(set(stage_payload.approverIds or [])):
                    create_notification(
                        db,
                        new_task,
                        approver_id,
                        "workflow_stage_approver_designated",
                        f"You approve stage {stage.stage_order}: {stage.title}",
                        (
                            f"{current_user.name} designated you to approve stage "
                            f"{stage.stage_order} of this task once it's submitted."
                        ),
                        actor=current_user,
                        metadata_json={
                            "stageOrder": stage.stage_order,
                            "stageTitle": stage.title,
                            "workflowEvent": "stage_approver_designated",
                        },
                    )
        else:
            # Add selected receivers so they can see this in Inbox immediately.
            # They remain passive until approval/assignment actions progress workflow.
            for receiver_id in (task_data.assigneeIds or []):
                receiver = non_workflow_assignee_users_by_id.get(receiver_id)
                if not receiver:
                    continue
                ensure_participant(db, new_task.id, receiver.id, ParticipantRole.ASSIGNEE)
                create_notification(
                    db,
                    new_task,
                    receiver.id,
                    "task_received",
                    f"New task received: {new_task.title}",
                    "You have been included in a newly created task.",
                    actor=current_user,
                )

            for approver_id in initial_approver_ids:
                create_notification(
                    db,
                    new_task,
                    approver_id,
                    "task_approver_designated",
                    f"You're an approver on: {new_task.title}",
                    f"{current_user.name} designated you to approve this task once it's submitted.",
                    actor=current_user,
                )

        add_history(
            db,
            new_task,
            current_user.id,
            "created",
            TaskStatus.PENDING.value,
            "Workflow task created" if workflow_config else "Task created",
        )

        # BUG-028 (round 7): read these BEFORE commit. commit()/refresh() expire
        # the object, so reading new_task.id in the except below reloaded it -
        # and when the database was the thing failing, that raised again and a
        # saved task came back as an error (the user retried -> duplicate).
        db.flush()
        saved_summary = {"id": new_task.id, "taskNumber": new_task.task_number, "title": new_task.title}
        db.commit()
        # BUG-028: the task is saved from here on. A failure in the follow-up
        # work (cache, refresh, serializing) used to come back as an error, so
        # the user retried and created the task twice. Report the saved task.
        try:
            _await_from_thread(invalidate_task_lane_b_cache)
            db.refresh(new_task)
            data = serialize_task(new_task, db, current_user)
        except Exception as post_exc:  # noqa: BLE001
            print(f"create_task: task {saved_summary['id']} saved, follow-up step failed: {post_exc!r}")
            data = dict(saved_summary)

        return {
            "success": True,
            "message": "Task created successfully",
            "data": data,
        }

    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        _raise_task_error(exc)


def _get_current_workflow_stage(task: Task, db: Session) -> Optional[TaskStage]:
    if task.current_stage_id:
        return _get_task_workflow_stage(task.current_stage_id, task.id, db)
    return None


def _post_stage_comment(
    db: Session,
    task: Task,
    stage: TaskStage,
    user_id: int,
    comment: str,
    comment_type: str,
) -> None:
    if not comment:
        return
    db.add(
        TaskComment(
            task_id=task.id,
            stage_id=stage.id,
            user_id=user_id,
            comment=comment,
            comment_type=comment_type,
            is_internal=False,
            created_at=datetime.utcnow(),
        )
    )


def _submit_workflow_stage(
    task: Task,
    payload: TaskActionPayload,
    db: Session,
    current_user: User,
    *,
    stage_id: Optional[int] = None,
) -> dict:
    ensure_task_not_held(task)
    now = datetime.utcnow()
    stage = _get_task_workflow_stage(stage_id, task.id, db) if stage_id else _get_current_workflow_stage(task, db)
    if not stage:
        raise HTTPException(status_code=400, detail="No active workflow stage found")
    if stage.status not in {TaskStageStatus.ACTIVE.value, TaskStageStatus.REVISION_REQUESTED.value}:
        raise HTTPException(status_code=400, detail="This workflow stage cannot be submitted right now")
    if not _is_active_stage_assignee(stage.id, current_user.id, db):
        raise HTTPException(status_code=403, detail="Only current stage assignee can submit")
    if task.status != TaskStatus.IN_PROGRESS:
        raise HTTPException(status_code=400, detail="Start the workflow stage before submitting")

    if not stage.started_at:
        stage.started_at = now
    if not task.started_at:
        task.started_at = stage.started_at

    submission = _set_stage_current_submission(stage, payload, current_user, db, now=now)
    stage.submitted_at = now
    stage.revision_notes = None
    _mirror_submission_to_task(task, submission)
    task.result_version = submission.version
    task.submitted_at = now
    task.submitted_by = current_user.id
    task.updated_at = now

    stages = _get_task_workflow_stages(task.id, db)
    task_meta = dict(task.metadata_json or {})
    task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = False
    task.metadata_json = task_meta

    if stage.approval_required:
        stage.status = TaskStageStatus.SUBMITTED.value
        _sync_task_workflow_summary(task, db, now=now)
        notify_ids = {task.creator_id, *_stage_approver_ids(stage)}
        for notify_id in notify_ids:
            create_notification(
                db,
                task,
                notify_id,
                "workflow_stage_submitted",
                f"Stage {stage.stage_order} submitted: {task.title}",
                payload.comments or "A workflow stage is waiting for approval.",
                actor=current_user,
                metadata_json={
                    "stageId": stage.id,
                    "stageOrder": stage.stage_order,
                    "stageTitle": stage.title,
                    "workflowEvent": "stage_submitted",
                },
            )
    else:
        stage.status = TaskStageStatus.COMPLETED.value
        stage.completed_at = now
        _mirror_submission_to_task(task, submission)
        next_stage = _activate_next_workflow_stage(task, stages, stage.id, now)
        task_meta = dict(task.metadata_json or {})
        if next_stage is None and task.final_approval_required:
            task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = True
        else:
            task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = False
        task.metadata_json = task_meta
        _sync_task_workflow_summary(task, db, now=now)

        if next_stage:
            next_stage = _get_task_workflow_stage(next_stage.id, task.id, db)
            for assignee_id in _stage_assignee_ids(next_stage):
                create_notification(
                    db,
                    task,
                    assignee_id,
                    "workflow_stage_assigned",
                    f"Stage {next_stage.stage_order} assigned: {task.title}",
                    "A previous workflow stage was completed and your stage is now active.",
                    actor=current_user,
                    metadata_json={
                        "stageId": next_stage.id,
                        "stageOrder": next_stage.stage_order,
                        "stageTitle": next_stage.title,
                        "workflowEvent": "stage_assigned",
                    },
                )
        elif task.final_approval_required:
            create_notification(
                db,
                task,
                task.creator_id,
                "workflow_final_approval_required",
                f"Final approval required: {task.title}",
                payload.comments or "The last workflow stage is complete and waiting for final approval.",
                actor=current_user,
                metadata_json={
                    "stageId": stage.id,
                    "stageOrder": stage.stage_order,
                    "stageTitle": stage.title,
                    "workflowEvent": "final_approval_required",
                },
            )
        else:
            create_notification(
                db,
                task,
                task.creator_id,
                "workflow_completed",
                f"Workflow completed: {task.title}",
                payload.comments or "All workflow stages are complete.",
                actor=current_user,
                metadata_json={
                    "stageId": stage.id,
                    "stageOrder": stage.stage_order,
                    "stageTitle": stage.title,
                    "workflowEvent": "workflow_completed",
                },
            )

    add_history(
        db,
        task,
        current_user.id,
        "workflow_stage_submitted",
        task.status.value,
        payload.comments or f"Stage {stage.stage_order} submitted",
        metadata_json={
            "stageId": stage.id,
            "stageOrder": stage.stage_order,
            "stageTitle": stage.title,
        },
    )
    _post_stage_comment(db, task, stage, current_user.id, payload.comments or "", "workflow_stage_submitted")
    db.commit()
    return {
        "success": True,
        "message": "Workflow stage submitted",
        "task": serialize_task(task, db, current_user),
        "stage": _serialize_task_stage(stage, submission),
    }


def _approve_workflow_stage(
    task: Task,
    payload: TaskActionPayload,
    db: Session,
    current_user: User,
    *,
    stage_id: Optional[int] = None,
) -> dict:
    ensure_task_not_held(task)
    now = datetime.utcnow()
    task_meta = dict(task.metadata_json or {})

    if task_meta.get(WORKFLOW_FINAL_PENDING_META_KEY) and stage_id is None:
        task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = False
        task.metadata_json = task_meta
        _sync_task_workflow_summary(task, db, now=now)
        stage = None
        current_submission = None
    elif stage_id or task.current_stage_id:
        stage = _get_task_workflow_stage(stage_id or task.current_stage_id, task.id, db)
        if stage.status != TaskStageStatus.SUBMITTED.value and _workflow_submission_needs_repair(task):
            repaired_stage = _repair_workflow_submission_if_needed(task, db, now=now)
            if repaired_stage:
                stage = repaired_stage
        if stage.status != TaskStageStatus.SUBMITTED.value:
            raise HTTPException(status_code=400, detail="This workflow stage is not waiting for approval")
        current_submission = (
            db.query(TaskStageSubmission)
            .filter(TaskStageSubmission.stage_id == stage.id, TaskStageSubmission.is_current == True)
            .first()
        )

        # Designated approvers (role=WORKFLOW_APPROVER_ROLE) are additive on
        # top of the default creator/HOD/SPOC/super_admin right (see
        # can_approve_stage) - stamping this specific approver's own row lets
        # "all" mode below tell who has already voted. A default approver's
        # own approval (not a designated approver themselves) always
        # finalizes the stage immediately, same as today - they're not one
        # vote among several, they're the existing full-override path.
        stage_approver_ids = _stage_approver_ids(stage)
        is_designated_approver = current_user.id in stage_approver_ids
        if is_designated_approver:
            approver_row = next(
                (
                    assignee for assignee in (stage.assignees or [])
                    if assignee.user_id == current_user.id
                    and assignee.role == WORKFLOW_APPROVER_ROLE
                    and assignee.is_active
                ),
                None,
            )
            if approver_row:
                approver_row.approved_at = now

            if _normalize_approval_mode(stage.approval_mode) == "all":
                active_approvers = [
                    assignee for assignee in (stage.assignees or [])
                    if assignee.is_active and assignee.role == WORKFLOW_APPROVER_ROLE
                ]
                if not all(assignee.approved_at for assignee in active_approvers):
                    add_history(
                        db,
                        task,
                        current_user.id,
                        "workflow_stage_partial_approval",
                        task.status.value,
                        payload.comments or f"Approved by {current_user.name} - awaiting other designated approvers",
                        metadata_json={
                            "stageId": stage.id,
                            "stageOrder": stage.stage_order,
                            "stageTitle": stage.title,
                        },
                    )
                    _post_stage_comment(
                        db, task, stage, current_user.id,
                        payload.comments or "Approved (awaiting other designated approvers)",
                        "approved",
                    )
                    for pending_id in stage_approver_ids:
                        if pending_id == current_user.id:
                            continue
                        create_notification(
                            db,
                            task,
                            pending_id,
                            "workflow_stage_co_approval_recorded",
                            f"Stage {stage.stage_order} needs your approval too: {task.title}",
                            payload.comments or f"{current_user.name} approved this stage - it still needs your approval.",
                            actor=current_user,
                            metadata_json={
                                "stageId": stage.id,
                                "stageOrder": stage.stage_order,
                                "stageTitle": stage.title,
                                "workflowEvent": "co_approval_recorded",
                            },
                        )
                    db.commit()
                    return {
                        "success": True,
                        "message": "Approval recorded - awaiting other designated approvers",
                        "task": serialize_task(task, db, current_user),
                        "stage": _serialize_task_stage(stage, current_submission),
                    }

        stage.status = TaskStageStatus.COMPLETED.value
        stage.approved_at = now
        stage.approved_by_user_id = current_user.id
        stage.completed_at = now
        stage.updated_at = now
        if current_submission:
            _mirror_submission_to_task(task, current_submission)

        stages = _get_task_workflow_stages(task.id, db)
        next_stage = _activate_next_workflow_stage(task, stages, stage.id, now)
        if next_stage is None and task.final_approval_required and current_user.id != task.creator_id:
            task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = True
        else:
            task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = False
        task.metadata_json = task_meta
        _sync_task_workflow_summary(task, db, now=now)

        if next_stage:
            next_stage = _get_task_workflow_stage(next_stage.id, task.id, db)
            for assignee_id in _stage_assignee_ids(next_stage):
                create_notification(
                    db,
                    task,
                    assignee_id,
                    "workflow_stage_assigned",
                    f"Stage {next_stage.stage_order} assigned: {task.title}",
                    "The previous workflow stage was approved and your stage is now active.",
                    actor=current_user,
                    metadata_json={
                        "stageId": next_stage.id,
                        "stageOrder": next_stage.stage_order,
                        "stageTitle": next_stage.title,
                        "workflowEvent": "stage_assigned",
                    },
                )
        elif task.final_approval_required and current_user.id != task.creator_id:
            create_notification(
                db,
                task,
                task.creator_id,
                "workflow_final_approval_required",
                f"Final approval required: {task.title}",
                payload.comments or "The final workflow stage is complete and waiting for creator approval.",
                actor=current_user,
                metadata_json={
                    "stageId": stage.id,
                    "stageOrder": stage.stage_order,
                    "stageTitle": stage.title,
                    "workflowEvent": "final_approval_required",
                },
            )
    else:
        raise HTTPException(status_code=400, detail="No workflow stage is waiting for approval")

    task.updated_at = now
    add_history(
        db,
        task,
        current_user.id,
        "workflow_stage_approved",
        task.status.value,
        payload.comments or "Workflow approval completed",
        metadata_json={
            "stageId": stage.id if stage else None,
            "stageOrder": stage.stage_order if stage else None,
            "stageTitle": stage.title if stage else None,
        },
    )
    if stage:
        _post_stage_comment(db, task, stage, current_user.id, payload.comments or "Approved", "approved")
    db.commit()
    return {
        "success": True,
        "message": "Workflow approval completed",
        "task": serialize_task(task, db, current_user),
        "stage": _serialize_task_stage(stage, current_submission) if stage else None,
    }


def _request_workflow_stage_improvement(
    task: Task,
    payload: TaskActionPayload,
    db: Session,
    current_user: User,
    *,
    stage_id: Optional[int] = None,
) -> dict:
    ensure_task_not_held(task)
    now = datetime.utcnow()
    task_meta = dict(task.metadata_json or {})
    stage = _get_task_workflow_stage(stage_id or task.current_stage_id, task.id, db) if (stage_id or task.current_stage_id) else None
    if not stage:
        raise HTTPException(status_code=400, detail="No workflow stage is available for revision")
    if _workflow_submission_needs_repair(task):
        repaired_stage = _repair_workflow_submission_if_needed(task, db, now=now)
        if repaired_stage:
            stage = repaired_stage
    allowed_statuses = {TaskStageStatus.SUBMITTED.value, TaskStageStatus.ACTIVE.value}
    if task_meta.get(WORKFLOW_FINAL_PENDING_META_KEY):
        allowed_statuses.add(TaskStageStatus.COMPLETED.value)
    if stage.status not in allowed_statuses:
        raise HTTPException(status_code=400, detail="This workflow stage cannot be sent back for revision")

    # Saved BEFORE the stage changes, so the reviewer can withdraw this
    # request (withdraw_improvement_request) and put the stage back.
    task_meta[TASK_IMPROVEMENT_REQUEST_META_KEY] = {
        **_improvement_request_base(current_user, payload, IMPROVEMENT_REQUEST_KIND_WORKFLOW_STAGE),
        "stageId": stage.id,
        "stageStatus": stage.status,
        "revisionNotes": stage.revision_notes,
        "finalPending": bool(task_meta.get(WORKFLOW_FINAL_PENDING_META_KEY)),
        "approverApprovals": {
            str(assignee.id): assignee.approved_at.isoformat()
            for assignee in (stage.assignees or [])
            if assignee.role == WORKFLOW_APPROVER_ROLE and assignee.approved_at is not None
        },
        "fingerprint": _stage_improvement_fingerprint(stage, db),
    }

    stage.status = TaskStageStatus.REVISION_REQUESTED.value
    stage.revision_notes = payload.comments
    stage.updated_at = now
    task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = False
    task.metadata_json = task_meta
    _sync_task_workflow_summary(task, db, now=now)
    task.updated_at = now

    # A single designated approver's revision request sends the stage back
    # immediately regardless of approval_mode (no "all" quorum needed to
    # reject) - clear every approver's vote so the resubmission starts a
    # clean approval round instead of inheriting stale approvals.
    for assignee in stage.assignees or []:
        if assignee.role == WORKFLOW_APPROVER_ROLE and assignee.approved_at is not None:
            assignee.approved_at = None

    for assignee_id in _stage_assignee_ids(stage):
        create_notification(
            db,
            task,
            assignee_id,
            "workflow_stage_revision_requested",
            f"Revision requested on stage {stage.stage_order}: {task.title}",
            payload.comments or "Please revise and resubmit this workflow stage.",
            actor=current_user,
            metadata_json={
                "stageId": stage.id,
                "stageOrder": stage.stage_order,
                "stageTitle": stage.title,
                "workflowEvent": "revision_requested",
            },
        )

    add_history(
        db,
        task,
        current_user.id,
        "workflow_stage_revision_requested",
        task.status.value,
        payload.comments or "Revision requested",
        metadata_json={
            "stageId": stage.id,
            "stageOrder": stage.stage_order,
            "stageTitle": stage.title,
        },
    )
    _post_stage_comment(db, task, stage, current_user.id, payload.comments or "Need improvement", "need_improvement")
    db.commit()
    return {
        "success": True,
        "message": "Workflow stage sent back for revision",
        "task": serialize_task(task, db, current_user),
        "stage": _serialize_task_stage(
            stage,
            (
                db.query(TaskStageSubmission)
                .filter(TaskStageSubmission.stage_id == stage.id, TaskStageSubmission.is_current == True)
                .first()
            ),
        ),
    }


def _start_workflow_stage(
    task: Task,
    payload: TaskActionPayload,
    db: Session,
    current_user: User,
) -> dict:
    ensure_task_not_held(task)
    _ensure_task_not_terminal(task)
    now = datetime.utcnow()
    stage = _get_current_workflow_stage(task, db)
    if not stage:
        raise HTTPException(status_code=400, detail="No active workflow stage found")
    if stage.status not in {TaskStageStatus.ACTIVE.value, TaskStageStatus.REVISION_REQUESTED.value}:
        raise HTTPException(status_code=400, detail="This workflow stage cannot be started right now")
    if not _is_active_stage_assignee(stage.id, current_user.id, db):
        raise HTTPException(status_code=403, detail="Only current stage assignee can start work")

    if stage.status == TaskStageStatus.REVISION_REQUESTED.value:
        stage.status = TaskStageStatus.ACTIVE.value
        stage.revision_notes = None
        # The rework has begun, so the revision request can no longer be withdrawn.
        _clear_pending_improvement_request(task)
    if not stage.started_at:
        stage.started_at = now
    stage.updated_at = now

    _sync_task_workflow_summary(task, db, now=now)
    task.status = TaskStatus.IN_PROGRESS
    task.updated_at = now
    task.result_edit_locked = False

    add_history(
        db,
        task,
        current_user.id,
        "workflow_stage_started",
        task.status.value,
        payload.comments or f"Stage {stage.stage_order} started",
        metadata_json={
            "stageId": stage.id,
            "stageOrder": stage.stage_order,
            "stageTitle": stage.title,
        },
    )
    _post_stage_comment(db, task, stage, current_user.id, payload.comments or "", "workflow_stage_started")
    db.commit()
    return {
        "success": True,
        "message": "Workflow stage started",
        "task": serialize_task(task, db, current_user),
        "stage": _serialize_task_stage(
            stage,
            (
                db.query(TaskStageSubmission)
                .filter(TaskStageSubmission.stage_id == stage.id, TaskStageSubmission.is_current == True)
                .first()
            ),
        ),
    }


def get_task_workflow(
    task_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).options(*_workflow_task_loader_options()).filter(Task.id == task_id, Task.is_deleted == False).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not _workflow_visibility_allowed(task, current_user, db):
        raise HTTPException(status_code=403, detail="Permission denied")
    if not _is_workflow_task(task):
        raise HTTPException(status_code=400, detail="This task does not use workflow stages")

    repaired_stage = _repair_workflow_submission_if_needed(task, db)
    if repaired_stage:
        db.commit()
        db.refresh(task)

    stages = _get_task_workflow_stages(task.id, db)
    stage_ids = [stage.id for stage in stages]
    current_submission_by_stage = _get_current_stage_submission_map(stage_ids, db)
    comments_by_stage = _get_stage_comments_map(task.id, stage_ids, db)
    history_by_stage = _get_stage_history_map(task.id, stage_ids, db)
    return {
        "success": True,
        "task": _serialize_task_workflow_summary(task),
        "stages": [
            _serialize_task_stage(
                stage,
                current_submission_by_stage.get(stage.id),
                comments=comments_by_stage.get(stage.id),
                history_entries=history_by_stage.get(stage.id),
            )
            for stage in stages
        ],
    }


def submit_task_stage(
    task_id: int,
    stage_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    _ensure_task_not_terminal(task)
    if not _is_workflow_task(task):
        raise HTTPException(status_code=400, detail="This task does not use workflow stages")
    try:
        result = _submit_workflow_stage(task, payload, db, current_user, stage_id=stage_id)
        _await_from_thread(invalidate_task_lane_b_cache, include_assets=bool(payload.result_attachments))
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        _raise_task_error(exc)


def approve_task_stage(
    task_id: int,
    stage_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    _ensure_task_not_terminal(task)
    if not _is_workflow_task(task):
        raise HTTPException(status_code=400, detail="This task does not use workflow stages")
    stage_for_permission = _get_task_workflow_stage(stage_id, task.id, db)
    if not can_approve_stage(current_user, task, stage_for_permission):
        raise HTTPException(status_code=403, detail="Permission denied")
    try:
        result = _approve_workflow_stage(task, payload, db, current_user, stage_id=stage_id)
        _await_from_thread(invalidate_task_lane_b_cache, include_assets=False)
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        _raise_task_error(exc)


def request_stage_improvement(
    task_id: int,
    stage_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    _ensure_task_not_terminal(task)
    if not _is_workflow_task(task):
        raise HTTPException(status_code=400, detail="This task does not use workflow stages")
    stage_for_permission = _get_task_workflow_stage(stage_id, task.id, db)
    # Fix-check (round 9, SEC-B2-04): at the final-approval step the decision is
    # creator/HOD/SPOC only - the last stage's approver can't send it back either.
    if (task.metadata_json or {}).get(WORKFLOW_FINAL_PENDING_META_KEY):
        stage_for_permission = None
    if not can_approve_stage(current_user, task, stage_for_permission):
        raise HTTPException(status_code=403, detail="Permission denied")
    try:
        result = _request_workflow_stage_improvement(task, payload, db, current_user, stage_id=stage_id)
        _await_from_thread(invalidate_task_lane_b_cache, include_assets=False)
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        _raise_task_error(exc)


def update_task_stage(
    task_id: int,
    stage_id: int,
    payload: TaskStageUpdatePayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    _ensure_task_not_terminal(task)
    if not _is_workflow_task(task):
        raise HTTPException(status_code=400, detail="This task does not use workflow stages")
    if not (
        current_user.id == task.creator_id
        or has_any_role(current_user, {"super_admin"})
        or (has_any_role(current_user, {"hod"}) and hod_spoc_in_scope(current_user, task, db))
    ):
        raise HTTPException(status_code=403, detail="Only the creator, an admin or this department's HOD can update workflow stages")
    # Fix-check (round 9, SEC-B2-01): stage edits respect the same states as other
    # task edits - not while the task is on hold or its details are locked.
    ensure_task_not_held(task)
    if task.task_edit_locked and not has_any_role(current_user, {"super_admin"}):
        raise HTTPException(status_code=400, detail="This task is locked for editing")

    stage = _get_task_workflow_stage(stage_id, task.id, db)
    if stage.status in {TaskStageStatus.SUBMITTED.value, TaskStageStatus.COMPLETED.value}:
        raise HTTPException(status_code=400, detail="Submitted or completed stages cannot be edited")

    try:
        if payload.title is not None:
            stage.title = payload.title
        if payload.description is not None:
            stage.description = payload.description
        if payload.approval_required is not None:
            stage.approval_required = bool(payload.approval_required)

        if payload.assignee_ids is not None:
            normalized_user_ids = sorted({user_id for user_id in (payload.assignee_ids or []) if user_id})
            if not normalized_user_ids:
                raise HTTPException(status_code=400, detail="Stage must keep at least one assignee")

            assignee_users = (
                db.query(User).options(defer(User.avatar))
                .filter(User.id.in_(normalized_user_ids), User.is_active == True)
                .all()
            )
            assignee_users_by_id = {user.id: user for user in assignee_users}
            missing_assignee_ids = sorted(set(normalized_user_ids) - set(assignee_users_by_id))
            if missing_assignee_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Workflow assignees not found or inactive: {', '.join(str(user_id) for user_id in missing_assignee_ids)}",
                )

            (
                db.query(TaskStageAssignee)
                .filter(TaskStageAssignee.stage_id == stage.id, TaskStageAssignee.role == WORKFLOW_ASSIGNEE_ROLE)
                .update({TaskStageAssignee.is_active: False}, synchronize_session=False)
            )
            for index, assignee_id in enumerate(normalized_user_ids):
                db.add(
                    TaskStageAssignee(
                        stage_id=stage.id,
                        user_id=assignee_id,
                        role=WORKFLOW_ASSIGNEE_ROLE,
                        is_primary=index == 0,
                        is_active=True,
                        assigned_at=datetime.utcnow(),
                    )
                )
                ensure_participant(db, task.id, assignee_id, ParticipantRole.ASSIGNEE)

        if payload.approval_mode is not None:
            stage.approval_mode = _normalize_approval_mode(payload.approval_mode)

        if payload.approver_ids is not None:
            normalized_approver_ids = sorted({user_id for user_id in (payload.approver_ids or []) if user_id})
            if normalized_approver_ids:
                approver_users = (
                    db.query(User).options(defer(User.avatar))
                    .filter(User.id.in_(normalized_approver_ids), User.is_active == True)
                    .all()
                )
                approver_users_by_id = {user.id: user for user in approver_users}
                missing_approver_ids = sorted(set(normalized_approver_ids) - set(approver_users_by_id))
                if missing_approver_ids:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Workflow approvers not found or inactive: {', '.join(str(user_id) for user_id in missing_approver_ids)}",
                    )

            # Replacing the approver list resets everyone's vote - see
            # TaskStageAssignee.approved_at's docstring on why a stale
            # approval must never carry over to a different approver set.
            (
                db.query(TaskStageAssignee)
                .filter(TaskStageAssignee.stage_id == stage.id, TaskStageAssignee.role == WORKFLOW_APPROVER_ROLE)
                .update({TaskStageAssignee.is_active: False, TaskStageAssignee.approved_at: None}, synchronize_session=False)
            )
            for approver_id in normalized_approver_ids:
                db.add(
                    TaskStageAssignee(
                        stage_id=stage.id,
                        user_id=approver_id,
                        role=WORKFLOW_APPROVER_ROLE,
                        is_primary=False,
                        is_active=True,
                        assigned_at=datetime.utcnow(),
                    )
                )
                ensure_participant(db, task.id, approver_id, ParticipantRole.APPROVER)
        elif payload.approval_mode is not None:
            # Mode alone changed (approver list untouched) - still reset
            # votes so an "all" switch doesn't inherit approvals cast under
            # a different mode (e.g. a lone "any" approval that already
            # finished the stage would never reach here, but a still-open
            # stage's partial "all" votes should restart under the new rule).
            (
                db.query(TaskStageAssignee)
                .filter(TaskStageAssignee.stage_id == stage.id, TaskStageAssignee.role == WORKFLOW_APPROVER_ROLE)
                .update({TaskStageAssignee.approved_at: None}, synchronize_session=False)
            )

        stage.updated_at = datetime.utcnow()
        db.flush()
        _sync_task_workflow_summary(task, db, now=datetime.utcnow())
        db.commit()
        _await_from_thread(invalidate_task_lane_b_cache, include_assets=False)

        current_submission = (
            db.query(TaskStageSubmission)
            .filter(TaskStageSubmission.stage_id == stage.id, TaskStageSubmission.is_current == True)
            .first()
        )
        return {
            "success": True,
            "message": "Workflow stage updated",
            "stage": _serialize_task_stage(_get_task_workflow_stage(stage.id, task.id, db), current_submission),
            "task": serialize_task(task, db, current_user),
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        _raise_task_error(exc)


def _parse_task_date_bound(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO date/datetime list-filter query param into a UTC-naive datetime.

    Accepts a bare calendar date ("2025-07-15") or a full ISO timestamp
    (optionally trailing "Z"). The client sends the local-day boundaries already
    converted to UTC; a bare date is treated as UTC midnight.
    """
    text = f"{value or ''}".strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date filter value")
    return normalize_to_utc_naive(parsed)


def _apply_task_date_window(query, date_from: Optional[str], date_to: Optional[str]):
    """Restrict a Task query to rows whose [created_at, updated_at] activity
    interval intersects the [date_from, date_to] window. Either bound is
    optional. Used by the inbox/outbox/all list endpoints so a date search
    reaches the whole table instead of only the current page.
    """
    lower = _parse_task_date_bound(date_from)
    upper = _parse_task_date_bound(date_to)
    if lower is not None:
        query = query.filter(func.coalesce(Task.updated_at, Task.created_at) >= lower)
    if upper is not None:
        query = query.filter(Task.created_at <= upper)
    return query


@cache_response(ttl=15, vary_by_user=True, namespace="tasks_inbox")
def get_inbox(
    request: Request,
    include_read: bool = Query(True),
    q: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    page: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    profile_enabled = _inbox_profile_logging_enabled()
    started_at = perf_counter()

    review_statuses_for_creator = [
        TaskStatus.SUBMITTED,
        TaskStatus.NEED_IMPROVEMENT,
        TaskStatus.APPROVED,
        TaskStatus.COMPLETED,
    ]
    legacy_hod_approved_for_creator = and_(
        Task.status == TaskStatus.FORWARDED,
        Task.workflow_stage == "hod_approved",
        or_(
            Task.submitted_at.isnot(None),
            Task.submitted_by.isnot(None),
            Task.result_text.isnot(None),
        ),
    )
    tasks = (
        db.query(Task)
        .options(*_task_list_loader_options())
        .outerjoin(
            TaskParticipant,
            (TaskParticipant.task_id == Task.id) & (TaskParticipant.user_id == current_user.id),
        )
        .filter(
            Task.is_deleted == False,
            or_(
                # Standard inbox visibility for participants (excluding creator role-only rows)
                (
                    (TaskParticipant.user_id == current_user.id)
                    & (TaskParticipant.is_active == True)
                    & (TaskParticipant.role != ParticipantRole.CREATOR)
                    & ~(
                        (TaskParticipant.role == ParticipantRole.HOD)
                        & (Task.workflow_stage == "pending_creator_hod")
                    )
                ),
                # Creator inbox visibility only for review/result states
                (
                    (Task.creator_id == current_user.id)
                    & (
                        Task.status.in_(review_statuses_for_creator)
                        | legacy_hod_approved_for_creator
                    )
                ),
            ),
        )
    )

    if not include_read:
        tasks = tasks.filter(TaskParticipant.is_read == False)
    if status and status.strip().lower() != "all":
        tasks = tasks.filter(Task.status == _status_filter(status))
    if q:
        like_q = f"%{q}%"
        tasks = tasks.filter(
            or_(
                Task.title.ilike(like_q),
                Task.description.ilike(like_q),
                Task.task_number.ilike(like_q),
                Task.project_id.ilike(like_q),
            )
        )

    tasks = _apply_task_date_window(tasks, date_from, date_to)

    task_rows = (
        tasks.distinct()
        .order_by(Task.updated_at.desc())
        .offset(page * limit)
        .limit(limit + 1)
        .all()
    )
    query_ms = (perf_counter() - started_at) * 1000
    has_more = len(task_rows) > limit
    if has_more:
        task_rows = task_rows[:limit]

    # Keep inbox fetch read-only. Marking tasks seen/read is handled by the
    # dedicated action endpoint when the user explicitly opens a task.
    write_ms = 0.0
    repaired_any = False
    for task in task_rows:
        if _repair_workflow_submission_if_needed(task, db):
            repaired_any = True
        if _repair_legacy_hod_approval_if_needed(task):
            repaired_any = True
    if repaired_any:
        db.commit()

    serialize_started_at = perf_counter()
    result = serialize_task_list(task_rows, db, current_user)
    serialize_ms = (perf_counter() - serialize_started_at) * 1000

    unread_started_at = perf_counter()
    unread_count = TaskHelpers.get_unread_count(current_user.id, db)
    unread_ms = (perf_counter() - unread_started_at) * 1000

    total_ms = (perf_counter() - started_at) * 1000
    if profile_enabled:
        print(
            "[INBOX_PROFILE] "
            f"user_id={current_user.id} "
            f"page={page} limit={limit} tasks={len(task_rows)} has_more={has_more} "
            f"query_ms={query_ms:.2f} write_ms={write_ms:.2f} "
            f"serialize_ms={serialize_ms:.2f} unread_ms={unread_ms:.2f} total_ms={total_ms:.2f}"
        )

    return {
        "success": True,
        "count": len(result),
        "unreadCount": unread_count,
        "page": page,
        "limit": limit,
        "hasMore": has_more,
        "data": result,
    }


@cache_response(ttl=15, vary_by_user=True, namespace="tasks_outbox")
def get_outbox(
    request: Request,
    q: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    page: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    query = db.query(Task).options(*_task_list_loader_options()).filter(
        Task.is_deleted == False,
        or_(
            Task.creator_id == current_user.id,
            Task.submitted_by == current_user.id,
        ),
    )
    if q:
        like_q = f"%{q}%"
        query = query.filter(
            or_(
                Task.title.ilike(like_q),
                Task.task_number.ilike(like_q),
                Task.project_id.ilike(like_q),
            )
        )

    query = _apply_task_date_window(query, date_from, date_to)

    tasks = (
        query.order_by(Task.updated_at.desc())
        .offset(page * limit)
        .limit(limit + 1)
        .all()
    )
    has_more = len(tasks) > limit
    if has_more:
        tasks = tasks[:limit]
    repaired_any = False
    for task in tasks:
        if _repair_legacy_hod_approval_if_needed(task):
            repaired_any = True
    if repaired_any:
        db.commit()
    return {
        "success": True,
        "count": len(tasks),
        "page": page,
        "limit": limit,
        "hasMore": has_more,
        "data": serialize_task_list(
            tasks,
            db,
            current_user,
            include_comment_counts=False,
            include_forward_history=False,
            include_seen_by=False,
        ),
    }


def get_my_active_tasks_for_generation(
    request: Request,
    usage_ticket: Optional[str] = Query(None),
    extension_ticket: Optional[str] = Query(None),
    tool_slug: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    x_usage_ticket: Optional[str] = Header(None, alias="X-Usage-Ticket"),
    x_extension_ticket: Optional[str] = Header(None, alias="X-Extension-Ticket"),
):
    """Populates the mandatory pre-generation "select a task" picker (see
    browser-extension/tool-hub-autologin/content-freepik-task-modal.js and
    content-kling-task-modal.js).

    Called directly by the browser extension's background script from
    freepik.com or kling.ai - a different origin than our dashboard, so there
    is no dashboard session cookie to rely on. Identity is resolved from the
    same launch ticket every other capture endpoint for that tool already
    uses (_resolve_usage_event_actor raises 400/403/410 itself on a missing,
    forged, or expired ticket - the picker's "Session expired" state).
    """
    tool = resolve_generation_gate_tool(db, tool_slug)
    if not tool:
        raise HTTPException(status_code=503, detail="Tool is not configured")

    # LEAK-009 (round 10): tickets from headers first (kept out of access logs); the
    # query form still works for extensions released before the change.
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=x_usage_ticket or usage_ticket or "",
        extension_ticket=x_extension_ticket or extension_ticket or "",
    )

    tasks = get_active_tasks_for_user(db, current_user.id)
    return {
        "success": True,
        "count": len(tasks),
        "tasks": [
            {
                "id": task.id,
                "title": task.title,
                "status": task.status.value if task.status else None,
                "priority": task.priority.value if task.priority else None,
                "department": task.to_department,
                # These are always the caller's own active-assignment list, so
                # the "current assignee" the picker shows is always the user
                # who is about to generate - not a separate lookup.
                "assignee": current_user.name,
            }
            for task in tasks
        ],
    }


@cache_response(ttl=60, vary_by_user=True, namespace="tasks_all")
def get_all_user_tasks(
    request: Request,
    status: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    task_id: Optional[str] = Query(None),
    project_id: Optional[str] = Query(None),
    user_id: Optional[int] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    page: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    scoped_user_id = user_id if user_id is not None else current_user.id
    if user_id is not None and user_id != current_user.id and not has_any_role(current_user, {"super_admin", "hod", "faculty"}):
        raise HTTPException(status_code=403, detail="Permission denied")
    scoped_user = current_user
    if scoped_user_id != current_user.id:
        scoped_user = db.query(User).filter(User.id == scoped_user_id).first()
        if not scoped_user:
            raise HTTPException(status_code=404, detail="User not found")

    tracking_participant = aliased(TaskParticipant)
    scoped_stage = aliased(TaskStage)
    scoped_stage_assignee = aliased(TaskStageAssignee)
    query = (
        db.query(Task)
        .options(*_task_list_loader_options())
        .outerjoin(
            tracking_participant,
            and_(
                tracking_participant.task_id == Task.id,
                tracking_participant.user_id == scoped_user_id,
                tracking_participant.is_active == True,
            ),
        )
        .outerjoin(scoped_stage, scoped_stage.task_id == Task.id)
        .outerjoin(
            scoped_stage_assignee,
            and_(
                scoped_stage_assignee.stage_id == scoped_stage.id,
                scoped_stage_assignee.user_id == scoped_user_id,
                scoped_stage_assignee.is_active == True,
                scoped_stage_assignee.role == WORKFLOW_ASSIGNEE_ROLE,
            ),
        )
        .filter(
            Task.is_deleted == False,
            Task.status != TaskStatus.DRAFT,
            or_(
                Task.creator_id == scoped_user_id,
                Task.submitted_by == scoped_user_id,
                tracking_participant.id.isnot(None),
                scoped_stage_assignee.id.isnot(None),
            ),
        )
        .distinct()
    )

    if status and status.strip().lower() != "all":
        query = query.filter(Task.status == _status_filter(status))
    if task_id:
        query = query.filter(Task.task_number.ilike(f"%{task_id}%"))
    if project_id:
        query = query.filter(Task.project_id.ilike(f"%{project_id}%"))
    if q:
        like_q = f"%{q}%"
        creator_user = aliased(User)
        search_participant = aliased(TaskParticipant)
        participant_user = aliased(User)
        query = (
            query.join(creator_user, creator_user.id == Task.creator_id)
            .outerjoin(search_participant, search_participant.task_id == Task.id)
            .outerjoin(participant_user, participant_user.id == search_participant.user_id)
            .filter(
                or_(
                    Task.title.ilike(like_q),
                    Task.description.ilike(like_q),
                    Task.task_number.ilike(like_q),
                    Task.project_id.ilike(like_q),
                    Task.project_name.ilike(like_q),
                    Task.from_department.ilike(like_q),
                    Task.to_department.ilike(like_q),
                    creator_user.name.ilike(like_q),
                    participant_user.name.ilike(like_q),
                )
            )
            .distinct()
        )

    query = _apply_task_date_window(query, date_from, date_to)

    tasks = (
        query.order_by(Task.updated_at.desc())
        .offset(page * limit)
        .limit(limit + 1)
        .all()
    )
    has_more = len(tasks) > limit
    if has_more:
        tasks = tasks[:limit]
    repaired_any = False
    for task in tasks:
        if _repair_legacy_hod_approval_if_needed(task):
            repaired_any = True
    if repaired_any:
        db.commit()
    return {
        "success": True,
        "count": len(tasks),
        "page": page,
        "limit": limit,
        "hasMore": has_more,
        "tasks": serialize_task_list(tasks, db, scoped_user),
    }


@cache_response(ttl=180, vary_by_user=False, namespace="tasks_reference_suggestions")
def get_task_reference_suggestions(
    request: Request,
    limit: int = Query(300, ge=50, le=500),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    rows = (
        db.query(
            Task.task_number,
            Task.project_id,
            Task.project_id_raw,
            Task.project_id_hex,
            Task.project_name,
        )
        .filter(Task.is_deleted == False)
        .order_by(Task.updated_at.desc())
        .limit(max(limit * 4, 200))
        .all()
    )

    task_id_suggestions: List[str] = []
    project_id_suggestions: List[str] = []
    project_name_suggestions: List[str] = []
    known_projects: Dict[str, dict] = {}
    seen_task_ids: Set[str] = set()
    seen_project_ids: Set[str] = set()

    for row in rows:
        task_number = f"{row.task_number or ''}".strip()
        if task_number and task_number not in seen_task_ids and len(task_id_suggestions) < limit:
            seen_task_ids.add(task_number)
            task_id_suggestions.append(task_number)

        project_id = f"{row.project_id or ''}".strip()
        if project_id and project_id not in seen_project_ids and len(project_id_suggestions) < limit:
            seen_project_ids.add(project_id)
            project_id_suggestions.append(project_id)

        project_name = f"{row.project_name or ''}".strip()
        if project_name:
            project_key = project_name.lower()
            if project_key not in known_projects:
                known_projects[project_key] = {
                    "projectName": project_name,
                    "projectId": project_id,
                    "projectIdRaw": row.project_id_raw or "",
                    "projectIdHex": row.project_id_hex or "",
                }
            elif not known_projects[project_key].get("projectId") and project_id:
                known_projects[project_key] = {
                    "projectName": project_name,
                    "projectId": project_id,
                    "projectIdRaw": row.project_id_raw or "",
                    "projectIdHex": row.project_id_hex or "",
                }

    project_name_suggestions = sorted(
        (project["projectName"] for project in known_projects.values()),
        key=lambda value: value.lower(),
    )[:limit]

    return {
        "success": True,
        "taskIdSuggestions": task_id_suggestions,
        "projectIdSuggestions": project_id_suggestions,
        "projectNameSuggestions": project_name_suggestions,
        "knownProjects": known_projects,
    }


@cache_response(ttl=90, vary_by_user=False, namespace="tasks_assets")
def get_task_assets(
    request: Request,
    # Round 11 (PERF-R11-B2-06s): bounded - a huge offset walked the whole table per request.
    offset: int = Query(0, ge=0, le=5000),
    limit: int = Query(60, ge=1, le=120),
    media_type: str = Query("all"),
    department: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    sort: str = Query("latest"),
    cursor: Optional[str] = Query(None),
    include_totals: bool = Query(False),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
    _rmw_access: User = Depends(require_rmw_data_access),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    started_at = perf_counter()

    normalized_media_type = (media_type or "all").strip().lower()
    if normalized_media_type not in ASSET_MEDIA_TYPES:
        raise HTTPException(status_code=400, detail="Invalid media type")

    normalized_sort = (sort or "latest").strip().lower()
    if normalized_sort not in ASSET_SORT_OPTIONS:
        raise HTTPException(status_code=400, detail="Invalid sort option")

    normalized_department = (department or "").strip() or None

    asset_payload = _list_assets_from_tasks(
        db,
        current_user=current_user,
        offset=offset,
        limit=limit,
        media_type=normalized_media_type,
        department=normalized_department,
        query=q,
        sort_by=normalized_sort,
        cursor=cursor,
        include_totals=include_totals,
    )
    latency_ms = round((perf_counter() - started_at) * 1000, 2)
    return {"success": True, **asset_payload, "latencyMs": latency_ms}


@cache_response(ttl=60, vary_by_user=True, namespace="tasks_assets_directory_groups")
def get_task_asset_directory_groups(
    request: Request,
    group_by: str = Query(...),
    media_type: str = Query("all"),
    department: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    sort: str = Query("latest"),
    uploader_key: Optional[str] = Query(None),
    date_key: Optional[str] = Query(None),
    project_key: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
    _rmw_access: User = Depends(require_rmw_data_access),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    started_at = perf_counter()

    normalized_media_type = (media_type or "all").strip().lower()
    if normalized_media_type not in ASSET_MEDIA_TYPES:
        raise HTTPException(status_code=400, detail="Invalid media type")

    normalized_sort = (sort or "latest").strip().lower()
    if normalized_sort not in ASSET_SORT_OPTIONS:
        raise HTTPException(status_code=400, detail="Invalid sort option")

    normalized_department = (department or "").strip() or None

    directory_payload = _list_task_asset_directory_groups(
        db,
        current_user=current_user,
        group_by=group_by,
        media_type=normalized_media_type,
        department=normalized_department,
        query=q,
        sort_by=normalized_sort,
        uploader_key=uploader_key,
        date_key=date_key,
        project_key=project_key,
    )
    latency_ms = round((perf_counter() - started_at) * 1000, 2)
    return {"success": True, **directory_payload, "latencyMs": latency_ms}


@cache_response(ttl=60, vary_by_user=True, namespace="tasks_assets_directory_files")
def get_task_asset_directory_files(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(60, ge=1, le=120),
    media_type: str = Query("all"),
    department: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    sort: str = Query("latest"),
    uploader_key: Optional[str] = Query(None),
    date_key: Optional[str] = Query(None),
    project_key: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
    _rmw_access: User = Depends(require_rmw_data_access),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    started_at = perf_counter()

    normalized_media_type = (media_type or "all").strip().lower()
    if normalized_media_type not in ASSET_MEDIA_TYPES:
        raise HTTPException(status_code=400, detail="Invalid media type")

    normalized_sort = (sort or "latest").strip().lower()
    if normalized_sort not in ASSET_SORT_OPTIONS:
        raise HTTPException(status_code=400, detail="Invalid sort option")

    normalized_department = (department or "").strip() or None

    files_payload = _list_task_asset_directory_files(
        db,
        current_user=current_user,
        offset=offset,
        limit=limit,
        media_type=normalized_media_type,
        department=normalized_department,
        query=q,
        sort_by=normalized_sort,
        uploader_key=uploader_key,
        date_key=date_key,
        project_key=project_key,
    )
    latency_ms = round((perf_counter() - started_at) * 1000, 2)
    return {"success": True, **files_payload, "latencyMs": latency_ms}


@cache_response(ttl=30, vary_by_user=True, namespace="tasks_unread")
def get_unread_count(
    request: Request,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    started_at = perf_counter()
    unread_count = TaskHelpers.get_unread_count(current_user.id, db)
    if _inbox_profile_logging_enabled():
        elapsed_ms = (perf_counter() - started_at) * 1000
        print(f"[INBOX_PROFILE] unread_count user_id={current_user.id} total_ms={elapsed_ms:.2f}")
    return {"success": True, "unreadCount": unread_count}


def mark_task_seen(
    task_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    is_visible = task.creator_id == current_user.id or user_is_participant(task_id, current_user.id, None, db)
    if not is_visible:
        raise HTTPException(status_code=403, detail="Permission denied")

    mark_seen(db, task_id, current_user.id)

    # A user can hold several roles on one task (creator+assignee,
    # approver+assignee after a forward, ...). The unread count is a DISTINCT
    # count over rows where is_read is False, so marking only the first row
    # leaves the task counted as unread forever. Mark every active row.
    participations = (
        db.query(TaskParticipant)
        .filter(
            TaskParticipant.task_id == task_id,
            TaskParticipant.user_id == current_user.id,
            TaskParticipant.is_active == True,
        )
        .all()
    )
    now = datetime.utcnow()
    for participation in participations:
        if not participation.is_read:
            participation.is_read = True
            participation.read_at = now

    # Notifications live in their own table, so opening the task left its
    # "task received / started / approved" entries unread and the notification
    # badge never cleared. Reading the task reads its notifications too.
    (
        db.query(TaskNotification)
        .filter(
            TaskNotification.task_id == task_id,
            TaskNotification.user_id == current_user.id,
            TaskNotification.is_read == False,
        )
        .update({"is_read": True, "read_at": now}, synchronize_session=False)
    )

    db.commit()
    _await_from_thread(invalidate_pattern, TASK_UNREAD_CACHE_PATTERN)
    _await_from_thread(invalidate_pattern, TASK_INBOX_CACHE_PATTERN)
    # Round 11 (BUG-R11-B2-04): the task's notifications were just marked read - the bell too.
    _await_from_thread(invalidate_pattern, TASK_NOTIFICATIONS_CACHE_PATTERN)
    _await_from_thread(invalidate_pattern, TASK_OUTBOX_UNREAD_CACHE_PATTERN)
    queue_edge_cache_purge(("tasks_unread:", "tasks_inbox:", "tasks_notifications:", "tasks_outbox_unread:"))
    return {"success": True, "taskId": task_id}


def get_forward_targets(
    task_id: Optional[int] = Query(None),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    # Round 11 (PERF-R11-B2-04): the forward dialog never shows photos - don't load every user's.
    users_query = db.query(User).options(defer(User.avatar)).filter(
        User.is_active == True,
        User.id != current_user.id,
    )

    # When forwarding from a task, do not suggest already-active participants.
    if task_id is not None:
        existing_participants = (
            db.query(TaskParticipant.user_id)
            .filter(
                TaskParticipant.task_id == task_id,
                TaskParticipant.is_active == True,
            )
            .all()
        )
        existing_ids = {row[0] for row in existing_participants}
        if existing_ids:
            users_query = users_query.filter(~User.id.in_(existing_ids))

    users = users_query.order_by(User.department.asc(), User.name.asc()).all()
    return {
        "success": True,
        "count": len(users),
        "users": [
            {
                "id": u.id,
                "name": (u.name or u.email or f"User #{u.id}"),
                "email": u.email,
                "department": u.department,
                "position": u.position,
                "roles": sorted(list(role_set(u))),
            }
            for u in users
        ],
    }


NOTIFICATION_WS_KEEPALIVE_SECONDS = 25   # under any proxy idle timeout (nginx default 60 s)


# BUG-024 (round 7): closing BEFORE accept() becomes an HTTP 403 handshake
# failure in uvicorn, and the browser only ever sees close code 1006 - so the
# client's "session refused" branch never ran and a logged-out tab reconnected
# forever. Accept first, then close with an application code the client reads.
WS_CLOSE_SESSION_REFUSED = 4401   # no / invalid / revoked session -> client checks and logs out
WS_CLOSE_TRY_AGAIN_LATER = 1013   # server-side trouble (DB busy) -> client just reconnects later


async def _refuse_websocket(websocket: WebSocket, code: int, subprotocol: Optional[str]) -> None:
    try:
        await websocket.accept(subprotocol=subprotocol)
        await websocket.close(code=code)
    except Exception:  # noqa: BLE001 - the client already went away
        pass


def _extract_websocket_ticket(websocket: WebSocket) -> Optional[str]:
    """Round 10: a short-lived socket ticket (GET /api/tasks/ws/ticket) for a tab that
    has no session token in storage - see auth.create_ws_ticket."""
    for value in (websocket.headers.get("sec-websocket-protocol") or "").split(","):
        value = value.strip()
        if value.startswith("rmw-ticket."):
            return value.removeprefix("rmw-ticket.").strip() or None
    return None


async def ws_ticket(
    request: Request,
    session_id: Optional[str] = Cookie(None, alias="session_id"),
    x_session_id: Optional[str] = Header(None, alias="X-Session-Id"),
):
    """A 60 s ticket for the notifications socket, for the signed-in session (cookie or
    header). Round 10: tabs without a stored token were refused on every reconnect.

    No database work here (load check: 100 at once on the pooler queued for up to 26 s):
    the session's signature, age and device are checked from the token itself, and the
    socket checks logout / revoke / deactivation in the database when it connects.
    async + no sync dependency: it never waits in the worker threadpool behind requests
    that are waiting for a database connection."""
    from auth import create_ws_ticket, create_session_fingerprint

    session_token = get_request_session_token(session_id, x_session_id)
    if not session_token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    # Round 11 (SEC-R11-B1-03): decoding the session reads Redis with the SYNC client (2 s
    # timeouts, reconnect probe) - run it on a thread, never on the event loop. No database
    # work is involved, so this never waits behind requests holding pool connections.
    ticket = await run_in_threadpool(
        create_ws_ticket, session_token, create_session_fingerprint(request.headers.get("user-agent"))
    )
    return {"success": True, "ticket": ticket, "expiresIn": 60}


async def notifications_ws(websocket: WebSocket):
    session_id, selected_subprotocol = _extract_websocket_session_token(websocket)
    ticket = None if session_id else _extract_websocket_ticket(websocket)
    if ticket:
        selected_subprotocol = "rmw-session"
    if not session_id and not ticket:
        await _refuse_websocket(websocket, WS_CLOSE_SESSION_REFUSED, selected_subprotocol)
        return

    # In the request threadpool: on the event loop, a lookup waiting on a full
    # connection pool would freeze every request in this worker.
    def _verify_user_id(recheck: bool = False) -> int:
        from auth import verify_ws_ticket

        db = OperationalSessionLocal()
        try:
            if session_id:
                return verify_session_token(session_id, db)
            # recheck: the ticket's 60 s limit is for connecting only (round 10).
            return verify_ws_ticket(ticket, db, recheck=recheck)
        finally:
            db.close()

    try:
        user_id = await run_in_threadpool(_verify_user_id)
    except HTTPException as exc:
        code = WS_CLOSE_SESSION_REFUSED if exc.status_code == 401 else WS_CLOSE_TRY_AGAIN_LATER
        await _refuse_websocket(websocket, code, selected_subprotocol)
        return
    except Exception:  # noqa: BLE001 - pool timeout, DB down: not the user's fault
        await _refuse_websocket(websocket, WS_CLOSE_TRY_AGAIN_LATER, selected_subprotocol)
        return

    if not await notification_hub.connect(user_id, websocket, selected_subprotocol):
        return

    async def _keepalive():
        # The server's own beat: a background browser tab only pings about
        # once a minute (Chrome throttles its timers), which lets a 60 s proxy
        # idle timeout (nginx's default) cut the socket - the live logs showed
        # ~9 reconnects a minute from one office. "pong" is what browsers
        # already ignore (and count as a sign of life).
        recheck_every = _ws_int_env("NOTIFICATION_WS_RECHECK_SECONDS", 300, 30)
        last_check = time.monotonic()
        try:
            while True:
                await asyncio.sleep(NOTIFICATION_WS_KEEPALIVE_SECONDS)
                await websocket.send_text("pong")
                # Round 9 (SEC-B2-02): the session was only checked at connect, so
                # after logout / revoke / deactivation an open socket kept getting
                # DMs, group messages and task events. Re-check it periodically.
                if time.monotonic() - last_check >= recheck_every:
                    last_check = time.monotonic()
                    try:
                        await run_in_threadpool(_verify_user_id, True)
                    except HTTPException as exc:
                        if exc.status_code == 401:
                            notification_hub.disconnect(user_id, websocket)
                            await websocket.close(code=WS_CLOSE_SESSION_REFUSED)
                            return
                    except Exception:  # noqa: BLE001 - DB trouble: keep the socket, check next time
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the socket closed; the receive loop ends too
            return

    keepalive = asyncio.create_task(_keepalive())
    try:
        while True:
            message = await websocket.receive_text()
            # The browser pings every ~20 s and treats an unanswered ping as a
            # dead connection (sleep, Wi-Fi switch, proxy idle timeout) so it can
            # reconnect instead of silently missing notifications.
            if message == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Notification socket closed with an error for user_id=%s", user_id, exc_info=True)
    finally:
        keepalive.cancel()
        notification_hub.disconnect(user_id, websocket)


def assign_task_members(
    task_id: int,
    payload: TaskAssignPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    # BUG-017: a completed, cancelled or rejected task can't be reopened by
    # assigning or forwarding it (that silently undid the terminal state).
    if task.status in TASK_TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"This task is already {task.status.value} and can't be assigned.")
    ensure_task_not_held(task)
    if not can_assign(current_user, task):
        raise HTTPException(status_code=403, detail="Permission denied")
    if _is_workflow_task(task):
        raise HTTPException(
            status_code=400,
            detail="This task uses workflow stages. Update the stage assignees instead of using generic assignment.",
        )

    if not task.task_number:
        date_part = datetime.utcnow().strftime("%Y%m%d")
        project_hex = to_hex4(task.project_name or task.title)
        customer_hex = to_hex4(((task.metadata_json or {}).get("customerName")) or (task.to_department or "dept"))
        candidate = f"TASK-{project_hex}-{date_part}-{customer_hex}"
        suffix = 1
        while db.query(Task).filter(Task.task_number == candidate).first():
            candidate = f"TASK-{project_hex}-{date_part}-{customer_hex}-{suffix:02d}"
            suffix += 1
        task.task_number = candidate
        task.task_id_project_hex = project_hex
        task.task_id_customer_hex = customer_hex

    if not task.project_id:
        project_name = task.project_name or "Project"
        customer = (task.metadata_json or {}).get("customerName") or (task.to_department or "Dept")
        date_part = datetime.utcnow().strftime("%Y%m%d")
        task.project_id = f"PROJ-{to_hex4(project_name)}-{date_part}-{to_hex4(customer)}"
        task.project_id_raw = f"{project_name}{date_part}{customer}"
        task.project_id_hex = hashlib.sha1(task.project_id_raw.encode("utf-8")).hexdigest().upper()[:16]

    requested_assignee_ids = sorted({int(user_id) for user_id in (payload.assignee_ids or []) if int(user_id or 0) > 0})
    if not requested_assignee_ids:
        raise HTTPException(status_code=400, detail="Select at least one assignee")

    assignee_users = (
        db.query(User).options(defer(User.avatar))
        .filter(User.id.in_(requested_assignee_ids), User.is_active == True)
        .all()
    )
    assignee_users_by_id = {user.id: user for user in assignee_users}
    missing_assignee_ids = [user_id for user_id in requested_assignee_ids if user_id not in assignee_users_by_id]
    department_mismatch_ids = [
        user.id
        for user in assignee_users
        if task.to_department and user.department != task.to_department
    ]
    valid_assignee_users = [
        assignee_users_by_id[user_id]
        for user_id in requested_assignee_ids
        if user_id in assignee_users_by_id and user_id not in set(department_mismatch_ids)
    ]

    if not valid_assignee_users:
        skipped_parts = []
        if missing_assignee_ids:
            skipped_parts.append(f"inactive/not found: {', '.join(str(user_id) for user_id in missing_assignee_ids)}")
        if department_mismatch_ids:
            skipped_parts.append(f"outside task department {task.to_department}: {', '.join(str(user_id) for user_id in department_mismatch_ids)}")
        detail = "No selected assignees can receive this task"
        if skipped_parts:
            detail = f"{detail} ({'; '.join(skipped_parts)})"
        raise HTTPException(status_code=400, detail=detail)

    added = []
    for user in valid_assignee_users:

        ensure_participant(db, task.id, user.id, ParticipantRole.ASSIGNEE)
        added.append(user.id)
        create_notification(
            db,
            task,
            user.id,
            "assigned",
            f"Task Assigned: {task.title}",
            payload.comments or "You have been assigned a task",
            actor=current_user,
        )

    task.current_assignee_ids_json = added
    task.status = TaskStatus.ASSIGNED
    task.workflow_stage = "assigned"
    task.result_edit_locked = False
    task.updated_at = datetime.utcnow()

    add_history(
        db,
        task,
        current_user.id,
        "assigned",
        TaskStatus.ASSIGNED.value,
        payload.comments or f"Assigned to {len(added)} member(s)",
        {"assigneeIds": added, "taskNumber": task.task_number, "projectId": task.project_id},
    )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)

    return {
        "success": True,
        "message": "Task assigned",
        "assignedUserIds": added,
        "skippedUserIds": {
            "inactiveOrMissing": missing_assignee_ids,
            "departmentMismatch": department_mismatch_ids,
        },
        "taskNumber": task.task_number,
        "projectId": task.project_id,
    }


def submit_task(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ensure_task_not_held(task)
    if _is_workflow_task(task):
        try:
            result = _submit_workflow_stage(task, payload, db, current_user)
            _await_from_thread(invalidate_task_lane_b_cache)
            return result
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            _raise_task_error(exc)

    is_assignee = user_is_participant(task.id, current_user.id, ParticipantRole.ASSIGNEE, db)
    is_creator_assignee = _is_creator_assignee(task, current_user.id, db)
    if not is_assignee:
        raise HTTPException(status_code=403, detail="Only assignee can submit")
    submission_mode = _get_task_submission_mode(task)
    viewer_already_submitted = _task_worker_has_submitted(task, current_user.id)
    if viewer_already_submitted and task.result_edit_locked and not is_creator_assignee:
        raise HTTPException(status_code=400, detail="Submitted result is locked while the task is under review")
    if task.status != TaskStatus.IN_PROGRESS and not (
        is_creator_assignee and viewer_already_submitted and task.status == TaskStatus.SUBMITTED
    ):
        raise HTTPException(status_code=400, detail="Start the task before submitting")
    verify_attachments(db, current_user, payload.result_attachments)  # round 9 (SEC-B1-04): only files you uploaded or can already open
    has_result_update = bool(payload.result_text or payload.result_links or payload.result_attachments)
    submission_mode = _get_task_submission_mode(task)
    assigned_user_ids = [
        row.user_id
        for row in db.query(TaskParticipant.user_id)
        .filter(
            TaskParticipant.task_id == task.id,
            TaskParticipant.role == ParticipantRole.ASSIGNEE,
            TaskParticipant.is_active == True,
        )
        .all()
        if row.user_id
    ]
    if len(set(assigned_user_ids)) > 1 and not _task_worker_has_started(task, current_user.id):
        raise HTTPException(status_code=400, detail="Start your part of this task before submitting")
    should_submit_task = submission_mode == TASK_SUBMISSION_MODE_ANY
    result_before = None
    if has_result_update:
        meta_before = dict(task.metadata_json or {})
        result_before = {
            "resultText": task.result_text,
            "resultVersion": task.result_version,
            "resultLinks": meta_before.get("resultLinks", []),
            "resultAttachments": meta_before.get("resultAttachments", []),
        }
    if has_result_update:
        now = datetime.utcnow()
        _record_task_worker_submission(
            task,
            current_user,
            payload,
            now,
            sync_global_result=submission_mode == TASK_SUBMISSION_MODE_ANY,
        )
        if submission_mode == TASK_SUBMISSION_MODE_ALL:
            submitted_user_ids = {
                int(user_id)
                for user_id, submission in _task_worker_submissions(task).items()
                if f"{submission.get('status') or ''}".lower() == "submitted" and str(user_id).isdigit()
            }
            should_submit_task = bool(assigned_user_ids) and set(assigned_user_ids).issubset(submitted_user_ids)
            if should_submit_task:
                meta = dict(task.metadata_json or {})
                meta["resultLinks"] = _normalize_result_links(payload.result_links)
                meta["resultAttachments"] = _normalize_result_attachments(payload.result_attachments)
                task.metadata_json = meta
                task.result_text = payload.result_text
    else:
        now = datetime.utcnow()

    if has_result_update:
        meta = dict(task.metadata_json or {})
        # Re-audit 2026-12-04 (same rule as edit_task_result): a resubmission
        # over an already-SUBMITTED task changes the result the approvers voted
        # on, so stale 'all'-mode votes must not let it complete unseen.
        if (
            task.status == TaskStatus.SUBMITTED
            and result_before is not None
            and (
                result_before.get("resultText") != task.result_text
                or result_before.get("resultLinks") != meta.get("resultLinks", [])
                or result_before.get("resultAttachments") != meta.get("resultAttachments", [])
            )
        ):
            _clear_task_approval_votes(task)
        db.add(
            TaskEditLog(
                task_id=task.id,
                user_id=current_user.id,
                edit_scope="result",
                before_json=result_before or {},
                after_json={
                    "resultText": task.result_text,
                    "resultVersion": task.result_version,
                    "resultLinks": meta.get("resultLinks", []),
                    "resultAttachments": meta.get("resultAttachments", []),
                },
                created_at=datetime.utcnow(),
            )
        )

    if not should_submit_task:
        task.status = TaskStatus.IN_PROGRESS
        task.workflow_stage = "worker_submission_pending"
        task.submitted_at = None
        task.submitted_by = None
        task.result_edit_locked = False
        task.updated_at = now
        add_history(
            db,
            task,
            current_user.id,
            "worker_submitted",
            TaskStatus.IN_PROGRESS.value,
            payload.comments or "Employee submitted their part",
            {
                "submissionMode": submission_mode,
                "submittedUserId": current_user.id,
                "submittedCount": _build_worker_submission_summary(
                    task,
                    [{"id": user_id} for user_id in assigned_user_ids],
                ).get("submitted"),
                "requiredCount": len(assigned_user_ids),
            },
        )
        create_notification(
            db,
            task,
            task.creator_id,
            "worker_submitted",
            f"Employee submitted: {task.title}",
            "One assigned employee submitted their part. Waiting for the remaining employees.",
            actor=current_user,
            metadata_json={
                "submissionMode": submission_mode,
                "submittedUserId": current_user.id,
                "pendingUserIds": [
                    user_id for user_id in assigned_user_ids if not _task_worker_has_submitted(task, user_id)
                ],
            },
        )
        db.commit()
        _await_from_thread(invalidate_task_lane_b_cache)
        return {"success": True, "message": "Your part was submitted. Waiting for the remaining assignees."}

    task.status = TaskStatus.SUBMITTED
    task.workflow_stage = "submitted_to_spoc"
    task.submitted_at = now
    task.submitted_by = current_user.id
    task.result_edit_locked = True
    task.updated_at = datetime.utcnow()

    add_history(db, task, current_user.id, "submitted", TaskStatus.SUBMITTED.value, payload.comments)

    spocs = db.query(User).options(defer(User.avatar)).filter(
        User.is_active == True,
        User.department == task.to_department,
        User.position.ilike("%spoc%"),
    ).all()
    for spoc in spocs:
        ensure_participant(db, task.id, spoc.id, ParticipantRole.SPOC)
        create_notification(
            db,
            task,
            spoc.id,
            "submitted",
            f"Task Submitted: {task.title}",
            "A task is awaiting your review.",
            actor=current_user,
        )

    # Creator should always receive submitted results for final review.
    create_notification(
        db,
        task,
        task.creator_id,
        "submitted",
        f"Task Submitted: {task.title}",
        "A submitted task is ready for your review.",
        actor=current_user,
    )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Task submitted for SPOC review"}


def start_task_work(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ensure_task_not_held(task)
    if _is_workflow_task(task):
        try:
            result = _start_workflow_stage(task, payload, db, current_user)
            _await_from_thread(invalidate_task_lane_b_cache)
            return result
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            _raise_task_error(exc)

    is_assignee = user_is_participant(task.id, current_user.id, ParticipantRole.ASSIGNEE, db)
    if not is_assignee:
        raise HTTPException(status_code=403, detail="Only assignee can start work")

    if task.status == TaskStatus.IN_PROGRESS and _task_worker_has_started(task, current_user.id):
        raise HTTPException(status_code=400, detail="You have already started your part of this task")
    if task.status not in {TaskStatus.PENDING, TaskStatus.FORWARDED, TaskStatus.ASSIGNED, TaskStatus.NEED_IMPROVEMENT, TaskStatus.IN_PROGRESS}:
        raise HTTPException(status_code=400, detail="Task cannot be started in current state")

    now = datetime.utcnow()
    _record_task_worker_started(task, current_user, now)
    # The rework has begun, so an improvement request can no longer be withdrawn.
    _clear_pending_improvement_request(task)
    task.status = TaskStatus.IN_PROGRESS
    task.workflow_stage = "in_progress"
    task.started_at = task.started_at or now
    task.result_edit_locked = False
    task.updated_at = now

    add_history(
        db,
        task,
        current_user.id,
        "started",
        TaskStatus.IN_PROGRESS.value,
        payload.comments or "Work started",
    )

    notified_users = {task.creator_id}
    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()
    for participant in participants:
        if participant.user_id != current_user.id:
            notified_users.add(participant.user_id)

    for user_id in notified_users:
        create_notification(
            db,
            task,
            user_id,
            "started",
            f"Task Started: {task.title}",
            payload.comments or f"{current_user.name} started working on this task.",
            actor=current_user,
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Task marked as in progress"}


def approve_task(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ensure_task_not_held(task)
    # No explicit stage_id on this generic endpoint - resolve whatever stage
    # is currently active so a designated approver (who may not otherwise
    # pass can_approve) is recognized here too. None when the task is fully
    # past its stages and waiting on final approval, which correctly falls
    # back to can_approve-only (final approval isn't scoped to one stage's
    # approver list).
    current_stage_for_permission = _get_current_workflow_stage(task, db) if _is_workflow_task(task) else None
    # Round 9 (SEC-B2-04): while FINAL approval is pending, current_stage_id still
    # points at the last stage, so that stage's designated approver passed here
    # and gave the final sign-off. Final approval is creator/HOD/SPOC only.
    if (task.metadata_json or {}).get(WORKFLOW_FINAL_PENDING_META_KEY):
        current_stage_for_permission = None
    if not can_approve_stage(current_user, task, current_stage_for_permission):
        raise HTTPException(status_code=403, detail="Permission denied")
    _repair_legacy_hod_approval_if_needed(task)
    if _is_workflow_task(task):
        try:
            result = _approve_workflow_stage(task, payload, db, current_user)
            _await_from_thread(invalidate_task_lane_b_cache)
            return result
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            _raise_task_error(exc)

    actor_roles = role_set(current_user)
    designated_approver_ids = _task_approver_ids(task)
    is_designated_approver = current_user.id in designated_approver_ids
    approval_mode = _get_task_approval_mode(task)
    # See _effective_required_approver_ids: folds the creator into the
    # required set whenever "require all" is on, regardless of whether
    # they're physically stored in approver_ids_json (HOD/admin creators
    # aren't). Shared with task serialization so the approve/complete
    # decision here and the progress shown on the task can never disagree.
    full_required_approver_ids = _effective_required_approver_ids(task)
    requires_all_designated_approvers = approval_mode == "all" and len(full_required_approver_ids) > 1
    is_required_voter = current_user.id in full_required_approver_ids

    if is_required_voter and requires_all_designated_approvers:
        votes = _record_task_approval_vote(task, current_user.id)
        if not votes >= full_required_approver_ids:
            add_history(
                db, task, current_user.id, "approved", task.status.value,
                payload.comments or f"Approved by {current_user.name} - awaiting other designated approvers",
            )
            post_system_comment(
                db, task, current_user.id,
                payload.comments or "Approved (awaiting other designated approvers)",
                "approved",
            )
            for pending_id in full_required_approver_ids:
                if pending_id in votes:
                    continue
                create_notification(
                    db,
                    task,
                    pending_id,
                    "task_co_approval_recorded",
                    f"This task still needs your approval: {task.title}",
                    payload.comments or f"{current_user.name} approved this task - it still needs your approval.",
                    actor=current_user,
                )
            db.commit()
            _await_from_thread(invalidate_task_lane_b_cache)
            return {
                "success": True,
                "message": "Approval recorded - awaiting other designated approvers",
                "status": task.status.value,
            }
        # Every required approver (including the creator, if "require all"
        # is on) has now voted.
        task.status = TaskStatus.COMPLETED
        task.workflow_stage = "approver_approved"
        task.task_edit_locked = True
        task.result_edit_locked = True
    elif current_user.id == task.creator_id and task.status in {TaskStatus.SUBMITTED, TaskStatus.APPROVED}:
        task.status = TaskStatus.COMPLETED
        task.workflow_stage = "creator_approved"
        task.task_edit_locked = True
        task.result_edit_locked = True
    elif is_designated_approver:
        # A specifically chosen approver stands in for the creator's own
        # sign-off - that is the whole point of naming one (most often
        # after self-assigning, so the creator isn't the one approving
        # their own submitted work). See _task_approver_ids/can_approve.
        # (The "require all" case is handled above - this is the single
        # approver / "any one approver" path.)
        # This branch must come BEFORE the generic SPOC/HOD role branches:
        # a designated approver whose position happens to read HOD/SPOC
        # would otherwise set APPROVED forever ("ready for final creator
        # approval") on a self-assigned task whose creator can never give
        # that final approval, leaving the task stuck.
        task.status = TaskStatus.COMPLETED
        task.workflow_stage = "approver_approved"
        task.task_edit_locked = True
        task.result_edit_locked = True
    elif "spoc" in actor_roles:
        task.status = TaskStatus.APPROVED
        task.workflow_stage = "spoc_approved"
        meta = dict(task.metadata_json or {})
        meta["lastApproverName"] = current_user.name
        meta["lastApproverRole"] = "spoc"
        task.metadata_json = meta
        create_notification(
            db,
            task,
            task.creator_id,
            "approved",
            f"Task ready for final creator approval: {task.title}",
            payload.comments or "SPOC has approved the submitted result.",
            actor=current_user,
        )
    elif "hod" in actor_roles:
        task.status = TaskStatus.APPROVED
        task.workflow_stage = "hod_approved"
        meta = dict(task.metadata_json or {})
        meta["lastApproverName"] = current_user.name
        meta["lastApproverRole"] = "hod"
        task.metadata_json = meta
        create_notification(
            db,
            task,
            task.creator_id,
            "approved",
            f"Task ready for final creator approval: {task.title}",
            payload.comments or "HOD has approved the submitted result.",
            actor=current_user,
        )
    else:
        task.status = TaskStatus.APPROVED
        task.workflow_stage = "approved"

    task.updated_at = datetime.utcnow()
    add_history(db, task, current_user.id, "approved", task.status.value, payload.comments)
    post_system_comment(db, task, current_user.id, payload.comments or "Approved", "approved")

    participants = db.query(TaskParticipant).filter(TaskParticipant.task_id == task.id, TaskParticipant.is_active == True).all()
    notified = {task.creator_id}
    for participant in participants:
        notified.add(participant.user_id)
    for user_id in notified:
        create_notification(
            db,
            task,
            user_id,
            "approved",
            f"Task Approved: {task.title}",
            payload.comments or f"Approved by {current_user.name}",
            actor=current_user,
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Task approved", "status": task.status.value}


# ---------------------------------------------------------------------------
# Withdrawing a "Need Improvement" request
#
# Asking for improvement is destructive: on a plain task it clears the
# per-worker submissions, progress and approval votes (see
# request_improvement); on a workflow stage it moves the stage to
# revision_requested and clears the stage approvers' sign-offs. So the request
# saves exactly what it is about to change, and the reviewer who asked can
# put it all back while nobody has acted on the request yet.
#
# "Nobody has acted on it" is checked, not assumed:
#   plain task:    still need_improvement, and the result (text, links, files,
#                  version) and the active assignees are unchanged since the
#                  request. Starting the rework or editing the result ends it.
#   workflow task: the same stage is still revision_requested, its current
#                  submission and its assignees are unchanged.
# The submitted result itself (result_text / resultLinks / resultAttachments /
# submitted_at / submitted_by, or the stage's TaskStageSubmission rows) is
# never touched by either the request or the withdrawal.
# ---------------------------------------------------------------------------
TASK_IMPROVEMENT_REQUEST_META_KEY = "pendingImprovementRequest"
# Exactly the metadata keys request_improvement clears on a plain task.
TASK_IMPROVEMENT_CLEARED_META_KEYS = (
    TASK_WORKER_SUBMISSIONS_META_KEY,
    "lastWorkerSubmission",
    TASK_WORKER_PROGRESS_META_KEY,
    TASK_APPROVAL_VOTES_META_KEY,
)
IMPROVEMENT_REQUEST_KIND_TASK = "task"
IMPROVEMENT_REQUEST_KIND_WORKFLOW_STAGE = "workflow_stage"


def _json_copy(value):
    """Deep copy that is also guaranteed JSON-storable (metadata_json)."""
    return json.loads(json.dumps(value, default=str))


def _pending_improvement_request(task: Task) -> Optional[dict]:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    request = meta.get(TASK_IMPROVEMENT_REQUEST_META_KEY)
    return request if isinstance(request, dict) and request.get("requestedById") else None


def _clear_pending_improvement_request(task: Task) -> None:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    if TASK_IMPROVEMENT_REQUEST_META_KEY in meta:
        meta = dict(meta)
        meta.pop(TASK_IMPROVEMENT_REQUEST_META_KEY, None)
        task.metadata_json = meta


def _active_task_assignee_ids(task: Task, db: Session) -> List[int]:
    rows = (
        db.query(TaskParticipant.user_id)
        .filter(
            TaskParticipant.task_id == task.id,
            TaskParticipant.role == ParticipantRole.ASSIGNEE,
            TaskParticipant.is_active == True,
        )
        .all()
    )
    return sorted({int(row.user_id) for row in rows if row.user_id})


def _task_result_fingerprint(task: Task) -> dict:
    meta = task.metadata_json if isinstance(task.metadata_json, dict) else {}
    digest = hashlib.sha256(
        json.dumps(
            [task.result_text or "", meta.get("resultLinks") or [], meta.get("resultAttachments") or []],
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    return {"resultVersion": int(task.result_version or 0), "resultDigest": digest}


def _current_stage_submission(stage: TaskStage, db: Session) -> Optional[TaskStageSubmission]:
    return (
        db.query(TaskStageSubmission)
        .filter(TaskStageSubmission.stage_id == stage.id, TaskStageSubmission.is_current == True)
        .first()
    )


def _stage_improvement_fingerprint(stage: TaskStage, db: Session) -> dict:
    submission = _current_stage_submission(stage, db)
    return {
        "submissionId": submission.id if submission else None,
        "submissionVersion": submission.version if submission else None,
        "assigneeIds": sorted(int(user_id) for user_id in _stage_assignee_ids(stage)),
    }


def _improvement_request_base(current_user: User, payload: TaskActionPayload, kind: str) -> dict:
    return {
        "kind": kind,
        "requestedById": int(current_user.id),
        "requestedByName": current_user.name,
        "requestedAt": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "comments": payload.comments or "",
    }


def _improvement_withdrawal_block_reason(task: Task, user: User, db: Optional[Session]) -> Optional[str]:
    """Why `user` cannot withdraw the improvement request on `task` right now,
    or None when they can. With db=None only the checks that need no query
    run (used to decide whether to show the button on task lists); the
    endpoint always passes db and so runs every check."""
    request = _pending_improvement_request(task)
    if not request:
        return "There is no improvement request to withdraw on this task."
    if int(request.get("requestedById") or 0) != int(user.id or 0):
        requester = request.get("requestedByName") or "the reviewer"
        return f"Only {requester}, who asked for the improvement, can withdraw it."
    if is_task_hold_active(task):
        return "Task is currently on hold"
    reworked = "The employee has already started the rework, so the request can no longer be withdrawn."

    if request.get("kind") == IMPROVEMENT_REQUEST_KIND_WORKFLOW_STAGE:
        if not _is_workflow_task(task) or task.status != TaskStatus.NEED_IMPROVEMENT:
            return reworked
        if int(task.current_stage_id or 0) != int(request.get("stageId") or 0):
            return reworked
        if db is None:
            return None
        stage = (
            db.query(TaskStage)
            .filter(TaskStage.id == int(request.get("stageId") or 0), TaskStage.task_id == task.id)
            .first()
        )
        if not stage or stage.status != TaskStageStatus.REVISION_REQUESTED.value:
            return reworked
        fingerprint = request.get("fingerprint") or {}
        current = _stage_improvement_fingerprint(stage, db)
        if current["submissionId"] != fingerprint.get("submissionId"):
            return "A new version of this stage was submitted after your request. Review that version instead."
        if current["assigneeIds"] != fingerprint.get("assigneeIds"):
            return "The people on this stage changed after your request, so it can no longer be withdrawn."
        if request.get("stageStatus") not in TASK_STAGE_STATUS_MACHINE.transitions.get(TaskStageStatus.REVISION_REQUESTED.value, set()):
            return "This stage cannot be returned to its earlier state."
        return None

    if _is_workflow_task(task) or task.status != TaskStatus.NEED_IMPROVEMENT:
        return reworked
    fingerprint = request.get("fingerprint") or {}
    current_result = _task_result_fingerprint(task)
    if (
        current_result["resultVersion"] != fingerprint.get("resultVersion")
        or current_result["resultDigest"] != fingerprint.get("resultDigest")
    ):
        return "The submitted result was changed after your request. Review the new result instead."
    previous_status = f"{request.get('previousStatus') or ''}"
    if previous_status == TaskStatus.CANCELLED.value or previous_status not in TASK_STATUS_MACHINE.transitions.get(
        TaskStatus.NEED_IMPROVEMENT.value, set()
    ):
        return "This task cannot be returned to its earlier state."
    if db is not None and _active_task_assignee_ids(task, db) != fingerprint.get("assigneeIds"):
        return "The assigned employees changed after your request, so it can no longer be withdrawn."
    return None


def _can_withdraw_improvement(task: Task, user: User) -> bool:
    """Cheap, query-free gate for the action list (the endpoint re-checks fully)."""
    request = _pending_improvement_request(task)
    if not request or int(request.get("requestedById") or 0) != int(user.id or 0):
        return False
    return _improvement_withdrawal_block_reason(task, user, None) is None


def withdraw_improvement_request(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    """Undo the caller's own "Need Improvement" / "Request Revision": the task
    (or workflow stage) goes back to exactly where it was, with the worker
    submissions, progress, approval votes and approver sign-offs it had, so
    it can be approved without the employee resubmitting."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = (
        db.query(Task)
        .filter(Task.id == task_id, Task.is_deleted == False)
        .with_for_update()
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    request = _pending_improvement_request(task)
    if request and int(request.get("requestedById") or 0) != int(current_user.id):
        raise HTTPException(status_code=403, detail=_improvement_withdrawal_block_reason(task, current_user, db))
    blocked = _improvement_withdrawal_block_reason(task, current_user, db)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)

    now = datetime.utcnow()
    note = (payload.comments or "").strip()
    history_meta = {
        "requestedAt": request.get("requestedAt"),
        "requestComments": request.get("comments") or "",
    }

    try:
        if request.get("kind") == IMPROVEMENT_REQUEST_KIND_WORKFLOW_STAGE:
            stage = (
                db.query(TaskStage)
                .filter(TaskStage.id == int(request["stageId"]), TaskStage.task_id == task.id)
                .first()
            )
            restored_approvals = request.get("approverApprovals") or {}
            for assignee in stage.assignees or []:
                approved_at = restored_approvals.get(str(assignee.id))
                if assignee.role == WORKFLOW_APPROVER_ROLE and approved_at:
                    assignee.approved_at = datetime.fromisoformat(approved_at)
            stage.status = request["stageStatus"]
            stage.revision_notes = request.get("revisionNotes")
            stage.updated_at = now
            history_meta.update({"stageId": stage.id, "stageOrder": stage.stage_order, "stageTitle": stage.title})

            task_meta = dict(task.metadata_json or {})
            task_meta[WORKFLOW_FINAL_PENDING_META_KEY] = bool(request.get("finalPending"))
            task_meta.pop(TASK_IMPROVEMENT_REQUEST_META_KEY, None)
            task.metadata_json = task_meta

            # add_history reads status_from off the task, so record it before
            # the summary sync moves the status.
            status_from = task.status
            _sync_task_workflow_summary(task, db, now=now)
            history_meta["restoredStatus"] = task.status.value
            db.add(
                TaskStatusHistory(
                    task_id=task.id,
                    user_id=current_user.id,
                    status_from=status_from.value if status_from else None,
                    status_to=task.status.value,
                    action="workflow_stage_revision_withdrawn",
                    comments=note or "Revision request withdrawn",
                    metadata_json=history_meta,
                    timestamp=now,
                )
            )
            _post_stage_comment(
                db, task, stage, current_user.id,
                note or "Revision request withdrawn - no changes needed",
                "improvement_withdrawn",
            )
            recipients = set(_stage_assignee_ids(stage))
        else:
            restored_status = TaskStatus(request["previousStatus"])
            history_meta["restoredStatus"] = restored_status.value
            add_history(
                db,
                task,
                current_user.id,
                "need_improvement_withdrawn",
                restored_status.value,
                note or "Improvement request withdrawn",
                history_meta,
            )
            task_meta = dict(task.metadata_json or {})
            for key in TASK_IMPROVEMENT_CLEARED_META_KEYS:
                task_meta.pop(key, None)
            task_meta.update(_json_copy(request.get("clearedMetadata") or {}))
            task_meta.pop(TASK_IMPROVEMENT_REQUEST_META_KEY, None)
            task.metadata_json = task_meta
            task.status = restored_status
            task.workflow_stage = request.get("previousWorkflowStage")
            task.task_edit_locked = bool(request.get("taskEditLocked"))
            task.result_edit_locked = bool(request.get("resultEditLocked"))
            post_system_comment(
                db, task, current_user.id,
                note or "Improvement request withdrawn - no changes needed",
                "improvement_withdrawn",
            )
            recipients = set(_active_task_assignee_ids(task, db))

        task.updated_at = now
        recipients.add(task.creator_id)
        recipients.discard(current_user.id)
        for user_id in recipients:
            create_notification(
                db,
                task,
                user_id,
                "need_improvement_withdrawn",
                f"Improvement request withdrawn: {task.title}",
                note or f"{current_user.name} withdrew the improvement request. No changes are needed.",
                actor=current_user,
                metadata_json={"restoredStatus": task.status.value},
            )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Withdrawing the improvement request on task %s failed", task_id)
        raise HTTPException(status_code=400, detail=f"Could not withdraw the improvement request: {exc}")

    _await_from_thread(invalidate_task_lane_b_cache)
    return {
        "success": True,
        "message": "Improvement request withdrawn",
        "status": task.status.value,
    }


def request_improvement(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ensure_task_not_held(task)
    if not can_approve(current_user, task):
        raise HTTPException(status_code=403, detail="Permission denied")
    if _is_workflow_task(task):
        try:
            result = _request_workflow_stage_improvement(task, payload, db, current_user)
            _await_from_thread(invalidate_task_lane_b_cache)
            return result
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            _raise_task_error(exc)

    previous_status = task.status
    meta = dict(task.metadata_json or {})
    # Saved BEFORE anything below clears it, so the reviewer can withdraw
    # this request (withdraw_improvement_request) and put it all back.
    meta[TASK_IMPROVEMENT_REQUEST_META_KEY] = {
        **_improvement_request_base(current_user, payload, IMPROVEMENT_REQUEST_KIND_TASK),
        "previousStatus": previous_status.value if previous_status else None,
        "previousWorkflowStage": task.workflow_stage,
        "taskEditLocked": bool(task.task_edit_locked),
        "resultEditLocked": bool(task.result_edit_locked),
        "clearedMetadata": _json_copy({key: meta[key] for key in TASK_IMPROVEMENT_CLEARED_META_KEYS if key in meta}),
        "fingerprint": {**_task_result_fingerprint(task), "assigneeIds": _active_task_assignee_ids(task, db)},
    }
    if TASK_WORKER_SUBMISSIONS_META_KEY in meta:
        meta[TASK_WORKER_SUBMISSIONS_META_KEY] = {}
        meta.pop("lastWorkerSubmission", None)
    if TASK_WORKER_PROGRESS_META_KEY in meta:
        meta[TASK_WORKER_PROGRESS_META_KEY] = {}
    if TASK_APPROVAL_VOTES_META_KEY in meta:
        meta[TASK_APPROVAL_VOTES_META_KEY] = []
    task.metadata_json = meta
    task.status = TaskStatus.NEED_IMPROVEMENT
    task.workflow_stage = "need_improvement"
    task.updated_at = datetime.utcnow()
    if previous_status in {TaskStatus.PENDING, TaskStatus.FORWARDED}:
        task.task_edit_locked = False
    task.result_edit_locked = False

    add_history(
        db,
        task,
        current_user.id,
        "need_improvement",
        TaskStatus.NEED_IMPROVEMENT.value,
        payload.comments,
    )
    post_system_comment(db, task, current_user.id, payload.comments or "Need improvement", "need_improvement")

    assignees = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.role == ParticipantRole.ASSIGNEE,
        TaskParticipant.is_active == True,
    ).all()

    recipients = {a.user_id for a in assignees}
    if not recipients:
        recipients.add(task.creator_id)

    for user_id in recipients:
        create_notification(
            db,
            task,
            user_id,
            "need_improvement",
            f"Need Improvement: {task.title}",
            payload.comments or "Please revise and resubmit.",
            actor=current_user,
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Task marked as Need Improvement"}


def forward_task(
    task_id: int,
    payload: TaskForwardPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    # BUG-017: a completed, cancelled or rejected task can't be reopened by
    # assigning or forwarding it (that silently undid the terminal state).
    if task.status in TASK_TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"This task is already {task.status.value} and can't be forwarded.")
    ensure_task_not_held(task)
    # Fix-check (round 9, BUG-B2-12): a workflow task moves through its stages -
    # forwarding it set FORWARDED while its stage rows stayed active (the dashboard
    # never offers Forward on workflow tasks).
    if _is_workflow_task(task):
        raise HTTPException(status_code=400, detail="Workflow tasks move through their stages and can't be forwarded")

    roles = role_set(current_user)
    is_assignee = user_is_participant(task.id, current_user.id, ParticipantRole.ASSIGNEE, db)
    hod_or_spoc_here = ("hod" in roles or "spoc" in roles) and hod_spoc_in_scope(current_user, task, db)
    if not ("super_admin" in roles or hod_or_spoc_here or (is_assignee and task.status == TaskStatus.APPROVED)):
        raise HTTPException(status_code=403, detail="Permission denied")

    normalized_user_ids = sorted({uid for uid in (payload.to_user_ids or []) if uid})
    if payload.to_user_id and payload.to_user_id not in normalized_user_ids:
        normalized_user_ids.append(payload.to_user_id)

    if not payload.to_department and not normalized_user_ids:
        raise HTTPException(status_code=400, detail="to_department or to_user_id(s) required")

    target_users: List[User] = []
    if normalized_user_ids:
        users = db.query(User).options(defer(User.avatar)).filter(User.id.in_(normalized_user_ids), User.is_active == True).all()
        existing_ids = {u.id for u in users}
        missing_ids = [uid for uid in normalized_user_ids if uid not in existing_ids]
        if missing_ids:
            raise HTTPException(status_code=404, detail=f"Target user(s) not found: {missing_ids}")
        user_map = {u.id: u for u in users}
        target_users = [user_map[uid] for uid in normalized_user_ids if uid in user_map]
    elif payload.to_department:
        query = db.query(User).filter(User.department == payload.to_department, User.is_active == True)
        if "hod" in roles:
            query = query.filter(User.position.ilike("%hod%"))
        else:
            query = query.filter(or_(User.position.ilike("%hod%"), User.position.ilike("%spoc%")))
        target_users = query.all()

    if not target_users:
        raise HTTPException(status_code=404, detail="No eligible target users found")

    for target in target_users:
        role = ParticipantRole.APPROVER
        position = (target.position or "").lower()
        if "hod" in position:
            role = ParticipantRole.HOD
        elif "spoc" in position:
            role = ParticipantRole.SPOC

        ensure_participant(db, task.id, target.id, role)

        # Forwarding to someone who is not an HOD/SPOC hands them the work, not
        # an approval. Without an ASSIGNEE row they cannot start or submit
        # (submit_task requires ASSIGNEE), so the task lands in their list as
        # read-only. Add it alongside their review role — participation is
        # per-role, so nothing they could already do is lost.
        if role == ParticipantRole.APPROVER:
            ensure_participant(db, task.id, target.id, ParticipantRole.ASSIGNEE)
        db.add(
            TaskForward(
                task_id=task.id,
                from_user_id=current_user.id,
                to_user_id=target.id,
                from_department=current_user.department,
                to_department=target.department,
                reason=payload.comments,
                created_at=datetime.utcnow(),
            )
        )
        create_notification(
            db,
            task,
            target.id,
            "forwarded",
            f"Task Forwarded: {task.title}",
            payload.comments or "A task has been forwarded to you.",
            actor=current_user,
        )

    if payload.to_department:
        task.to_department = payload.to_department
    elif target_users:
        task.to_department = target_users[0].department
    task.status = TaskStatus.FORWARDED
    task.workflow_stage = "forwarded"
    task.updated_at = datetime.utcnow()

    add_history(
        db,
        task,
        current_user.id,
        "forwarded",
        TaskStatus.FORWARDED.value,
        payload.comments,
        {
            "toDepartment": payload.to_department,
            "toUserId": payload.to_user_id,
            "toUserIds": normalized_user_ids,
        },
    )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Task forwarded", "recipientCount": len(target_users)}


def revoke_task(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if current_user.id != task.creator_id:
        raise HTTPException(status_code=403, detail="Only task creator can revoke this task")

    if task.status in {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.REJECTED}:
        raise HTTPException(status_code=400, detail="Task cannot be revoked in current state")

    revoke_note = (payload.comments or "").strip()
    now = datetime.utcnow()
    meta = dict(task.metadata_json or {})
    revocation = {
        "regularised": True,
        "revokedById": current_user.id,
        "revokedBy": current_user.name,
        "revokedAt": serialize_utc_datetime(now),
        "reason": revoke_note or None,
    }
    meta["revocation"] = revocation
    task.metadata_json = meta

    task.status = TaskStatus.CANCELLED
    task.workflow_stage = "revoked_regularised"
    task.task_edit_locked = True
    task.result_edit_locked = True
    task.updated_at = now

    history_comment = revoke_note or "Task revoked (regularised) by creator"
    add_history(
        db,
        task,
        current_user.id,
        "revoked",
        TaskStatus.CANCELLED.value,
        history_comment,
        {"revocation": revocation},
    )
    post_system_comment(db, task, current_user.id, history_comment, "revoked")

    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()

    notify_message = "This task has been revoked (regularised) by the creator."
    if revoke_note:
        notify_message = f"{notify_message} Reason: {revoke_note}"

    notified_users = set()
    for participant in participants:
        if participant.user_id == current_user.id:
            continue
        participant.is_read = False
        participant.read_at = None
        notified_users.add(participant.user_id)

    for user_id in notified_users:
        create_notification(
            db,
            task,
            user_id,
            "revoked",
            f"Task Revoked: {task.title}",
            notify_message,
            actor=current_user,
            metadata_json={"revocation": revocation},
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {
        "success": True,
        "message": "Task revoked successfully",
        "status": task.status.value,
        "revocation": revocation,
    }


def hold_task(
    task_id: int,
    payload: TaskHoldPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if current_user.id != task.creator_id:
        raise HTTPException(status_code=403, detail="Only task creator can hold this task")
    if task.status in TASK_TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="Task cannot be held in current state")
    if is_task_hold_active(task):
        raise HTTPException(status_code=400, detail="Task is already on hold")

    now = datetime.utcnow()
    hold_until = _parse_task_hold_until(payload.hold_until)
    if hold_until and hold_until <= now:
        raise HTTPException(status_code=400, detail="Hold-until time must be in the future")

    reason = (payload.comments or "").strip()
    hold_info = {
        "active": True,
        "heldById": current_user.id,
        "heldBy": current_user.name,
        "heldAt": serialize_utc_datetime(now),
        "until": serialize_utc_datetime(hold_until) if hold_until else None,
        "reason": reason or None,
    }
    meta = dict(task.metadata_json or {})
    meta[TASK_HOLD_META_KEY] = hold_info
    task.metadata_json = meta
    task.updated_at = now

    comment = reason or (
        f"Task held until {serialize_utc_datetime(hold_until)}"
        if hold_until
        else "Task held by creator"
    )
    add_history(db, task, current_user.id, "held", task.status.value, comment, {"hold": hold_info})
    post_system_comment(db, task, current_user.id, comment, "held")

    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()
    notified_users = set()
    for participant in participants:
        if participant.user_id == current_user.id:
            continue
        participant.is_read = False
        participant.read_at = None
        notified_users.add(participant.user_id)

    notify_message = "This task has been placed on hold by the creator."
    if hold_until:
        notify_message = f"{notify_message} It will auto-unhold at {serialize_utc_datetime(hold_until)} UTC."
    if reason:
        notify_message = f"{notify_message} Reason: {reason}"

    for user_id in notified_users:
        create_notification(
            db,
            task,
            user_id,
            "held",
            f"Task Held: {task.title}",
            notify_message,
            actor=current_user,
            metadata_json={"hold": hold_info},
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {
        "success": True,
        "message": "Task held successfully",
        "holdInfo": _task_hold_info(task),
        "data": serialize_task(task, db, current_user),
    }


def unhold_task(
    task_id: int,
    payload: TaskActionPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if current_user.id != task.creator_id:
        raise HTTPException(status_code=403, detail="Only task creator can unhold this task")
    if task.status in TASK_TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="Task cannot be unheld in current state")
    if not is_task_hold_active(task):
        raise HTTPException(status_code=400, detail="Task is not currently on hold")

    now = datetime.utcnow()
    reason = (payload.comments or "").strip()
    meta = dict(task.metadata_json or {})
    hold_info = dict(meta.get(TASK_HOLD_META_KEY) or {})
    hold_info.update(
        {
            "active": False,
            "unheldById": current_user.id,
            "unheldBy": current_user.name,
            "unheldAt": serialize_utc_datetime(now),
            "unholdReason": reason or None,
        }
    )
    meta[TASK_HOLD_META_KEY] = hold_info
    task.metadata_json = meta
    task.updated_at = now

    comment = reason or "Task unheld by creator"
    add_history(db, task, current_user.id, "unheld", task.status.value, comment, {"hold": hold_info})
    post_system_comment(db, task, current_user.id, comment, "unheld")

    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()
    notified_users = set()
    for participant in participants:
        if participant.user_id == current_user.id:
            continue
        participant.is_read = False
        participant.read_at = None
        notified_users.add(participant.user_id)

    for user_id in notified_users:
        create_notification(
            db,
            task,
            user_id,
            "unheld",
            f"Task Resumed: {task.title}",
            reason or "The creator has removed the hold. Work can continue.",
            actor=current_user,
            metadata_json={"hold": hold_info},
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {
        "success": True,
        "message": "Task unheld successfully",
        "holdInfo": _task_hold_info(task),
        "data": serialize_task(task, db, current_user),
    }


def edit_task_details(
    task_id: int,
    payload: TaskUpdate,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if current_user.id != task.creator_id:
        raise HTTPException(status_code=403, detail="Only creator can edit task details")
    if task.task_edit_locked:
        raise HTTPException(status_code=400, detail="Task editing is locked")
    # Round 11 (SEC-R11-B2-01): the same rule the UI uses (can_edit_task_details) - a submitted,
    # under-review, approved or (workflow-)completed task could still have its assignees,
    # approvers, deadline and department rewritten through this endpoint.
    if not can_edit_task_details(current_user, task):
        raise HTTPException(status_code=400, detail="Task details can't be edited once the task is submitted or finished")

    update_fields = {
        field_name
        for field_name in (
            "title",
            "description",
            "projectName",
            "projectId",
            "taskId",
            "projectIdRaw",
            "projectIdHex",
            "customerName",
            "taskType",
            "taskTag",
            "priority",
            "toDepartment",
            "deadline",
            "assigneeIds",
            "reference",
            "links",
            "attachments",
            "workflow",
            "submissionMode",
            "approverIds",
            "approvalMode",
        )
        if payload_field_was_set(payload, field_name)
    }
    meta = dict(task.metadata_json or {})

    before = {
        "taskNumber": task.task_number,
        "title": task.title,
        "description": task.description,
        "projectName": task.project_name,
        "projectId": task.project_id,
        "projectIdRaw": task.project_id_raw,
        "projectIdHex": task.project_id_hex,
        "customerName": meta.get("customerName"),
        "taskType": task.task_type,
        "taskTag": task.task_tag,
        "priority": task.priority.value if task.priority else None,
        "toDepartment": task.to_department,
        "deadline": serialize_utc_datetime(task.deadline),
        "reference": meta.get("reference"),
        "links": meta.get("links", []),
        "attachments": meta.get("attachments", []),
        "submissionMode": _normalize_task_submission_mode(meta.get(TASK_SUBMISSION_MODE_META_KEY)),
        "approverIds": _task_approver_ids(task),
        "approvalMode": _get_task_approval_mode(task),
        "assigneeIds": [
            participant.user_id
            for participant in (task.participants or [])
            if participant.is_active and participant.role == ParticipantRole.ASSIGNEE
        ],
        "workflowEnabled": bool(task.workflow_enabled),
        "finalApprovalRequired": bool(task.final_approval_required),
        "taskVersion": task.task_version,
    }

    if "title" in update_fields and payload.title is not None:
        task.title = payload.title.strip()
    if "description" in update_fields:
        task.description = payload.description
    if "projectName" in update_fields:
        task.project_name = (payload.projectName or "").strip() or None
        task.task_id_project_hex = to_hex4(task.project_name or task.title)
    if "projectId" in update_fields:
        next_project_id = (payload.projectId or "").strip() or None
        if next_project_id and not (payload.projectIdRaw or payload.projectIdHex or task.project_id == next_project_id):
            existing = (
                db.query(Task)
                .filter(Task.project_id == next_project_id, Task.id != task.id)
                .first()
            )
            if not existing:
                raise HTTPException(status_code=400, detail="Project ID not found. Generate a new one or check the ID.")
        task.project_id = next_project_id
    if "projectIdRaw" in update_fields:
        task.project_id_raw = payload.projectIdRaw
    if "projectIdHex" in update_fields:
        task.project_id_hex = payload.projectIdHex
    if "taskId" in update_fields:
        next_task_number = (payload.taskId or "").strip() or None
        if next_task_number:
            exists_task_id = (
                db.query(Task)
                .filter(Task.task_number == next_task_number, Task.id != task.id)
                .first()
            )
            if exists_task_id:
                raise HTTPException(status_code=400, detail="Task ID already exists. Use a different ID.")
        task.task_number = next_task_number
    if "customerName" in update_fields:
        meta["customerName"] = payload.customerName
        task.task_id_customer_hex = to_hex4(payload.customerName or task.creator.name or "user")
    # taskType is no longer settable from the payload - it's derived below
    # from how the task ends up assigned (see the override right before
    # task.metadata_json is written).
    if "taskTag" in update_fields:
        task.task_tag = payload.taskTag
    if "priority" in update_fields and payload.priority is not None:
        priority_key = payload.priority.upper()
        if priority_key not in Priority.__members__:
            raise HTTPException(status_code=400, detail="Invalid priority")
        task.priority = Priority[priority_key]
    if "toDepartment" in update_fields:
        task.to_department = payload.toDepartment
    if "deadline" in update_fields:
        next_deadline = parse_deadline(payload.deadline)
        if payload.deadline and next_deadline is None:
            raise HTTPException(status_code=400, detail="Invalid deadline date.")
        validate_deadline(next_deadline, created_at=task.created_at, now=datetime.utcnow())
        task.deadline = next_deadline
    if "reference" in update_fields:
        meta["reference"] = (payload.reference or "").strip() or None
    if "links" in update_fields:
        meta["links"] = normalize_task_links(payload.links)
    if "attachments" in update_fields:
        verify_attachments(db, current_user, payload.attachments)  # round 9 (SEC-B1-04): only files you uploaded or can already open
        meta["attachments"] = normalize_task_attachments(payload.attachments)
    if "submissionMode" in update_fields:
        current_submission_mode = _normalize_task_submission_mode(meta.get(TASK_SUBMISSION_MODE_META_KEY))
        next_submission_mode = _normalize_task_submission_mode(payload.submissionMode)
        if next_submission_mode != current_submission_mode and (
            _task_worker_submissions(task)
            or task.submitted_at
            or task.submitted_by
            or task.result_text
        ):
            raise HTTPException(
                status_code=400,
                detail="Submission mode cannot be changed after work has been submitted.",
            )
        meta[TASK_SUBMISSION_MODE_META_KEY] = next_submission_mode

    if "approvalMode" in update_fields:
        meta[TASK_APPROVAL_MODE_META_KEY] = _normalize_task_approval_mode(payload.approvalMode)
        # Mode change invalidates any in-flight "all" votes cast under the
        # previous mode - same reasoning as the stage-level equivalent in
        # update_task_stage.
        meta[TASK_APPROVAL_VOTES_META_KEY] = []

    approver_ids_to_apply: Optional[List[int]] = None
    if "approverIds" in update_fields:
        approver_ids_to_apply = sorted({int(user_id) for user_id in (payload.approverIds or []) if user_id})

    assignee_ids_to_apply: Optional[List[int]] = None
    if "assigneeIds" in update_fields:
        assignee_ids_to_apply = sorted({int(user_id) for user_id in (payload.assigneeIds or []) if user_id})
        meta["suggestedAssigneeIds"] = assignee_ids_to_apply

    if "workflow" in update_fields:
        workflow_config = (
            payload.workflow
            if payload.workflow and payload.workflow.enabled and payload.workflow.stages
            else None
        )
        existing_stage_ids = [stage.id for stage in (task.stages or []) if stage.id]
        has_stage_submissions = bool(
            existing_stage_ids
            and db.query(TaskStageSubmission)
            .filter(TaskStageSubmission.stage_id.in_(existing_stage_ids))
            .first()
        )
        if has_stage_submissions:
            raise HTTPException(status_code=400, detail="Workflow stages cannot be edited after submissions exist")

        for stage in list(task.stages or []):
            db.delete(stage)
        db.flush()

        normalized_workflow_stages = (
            _normalize_stage_payload(payload.workflow.stages)
            if workflow_config
            else []
        )
        initial_stage_payload = normalized_workflow_stages[0] if normalized_workflow_stages else None
        workflow_assignee_ids = sorted(
            {
                assignee_id
                for stage_payload in normalized_workflow_stages
                for assignee_id in (stage_payload.assigneeIds or [])
                if assignee_id
            }
        )
        task.workflow_enabled = bool(workflow_config)
        task.workflow_status = TaskWorkflowStatus.ACTIVE.value if workflow_config else None
        task.workflow_stage = "workflow_stage_1_active" if workflow_config else "pending_creator_hod"
        task.current_stage_id = None
        task.current_stage_order = initial_stage_payload.order if initial_stage_payload else None
        task.current_stage_title = initial_stage_payload.title if initial_stage_payload else None
        task.final_approval_required = bool(workflow_config.finalApprovalRequired) if workflow_config else False
        task.current_assignee_ids_json = sorted({user_id for user_id in ((initial_stage_payload.assigneeIds if initial_stage_payload else []) or []) if user_id})
        meta[WORKFLOW_FINAL_PENDING_META_KEY] = False
        meta[WORKFLOW_SUMMARY_APPROVAL_META_KEY] = bool(initial_stage_payload.approvalRequired) if initial_stage_payload else False
        meta[WORKFLOW_SUMMARY_ASSIGNEE_NAMES_META_KEY] = []
        assignee_ids_to_apply = workflow_assignee_ids
        if workflow_config:
            # Switching into a staged workflow retires the plain task's own
            # designated approvers - each stage carries its own instead
            # (TaskWorkflowStageCreatePayload.approverIds).
            approver_ids_to_apply = []

        if workflow_config:
            assignee_users = (
                db.query(User).options(defer(User.avatar))
                .filter(User.id.in_(workflow_assignee_ids), User.is_active == True)
                .all()
            ) if workflow_assignee_ids else []
            assignee_users_by_id = {user.id: user for user in assignee_users}
            missing_assignee_ids = sorted(set(workflow_assignee_ids) - set(assignee_users_by_id))
            if missing_assignee_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Workflow assignees not found or inactive: {', '.join(str(user_id) for user_id in missing_assignee_ids)}",
                )
            created_stages: List[TaskStage] = []
            for index, stage_payload in enumerate(normalized_workflow_stages):
                stage = TaskStage(
                    task_id=task.id,
                    stage_order=stage_payload.order,
                    title=stage_payload.title,
                    description=stage_payload.description,
                    status=TaskStageStatus.ACTIVE.value if index == 0 else TaskStageStatus.NOT_STARTED.value,
                    approval_required=bool(stage_payload.approvalRequired),
                    approval_mode=_normalize_approval_mode(stage_payload.approvalMode),
                    is_final_stage=index == len(normalized_workflow_stages) - 1,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
                db.add(stage)
                db.flush()
                if index == 0:
                    task.current_stage_id = stage.id
                for assignee_index, assignee_id in enumerate(sorted(set(stage_payload.assigneeIds or []))):
                    db.add(
                        TaskStageAssignee(
                            stage_id=stage.id,
                            user_id=assignee_id,
                            role=WORKFLOW_ASSIGNEE_ROLE,
                            is_primary=assignee_index == 0,
                            is_active=True,
                            assigned_at=datetime.utcnow(),
                        )
                    )
                for approver_id in sorted(set(stage_payload.approverIds or [])):
                    db.add(
                        TaskStageAssignee(
                            stage_id=stage.id,
                            user_id=approver_id,
                            role=WORKFLOW_APPROVER_ROLE,
                            is_primary=False,
                            is_active=True,
                            assigned_at=datetime.utcnow(),
                        )
                    )
                created_stages.append(stage)
            db.flush()
            _sync_task_workflow_summary(task, db)

            # Mirror create_task: the plain task's own designated approvers
            # are retired (approver_ids_to_apply=[] above never reaches the
            # "if not task.workflow_enabled" block once workflow is on, so
            # clear approver_ids_json and the stale APPROVER participant
            # rows here), and each stage's approvers become participants
            # and get notified - otherwise the task never shows in their
            # Inbox and old plain-task approvers keep approval rights.
            task.approver_ids_json = []
            meta[TASK_APPROVAL_VOTES_META_KEY] = []
            stage_approver_ids = {
                approver_id
                for stage_payload in normalized_workflow_stages
                for approver_id in (stage_payload.approverIds or [])
                if approver_id
            }
            existing_approver_rows = db.query(TaskParticipant).filter(
                TaskParticipant.task_id == task.id,
                TaskParticipant.role == ParticipantRole.APPROVER,
            ).all()
            for participant in existing_approver_rows:
                participant.is_active = participant.user_id in stage_approver_ids
                if participant.is_active:
                    participant.is_read = False
                    participant.read_at = None
            for approver_id in sorted(stage_approver_ids):
                ensure_participant(db, task.id, approver_id, ParticipantRole.APPROVER)
            for stage_index, stage in enumerate(created_stages):
                stage_payload = normalized_workflow_stages[stage_index]
                for approver_id in sorted(set(stage_payload.approverIds or [])):
                    create_notification(
                        db,
                        task,
                        approver_id,
                        "workflow_stage_approver_designated",
                        f"You approve stage {stage.stage_order}: {stage.title}",
                        (
                            f"{current_user.name} designated you to approve stage "
                            f"{stage.stage_order} of this task once it's submitted."
                        ),
                        actor=current_user,
                        metadata_json={
                            "stageOrder": stage.stage_order,
                            "stageTitle": stage.title,
                            "workflowEvent": "stage_approver_designated",
                        },
                    )

    if assignee_ids_to_apply is not None:
        valid_assignee_ids = set()
        if assignee_ids_to_apply:
            valid_assignee_ids = {
                user.id
                for user in db.query(User).options(defer(User.avatar)).filter(User.id.in_(assignee_ids_to_apply), User.is_active == True).all()
            }
            missing_assignee_ids = sorted(set(assignee_ids_to_apply) - valid_assignee_ids)
            if missing_assignee_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Assignees not found or inactive: {', '.join(str(user_id) for user_id in missing_assignee_ids)}",
                )
        existing_assignee_rows = db.query(TaskParticipant).filter(
            TaskParticipant.task_id == task.id,
            TaskParticipant.role == ParticipantRole.ASSIGNEE,
        ).all()
        for participant in existing_assignee_rows:
            participant.is_active = participant.user_id in valid_assignee_ids
            if participant.is_active:
                participant.is_read = False
                participant.read_at = None
        for assignee_id in sorted(valid_assignee_ids):
            ensure_participant(db, task.id, assignee_id, ParticipantRole.ASSIGNEE)
        worker_submissions = meta.get(TASK_WORKER_SUBMISSIONS_META_KEY)
        if isinstance(worker_submissions, dict):
            meta[TASK_WORKER_SUBMISSIONS_META_KEY] = {
                user_id: submission
                for user_id, submission in worker_submissions.items()
                if str(user_id).isdigit() and int(user_id) in valid_assignee_ids
            }
        worker_progress = meta.get(TASK_WORKER_PROGRESS_META_KEY)
        if isinstance(worker_progress, dict):
            meta[TASK_WORKER_PROGRESS_META_KEY] = {
                user_id: progress
                for user_id, progress in worker_progress.items()
                if str(user_id).isdigit() and int(user_id) in valid_assignee_ids
            }

    if approver_ids_to_apply is not None:
        valid_approver_ids = set()
        if approver_ids_to_apply:
            valid_approver_ids = {
                user.id
                for user in db.query(User).options(defer(User.avatar)).filter(User.id.in_(approver_ids_to_apply), User.is_active == True).all()
            }
            missing_approver_ids = sorted(set(approver_ids_to_apply) - valid_approver_ids)
            if missing_approver_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Approvers not found or inactive: {', '.join(str(user_id) for user_id in missing_approver_ids)}",
                )

    if not task.workflow_enabled:
        effective_assignee_ids = (
            sorted(valid_assignee_ids) if assignee_ids_to_apply is not None else before["assigneeIds"]
        )
        effective_approver_ids = set(
            valid_approver_ids if approver_ids_to_apply is not None else _task_approver_ids(task)
        )
        if (
            current_user.id in effective_assignee_ids
            and not effective_approver_ids
            and not has_any_role(current_user, {"super_admin", "hod"})
        ):
            raise HTTPException(
                status_code=400,
                detail="Select an approver before assigning this task to yourself.",
            )
        # Mirror image of the self-assign rule above - see the matching
        # comment in create_task for why this makes "require every
        # approver" actually include the creator once it's turned on.
        if (
            current_user.id not in effective_assignee_ids
            and not has_any_role(current_user, {"super_admin", "hod"})
        ):
            effective_approver_ids = effective_approver_ids | {current_user.id}

        if effective_approver_ids != set(_task_approver_ids(task)) or approver_ids_to_apply is not None:
            existing_approver_rows = db.query(TaskParticipant).filter(
                TaskParticipant.task_id == task.id,
                TaskParticipant.role == ParticipantRole.APPROVER,
            ).all()
            for participant in existing_approver_rows:
                participant.is_active = participant.user_id in effective_approver_ids
                if participant.is_active:
                    participant.is_read = False
                    participant.read_at = None
            for approver_id in sorted(effective_approver_ids):
                ensure_participant(db, task.id, approver_id, ParticipantRole.APPROVER)
            task.approver_ids_json = sorted(effective_approver_ids)
            # Approver list changed - votes cast against the old list no
            # longer mean anything for "all" mode.
            meta[TASK_APPROVAL_VOTES_META_KEY] = []

        # Request Type is derived, not manually set - see the matching logic
        # in create_task.
        task.task_type = (
            "task_approval"
            if current_user.id in effective_assignee_ids and effective_approver_ids
            else "task"
        )
    else:
        task.task_type = "task"

    task.metadata_json = meta

    task.task_version = (task.task_version or 1) + 1
    task.updated_at = datetime.utcnow()

    db.add(
        TaskEditLog(
            task_id=task.id,
            user_id=current_user.id,
            edit_scope="task",
            before_json=before,
            after_json={
                "taskNumber": task.task_number,
                "title": task.title,
                "description": task.description,
                "projectName": task.project_name,
                "projectId": task.project_id,
                "projectIdRaw": task.project_id_raw,
                "projectIdHex": task.project_id_hex,
                "customerName": meta.get("customerName"),
                "taskType": task.task_type,
                "taskTag": task.task_tag,
                "priority": task.priority.value if task.priority else None,
                "toDepartment": task.to_department,
                "deadline": serialize_utc_datetime(task.deadline),
                "reference": meta.get("reference"),
                "links": meta.get("links", []),
                "attachments": meta.get("attachments", []),
                "submissionMode": _normalize_task_submission_mode(meta.get(TASK_SUBMISSION_MODE_META_KEY)),
                "approverIds": task.approver_ids_json or [],
                "approvalMode": _get_task_approval_mode(task),
                "assigneeIds": assignee_ids_to_apply,
                "workflowEnabled": bool(task.workflow_enabled),
                "finalApprovalRequired": bool(task.final_approval_required),
                "taskVersion": task.task_version,
            },
            created_at=datetime.utcnow(),
        )
    )
    add_history(db, task, current_user.id, "task_edited", task.status.value, "Task details edited")

    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()
    recipients = {task.creator_id}
    recipients.update({p.user_id for p in participants})
    recipients.discard(current_user.id)
    edit_no = max(1, (task.task_version or 1) - 1)
    for participant in participants:
        if participant.user_id == current_user.id:
            continue
        participant.is_read = False
        participant.read_at = None
    for user_id in recipients:
        create_notification(
            db,
            task,
            user_id,
            "task_edited",
            f"Task Updated (Edit #{edit_no}): {task.title}",
            f"Task details were updated. Edit #{edit_no}.",
            actor=current_user,
            metadata_json={"editCount": edit_no, "taskVersion": task.task_version},
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Task updated", "data": serialize_task(task, db, current_user)}


def edit_task_result(
    task_id: int,
    payload: ResultEditPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).with_for_update().first()  # BUG-004: row lock, no lost metadata updates
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ensure_task_not_held(task)
    is_assignee = user_is_participant(task.id, current_user.id, ParticipantRole.ASSIGNEE, db)
    is_creator_assignee = _is_creator_assignee(task, current_user.id, db)
    if not is_assignee:
        raise HTTPException(status_code=403, detail="Only assignee can edit result")

    result_text = (payload.result_text or "").strip()
    links_were_set = payload_field_was_set(payload, "result_links")
    attachments_were_set = payload_field_was_set(payload, "result_attachments")
    normalized_links = _normalize_result_links(payload.result_links)
    verify_attachments(db, current_user, payload.result_attachments)  # round 9 (SEC-B1-04): only files you uploaded or can already open
    normalized_attachments = _normalize_result_attachments(payload.result_attachments)
    has_payload = bool(result_text or normalized_links or normalized_attachments)
    if not has_payload:
        raise HTTPException(status_code=400, detail="Add result text, links, or attachments before updating the submission")

    viewer_already_submitted = _task_worker_has_submitted(task, current_user.id)
    submission_mode = _get_task_submission_mode(task)
    now = datetime.utcnow()
    meta_before = dict(task.metadata_json or {})

    if viewer_already_submitted:
        if task.status not in {TaskStatus.IN_PROGRESS, TaskStatus.SUBMITTED}:
            raise HTTPException(status_code=400, detail="Submitted result cannot be edited in the current task state")
        if (
            task.status == TaskStatus.SUBMITTED
            and task.submitted_by
            and int(task.submitted_by) != int(current_user.id)
            and not is_creator_assignee
        ):
            raise HTTPException(status_code=403, detail="Only the assignee who submitted the task can edit it now")

        before_submission = _task_worker_submissions(task).get(str(int(current_user.id or 0))) or {}
        before = {
            "resultText": task.result_text,
            "resultVersion": task.result_version,
            "resultLinks": meta_before.get("resultLinks", []),
            "resultAttachments": meta_before.get("resultAttachments", []),
            "workerSubmission": before_submission,
        }
        effective_links = (
            normalized_links
            if links_were_set
            else _normalize_result_links(before_submission.get("links"), strict=False)
        )
        effective_attachments = (
            normalized_attachments
            if attachments_were_set
            else _normalize_result_attachments(before_submission.get("attachments"))
        )
        update_payload = TaskActionPayload(
            comments=payload.comments,
            result_text=result_text,
            result_links=effective_links,
            result_attachments=effective_attachments,
        )
        sync_global_result = (
            submission_mode == TASK_SUBMISSION_MODE_ANY
            or task.status == TaskStatus.SUBMITTED
            or int(task.submitted_by or 0) == int(current_user.id)
        )
        updated_submission = _record_task_worker_submission(
            task,
            current_user,
            update_payload,
            now,
            sync_global_result=sync_global_result,
        )
        if task.status == TaskStatus.SUBMITTED and int(task.submitted_by or 0) == int(current_user.id):
            task.submitted_at = now
        task.updated_at = now
        meta_after = dict(task.metadata_json or {})
        # A changed submitted result invalidates any in-flight "require
        # every approver" votes - same reasoning as the clear sites in
        # request_improvement and the approval-mode/approver-list edits:
        # approvals cast against the old content must not carry over, or
        # the task completes without every approver seeing the final
        # version.
        if (
            before["resultText"] != task.result_text
            or before["resultLinks"] != meta_after.get("resultLinks", [])
            or before["resultAttachments"] != meta_after.get("resultAttachments", [])
        ):
            _clear_task_approval_votes(task)
            meta_after = dict(task.metadata_json or {})

        db.add(
            TaskEditLog(
                task_id=task.id,
                user_id=current_user.id,
                edit_scope="result",
                before_json=before,
                after_json={
                    "resultText": task.result_text,
                    "resultVersion": task.result_version,
                    "resultLinks": meta_after.get("resultLinks", []),
                    "resultAttachments": meta_after.get("resultAttachments", []),
                    "workerSubmission": updated_submission,
                },
                created_at=now,
            )
        )
        add_history(
            db,
            task,
            current_user.id,
            "result_edited",
            task.status.value,
            payload.comments or "Submitted result updated",
        )

        participants = db.query(TaskParticipant).filter(
            TaskParticipant.task_id == task.id,
            TaskParticipant.is_active == True,
        ).all()
        recipients = {task.creator_id}
        recipients.update({p.user_id for p in participants})
        recipients.discard(current_user.id)
        for participant in participants:
            if participant.user_id == current_user.id:
                continue
            participant.is_read = False
            participant.read_at = None
        for user_id in recipients:
            create_notification(
                db,
                task,
                user_id,
                "result_edited",
                f"Submitted Result Updated: {task.title}",
                payload.comments or "A submitted task result has been updated.",
                actor=current_user,
                metadata_json={"resultVersion": task.result_version, "submittedEdit": True},
            )

        db.commit()
        _await_from_thread(invalidate_task_lane_b_cache)
        return {"success": True, "message": "Submitted result updated"}

    if task.result_edit_locked:
        raise HTTPException(status_code=400, detail="Result editing is locked")

    before = {
        "resultText": task.result_text,
        "resultVersion": task.result_version,
        "resultLinks": meta_before.get("resultLinks", []),
        "resultAttachments": meta_before.get("resultAttachments", []),
    }
    effective_links = normalized_links if links_were_set else _normalize_result_links(meta_before.get("resultLinks"), strict=False)
    effective_attachments = (
        normalized_attachments
        if attachments_were_set
        else _normalize_result_attachments(meta_before.get("resultAttachments"))
    )
    task.result_text = result_text
    task.result_version = (task.result_version or 0) + 1
    meta = dict(task.metadata_json or {})
    meta["resultLinks"] = effective_links
    meta["resultAttachments"] = effective_attachments
    task.metadata_json = meta
    task.updated_at = now

    db.add(
        TaskEditLog(
            task_id=task.id,
            user_id=current_user.id,
            edit_scope="result",
            before_json=before,
            after_json={
                "resultText": task.result_text,
                "resultVersion": task.result_version,
                "resultLinks": meta.get("resultLinks", []),
                "resultAttachments": meta.get("resultAttachments", []),
            },
            created_at=now,
        )
    )
    add_history(db, task, current_user.id, "result_edited", task.status.value, payload.comments or "Result edited")

    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()
    recipients = {task.creator_id}
    recipients.update({p.user_id for p in participants})
    recipients.discard(current_user.id)
    for participant in participants:
        if participant.user_id == current_user.id:
            continue
        participant.is_read = False
        participant.read_at = None
    for user_id in recipients:
        create_notification(
            db,
            task,
            user_id,
            "result_edited",
            f"Result Updated: {task.title}",
            payload.comments or "Task result has been edited.",
            actor=current_user,
            metadata_json={"resultVersion": task.result_version},
        )

    db.commit()
    _await_from_thread(invalidate_task_lane_b_cache)
    return {"success": True, "message": "Result updated"}


def add_comment(
    task_id: int,
    payload: TaskCommentPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    is_participant = user_is_participant(task.id, current_user.id, None, db)
    if current_user.id != task.creator_id and not is_participant:
        raise HTTPException(status_code=403, detail="Permission denied")

    stage = None
    if payload.stage_id is not None:
        stage = _get_task_workflow_stage(payload.stage_id, task.id, db)

    comment_text = (payload.comment or "").strip()
    verify_attachments(db, current_user, payload.attachments)  # round 9 (SEC-B1-04): only files you uploaded or can already open
    attachments = _normalize_task_comment_attachments(payload.attachments)
    if not comment_text and not attachments:
        raise HTTPException(status_code=400, detail="Comment or attachment is required")

    new_comment = TaskComment(
        task_id=task.id,
        stage_id=stage.id if stage else None,
        user_id=current_user.id,
        comment=comment_text,
        comment_type=(payload.comment_type or "general")[:40],
        is_internal=payload.is_internal,
        attachments_json=attachments,
        created_at=datetime.utcnow(),
    )
    db.add(new_comment)
    try:
        mark_seen(db, task.id, current_user.id)
    except SQLAlchemyError:
        pass
    add_history(
        db,
        task,
        current_user.id,
        "commented",
        task.status.value,
        comment_text or f"{len(attachments)} attachment{'s' if len(attachments) != 1 else ''}",
        {
            "stageId": stage.id if stage else None,
            "stageOrder": stage.stage_order if stage else None,
        } if stage else None,
    )
    db.flush()

    participants = db.query(TaskParticipant).filter(
        TaskParticipant.task_id == task.id,
        TaskParticipant.is_active == True,
    ).all()
    recipients = {task.creator_id}
    recipients.update({p.user_id for p in participants})
    recipients.discard(current_user.id)
    comment_meta = {
        "taskId": task.id,
        "taskNumber": task.task_number,
        "projectId": task.project_id,
        "commentId": new_comment.id,
        "stageId": new_comment.stage_id,
        "senderId": current_user.id,
        "senderName": current_user.name,
        "createdAt": serialize_utc_datetime(new_comment.created_at),
        "commentType": new_comment.comment_type,
        "attachmentCount": len(attachments),
    }
    for user_id in recipients:
        create_notification(
            db,
            task,
            user_id,
            "task_comment",
            f"New comment on {task.title}",
            (comment_text or f"{len(attachments)} attachment{'s' if len(attachments) != 1 else ''}")[:180],
            actor=current_user,
            metadata_json=comment_meta,
        )
    db.commit()
    # Round 11 (BUG-R11-B2-04): the new "task_comment" notifications must show on the next fetch,
    # not after the 15 s notifications / outbox-unread caches expire.
    _await_from_thread(invalidate_pattern, TASK_NOTIFICATIONS_CACHE_PATTERN)
    _await_from_thread(invalidate_pattern, TASK_OUTBOX_UNREAD_CACHE_PATTERN)
    queue_edge_cache_purge(("tasks_notifications:", "tasks_outbox_unread:"))
    db.refresh(new_comment)

    return {
        "success": True,
        "comment": {
            "id": new_comment.id,
            "taskId": new_comment.task_id,
            "stageId": new_comment.stage_id,
            "userId": new_comment.user_id,
            "comment": new_comment.comment,
            "commentType": new_comment.comment_type,
            "isInternal": new_comment.is_internal,
            "attachments": new_comment.attachments_json or [],
            "createdAt": serialize_utc_datetime(new_comment.created_at),
            "user": {
                "id": current_user.id,
                "name": current_user.name,
                "role": ", ".join(sorted(role_set(current_user))),
                "department": current_user.department,
            },
        },
    }


def get_comments(
    task_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(40, ge=1, le=100),
    include_history: bool = Query(False),
    include_seen_by: bool = Query(True),
    include_total: bool = Query(False),
    latest: bool = Query(False),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    task = db.query(Task).filter(Task.id == task_id, Task.is_deleted == False).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if current_user.id != task.creator_id and not user_is_participant(task.id, current_user.id, None, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    try:
        mark_seen(db, task.id, current_user.id)
    except SQLAlchemyError:
        pass

    comments_query = (
        db.query(TaskComment, User)
        .join(User, User.id == TaskComment.user_id)
        .filter(TaskComment.task_id == task_id)
        .order_by(TaskComment.created_at.asc(), TaskComment.id.asc())
    )
    total_comments = None
    if include_total:
        total_comments = (
            db.query(func.count(TaskComment.id))
            .filter(TaskComment.task_id == task_id)
            .scalar()
            or 0
        )
    if latest:
        # Round 9 (BUG-F3-06): the NEWEST page_size comments (still returned oldest
        # first). The chat asked for page 1 of an ascending list, so on a task with
        # more comments than that, new ones - even one just sent - never showed.
        comment_rows = list(reversed(
            db.query(TaskComment, User)
            .join(User, User.id == TaskComment.user_id)
            .filter(TaskComment.task_id == task_id)
            .order_by(TaskComment.created_at.desc(), TaskComment.id.desc())
            .offset((page - 1) * page_size).limit(page_size).all()
        ))
    else:
        comment_rows = comments_query.offset((page - 1) * page_size).limit(page_size).all()

    response = [
        {
            "id": comment.id,
            "taskId": comment.task_id,
            "stageId": comment.stage_id,
            "comment": comment.comment,
            "commentType": comment.comment_type or "general",
            "isInternal": comment.is_internal,
            "attachments": comment.attachments_json or [],
            "createdAt": serialize_utc_datetime(comment.created_at),
            "user": {
                "id": user.id if user else None,
                "name": user.name if user else "Unknown",
                "role": ", ".join(sorted(role_set(user))) if user else "unknown",
                "department": user.department if user else None,
            },
        }
        for comment, user in comment_rows
    ]

    seen_by_rows = []
    if include_seen_by:
        try:
            seen_by_rows = _dedupe_views(
                db.query(TaskView, User)
                .join(User, User.id == TaskView.user_id)
                .filter(TaskView.task_id == task_id)
                .all()
            )
        except SQLAlchemyError:
            seen_by_rows = []
    history_rows = []
    history_user_lookup = {}
    if include_history:
        try:
            history_rows = db.query(TaskEditLog).filter(TaskEditLog.task_id == task_id).order_by(TaskEditLog.created_at.desc()).limit(100).all()
        except SQLAlchemyError:
            history_rows = []
        history_user_ids = list({row.user_id for row in history_rows if row.user_id})
        if history_user_ids:
            history_user_lookup = {
                user.id: user
                for user in db.query(User).options(defer(User.avatar)).filter(User.id.in_(history_user_ids)).all()
            }
    db.commit()

    return {
        "success": True,
        "task": {
            "id": task.id,
            "taskNumber": task.task_number,
            "projectId": task.project_id,
            "title": task.title,
        },
        "comments": response,
        "pagination": {
            "page": page,
            "pageSize": page_size,
            "total": total_comments,
        },
        "history": [
            {
                "id": h.id,
                "scope": h.edit_scope,
                "before": h.before_json,
                "after": h.after_json,
                "timestamp": serialize_utc_datetime(h.created_at),
                "editor": {
                    "id": editor.id if editor else None,
                    "name": editor.name if editor else "Unknown",
                    "role": ", ".join(sorted(role_set(editor))) if editor else "unknown",
                    "department": editor.department if editor else None,
                },
            }
            for h in history_rows
            for editor in [history_user_lookup.get(h.user_id)]
        ],
        "seenBy": [
            {
                "id": user.id,
                "name": user.name,
                "role": ", ".join(sorted(role_set(user))),
                "department": user.department,
                "seenAt": serialize_utc_datetime(view.seen_at),
            }
            for view, user in seen_by_rows
        ],
    }


@cache_response(ttl=15, vary_by_user=True, namespace="tasks_notifications")
def get_my_notifications(
    request: Request,
    unread_only: bool = Query(False),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    query = db.query(TaskNotification).filter(TaskNotification.user_id == current_user.id)
    if unread_only:
        query = query.filter(TaskNotification.is_read == False)
    items = query.order_by(TaskNotification.created_at.desc()).limit(200).all()

    return {
        "success": True,
        "count": len(items),
        "notifications": [
            {
                "id": n.id,
                "taskId": n.task_id,
                "taskNumber": n.task_number,
                "projectId": n.project_id,
                "eventType": n.event_type,
                "title": n.title,
                "message": n.message,
                "actorName": (n.metadata_json or {}).get("actorName"),
                "actorRole": (n.metadata_json or {}).get("actorRole"),
                "actorDepartment": (n.metadata_json or {}).get("actorDepartment"),
                "summary": (
                    f"{(n.metadata_json or {}).get('actorDescription', 'Someone')} {n.message or n.title}"
                ).strip(),
                "isRead": n.is_read,
                "createdAt": serialize_utc_datetime(n.created_at),
                "metadata": n.metadata_json,
            }
            for n in items
        ],
    }


@cache_response(ttl=15, vary_by_user=True, namespace="tasks_outbox_unread")
def get_outbox_unread_count(
    request: Request,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    count = (
        db.query(func.count(TaskNotification.id))
        .join(Task, Task.id == TaskNotification.task_id)
        .filter(
            TaskNotification.user_id == current_user.id,
            TaskNotification.is_read == False,
            Task.creator_id == current_user.id,
            Task.is_deleted == False,
        )
        .scalar()
        or 0
    )
    return {"success": True, "unreadCount": count}


def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    n = db.query(TaskNotification).filter(
        TaskNotification.id == notification_id,
        TaskNotification.user_id == current_user.id,
    ).first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")

    n.is_read = True
    n.read_at = datetime.utcnow()
    db.commit()
    _await_from_thread(invalidate_pattern, TASK_NOTIFICATIONS_CACHE_PATTERN)
    _await_from_thread(invalidate_pattern, TASK_OUTBOX_UNREAD_CACHE_PATTERN)
    return {"success": True, "message": "Notification marked as read"}


class NotificationsReadAllIn(BaseModel):
    ids: Optional[List[int]] = Field(None, max_length=1000)


def mark_all_notifications_read(
    payload: Optional[NotificationsReadAllIn] = None,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    """Round 9 (PERF-F4-01): 'Mark all read' sent one POST per unread notification
    (up to 200 at once - each a commit and two cache invalidations). One UPDATE
    for the caller's own unread rows (optionally only the given ids)."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    query = db.query(TaskNotification).filter(
        TaskNotification.user_id == current_user.id,
        TaskNotification.is_read == False,  # noqa: E712
    )
    if payload is not None and payload.ids:
        query = query.filter(TaskNotification.id.in_(payload.ids))
    marked = query.update({TaskNotification.is_read: True, TaskNotification.read_at: datetime.utcnow()}, synchronize_session=False)
    db.commit()
    _await_from_thread(invalidate_pattern, TASK_NOTIFICATIONS_CACHE_PATTERN)
    _await_from_thread(invalidate_pattern, TASK_OUTBOX_UNREAD_CACHE_PATTERN)
    return {"success": True, "marked": int(marked or 0)}


def delete_notification(
    notification_id: int,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    n = db.query(TaskNotification).filter(
        TaskNotification.id == notification_id,
        TaskNotification.user_id == current_user.id,
    ).first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")

    db.delete(n)
    db.commit()
    _await_from_thread(invalidate_pattern, TASK_NOTIFICATIONS_CACHE_PATTERN)
    _await_from_thread(invalidate_pattern, TASK_OUTBOX_UNREAD_CACHE_PATTERN)
    return {"success": True, "message": "Notification removed"}


def get_web_push_config(
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    return _web_push_status_payload()


def send_test_notification(
    current_user: User = Depends(get_current_user_from_session),
):
    """Send a test alert to the caller's own devices: open tabs (sound and
    popup) and, when push is configured, a web push. Lets a user check their
    browser setup without messaging anyone."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    queued = notification_dispatcher.enqueue(current_user.id, {
        "eventType": "notification_test",
        "title": "Test notification",
        "message": "Notifications are working on this device.",
        "metadata": {"sentAt": datetime.utcnow().isoformat()},
    })
    return {
        "success": queued,
        "webPush": _web_push_status_payload(),
        "dispatcher": notification_dispatcher.status(),
    }


def subscribe_web_push(
    payload: WebPushSubscriptionUpsertPayload,
    request: Request,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not web_push_enabled():
        raise HTTPException(status_code=503, detail="Web push is not configured on the server")

    subscription_payload = payload.subscription
    endpoint = subscription_payload.endpoint.strip()
    if not endpoint:
        raise HTTPException(status_code=400, detail="Subscription endpoint is required")

    now = datetime.utcnow()
    subscription = (
        db.query(WebPushSubscription)
        .filter(WebPushSubscription.endpoint == endpoint)
        .first()
    )
    if not subscription:
        subscription = WebPushSubscription(
            user_id=current_user.id,
            endpoint=endpoint,
            created_at=now,
        )
        db.add(subscription)

    subscription.user_id = current_user.id
    subscription.p256dh = subscription_payload.keys.p256dh.strip()
    subscription.auth = subscription_payload.keys.auth.strip()
    subscription.expiration_time = _coerce_web_push_expiration(subscription_payload.expirationTime)
    subscription.user_agent = (request.headers.get("user-agent") or "").strip()[:1000]
    subscription.updated_at = now
    subscription.is_active = True
    subscription.failure_reason = None
    subscription.last_failure_at = None
    db.flush()
    # Round 9 (PERF-B2-07): a user keeps at most WEB_PUSH_MAX_SUBSCRIPTIONS_PER_USER
    # active subscriptions (default 10); the oldest are switched off.
    keep = _web_push_max_subscriptions()
    stale_ids = [
        row.id for row in db.query(WebPushSubscription.id)
        .filter(WebPushSubscription.user_id == current_user.id, WebPushSubscription.is_active == True)
        .order_by(WebPushSubscription.updated_at.desc(), WebPushSubscription.id.desc())
        .offset(keep)
        .all()
    ]
    if stale_ids:
        db.query(WebPushSubscription).filter(WebPushSubscription.id.in_(stale_ids)).update(
            {WebPushSubscription.is_active: False}, synchronize_session=False)

    db.commit()
    _push_subscribers.added(current_user.id)   # round 11: pushes reach this device at once
    return {"success": True, "enabled": True}


def unsubscribe_web_push(
    payload: WebPushSubscriptionDeletePayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    endpoint = payload.endpoint.strip()
    if not endpoint:
        raise HTTPException(status_code=400, detail="Subscription endpoint is required")

    subscription = (
        db.query(WebPushSubscription)
        .filter(
            WebPushSubscription.user_id == current_user.id,
            WebPushSubscription.endpoint == endpoint,
        )
        .first()
    )
    if not subscription:
        return {"success": True}

    db.delete(subscription)
    db.commit()
    return {"success": True}


def debug_current_user(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    if not current_user:
        return {"authenticated": False, "message": "No user logged in"}

    return {
        "authenticated": True,
        "user": {
            "id": current_user.id,
            "name": current_user.name,
            "email": current_user.email,
            "department": current_user.department,
            "position": current_user.position,
            "resolvedRoles": sorted(list(role_set(current_user))),
        },
        "stats": TaskHelpers.get_task_statistics(current_user.id, db),
    }
