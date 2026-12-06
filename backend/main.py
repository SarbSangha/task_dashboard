# main.py - Clean and Consolidated
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from contextlib import asynccontextmanager
from datetime import datetime
import asyncio
import os
import re
import time
import traceback
from typing import Optional
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SQLAlchemyPoolTimeout
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError  # round 11 (ARCH-R11-04)

# FIXED: Use relative imports or backend prefix
from database_config import (
    operational_engine,
    archive_engine,
    Base,
    ArchiveBase,
    OperationalSessionLocal,
    ArchiveSessionLocal,
    OPERATIONAL_DB_URL,
    ARCHIVE_DB_URL,
    ConnectionPoolSaturatedError,
)
from db_migrations import ensure_operational_schema
import utils.xlsx_safe  # noqa: F401,E402  round 11 (SEC-R11-B5-01): every workbook drops XML-illegal characters

from models_new import User, Task, TaskParticipant, TaskStatusHistory, ArchivedTask, ActivityLog
import providers.chatgpt  # noqa: F401 (registers ChatGPT Conversation* models onto Base.metadata)
from providers.chatgpt import router as chatgpt_router
from providers.claude import router as claude_router
from providers.elevenlabs import router as elevenlabs_router
from providers.elevenlabs.asset_mirror import mirror_pending_generations as mirror_pending_elevenlabs_generations
from providers.elevenlabs.asset_mirror import mirror_pending_content_generations as mirror_pending_elevenlabs_content_generations
from providers.envato import router as envato_router
from providers.flow import router as flow_router
from providers.freepik import router as freepik_router
from providers.flow.asset_mirror import mirror_pending_generations as mirror_pending_flow_generations
from providers.freepik.asset_mirror import mirror_pending_generations as mirror_pending_freepik_generations
from providers.heygen import router as heygen_router
from providers.heygen.asset_mirror import mirror_pending_generations as mirror_pending_heygen_generations
from providers.higgsfield import router as higgsfield_router
from providers.splice import router as splice_router
from providers.cursor import router as cursor_router
from providers.claude_code import router as claude_code_router
from providers.figma import router as figma_router
from providers.epidemicsound import router as epidemicsound_router
from providers.suno import router as suno_router
from providers.grammarly_docs import router as grammarly_docs_router
# Import routers
from routers import auth_router
from routers.tasks import router as tasks_router
from routers import drafts_router
from routers import archive_router
from routers import upload
from routers import activity_router
from routers import admin_router
from routers import buffer_router
from routers import clients_router
from routers import avatar_router
from routers import state_machines_router
from routers import server_errors_router
from utils import server_errors
from routers import groups_router
from routers import direct_messages_router
from routers import it_tools_router
from routers import suno_balance_router
from routers import epidemicsound_balance_router
from routers import direct_signin_router
from routers import notification_sounds_router
from routers import extension_release_router
from routers import mailbox_admin_router
from routers import generation_projects_router
from routers import generation_records_router
from routers import rmw_data_export_router
from routers import generation_recovery_router
from routers import generation_collections_router
from routers import provider_card_admin_router
from routers import reports_router
from routers import task_report_router
from routers import credit_rates_router
from routers import report_distribution_router
from routers import telegram_alerts_router
from routers import tool_subscription_router
from routers import usage_intelligence_router
from routers import credit_report_router
from routers import assistant_router
from routers import sheet_activity_router
from routers import sheets_router
from routers import ai_library_router
from utils import cache as cache_utils

# Import auth utilities for system status
from auth import SESSION_STORE
from auth import get_password_hash
from auth import cleanup_expired_reset_tokens, cleanup_expired_sessions
from routers.tasks_router import notification_dispatcher
from services.notification_outbox_service import dispatch_notification_outbox_batch
from utils.notification_bus import notification_bus
from services.role_service import ensure_super_admin
from utils.permissions import require_admin  # SEC-040
from routers.report_distribution_router import process_due_schedules

from services.job_lease import singleton_job  # ARCH-002: one owner per background job

def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _allowed_origins() -> list[str]:
    env_origins = _split_csv(os.getenv("CORS_ORIGINS", ""))
    frontend_url = (os.getenv("FRONTEND_URL") or "").strip()
    # SEC-016: with allow_credentials, every origin here can make logged-in
    # requests. Production gets only the real https dashboards; plain-http
    # and developer origins (localhost, the old LAN IP) only outside
    # production. Anything else goes in CORS_ORIGINS explicitly.
    defaults = [
        "https://dashboard.ritzmediaworld.in",
        "https://dashboard.ritzmediaworld.com",
        "https://task-dashboard-1-um9m.onrender.com",
    ]
    if not _is_production():
        defaults += [
            "http://localhost:3000",
            "http://localhost:5173",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:5173",
        ]
    merged = []
    for origin in [*env_origins, frontend_url, *defaults]:
        if origin and origin not in merged:
            merged.append(origin)
    return merged


def _display_frontend_url() -> str:
    frontend_url = (os.getenv("FRONTEND_URL") or "").strip()
    if frontend_url:
        return frontend_url
    return "not configured"


def _is_production() -> bool:
    environment = (os.getenv("ENVIRONMENT") or "").strip().lower()
    render_flag = (os.getenv("RENDER") or "").strip().lower()
    return environment == "production" or render_flag in {"1", "true", "yes", "on"}


def _allowed_origin_regex() -> str | None:
    configured = (os.getenv("CORS_ALLOW_ORIGIN_REGEX") or "").strip()
    if configured:
        return configured
    # The old CORS_ALLOW_RENDER_PREVIEWS switch (any *.onrender.com, with
    # credentials) is gone: anyone can host a page there (SEC-016 / SEC-001).
    # List preview origins exactly in CORS_ORIGINS instead.
    return None


def _origin_allowed(origin: str) -> bool:
    normalized = (origin or "").strip()
    if not normalized:
        return False
    if normalized in _allowed_origins():
        return True
    origin_regex = _allowed_origin_regex()
    return bool(origin_regex and re.fullmatch(origin_regex, normalized))


def _mask_db_url(url: str) -> str:
    if not url:
        return ""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" not in rest:
        return f"{scheme}://{rest}"
    creds, tail = rest.split("@", 1)
    if ":" in creds:
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{tail}"
    return f"{scheme}://***@{tail}"


def _ascii_safe_text(value: object) -> str:
    return f"{value}".encode("ascii", "backslashreplace").decode("ascii")


def _safe_print(value: object = "") -> None:
    print(_ascii_safe_text(value))


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool_env(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _startup_schema_sync_enabled() -> bool:
    raw = (os.getenv("RUN_STARTUP_SCHEMA_SYNC") or "").strip()
    if raw:
        return _bool_env("RUN_STARTUP_SCHEMA_SYNC", True)
    return not _is_production()


def _redis_configured() -> bool:
    return bool((os.getenv("REDIS_URL") or "").strip())


def _is_local_request(request: Request) -> bool:
    client_host = request.client.host if request.client else ""
    return client_host in {"127.0.0.1", "::1", "localhost"}


_SYSTEM_STATUS_CACHE: dict = {"expires_at": 0.0, "payload": None}


async def _periodic_auth_store_cleanup(interval_seconds: int = 3600) -> None:
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            expired_sessions, expired_reset_tokens = await asyncio.wait_for(
                asyncio.to_thread(
                    lambda: (
                        cleanup_expired_sessions(),
                        cleanup_expired_reset_tokens(),
                    )
                ),
                timeout=10,
            )
            if expired_sessions or expired_reset_tokens:
                _safe_print(
                    "Auth cleanup removed "
                    f"sessions={expired_sessions} resetTokens={expired_reset_tokens}"
                )
        except Exception as exc:
            _safe_print(f"Auth cleanup failed: {exc}")


# Both periodic dispatchers below hand their work to a worker thread and guard
# it with asyncio.wait_for(). On timeout wait_for() only abandons the *await* —
# Python cannot cancel a thread, so the worker keeps running. That is why each
# worker owns its session end-to-end instead of receiving one created out here:
# a session closed on the event-loop side while the worker is still using it
# gets silently re-opened by SQLAlchemy on the worker's next query, and that
# replacement connection is never closed by anyone. Under NullPool (the hosted
# Supabase pooler path, see database_config.py) that is one real Postgres
# connection leaked per timeout, until the process is restarted.
@singleton_job("report-schedules", ttl_seconds=1200, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-B4-10)
def _run_report_schedule_cycle() -> dict:
    db = OperationalSessionLocal()
    try:
        return process_due_schedules(db)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("notification-outbox", ttl_seconds=300, skipped=0, no_overlap=True)  # one worker only (ARCH-002), never overlapping (round 9 REL-B4-10: no double dispatch)
def _run_notification_outbox_cycle(limit: int) -> int:
    db = OperationalSessionLocal()
    try:
        return dispatch_notification_outbox_batch(db, notification_dispatcher, limit=limit)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("freepik-asset-mirror", ttl_seconds=1800, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-005)
def _run_freepik_asset_mirror_cycle(limit: int) -> dict:
    db = OperationalSessionLocal()
    try:
        return mirror_pending_freepik_generations(db, limit=limit)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("flow-asset-mirror", ttl_seconds=1800, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-005)
def _run_flow_asset_mirror_cycle(limit: int) -> dict:
    db = OperationalSessionLocal()
    try:
        return mirror_pending_flow_generations(db, limit=limit)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("heygen-asset-mirror", ttl_seconds=1800, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-005)
def _run_heygen_asset_mirror_cycle(limit: int) -> dict:
    db = OperationalSessionLocal()
    try:
        return mirror_pending_heygen_generations(db, limit=limit)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("elevenlabs-asset-mirror", ttl_seconds=1800, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-005)
def _run_elevenlabs_asset_mirror_cycle(limit: int) -> dict:
    db = OperationalSessionLocal()
    try:
        return mirror_pending_elevenlabs_generations(db, limit=limit)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("elevenlabs-content-mirror", ttl_seconds=900, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-005)
def _run_elevenlabs_content_mirror_cycle(limit: int) -> dict:
    db = OperationalSessionLocal()
    try:
        return mirror_pending_elevenlabs_content_generations(db, limit=limit)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@singleton_job("sheets-poll", ttl_seconds=600, skipped=[], no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-B4-10)
def _run_sheets_poll_cycle() -> list:
    from services.sheets import poll_due_sheets

    return poll_due_sheets(OperationalSessionLocal)


async def _periodic_sheets_poll(interval_seconds: int = 90) -> None:
    """Snapshot every registered Google Sheet and record what changed
    (services/sheets/tracker.py). The scheduled Claude agent writes through
    the Sheets API, which fires no Apps Script trigger, so this diff is the
    only way its responses are seen. Each sheet carries a poll lease, so
    several workers never poll the same sheet at once."""
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            results = await asyncio.wait_for(asyncio.to_thread(_run_sheets_poll_cycle),
                                             timeout=max(60, _int_env("SHEETS_POLL_TIMEOUT_SECONDS", 300)))
            for r in results:
                if r.get("error") or r.get("events"):
                    _safe_print(f"Sheets poll sheet={r.get('sheetId')} events={r.get('events', 0)} error={r.get('error')}")
        except Exception as exc:
            _safe_print(f"Sheets poll failed: {exc}")


@singleton_job("capture-normalize-retry", ttl_seconds=900, skipped={}, no_overlap=True)  # one worker only (ARCH-002)
def _run_capture_retry_sweep() -> dict:
    from services.capture_retry_sweep import run_sweep
    return run_sweep()


async def _periodic_capture_retry_sweep(interval_seconds: int = 600) -> None:
    """Round 11 (REL-R11-B4-05): re-run capture events whose normalization failed (deadlock,
    timeout, pooler drop...) - they used to stay unprojected for good."""
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            result = await asyncio.wait_for(asyncio.to_thread(_run_capture_retry_sweep), timeout=600)
            if result and (result.get("projected") or result.get("failed")):
                _safe_print(f"Capture retry sweep: {result}")
        except Exception as exc:
            _safe_print(f"Capture retry sweep failed: {exc}")


@singleton_job("telegram-alerts", ttl_seconds=1200, skipped={}, no_overlap=True)  # one worker only (ARCH-002), never overlapping (REL-B4-10, REL-B2-04)
def _run_telegram_alerts_cycle() -> dict:
    from services.telegram_alerts import run_cycle
    db = OperationalSessionLocal()
    try:
        return run_cycle(db)
    finally:
        db.close()


async def _periodic_telegram_alerts(interval_seconds: int = 300) -> None:
    """Tool renewal / credit alerts on Telegram (services/telegram_alerts.py):
    reads the bot's new chats, sends the daily digest and instant alerts. A
    fast no-op until an admin connects a bot in Admin Queue -> Telegram Alerts;
    a lease keeps several workers from sending twice."""
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            result = await asyncio.wait_for(asyncio.to_thread(_run_telegram_alerts_cycle),
                                            timeout=max(60, _int_env("TELEGRAM_ALERTS_TIMEOUT_SECONDS", 120)))
            if result.get("error") or result.get("digest") or result.get("alerts"):
                _safe_print(f"Telegram alerts: {result}")
        except Exception as exc:
            _safe_print(f"Telegram alerts cycle failed: {exc}")


async def _periodic_report_schedule_dispatch(interval_seconds: int = 300) -> None:
    """Fire due report schedules (daily/weekly/monthly email delivery).

    Without this loop a saved schedule never runs — the run-due endpoint exists
    but nothing was calling it, so schedules sat pending forever.
    """
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_run_report_schedule_cycle),
                timeout=max(30, _int_env("REPORT_SCHEDULE_TIMEOUT_SECONDS", 300)),
            )
            if result.get("processed"):
                sent = sum(1 for r in result.get("results", []) if r.get("status") == "sent")
                _safe_print(f"Report schedules processed={result['processed']} sent={sent}")
        except Exception as exc:
            _safe_print(f"Report schedule dispatch failed: {exc}")


async def _periodic_notification_outbox_dispatch(interval_seconds: int = 30) -> None:
    while True:
        await asyncio.sleep(max(5, interval_seconds))
        try:
            dispatched = await asyncio.wait_for(
                asyncio.to_thread(
                    _run_notification_outbox_cycle,
                    _int_env("NOTIFICATION_OUTBOX_BATCH_SIZE", 100),
                ),
                timeout=max(5, _int_env("NOTIFICATION_OUTBOX_DISPATCH_TIMEOUT_SECONDS", 20)),
            )
            if dispatched:
                _safe_print(f"Notification outbox dispatched={dispatched}")
        except Exception as exc:
            _safe_print(f"Notification outbox dispatch failed: {exc}")


async def _periodic_freepik_asset_mirror_dispatch(interval_seconds: int = 300) -> None:
    """Mirrors Freepik/Pikaso's signed CDN assets into our own R2 storage
    before their exp= token expires and the original goes dead - see
    providers/freepik/asset_mirror.py's module docstring. A no-op (fast
    return) when R2 isn't configured, so this loop is always safe to start.
    """
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            stats = await asyncio.wait_for(
                asyncio.to_thread(
                    _run_freepik_asset_mirror_cycle,
                    _int_env("FREEPIK_ASSET_MIRROR_BATCH_SIZE", 25),
                ),
                timeout=max(30, _int_env("FREEPIK_ASSET_MIRROR_TIMEOUT_SECONDS", 180)),
            )
            if stats.get("scanned"):
                _safe_print(
                    "Freepik asset mirror scanned="
                    f"{stats['scanned']} mirrored={stats['mirrored']} "
                    f"skipped={stats['skipped']} failed={stats['failed']}"
                )
        except Exception as exc:
            _safe_print(f"Freepik asset mirror dispatch failed: {exc}")


async def _periodic_flow_asset_mirror_dispatch(interval_seconds: int = 300) -> None:
    """Mirrors Flow's signed CDN assets into our own R2 storage before their
    Expires=/Signature= token expires and the original goes dead - see
    providers/flow/asset_mirror.py's module docstring. A no-op (fast return)
    when R2 isn't configured, so this loop is always safe to start.
    """
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            stats = await asyncio.wait_for(
                asyncio.to_thread(
                    _run_flow_asset_mirror_cycle,
                    _int_env("FLOW_ASSET_MIRROR_BATCH_SIZE", 25),
                ),
                timeout=max(30, _int_env("FLOW_ASSET_MIRROR_TIMEOUT_SECONDS", 180)),
            )
            if stats.get("scanned"):
                _safe_print(
                    "Flow asset mirror scanned="
                    f"{stats['scanned']} mirrored={stats['mirrored']} "
                    f"skipped={stats['skipped']} failed={stats['failed']}"
                )
        except Exception as exc:
            _safe_print(f"Flow asset mirror dispatch failed: {exc}")


async def _periodic_heygen_asset_mirror_dispatch(interval_seconds: int = 300) -> None:
    """Mirrors HeyGen's signed CDN assets into our own R2 storage before their
    Expires=/Signature= token expires and the original goes dead - see
    providers/heygen/asset_mirror.py's module docstring. A no-op (fast
    return) when R2 isn't configured, so this loop is always safe to start.
    """
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            stats = await asyncio.wait_for(
                asyncio.to_thread(
                    _run_heygen_asset_mirror_cycle,
                    _int_env("HEYGEN_ASSET_MIRROR_BATCH_SIZE", 25),
                ),
                timeout=max(30, _int_env("HEYGEN_ASSET_MIRROR_TIMEOUT_SECONDS", 180)),
            )
            if stats.get("scanned"):
                _safe_print(
                    "HeyGen asset mirror scanned="
                    f"{stats['scanned']} mirrored={stats['mirrored']} "
                    f"skipped={stats['skipped']} failed={stats['failed']}"
                )
        except Exception as exc:
            _safe_print(f"HeyGen asset mirror dispatch failed: {exc}")


async def _periodic_elevenlabs_asset_mirror_dispatch(interval_seconds: int = 300) -> None:
    """Mirrors ElevenLabs' own audio asset URLs into our own R2 storage - see
    providers/elevenlabs/asset_mirror.py's module docstring (including the
    open question of whether a candidate URL is ever actually present on a
    real row yet). A no-op (fast return) when R2 isn't configured, so this
    loop is always safe to start.
    """
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            stats = await asyncio.wait_for(
                asyncio.to_thread(
                    _run_elevenlabs_asset_mirror_cycle,
                    _int_env("ELEVENLABS_ASSET_MIRROR_BATCH_SIZE", 25),
                ),
                timeout=max(30, _int_env("ELEVENLABS_ASSET_MIRROR_TIMEOUT_SECONDS", 180)),
            )
            if stats.get("scanned"):
                _safe_print(
                    "ElevenLabs asset mirror scanned="
                    f"{stats['scanned']} mirrored={stats['mirrored']} "
                    f"skipped={stats['skipped']} failed={stats['failed']}"
                )
        except Exception as exc:
            _safe_print(f"ElevenLabs asset mirror dispatch failed: {exc}")


async def _periodic_elevenlabs_content_mirror_dispatch(interval_seconds: int = 120) -> None:
    """Backs up ElevenLabs Image & Video files (and only those - see
    providers/elevenlabs/asset_mirror.py's mirror_pending_content_generations
    and the lifespan comment below on why the general ElevenLabs sweep stays
    off). Their download links expire ~2 hours after capture, hence the short
    default interval."""
    while True:
        await asyncio.sleep(max(60, interval_seconds))
        try:
            stats = await asyncio.wait_for(
                asyncio.to_thread(
                    _run_elevenlabs_content_mirror_cycle,
                    _int_env("ELEVENLABS_CONTENT_MIRROR_BATCH_SIZE", 10),
                ),
                timeout=max(30, _int_env("ELEVENLABS_CONTENT_MIRROR_TIMEOUT_SECONDS", 300)),
            )
            if stats.get("scanned"):
                _safe_print(
                    "ElevenLabs Image & Video backup scanned="
                    f"{stats['scanned']} mirrored={stats['mirrored']} "
                    f"skipped={stats['skipped']} failed={stats['failed']}"
                )
        except Exception as exc:
            _safe_print(f"ElevenLabs Image & Video backup dispatch failed: {exc}")


# ==================== LIFESPAN EVENT ====================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events"""
    # ARCH-001: the lifespan sweeps (asyncio.to_thread), OTP/IMAP fetches and
    # web-push all share asyncio's default executor, which is only
    # min(32, cpu+4) threads - about 6 on a 2-vCPU host. A few slow mirror or
    # IMAP calls then queued every other background call behind them. Give it
    # an explicit size (request handlers use AnyIO's own pool, not this one).
    from concurrent.futures import ThreadPoolExecutor

    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=max(8, _int_env("ASYNCIO_DEFAULT_THREADS", 32)), thread_name_prefix="rmw-bg")
    )
    # Round 11 (ARCH-R11-06): the request pool size (THREADPOOL_SIZE, default 40) and the
    # share slow work may hold (SLOW_WORK_MAX_THREADS, default 40 %) - see utils/bulkhead.py.
    from utils.bulkhead import configure_threadpool, slow_work_limit

    _safe_print(f"Request thread pool: {configure_threadpool()} threads, slow work capped at {slow_work_limit()}")
    _safe_print("\n" + "="*60)
    _safe_print("STARTING TASK MANAGEMENT SYSTEM")
    _safe_print("="*60)
    # Round 11 (SEC-R11-B6-05): refuse to start in production with a missing, placeholder or
    # short SECRET_KEY (it signs every session) - a clear startup error instead of a server
    # anyone can forge an admin session for.
    from auth import validate_production_secret_key

    validate_production_secret_key()

    if _startup_schema_sync_enabled():
        # Prefer external migrations in production; startup schema sync defaults off there.
        _safe_print("\nInitializing operational database...")
        _safe_print(f"Operational DB target: {_mask_db_url(OPERATIONAL_DB_URL)}")
        Base.metadata.create_all(bind=operational_engine)
        ensure_operational_schema(operational_engine)
        _safe_print(f"Operational database ready: {operational_engine.dialect.name}")
        
        _safe_print("\nInitializing archive database...")
        _safe_print(f"Archive DB target: {_mask_db_url(ARCHIVE_DB_URL)}")
        ArchiveBase.metadata.create_all(bind=archive_engine)
        _safe_print(f"Archive database ready: {archive_engine.dialect.name}")
    else:
        _safe_print("\nStartup schema sync disabled.")

    # Optional default-admin bootstrap, driven by environment variables instead of hardcoded account details.
    op_db = OperationalSessionLocal()
    try:
        admin_email = (os.getenv("DEFAULT_ADMIN_EMAIL") or "").strip()
        bootstrap_password = (os.getenv("DEFAULT_ADMIN_BOOTSTRAP_PASSWORD") or "").strip()
        configured_roles = [
            role.lower()
            for role in _split_csv(os.getenv("DEFAULT_ADMIN_ROLES", ""))
            if role.strip()
        ]

        admin = None
        if admin_email:
            # REL-006: a database blip at boot used to crash the whole app here.
            # Skip the bootstrap (the next start retries) instead.
            try:
                admin = (
                    op_db.query(User)
                    .filter(User.email == admin_email)
                    .order_by(User.id.asc())
                    .first()
                )
            except SQLAlchemyError as exc:
                op_db.rollback()
                _safe_print(f"WARNING: default-admin bootstrap skipped, database unavailable: {exc.__class__.__name__}")
                admin_email = ""

            if not admin_email:
                pass  # lookup failed above; nothing to bootstrap this time
            elif not admin:
                if not bootstrap_password:
                    raise RuntimeError(
                        "Configured default admin account is missing. Create it manually or set "
                        "DEFAULT_ADMIN_BOOTSTRAP_PASSWORD for a one-time bootstrap."
                    )
                admin = User(
                    email=admin_email,
                    name="Administrator",
                    hashed_password=get_password_hash(bootstrap_password),
                    position="admin",
                    department="ADMIN",
                    roles_json=configured_roles,
                    is_admin=True,
                    is_active=True,
                )
                op_db.add(admin)
            else:
                _safe_print(f"Default admin {admin_email} already exists; bootstrap will not mutate existing user.")
                if configured_roles:
                    _safe_print("DEFAULT_ADMIN_ROLES ignored for existing user; update roles from admin UI or database.")
        else:
            _safe_print("Default admin bootstrap disabled: DEFAULT_ADMIN_EMAIL is not set.")

        try:
            op_db.commit()
        except SQLAlchemyError as exc:  # REL-006
            op_db.rollback()
            _safe_print(f"WARNING: default-admin bootstrap not saved, database unavailable: {exc.__class__.__name__}")

        # The super admin's admin access cannot be removed from the admin UI.
        # Best-effort: an unreachable database must not block startup - the
        # seed simply runs again on the next start.
        try:
            super_admin = ensure_super_admin(op_db, os.getenv("SUPER_ADMIN_EMAIL") or admin_email)
            op_db.commit()
            if super_admin:
                _safe_print(f"Super admin ensured: {super_admin.email}")
        except SQLAlchemyError as exc:
            op_db.rollback()
            _safe_print(f"WARNING: super admin check skipped, database unavailable: {exc.__class__.__name__}")

        # Captures stored before a tool had a default price (Suno: 5 credits
        # per song) get it now; same best-effort rule as above.
        try:
            from services.generation_pricing import stamp_unpriced
            stamped = stamp_unpriced(op_db)
            op_db.commit()
            if stamped:
                _safe_print(f"Priced {stamped} generations with the default credits per generation")
        except SQLAlchemyError as exc:
            op_db.rollback()
            _safe_print(f"WARNING: default generation pricing skipped, database unavailable: {exc.__class__.__name__}")

        # Tool seats and single-seat locks still held by users deleted before
        # deleting a user released them.
        try:
            from services.tool_access_cleanup import release_deleted_users_tool_access
            closed = release_deleted_users_tool_access(op_db)
            op_db.commit()
            if closed:
                _safe_print(f"Closed {closed} tool seats held by deleted users")
        except SQLAlchemyError as exc:
            op_db.rollback()
            _safe_print(f"WARNING: deleted-user tool cleanup skipped, database unavailable: {exc.__class__.__name__}")
    finally:
        op_db.close()
    
    _safe_print("\n" + "="*60)
    _safe_print("APPLICATION READY")
    _safe_print("="*60)
    _safe_print("\nAPI Documentation: http://localhost:8000/docs")
    _safe_print(f"Operational DB: {_mask_db_url(OPERATIONAL_DB_URL)}")
    _safe_print(f"Archive DB: {_mask_db_url(ARCHIVE_DB_URL)}")
    try:
        await cache_utils.init_redis()
    except Exception as exc:
        _safe_print(f"Redis initialization failed; continuing without Redis: {exc}")
    try:
        notification_dispatcher.start()
    except Exception as exc:
        _safe_print(f"Notification dispatcher failed to start; continuing degraded: {exc}")
    try:
        # Lets every uvicorn worker deliver to sockets held by the others.
        await notification_bus.start(notification_dispatcher.deliver_from_peer)
    except Exception as exc:
        _safe_print(f"Notification bus failed to start; realtime stays per-worker: {exc}")
    auth_cleanup_task = asyncio.create_task(
        _periodic_auth_store_cleanup(_int_env("AUTH_CLEANUP_INTERVAL_SECONDS", 3600)),
        name="auth-store-cleanup",
    )
    notification_outbox_task = asyncio.create_task(
        _periodic_notification_outbox_dispatch(_int_env("NOTIFICATION_OUTBOX_INTERVAL_SECONDS", 30)),
        name="notification-outbox-dispatch",
    )
    report_schedule_task = asyncio.create_task(
        _periodic_report_schedule_dispatch(_int_env("REPORT_SCHEDULE_INTERVAL_SECONDS", 300)),
        name="report-schedule-dispatch",
    )
    freepik_asset_mirror_task = asyncio.create_task(
        _periodic_freepik_asset_mirror_dispatch(_int_env("FREEPIK_ASSET_MIRROR_INTERVAL_SECONDS", 300)),
        name="freepik-asset-mirror-dispatch",
    )
    flow_asset_mirror_task = asyncio.create_task(
        _periodic_flow_asset_mirror_dispatch(_int_env("FLOW_ASSET_MIRROR_INTERVAL_SECONDS", 300)),
        name="flow-asset-mirror-dispatch",
    )
    heygen_asset_mirror_task = asyncio.create_task(
        _periodic_heygen_asset_mirror_dispatch(_int_env("HEYGEN_ASSET_MIRROR_INTERVAL_SECONDS", 300)),
        name="heygen-asset-mirror-dispatch",
    )
    sheets_poll_task = asyncio.create_task(
        _periodic_sheets_poll(_int_env("SHEETS_POLL_INTERVAL_SECONDS", 90)),
        name="sheets-poll",
    )
    # ElevenLabs' periodic asset-mirror sweep is intentionally NOT started
    # (unlike Freepik's/HeyGen's above). Confirmed 2026-08-13 (see
    # providers/elevenlabs/CAPTURE_CONTRACT.md's "Audio asset delivery"
    # section): ElevenLabs' history row never carries a downloadable audio
    # URL, and the real audio endpoint requires the browser's own session -
    # this backend has no way to ever fetch it, so mirror_pending_generations()
    # would always find zero candidates for every row, permanently marking it
    # asset_mirror_status="skipped". Running that on a timer isn't harmless
    # here the way it is for Freepik/HeyGen (nothing-to-mirror-yet vs.
    # nothing-to-mirror-ever look identical) - it actively races ahead of and
    # mislabels rows that DO have real audio waiting on the extension's
    # POST /capture/audio push path (browser-side, only fires once someone
    # actually plays/downloads the clip in ElevenLabs' own UI), making a
    # genuinely-pending row look permanently unavailable. The endpoint/module
    # are left in place (harmless if ever manually invoked, e.g. from a
    # future admin action or once a real signed-URL path is discovered) -
    # just not wired to run automatically.
    #
    # Image & Video (2026-10-29) is the exception: those rows DO carry a
    # public signed download_url (valid ~2h), so a separate sweep scoped to
    # just those sources - and only rows that already have a URL, so it can
    # never mislabel anything "skipped" - backs them up.
    elevenlabs_content_mirror_task = asyncio.create_task(
        _periodic_elevenlabs_content_mirror_dispatch(_int_env("ELEVENLABS_CONTENT_MIRROR_INTERVAL_SECONDS", 120)),
        name="elevenlabs-content-mirror-dispatch",
    )
    telegram_alerts_task = asyncio.create_task(
        _periodic_telegram_alerts(_int_env("TELEGRAM_ALERTS_INTERVAL_SECONDS", 300)),
        name="telegram-alerts",
    )
    capture_retry_task = asyncio.create_task(
        _periodic_capture_retry_sweep(_int_env("CAPTURE_RETRY_SWEEP_INTERVAL_SECONDS", 600)),
        name="capture-normalize-retry",
    )
    _safe_print(f"Frontend: {_display_frontend_url()}\n")

    try:
        yield
    finally:
        auth_cleanup_task.cancel()
        notification_outbox_task.cancel()
        report_schedule_task.cancel()
        freepik_asset_mirror_task.cancel()
        heygen_asset_mirror_task.cancel()
        flow_asset_mirror_task.cancel()
        elevenlabs_content_mirror_task.cancel()
        sheets_poll_task.cancel()
        telegram_alerts_task.cancel()
        capture_retry_task.cancel()
        await asyncio.gather(
            auth_cleanup_task, notification_outbox_task, report_schedule_task,
            freepik_asset_mirror_task, heygen_asset_mirror_task, flow_asset_mirror_task,
            elevenlabs_content_mirror_task, sheets_poll_task, telegram_alerts_task, capture_retry_task,
            return_exceptions=True,
        )
        await notification_dispatcher.stop()
        await notification_bus.stop()
    
    _safe_print("\nShutting down gracefully...")
    await cache_utils.close_redis()
    operational_engine.dispose()
    if archive_engine is not operational_engine:
        archive_engine.dispose()


# ==================== CREATE APP ====================
app = FastAPI(
    title="Task Management System",
    description="Dual Database Task Management with Archive & Audit Trail",
    version="2.0.0",
    lifespan=lifespan,
    # SEC-040: no public API map in production; local development keeps /docs.
    docs_url=None if _is_production() else "/docs",
    redoc_url=None if _is_production() else "/redoc",
    openapi_url=None if _is_production() else "/openapi.json",
)


# ==================== CAPTURE REQUEST GUARD ====================
# SEC-026 body-size limits + CHK-005 concurrency cap for /api/providers/...
# (see utils/capture_guard.py). Added before CORS so CORS wraps it and its
# 413 / 503 answers still carry CORS headers. The capture code is unchanged.
from utils.capture_guard import CaptureRequestGuard  # noqa: E402

app.add_middleware(CaptureRequestGuard)


# ==================== CORS MIDDLEWARE ====================
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins(),
    allow_origin_regex=_allowed_origin_regex(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Set-Cookie"],
)


_LONG_QUERY_PATH = re.compile(r"(export|workbook|\.xlsx$|\.csv$|\.pdf$|/live-sheet$)", re.IGNORECASE)


@app.middleware("http")
async def ensure_cors_headers_on_error_responses(request: Request, call_next):
    started_at = time.perf_counter()
    crashed = False
    # Round 11 (ARCH-R11-04): exports / workbooks / CSV / live sheet get the long query deadline.
    from database_config import LONG_REQUEST_STATEMENT_TIMEOUT_MS, request_statement_timeout_override

    timeout_token = request_statement_timeout_override.set(
        LONG_REQUEST_STATEMENT_TIMEOUT_MS if _LONG_QUERY_PATH.search(request.url.path or "") else None
    )
    try:
        response = await call_next(request)
    except Exception as exc:
        crashed = True
        response = _crash_response(request, exc, int((time.perf_counter() - started_at) * 1000))
    origin = (request.headers.get("origin") or "").strip()
    if origin and _origin_allowed(origin) and "access-control-allow-origin" not in response.headers:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Credentials"] = "true"
    elapsed_ms = int((time.perf_counter() - started_at) * 1000)
    slow_request_ms = max(1000, _int_env("SLOW_REQUEST_LOG_MS", 3000))
    if elapsed_ms >= slow_request_ms or request.url.path in {"/api/auth/login", "/api/auth/me"}:
        _safe_print(
            f"REQUEST {request.method} {request.url.path} "
            f"status={response.status_code} elapsed_ms={elapsed_ms}"
        )
    if not crashed:
        # Admin Queue -> Server Errors: other 5xx answers and slow requests.
        server_errors.record_response(request, response.status_code, elapsed_ms)
    request_statement_timeout_override.reset(timeout_token)
    return response


def _crash_response(request: Request, exc: Exception, elapsed_ms: Optional[int] = None) -> JSONResponse:
    """An unhandled exception: the full traceback goes to the console and the
    Server Errors log; the browser gets a reference code, never the exception
    text (it can carry SQL, table names and values)."""
    _safe_print(f"Unhandled exception: {exc}")
    _safe_print("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    reference = server_errors.record_exception(request, exc, elapsed_ms=elapsed_ms)
    _safe_print(f"Reference: {reference}")
    message = f"Something went wrong on the server (ref {reference}). Please try again or share this reference."
    return JSONResponse(
        status_code=500,
        content={"success": False, "message": message, "detail": message, "reference": reference},
    )


# ==================== EXCEPTION HANDLERS ====================
@app.exception_handler(RequestValidationError)
def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Temporary diagnostic: 422s give no visibility into which field failed in
    # the access log line alone - print the field-level errors so they show up
    # next to the request in this same console.
    # Round 9: log only WHERE/WHY a field failed - never its value (LEAK-B6-20:
    # rejected passwords and reset tokens were written to the logs via "input").
    errors = exc.errors()
    _safe_print(
        f"422 validation error on {request.method} {request.url.path}: "
        f"{[{'loc': e.get('loc'), 'type': e.get('type'), 'msg': e.get('msg')} for e in errors]}"
    )
    # BUG-V5-01: a custom validator's ValueError sits in "ctx" and is not JSON -
    # JSONResponse raised and every such 422 became a plain-text 500. Encode it the
    # way FastAPI's own default handler does.
    from fastapi.encoders import jsonable_encoder

    safe = []
    for e in errors:
        e = dict(e)
        if isinstance(e.get("ctx"), dict):
            e["ctx"] = {k: (v if isinstance(v, (str, int, float, bool, type(None))) else str(v)) for k, v in e["ctx"].items()}
        safe.append(e)
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(safe)})


@app.exception_handler(SQLAlchemyPoolTimeout)
def connection_pool_timeout_handler(request: Request, exc: SQLAlchemyPoolTimeout):
    """Every pooled connection was busy for DB_POOL_TIMEOUT seconds. Not a bug
    in this request - something else is holding connections - so answer 503 +
    Retry-After (the browser retries) instead of crashing with a 500, and print
    the pool so the console shows who was busy. Logged under Server Errors as
    an "HTTP 503" on this endpoint."""
    try:
        from database_config import operational_engine
        pool_state = operational_engine.pool.status()
    except Exception:  # noqa: BLE001
        pool_state = "unknown"
    _safe_print(f"DB pool exhausted on {request.method} {request.url.path}: {pool_state}")
    return JSONResponse(
        status_code=503,
        content={"success": False, "message": "The server is busy, please retry in a moment.",
                 "detail": "The server is busy, please retry in a moment."},
        headers={"Retry-After": "2"},
    )


@app.exception_handler(ConnectionPoolSaturatedError)
def connection_pool_saturated_handler(request: Request, exc: ConnectionPoolSaturatedError):
    """The NullPool connection limiter (database_config.py) tripped - the
    pooler-side connection budget is genuinely full right now, not a code
    bug. 503 + Retry-After tells the caller to back off and retry instead of
    reading as a generic server error."""
    _safe_print(f"DB connection limiter saturated on {request.method} {request.url.path}: {exc}")
    return JSONResponse(
        status_code=503,
        content={"success": False, "message": "Database is busy, please retry shortly."},
        headers={"Retry-After": "2"},
    )


@app.exception_handler(SQLAlchemyOperationalError)
def database_operational_error_handler(request: Request, exc: SQLAlchemyOperationalError):
    """Round 11 (ARCH-R11-04): a request query that ran past REQUEST_STATEMENT_TIMEOUT_MS is
    cancelled by Postgres - answer 503 with a plain hint instead of a 500. Every other
    OperationalError keeps the normal crash handling."""
    from database_config import is_statement_timeout

    if is_statement_timeout(exc):
        _safe_print(f"Statement timeout on {request.method} {request.url.path}")
        message = "This request took too long - try a shorter period or fewer filters, then retry."
        return JSONResponse(
            status_code=503,
            content={"success": False, "message": message, "detail": message},
            headers={"Retry-After": "5"},
        )
    return _crash_response(request, exc)


@app.exception_handler(Exception)
def global_exception_handler(request: Request, exc: Exception):
    """Global exception handler (see _crash_response)."""
    return _crash_response(request, exc)


# ==================== REGISTER ROUTERS ====================
# Authentication & User Management
app.include_router(auth_router.router)
# Profile photos by short link (utils/avatar_urls.py)
app.include_router(avatar_router.router)
# Declared lifecycles and what broke them (backend/state_machines/)
app.include_router(state_machines_router.router)
# Crashes, 5xx answers and slow requests (utils/server_errors.py)
app.include_router(server_errors_router.router)
try:
    # Observe only: logs writes a declared state machine does not allow,
    # blocks none (see state_machines/observe.py). Must never stop startup.
    import state_machines
    state_machines.install()
except Exception as exc:  # noqa: BLE001
    _safe_print(f"State machine observer not installed: {exc}")

# Task Management
app.include_router(tasks_router)

# Drafts
app.include_router(drafts_router.router)

# Archive & Activity Logs
app.include_router(archive_router.router)

# Approvals: the legacy /api/approvals router (routers/approvals.py) is NOT
# mounted (SEC-012). It let any logged-in user approve, reject or list any
# task, and nothing calls it - task approvals go through tasks_router.
# Re-mount it only after adding the same approver checks tasks_router uses.

# File Uploads
app.include_router(upload.router)

# User Activity Tracking
app.include_router(activity_router.router)

# Admin Management
app.include_router(admin_router.router)
app.include_router(clients_router.router)
app.include_router(buffer_router.router)

# AI Library (browser -> Google Drive direct uploads)
app.include_router(ai_library_router.router)

# Groups & Messages
app.include_router(groups_router.router)

# Direct Messages
app.include_router(direct_messages_router.router)

# IT Profile / Tool Vault
app.include_router(direct_signin_router.router)
app.include_router(notification_sounds_router.router)
app.include_router(extension_release_router.router)
app.include_router(it_tools_router.router)
app.include_router(suno_balance_router.router)   # Suno credits left (extension)
app.include_router(epidemicsound_balance_router.router)   # Epidemic Sound credits left (extension)
app.include_router(tool_subscription_router.router)   # tools' own plan / price / next charge (extension)
app.include_router(mailbox_admin_router.router)
app.include_router(generation_projects_router.router)
app.include_router(generation_records_router.router)
app.include_router(rmw_data_export_router.router)
app.include_router(generation_recovery_router.router)
app.include_router(generation_collections_router.router)

# ChatGPT Capture & Conversation Intelligence (Phase 2A: raw capture only)
app.include_router(chatgpt_router.router)

# Claude Capture & Conversation Intelligence (shares providers.chatgpt.models'
# conversation_* tables via provider="claude" - see providers/claude/__init__.py)
app.include_router(claude_router.router)

# Freepik/Magnific Generation Capture System
app.include_router(freepik_router.router)

# HeyGen Generation Capture System
app.include_router(heygen_router.router)

# Higgsfield Generation Capture System
app.include_router(higgsfield_router.router)

# Envato Generation Capture System
app.include_router(envato_router.router)

# Flow (labs.google/fx/tools/flow) Generation Capture System
app.include_router(flow_router.router)

# ElevenLabs Generation Capture System
app.include_router(elevenlabs_router.router)

# Splice Generation Capture System
app.include_router(splice_router.router)

# Cursor (desktop AI editor) Prompt + Usage Tracking - fed by the Cursor
# extension and uploaded usage CSVs, not the browser extension
app.include_router(cursor_router.router)

# Claude Code (terminal + VS Code) usage - Claude Code's own OpenTelemetry
# events, enabled per computer by the same Cursor Usage Tracker extension
app.include_router(claude_code_router.router)

# Figma AI credits - each agent prompt's credits as Figma itself reports
# them, captured by the browser extension in a dashboard-launched tab
app.include_router(figma_router.router)

# Epidemic Sound Generation Capture System
app.include_router(epidemicsound_router.router)

# Suno Generation Capture System
app.include_router(suno_router.router)

# Grammarly Docs (coda.grammarly.com) Session Capture System
app.include_router(grammarly_docs_router.router)

# Admin card edits (replace media / delete card) for the provider capture cards above
app.include_router(provider_card_admin_router.router)

# Reports / Business Intelligence (AI Intelligence Command Center)
app.include_router(reports_router.router)
app.include_router(task_report_router.router)
app.include_router(credit_rates_router.router)
app.include_router(report_distribution_router.router)
app.include_router(telegram_alerts_router.router)
app.include_router(usage_intelligence_router.router)
app.include_router(credit_report_router.router)
app.include_router(assistant_router.router)
app.include_router(sheet_activity_router.router)
app.include_router(sheets_router.router)


# SEC-047: the page itself carries a Content-Security-Policy <meta> (from the
# vite build); framing can only be refused by a header.
_SPA_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000",  # round 9 (SEC-B6-29)
}


def _spa_index() -> FileResponse:
    return FileResponse("dist/index.html", headers=_SPA_HEADERS)


# ==================== ROOT ENDPOINTS ====================
@app.get("/")
def root():
    """Root endpoint - API info"""
    if os.path.exists("dist/index.html"):
        return _spa_index()
    return {
        "name": "Task Management System API",
        "version": "2.0.0",
        "status": "operational",
        "features": [
            "Dual Database (Operational + Archive)",
            "User Authentication & Authorization",
            "Task Management with Workflow",
            "Draft System",
            "Complete Audit Trail",
            "Task Archiving & Restoration",
            "Activity Logging",
            "File Upload Support",
            "Approval Workflow"
        ],
        "databases": {
            "operational": _mask_db_url(OPERATIONAL_DB_URL),
            "archive": _mask_db_url(ARCHIVE_DB_URL),
        },
        "documentation": "/docs",
        "interactive_docs": "/redoc"
    }

# ==================== ROOT & STATIC FILES ====================

def _check_database_health(session_factory) -> str:
    try:
        with session_factory() as db:
            db.execute(text("SELECT 1"))
        return "healthy"
    except Exception as e:
        # Class name only: the raw text can carry the DB host / SQL (SEC-040).
        _safe_print(f"Health check DB error: {e}")
        return f"unhealthy: {e.__class__.__name__}"


# Health check (API route)
@app.get("/api/health")
async def health_check():
    """Health check endpoint"""
    # The DB pings run in the request threadpool: on the event loop, a ping
    # waiting on a full connection pool would freeze every request in this
    # worker. (Not asyncio.to_thread: its small default pool is shared with
    # the long-running background sweeps.)
    op_status = await run_in_threadpool(_check_database_health, OperationalSessionLocal)
    ar_status = await run_in_threadpool(_check_database_health, ArchiveSessionLocal)

    redis_status = "disabled"
    if cache_utils.redis_client is not None:
        try:
            await cache_utils.redis_client.ping()
            redis_status = "healthy"
        except Exception as e:
            redis_status = f"unhealthy: {e.__class__.__name__}"  # no raw error text on a public route
    elif _redis_configured():
        redis_status = "unhealthy: REDIS_URL configured but client is unavailable"

    dispatcher_status = notification_dispatcher.status()
    dispatcher_healthy = dispatcher_status.get("stopped", 0) == 0
    redis_healthy = redis_status in {"healthy", "disabled"}
    overall_status = (
        "healthy"
        if (
            op_status == "healthy"
            and ar_status == "healthy"
            and redis_healthy
            and dispatcher_healthy
        )
        else "degraded"
    )

    payload = {
        "status": overall_status,
        "timestamp": datetime.utcnow().isoformat(),
        "databases": {
            "operational": op_status,
            "archive": ar_status
        },
        "redis": redis_status,
        "notificationDispatcher": dispatcher_status,
    }
    # REL-003: Render restarts the service when its health check fails, so a
    # 503 here only when the operational database itself is unreachable.
    # Optional Redis, the archive DB or a stopped dispatcher is "degraded"
    # (200): restarting would not fix them and only adds a restart storm.
    if op_status != "healthy":
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/api/health/live")
async def liveness():
    """Liveness only: the process is up and serving. render.yaml points its
    health check here, so a busy database never triggers a restart loop;
    /api/health stays the detailed readiness / diagnostics view."""
    return {"status": "alive"}

@app.get("/api/debug/pool")
def debug_pool(request: Request):
    """Local-only database pool diagnostics for production incidents."""
    if not _is_local_request(request):
        raise HTTPException(status_code=404, detail="Not found")

    return {
        "timestamp": datetime.utcnow().isoformat(),
        "processId": os.getpid(),
        "operationalPool": operational_engine.pool.status(),
        "archivePool": archive_engine.pool.status(),
        "sharedArchivePool": archive_engine is operational_engine,
        "notificationDispatcher": notification_dispatcher.status(),
    }


@app.get("/api/system/status")
def system_status(_admin: User = Depends(require_admin)):
    """Get system status. Admin only (SEC-040): user/task counts and session
    numbers are internal; the dashboard never calls this."""
    now = time.time()
    cached_payload = _SYSTEM_STATUS_CACHE.get("payload")
    if cached_payload and now < float(_SYSTEM_STATUS_CACHE.get("expires_at") or 0):
        return cached_payload

    try:
        with OperationalSessionLocal() as op_db:
            user_count = op_db.query(User).count()
            task_count = op_db.query(Task).count()
            active_tasks = op_db.query(Task).filter(Task.is_deleted == False).count()
        
        payload = {
            "status": "operational",
            "timestamp": datetime.utcnow().isoformat(),
            "statistics": {
                "total_users": user_count,
                "total_tasks": task_count,
                "active_tasks": active_tasks,
                "local_worker_sessions": len(SESSION_STORE)
            }
        }
        _SYSTEM_STATUS_CACHE["payload"] = payload
        _SYSTEM_STATUS_CACHE["expires_at"] = now + max(5, _int_env("SYSTEM_STATUS_CACHE_SECONDS", 30))
        return payload
    except Exception as e:
        _safe_print(f"System status failed: {e}")
        return {"status": "error", "error": e.__class__.__name__}

# ==================== STATIC FILES - MUST BE AFTER API ROUTES ====================
if os.path.exists("dist"):
    _safe_print("Serving frontend from dist/")
    
    # Mount assets folder for JS/CSS/images
    if os.path.exists("dist/assets"):
        app.mount("/assets", StaticFiles(directory="dist/assets"), name="assets")
        _safe_print("Mounted /assets")
    
    # Catch-all for SPA routing (MUST BE LAST)
    @app.get("/{full_path:path}")
    def serve_react_app(full_path: str):
        """Serve React app for all non-API routes"""
        # Skip API routes
        if full_path.startswith("api/"):
            return JSONResponse({"error": "Not found"}, status_code=404)
        
        # Real files at the dist root (theme-init.js, push-sw.js, icons) are
        # served as themselves - they used to come back as index.html.
        dist_root = os.path.realpath("dist")
        candidate = os.path.realpath(os.path.join(dist_root, full_path))
        if full_path and candidate.startswith(dist_root + os.sep) and os.path.isfile(candidate):
            return FileResponse(candidate, headers={"X-Content-Type-Options": "nosniff"})

        # Serve index.html for all other routes (React Router support)
        return _spa_index()
else:
    _safe_print("dist folder not found - API only mode")
    
    @app.get("/")
    def root_no_frontend():
        return {
            "name": "Task Management System API",
            "version": "2.0.0",
            "status": "operational",
            "message": "Frontend not built. Run: cd my-dashboard && npm run build",
            "documentation": "/docs"
        }

# ==================== RUN APP ====================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True, log_level="info")

