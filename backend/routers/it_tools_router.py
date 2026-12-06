from utils.safe_compare import equal_secret  # round 9 (BUG-B3-03)
import asyncio
import base64
import hashlib
import hmac
import html
import imaplib
import io
import json
import logging
import math
import os
import re
import time
import zipfile
from datetime import datetime, date, timezone, timedelta
from typing import List, Optional
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from utils.db_locks import xact_lock
from utils.ticket_claims import claim_ticket, ticket_used  # BUG-010 (round 10)
from utils.session_user import get_optional_session_user  # SEC-048 (round 10)
from fastapi.responses import HTMLResponse, StreamingResponse
from utils.http_headers import content_disposition  # round 11 (SEC-R11-B1-01 / BUG-R11-B6-09)
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, func, case
from sqlalchemy.orm.attributes import set_committed_value  # round 11 (BUG-R11-B3-02)
from sqlalchemy.orm import defer, Session

from auth import get_request_session_token, resolve_session_user, verify_session_token
from database_config import OperationalSessionLocal, get_operational_db
from models_new import ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, ITPortalToolMailbox, ITPortalToolUsageEvent, ToolCreditRate, User
from utils.tool_renewal_service import (
    CREDIT_RESET_CYCLE,
    CREDIT_RESETS,
    DEFAULT_RENEWAL_TYPE,
    NO_COST_TYPES,
    NOT_PURCHASED,
    PLAN_PERIOD_MONTHS,
    RENEWAL_TYPES,
    calculate_renewal_status,
    credit_usage,
    get_current_rate,
    is_valid_credit_reset,
    is_valid_renewal_type,
    normalize_credit_reset,
    normalize_renewal_type,
    process_auto_renewal,
)
from services.otp_mail_service import (MailboxBusy, fetch_auth_link_from_gmail, fetch_otp_from_gmail,
                                       is_too_many_connections, latest_otp_uid_from_gmail, run_imap)
from services.totp_service import generate_totp_code, parse_totp_config
from services.workplace_access_service import (
    enforce_workplace_tools_access,
    get_current_user_with_workplace_tools_access,
    get_workplace_tools_access_status,
    require_admin_with_workplace_tools_access,
)
from utils.client_gate import validate_client_for_generation
from utils.credential_crypto import decrypt_secret, encrypt_secret
from utils.generation_backfill import sync_generation_record_from_usage_event
from utils.kling_trade_credits import is_ledger_confirmed
from utils.permissions import get_current_user, has_any_role
from utils.task_gate import validate_task_for_generation


router = APIRouter(prefix="/api/it-tools", tags=["IT Tools"])
LOGGER = logging.getLogger(__name__)

VALID_SCOPES = {"company", "user"}
VALID_LAUNCH_MODES = {"external_link", "manual_credential", "sso", "api_proxy", "automation", "extension_autofill"}
EXTENSION_AUTOFILL_TICKET_TTL_SEC = 20 * 60
# Safety net only, not the primary release path: a single-seat tool's lock is
# normally released by an explicit /session/release call (the extension's
# tab-close hook, or the dashboard's manual "Release" button). This expiry
# just reclaims a lock that was never released and whose tab never sent a
# heartbeat (see below) - e.g. a tool with no polling content script - after
# a generously long window so it never fires during a real session.
SINGLE_SEAT_STALE_LOCK_SEC = 4 * 60 * 60
# Once the holder's tab has heartbeated at least once (content-semrush.js
# polls /extension/session/status every 30s while open, and background-main.js
# repeats that from a 30s chrome.alarms tick that Chrome never throttles even
# when the tab is hidden), the lock lives only
# as long as those heartbeats keep coming. Reported bug: quitting the whole
# Chrome window instead of closing the Semrush tab kills the extension's
# service worker before its tab-close release request goes out, so the lock
# stayed held for the full 4h safety net and every other user saw "In use by"
# the person who had already left. 90s = three missed 30s heartbeats, enough
# slack for a slow request or brief network blip without dropping a live
# session. This is now the fallback: the extension's presence WebSocket (see
# single_seat_presence_ws) catches a quit browser within seconds, and this
# timeout only matters when that socket can't tell (e.g. network yanked).
SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC = 90
# When the holder's presence socket drops, the lock is left this long before
# it frees - just enough for the extension to reconnect if only its service
# worker restarted, rather than the whole browser going away.
SINGLE_SEAT_DISCONNECT_GRACE_SEC = 8
# The extension pings every 20s; a socket silent for longer than this is
# treated as dead even if TCP never reported the close.
SINGLE_SEAT_PRESENCE_RECEIVE_TIMEOUT_SEC = 45
# Uvicorn's close code for "server restarting" - the socket dropping then
# says nothing about the holder's browser, so it must not shorten the lock.
WEBSOCKET_CLOSE_SERVICE_RESTART = 1012
# Round 11 (ARCH-R11-05): one Kling credit rule for every report - utils/kling_metrics.py.
from utils.kling_metrics import MAX_EXPECTED_LOCK_CREDITS as MAX_EXPECTED_LOCK_AUTO_BURN  # noqa: E402
from utils.kling_metrics import MAX_SANE_KLING_CREDITS as MAX_REASONABLE_KLING_CREDIT_BURN  # noqa: E402
# Sources that carry what Kling itself billed for a generation, matched by task
# id: its credit ledger and the price it lists on the generation. They replace
# click-time estimates in _choose_usage_credits_burned. (The timing-matched
# ledger fallback is left out: its task match is a guess.)
KLING_BILLED_CREDIT_SOURCES = {"trade_history_reconciled", "asset_show_price_reconciled"}
KLING_BILLED_METADATA_KEY = "klingBilledCreditSource"   # on the usage event: its credits came from one of those
HOSTNAME_EQUIVALENT_GROUPS = (
    {"canva.com", "www.canva.com"},
    {"behance.net", "www.behance.net", "auth.services.adobe.com", "adobeid-na1.services.adobe.com", "ims-na1.adobelogin.com"},
    {"chatgpt.com", "chat.openai.com", "auth.openai.com", "openai.com"},
    {"claude.ai"},
    {"enhancor.ai", "app.enhancor.ai", "www.enhancor.ai"},
    {"elevenlabs.io", "www.elevenlabs.io", "app.elevenlabs.io"},
    {"envato.com", "elements.envato.com", "market.envato.com"},
    {"freepik.com"},
    {"genspark.ai", "www.genspark.ai", "login.genspark.ai"},
    {"grammarly.com"},
    {"higgsfield.ai", "app.higgsfield.ai", "beta.higgsfield.ai"},
    {"heygen.com", "www.heygen.com", "auth.heygen.com", "app.heygen.com"},
    {"kling.ai", "klingai.com", "app.klingai.com"},
    {"pinterest.com", "www.pinterest.com", "in.pinterest.com"},
    {"suno.com", "www.suno.com", "studio-api.prod.suno.com"},
    {"epidemicsound.com", "www.epidemicsound.com", "login.epidemicsound.com"},
    {"splice.com", "www.splice.com", "auth.splice.com"},
    {"semrush.com", "www.semrush.com"},
    {"figma.com", "www.figma.com"},
)
SUPPORTED_EXTENSION_AUTOFILL_HOSTS = frozenset().union(*HOSTNAME_EQUIVALENT_GROUPS)
SUPPORTED_EXTENSION_AUTOFILL_SLUGS = {"behance", "canva", "chatgpt", "claude", "enhancor", "elevenlabs", "eleven-labs", "eleven-lab", "envato", "freepik", "genspark", "grammarly", "higgsfield", "heygen", "kling", "kling-ai", "klingai", "flow", "pinterest", "pintrest", "suno", "epidemic-sound", "epidemicsound", "epidemic", "splice", "semrush", "figma"}
PASSWORD_OPTIONAL_EXTENSION_AUTOFILL_SLUGS = {"claude"}
TOOL_CREDENTIAL_LOGIN_METHODS = {
    "behance": {"email_password", "google"},
    "chatgpt": {"email_password", "google"},
    "claude": {"email_password", "google"},
    "enhancor": {"email_password", "google"},
    "elevenlabs": {"email_password", "google"},
    "flow": {"email_password", "google"},
    "freepik": {"email_password", "google"},
    "genspark": {"email_password", "google"},
    "heygen": {"email_password", "google"},
    "kling": {"email_password", "google"},
    "kling-ai": {"email_password", "google"},
    "klingai": {"email_password", "google"},
    "pinterest": {"email_password", "google"},
    "suno": {"email_password", "google"},
    "epidemic-sound": {"email_password", "google"},
    "splice": {"email_password", "google"},
    "semrush": {"email_password", "google"},
    "figma": {"email_password", "google"},
}


class ToolCreatePayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    slug: Optional[str] = Field(None, max_length=140)
    category: str = Field("General", max_length=80)
    description: Optional[str] = None
    website_url: str = Field(..., min_length=8)
    login_url: Optional[str] = None
    icon: str = Field("Globe", max_length=40)
    launch_mode: str = Field("manual_credential")
    auto_login_action_url: Optional[str] = None
    auto_login_method: str = Field("POST", max_length=10)
    auto_login_username_field: str = Field("email", max_length=80)
    auto_login_password_field: str = Field("password", max_length=80)
    status: str = Field("active", max_length=40)
    is_active: bool = True
    single_seat: bool = False


class ToolUpdatePayload(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=120)
    category: Optional[str] = Field(None, max_length=80)
    description: Optional[str] = None
    website_url: Optional[str] = Field(None, min_length=8)
    login_url: Optional[str] = None
    icon: Optional[str] = Field(None, max_length=40)
    launch_mode: Optional[str] = None
    auto_login_action_url: Optional[str] = None
    auto_login_method: Optional[str] = Field(None, max_length=10)
    auto_login_username_field: Optional[str] = Field(None, max_length=80)
    auto_login_password_field: Optional[str] = Field(None, max_length=80)
    status: Optional[str] = Field(None, max_length=40)
    is_active: Optional[bool] = None
    single_seat: Optional[bool] = None


class CredentialUpsertPayload(BaseModel):
    credential_id: Optional[int] = None
    scope: str = Field("company")
    user_id: Optional[int] = None
    linked_credential_id: Optional[int] = None
    assigned_user_ids: Optional[list[int]] = None
    login_method: Optional[str] = Field(None, max_length=40)
    login_identifier: Optional[str] = None
    password: Optional[str] = None
    backup_codes: Optional[str] = None
    totp_secret: Optional[str] = None
    api_key: Optional[str] = None
    notes: Optional[str] = None
    renewal_date: Optional[str] = None
    # Tool Renew configuration (Admin Queue -> Tool Renew -> Configure).
    # Optional/partial like the rest of this payload: omit a field to leave
    # it unchanged. See utils/tool_renewal_service.py.
    credit_enabled: Optional[bool] = None
    renewal_type: Optional[str] = None
    auto_renew: Optional[bool] = None
    credit_reset: Optional[str] = None
    purchase_date: Optional[str] = None
    tool_cost: Optional[float] = None
    is_active: bool = True
    create_new: bool = False


class ExtensionCredentialPayload(BaseModel):
    credential_id: Optional[int] = None
    tool_slug: Optional[str] = Field(None, max_length=140)
    hostname: Optional[str] = Field(None, max_length=255)
    page_url: Optional[str] = Field(None, max_length=2000)
    extension_ticket: Optional[str] = Field(None, max_length=4000)


class OtpRequestPayload(BaseModel):
    tool_slug: Optional[str] = Field(None, max_length=140)
    hostname: Optional[str] = Field(None, max_length=255)
    page_url: Optional[str] = Field(None, max_length=2000)
    extension_ticket: Optional[str] = Field(None, max_length=4000)
    # Round 11 (BUG-R11-B3-01): bounded (year 2100) - a huge value overflowed datetime.fromtimestamp -> 500.
    otp_not_before_epoch_ms: Optional[int] = Field(None, ge=0, le=4102444800000)
    otp_after_uid: Optional[str] = Field(None, max_length=80)


class ExtensionUsageEventPayload(BaseModel):
    event_id: Optional[int] = None
    credential_id: Optional[int] = None
    tool_slug: Optional[str] = Field(None, max_length=140)
    hostname: Optional[str] = Field(None, max_length=255)
    page_url: Optional[str] = Field(None, max_length=2000)
    event_date: Optional[str] = Field(None, max_length=10)
    extension_ticket: Optional[str] = Field(None, max_length=4000)
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    event_type: str = Field("generate_click", max_length=120)
    status: Optional[str] = Field("captured", max_length=80)
    model_label: Optional[str] = Field(None, max_length=255)
    duration_label: Optional[str] = Field(None, max_length=80)
    resolution_label: Optional[str] = Field(None, max_length=80)
    prompt_text: Optional[str] = Field(None, max_length=50_000)  # round 11 (SEC-R11-B3-05)
    expected_credits: Optional[float] = None
    credits_before: Optional[float] = None
    credits_after: Optional[float] = None
    credits_burned: Optional[float] = None
    external_event_id: Optional[str] = Field(None, max_length=160)
    generation_id: Optional[str] = Field(None, max_length=160)
    request_id: Optional[str] = Field(None, max_length=160)
    fingerprint: Optional[str] = Field(None, max_length=160)
    source: Optional[str] = Field(None, max_length=80)
    schema_version: Optional[int] = Field(None, ge=1)
    confidence: Optional[float] = Field(None, ge=0, le=1)
    # Task/Client Mapping (see utils/task_gate.py, utils/client_gate.py) -
    # revalidated server-side below, never trusted from the client at face
    # value, mirroring providers/freepik/capture.py's identical gate.
    task_id: Optional[int] = None
    client_id: Optional[int] = None
    metadata: Optional[dict] = None


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return slug or "tool"


def _canonical_tool_slug(value: str) -> str:
    slug = _slugify(value or "")
    if slug == "chat-gpt":
        return "chatgpt"
    if slug in {"enhencor", "enhencer", "enhancer"}:
        return "enhancor"
    if slug in {"eleven-labs", "eleven-lab"}:
        return "elevenlabs"
    if slug == "pintrest":
        return "pinterest"
    if slug in {"epidemicsound", "epidemic", "epidemic-sounds"}:
        return "epidemic-sound"
    if slug in {"kling-ai", "klingai"}:
        return "kling"
    return slug


def _canonical_tool_slug_for_tool(tool, fallback: str = "") -> str:
    if not tool:
        return _canonical_tool_slug(fallback or "")

    slug_candidate = _canonical_tool_slug(getattr(tool, "slug", "") or "")
    if slug_candidate and slug_candidate != "tool":
        return slug_candidate

    name_candidate = _canonical_tool_slug(getattr(tool, "name", "") or "")
    if name_candidate and name_candidate != "tool":
        return name_candidate

    return slug_candidate or _canonical_tool_slug(fallback or "")


def _tool_supports_password_optional_credential(canonical_tool_slug: str) -> bool:
    return canonical_tool_slug in PASSWORD_OPTIONAL_EXTENSION_AUTOFILL_SLUGS


def _single_seat_lock_is_stale(tool) -> bool:
    if not tool.active_session_started_at:
        return True
    now = datetime.utcnow()
    # launch_tool() resets heartbeat_at, so any value here belongs to the
    # current session.
    heartbeat_at = getattr(tool, "active_session_heartbeat_at", None)
    if heartbeat_at:
        return (now - heartbeat_at).total_seconds() > SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC
    age_seconds = (now - tool.active_session_started_at).total_seconds()
    return age_seconds > SINGLE_SEAT_STALE_LOCK_SEC


def _single_seat_lock_holder_id(tool) -> Optional[int]:
    """The user id currently holding tool's single-seat lock, or None if the
    tool isn't single-seat, nothing is holding it, or the lock is stale
    (abandoned - see SINGLE_SEAT_STALE_LOCK_SEC)."""
    if not tool.single_seat or not tool.active_session_user_id:
        return None
    if _single_seat_lock_is_stale(tool):
        return None
    return tool.active_session_user_id


def _tool_uses_extension_autofill(tool, *, allow_automation: bool = False) -> bool:
    if not tool:
        return False
    if tool.launch_mode == "extension_autofill":
        return True
    if allow_automation and tool.launch_mode == "automation":
        return True
    return _canonical_tool_slug_for_tool(tool) == "elevenlabs"


def _normalize_credential_login_method(canonical_tool_slug: str, value: Optional[str]) -> str:
    normalized = f"{value or ''}".strip().lower() or "email_password"
    allowed_values = TOOL_CREDENTIAL_LOGIN_METHODS.get(canonical_tool_slug, {"email_password"})
    if normalized not in allowed_values:
        raise HTTPException(status_code=400, detail=f"Unsupported login method '{normalized}' for this tool.")
    return normalized


def _credential_password_is_optional(canonical_tool_slug: str, login_method: str = "email_password") -> bool:
    return _tool_supports_password_optional_credential(canonical_tool_slug) or login_method == "google"


def _validate_tool_name(value: str) -> str:
    normalized = (value or "").strip()
    if len(normalized) < 2:
        raise HTTPException(status_code=400, detail="Tool name must be at least 2 characters long")
    return normalized


def _validate_tool_slug(value: Optional[str], *, fallback_name: str) -> str:
    slug = _slugify(value or fallback_name)
    if slug == "tool":
        raise HTTPException(status_code=400, detail="Tool slug is too generic. Enter a more specific tool name or slug.")
    return slug


def _validate_url(value: Optional[str], field_name: str) -> Optional[str]:
    normalized = (value or "").strip()
    if not normalized:
        return None
    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail=f"{field_name} must be a valid http(s) URL")
    return normalized


def _validate_launch_mode(value: str) -> str:
    normalized = (value or "").strip().lower()
    if normalized not in VALID_LAUNCH_MODES:
        raise HTTPException(status_code=400, detail="Invalid launch mode")
    return normalized


def _validate_auto_login_method(value: Optional[str]) -> str:
    # Round 9 (SEC-B3-04): GET put the decrypted vault password in the URL (history,
    # proxy and server logs, Referer). Auto-login forms are POST only.
    normalized = (value or "POST").strip().upper()
    if normalized != "POST":
        raise HTTPException(status_code=400, detail="Auto-login forms must use POST (GET would put the password in the URL)")
    return normalized


def _validate_field_name(value: Optional[str], fallback: str, field_name: str) -> str:
    normalized = (value or fallback).strip()
    if not normalized:
        return fallback
    if len(normalized) > 80:
        raise HTTPException(status_code=400, detail=f"{field_name} is too long")
    return normalized


def _auto_login_config_from_payload(payload: ToolCreatePayload | ToolUpdatePayload, existing: Optional[dict] = None) -> dict:
    current = dict(existing or {})
    auto_login = dict(current.get("autoLogin") or {})

    if getattr(payload, "auto_login_action_url", None) is not None:
        auto_login["actionUrl"] = _validate_url(payload.auto_login_action_url, "auto_login_action_url")
        if auto_login["actionUrl"] and not auto_login["actionUrl"].lower().startswith("https://"):
            raise HTTPException(status_code=400, detail="The auto-login address must be https (the password is sent to it)")
    elif not auto_login.get("actionUrl"):
        auto_login["actionUrl"] = None

    if getattr(payload, "auto_login_method", None) is not None:
        auto_login["method"] = _validate_auto_login_method(payload.auto_login_method)
    elif not auto_login.get("method"):
        auto_login["method"] = "POST"

    if getattr(payload, "auto_login_username_field", None) is not None:
        auto_login["usernameField"] = _validate_field_name(
            payload.auto_login_username_field, "email", "auto_login_username_field"
        )
    elif not auto_login.get("usernameField"):
        auto_login["usernameField"] = "email"

    if getattr(payload, "auto_login_password_field", None) is not None:
        auto_login["passwordField"] = _validate_field_name(
            payload.auto_login_password_field, "password", "auto_login_password_field"
        )
    elif not auto_login.get("passwordField"):
        auto_login["passwordField"] = "password"

    current["autoLogin"] = auto_login
    return current


def _validate_scope(payload: CredentialUpsertPayload) -> str:
    scope = (payload.scope or "").strip().lower()
    if scope not in VALID_SCOPES:
        raise HTTPException(status_code=400, detail="Credential scope must be company or user")
    if scope == "user" and not payload.user_id:
        raise HTTPException(status_code=400, detail="user_id is required for user credentials")
    if scope == "company" and payload.user_id:
        raise HTTPException(status_code=400, detail="Company credential must not include user_id")
    return scope


def _serialize_tool(
    tool: ITPortalTool,
    credential: Optional[ITPortalToolCredential] = None,
    is_admin: bool = False,
    active_session_holder: Optional[User] = None,
) -> dict:
    data = {
        "id": tool.id,
        "name": tool.name,
        "slug": tool.slug,
        "category": tool.category,
        "description": tool.description,
        "websiteUrl": tool.website_url,
        "loginUrl": tool.login_url,
        "icon": tool.icon,
        "launchMode": tool.launch_mode,
        "status": tool.status,
        "isActive": bool(tool.is_active),
        "hasCredential": bool(credential),
        "credentialScope": credential.scope if credential else None,
        "createdAt": tool.created_at.isoformat() if tool.created_at else None,
        "updatedAt": tool.updated_at.isoformat() if tool.updated_at else None,
        "singleSeat": bool(tool.single_seat),
        "activeSession": None,
    }
    holder_id = _single_seat_lock_holder_id(tool)
    if holder_id and active_session_holder and active_session_holder.id == holder_id:
        data["activeSession"] = {
            "userId": active_session_holder.id,
            "userName": active_session_holder.name or active_session_holder.email,
            "userEmail": active_session_holder.email,
            "startedAt": tool.active_session_started_at.isoformat() if tool.active_session_started_at else None,
        }
    if is_admin:
        data["metadata"] = tool.metadata_json or {}
        data["autoLogin"] = (tool.metadata_json or {}).get("autoLogin") or {}
    return data


def _serialize_credential_summary(credential: ITPortalToolCredential) -> dict:
    return {
        "id": credential.id,
        "toolId": credential.tool_id,
        "scope": credential.scope,
        "userId": credential.user_id,
        "linkedCredentialId": credential.linked_credential_id,
        "loginMethod": credential.login_method or "email_password",
        "hasLoginIdentifier": bool(credential.login_identifier_encrypted),
        "hasPassword": bool(credential.password_encrypted),
        "hasBackupCodes": bool(credential.backup_codes_encrypted),
        "hasTotpSecret": bool(credential.totp_secret_encrypted),
        "hasApiKey": bool(credential.api_key_encrypted),
        "loginIdentifierPreview": decrypt_secret(credential.login_identifier_encrypted) or None,
        "notes": credential.notes,
        "renewalDate": credential.renewal_date.isoformat() if credential.renewal_date else None,
        # Tool Renew configuration (Admin Queue -> Tool Renew -> Configure).
        # See utils/tool_renewal_service.py for how these are interpreted.
        "creditEnabled": bool(credential.credit_enabled),
        "renewalType": normalize_renewal_type(credential.renewal_type),
        "autoRenew": bool(credential.auto_renew),
        "creditReset": normalize_credit_reset(credential.credit_reset),
        "purchaseDate": credential.purchase_date.isoformat() if credential.purchase_date else None,
        "toolCost": float(credential.tool_cost) if credential.tool_cost is not None else None,
        "isActive": bool(credential.is_active),
        "createdAt": credential.created_at.isoformat() if credential.created_at else None,
        "updatedAt": credential.updated_at.isoformat() if credential.updated_at else None,
    }


def _renewal_config_snapshot(credential: ITPortalToolCredential) -> dict:
    """The Tool Renew fields an audit entry records old -> new (credits,
    cost, plan, credit reset, purchase date, auto-renew)."""
    return {
        "renewalDate": credential.renewal_date.isoformat() if credential.renewal_date else None,
        "creditEnabled": bool(credential.credit_enabled),
        "renewalType": normalize_renewal_type(credential.renewal_type),
        "autoRenew": bool(credential.auto_renew),
        "creditReset": normalize_credit_reset(credential.credit_reset),
        "purchaseDate": credential.purchase_date.isoformat() if credential.purchase_date else None,
        "toolCost": float(credential.tool_cost) if credential.tool_cost is not None else None,
    }


def _apply_plan_rules(credential: ITPortalToolCredential) -> None:
    """Keep the stored fields consistent with the plan, whatever the caller
    sent: only subscriptions auto-renew; a free or not-purchased account
    costs nothing (so reports never count a fee for it); a not-purchased
    account has no renewal pending and no credit balance."""
    plan = normalize_renewal_type(credential.renewal_type)
    if plan not in PLAN_PERIOD_MONTHS:
        credential.auto_renew = False
    if plan in NO_COST_TYPES:
        credential.tool_cost = 0
    if plan == NOT_PURCHASED:
        credential.renewal_date = None
        credential.credit_enabled = False


_NOT_BATCHED = object()


def _attach_tool_renew_fields(db: Session, credential: ITPortalToolCredential, serialized: dict, rate=None,
                              usage=_NOT_BATCHED) -> dict:
    """Adds the computed side of Tool Renew (remaining credits, current rate,
    renewal status) to an already-serialized credential summary. Kept
    separate from _serialize_credential_summary so callers that don't need
    it (e.g. the credential picker inside a tool's launch flow) don't pay for
    the extra query/credit-consumption lookup. Only looks up a rate when the
    account is credit-enabled and none was already batched in by the caller
    -- a disabled account has nothing to look up."""
    if usage is _NOT_BATCHED:
        if rate is None and credential.credit_enabled:
            rate = get_current_rate(db, credential.id)
        usage = credit_usage(db, credential, rate=rate)
    # else: rate and usage were batched by the caller (credit_usage_many)
    total_credits = float(rate.package_credits) if rate and rate.package_credits is not None else None
    status = calculate_renewal_status(credential, usage["remaining"] if usage else None,
                                      total_credits=usage["total"] if usage else None)
    serialized.update({
        "totalCredits": total_credits,
        "costPerCredit": float(rate.rate_per_credit) if rate and rate.rate_per_credit is not None else None,
        "remainingCredits": usage["remaining"] if usage else None,
        "usedCredits": usage["used"] if usage else None,
        "creditPeriodStart": usage["periodStart"].isoformat() if usage and usage["periodStart"] else None,
        "creditsResetOn": usage["resetsOn"].isoformat() if usage and usage["resetsOn"] else None,
        "renewalStatus": status["status"],
        "renewalRequiresAction": status["requiresRenewal"],
        "daysToRenewal": status["daysLeft"],
    })
    return serialized


def _build_admin_credential_summaries_by_tool(
    db: Session,
    tools: list[ITPortalTool],
    actor_id: Optional[int] = None,
) -> dict[str, list[dict]]:
    tool_ids = [tool.id for tool in tools if tool.id]
    if not tool_ids:
        return {}

    credentials = (
        db.query(ITPortalToolCredential)
        .filter(ITPortalToolCredential.tool_id.in_(tool_ids))
        .order_by(
            ITPortalToolCredential.tool_id.asc(),
            ITPortalToolCredential.scope.asc(),
            ITPortalToolCredential.updated_at.desc(),
            ITPortalToolCredential.created_at.desc(),
        )
        .all()
    )

    # Lazy MONTHLY/YEARLY + auto-renew roll-forward: self-heal any account
    # whose renewal date has quietly passed before it's ever displayed/reported
    # (the passed renewal date becomes the purchase date).
    # See utils/tool_renewal_service.process_auto_renewal.
    auto_renewed_any = False
    for credential in credentials:
        if credential.scope != "company":
            continue
        original_date = credential.renewal_date
        original_purchase = credential.purchase_date
        if process_auto_renewal(db, credential):
            auto_renewed_any = True
            _add_audit(
                db,
                actor_id=actor_id or credential.updated_by or credential.created_by,
                action="credential_auto_renewed",
                tool_id=credential.tool_id,
                credential_id=credential.id,
                details={
                    "from": original_date.isoformat() if original_date else None,
                    "to": credential.renewal_date.isoformat(),
                    "purchaseFrom": original_purchase.isoformat() if original_purchase else None,
                    "purchaseTo": credential.purchase_date.isoformat() if credential.purchase_date else None,
                },
            )
    if auto_renewed_any:
        db.commit()

    # Batch the current credit rate for every credit-enabled company account
    # in one query instead of one round trip per row.
    credit_enabled_ids = [c.id for c in credentials if c.scope == "company" and c.credit_enabled]
    rate_by_credential_id: dict[int, ToolCreditRate] = {}
    if credit_enabled_ids:
        today = datetime.utcnow().date()
        rate_rows = (
            db.query(ToolCreditRate)
            .filter(
                ToolCreditRate.credential_id.in_(credit_enabled_ids),
                ToolCreditRate.effective_from <= today,
            )
            .filter((ToolCreditRate.effective_to.is_(None)) | (ToolCreditRate.effective_to >= today))
            .order_by(ToolCreditRate.effective_from.desc(), ToolCreditRate.id.desc())
            .all()
        )
        for row in rate_rows:
            rate_by_credential_id.setdefault(row.credential_id, row)  # newest wins

    summaries_by_tool_id: dict[str, list[dict]] = {f"{tool.id}": [] for tool in tools}
    tool_by_id = {tool.id: tool for tool in tools}
    serialized_by_tool_and_credential_id: dict[tuple[int, int], dict] = {}
    company_credential_ids_by_tool_id: dict[int, set[int]] = {}

    # Kling's own reported balance per account, in one query (utils/kling_balance.py).
    from utils.tool_balance import safe_latest_balances, serialize_snapshot
    live_balance_by_credential_id = safe_latest_balances(
        db, [c.id for c in credentials if c.scope == "company"]
    )
    # The tool's own plan / price / next charge, where the extension read it
    # from the tool's billing page (utils/tool_subscription.py).
    from utils.tool_subscription import latest_subscriptions, serialize_subscription
    subscription_by_credential_id = latest_subscriptions(db, [c.id for c in credentials if c.scope == "company"])

    # Round 11 follow-up: credits used this period for every company account in ONE query (was
    # one sum per account - 8 round trips on GET /tools).
    from utils.tool_renewal_service import credit_usage_many
    usage_by_credential_id = credit_usage_many(
        db, [c for c in credentials if c.scope == "company"], rate_by_credential_id
    )

    for credential in credentials:
        serialized = _serialize_credential_summary(credential)
        if credential.scope == "company":
            _attach_tool_renew_fields(db, credential, serialized, rate=rate_by_credential_id.get(credential.id),
                                      usage=usage_by_credential_id.get(credential.id))
            serialized["liveCredits"] = serialize_snapshot(live_balance_by_credential_id.get(credential.id))
            serialized["liveSubscription"] = serialize_subscription(
                subscription_by_credential_id.get(credential.id),
                tool_by_id.get(credential.tool_id).name if tool_by_id.get(credential.tool_id) else None,
            )
        tool_key = f"{credential.tool_id}"
        summaries_by_tool_id.setdefault(tool_key, []).append(serialized)
        serialized_by_tool_and_credential_id[(credential.tool_id, credential.id)] = serialized
        if credential.scope == "company":
            company_credential_ids_by_tool_id.setdefault(credential.tool_id, set()).add(credential.id)

    shareable_tool_ids = [
        tool_id
        for tool_id, tool in tool_by_id.items()
        if _tool_supports_shared_company_credential_assignments(_canonical_tool_slug_for_tool(tool))
        and company_credential_ids_by_tool_id.get(tool_id)
    ]
    if not shareable_tool_ids:
        return summaries_by_tool_id

    latest_user_rows: dict[tuple[int, int], ITPortalToolCredential] = {}
    user_rows = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id.in_(shareable_tool_ids),
            ITPortalToolCredential.scope == "user",
            ITPortalToolCredential.user_id.isnot(None),
        )
        .order_by(
            ITPortalToolCredential.tool_id.asc(),
            ITPortalToolCredential.user_id.asc(),
            ITPortalToolCredential.updated_at.desc(),
            ITPortalToolCredential.created_at.desc(),
        )
        .all()
    )
    for row in user_rows:
        key = (row.tool_id, int(row.user_id or 0))
        if key not in latest_user_rows:
            latest_user_rows[key] = row

    assigned_user_ids = sorted({
        user_id
        for (tool_id, user_id), row in latest_user_rows.items()
        if row.is_active and row.linked_credential_id in company_credential_ids_by_tool_id.get(tool_id, set())
    })
    users_by_id = {}
    if assigned_user_ids:
        # Only the three fields shown: whole User rows carry the base64
        # avatar, which made this the slowest query on GET /tools.
        # Deleted users are not listed (their seats are closed on delete).
        users_by_id = {
            user.id: user
            for user in db.query(User.id, User.name, User.email)
            .filter(User.id.in_(assigned_user_ids), User.is_deleted == False)
            .all()
        }

    assignments_by_tool_and_credential_id: dict[tuple[int, int], list[dict]] = {}
    for (tool_id, user_id), row in latest_user_rows.items():
        linked_credential_id = row.linked_credential_id
        if not row.is_active or linked_credential_id not in company_credential_ids_by_tool_id.get(tool_id, set()):
            continue
        user = users_by_id.get(user_id)
        if not user:
            continue
        assignments_by_tool_and_credential_id.setdefault((tool_id, linked_credential_id), []).append(
            {
                "id": user.id,
                "name": user.name,
                "email": user.email,
            }
        )

    for (tool_id, credential_id), summary in serialized_by_tool_and_credential_id.items():
        assigned_users = assignments_by_tool_and_credential_id.get((tool_id, credential_id), [])
        summary["assignedUsers"] = sorted(
            assigned_users,
            key=lambda user: f"{user.get('name') or ''} {user.get('email') or ''}".strip().lower(),
        )
        summary["assignedUserIds"] = [user["id"] for user in summary["assignedUsers"]]

    return summaries_by_tool_id


def _normalize_backup_codes(value: Optional[str]) -> list[str]:
    if value is None:
        return []

    normalized_codes: list[str] = []
    seen_codes: set[str] = set()
    for raw_part in re.split(r"[\r\n,;]+", value):
        digits_only = re.sub(r"\D", "", (raw_part or "").strip())
        if not digits_only:
            continue
        if len(digits_only) != 8:
            raise HTTPException(
                status_code=400,
                detail="Each backup code must contain exactly 8 digits.",
            )
        if digits_only in seen_codes:
            continue
        seen_codes.add(digits_only)
        normalized_codes.append(digits_only)
    return normalized_codes


def _decode_backup_codes(credential: Optional[ITPortalToolCredential]) -> list[str]:
    encrypted_value = getattr(credential, "backup_codes_encrypted", None)
    if not encrypted_value:
        return []

    decrypted_value = decrypt_secret(encrypted_value) or ""
    if not decrypted_value:
        return []

    try:
        parsed_value = json.loads(decrypted_value)
    except json.JSONDecodeError:
        parsed_value = None

    if isinstance(parsed_value, list):
        normalized_codes: list[str] = []
        seen_codes: set[str] = set()
        for item in parsed_value:
            digits_only = re.sub(r"\D", "", f"{item or ''}")
            if len(digits_only) != 8 or digits_only in seen_codes:
                continue
            seen_codes.add(digits_only)
            normalized_codes.append(digits_only)
        return normalized_codes

    return _normalize_backup_codes(decrypted_value)


def _normalize_totp_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None

    normalized = f"{value or ''}".strip()
    if not normalized:
        return ""

    config = parse_totp_config(normalized)
    if normalized.lower().startswith("otpauth://"):
        return normalized
    return config.secret


def _parse_optional_date(value: Optional[str], field_label: str = "renewal date") -> Optional[date]:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {field_label}; use YYYY-MM-DD")


def _decrypt_secret_value(value: Optional[str]) -> Optional[str]:
    decrypted = decrypt_secret(value) if value else None
    return decrypted or None


def _normalize_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = f"{value or ''}".strip()
    return normalized or None


def _normalize_optional_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = f"{value}"
    return normalized if normalized else None


def _payload_has_credential_content(payload: CredentialUpsertPayload) -> bool:
    return any(
        value is not None
        for value in (
            payload.login_identifier,
            payload.password,
            payload.backup_codes,
            payload.totp_secret,
            payload.api_key,
        )
    )


def _build_resolved_credential_snapshot(
    payload: CredentialUpsertPayload,
    *,
    canonical_tool_slug: str,
    source_credential: Optional[ITPortalToolCredential] = None,
) -> dict:
    login_method = (
        _normalize_credential_login_method(canonical_tool_slug, payload.login_method)
        if payload.login_method is not None
        else _normalize_credential_login_method(
            canonical_tool_slug,
            getattr(source_credential, "login_method", None),
        )
    )
    login_identifier = (
        _normalize_optional_text(payload.login_identifier)
        if payload.login_identifier is not None
        else _decrypt_secret_value(getattr(source_credential, "login_identifier_encrypted", None))
    )
    password = (
        _normalize_optional_secret(payload.password)
        if payload.password is not None
        else _decrypt_secret_value(getattr(source_credential, "password_encrypted", None))
    )
    api_key = (
        _normalize_optional_text(payload.api_key)
        if payload.api_key is not None
        else _decrypt_secret_value(getattr(source_credential, "api_key_encrypted", None))
    )
    backup_codes = (
        _normalize_backup_codes(payload.backup_codes)
        if payload.backup_codes is not None
        else _decode_backup_codes(source_credential)
    )
    totp_secret = (
        _normalize_totp_secret(payload.totp_secret)
        if payload.totp_secret is not None
        else _decrypt_secret_value(getattr(source_credential, "totp_secret_encrypted", None))
    )
    notes = (
        payload.notes.strip() or None
        if payload.notes is not None
        else getattr(source_credential, "notes", None)
    )
    return {
        "login_method": login_method,
        "login_identifier": login_identifier,
        "password": password,
        "api_key": api_key,
        "backup_codes": backup_codes,
        "totp_secret": totp_secret,
        "notes": notes,
    }


def _credential_snapshot_matches(
    credential: ITPortalToolCredential,
    snapshot: dict,
) -> bool:
    return (
        (credential.login_method or "email_password") == (snapshot.get("login_method") or "email_password")
        and
        _normalize_login_identifier(_decrypt_secret_value(credential.login_identifier_encrypted))
        == _normalize_login_identifier(snapshot.get("login_identifier"))
        and _decrypt_secret_value(credential.password_encrypted) == snapshot.get("password")
        and _decrypt_secret_value(credential.api_key_encrypted) == snapshot.get("api_key")
        and _decode_backup_codes(credential) == (snapshot.get("backup_codes") or [])
        and _decrypt_secret_value(credential.totp_secret_encrypted) == snapshot.get("totp_secret")
    )


def _ensure_reusable_company_credential(
    db: Session,
    *,
    tool_id: int,
    canonical_tool_slug: str,
    payload: CredentialUpsertPayload,
    actor_id: int,
    target_user_id: int,
    source_credential: Optional[ITPortalToolCredential] = None,
) -> ITPortalToolCredential:
    snapshot = _build_resolved_credential_snapshot(
        payload,
        canonical_tool_slug=canonical_tool_slug,
        source_credential=source_credential,
    )
    company_credentials = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id == tool_id,
            ITPortalToolCredential.scope == "company",
            ITPortalToolCredential.user_id.is_(None),
        )
        .order_by(ITPortalToolCredential.updated_at.desc(), ITPortalToolCredential.created_at.desc())
        .all()
    )

    reusable_credential = next(
        (item for item in company_credentials if _credential_snapshot_matches(item, snapshot)),
        None,
    )
    created = reusable_credential is None
    if reusable_credential is None:
        reusable_credential = ITPortalToolCredential(
            tool_id=tool_id,
            scope="company",
            created_by=actor_id,
        )
        db.add(reusable_credential)

    reusable_credential.login_identifier_encrypted = (
        encrypt_secret(snapshot["login_identifier"])
        if snapshot["login_identifier"]
        else None
    )
    reusable_credential.login_method = snapshot["login_method"]
    reusable_credential.password_encrypted = (
        encrypt_secret(snapshot["password"])
        if snapshot["password"]
        else None
    )
    reusable_credential.api_key_encrypted = (
        encrypt_secret(snapshot["api_key"])
        if snapshot["api_key"]
        else None
    )
    reusable_credential.backup_codes_encrypted = (
        encrypt_secret(json.dumps(snapshot["backup_codes"]))
        if snapshot["backup_codes"]
        else None
    )
    reusable_credential.totp_secret_encrypted = (
        encrypt_secret(snapshot["totp_secret"])
        if snapshot["totp_secret"]
        else None
    )
    if payload.notes is not None or created:
        reusable_credential.notes = snapshot["notes"]
    reusable_credential.is_active = True
    reusable_credential.updated_by = actor_id
    reusable_credential.updated_at = datetime.utcnow()
    db.flush()

    _add_audit(
        db,
        actor_id=actor_id,
        action="credential_created" if created else "credential_updated",
        tool_id=tool_id,
        credential_id=reusable_credential.id,
        target_user_id=target_user_id,
        details={
            "scope": "company",
            "source": "specific_user_save",
        },
    )
    return reusable_credential


def _add_audit(
    db: Session,
    *,
    actor_id: int,
    action: str,
    tool_id: Optional[int] = None,
    credential_id: Optional[int] = None,
    target_user_id: Optional[int] = None,
    details: Optional[dict] = None,
) -> None:
    db.add(
        ITPortalToolAudit(
            actor_id=actor_id,
            action=action,
            tool_id=tool_id,
            credential_id=credential_id,
            target_user_id=target_user_id,
            details_json=details or {},
        )
    )


def _credential_has_secret_material(
    credential: Optional[ITPortalToolCredential],
    canonical_tool_slug: str = "",
) -> bool:
    login_method = _normalize_credential_login_method(
        canonical_tool_slug,
        getattr(credential, "login_method", None),
    ) if credential else "email_password"
    return bool(
        credential
        and (
            (
                credential.login_identifier_encrypted
                and (
                    credential.password_encrypted
                    or _credential_password_is_optional(canonical_tool_slug, login_method)
                )
            )
            or credential.api_key_encrypted
        )
    )


def _tool_supports_shared_company_credential_assignments(canonical_tool_slug: str) -> bool:
    return bool(canonical_tool_slug and canonical_tool_slug != "tool")


def _list_active_company_credential_records(db: Session, tool_id: int) -> list[ITPortalToolCredential]:
    return (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id == tool_id,
            ITPortalToolCredential.is_active == True,
            ITPortalToolCredential.scope == "company",
            ITPortalToolCredential.user_id.is_(None),
        )
        .order_by(ITPortalToolCredential.updated_at.desc(), ITPortalToolCredential.created_at.desc())
        .all()
    )


def _resolve_linked_company_credential(
    db: Session,
    credential: Optional[ITPortalToolCredential],
    *,
    canonical_tool_slug: str = "",
) -> Optional[ITPortalToolCredential]:
    linked_credential_id = getattr(credential, "linked_credential_id", None)
    if not credential or not linked_credential_id:
        return None

    linked_credential = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.id == linked_credential_id,
            ITPortalToolCredential.tool_id == credential.tool_id,
            ITPortalToolCredential.scope == "company",
            ITPortalToolCredential.is_active == True,
        )
        .first()
    )
    if _credential_has_secret_material(linked_credential, canonical_tool_slug):
        return linked_credential
    return None


def _latest_user_credential_records_for_tool(
    db: Session,
    tool_id: int,
    user_ids: Optional[list[int]] = None,
) -> dict[int, ITPortalToolCredential]:
    query = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id == tool_id,
            ITPortalToolCredential.scope == "user",
            ITPortalToolCredential.user_id.isnot(None),
        )
    )
    if user_ids:
        query = query.filter(ITPortalToolCredential.user_id.in_(user_ids))

    rows = (
        query.order_by(
            ITPortalToolCredential.user_id.asc(),
            ITPortalToolCredential.updated_at.desc(),
            ITPortalToolCredential.created_at.desc(),
        )
        .all()
    )

    latest_records: dict[int, ITPortalToolCredential] = {}
    for row in rows:
        if row.user_id and row.user_id not in latest_records:
            latest_records[row.user_id] = row
    return latest_records


def _latest_user_credential_record(db: Session, tool_id: int, user_id: int) -> Optional[ITPortalToolCredential]:
    return (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id == tool_id,
            ITPortalToolCredential.scope == "user",
            ITPortalToolCredential.user_id == user_id,
        )
        .order_by(ITPortalToolCredential.updated_at.desc(), ITPortalToolCredential.created_at.desc())
        .first()
    )


def _latest_company_credential_record(db: Session, tool_id: int) -> Optional[ITPortalToolCredential]:
    company_credentials = _list_active_company_credential_records(db, tool_id)
    return company_credentials[0] if company_credentials else None


def _resolve_user_tool_overrides_map(
    db: Session,
    tool_ids: list[int],
    user_id: int,
) -> dict[int, ITPortalToolCredential]:
    if not tool_ids:
        return {}

    overrides = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id.in_(tool_ids),
            ITPortalToolCredential.scope == "user",
            ITPortalToolCredential.user_id == user_id,
        )
        .order_by(
            ITPortalToolCredential.tool_id.asc(),
            ITPortalToolCredential.updated_at.desc(),
            ITPortalToolCredential.created_at.desc(),
        )
        .all()
    )

    latest_overrides: dict[int, ITPortalToolCredential] = {}
    for credential in overrides:
        latest_overrides.setdefault(credential.tool_id, credential)
    return latest_overrides


def _resolve_tool_credential(db: Session, tool_id: int, user_id: int) -> Optional[ITPortalToolCredential]:
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id).first()
    canonical_tool_slug = _canonical_tool_slug_for_tool(tool) if tool else ""
    user_specific_credential = _latest_user_credential_record(db, tool_id, user_id)

    if not user_specific_credential or not user_specific_credential.is_active:
        return None

    linked_credential = _resolve_linked_company_credential(
        db,
        user_specific_credential,
        canonical_tool_slug=canonical_tool_slug,
    )
    if linked_credential:
        return linked_credential
    if _credential_has_secret_material(user_specific_credential, canonical_tool_slug):
        return user_specific_credential
    return None


def _credential_for_tool_by_id(db: Session, tool_id: int, credential_id: Optional[int]) -> Optional[ITPortalToolCredential]:
    """Lookup by id with NO ownership check. Only for ids the server derived
    itself (e.g. matching a provider account id) - never for a client value."""
    if int(credential_id or 0) <= 0:
        return None
    return (
        db.query(ITPortalToolCredential)
        .filter(ITPortalToolCredential.id == int(credential_id), ITPortalToolCredential.tool_id == tool_id)
        .first()
    )


def _resolve_usage_event_credential(
    db: Session,
    *,
    tool_id: int,
    user_id: int,
    explicit_credential_id: Optional[int] = None,
) -> Optional[ITPortalToolCredential]:
    """The credential a usage event / balance / subscription report from this
    user belongs to. A client-supplied credential_id is honoured only when it
    is the caller's own credential (their record or the company account it is
    linked to); any other id falls back to the caller's own credential.

    Before (FIX1-02 / SEC-025): any id of the tool was accepted, so one
    employee could file events or balances against another person's / the
    company's credential and read its decrypted login back in /usage-report."""
    resolved = _resolve_tool_credential(db, tool_id, user_id)
    explicit_id = int(explicit_credential_id or 0)
    if explicit_id <= 0 or (resolved is not None and explicit_id == resolved.id):
        return resolved
    own = _latest_user_credential_record(db, tool_id, user_id)
    allowed = {resolved.linked_credential_id if resolved is not None else None}
    if own is not None:
        allowed |= {own.id, own.linked_credential_id}
    allowed.discard(None)
    if explicit_id in allowed or _user_launched_credential_recently(db, tool_id, user_id, explicit_id):
        return _credential_for_tool_by_id(db, tool_id, explicit_id) or resolved
    return resolved


def _user_launched_credential_recently(db: Session, tool_id: int, user_id: int, credential_id: int) -> bool:
    """True when the launch audit shows this user launched this exact
    credential from the dashboard within LAUNCH_LOOKBACK (24 h) - the same
    proof utils/tool_balance and the subscription router already rely on.
    The extension's credential_id comes from such a launch."""
    from utils.tool_balance import LAUNCH_LOOKBACK

    return db.query(ITPortalToolAudit.id).filter(
        ITPortalToolAudit.action == "tool_launched",
        ITPortalToolAudit.tool_id == tool_id,
        ITPortalToolAudit.actor_id == user_id,
        ITPortalToolAudit.credential_id == credential_id,
        ITPortalToolAudit.created_at >= datetime.utcnow() - LAUNCH_LOOKBACK,
    ).first() is not None


def _normalize_login_identifier(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def _resolve_chatgpt_totp_fallback(
    db: Session,
    *,
    tool: ITPortalTool,
    credential: ITPortalToolCredential,
    user_id: int,
) -> tuple[Optional[ITPortalTool], Optional[ITPortalToolCredential]]:
    if _canonical_tool_slug_for_tool(tool) != "chatgpt":
        return None, None

    current_login_identifier = _normalize_login_identifier(
        decrypt_secret(credential.login_identifier_encrypted)
    )
    if not current_login_identifier:
        return None, None

    flow_tool = (
        db.query(ITPortalTool)
        .filter(
            ITPortalTool.is_active == True,
            ITPortalTool.slug == "flow",
        )
        .first()
    )
    if not flow_tool:
        return None, None

    flow_credential = _resolve_tool_credential(db, flow_tool.id, user_id)
    if flow_credential and flow_credential.totp_secret_encrypted:
        flow_login_identifier = _normalize_login_identifier(
            decrypt_secret(flow_credential.login_identifier_encrypted)
        )
        if flow_login_identifier and flow_login_identifier == current_login_identifier:
            return flow_tool, flow_credential

    # Shared ChatGPT logins can be assigned to different users. If the current user
    # does not also resolve to the matching Flow credential, fall back to any active
    # shared Flow credential with the same Google login and an authenticator seed.
    for company_flow_credential in _list_active_company_credential_records(db, flow_tool.id):
        if not company_flow_credential.totp_secret_encrypted:
            continue
        flow_login_identifier = _normalize_login_identifier(
            decrypt_secret(company_flow_credential.login_identifier_encrypted)
        )
        if flow_login_identifier and flow_login_identifier == current_login_identifier:
            return flow_tool, company_flow_credential

    return None, None


def _resolve_tool_credentials_map(db: Session, tool_ids: list[int], user_id: int) -> dict[int, ITPortalToolCredential]:
    if not tool_ids:
        return {}
    # _resolve_tool_credential for many tools in three queries instead of
    # three per tool: on a remote database (~0.3s a round trip) the per-tool
    # loop made GET /tools take 12s+ for 20 tools and time the page out.
    slug_by_tool_id = {
        tool.id: _canonical_tool_slug_for_tool(tool)
        for tool in db.query(ITPortalTool).filter(ITPortalTool.id.in_(tool_ids)).all()
    }
    latest_user_credential: dict[int, ITPortalToolCredential] = {}
    for credential in (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id.in_(tool_ids),
            ITPortalToolCredential.scope == "user",
            ITPortalToolCredential.user_id == user_id,
        )
        .order_by(ITPortalToolCredential.updated_at.desc(), ITPortalToolCredential.created_at.desc())
        .all()
    ):
        latest_user_credential.setdefault(credential.tool_id, credential)

    active_user_credentials = {
        tool_id: credential for tool_id, credential in latest_user_credential.items() if credential.is_active
    }
    linked_ids = {c.linked_credential_id for c in active_user_credentials.values() if c.linked_credential_id}
    linked_by_id = {}
    if linked_ids:
        linked_by_id = {
            credential.id: credential
            for credential in db.query(ITPortalToolCredential).filter(
                ITPortalToolCredential.id.in_(linked_ids),
                ITPortalToolCredential.scope == "company",
                ITPortalToolCredential.is_active == True,
            )
        }

    credentials_by_tool: dict[int, ITPortalToolCredential] = {}
    for tool_id, user_credential in active_user_credentials.items():
        canonical_tool_slug = slug_by_tool_id.get(tool_id, "")
        linked = linked_by_id.get(user_credential.linked_credential_id) if user_credential.linked_credential_id else None
        if linked is not None and linked.tool_id == tool_id and _credential_has_secret_material(linked, canonical_tool_slug):
            credentials_by_tool[tool_id] = linked
        elif _credential_has_secret_material(user_credential, canonical_tool_slug):
            credentials_by_tool[tool_id] = user_credential
    return credentials_by_tool


def _apply_shared_credential_assignments(
    db: Session,
    *,
    tool_id: int,
    credential: ITPortalToolCredential,
    assigned_user_ids: list[int],
    actor_id: int,
) -> None:
    desired_user_ids = sorted({int(user_id) for user_id in assigned_user_ids if int(user_id) > 0})
    if desired_user_ids:
        users = db.query(User.id, User.is_deleted).filter(User.id.in_(desired_user_ids)).all()
        found_user_ids = {user.id for user in users}
        missing_user_ids = [user_id for user_id in desired_user_ids if user_id not in found_user_ids]
        if missing_user_ids:
            raise HTTPException(status_code=404, detail="One or more selected users could not be found")
        # A deleted user still on an open screen is dropped, not refused: it
        # would otherwise block every save of this login's assignments.
        deleted_user_ids = {user.id for user in users if user.is_deleted}
        desired_user_ids = [user_id for user_id in desired_user_ids if user_id not in deleted_user_ids]

    active_user_rows = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.tool_id == tool_id,
            ITPortalToolCredential.scope == "user",
            ITPortalToolCredential.user_id.isnot(None),
            ITPortalToolCredential.is_active == True,
        )
        .order_by(
            ITPortalToolCredential.user_id.asc(),
            ITPortalToolCredential.updated_at.desc(),
            ITPortalToolCredential.created_at.desc(),
        )
        .all()
    )
    active_rows_by_user: dict[int, list[ITPortalToolCredential]] = {}
    for row in active_user_rows:
        if row.user_id:
            active_rows_by_user.setdefault(row.user_id, []).append(row)

    currently_linked_user_ids = {
        row.user_id
        for row in active_user_rows
        if row.user_id and row.linked_credential_id == credential.id
    }
    desired_user_id_set = set(desired_user_ids)
    now = datetime.utcnow()

    for user_id in desired_user_ids:
        user_active_rows = active_rows_by_user.get(user_id, [])
        matching_row = next(
            (row for row in user_active_rows if row.linked_credential_id == credential.id),
            None,
        )

        if matching_row:
            for row in user_active_rows:
                if row.id == matching_row.id:
                    continue
                row.is_active = False
                row.updated_by = actor_id
                row.updated_at = now
            continue

        for row in user_active_rows:
            row.is_active = False
            row.updated_by = actor_id
            row.updated_at = now

        db.add(
            ITPortalToolCredential(
                tool_id=tool_id,
                scope="user",
                user_id=user_id,
                linked_credential_id=credential.id,
                is_active=True,
                created_by=actor_id,
                updated_by=actor_id,
                updated_at=now,
            )
        )

    for user_id in currently_linked_user_ids - desired_user_id_set:
        for row in active_rows_by_user.get(user_id, []):
            if row.linked_credential_id != credential.id:
                continue
            row.is_active = False
            row.updated_by = actor_id
            row.updated_at = now


def _normalize_hostname(value: Optional[str]) -> str:
    normalized = (value or "").strip().lower()
    if not normalized:
        return ""
    if "://" in normalized:
        normalized = urlparse(normalized).hostname or ""
    if normalized.startswith("www."):
        normalized = normalized[4:]
    return normalized


def _hostname_matches(candidate: str, configured: str) -> bool:
    candidate = _normalize_hostname(candidate)
    configured = _normalize_hostname(configured)
    if not candidate or not configured:
        return False
    candidate_hosts = _expand_equivalent_hostnames(candidate)
    configured_hosts = _expand_equivalent_hostnames(configured)
    return any(
        candidate_host == configured_host or candidate_host.endswith(f".{configured_host}")
        for candidate_host in candidate_hosts
        for configured_host in configured_hosts
    )


def _expand_equivalent_hostnames(hostname: str) -> set[str]:
    normalized = _normalize_hostname(hostname)
    if not normalized:
        return set()

    expanded = {normalized}
    for group in HOSTNAME_EQUIVALENT_GROUPS:
        if normalized in group:
            expanded.update(group)
    return expanded


def _normalize_mailbox_entry(raw_entry: Optional[dict], *, fallback_email: str = "") -> Optional[dict]:
    if not isinstance(raw_entry, dict):
        return None

    email_address = (raw_entry.get("email_address") or fallback_email or "").strip()
    if not email_address:
        return None

    return {
        "id": f"{raw_entry.get('id') or ''}".strip(),
        "email_address": email_address,
        "app_password_encrypted": raw_entry.get("app_password_encrypted"),
        "otp_sender_filter": (raw_entry.get("otp_sender_filter") or "").strip() or None,
        "otp_subject_pattern": (raw_entry.get("otp_subject_pattern") or "").strip() or None,
        "otp_regex": (raw_entry.get("otp_regex") or r"\b(\d{4,8})\b").strip() or r"\b(\d{4,8})\b",
        "auth_link_pattern": (raw_entry.get("auth_link_pattern") or "").strip() or None,
        "auth_link_host": (raw_entry.get("auth_link_host") or "").strip() or None,
    }


def _mailbox_entries_for_tool(mailbox: Optional[ITPortalToolMailbox]) -> list[dict]:
    if not mailbox:
        return []

    stored_entries = mailbox.mailboxes_json if isinstance(mailbox.mailboxes_json, list) else []
    normalized_entries: list[dict] = []
    for raw_entry in stored_entries:
        normalized_entry = _normalize_mailbox_entry(raw_entry)
        if normalized_entry:
            normalized_entries.append(normalized_entry)

    legacy_entry = _normalize_mailbox_entry(
        {
            "id": "legacy-primary",
            "email_address": mailbox.email_address,
            "app_password_encrypted": mailbox.app_password_encrypted,
            "otp_sender_filter": mailbox.otp_sender_filter,
            "otp_subject_pattern": mailbox.otp_subject_pattern,
            "otp_regex": mailbox.otp_regex,
            "auth_link_pattern": mailbox.auth_link_pattern,
            "auth_link_host": mailbox.auth_link_host,
        }
    )
    if legacy_entry and not any(
        (entry.get("email_address") or "").strip().lower() == legacy_entry["email_address"].lower()
        for entry in normalized_entries
    ):
        normalized_entries.insert(0, legacy_entry)

    return normalized_entries


def _effective_credential_for_mailbox_lookup(
    db: Session,
    credential: Optional[ITPortalToolCredential],
    *,
    canonical_tool_slug: str = "",
) -> Optional[ITPortalToolCredential]:
    return _resolve_linked_company_credential(
        db,
        credential,
        canonical_tool_slug=canonical_tool_slug,
    ) or credential


def _select_matching_mailbox_entry(
    tool: ITPortalTool,
    mailbox: Optional[ITPortalToolMailbox],
    *,
    credential_email: str = "",
) -> dict:
    entries = _mailbox_entries_for_tool(mailbox)
    if not entries:
        raise HTTPException(
            status_code=404,
            detail=f"No mailbox configured for tool '{tool.name}'. Ask an admin to add the mailbox in the dashboard.",
        )

    normalized_email = (credential_email or "").strip().lower()
    if normalized_email:
        exact_match = next(
            (entry for entry in entries if (entry.get("email_address") or "").strip().lower() == normalized_email),
            None,
        )
        if exact_match:
            return exact_match

    if len(entries) == 1:
        return entries[0]

    raise HTTPException(
        status_code=404,
        detail=(
            f"No verification mailbox matches credential email '{credential_email}' for tool '{tool.name}'. "
            "Add a mailbox entry with the same email address in the dashboard."
        ),
    )


def _validate_extension_autofill_target(
    launch_mode: str,
    website_url: Optional[str],
    login_url: Optional[str],
    tool_slug: Optional[str] = None,
) -> None:
    if launch_mode != "extension_autofill":
        return

    normalized_slug = _slugify(tool_slug or "")
    if normalized_slug in SUPPORTED_EXTENSION_AUTOFILL_SLUGS:
        return

    candidate_urls = [website_url, login_url]
    for url in candidate_urls:
        hostname = _normalize_hostname(url)
        if hostname and any(_hostname_matches(hostname, supported) for supported in SUPPORTED_EXTENSION_AUTOFILL_HOSTS):
            return

    raise HTTPException(
        status_code=400,
        detail="Extension auto-fill currently supports Behance, Canva, ChatGPT/OpenAI, Claude, Enhancor, Envato, ElevenLabs, Freepik, Genspark, Grammarly, Higgsfield, HeyGen, Kling AI, Flow, Pinterest, Semrush, and Figma. Use Manual credential or Auto-login form submit for other tools.",
    )


def _find_extension_tool(db: Session, payload: ExtensionCredentialPayload) -> Optional[ITPortalTool]:
    extension_ticket = f"{payload.extension_ticket or ''}".strip()
    requested_slug = _canonical_tool_slug(payload.tool_slug or "")
    if extension_ticket:
        try:
            ticket_payload = _decode_ticket(extension_ticket)
        except HTTPException:
            ticket_payload = {}

        if ticket_payload.get("kind") == "extension_autofill":
            tool_id = int(ticket_payload.get("toolId") or 0)
            if tool_id > 0:
                ticket_tool = (
                    db.query(ITPortalTool)
                    .filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True)
                    .first()
                )
                # The ticket only proves "extension auto-fill was authorized at
                # some point" - it says nothing about which page is asking
                # right now. Trusting it outright let a stale/leftover ticket
                # from one tool's tab (e.g. Suno) hand back that tool's
                # credential to a request another tool's content script
                # explicitly labelled with its own slug (e.g. elevenlabs).
                # The content script always sends tool_slug, so when it's
                # present it must agree with the ticket's tool; otherwise fall
                # through to the normal slug/hostname resolution below.
                if ticket_tool and (
                    not requested_slug
                    or requested_slug == "tool"
                    or _canonical_tool_slug_for_tool(ticket_tool) == requested_slug
                ):
                    return ticket_tool

    tool_slug = requested_slug
    hostname = _normalize_hostname(payload.hostname or payload.page_url)

    query = db.query(ITPortalTool).filter(ITPortalTool.is_active == True)
    active_tools = query.all()
    if tool_slug and tool_slug != "tool":
        for tool in active_tools:
            if _canonical_tool_slug_for_tool(tool) == tool_slug:
                return tool

    if not hostname:
        return None

    for tool in active_tools:
        urls = [tool.website_url, tool.login_url]
        auto_login = (tool.metadata_json or {}).get("autoLogin") or {}
        urls.append(auto_login.get("actionUrl"))
        if any(_hostname_matches(hostname, item) for item in urls):
            return tool
    return None


# Round 11 (SEC-R11-B3-03): keys from before SEC-020 are only accepted for a bounded window
# after a deploy (TICKET_LEGACY_ACCEPT_UNTIL = an epoch; default: 24 h after this process
# started - the life of a usage ticket; 0 = never), not forever.
_PROCESS_STARTED_AT = time.time()
# The longest life each ticket kind is ever issued with (+ slack for clock drift). A ticket whose
# exp lies further out was not issued by this server (SEC-R11-B3-03).
_TICKET_MAX_TTL_SEC = {
    "automation_launch": 60,
    "extension_autofill": EXTENSION_AUTOFILL_TICKET_TTL_SEC,
    "tool_usage_tracking": 24 * 60 * 60,
}
_TICKET_DEFAULT_MAX_TTL_SEC = 24 * 60 * 60
_TICKET_TTL_SLACK_SEC = 300


def _legacy_ticket_keys_accepted() -> bool:
    raw = (os.getenv("TICKET_LEGACY_ACCEPT_UNTIL") or "").strip()
    if raw:
        try:
            return time.time() < float(raw)
        except ValueError:
            return False
    return time.time() < _PROCESS_STARTED_AT + 24 * 60 * 60


def _ticket_key_sets() -> tuple:
    """(current keys, legacy keys). Current: TOOL_CREDENTIAL_LAUNCH_SECRET when set, otherwise
    a key DERIVED from SECRET_KEY for tickets only (HMAC with a fixed label) - the raw
    SECRET_KEY also signs sessions. Legacy (still verifiable only inside the window above):
    the SECRET_KEY-derived key once a dedicated secret exists, and the raw SECRET_KEY /
    encryption key tickets were signed with before SEC-020."""
    dedicated = (os.getenv("TOOL_CREDENTIAL_LAUNCH_SECRET") or "").strip()
    secret_key = (os.getenv("SECRET_KEY") or "").strip()
    enc_key = (os.getenv("TOOL_CREDENTIAL_ENCRYPTION_KEY") or "").strip()
    derived = (hmac.new(secret_key.encode("utf-8"), b"rmw-tool-launch-ticket-v2", hashlib.sha256).digest()
               if secret_key else None)
    current, legacy = [], []
    if dedicated:
        current.append(dedicated.encode("utf-8"))
        if derived:
            legacy.append(derived)
    elif derived:
        current.append(derived)
    old_raw = secret_key or enc_key
    if old_raw and old_raw.encode("utf-8") not in current:
        legacy.append(old_raw.encode("utf-8"))
    if not current:
        from auth import _is_production

        if _is_production():
            raise HTTPException(status_code=503, detail="Tool launch signing is not configured on this server")
        current.append(b"rmw-dev-tool-launch-secret-change-me")
    legacy = [key for key in dict.fromkeys(legacy) if key not in current]
    return current, legacy


def _ticket_secrets() -> list:
    """Signing key first, then the keys accepted when checking a ticket right now (SEC-020,
    round 10; legacy keys only inside their window since round 11)."""
    current, legacy = _ticket_key_sets()
    return current + (legacy if _legacy_ticket_keys_accepted() else [])


def _ticket_secret() -> bytes:
    return _ticket_secrets()[0]


def _sign_ticket(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")
    signature = hmac.new(_ticket_secret(), body.encode("utf-8"), hashlib.sha256).digest()
    sig = base64.urlsafe_b64encode(signature).decode("utf-8").rstrip("=")
    return f"{body}.{sig}"


def _decode_ticket(ticket: str) -> dict:
    try:
        body, sig = ticket.split(".", 1)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid launch ticket") from exc

    valid = False
    for key in _ticket_secrets():  # SEC-020 (round 10): current key, then the old one
        expected = hmac.new(key, body.encode("utf-8"), hashlib.sha256).digest()
        expected_sig = base64.urlsafe_b64encode(expected).decode("utf-8").rstrip("=")
        if equal_secret(sig, expected_sig):  # round 9 (BUG-B3-03): no 500 on non-ASCII
            valid = True
            break
    if not valid:
        raise HTTPException(status_code=400, detail="Invalid launch ticket")

    padded_body = body + ("=" * (-len(body) % 4))
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded_body.encode("utf-8")).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid launch ticket") from exc

    if int(payload.get("exp") or 0) < int(time.time()):
        raise HTTPException(status_code=410, detail="Launch ticket expired")
    max_ttl = _TICKET_MAX_TTL_SEC.get(str(payload.get("kind") or ""), _TICKET_DEFAULT_MAX_TTL_SEC)
    if int(payload.get("exp") or 0) > int(time.time()) + max_ttl + _TICKET_TTL_SLACK_SEC:
        raise HTTPException(status_code=400, detail="Invalid launch ticket")  # round 11: never issued this long
    return payload


def _automation_launch_url(request: Request, ticket: str) -> str:
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/it-tools/launch/{ticket}"


def require_extension_caller(request: Request) -> None:
    """Secret-returning extension endpoints (credential, TOTP, OTP, auth link)
    answer only the RMW extension, never a web page (SEC-014).

    Browsers always attach Origin to these POSTs: the extension's service
    worker sends "chrome-extension://<id>", while the dashboard page, its
    devtools console or any XSS sends the dashboard origin - so a page can no
    longer swap the launch response's extensionTicket for the password and
    backup codes. A request without Origin is not from a web page (tests,
    tooling) and still has to pass the session + launch-ticket checks.
    EXTENSION_ALLOWED_IDS (comma-separated extension ids) pins the id(s).
    """
    origin = (request.headers.get("origin") or "").strip().lower().rstrip("/")
    if not origin:
        return
    if origin.startswith("chrome-extension://"):
        allowed = {x.strip().lower() for x in (os.getenv("EXTENSION_ALLOWED_IDS") or "").split(",") if x.strip()}
        if not allowed or origin[len("chrome-extension://"):] in allowed:
            return
    raise HTTPException(status_code=403, detail="Tool credentials are only handed to the RMW extension")


def _extension_ticket_error() -> HTTPException:
    return HTTPException(status_code=403, detail="Launch this tool from the dashboard before auto-fill can run")


def _usage_tracking_ticket_error() -> HTTPException:
    return HTTPException(status_code=403, detail="Launch this tool from the dashboard before usage tracking can run")


OTP_POLL_INTERVAL_SEC = 5
OTP_CODE_POLL_INTERVAL_SEC = 2
OTP_MAX_WAIT_SEC = 60
# Was 12s (introduced alongside skew_ms's Higgsfield special-case below,
# commit 595b0fd, no comment explaining either). Real Gmail SMTP delivery +
# IMAP search-index latency regularly exceeds 12s, so the backend was
# routinely giving up on a genuinely on-time OTP email before it ever
# became searchable - reported live 2026-09-15 ("OTP came on time but not
# fetching"). Matches OTP_MAX_WAIT_SEC now; no evidence Higgsfield ever
# needed a shorter budget than every other OTP-gated tool.
OTP_HIGGSFIELD_MAX_WAIT_SEC = 60
OTP_EMAIL_MAX_AGE_SEC = 120
OTP_EMAIL_SCAN_LIMIT = 75
OTP_TICKET_TTL_SEC = 600
AUTH_LINK_MAX_WAIT_SEC = 60
AUTH_LINK_EMAIL_MAX_AGE_SEC = 300
USAGE_TRACKING_TICKET_TTL_SEC = 24 * 60 * 60
# One-time OTP / auth-link use per launch ticket: utils/ticket_claims (BUG-010, round 10).


# What a tool's OTP email looks like, for mailbox entries an admin left on the
# defaults (no sender filter, the "any 4-8 digits" regex). A mailbox shared
# with other tools otherwise hands back whichever email arrived last and the
# first number in it - another tool's code, or the year in a footer.
# match_recipient: the email must be addressed to the login being signed in,
# since one inbox can receive codes for several accounts.
# ChatGPT: "Your temporary ChatGPT login code" from noreply@tm.openai.com, a
# 6-digit code in the body. OpenAI also mails "New sign-in to your OpenAI
# account" after every login - a date (the year) but no code - which on a
# shared login is often the newest email; the subject filter keeps it out.
DEFAULT_OTP_REGEX = r"\b(\d{4,8})\b"
OTP_TOOL_DEFAULTS = {
    "chatgpt": {"otp_sender_filter": "openai.com", "otp_subject_pattern": "code", "otp_regex": r"\b(\d{6})\b",
                "match_recipient": True},
}


def _apply_otp_tool_defaults(mailbox_entry: dict, canonical_tool_slug: str, credential_email: str) -> dict:
    defaults = OTP_TOOL_DEFAULTS.get(canonical_tool_slug)
    if not defaults:
        return mailbox_entry
    entry = dict(mailbox_entry)
    if not entry.get("otp_sender_filter"):
        entry["otp_sender_filter"] = defaults["otp_sender_filter"]
    if not entry.get("otp_subject_pattern") and defaults.get("otp_subject_pattern"):
        entry["otp_subject_pattern"] = defaults["otp_subject_pattern"]
    if (entry.get("otp_regex") or DEFAULT_OTP_REGEX) == DEFAULT_OTP_REGEX:
        entry["otp_regex"] = defaults["otp_regex"]
    if defaults.get("match_recipient") and (credential_email or "").strip():
        entry["otp_recipient"] = credential_email.strip()
    return entry


def _ensure_seat_and_assignment(db: Session, tool: ITPortalTool, user: User) -> None:
    """Round 9 (SEC-B3-01): the same gate /extension/credential applies (SEC-003 /
    SEC-009), for every sign-in factor. The OTP, magic-link and TOTP routes only
    checked the launch ticket, so for up to its 20 minutes a user whose single
    seat was force-released, or who was unassigned, still got a fresh login code."""
    seat_holder_id = _single_seat_lock_holder_id(tool)
    if seat_holder_id and seat_holder_id != user.id:
        raise HTTPException(status_code=409, detail=f"{tool.name} is currently in use by someone else. Launch it again from the dashboard when it's free.")
    if not _resolve_tool_credential(db, tool.id, user.id):
        raise HTTPException(status_code=403, detail="You are not assigned to this tool.")


def _resolve_extension_otp_mailbox(
    db: Session,
    payload: OtpRequestPayload,
    current_user: User,
) -> tuple[ITPortalTool, dict]:
    tool = _find_extension_tool(db, payload)
    if not tool:
        raise HTTPException(status_code=404, detail="No matching tool found for this page")
    if not _tool_uses_extension_autofill(tool):
        raise HTTPException(status_code=400, detail="Tool is not configured for extension auto-fill")

    extension_ticket = (payload.extension_ticket or "").strip()
    if not extension_ticket:
        raise _extension_ticket_error()

    ticket_payload = _decode_ticket(extension_ticket)
    if ticket_payload.get("kind") != "extension_autofill":
        raise _extension_ticket_error()
    if int(ticket_payload.get("userId") or 0) != current_user.id:
        raise _extension_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _extension_ticket_error()
    _ensure_seat_and_assignment(db, tool, current_user)  # round 9 (SEC-B3-01)

    credential = _resolve_tool_credential(db, tool.id, current_user.id)
    effective_credential = _effective_credential_for_mailbox_lookup(
        db,
        credential,
        canonical_tool_slug=_canonical_tool_slug_for_tool(tool),
    )
    credential_email = decrypt_secret(effective_credential.login_identifier_encrypted) if effective_credential else ""
    mailbox = db.query(ITPortalToolMailbox).filter(ITPortalToolMailbox.tool_id == tool.id).first()
    mailbox_entry = _select_matching_mailbox_entry(tool, mailbox, credential_email=credential_email)
    mailbox_entry = _apply_otp_tool_defaults(mailbox_entry, _canonical_tool_slug_for_tool(tool), credential_email)
    return tool, mailbox_entry


def _render_auto_login_page(tool: ITPortalTool, credential: ITPortalToolCredential) -> str:
    metadata = tool.metadata_json or {}
    auto_login = metadata.get("autoLogin") or {}
    action_url = auto_login.get("actionUrl") or tool.login_url or tool.website_url
    if not action_url:
        raise HTTPException(status_code=400, detail="Tool does not have an auto-login URL")

    method = "POST"  # round 9 (SEC-B3-04): even a GET stored before this change submits by POST
    if not action_url.lower().startswith("https://"):
        raise HTTPException(status_code=400, detail="This tool's auto-login address is not https - ask an admin to update it")
    username_field = _validate_field_name(auto_login.get("usernameField"), "email", "auto_login_username_field")
    password_field = _validate_field_name(auto_login.get("passwordField"), "password", "auto_login_password_field")
    login_identifier = decrypt_secret(credential.login_identifier_encrypted) or ""
    password = decrypt_secret(credential.password_encrypted) or ""

    if not login_identifier or not password:
        raise HTTPException(status_code=400, detail="Assigned credential is missing username or password")

    escaped_action = html.escape(action_url, quote=True)
    escaped_method = html.escape(method.lower(), quote=True)
    escaped_tool = html.escape(tool.name or "Tool", quote=False)
    escaped_username_field = html.escape(username_field, quote=True)
    escaped_password_field = html.escape(password_field, quote=True)
    escaped_login_identifier = html.escape(login_identifier, quote=True)
    escaped_password = html.escape(password, quote=True)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex,nofollow">
  <title>Opening {escaped_tool}</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      font-family: Arial, sans-serif;
      color: #18212f;
      background: #f5f7fb;
    }}
    main {{
      width: min(420px, calc(100vw - 32px));
      padding: 24px;
      border: 1px solid #d8dee9;
      border-radius: 8px;
      background: #fff;
      box-shadow: 0 12px 32px rgba(15, 23, 42, 0.08);
    }}
    h1 {{ margin: 0 0 8px; font-size: 22px; }}
    p {{ margin: 0 0 18px; line-height: 1.5; color: #526070; }}
    button {{
      width: 100%;
      border: 0;
      border-radius: 8px;
      padding: 12px 14px;
      color: #fff;
      background: #1f6feb;
      font-weight: 700;
      cursor: pointer;
    }}
  </style>
</head>
<body>
  <main>
    <h1>Opening {escaped_tool}</h1>
    <p>Your assigned company credential is being submitted securely.</p>
    <form id="auto-login-form" action="{escaped_action}" method="{escaped_method}">
      <input type="hidden" name="{escaped_username_field}" value="{escaped_login_identifier}">
      <input type="hidden" name="{escaped_password_field}" value="{escaped_password}">
      <button type="submit">Continue</button>
    </form>
  </main>
  <script>
    window.addEventListener('load', function () {{
      window.setTimeout(function () {{
        document.getElementById('auto-login-form').submit();
      }}, 250);
    }});
  </script>
</body>
</html>"""


def _parse_report_date(value: Optional[str], field_name: str) -> Optional[date]:
    normalized = f"{value or ''}".strip()
    if not normalized:
        return None
    try:
        return date.fromisoformat(normalized)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field_name} must be in YYYY-MM-DD format") from exc


def _serialize_utc_datetime(value: Optional[datetime]) -> Optional[str]:
    if not value:
        return None
    normalized = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return normalized.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


INDIA_TIMEZONE = timezone(timedelta(hours=5, minutes=30))


def _serialize_india_datetime(value: Optional[datetime]) -> Optional[str]:
    if not value:
        return None
    normalized = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return normalized.astimezone(INDIA_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_status_label(value: Optional[str], fallback: str = "captured") -> str:
    normalized = f"{value or fallback}".strip().lower()
    return normalized or fallback


USAGE_STATUS_RANK = {
    "captured": 0,
    "submitted": 1,
    "queued": 2,
    "processing": 3,
    "failed": 4,
    "settled": 5,
}


def _canonical_usage_status(value: Optional[str], fallback: str = "captured") -> str:
    normalized = _normalize_status_label(value, fallback)
    if normalized in {"completed", "complete", "success", "succeeded", "finished", "done"}:
        return "settled"
    if normalized in {"error", "cancelled", "canceled", "rejected"}:
        return "failed"
    if normalized in {"pending", "waiting"}:
        return "queued"
    if normalized in {"running", "rendering", "progress"}:
        return "processing"
    return normalized


def _usage_status_rank(value: Optional[str]) -> int:
    return USAGE_STATUS_RANK.get(_canonical_usage_status(value), 0)


def _choose_usage_status(existing: Optional[str], incoming: Optional[str]) -> str:
    existing_status = _canonical_usage_status(existing)
    incoming_status = _canonical_usage_status(incoming, existing_status)
    return incoming_status if _usage_status_rank(incoming_status) >= _usage_status_rank(existing_status) else existing_status


def _normalize_usage_float(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    try:
        normalized = float(value)
    except (TypeError, ValueError):
        return None
    if normalized != normalized:
        return None
    return normalized


def _normalize_usage_integer(value: Optional[float]) -> Optional[int]:
    normalized = _normalize_usage_float(value)
    if normalized is None:
        return None
    if not normalized.is_integer():
        return None
    return int(normalized)


def _normalize_usage_text(value: Optional[str], max_length: int = 160) -> Optional[str]:
    normalized = f"{value or ''}".strip()
    if not normalized:
        return None
    return normalized[:max_length]


def _usage_source_rank(value: Optional[str]) -> int:
    normalized = f"{value or ''}".strip().lower()
    # A history scan only proves some browser listed the job. Ranked below
    # every click-time source so merging it into a click's event never
    # relabels that event as history-only - which made the record sync drop
    # its owner and the Credit Report credit it to "Unknown user".
    if normalized == KLING_HISTORY_DISCOVERY_SOURCE:
        return 0
    if normalized == "asset_show_price_reconciled":
        return 1
    if normalized == "trade_history_reconciled":
        return 2
    if normalized == "trade_history_time_reconciled":
        return 1
    if normalized == "wallet_reconciled":
        return 5
    if normalized in {"fetch_response", "xhr_response"}:
        return 4
    if normalized in {"websocket_message", "eventsource_message", "network_response"}:
        return 3
    if normalized == "expected_credit_lock":
        return 2
    if normalized == "dom_balance_fallback":
        return 1
    return 2 if normalized else 0


def _choose_usage_source(existing: Optional[str], incoming: Optional[str]) -> Optional[str]:
    if not incoming:
        return existing
    if not existing:
        return incoming
    return incoming if _usage_source_rank(incoming) >= _usage_source_rank(existing) else existing


def _choose_usage_confidence(existing: Optional[float], incoming: Optional[float]) -> Optional[float]:
    if incoming is None:
        return existing
    if existing is None:
        return incoming
    return max(existing, incoming)


KLING_TOOL_SLUGS = {"kling", "kling-ai", "klingai"}
KLING_HISTORY_DISCOVERY_SOURCE = "asset_history_discovered"
# A history row can name a job days after it ran; its click sits near the
# job's own time, so only events around that time are searched.
KLING_LINKED_ID_WINDOW_BEFORE = timedelta(days=2)
KLING_LINKED_ID_WINDOW_AFTER = timedelta(days=1)
_KLING_ID_METADATA_KEYS = ("klingTaskId", "taskId", "workId", "creativeId")


def _kling_job_ids(generation_id: Optional[str], metadata: Optional[dict]) -> set:
    """Every Kling id one report names for its job: task, work, creative."""
    metadata = metadata if isinstance(metadata, dict) else {}
    values = [generation_id, *(metadata.get(key) for key in _KLING_ID_METADATA_KEYS)]
    history = metadata.get("assetHistory") if isinstance(metadata.get("assetHistory"), dict) else {}
    values += [history.get("taskId"), history.get("workId")]
    discovered = metadata.get("discoveredTaskIds")
    if isinstance(discovered, list):
        values += discovered[:8]
    return {text for text in (f"{value or ''}".strip() for value in values) if len(text) >= 6}


def _find_usage_event_by_kling_ids(db: Session, *, tool_id: int, credential_id: int, ids: set,
                                   around: Optional[datetime]) -> Optional[ITPortalToolUsageEvent]:
    """The event on this Kling account already recorded for a job that
    shares any of `ids` (by its generation_id or a metadata id)."""
    if not ids:
        return None
    reference = around or datetime.utcnow()
    id_list = sorted(ids)
    metadata_matches = [
        ITPortalToolUsageEvent.metadata_json[key].as_string().in_(id_list) for key in _KLING_ID_METADATA_KEYS
    ]
    candidates = (
        db.query(ITPortalToolUsageEvent)
        .filter(
            ITPortalToolUsageEvent.tool_id == tool_id,
            ITPortalToolUsageEvent.credential_id == credential_id,
            ITPortalToolUsageEvent.created_at >= reference - KLING_LINKED_ID_WINDOW_BEFORE,
            ITPortalToolUsageEvent.created_at <= reference + KLING_LINKED_ID_WINDOW_AFTER,
            or_(ITPortalToolUsageEvent.generation_id.in_(id_list), *metadata_matches),
        )
        .order_by(ITPortalToolUsageEvent.created_at.asc())
        .limit(5)
        .all()
    )
    # Prefer the click that started the job over another history copy.
    starters = [c for c in candidates if (c.source or "") != KLING_HISTORY_DISCOVERY_SOURCE]
    return (starters or candidates or [None])[0]


def _is_admin_reporter(user: Optional[User]) -> bool:
    if user is None:
        return False
    if bool(getattr(user, "is_admin", False)):
        return True
    return (getattr(user, "position", None) or "").strip().lower() == "admin"


def _choose_usage_credits_burned(
    existing: Optional[float],
    incoming: Optional[float],
    existing_source: Optional[str],
    incoming_source: Optional[str],
    existing_confidence: Optional[float],
    incoming_confidence: Optional[float],
) -> Optional[float]:
    if incoming is None:
        return existing
    if existing is None:
        return incoming
    if existing > 0 and incoming <= 0:
        return existing
    if existing <= 0 and incoming > 0:
        return incoming
    # Kling's own record of the charge (its credit ledger matched by task id, or
    # the price it lists on the generation) beats any click-time estimate -
    # balance drops and button readings, which can read 1-5 for a 25-50 credit
    # job. (_usage_source_rank stays as is: it also decides the event's source
    # label, where a history row must not outrank the click.)
    incoming_billed = f"{incoming_source or ''}".strip().lower() in KLING_BILLED_CREDIT_SOURCES
    existing_billed = f"{existing_source or ''}".strip().lower() in KLING_BILLED_CREDIT_SOURCES
    if incoming_billed and not existing_billed:
        return incoming
    if existing_billed and not incoming_billed:
        return existing
    if _usage_source_rank(incoming_source) > _usage_source_rank(existing_source):
        return incoming
    if (incoming_confidence or 0) > (existing_confidence or 0):
        return incoming
    return existing


def _safe_credits_burned_value(
    credits_burned: Optional[float],
    expected_credits: Optional[float] = None,
    metadata: Optional[dict] = None,
    source: Optional[str] = None,
) -> Optional[float]:
    burned = _normalize_usage_float(credits_burned)
    expected = _normalize_usage_float(expected_credits)
    metadata = metadata if isinstance(metadata, dict) else {}
    normalized_source = f"{source or metadata.get('source') or ''}".strip().lower()
    generation_mode = f"{metadata.get('generationMode') or ''}".strip().lower()
    is_dom_fallback = normalized_source == "dom_balance_fallback"
    is_kling_network_or_fallback = normalized_source in {
        "dom_balance_fallback",
        "expected_credit_lock",
        "trade_history_reconciled",
        "trade_history_time_reconciled",
        "asset_show_price_reconciled",
        "wallet_reconciled",
        "fetch_response",
        "xhr_response",
        "websocket_message",
        "eventsource_message",
        "network_response",
    }
    if is_dom_fallback and generation_mode not in {"image", "video", "motion-control", "avatar"}:
        return None
    if is_dom_fallback and not metadata.get("strongGenerateCost", expected is not None and expected >= 1):
        return None
    if burned is None:
        if (
            normalized_source == "generate_intent"
            and metadata.get("creditIntentCaptured") is True
            and expected is not None
            and float(expected).is_integer()
            and 0 < expected <= MAX_EXPECTED_LOCK_AUTO_BURN
        ):
            return expected
        return None
    if (
        normalized_source == "expected_credit_lock"
        and burned > MAX_EXPECTED_LOCK_AUTO_BURN
        and metadata.get("creditSource") != "wallet_reconciled"
        and not metadata.get("isReasonableCreditBurn")
    ):
        return None
    if is_kling_network_or_fallback and not float(burned).is_integer():
        return expected if expected is not None and float(expected).is_integer() and 0 < expected <= MAX_REASONABLE_KLING_CREDIT_BURN else None
    if 0 <= burned <= MAX_REASONABLE_KLING_CREDIT_BURN:
        return burned
    if expected is not None and float(expected).is_integer() and 0 < expected <= MAX_REASONABLE_KLING_CREDIT_BURN:
        return expected
    return None


_IST_OFFSET = timedelta(minutes=330)  # Asia/Kolkata, UTC+5:30 (no DST)


def _ist_date(utc_naive: datetime) -> date:
    """BUG-008 (round 10): the India-time calendar day of a naive-UTC timestamp."""
    return (utc_naive + _IST_OFFSET).date()


def _kling_history_owner(db: Session, *, tool_id: int, credential_id: Optional[int], at: datetime) -> tuple:
    """BUG-007 (round 10) / round 11: (owner or None, reason) for a history-scan-only Kling job -
    utils/credit_report/dedupe.history_job_owner, the same rule the Credit Report uses (test &
    admin accounts don't count as starters; credited history jobs are capped)."""
    from utils.credit_report.dedupe import history_job_owner

    return history_job_owner(db, tool_id=tool_id, credential_id=credential_id, at=at)


def _not_expected_lock_click():
    """Usage-report filter: every event except an expected_credit_lock generate_click.

    BUG-009 (round 10): written as ~and_(event_type == 'generate_click', source == ...),
    a NULL source made the whole NOT(...) NULL in SQL, so every generate_click (and
    any event) with no source vanished from the usage reports. Coalesce both sides."""
    return ~and_(
        func.coalesce(ITPortalToolUsageEvent.event_type, "") == "generate_click",
        func.coalesce(ITPortalToolUsageEvent.source, "") == "expected_credit_lock",
    )


def _is_unconfirmed_expected_lock_event(event: ITPortalToolUsageEvent) -> bool:
    metadata = event.metadata_json if isinstance(event.metadata_json, dict) else {}
    return (
        f"{event.source or ''}".strip().lower() == "expected_credit_lock"
        and f"{event.event_type or ''}".strip().lower() == "generate_click"
        and metadata.get("creditLocked") is True
        and metadata.get("settlementReason") == "credit_locked_on_click"
        and not metadata.get("isReasonableCreditBurn")
        and not metadata.get("walletSnapshot", {}).get("delta")
    )


def _safe_usage_credits_expression():
    # Round 11 (ARCH-R11-05): the shared rule - every report now counts Kling credits this way.
    from utils.kling_metrics import safe_credits_expr

    return safe_credits_expr(ITPortalToolUsageEvent)


def _usage_event_to_safe_dict(event: ITPortalToolUsageEvent) -> dict:
    data = event.to_dict()
    safe_credits = _safe_credits_burned_value(
        event.credits_burned,
        event.expected_credits,
        event.metadata_json,
        event.source,
    )
    if safe_credits != event.credits_burned:
        metadata = dict(data.get("metadata") or {})
        metadata["ignoredCreditsBurned"] = event.credits_burned
        metadata["ignoredCreditsReason"] = "outside_reasonable_kling_credit_range"
        data["creditsBurned"] = safe_credits
        data["metadata"] = metadata
    return data


def _excel_column_name(index: int) -> str:
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _xlsx_inline_cell(row_index: int, column_index: int, value) -> str:
    cell_ref = f"{_excel_column_name(column_index)}{row_index}"
    normalized = "" if value is None else str(value)
    normalized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", normalized)
    return (
        f'<c r="{cell_ref}" t="inlineStr">'
        f'<is><t xml:space="preserve">{xml_escape(normalized)}</t></is>'
        f"</c>"
    )


def _build_simple_xlsx(headers: list[str], rows: list[list], sheet_name: str = "Sheet1") -> bytes:
    sheet_rows = []
    all_rows = [headers, *rows]
    for row_index, values in enumerate(all_rows, start=1):
        cells = [
            _xlsx_inline_cell(row_index, column_index, value)
            for column_index, value in enumerate(values, start=1)
        ]
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')

    sheet_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetViews><sheetView workbookViewId="0"/></sheetViews>
  <sheetFormatPr defaultRowHeight="15"/>
  <sheetData>
    {"".join(sheet_rows)}
  </sheetData>
</worksheet>"""
    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="{xml_escape(sheet_name[:31] or 'Sheet1')}" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""
    workbook_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""
    root_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    content_types_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types_xml)
        archive.writestr("_rels/.rels", root_rels_xml)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buffer.getvalue()


def _usage_event_media_links(metadata: Optional[dict]) -> str:
    if not isinstance(metadata, dict):
        return ""
    media_assets = metadata.get("mediaAssets")
    if not isinstance(media_assets, list):
        return ""
    links = []
    seen = set()
    for item in media_assets:
        if not isinstance(item, dict):
            continue
        url = f"{item.get('url') or ''}".strip()
        if not url or url in seen:
            continue
        seen.add(url)
        role = f"{item.get('assetRole') or ''}".strip()
        asset_type = f"{item.get('assetType') or item.get('mimetype') or ''}".strip()
        label = " ".join(part for part in [role, asset_type] if part).strip()
        links.append(f"{label}: {url}" if label else url)
    return "\n".join(links)


def _truth_label(value: object) -> str:
    return "Yes" if bool(value) else "No"


def _join_export_values(values: object) -> str:
    if not isinstance(values, list):
        return ""
    return ", ".join(f"{value}" for value in values if f"{value}".strip())


def _usage_event_task_id_stage(metadata: Optional[dict], event: Optional[ITPortalToolUsageEvent] = None) -> str:
    if not isinstance(metadata, dict):
        return ""
    asset_history = metadata.get("assetHistory") if isinstance(metadata.get("assetHistory"), dict) else {}
    trade_history = metadata.get("tradeHistory") if isinstance(metadata.get("tradeHistory"), dict) else {}
    pipeline = metadata.get("pipelineDiagnostics") if isinstance(metadata.get("pipelineDiagnostics"), dict) else {}
    if asset_history.get("taskIdSource") == "asset_prompt_time_recovered":
        return "Asset prompt+time recovered"
    if trade_history.get("matchStrategy") == "asset_recovered_task_id":
        return "Asset recovered taskId -> trade"
    if trade_history.get("matchStrategy") == "timestamp":
        return "Trade timestamp fallback"
    if _usage_event_task_ids(metadata, event):
        source = f"{metadata.get('identifierSource') or metadata.get('ownershipSource') or ''}".strip()
        kind = f"{metadata.get('identifierKind') or metadata.get('ownershipKind') or ''}".strip()
        channel = f"{metadata.get('identifierChannel') or metadata.get('ownershipChannel') or ''}".strip()
        details = " / ".join(part for part in [source, kind, channel] if part)
        return f"Network/status{f' ({details})' if details else ''}"
    return "Missing"


def _usage_event_task_ids(metadata: Optional[dict], event: Optional[ITPortalToolUsageEvent] = None) -> str:
    ids: list[str] = []

    def push(value: object) -> None:
        text_value = f"{value or ''}".strip()
        if re.match(r"^(?:kgen|net|dom|trade)_", text_value, flags=re.IGNORECASE):
            return
        if text_value and text_value not in ids:
            ids.append(text_value)

    if event:
        push(event.generation_id)
        push(event.request_id)
    if isinstance(metadata, dict):
        push(metadata.get("klingTaskId"))
        ownership = metadata.get("ownership") if isinstance(metadata.get("ownership"), dict) else {}
        push(ownership.get("klingTaskId"))
        pipeline = metadata.get("pipelineDiagnostics") if isinstance(metadata.get("pipelineDiagnostics"), dict) else {}
        for task_id in pipeline.get("taskIds") if isinstance(pipeline.get("taskIds"), list) else []:
            push(task_id)
        for task_id in metadata.get("discoveredTaskIds") if isinstance(metadata.get("discoveredTaskIds"), list) else []:
            push(task_id)
    return ", ".join(ids[:8])


def _split_usage_event_kling_ids(metadata: Optional[dict], event: Optional[ITPortalToolUsageEvent] = None) -> tuple[str, str, str]:
    all_ids = [
        value.strip()
        for value in _usage_event_task_ids(metadata, event).split(",")
        if value.strip()
    ]
    numeric_ids: list[str] = []
    generation_ids: list[str] = []
    other_ids: list[str] = []
    for value in all_ids:
        if re.fullmatch(r"\d{9,}", value):
            numeric_ids.append(value)
        elif value.startswith("kgen_"):
            generation_ids.append(value)
        else:
            other_ids.append(value)
    return (
        ", ".join(numeric_ids[:6]),
        ", ".join(generation_ids[:4]),
        ", ".join(other_ids[:4]),
    )


def _usage_pipeline_value(metadata: Optional[dict], event: Optional[ITPortalToolUsageEvent], key: str):
    if not isinstance(metadata, dict):
        metadata = {}
    pipeline = metadata.get("pipelineDiagnostics") if isinstance(metadata.get("pipelineDiagnostics"), dict) else {}
    asset_history = metadata.get("assetHistory") if isinstance(metadata.get("assetHistory"), dict) else {}
    trade_history = metadata.get("tradeHistory") if isinstance(metadata.get("tradeHistory"), dict) else {}
    asset_metrics = metadata.get("assetMetrics") if isinstance(metadata.get("assetMetrics"), dict) else {}
    trade_metrics = metadata.get("tradeMetrics") if isinstance(metadata.get("tradeMetrics"), dict) else {}
    media_assets = metadata.get("mediaAssets") if isinstance(metadata.get("mediaAssets"), list) else []
    prompt_capture = metadata.get("promptCapture") if isinstance(metadata.get("promptCapture"), dict) else {}

    if key == "promptCaptured":
        return bool(pipeline.get(key) or (event.prompt_text if event else "") or prompt_capture.get("text"))
    if key == "taskIdCaptured":
        return bool(pipeline.get(key) or _usage_event_task_ids(metadata, event))
    if key == "networkSeen":
        return bool(pipeline.get(key) or (
            metadata.get("capture") == "network"
            or metadata.get("networkUrl")
            or metadata.get("networkMethod")
            or metadata.get("klingTaskId")
            or (event and (event.generation_id or event.request_id))
        ))
    if key == "assetSeen":
        return bool(pipeline.get(key) or asset_history or asset_metrics.get("assetEndpointSeen") or asset_metrics.get("assetRowsSeen"))
    if key == "assetMatched":
        return bool(pipeline.get(key) or asset_history or asset_metrics.get("assetRowsMatched"))
    if key == "outputCaptured":
        return bool(pipeline.get(key) or media_assets or metadata.get("mediaAssetCount"))
    if key == "tradeSeen":
        return bool(pipeline.get(key) or trade_history or trade_metrics.get("tradeEndpointSeen") or trade_metrics.get("tradeRowsSeen"))
    if key == "tradeMatched":
        return bool(pipeline.get(key) or trade_history or trade_metrics.get("tradeRowsMatched"))
    if key == "creditCaptured":
        return bool(pipeline.get(key) or (event and event.credits_burned is not None) or trade_history.get("creditsBurned"))
    return None


def _usage_event_canonical_output_key(metadata: Optional[dict]) -> str:
    if not isinstance(metadata, dict):
        return ""
    media_assets = metadata.get("mediaAssets") if isinstance(metadata.get("mediaAssets"), list) else []
    candidates = []
    for item in media_assets:
        if not isinstance(item, dict):
            continue
        role = f"{item.get('assetRole') or ''}".strip().lower()
        if role == "input":
            continue
        url = f"{item.get('url') or ''}".strip()
        if not url.startswith(("http://", "https://")):
            continue
        parsed = urlparse(url)
        path = parsed.path or ""
        lowered = path.lower()
        if "prompt-library-resources" in lowered:
            continue
        if not re.search(r"(?:output|result|generated|avremux|\.mp4$|\.webm$|\.mov$)", lowered):
            continue
        if "multi_bitrate" in lowered:
            path = path.split("_multi_bitrate", 1)[0]
        candidates.append(f"{parsed.netloc.lower()}{path}")
    return sorted(set(candidates))[0] if candidates else ""


def _usage_internal_generation_id(metadata: Optional[dict]) -> str:
    if not isinstance(metadata, dict):
        return ""
    ownership = metadata.get("ownership") if isinstance(metadata.get("ownership"), dict) else {}
    pipeline = metadata.get("pipelineDiagnostics") if isinstance(metadata.get("pipelineDiagnostics"), dict) else {}
    generation_pipeline = pipeline.get("generationPipeline") if isinstance(pipeline.get("generationPipeline"), dict) else {}
    for value in (
        metadata.get("canonicalInternalGenerationId"),
        metadata.get("internalGenerationId"),
        metadata.get("generateIntentId"),
        ownership.get("internalGenerationId"),
        generation_pipeline.get("currentIntentId"),
    ):
        normalized = f"{value or ''}".strip()
        if normalized:
            return normalized[:160]
    return ""


def _usage_event_dedupe_quality(event: ITPortalToolUsageEvent) -> tuple:
    metadata = event.metadata_json if isinstance(event.metadata_json, dict) else {}
    safe_credits = _safe_credits_burned_value(event.credits_burned, event.expected_credits, metadata, event.source)
    generation_id = f"{event.generation_id or ''}".strip()
    real_numeric_id = bool(re.fullmatch(r"\d{9,}", generation_id))
    media_count = len(metadata.get("mediaAssets")) if isinstance(metadata.get("mediaAssets"), list) else 0
    return (
        1 if safe_credits is not None else 0,
        1 if real_numeric_id else 0,
        _usage_source_rank(event.source),
        media_count,
        event.created_at or datetime.min,
    )


def _usage_event_duplicate_key(event: ITPortalToolUsageEvent) -> tuple:
    metadata = event.metadata_json if isinstance(event.metadata_json, dict) else {}
    safe_credits = _safe_credits_burned_value(event.credits_burned, event.expected_credits, metadata, event.source)
    canonical_output = _usage_event_canonical_output_key(metadata)
    normalized_prompt = f"{event.prompt_text or ''}".strip().lower()
    if canonical_output and normalized_prompt:
        return (
            "output_prompt",
            int(event.tool_id or 0),
            int(event.user_id or 0),
            int(event.credential_id or 0),
            hashlib.sha1(normalized_prompt.encode("utf-8")).hexdigest()[:20],
            canonical_output,
        )
    if (
        event.event_type == "network_generation"
        and safe_credits is None
        and not metadata.get("mediaAssetCount")
        and f"{event.source or ''}".strip().lower() in {"fetch_response", "xhr_response", "network_response", "websocket_message", "eventsource_message"}
    ):
        created_at = event.created_at or datetime.min
        bucket = int(created_at.timestamp() // 60) if created_at != datetime.min else 0
        return (
            "network_status_echo",
            int(event.tool_id or 0),
            int(event.user_id or 0),
            int(event.credential_id or 0),
            f"{event.model_label or ''}".strip().lower(),
            f"{event.duration_label or ''}".strip().lower(),
            f"{event.resolution_label or ''}".strip().lower(),
            hashlib.sha1(f"{event.prompt_text or ''}".strip().lower().encode("utf-8")).hexdigest()[:16],
            bucket,
        )
    if (
        event.event_type == "network_generation"
        and f"{event.source or ''}".strip().lower() == "expected_credit_lock"
        and metadata.get("usedExpectedCreditFallback")
    ):
        created_at = event.created_at or datetime.min
        bucket = int(created_at.timestamp() // 60) if created_at != datetime.min else 0
        stable_expected_key = metadata.get("networkFallbackDedupeKey")
        if stable_expected_key:
            return (
                "network_expected_fallback",
                int(event.tool_id or 0),
                int(event.user_id or 0),
                int(event.credential_id or 0),
                f"{stable_expected_key}",
            )
        return (
            "network_expected_fallback",
            int(event.tool_id or 0),
            int(event.user_id or 0),
            int(event.credential_id or 0),
            f"{event.model_label or ''}".strip().lower(),
            f"{event.duration_label or ''}".strip().lower(),
            f"{event.resolution_label or ''}".strip().lower(),
            safe_credits,
            bucket,
        )
    stable_key = (
        event.generation_id
        or event.request_id
        or event.external_event_id
        or metadata.get("networkFallbackDedupeKey")
        or metadata.get("domDedupeKey")
    )
    if not stable_key and event.event_type != "generate_click":
        stable_key = event.fingerprint
    if stable_key:
        return (
            "stable",
            int(event.tool_id or 0),
            int(event.user_id or 0),
            int(event.credential_id or 0),
            f"{stable_key}",
        )
    created_at = event.created_at or datetime.min
    bucket = int(created_at.timestamp() // 20) if created_at != datetime.min else 0
    return (
        "fallback",
        int(event.tool_id or 0),
        int(event.user_id or 0),
        int(event.credential_id or 0),
        f"{event.event_type or ''}".strip().lower(),
        f"{event.model_label or ''}".strip().lower(),
        f"{event.duration_label or ''}".strip().lower(),
        f"{event.resolution_label or ''}".strip().lower(),
        safe_credits,
        bucket,
    )


def _dedupe_usage_events(events: list[ITPortalToolUsageEvent]) -> list[ITPortalToolUsageEvent]:
    deduped = []
    seen = set()
    for event in sorted(events, key=_usage_event_dedupe_quality, reverse=True):
        key = _usage_event_duplicate_key(event)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(event)
    return sorted(deduped, key=lambda item: item.created_at or datetime.min, reverse=True)


def _normalize_prompt_text(value: Optional[str]) -> Optional[str]:
    normalized = (value or "").strip()
    return normalized or None


def _safe_decrypt_secret(value: Optional[str]) -> str:
    try:
        return decrypt_secret(value) or ""
    except RuntimeError:
        return ""


def _normalize_usage_stage(value: Optional[str]) -> str:
    return _canonical_usage_status(value)


def _normalize_lifecycle_timestamp(value) -> Optional[int]:
    try:
        number = float(value)
        if not math.isfinite(number):  # round 9 (BUG-B3-07): 'Infinity' -> OverflowError
            return None
        timestamp = int(number)
    except (TypeError, ValueError, OverflowError):
        return None
    if timestamp <= 0:
        return None
    # Extension events use epoch milliseconds; tolerate seconds just in case.
    if timestamp < 10_000_000_000:
        timestamp *= 1000
    return timestamp


def _compute_usage_lifecycle_timings(lifecycle_events: list[dict]) -> dict:
    stage_times: dict[str, int] = {}
    normalized_events = []
    for item in lifecycle_events:
        if not isinstance(item, dict):
            continue
        stage = _normalize_usage_stage(item.get("stage"))
        captured_at = _normalize_lifecycle_timestamp(item.get("capturedAt"))
        if not stage or captured_at is None:
            continue
        normalized_events.append({**item, "stage": stage, "capturedAt": captured_at})
        if stage not in stage_times or captured_at < stage_times[stage]:
            stage_times[stage] = captured_at

    start_at = (
        stage_times.get("submitted")
        or stage_times.get("queued")
        or stage_times.get("processing")
        or stage_times.get("captured")
    )
    queued_at = stage_times.get("queued")
    processing_at = stage_times.get("processing")
    settled_at = stage_times.get("settled")
    failed_at = stage_times.get("failed")
    end_at = settled_at or failed_at

    def elapsed(start: Optional[int], end: Optional[int]) -> Optional[int]:
        if start is None or end is None or end < start:
            return None
        return end - start

    timings = {
        "submittedAt": stage_times.get("submitted"),
        "queuedAt": queued_at,
        "processingAt": processing_at,
        "settledAt": settled_at,
        "failedAt": failed_at,
        "queueTimeMs": elapsed(queued_at or start_at, processing_at),
        "processingTimeMs": elapsed(processing_at, end_at),
        "totalTimeMs": elapsed(start_at, end_at),
        "terminalStage": "settled" if settled_at else ("failed" if failed_at else None),
        "stageCount": len(normalized_events),
    }
    return {key: value for key, value in timings.items() if value is not None}


def _is_internal_kling_preview_asset(item: dict) -> bool:
    url = f"{item.get('url') or ''}".strip().lower()
    key = f"{item.get('key') or ''}".strip().lower()
    if not url:
        return False
    if re.search(r"\.origin(?:[?#]|$)", url, flags=re.IGNORECASE):
        return False
    match = re.match(r"^https?://[^/]*(?:klingai\.com|kling\.ai)/kimg/[^?#]+:(\d+)x(\d+)\.webp(?:[?#]|$)", url, flags=re.IGNORECASE)
    if match:
        width = int(match.group(1) or 0)
        height = int(match.group(2) or 0)
        if height > 0 and width / height >= 2.5:
            return True
    if re.match(r"^https?://[^/]*(?:klingai\.com|kling\.ai)/kos/[^?#]*/kling-web[-/][^?#]*\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#]|$)", url, flags=re.IGNORECASE):
        return True
    if re.match(r"^https?://[^/]*(?:klingai\.com|kling\.ai)/kos/[^?#]*/kling-web/assets/[^?#]*\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#]|$)", url, flags=re.IGNORECASE):
        return True
    if re.search(r"/(?:assets?|static|web-assets?|kling-web)/[^?#]*(?:logo|icon|sprite|placeholder|loading|empty|default|avatar|badge|watermark|ui|guide|tutorial|sample|example)[^/]*(?:\.(?:png|jpe?g|webp|gif|avif|svg))?(?:[?#]|$)", url, flags=re.IGNORECASE):
        return True
    if re.search(r"\b(?:logo|icon|sprite|placeholder|loading|empty|default|avatar|badge|watermark|ui|guide|tutorial|sample|example|template)\b", key, flags=re.IGNORECASE):
        return True
    if not re.search(r"\.webp(?:[?#]|$)", url, flags=re.IGNORECASE):
        return False
    if re.search(r"\borigin\b|\bupload\b", key, flags=re.IGNORECASE):
        return False
    return bool(re.search(r"(omni-stream-loading|stream-loading|loading|placeholder|empty|default|sample|example)", url, flags=re.IGNORECASE))


MAX_MERGED_MEDIA_ASSETS = 12


def _media_asset_keep_rank(item: dict) -> tuple:
    """Lower = more worth keeping: outputs before inputs, Kling's own history
    rows and API responses before things read off the page, videos first."""
    from utils.generation_backfill import _asset_source_tier

    role = f"{item.get('assetRole') or ''}".strip().lower()
    url = f"{item.get('url') or ''}".lower()
    asset_type = f"{item.get('assetType') or ''}".strip().lower()
    is_video = asset_type == "video" or bool(re.search(r"\.(mp4|webm|mov|m4v)(?:[?#]|$)", url))
    return (1 if role == "input" else 0, _asset_source_tier(item.get("source")), 0 if is_video else 1)


def _clean_lifecycle_event(item) -> Optional[dict]:
    """Round 9 (BUG-B3-07): lifecycle entries arrive from the client - a list as
    capturedAt or 'Infinity' made every later merge for the job raise (500)."""
    if not isinstance(item, dict):
        return None
    cleaned = dict(item)
    for field in ("stage", "source", "transport"):
        value = item.get(field)
        cleaned[field] = str(value)[:64] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else None
    cleaned["capturedAt"] = _normalize_lifecycle_timestamp(item.get("capturedAt"))
    return cleaned


def _merge_usage_metadata(existing: Optional[dict], incoming: Optional[dict]) -> dict:
    merged = dict(existing or {})
    raw_events = merged.get("lifecycleEvents")
    existing_lifecycle_events = [
        event for event in (_clean_lifecycle_event(item) for item in (raw_events if isinstance(raw_events, list) else []))
        if event is not None
    ]
    incoming_lifecycle_event = None
    existing_media_assets = [
        item for item in (merged.get("mediaAssets") if isinstance(merged.get("mediaAssets"), list) else [])
        if isinstance(item, dict) and not _is_internal_kling_preview_asset(item)
    ]

    def merge_media_assets(incoming_assets: Optional[list]) -> list:
        assets_by_key = {}
        order = []
        for item in [*existing_media_assets, *(incoming_assets or [])]:
            if not isinstance(item, dict):
                continue
            if _is_internal_kling_preview_asset(item):
                continue
            url = f"{item.get('url') or ''}".strip()
            blob_url = f"{item.get('blobUrl') or ''}".strip()
            key = blob_url or url
            if not key:
                continue
            existing_item = assets_by_key.get(key)
            if existing_item is None:
                assets_by_key[key] = item
                order.append(key)
                continue
            existing_url = f"{existing_item.get('url') or ''}".strip()
            if existing_url.startswith("blob:") and url.startswith(("http://", "https://")):
                replacement = dict(existing_item)
                replacement.update(item)
                replacement["blobUrl"] = blob_url or f"{existing_item.get('blobUrl') or ''}".strip()
                assets_by_key[key] = replacement

        assets = [assets_by_key[key] for key in order if key in assets_by_key]
        if len(assets) <= MAX_MERGED_MEDIA_ASSETS:
            return assets
        # Over the cap, keep the most useful ones, not merely the first to
        # arrive: a card that had already collected page images (thumbnails,
        # cover frames) used to drop the job's real video when Kling's
        # history row finally reported it. Kept in arrival order.
        keep = set(sorted(range(len(assets)), key=lambda i: (_media_asset_keep_rank(assets[i]), i))[:MAX_MERGED_MEDIA_ASSETS])
        return [asset for i, asset in enumerate(assets) if i in keep]

    for key, value in (incoming or {}).items():
        # A history row that only knows a job's work id sends klingTaskId ""
        # and discoveredTaskIds [workId]; copying those wiped the click
        # event's real task id, so later reports of the job no longer matched.
        if (value is None or value == "" or value == [] or value == {}) and merged.get(key) not in (None, "", [], {}):
            continue
        if key == "lifecycleEvent" and isinstance(value, dict):
            incoming_lifecycle_event = _clean_lifecycle_event(value)
            continue
        if key in ("lifecycleEvents", "lifecycleTimings"):
            continue  # round 9 (BUG-B3-07): server-built from lifecycleEvent - never copied from the client
        if key == "mediaAssets":
            if isinstance(value, list) and value:
                merged_media_assets = merge_media_assets(value)
                merged["mediaAssets"] = merged_media_assets
                merged["mediaAssetCount"] = len(merged_media_assets)
            elif existing_media_assets:
                merged["mediaAssets"] = existing_media_assets
                merged["mediaAssetCount"] = len(existing_media_assets)
            continue
        if key == "mediaAssetCount" and existing_media_assets and not value:
            merged[key] = len(existing_media_assets)
            continue
        merged[key] = value
    if incoming_lifecycle_event:
        lifecycle_key = (
            incoming_lifecycle_event.get("stage"),
            incoming_lifecycle_event.get("source"),
            incoming_lifecycle_event.get("transport"),
            incoming_lifecycle_event.get("capturedAt"),
        )
        existing_keys = {
            (
                item.get("stage"),
                item.get("source"),
                item.get("transport"),
                item.get("capturedAt"),
            )
            for item in existing_lifecycle_events
            if isinstance(item, dict)
        }
        if lifecycle_key not in existing_keys:
            existing_lifecycle_events.append(incoming_lifecycle_event)
        merged["lifecycleEvent"] = incoming_lifecycle_event
        merged["lifecycleEvents"] = existing_lifecycle_events[-25:]
        merged["lifecycleTimings"] = _compute_usage_lifecycle_timings(merged["lifecycleEvents"])
    return merged


def _resolve_usage_event_user_by_id(db: Session, user_id: int) -> User:
    user = db.query(User).filter(User.id == int(user_id)).first()
    # Round 9 (SEC-B3-06): a deactivated person's still-valid tickets stop working too.
    if not user or user.is_deleted or not user.is_active:
        raise _usage_tracking_ticket_error()
    return user


def _validate_usage_ticket_for_tool(
    *,
    tool: ITPortalTool,
    current_user: User,
    usage_ticket: str,
) -> dict:
    if not usage_ticket:
        raise _usage_tracking_ticket_error()

    ticket_payload = _decode_ticket(usage_ticket)
    if ticket_payload.get("kind") != "tool_usage_tracking":
        raise _usage_tracking_ticket_error()
    if int(ticket_payload.get("userId") or 0) != current_user.id:
        raise _usage_tracking_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _usage_tracking_ticket_error()
    return ticket_payload


def _resolve_user_from_usage_ticket(
    *,
    tool: ITPortalTool,
    usage_ticket: str,
    db: Session,
) -> tuple[User, dict]:
    if not usage_ticket:
        raise _usage_tracking_ticket_error()

    ticket_payload = _decode_ticket(usage_ticket)
    if ticket_payload.get("kind") != "tool_usage_tracking":
        raise _usage_tracking_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _usage_tracking_ticket_error()

    user = _resolve_usage_event_user_by_id(db, int(ticket_payload.get("userId") or 0))
    return user, ticket_payload


def _resolve_user_from_extension_ticket(
    *,
    tool: ITPortalTool,
    extension_ticket: str,
    db: Session,
) -> tuple[User, dict]:
    if not extension_ticket:
        raise _extension_ticket_error()

    ticket_payload = _decode_ticket(extension_ticket)
    if ticket_payload.get("kind") != "extension_autofill":
        raise _extension_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _extension_ticket_error()

    user = _resolve_usage_event_user_by_id(db, int(ticket_payload.get("userId") or 0))
    return user, ticket_payload


# Round 11 (BUG-R11-B3-05): a Kling history timestamp older than 2015 is not a real generation time.
_KLING_OCCURRED_AT_MIN_MS = 1420070400000


def _resolve_usage_event_actor(
    *,
    request: Request,
    db: Session,
    tool: ITPortalTool,
    usage_ticket: str,
    extension_ticket: str,
) -> User:
    session_user = None
    session_token = get_request_session_token(
        request.cookies.get("session_id"),
        request.headers.get("X-Session-Id"),
    )
    if session_token:
        try:
            session_user = resolve_session_user(session_token, db, raise_on_missing=False)
        except HTTPException:
            session_user = None

    if usage_ticket:
        ticket_user, _ = _resolve_user_from_usage_ticket(tool=tool, usage_ticket=usage_ticket, db=db)
        if session_user and int(session_user.id) != int(ticket_user.id):
            raise _usage_tracking_ticket_error()
        return ticket_user

    if extension_ticket:
        ticket_user, _ = _resolve_user_from_extension_ticket(tool=tool, extension_ticket=extension_ticket, db=db)
        if session_user and int(session_user.id) != int(ticket_user.id):
            raise _extension_ticket_error()
        return ticket_user

    if session_user:
        # Round 11 (SEC-R11-B4-08): the session alone used to be enough, so any employee could
        # file capture events (generations, credits, task / client links) for a tool they are
        # not assigned to. Tickets are only issued at launch to assigned users
        # (_resolve_tool_credential); the session path now needs the same assignment - or admin.
        if not getattr(session_user, "is_admin", False) and _resolve_tool_credential(db, tool.id, session_user.id) is None:
            raise HTTPException(status_code=403, detail="You are not assigned to this tool.")
        return session_user

    raise _usage_tracking_ticket_error()


@router.get("/access-status")
def get_tools_access_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db),
):
    return {
        "success": True,
        **get_workplace_tools_access_status(current_user, db),
    }


@router.get("/tools")
def list_tools(
    # Off for callers that only list the tools (Home's launcher): an admin's
    # credential summaries are ~340 KB and take their own queries.
    includeCredentials: bool = Query(True),
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    is_admin = has_any_role(current_user, {"admin"})
    tools = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.is_active == True)
        .order_by(ITPortalTool.category.asc(), ITPortalTool.name.asc())
        .all()
    )
    credentials_by_tool = _resolve_tool_credentials_map(db, [tool.id for tool in tools], current_user.id)
    if not is_admin:
        tools = [tool for tool in tools if tool.id in credentials_by_tool]

    holder_ids = {_single_seat_lock_holder_id(tool) for tool in tools} - {None}
    holders_by_id = {}
    if holder_ids:
        holders_by_id = {u.id: u for u in db.query(User).filter(User.id.in_(holder_ids)).all()}

    response = {
        "success": True,
        "tools": [
            _serialize_tool(
                tool,
                credentials_by_tool.get(tool.id),
                is_admin=is_admin,
                active_session_holder=holders_by_id.get(tool.active_session_user_id),
            )
            for tool in tools
        ],
        "isAdmin": is_admin,
    }
    if is_admin and includeCredentials:
        response["credentialSummariesByToolId"] = _build_admin_credential_summaries_by_tool(db, tools, actor_id=current_user.id)
    return response


@router.get("/tools-single-seat-status")
def list_single_seat_status(
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    """Just the "in use by X" state of single-seat tools, for the Tools page's
    frequent occupancy poll. That poll used to re-fetch the whole /tools
    payload (per-tool credential lookups, plus every admin credential
    summary) every few seconds; under any load those requests piled up and
    the page both showed a long-released lock as still held and failed to
    load at all. This touches only the single-seat rows."""
    tools = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.is_active == True, ITPortalTool.single_seat == True)
        .all()
    )
    if not has_any_role(current_user, {"admin"}):
        visible_ids = set(_resolve_tool_credentials_map(db, [tool.id for tool in tools], current_user.id))
        tools = [tool for tool in tools if tool.id in visible_ids]

    holder_ids = {_single_seat_lock_holder_id(tool) for tool in tools} - {None}
    holders_by_id = {}
    if holder_ids:
        holders_by_id = {u.id: u for u in db.query(User).options(defer(User.avatar)).filter(User.id.in_(holder_ids)).all()}

    statuses = []
    for tool in tools:
        holder = holders_by_id.get(_single_seat_lock_holder_id(tool))
        statuses.append({
            "toolId": tool.id,
            "activeSession": {
                "userId": holder.id,
                "userName": holder.name or holder.email,
                "userEmail": holder.email,
                "startedAt": tool.active_session_started_at.isoformat() if tool.active_session_started_at else None,
            } if holder else None,
        })
    return {"success": True, "tools": statuses}


@router.post("/tools")
def create_tool(
    payload: ToolCreatePayload,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    name = _validate_tool_name(payload.name)
    slug = _validate_tool_slug(payload.slug, fallback_name=name)
    existing = db.query(ITPortalTool).filter(ITPortalTool.slug == slug).first()
    if existing:
        raise HTTPException(status_code=409, detail="Tool slug already exists")

    website_url = _validate_url(payload.website_url, "website_url")
    login_url = _validate_url(payload.login_url, "login_url")
    launch_mode = _validate_launch_mode(payload.launch_mode)
    _validate_extension_autofill_target(launch_mode, website_url, login_url, slug)

    tool = ITPortalTool(
        name=name,
        slug=slug,
        category=(payload.category or "General").strip() or "General",
        description=(payload.description or "").strip() or None,
        website_url=website_url,
        login_url=login_url,
        icon=(payload.icon or "Globe").strip() or "Globe",
        launch_mode=launch_mode,
        status=(payload.status or "active").strip().lower() or "active",
        is_active=payload.is_active,
        single_seat=bool(payload.single_seat),
        metadata_json=_auto_login_config_from_payload(payload),
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    db.add(tool)
    db.flush()
    _add_audit(db, actor_id=current_user.id, action="tool_created", tool_id=tool.id)
    db.commit()
    db.refresh(tool)
    return {"success": True, "tool": _serialize_tool(tool, is_admin=True)}


@router.patch("/tools/{tool_id}")
def update_tool(
    tool_id: int,
    payload: ToolUpdatePayload,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id).first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")

    if payload.name is not None:
        tool.name = _validate_tool_name(payload.name)
    if payload.category is not None:
        tool.category = payload.category.strip() or "General"
    if payload.description is not None:
        tool.description = payload.description.strip() or None
    if payload.website_url is not None:
        tool.website_url = _validate_url(payload.website_url, "website_url")
    if payload.login_url is not None:
        tool.login_url = _validate_url(payload.login_url, "login_url")
    if payload.icon is not None:
        tool.icon = payload.icon.strip() or "Globe"
    if payload.launch_mode is not None:
        tool.launch_mode = _validate_launch_mode(payload.launch_mode)
    if (
        payload.auto_login_action_url is not None
        or payload.auto_login_method is not None
        or payload.auto_login_username_field is not None
        or payload.auto_login_password_field is not None
    ):
        tool.metadata_json = _auto_login_config_from_payload(payload, tool.metadata_json or {})
    if payload.status is not None:
        tool.status = payload.status.strip().lower() or "active"
    if payload.is_active is not None:
        tool.is_active = payload.is_active
    if payload.single_seat is not None:
        tool.single_seat = payload.single_seat
        if not tool.single_seat:
            # Turning the lock off should free whoever currently holds it,
            # not leave a dangling lock nothing can ever check again.
            tool.active_session_user_id = None
            tool.active_session_started_at = None
            tool.active_session_heartbeat_at = None
    _validate_extension_autofill_target(tool.launch_mode, tool.website_url, tool.login_url, tool.slug)
    tool.updated_by = current_user.id
    tool.updated_at = datetime.utcnow()

    _add_audit(db, actor_id=current_user.id, action="tool_updated", tool_id=tool.id)
    db.commit()
    db.refresh(tool)
    return {"success": True, "tool": _serialize_tool(tool, is_admin=True)}


@router.delete("/tools/{tool_id}")
def delete_tool(
    tool_id: int,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id).first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")
    if not tool.is_active:
        return {"success": True}

    tool.is_active = False
    tool.status = "deleted"
    tool.updated_by = current_user.id
    tool.updated_at = datetime.utcnow()

    _add_audit(db, actor_id=current_user.id, action="tool_deleted", tool_id=tool.id)
    db.commit()
    return {"success": True}


class ExtensionTicketVerifyPayload(BaseModel):
    extension_ticket: str = Field(..., min_length=10, max_length=4000)
    tool_slug: Optional[str] = Field(None, max_length=140)


@router.post("/extension/ticket/verify", dependencies=[Depends(require_extension_caller)])
def verify_extension_ticket(payload: ExtensionTicketVerifyPayload, db: Session = Depends(get_operational_db)):
    """Round 11 (SEC-R11-E-01): the extension asks this BEFORE it activates a launch from a
    ticket it found in a tool URL (and wipes the Google / tool sessions for it). Locally it can
    only decode the payload - any website could forge one and trigger that wipe. Here the
    signature, the server-clock expiry, the kind and the tool are checked. Returns no secret."""
    ticket_payload = _decode_ticket(payload.extension_ticket)          # 400 forged / 410 expired
    if ticket_payload.get("kind") != "extension_autofill":
        raise _extension_ticket_error()
    tool = (db.query(ITPortalTool)
            .filter(ITPortalTool.id == int(ticket_payload.get("toolId") or 0), ITPortalTool.is_active == True)  # noqa: E712
            .first())
    if tool is None:
        raise _extension_ticket_error()
    requested = _canonical_tool_slug(payload.tool_slug or "")
    tool_slug = _canonical_tool_slug_for_tool(tool)
    if requested and requested != "tool" and requested != tool_slug:
        raise _extension_ticket_error()
    return {"success": True, "valid": True, "toolSlug": tool_slug, "exp": int(ticket_payload.get("exp") or 0),
            "iat": int(ticket_payload.get("iat") or 0)}


@router.post("/extension/credential", dependencies=[Depends(require_extension_caller)])
def get_extension_credential(
    payload: ExtensionCredentialPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = _find_extension_tool(db, payload)
    if not tool:
        raise HTTPException(status_code=404, detail="No matching tool found for this page")
    if not _tool_uses_extension_autofill(tool, allow_automation=True):
        raise HTTPException(status_code=400, detail="Tool is not configured for extension auto-fill")

    # The launch ticket is mandatory (SEC-003): without it any assigned user
    # could pull the decrypted password + backup codes straight from this
    # endpoint, skipping the dashboard launch and the single-seat lock. The
    # extension already refuses to ask without one (background-main.js).
    if not payload.extension_ticket:
        raise _extension_ticket_error()
    ticket_payload = _decode_ticket(payload.extension_ticket)
    if ticket_payload.get("kind") != "extension_autofill":
        raise _extension_ticket_error()
    if int(ticket_payload.get("userId") or 0) != current_user.id:
        raise _extension_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _extension_ticket_error()

    # SEC-003: a single-seat tool's password goes only to the person holding
    # the seat now (the dashboard launch takes it). Before, a valid ticket from
    # an earlier launch still fetched it while someone else held the seat.
    seat_holder_id = _single_seat_lock_holder_id(tool)
    if seat_holder_id and seat_holder_id != current_user.id:
        raise HTTPException(status_code=409, detail=f"{tool.name} is currently in use by someone else. Launch it again from the dashboard when it's free.")

    # Only ever the credential assigned to THIS user (SEC-009). A
    # client-supplied credential_id is accepted only when it names that same
    # credential (continuation launches send it); any other id is refused
    # instead of being decrypted.
    credential = _resolve_tool_credential(db, tool.id, current_user.id)
    if not credential:
        raise HTTPException(status_code=403, detail="You are not assigned to this tool.")
    explicit_credential_id = int(payload.credential_id or 0)
    if explicit_credential_id > 0:
        own_record = _latest_user_credential_record(db, tool.id, current_user.id)
        allowed_ids = {credential.id, credential.linked_credential_id, own_record.id if own_record else None}
        if explicit_credential_id not in allowed_ids:
            raise HTTPException(status_code=403, detail="This credential is not assigned to you.")

    canonical_tool_slug = _canonical_tool_slug_for_tool(tool)
    login_method = _normalize_credential_login_method(canonical_tool_slug, credential.login_method)
    login_identifier = decrypt_secret(credential.login_identifier_encrypted)
    password = decrypt_secret(credential.password_encrypted)
    if not login_identifier or (
        not password and not _credential_password_is_optional(canonical_tool_slug, login_method)
    ):
        missing_detail = (
            "Assigned credential is missing the email address required for this tool"
            if _credential_password_is_optional(canonical_tool_slug, login_method)
            else "Assigned credential is missing username or password"
        )
        raise HTTPException(status_code=400, detail=missing_detail)

    _add_audit(
        db,
        actor_id=current_user.id,
        action="extension_credential_revealed",
        tool_id=tool.id,
        credential_id=credential.id,
        target_user_id=credential.user_id,
        details={
            "hostname": _normalize_hostname(payload.hostname or payload.page_url),
            "credentialScope": credential.scope,
        },
    )
    db.commit()

    return {
        "success": True,
        "tool": {
            "id": tool.id,
            "name": tool.name,
            "slug": tool.slug,
            "launchMode": tool.launch_mode,
        },
        "credential": {
            "id": credential.id,
            "scope": credential.scope,
            "linkedCredentialId": credential.linked_credential_id,
            "loginMethod": login_method,
            "loginIdentifier": login_identifier,
            "password": password or None,
            "backupCodes": _decode_backup_codes(credential),
        },
    }


@router.post("/extension/session/status")
def get_extension_tool_session_status(
    payload: ExtensionCredentialPayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """Lets a tab that's already signed into a single-seat tool check whether
    it's still the recognized holder of the lock. Polled periodically by
    content-semrush.js so that an admin's "Force release" (or the stale-lock
    safety net expiring) doesn't just silently do nothing from that tab's own
    point of view - the extension can't reach into another user's browser to
    close their tab, but it CAN tell that tab's own content script to show a
    "you've been signed out here" banner the next time it checks in.

    Identifies the caller from EITHER the launch ticket OR the extension's
    own cached dashboard session token (same X-Session-Id header used by
    every other /extension/* call) - a ticket is only ever captured at the
    /login/ page, so a tab that was already signed in before this polling
    existed (or one someone bookmarked straight past login) would otherwise
    never have one to poll with, even after a refresh. The session token has
    no such gap: every tab already carries it."""
    tool = _find_extension_tool(db, payload)
    if not tool or not tool.single_seat:
        return {"success": True, "stillHolding": True}

    user = None
    extension_ticket = f"{payload.extension_ticket or ''}".strip()
    if extension_ticket:
        try:
            user, _ = _resolve_user_from_extension_ticket(tool=tool, extension_ticket=extension_ticket, db=db)
        except HTTPException:
            user = None

    if not user:
        session_token = get_request_session_token(
            request.cookies.get("session_id"),
            request.headers.get("X-Session-Id"),
        )
        if session_token:
            try:
                user = resolve_session_user(session_token, db, raise_on_missing=False)
            except HTTPException:
                user = None

    if not user:
        # Could not identify the caller at all - default to "still holding"
        # rather than false-alarming a real session over an auth hiccup.
        return {"success": True, "stillHolding": True}

    still_holding = tool.active_session_user_id == user.id
    if still_holding:
        # This poll doubles as the lock's liveness heartbeat - see
        # SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC. A holder whose lock went stale
        # (laptop asleep) but that nobody else took in the meantime simply
        # resumes holding it here.
        tool.active_session_heartbeat_at = datetime.utcnow()
        db.commit()
    return {"success": True, "stillHolding": still_holding}


@router.post("/extension/session/release")
def release_extension_tool_session(
    payload: ExtensionCredentialPayload,
    db: Session = Depends(get_operational_db),
):
    """Frees a single-seat tool's lock from the extension's tab-close hook
    (see background-main.js's cleanupToolSessionForClosedTab). Resolves the
    holder purely from the extension_ticket - no dashboard session cookie
    required, since a background service worker firing this on tab close may
    not have one fresh. Anything that doesn't check out (no ticket, tool
    isn't single-seat, this ticket's user isn't the current holder) is a
    silent no-op rather than an error: this is a best-effort cleanup, and
    SINGLE_SEAT_STALE_LOCK_SEC is the real safety net."""
    tool = _find_extension_tool(db, payload)
    if not tool:
        return {"success": True, "released": False}

    extension_ticket = f"{payload.extension_ticket or ''}".strip()
    if not extension_ticket:
        return {"success": True, "released": False}

    try:
        user, _ = _resolve_user_from_extension_ticket(tool=tool, extension_ticket=extension_ticket, db=db)
    except HTTPException:
        return {"success": True, "released": False}

    tool = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.id == tool.id, ITPortalTool.is_active == True)
        .with_for_update()
        .first()
    )
    if not tool or not tool.single_seat or not tool.active_session_user_id:
        return {"success": True, "released": False}

    if tool.active_session_user_id != user.id:
        return {"success": True, "released": False}

    tool.active_session_user_id = None
    tool.active_session_started_at = None
    tool.active_session_heartbeat_at = None
    db.commit()
    return {"success": True, "released": True}


# (tool_id, user_id) -> live presence sockets in this process. Lets one of a
# holder's sockets closing (a second browser profile, say) leave the lock
# alone while another is still connected.
_single_seat_presence_sockets: dict[tuple[int, int], set] = {}


def _touch_single_seat_presence(tool_slug: str, user_id: int) -> Optional[int]:
    """Records a presence ping as the lock's heartbeat when user_id holds it.
    Returns the tool id, or None if tool_slug isn't a single-seat tool."""
    db = OperationalSessionLocal()
    try:
        tool = _find_extension_tool(db, ExtensionCredentialPayload(tool_slug=tool_slug))
        if not tool or not tool.single_seat:
            return None
        if tool.active_session_user_id == user_id:
            tool.active_session_heartbeat_at = datetime.utcnow()
            db.commit()
        return tool.id
    finally:
        db.close()


def _expire_single_seat_lock_soon(tool_id: int, user_id: int) -> None:
    """Backdates the holder's heartbeat so the lock frees in
    SINGLE_SEAT_DISCONNECT_GRACE_SEC unless a fresh heartbeat (a reconnected
    socket, or the open tab's own status poll) arrives first."""
    db = OperationalSessionLocal()
    try:
        tool = (
            db.query(ITPortalTool)
            .filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True)
            .with_for_update()
            .first()
        )
        if not tool or not tool.single_seat or tool.active_session_user_id != user_id:
            return
        tool.active_session_heartbeat_at = datetime.utcnow() - timedelta(
            seconds=SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC - SINGLE_SEAT_DISCONNECT_GRACE_SEC
        )
        db.commit()
    finally:
        db.close()


def _presence_log(message: str) -> None:
    # One line per connect/disconnect (never per ping) - the only way to tell
    # from the server console whether a holder's browser is actually holding
    # this socket open, which decides whether a quit browser frees the lock
    # in seconds or only after SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC.
    print(f"SINGLE-SEAT PRESENCE {message}", flush=True)


@router.websocket("/extension/session/presence")
async def single_seat_presence_ws(websocket: WebSocket):
    """Held open by the extension's service worker while a single-seat
    tool's tab is open (see background-main.js's ensureSingleSeatPresence).
    Reported bug: quitting the whole browser instead of closing the Semrush
    tab never sends the tab-close release, so the lock outlived the session.
    Quitting the browser does close this socket, though - so a drop frees
    the lock within seconds instead of waiting out the heartbeat timeout."""
    protocol_header = websocket.headers.get("sec-websocket-protocol") or ""
    session_token = None
    for protocol in (value.strip() for value in protocol_header.split(",")):
        if protocol.startswith("rmw-token."):
            session_token = protocol.removeprefix("rmw-token.").strip() or None
    tool_slug = f"{websocket.query_params.get('tool_slug') or ''}".strip()
    if not session_token or not tool_slug:
        _presence_log(f"rejected tool={tool_slug or '-'} reason=missing-{'token' if not session_token else 'tool'}")
        await websocket.close(code=1008)
        return

    def _resolve_user_id() -> Optional[int]:
        db = OperationalSessionLocal()
        try:
            return verify_session_token(session_token, db)
        except Exception:
            return None
        finally:
            db.close()

    user_id = await asyncio.to_thread(_resolve_user_id)
    if not user_id:
        _presence_log(f"rejected tool={tool_slug} reason=invalid-session")
        await websocket.close(code=1008)
        return
    tool_id = await asyncio.to_thread(_touch_single_seat_presence, tool_slug, user_id)
    if not tool_id:
        _presence_log(f"rejected tool={tool_slug} user={user_id} reason=not-single-seat")
        await websocket.close(code=1008)
        return

    await websocket.accept(subprotocol="rmw-session")
    key = (tool_id, user_id)
    _single_seat_presence_sockets.setdefault(key, set()).add(websocket)
    _presence_log(f"connected tool={tool_slug} user={user_id}")
    close_code = None
    try:
        while True:
            await asyncio.wait_for(websocket.receive_text(), timeout=SINGLE_SEAT_PRESENCE_RECEIVE_TIMEOUT_SEC)
            await asyncio.to_thread(_touch_single_seat_presence, tool_slug, user_id)
    except WebSocketDisconnect as exc:
        close_code = exc.code
    except asyncio.TimeoutError:
        close_code = "silent-timeout"
        try:
            await websocket.close(code=1001)
        except Exception:
            pass
    except Exception:
        LOGGER.debug("Single-seat presence socket failed", exc_info=True)
    finally:
        sockets = _single_seat_presence_sockets.get(key)
        if sockets is not None:
            sockets.discard(websocket)
            if not sockets:
                _single_seat_presence_sockets.pop(key, None)
        expiring = close_code != WEBSOCKET_CLOSE_SERVICE_RESTART and key not in _single_seat_presence_sockets
        _presence_log(
            f"disconnected tool={tool_slug} user={user_id} code={close_code} "
            + (f"-> lock frees in {SINGLE_SEAT_DISCONNECT_GRACE_SEC}s if user holds it" if expiring else "-> lock kept")
        )
        if expiring:
            try:
                await asyncio.to_thread(_expire_single_seat_lock_soon, tool_id, user_id)
            except Exception:
                LOGGER.warning("Could not expire single-seat lock after presence drop", exc_info=True)


class KlingTradeRowPayload(BaseModel):
    taskId: Optional[str] = Field(None, max_length=40)
    amount: Optional[float] = None          # hundredths of a credit, negative for a charge
    createTime: Optional[int] = None
    taskType: Optional[str] = Field(None, max_length=120)
    type: Optional[str] = Field(None, max_length=40)


class KlingTradeCreditsPayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    rows: List[KlingTradeRowPayload] = Field(default_factory=list, max_length=200)


def _kling_ledger_permission(db: Session, tool, user):
    """Round 9 (SEC-B3-08): Kling's Credit Details ledger belongs to the Kling
    account the browser is signed in to. Any workplace-tools user could post
    made-up rows and rewrite (and lock as "ledger confirmed") the credits of any
    Kling generation in the company. Now a generation is only corrected when its
    account is one this person may update (launched from the dashboard in the
    last 24 h / same login / admin - tool_subscription_router._may_update), or,
    with no account recorded, when it is their own generation."""
    from routers.tool_subscription_router import _may_update  # lazy: that module imports this one

    if has_any_role(user, {"admin"}):
        return None  # admins: every generation
    decided: dict = {}

    def allowed(record, event) -> bool:
        credential_id = getattr(event, "credential_id", None)
        if not credential_id:
            owner = getattr(record, "owner_user_id", None) or getattr(event, "user_id", None)
            return owner == user.id
        if credential_id not in decided:
            credential = db.get(ITPortalToolCredential, credential_id)
            decided[credential_id] = bool(credential) and _may_update(db, user=user, tool_id=tool.id, credential=credential)
        return decided[credential_id]

    return allowed


@router.post("/extension/kling/trade-credits")
def sync_kling_trade_credits(
    payload: KlingTradeCreditsPayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """Kling's Credit Details ledger, forwarded by the extension whenever Kling's
    page loads it: each charge is matched to an existing generation by task id
    and becomes that generation's credits (utils/kling_trade_credits.py). Only
    corrects existing records; never creates one."""
    from utils.kling_trade_credits import apply_kling_trade_rows

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in KLING_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This ledger sync is for Kling only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    summary = apply_kling_trade_rows(
        db, [row.model_dump() for row in payload.rows], actor_id=current_user.id, tool_id=tool.id,
        may_update=_kling_ledger_permission(db, tool, current_user),
    )
    db.commit()
    return {"success": True, **summary}


def _store_reported_balance(db: Session, *, tool: ITPortalTool, user: User, explicit_credential_id,
                            parsed: dict, scope: str, server_matched: bool = False) -> dict:
    """Store a tool's own reported balance against the right company account
    (one tool has many accounts) - see utils/tool_balance.resolve_balance_account
    for the order - and answer the extension.

    server_matched=True: explicit_credential_id is the company account the
    server itself matched from the signed-in login (Flow / Epidemic Sound /
    Suno), so it is used as is. A client-sent credential_id is only ever
    honoured when it is the caller's own credential (FIX1-02)."""
    from utils.tool_balance import record_tool_balance, resolve_balance_account, serialize_snapshot

    trusted_id = int(explicit_credential_id or 0) if server_matched else 0

    def _lookup(credential_id):
        if trusted_id and int(credential_id or 0) == trusted_id:
            return _credential_for_tool_by_id(db, tool.id, trusted_id)
        return _resolve_usage_event_credential(db, tool_id=tool.id, user_id=user.id, explicit_credential_id=credential_id)

    credential, resolution = resolve_balance_account(
        db, tool_id=tool.id, user_id=user.id, explicit_credential_id=explicit_credential_id,
        external_account_id=parsed.get("externalAccountId"),
        fallback=_lookup,
    )
    # Fix-check (round 9, SEC-B3-02): an account found from the client-sent
    # provider account id (Suno user id, Freepik wallet, HeyGen workspace ...) is
    # a second way to name any company account - same rule as the login path.
    # Allowed only under the same rule as a client-sent credential_id (SEC-062):
    # the caller's own credential (or the company account it is linked to), or
    # one they launched from the dashboard in the last 24 h.
    if credential is not None and resolution == "account" and not trusted_id:
        own = _resolve_usage_event_credential(db, tool_id=tool.id, user_id=user.id, explicit_credential_id=credential.id)
        own_ids = {getattr(own, "id", None), getattr(own, "linked_credential_id", None)} - {None}
        if credential.id not in own_ids:
            return {"success": True, "changed": False, "skipped": BALANCE_ACCOUNT_SKIPPED}
    snapshot, changed = record_tool_balance(
        db, tool_id=tool.id, credential=credential, resolution=resolution,
        scope=scope, parsed=parsed, user_id=user.id,
    )
    db.commit()
    return {"success": True, "changed": changed, "credentialId": credential.id if credential else None,
            "resolution": resolution, "balance": serialize_snapshot(snapshot)}


HIGGSFIELD_TOOL_SLUGS = {"higgsfield"}


class HiggsfieldBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    credits: dict = Field(default_factory=dict)     # credit fields of Higgsfield's /fnf/user


@router.post("/extension/higgsfield/balance")
def report_higgsfield_balance(
    payload: HiggsfieldBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """Higgsfield's own credit balance (monthly credits left of the plan's
    total, plus bought / bonus / daily credits, next allocation), forwarded by
    the extension whenever Higgsfield loads the signed-in user. Stored per
    company account (one tool, many accounts) for the dashboard's "credits
    left" (utils/tool_balance.py)."""
    from utils.tool_balance import parse_higgsfield_credits

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in HIGGSFIELD_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for Higgsfield only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    parsed = parse_higgsfield_credits(payload.credits)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not a Higgsfield credits response")
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=payload.credential_id,
                                   parsed=parsed, scope="WORKSPACE")


FLOW_TOOL_SLUGS = {"flow"}


class FlowBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    credits: list = Field(default_factory=list)            # Flow's positional balance array (see parse_flow_credits)
    account_email: Optional[str] = Field(None, max_length=320)   # the Google login signed in to Flow


def _flow_account_for_login(db: Session, tool_id: int, login: str) -> Optional[ITPortalToolCredential]:
    """The company account (Flow / Suno / Epidemic Sound / subscriptions) whose stored
    login is `login`.

    PERF-008 (round 10): found by the indexed keyed login hash, confirmed with ONE decrypt.
    It used to decrypt every company credential of the tool on every page load. Rows with
    no hash yet (made before round 10) or one from an older key are decrypted once here
    and their hash is filled in, so the slow path disappears as the data heals."""
    from utils.login_hash import current_kid, login_hash

    wanted = login_hash(login)
    kid = current_kid()
    candidates = _list_active_company_credential_records(db, tool_id)
    for credential in candidates:
        if wanted and credential.login_hash == wanted and credential.login_hash_kid == kid:
            try:
                stored = decrypt_secret(credential.login_identifier_encrypted)
            except RuntimeError:
                continue
            if stored and _normalize_login_identifier(stored) == login:
                return credential
    for credential in candidates:
        if credential.login_hash and credential.login_hash_kid == kid:
            continue  # hashed with the current key and not a match - no decrypt needed
        try:
            stored = decrypt_secret(credential.login_identifier_encrypted)
        except RuntimeError:
            continue
        # Round 11 (BUG-R11-B3-02): written with a plain UPDATE that keeps updated_at - setting the
        # attributes let the ORM's onupdate stamp "now" on every repaired credential, reordering
        # the "latest" credential lists and showing a false "updated" time.
        new_hash = login_hash(stored)
        new_kid = kid if new_hash else None
        db.query(ITPortalToolCredential).filter(ITPortalToolCredential.id == credential.id).update(
            {ITPortalToolCredential.login_hash: new_hash, ITPortalToolCredential.login_hash_kid: new_kid,
             ITPortalToolCredential.updated_at: ITPortalToolCredential.updated_at},
            synchronize_session=False,
        )
        set_committed_value(credential, "login_hash", new_hash)
        set_committed_value(credential, "login_hash_kid", new_kid)
        if stored and _normalize_login_identifier(stored) == login:
            return credential
    return None


# Round 9 (SEC-B3-02): one answer for "not a company account" and "not an account
# you are using" - the old distinct reply told any employee which emails are
# company accounts.
BALANCE_ACCOUNT_SKIPPED = "Signed-in login is not a company account you launched from the dashboard"


def _balance_account_for_login(db: Session, tool, user, login: str) -> Optional[ITPortalToolCredential]:
    """Round 9 (SEC-B3-02, finishes SEC-025): the company account whose login the
    browser reports may only have its balance written by someone actually using
    it - launched from the dashboard in the last 24 h (or sharing that login) -
    or an admin. Any workplace-tools user could overwrite any company account's
    Flow / Suno / Epidemic Sound balance by naming its login email. Same rule as
    the subscription routes (tool_subscription_router._may_update)."""
    matched = _flow_account_for_login(db, tool.id, login)
    if matched is None:
        return None
    from routers.tool_subscription_router import _may_update  # lazy: that module imports this one

    return matched if _may_update(db, user=user, tool_id=tool.id, credential=matched) else None


@router.post("/extension/flow/balance")
def report_flow_balance(
    payload: FlowBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """Google Flow's own credit balance ("50 AI credits" in Flow's account
    menu), forwarded by the extension whenever Flow loads it. Flow signs in with
    Google, so the account is the company Flow account whose login is the
    signed-in Google account; a Google account that is no company Flow account
    is not stored. Only a hash of the login is kept (utils/tool_balance.py)."""
    import hashlib

    from utils.tool_balance import parse_flow_credits

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in FLOW_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for Flow only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    login = _normalize_login_identifier(payload.account_email)
    account_key = hashlib.sha256(f"flow:{login}".encode("utf-8")).hexdigest()[:32] if login else None
    parsed = parse_flow_credits(payload.credits, account_key)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not a Flow credits response")
    explicit_credential_id = payload.credential_id
    # The signed-in Google account decides whose balance this is, not the
    # account launched from the dashboard: Flow can be switched to another
    # Google profile after launch.
    if login:
        matched = _balance_account_for_login(db, tool, current_user, login)
        if matched is None:
            return {"success": True, "changed": False, "skipped": BALANCE_ACCOUNT_SKIPPED}
        explicit_credential_id = matched.id
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=explicit_credential_id,
                                   parsed=parsed, scope="ACCOUNT", server_matched=bool(login))


ELEVENLABS_TOOL_SLUGS = {"elevenlabs", "eleven-labs", "eleven-lab"}


class ElevenlabsBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    subscription: dict = Field(default_factory=dict)   # ElevenLabs' /v1/user/subscription credit fields
    workspace_id: Optional[str] = Field(None, max_length=80)


@router.post("/extension/elevenlabs/balance")
def report_elevenlabs_balance(
    payload: ElevenlabsBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """ElevenLabs' own credit balance (credits = characters: limit - used this
    period, next reset), forwarded by the extension whenever ElevenLabs loads
    it. Stored per company account (one tool, many accounts) for the
    dashboard's "credits left" (utils/tool_balance.py)."""
    from utils.tool_balance import parse_elevenlabs_subscription

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in ELEVENLABS_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for ElevenLabs only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    parsed = parse_elevenlabs_subscription(payload.subscription, payload.workspace_id)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not an ElevenLabs subscription response")
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=payload.credential_id,
                                   parsed=parsed, scope="WORKSPACE")


HEYGEN_TOOL_SLUGS = {"heygen"}


class HeygenBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    usage: dict = Field(default_factory=dict)      # HeyGen's /v1/space/usage.member, trimmed to plan + quotas


@router.post("/extension/heygen/balance")
def report_heygen_balance(
    payload: HeygenBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """HeyGen's own credit balance (Settings -> Usage & History: plan credits
    remaining of the month's total, rollover, reset date), forwarded by the
    extension whenever HeyGen loads it. Stored per company account (one tool,
    many accounts) for the dashboard's "credits left" (utils/tool_balance.py)."""
    from utils.tool_balance import parse_heygen_usage

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in HEYGEN_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for HeyGen only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    parsed = parse_heygen_usage(payload.usage)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not a HeyGen usage response")
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=payload.credential_id,
                                   parsed=parsed, scope="WORKSPACE")


FREEPIK_TOOL_SLUGS = {"freepik", "magnific"}


class FreepikBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    wallet: dict = Field(default_factory=dict)     # Magnific's /app/api/wallet (credit fields only)


@router.post("/extension/freepik/balance")
def report_freepik_balance(
    payload: FreepikBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """Freepik / Magnific's own credit wallet (credits left, credits this
    billing period, spent, plan, next billing date), forwarded by the extension
    whenever the page loads it. Stored per company account for the dashboard's
    "credits left" (utils/tool_balance.py); the server parses it itself."""
    from utils.tool_balance import parse_freepik_wallet

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in FREEPIK_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for Freepik only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    parsed = parse_freepik_wallet(payload.wallet)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not a Freepik wallet response")
    scope = f"{payload.wallet.get('spendableScope') or 'personal'}".strip().upper()[:20] or "PERSONAL"
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=payload.credential_id,
                                   parsed=parsed, scope=scope)


class KlingBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    scope: Optional[str] = Field("PERSONAL", max_length=20)
    data: dict = Field(default_factory=dict)       # the `data` of Kling's /api/account/pointAndTicket


@router.post("/extension/kling/balance")
def report_kling_balance(
    payload: KlingBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    """Kling's own credit balance (Credit Details: remaining = membership +
    top-up + bonus), forwarded by the extension whenever Kling's page loads it.
    Stored per company account for the dashboard's "credits left"
    (utils/kling_balance.py). The server parses Kling's raw response itself."""
    from utils.kling_balance import parse_kling_points

    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in KLING_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for Kling only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)
    parsed = parse_kling_points(payload.data)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not a Kling balance response")
    scope = (payload.scope or "PERSONAL").strip().upper()[:20] or "PERSONAL"
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=payload.credential_id,
                                   parsed=parsed, scope=scope)


@router.post("/extension/usage-event")
def report_extension_usage_event(
    payload: ExtensionUsageEventPayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    tool = _find_extension_tool(db, payload)
    if not tool:
        raise HTTPException(status_code=404, detail="No matching tool found for this page")
    if not _tool_uses_extension_autofill(tool):
        raise HTTPException(status_code=400, detail="Tool is not configured for extension auto-fill usage tracking")

    usage_ticket = f"{payload.usage_ticket or ''}".strip()
    extension_ticket = f"{payload.extension_ticket or ''}".strip()
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=usage_ticket,
        extension_ticket=extension_ticket,
    )
    enforce_workplace_tools_access(current_user, db)

    # Task/Client Mapping - re-validated here, never trusted from the client
    # at face value, mirroring providers/freepik/capture.py's identical gate.
    # None (not just falsy) means "this event carried no selection at all" -
    # distinct from "carried one that failed validation" - so the sticky
    # update logic below can tell "nothing to apply" apart from "apply this".
    validated_task_id = None
    validated_task_name = None
    if payload.task_id is not None:
        validated_task = validate_task_for_generation(db, payload.task_id, current_user.id)
        if validated_task:
            validated_task_id = validated_task.id
            validated_task_name = validated_task.title
    validated_client_id = None
    validated_client_name = None
    if payload.client_id is not None:
        validated_client = validate_client_for_generation(db, payload.client_id)
        if validated_client:
            validated_client_id = validated_client.id
            validated_client_name = validated_client.name

    credential = _resolve_usage_event_credential(
        db,
        tool_id=tool.id,
        user_id=current_user.id,
        explicit_credential_id=payload.credential_id,
    )
    parsed_event_date = _parse_report_date(payload.event_date, "event_date") if payload.event_date else None
    normalized_event_type = (payload.event_type or "generate_click").strip().lower() or "generate_click"
    normalized_status = _canonical_usage_status(payload.status)
    external_event_id = _normalize_usage_text(payload.external_event_id, 160)
    generation_id = _normalize_usage_text(payload.generation_id, 160)
    request_id = _normalize_usage_text(payload.request_id, 160)
    fingerprint = _normalize_usage_text(payload.fingerprint, 160)
    source = _normalize_usage_text(payload.source, 80)
    schema_version = int(payload.schema_version or 0) or None
    confidence = _normalize_usage_float(payload.confidence)
    expected_credits = _normalize_usage_float(payload.expected_credits)
    credits_before = _normalize_usage_float(payload.credits_before)
    credits_after = _normalize_usage_float(payload.credits_after)
    credits_burned = _normalize_usage_float(payload.credits_burned)
    is_network_usage_event = normalized_event_type.startswith("network") or (source or "") in {
        "fetch_response",
        "xhr_response",
        "websocket_message",
        "eventsource_message",
        "network_response",
        "trade_history_reconciled",
        "trade_history_time_reconciled",
    }
    if credits_burned is not None and credits_burned > MAX_REASONABLE_KLING_CREDIT_BURN:
        merged_metadata = dict(payload.metadata or {})
        merged_metadata["ignoredCreditsBurned"] = credits_burned
        merged_metadata["ignoredCreditsReason"] = "above_credit_sanity_limit"
        credits_burned = _safe_credits_burned_value(credits_burned, expected_credits, merged_metadata, source)
    else:
        merged_metadata = dict(payload.metadata or {})
    internal_generation_id = _usage_internal_generation_id(merged_metadata)
    # Historical-discovery events (source == "asset_history_discovered") carry
    # the *actual* Kling generation timestamp in metadata.occurredAt, distinct
    # from "now" (when the extension found it while scanning history). Without
    # this, created_at would default to the discovery time, which is what was
    # showing up as the "Date/Time" column in the Kling usage export instead
    # of when the generation actually happened.
    historical_occurred_at = None
    if source == "asset_history_discovered":
        raw_occurred_at = merged_metadata.get("occurredAt")
        try:
            occurred_at_ms = float(raw_occurred_at)
        except (TypeError, ValueError):
            occurred_at_ms = 0
        # Round 11 (BUG-R11-B3-05): range-check the NUMBER first - 'Infinity' / 1e20 / 1e300 made
        # utcfromtimestamp raise (OverflowError / OSError) before the date check -> 500.
        if math.isfinite(occurred_at_ms) and _KLING_OCCURRED_AT_MIN_MS <= occurred_at_ms <= time.time() * 1000:
            historical_occurred_at = datetime.utcfromtimestamp(occurred_at_ms / 1000)
    if (
        normalized_event_type == "generate_click"
        and f"{source or ''}".strip().lower() == "generate_intent"
        and not _normalize_prompt_text(payload.prompt_text)
    ):
        media_assets = merged_metadata.get("mediaAssets") if isinstance(merged_metadata.get("mediaAssets"), list) else []
        if media_assets or merged_metadata.get("mediaAssetCount"):
            _add_audit(
                db,
                actor_id=current_user.id,
                action="tool_usage_ignored",
                tool_id=tool.id,
                credential_id=credential.id if credential else None,
                target_user_id=current_user.id,
                details={
                    "reason": "generate_intent_missing_prompt",
                    "hostname": _normalize_hostname(payload.hostname or payload.page_url),
                    "source": source,
                    "assetCount": len(media_assets),
                    "externalEventId": external_event_id,
                    "generationId": generation_id,
                    "requestId": request_id,
                },
            )
            db.commit()
            return {
                "success": True,
                "ignored": True,
                "reason": "generate_intent_missing_prompt",
            }
    if credits_burned is None:
        if credits_before is not None and credits_after is not None:
            inferred_delta = max(0.0, credits_before - credits_after)
            max_single_generation_delta = None
            if expected_credits is not None and expected_credits > 0:
                max_single_generation_delta = max(expected_credits + 5, math.ceil(expected_credits * 1.25))
            if (
                inferred_delta > 0
                and max_single_generation_delta is not None
                and inferred_delta > max_single_generation_delta
                and f"{source or ''}".strip().lower() in {"wallet_reconciled", "dom_balance_fallback", "generate_intent", "expected_credit_lock"}
            ):
                merged_metadata["ignoredWalletDelta"] = inferred_delta
                merged_metadata["ignoredWalletDeltaReason"] = "above_single_generation_expected_delta"
                merged_metadata["maxSingleGenerationDelta"] = max_single_generation_delta
                credits_burned = expected_credits if expected_credits <= MAX_EXPECTED_LOCK_AUTO_BURN else None
            elif (
                expected_credits is not None
                and 0 < inferred_delta < expected_credits
                and expected_credits <= MAX_EXPECTED_LOCK_AUTO_BURN
                and (tool.slug or "").strip().lower() in KLING_TOOL_SLUGS
            ):
                # The balance was read mid-update, or from a small credit pot
                # that Kling drains first: it dropped by less than the price
                # Kling showed on the Generate button, which is what it charges.
                merged_metadata["ignoredWalletDelta"] = inferred_delta
                merged_metadata["ignoredWalletDeltaReason"] = "below_generate_button_price"
                credits_burned = expected_credits
            else:
                credits_burned = inferred_delta
        elif normalized_status in {"settled", "completed"} and (
            not is_network_usage_event
            or (expected_credits is not None and 0 < expected_credits <= MAX_REASONABLE_KLING_CREDIT_BURN)
        ):
            credits_burned = expected_credits
        elif (
            f"{source or ''}".strip().lower() == "generate_intent"
            and expected_credits is not None
            and 0 < expected_credits <= MAX_EXPECTED_LOCK_AUTO_BURN
            and merged_metadata.get("creditIntentCaptured") is True
        ):
            credits_burned = expected_credits
    if credits_burned is not None and credits_burned > MAX_REASONABLE_KLING_CREDIT_BURN:
        merged_metadata["ignoredCreditsBurned"] = credits_burned
        merged_metadata["ignoredCreditsReason"] = "above_credit_sanity_limit"
        credits_burned = _safe_credits_burned_value(credits_burned, expected_credits, merged_metadata, source)

    usage_event = None
    action_name = "tool_usage_reported"
    dedupe_match_reason = "create_new"
    is_kling_tool = (tool.slug or "").strip().lower() in KLING_TOOL_SLUGS

    if payload.event_id:
        usage_event = (
            db.query(ITPortalToolUsageEvent)
            .filter(
                ITPortalToolUsageEvent.id == int(payload.event_id),
                ITPortalToolUsageEvent.tool_id == tool.id,
                ITPortalToolUsageEvent.user_id == current_user.id,
            )
            .first()
        )
        if not usage_event:
            raise HTTPException(status_code=404, detail="Usage event not found")
        dedupe_match_reason = "explicit_event_id"
    else:
        # BUG-001: the lookup below and the insert further down were a plain
        # check-then-insert, so two concurrent or retried POSTs for the same
        # job both inserted (double-counted credits; the root cause behind
        # merge_duplicate_kling_usage_events.py). Serialize them per
        # (tool, account, job) for the rest of this transaction.
        xact_lock(
            db, "usage-event", tool.id,
            credential.id if credential else f"user-{current_user.id}",
            generation_id or external_event_id or request_id or fingerprint or "",
        )
        stable_dedupe_filters = []
        if generation_id:
            stable_dedupe_filters.append(ITPortalToolUsageEvent.generation_id == generation_id)
        if external_event_id:
            stable_dedupe_filters.append(ITPortalToolUsageEvent.external_event_id == external_event_id)
        if request_id:
            stable_dedupe_filters.append(ITPortalToolUsageEvent.request_id == request_id)

        dedupe_filters = []
        if generation_id:
            dedupe_filters.append(ITPortalToolUsageEvent.generation_id == generation_id)
        if external_event_id:
            dedupe_filters.append(ITPortalToolUsageEvent.external_event_id == external_event_id)
        if request_id:
            dedupe_filters.append(ITPortalToolUsageEvent.request_id == request_id)
        if fingerprint:
            dedupe_filters.append(ITPortalToolUsageEvent.fingerprint == fingerprint)

        if stable_dedupe_filters and credential:
            # Matched by credential (the real Kling account), not portal user_id: two
            # different portal logins (e.g. the actual user, then an admin session
            # re-scanning the same shared Kling account) must resolve to the same
            # row instead of each creating their own copy of the same task.
            usage_event = (
                db.query(ITPortalToolUsageEvent)
                .filter(
                    ITPortalToolUsageEvent.tool_id == tool.id,
                    ITPortalToolUsageEvent.credential_id == credential.id,
                    or_(*stable_dedupe_filters),
                )
                .order_by(ITPortalToolUsageEvent.created_at.desc())
                .first()
            )
            if usage_event:
                dedupe_match_reason = "stable_id_same_credential"

        if not usage_event and credential and is_kling_tool:
            # Kling gives one job a task id AND a work id. A history row often
            # carries only the work id while the click's event is keyed by the
            # task id (work id in its metadata), so the stable match above
            # missed and the job became two events - two cards under two
            # people, its credits counted twice (seen 2026-10-15..19: 178 of
            # 346 history-only cards duplicated a click under another owner).
            usage_event = _find_usage_event_by_kling_ids(
                db, tool_id=tool.id, credential_id=credential.id,
                ids=_kling_job_ids(generation_id, merged_metadata),
                around=historical_occurred_at,
            )
            if usage_event:
                dedupe_match_reason = "kling_linked_id_same_credential"

        if not usage_event and internal_generation_id:
            internal_query = (
                db.query(ITPortalToolUsageEvent)
                .filter(
                    ITPortalToolUsageEvent.tool_id == tool.id,
                    ITPortalToolUsageEvent.created_at >= datetime.utcnow() - timedelta(hours=6),
                )
            )
            if credential:
                internal_query = internal_query.filter(
                    or_(
                        ITPortalToolUsageEvent.credential_id == credential.id,
                        ITPortalToolUsageEvent.credential_id.is_(None),
                    )
                )
            internal_candidates = internal_query.order_by(ITPortalToolUsageEvent.created_at.desc()).limit(100).all()
            usage_event = next(
                (
                    candidate
                    for candidate in internal_candidates
                    if _usage_internal_generation_id(candidate.metadata_json) == internal_generation_id
                ),
                None,
            )
            if usage_event:
                dedupe_match_reason = "metadata_internal_generation_id"

        if not usage_event and dedupe_filters:
            # Same rationale as the stable_dedupe_filters match above: these fields
            # (generation_id/external_event_id/request_id/fingerprint) identify the
            # actual provider task, so they must match across portal users too.
            dedupe_query = (
                db.query(ITPortalToolUsageEvent)
                .filter(
                    ITPortalToolUsageEvent.tool_id == tool.id,
                    or_(*dedupe_filters),
                )
            )
            if credential:
                dedupe_query = dedupe_query.filter(
                    or_(
                        ITPortalToolUsageEvent.credential_id == credential.id,
                        ITPortalToolUsageEvent.credential_id.is_(None),
                    )
                )
            usage_event = dedupe_query.order_by(ITPortalToolUsageEvent.created_at.desc()).first()
            if usage_event:
                dedupe_match_reason = "stable_or_fingerprint_any_credential"
        elif not usage_event and normalized_event_type == "generate_click":
            # Only for a click carrying no ids at all. Without the
            # `not usage_event` guard this ran whenever an id match above had
            # already succeeded and replaced that match with this lookup's
            # (usually empty) result - so a click whose task id a teammate's
            # history scan had already recorded became a second event/card.
            duplicate_window_start = datetime.utcnow() - timedelta(seconds=8)
            duplicate_query = (
                db.query(ITPortalToolUsageEvent)
                .filter(
                    ITPortalToolUsageEvent.tool_id == tool.id,
                    ITPortalToolUsageEvent.user_id == current_user.id,
                    ITPortalToolUsageEvent.event_type == normalized_event_type,
                    ITPortalToolUsageEvent.created_at >= duplicate_window_start,
                )
            )
            if credential:
                duplicate_query = duplicate_query.filter(
                    or_(
                        ITPortalToolUsageEvent.credential_id == credential.id,
                        ITPortalToolUsageEvent.credential_id.is_(None),
                    )
                )
            if credits_burned is not None:
                duplicate_query = duplicate_query.filter(ITPortalToolUsageEvent.credits_burned == credits_burned)
            if expected_credits is not None:
                duplicate_query = duplicate_query.filter(ITPortalToolUsageEvent.expected_credits == expected_credits)
            if payload.model_label:
                duplicate_query = duplicate_query.filter(ITPortalToolUsageEvent.model_label == payload.model_label.strip())
            usage_event = duplicate_query.order_by(ITPortalToolUsageEvent.created_at.desc()).first()
            if usage_event:
                dedupe_match_reason = "generate_click_time_window"

    # Round 9 (SEC-B3-05): a match on the provider's ids alone could belong to
    # ANOTHER person - e.g. a replayed colleague's generation id - and the report
    # then overwrote that event's prompt, labels, task/client link and credential,
    # and could take its ownership. For another person's event:
    #   * reporter on the event's account, or the event has no account yet (a
    #     history scan recorded it first): the normal merge + ownership rules;
    #   * reporter on a DIFFERENT account: only recorded as a duplicate reporter;
    #   * reporter with no account (e.g. a history scan): only the lifecycle -
    #     status, an earlier event date, credits by the usual source ranking -
    #     never prompt, labels, task/client link, account or owner.
    other_persons_event = bool(usage_event) and usage_event.user_id != current_user.id
    full_merge_allowed = credential is not None and (
        usage_event is None or usage_event.credential_id is None or usage_event.credential_id == credential.id
    )
    foreign_match = other_persons_event and not full_merge_allowed and credential is not None
    lifecycle_only = other_persons_event and credential is None
    if usage_event and foreign_match:
        foreign_meta = dict(usage_event.metadata_json) if isinstance(usage_event.metadata_json, dict) else {}
        reporters = [item for item in list(foreign_meta.get("duplicateReporters") or []) if isinstance(item, dict)]
        reporter = {
            "userId": current_user.id,
            "credentialId": credential.id if credential else None,
            "reportedAt": _serialize_utc_datetime(datetime.utcnow()),
            "source": source,
            "generationId": generation_id,
            "requestId": request_id,
            "externalEventId": external_event_id,
            "foreignAccount": True,
        }
        key = (current_user.id, generation_id, request_id, external_event_id)
        if key not in {(i.get("userId"), i.get("generationId"), i.get("requestId"), i.get("externalEventId")) for i in reporters}:
            reporters.append(reporter)
        foreign_meta["duplicateReporters"] = reporters[-20:]
        foreign_meta["duplicateReporterCount"] = len(foreign_meta["duplicateReporters"])
        foreign_meta["lastDedupeDecision"] = {
            "decision": "ignored_foreign_reporter",
            "reason": dedupe_match_reason,
            "reporterUserId": current_user.id,
            "updatedAt": _serialize_utc_datetime(datetime.utcnow()),
        }
        usage_event.metadata_json = foreign_meta
        action_name = "tool_usage_duplicate_ignored"
    elif usage_event and lifecycle_only:
        lifecycle_meta = dict(usage_event.metadata_json) if isinstance(usage_event.metadata_json, dict) else {}
        reporters = [item for item in list(lifecycle_meta.get("duplicateReporters") or []) if isinstance(item, dict)]
        key = (current_user.id, generation_id, request_id, external_event_id)
        if key not in {(i.get("userId"), i.get("generationId"), i.get("requestId"), i.get("externalEventId")) for i in reporters}:
            reporters.append({
                "userId": current_user.id,
                "credentialId": None,
                "reportedAt": _serialize_utc_datetime(datetime.utcnow()),
                "source": source,
                "generationId": generation_id,
                "requestId": request_id,
                "externalEventId": external_event_id,
                "lifecycleOnly": True,
            })
        lifecycle_meta["duplicateReporters"] = reporters[-20:]
        lifecycle_meta["duplicateReporterCount"] = len(lifecycle_meta["duplicateReporters"])
        lifecycle_meta["crossUserDuplicate"] = True
        existing_credit_source = lifecycle_meta.get(KLING_BILLED_METADATA_KEY) or usage_event.source
        final_status = _choose_usage_status(usage_event.status, normalized_status)
        final_credits_burned = _choose_usage_credits_burned(
            usage_event.credits_burned, credits_burned, existing_credit_source, source,
            usage_event.confidence, confidence,
        )
        if is_ledger_confirmed(usage_event) and usage_event.credits_burned is not None:
            final_credits_burned = usage_event.credits_burned
        normalized_incoming_source = f"{source or ''}".strip().lower()
        if (
            normalized_incoming_source in KLING_BILLED_CREDIT_SOURCES
            and credits_burned is not None
            and final_credits_burned == credits_burned
        ):
            lifecycle_meta[KLING_BILLED_METADATA_KEY] = normalized_incoming_source
        # BUG-008 (round 10): the India-time day - a UTC .date() put 00:00-05:30 IST
        # generations on the previous day, and being "earlier" it overwrote the
        # extension's correct IST event_date.
        incoming_event_date = _ist_date(historical_occurred_at) if historical_occurred_at else parsed_event_date
        if incoming_event_date and (usage_event.event_date is None or incoming_event_date < usage_event.event_date):
            usage_event.event_date = incoming_event_date
        usage_event.status = final_status
        usage_event.credits_burned = final_credits_burned
        lifecycle_meta["lastDedupeDecision"] = {
            "decision": "lifecycle_only",
            "reason": dedupe_match_reason,
            "reporterUserId": current_user.id,
            "updatedAt": _serialize_utc_datetime(datetime.utcnow()),
        }
        usage_event.metadata_json = lifecycle_meta
        action_name = "tool_usage_updated"
    elif usage_event:
        if usage_event.user_id != current_user.id:
            existing_metadata = usage_event.metadata_json if isinstance(usage_event.metadata_json, dict) else {}
            duplicate_reporters = [
                item for item in list(existing_metadata.get("duplicateReporters") or [])
                if isinstance(item, dict)
            ]
            reporter = {
                "userId": current_user.id,
                "credentialId": credential.id if credential else None,
                "reportedAt": _serialize_utc_datetime(datetime.utcnow()),
                "source": source,
                "generationId": generation_id,
                "requestId": request_id,
                "externalEventId": external_event_id,
            }
            reporter_key = (
                reporter.get("userId"),
                reporter.get("generationId"),
                reporter.get("requestId"),
                reporter.get("externalEventId"),
            )
            existing_reporter_keys = {
                (
                    item.get("userId"),
                    item.get("generationId"),
                    item.get("requestId"),
                    item.get("externalEventId"),
                )
                for item in duplicate_reporters
            }
            if reporter_key not in existing_reporter_keys:
                duplicate_reporters.append(reporter)

            # A row can end up owned by whoever reported the task FIRST, which is
            # often an admin/shared-account background scan rather than the real
            # generating employee -- their own later report just merges in here as
            # a "duplicate reporter" that never counts toward their own totals
            # (Kling Report, Employee Summary, etc. all key off usage_event.user_id).
            # If the current owner looks like an admin/shared account and the new
            # reporter does not, hand ownership to the real employee -- the same
            # non-admin preference merge_duplicate_kling_usage_events.py already
            # applies when cleaning up historical duplicate rows.
            #
            # History scans never move ownership: they come from whoever's
            # browser listed the job, not who ran it. The reverse does: a
            # history scan can reach the server before the clicker's own
            # report (their tab learns the task id late), and the event it
            # created is owned by the viewer - the click is the real owner.
            previous_owner = db.query(User).filter(User.id == usage_event.user_id).first()
            incoming_is_history = (source or "") == KLING_HISTORY_DISCOVERY_SOURCE
            existing_is_history = (usage_event.source or "") == KLING_HISTORY_DISCOVERY_SOURCE
            if not incoming_is_history and (
                existing_is_history
                or (_is_admin_reporter(previous_owner) and not _is_admin_reporter(current_user))
            ):
                merged_metadata["reassignedFromUserId"] = usage_event.user_id
                merged_metadata["reassignedAt"] = _serialize_utc_datetime(datetime.utcnow())
                merged_metadata["reassignedReason"] = (
                    "history_scan_owner_replaced_by_click" if existing_is_history else "admin_owner_replaced"
                )
                usage_event.user_id = current_user.id

            merged_metadata["crossUserDuplicate"] = True
            merged_metadata["ownerUserId"] = usage_event.user_id
            merged_metadata["duplicateReporters"] = duplicate_reporters[-20:]
            merged_metadata["duplicateReporterCount"] = len(merged_metadata["duplicateReporters"])
        final_status = _choose_usage_status(usage_event.status, normalized_status)
        final_source = _choose_usage_source(usage_event.source, source)
        final_confidence = _choose_usage_confidence(usage_event.confidence, confidence)
        # The event's source label keeps the click's source (see
        # _usage_source_rank), so whether its credits came from Kling's own
        # billing is remembered in metadata - otherwise a later click-time
        # update would outrank the billed value again.
        existing_meta = usage_event.metadata_json if isinstance(usage_event.metadata_json, dict) else {}
        existing_credit_source = existing_meta.get(KLING_BILLED_METADATA_KEY) or usage_event.source
        final_credits_burned = _choose_usage_credits_burned(
            usage_event.credits_burned,
            credits_burned,
            existing_credit_source,
            source,
            usage_event.confidence,
            confidence,
        )
        normalized_incoming_source = f"{source or ''}".strip().lower()
        if (
            normalized_incoming_source in KLING_BILLED_CREDIT_SOURCES
            and credits_burned is not None
            and final_credits_burned == credits_burned
        ):
            merged_metadata[KLING_BILLED_METADATA_KEY] = normalized_incoming_source
        # Credits taken from Kling's own ledger (utils/kling_trade_credits.py)
        # are what Kling charged: no later click-time estimate replaces them.
        if is_ledger_confirmed(usage_event) and usage_event.credits_burned is not None:
            final_credits_burned = usage_event.credits_burned
        if final_status != normalized_status:
            merged_metadata["ignoredStatusUpdate"] = normalized_status
            merged_metadata["ignoredStatusReason"] = "older_lifecycle_stage"
        if credits_burned is not None and final_credits_burned != credits_burned:
            merged_metadata["ignoredCreditsUpdate"] = credits_burned
            merged_metadata["ignoredCreditsReason"] = "lower_confidence_or_older_source"
        usage_event.credential_id = credential.id if credential else usage_event.credential_id
        usage_event.event_type = normalized_event_type
        usage_event.status = final_status
        # event_date is what the usage-report export + daily aggregates filter on.
        # Anchor it to the EARLIEST known occurrence of this generation. A later
        # duplicate of the same clip (a re-fetch, a trade-history reconciliation,
        # a history rescan) must NEVER push event_date forward to its capture day
        # -- doing so is exactly what made July-16 generations leak into a July-22
        # export and inflate that day's credits. historical_occurred_at, when
        # present, is the true generation time and always wins.
        # BUG-008 (round 10): the India-time day - a UTC .date() put 00:00-05:30 IST
        # generations on the previous day, and being "earlier" it overwrote the
        # extension's correct IST event_date.
        incoming_event_date = _ist_date(historical_occurred_at) if historical_occurred_at else parsed_event_date
        if incoming_event_date and (usage_event.event_date is None or incoming_event_date < usage_event.event_date):
            usage_event.event_date = incoming_event_date
        usage_event.model_label = (payload.model_label or "").strip() or usage_event.model_label
        usage_event.duration_label = (payload.duration_label or "").strip() or usage_event.duration_label
        usage_event.resolution_label = (payload.resolution_label or "").strip() or usage_event.resolution_label
        usage_event.prompt_text = _normalize_prompt_text(payload.prompt_text) or usage_event.prompt_text
        usage_event.expected_credits = expected_credits if expected_credits is not None else usage_event.expected_credits
        usage_event.credits_before = credits_before if credits_before is not None else usage_event.credits_before
        usage_event.credits_after = credits_after if credits_after is not None else usage_event.credits_after
        usage_event.credits_burned = final_credits_burned
        usage_event.external_event_id = external_event_id or usage_event.external_event_id
        usage_event.generation_id = generation_id or usage_event.generation_id
        usage_event.request_id = request_id or usage_event.request_id
        usage_event.fingerprint = fingerprint or usage_event.fingerprint
        usage_event.source = final_source
        usage_event.schema_version = schema_version or usage_event.schema_version
        usage_event.confidence = final_confidence
        # Sticky, like ownership: only ever set from an event that actually
        # carries a validated task/client (organic live-capture from the
        # gate), never cleared by a later re-report/reconciliation pass that
        # naturally has no selection of its own - mirrors
        # providers/freepik/normalization.py's identical Task Mapping comment.
        if validated_task_id is not None:
            usage_event.linked_task_id = validated_task_id
            usage_event.linked_task_name = validated_task_name
        if validated_client_id is not None:
            usage_event.linked_client_id = validated_client_id
            usage_event.linked_client_name = validated_client_name
        if historical_occurred_at:
            # Dedupe (stable_dedupe_filters above) matches this row back to an
            # already-existing usage event, so we land here instead of the
            # create branch. created_at otherwise never gets corrected on
            # existing rows even after this fix ships — re-scanning history
            # would silently keep the original (wrong) discovery-time stamp.
            usage_event.created_at = historical_occurred_at
            # (event_date was already anchored to the earliest occurrence above,
            # with the IST day of historical_occurred_at taking precedence.)
        usage_event.metadata_json = _merge_usage_metadata(usage_event.metadata_json, merged_metadata)
        usage_event.metadata_json["lastDedupeDecision"] = {
            "decision": "update",
            "reason": dedupe_match_reason,
            "incomingEventId": int(payload.event_id or 0) or None,
            "incomingExternalEventId": external_event_id,
            "incomingGenerationId": generation_id,
            "incomingRequestId": request_id,
            "internalGenerationId": internal_generation_id,
            "updatedAt": _serialize_utc_datetime(datetime.utcnow()),
        }
        action_name = "tool_usage_updated"
    else:
        merged_metadata["lastDedupeDecision"] = {
            "decision": "create",
            "reason": dedupe_match_reason,
            "incomingEventId": int(payload.event_id or 0) or None,
            "incomingExternalEventId": external_event_id,
            "incomingGenerationId": generation_id,
            "incomingRequestId": request_id,
            "internalGenerationId": internal_generation_id,
            "createdAt": _serialize_utc_datetime(datetime.utcnow()),
        }
        event_owner_id = current_user.id
        if source == KLING_HISTORY_DISCOVERY_SOURCE and (tool.slug or "").strip().lower() in {"kling", "kling-ai", "klingai"}:
            # BUG-007 (round 10): a job seen only by a history scan was credited to whoever's
            # browser listed it. Credit the one person who starts jobs on this account (the
            # Credit Report's rule); otherwise keep the scanner but say the owner is unknown.
            # A later click for the same job still takes it over (the dedupe path above).
            starter, owner_reason = _kling_history_owner(
                db, tool_id=tool.id, credential_id=credential.id if credential else None,
                at=historical_occurred_at or datetime.utcnow())
            merged_metadata["discoveredByUserId"] = current_user.id
            if starter is not None:
                event_owner_id = starter
                merged_metadata["ownerSource"] = "sole_account_starter"
            else:
                merged_metadata["ownerUncertain"] = True
                merged_metadata["ownerUncertainReason"] = owner_reason  # round 11 (e.g. history_cap)
        usage_event = ITPortalToolUsageEvent(
            tool_id=tool.id,
            credential_id=credential.id if credential else None,
            user_id=event_owner_id,
            event_type=normalized_event_type,
            # For history-discovered events, key event_date off the real
            # generation time (historical_occurred_at) so it matches created_at;
            # otherwise the discovery day would misattribute credits to the wrong
            # date in the usage-report export and daily aggregates.
            # BUG-008 (round 10): India-time days, like the extension's own event_date.
            event_date=parsed_event_date
            or _ist_date(historical_occurred_at or datetime.utcnow()),
            status=normalized_status,
            model_label=(payload.model_label or "").strip() or None,
            duration_label=(payload.duration_label or "").strip() or None,
            resolution_label=(payload.resolution_label or "").strip() or None,
            prompt_text=_normalize_prompt_text(payload.prompt_text),
            expected_credits=expected_credits,
            credits_before=credits_before,
            credits_after=credits_after,
            credits_burned=credits_burned,
            external_event_id=external_event_id,
            generation_id=generation_id,
            request_id=request_id,
            fingerprint=fingerprint,
            source=source,
            schema_version=schema_version,
            confidence=confidence,
            linked_task_id=validated_task_id,
            linked_task_name=validated_task_name,
            linked_client_id=validated_client_id,
            linked_client_name=validated_client_name,
            metadata_json=merged_metadata,
            **({"created_at": historical_occurred_at} if historical_occurred_at else {}),
        )
        db.add(usage_event)

    db.flush()
    generation_record_sync = None
    if (tool.slug or "").strip().lower() in {"kling", "kling-ai", "klingai"}:
        generation_record_sync = sync_generation_record_from_usage_event(
            db,
            usage_event,
            logger=LOGGER,
        )
    _add_audit(
        db,
        actor_id=current_user.id,
        action=action_name,
        tool_id=tool.id,
        credential_id=credential.id if credential else None,
        target_user_id=current_user.id,
        details={
            "eventType": usage_event.event_type,
            "status": usage_event.status,
            "expectedCredits": expected_credits,
            "creditsBurned": credits_burned,
            "hostname": _normalize_hostname(payload.hostname or payload.page_url),
            "source": source,
            "generationId": generation_id,
            "requestId": request_id,
            "fingerprint": fingerprint,
            "eventId": usage_event.id,
            "decision": {"tool_usage_updated": "update", "tool_usage_duplicate_ignored": "duplicate_ignored"}.get(action_name, "create"),
            "dedupeMatchReason": dedupe_match_reason,
            "internalGenerationId": internal_generation_id,
            "generationRecordSync": generation_record_sync.to_dict() if generation_record_sync else None,
        },
    )
    db.commit()
    db.refresh(usage_event)

    decision = {"tool_usage_updated": "update", "tool_usage_duplicate_ignored": "duplicate_ignored"}.get(action_name, "create")
    if action_name == "tool_usage_duplicate_ignored":
        # Another person's event on another account: the reporter only gets its id.
        event_out = {"id": usage_event.id, "toolId": usage_event.tool_id, "eventType": usage_event.event_type,
                     "status": usage_event.status}
    else:
        event_out = _usage_event_to_safe_dict(usage_event)
    return {
        "success": True,
        "event": event_out,
        "dedupeDecision": {
            "decision": decision,
            "reason": dedupe_match_reason,
            "eventId": usage_event.id,
            "internalGenerationId": internal_generation_id,
        },
    }


@router.post("/extension/otp-baseline", dependencies=[Depends(require_extension_caller)])
async def get_extension_otp_baseline(
    payload: OtpRequestPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    # DB work runs in the threadpool, never on the event loop (BUG-003 / CHK-004).
    _tool, mailbox_entry = await run_in_threadpool(_resolve_extension_otp_mailbox, db, payload, current_user)

    app_password = decrypt_secret(mailbox_entry.get("app_password_encrypted"))
    if not app_password:
        raise HTTPException(status_code=500, detail="Mailbox app password could not be decrypted")

    # Everything this endpoint needs from the database has been read. Hand the
    # connection back before the IMAP round-trip rather than holding it idle
    # for the duration - under NullPool (the hosted pooler path, see
    # database_config.py) a held connection is a real Postgres connection, and
    # a handful of concurrent OTP fetches parked on Gmail can starve request
    # traffic. Closing here is safe: the yield-dependency closes again on the
    # way out, which is a no-op, and a Session is reusable after close() if
    # anything below ever needs it.
    db.close()

    try:
        latest_uid = await run_imap(
            latest_otp_uid_from_gmail,
            mailbox_entry["email_address"],
            app_password,
            mailbox_entry.get("otp_sender_filter"),
            mailbox_entry.get("otp_subject_pattern"),
            OTP_EMAIL_MAX_AGE_SEC,
        )
    except MailboxBusy as exc:
        raise _mailbox_busy() from exc
    except imaplib.IMAP4.error as exc:
        if is_too_many_connections(exc):
            raise _mailbox_busy() from exc
        raise HTTPException(
            status_code=502,
            detail=f"Mailbox login failed for {mailbox_entry['email_address']}. Update the Gmail app password or enable IMAP. ({exc})",
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Mailbox baseline fetch failed: {exc}") from exc

    return {"success": True, "latestUid": latest_uid}


def _mailbox_busy() -> HTTPException:
    """Round 11 (CHK-R11-A-01): too many sign-ins on this mailbox at once (ours or Gmail's own
    limit) - a retry, not 'update the app password'."""
    return HTTPException(status_code=503, detail="The sign-in mailbox is busy with other launches. Try again in a few seconds.",
                         headers={"Retry-After": "5"})


@router.post("/extension/otp", dependencies=[Depends(require_extension_caller)])
async def get_extension_otp(
    payload: OtpRequestPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    extension_ticket = (payload.extension_ticket or "").strip()
    # DB work runs in the threadpool, never on the event loop (BUG-003 / CHK-004).
    tool, mailbox_entry = await run_in_threadpool(_resolve_extension_otp_mailbox, db, payload, current_user)

    # BUG-010 (round 10): the one-time guard lives in the database (all workers, survives
    # restarts). Quick check here; the atomic claim happens once the code is found.
    if await run_in_threadpool(ticket_used, db, "otp", extension_ticket):
        raise HTTPException(
            status_code=409,
            detail="OTP already fetched for this launch session. Launch the tool again from the dashboard.",
        )

    app_password = decrypt_secret(mailbox_entry.get("app_password_encrypted"))
    if not app_password:
        raise HTTPException(status_code=500, detail="Mailbox app password could not be decrypted")

    otp = None
    last_fetch_error = None
    canonical_tool_slug = _canonical_tool_slug(tool.slug or payload.tool_slug or "")
    otp_not_before_dt = None
    if payload.otp_not_before_epoch_ms:
        # Was 1000ms for Higgsfield vs 5000ms for every other tool (same
        # unexplained special-case, same commit, as OTP_HIGGSFIELD_MAX_WAIT_SEC
        # above) - a smaller skew tolerance makes the "is this OTP email too
        # old" cutoff stricter, so any clock skew between this server and the
        # extension's browser clock could reject a genuinely fresh OTP purely
        # on timing. No reason found for Higgsfield needing tighter tolerance
        # than everything else; matches the other tools' skew now.
        skew_ms = 5000
        otp_not_before_dt = datetime.fromtimestamp(
            max(0, payload.otp_not_before_epoch_ms - skew_ms) / 1000,
            tz=timezone.utc,
        )
    # A code for this launch can only arrive after the launch. Without this
    # floor a tool whose script sends no start time (ChatGPT) took the newest
    # code in the inbox - on a shared login, often an earlier person's
    # already-used one. The ticket's iat is server time; 10s of slack.
    # Round 11 (BUG-R11-B3-07): the ticket is decoded ONCE, before the poll - re-decoding it after
    # an up-to-60 s poll turned a ticket that expired meanwhile into a 410 and threw the found code away.
    launch_ticket = _decode_ticket(extension_ticket)
    launch_iat = int(launch_ticket.get("iat") or 0)
    if launch_iat:
        launch_floor_dt = datetime.fromtimestamp(max(0, launch_iat - 10), tz=timezone.utc)
        otp_not_before_dt = max(otp_not_before_dt, launch_floor_dt) if otp_not_before_dt else launch_floor_dt

    otp_poll_timeout_sec = (
        OTP_HIGGSFIELD_MAX_WAIT_SEC
        if canonical_tool_slug == "higgsfield"
        else OTP_MAX_WAIT_SEC
    )
    # Release the connection for the length of the OTP poll - this one blocks
    # for up to otp_poll_timeout_sec waiting on an email to arrive, which is
    # the longest a request in this codebase ever holds a session. The audit
    # write further down re-acquires transparently; SQLAlchemy begins a new
    # transaction the next time the Session is touched.
    tool_id = tool.id
    db.close()

    try:
        otp = await run_imap(
            fetch_otp_from_gmail,
            mailbox_entry["email_address"],
            app_password,
            mailbox_entry.get("otp_regex") or DEFAULT_OTP_REGEX,
            mailbox_entry.get("otp_sender_filter"),
            mailbox_entry.get("otp_subject_pattern"),
            OTP_EMAIL_MAX_AGE_SEC,
            OTP_EMAIL_SCAN_LIMIT,
            otp_poll_timeout_sec,
            OTP_CODE_POLL_INTERVAL_SEC,
            otp_not_before_dt,
            payload.otp_after_uid,
            otp_recipient=mailbox_entry.get("otp_recipient"),
        )
        last_fetch_error = None
    except MailboxBusy as exc:
        raise _mailbox_busy() from exc
    except imaplib.IMAP4.error as exc:
        if is_too_many_connections(exc):
            raise _mailbox_busy() from exc
        raise HTTPException(
            status_code=502,
            detail=f"Mailbox login failed for {mailbox_entry['email_address']}. Update the Gmail app password or enable IMAP. ({exc})",
        ) from exc
    except Exception as exc:
        last_fetch_error = exc
        otp = None

    if not otp:
        if last_fetch_error is not None:
            raise HTTPException(
                status_code=502,
                detail=f"Mailbox fetch failed: {last_fetch_error}",
            )
        raise HTTPException(
            status_code=408,
            detail=(
                "OTP email did not arrive within the timeout window. "
                f"afterUid={payload.otp_after_uid or ''}; "
                f"notBeforeMs={payload.otp_not_before_epoch_ms or ''}; "
                "check backend [OTP IMAP] logs for matched/newer UID counts."
            ),
        )

    otp_exp = int(launch_ticket.get("exp") or 0) or None
    if not await run_in_threadpool(claim_ticket, db, "otp", extension_ticket, user_id=current_user.id, exp_epoch=otp_exp):
        # Another request with this ticket (any worker) got the code first.
        raise HTTPException(
            status_code=409,
            detail="OTP already fetched for this launch session. Launch the tool again from the dashboard.",
        )

    def _record_otp_audit():
        _add_audit(
            db,
            actor_id=current_user.id,
            # Captured before db.close() above - `tool` is detached by now, so read
            # the plain int rather than touching the instance again.
            tool_id=tool_id,
            action="extension_otp_fetched",
            details={
                "hostname": _normalize_hostname(payload.hostname or payload.page_url),
                "mailbox": mailbox_entry["email_address"],
            },
        )
        db.commit()

    await run_in_threadpool(_record_otp_audit)

    return {"success": True, "otp": otp}


@router.post("/extension/auth-link", dependencies=[Depends(require_extension_caller)])
async def get_extension_auth_link(
    payload: OtpRequestPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    # DB work runs in the threadpool, never on the event loop (BUG-003 / CHK-004).
    tool = await run_in_threadpool(_find_extension_tool, db, payload)
    if not tool:
        raise HTTPException(status_code=404, detail="No matching tool found for this page")
    if not _tool_uses_extension_autofill(tool):
        raise HTTPException(status_code=400, detail="Tool is not configured for extension auto-fill")

    extension_ticket = (payload.extension_ticket or "").strip()
    if not extension_ticket:
        raise _extension_ticket_error()

    ticket_payload = _decode_ticket(extension_ticket)
    if ticket_payload.get("kind") != "extension_autofill":
        raise _extension_ticket_error()
    if int(ticket_payload.get("userId") or 0) != current_user.id:
        raise _extension_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _extension_ticket_error()

    if await run_in_threadpool(ticket_used, db, "auth_link", extension_ticket):  # BUG-010 (round 10)
        raise HTTPException(
            status_code=409,
            detail="Auth link already fetched for this launch session. Launch the tool again from the dashboard.",
        )

    def _load_auth_link_mailbox():
        _ensure_seat_and_assignment(db, tool, current_user)  # round 9 (SEC-B3-01)
        credential = _resolve_tool_credential(db, tool.id, current_user.id)
        effective_credential = _effective_credential_for_mailbox_lookup(
            db,
            credential,
            canonical_tool_slug=_canonical_tool_slug_for_tool(tool),
        )
        email = decrypt_secret(effective_credential.login_identifier_encrypted) if effective_credential else ""
        return email, db.query(ITPortalToolMailbox).filter(ITPortalToolMailbox.tool_id == tool.id).first()

    credential_email, mailbox = await run_in_threadpool(_load_auth_link_mailbox)
    mailbox_entry = _select_matching_mailbox_entry(tool, mailbox, credential_email=credential_email)
    # Round 9 (SEC-B1-06): match the recipient the way the OTP fetch does (only for
    # tools whose defaults ask for it) and only accept mail sent after this launch.
    auth_link_recipient = _apply_otp_tool_defaults(
        mailbox_entry, _canonical_tool_slug_for_tool(tool), credential_email).get("otp_recipient")
    launch_iat = int(ticket_payload.get("iat") or 0)
    auth_link_not_before = datetime.fromtimestamp(launch_iat - 10, tz=timezone.utc) if launch_iat else None

    app_password = decrypt_secret(mailbox_entry.get("app_password_encrypted"))
    if not app_password:
        raise HTTPException(status_code=500, detail="Mailbox app password could not be decrypted")

    auth_link = None
    last_fetch_error = None
    # Release the connection for the length of the auth-link poll, same as the
    # OTP endpoints above: the poll waits up to AUTH_LINK_MAX_WAIT_SEC for the email,
    # so a single call could park a session for the better part of a minute while
    # doing no SQL at all.
    # Under NullPool (the hosted pooler path, see database_config.py) that is a
    # real Postgres connection per in-flight launch, and the extension fires
    # this for every employee starting a tool - enough concurrent launches and
    # request traffic starves behind them until the process is restarted.
    # The audit write below re-acquires transparently; SQLAlchemy begins a new
    # transaction the next time the Session is touched.
    tool_id = tool.id
    db.close()
    # Round 11 (SEC-R11-B1-05): ONE mailbox session polls for the whole wait (it used to log in
    # again on each of up to 12 attempts and download every email since yesterday each time).
    try:
        auth_link = await run_imap(
            fetch_auth_link_from_gmail,
            mailbox_entry["email_address"],
            app_password,
            mailbox_entry.get("auth_link_pattern"),
            mailbox_entry.get("auth_link_host"),
            mailbox_entry.get("otp_sender_filter"),
            mailbox_entry.get("otp_subject_pattern"),
            AUTH_LINK_EMAIL_MAX_AGE_SEC,
            auth_link_recipient,
            auth_link_not_before,
            poll_timeout_seconds=max(0, AUTH_LINK_MAX_WAIT_SEC - OTP_POLL_INTERVAL_SEC),
            poll_interval_seconds=OTP_POLL_INTERVAL_SEC,
        )
        last_fetch_error = None
    except MailboxBusy as exc:
        raise _mailbox_busy() from exc
    except imaplib.IMAP4.error as exc:
        if is_too_many_connections(exc):
            raise _mailbox_busy() from exc
        raise HTTPException(
            status_code=502,
            detail=f"Mailbox login failed for {mailbox_entry['email_address']}. Update the Gmail app password or enable IMAP. ({exc})",
        ) from exc
    except Exception as exc:
        last_fetch_error = exc
        auth_link = None

    if not auth_link:
        if last_fetch_error is not None:
            raise HTTPException(
                status_code=502,
                detail=f"Mailbox fetch failed: {last_fetch_error}",
            )
        raise HTTPException(
            status_code=408,
            detail="Auth link email did not arrive within the timeout window. Check the mailbox filters and try again.",
        )

    link_exp = int(ticket_payload.get("exp") or 0) or None
    if not await run_in_threadpool(claim_ticket, db, "auth_link", extension_ticket,
                                   user_id=current_user.id, exp_epoch=link_exp):
        raise HTTPException(
            status_code=409,
            detail="Auth link already fetched for this launch session. Launch the tool again from the dashboard.",
        )

    def _record_auth_link_audit():
        _add_audit(
            db,
            actor_id=current_user.id,
            action="extension_auth_link_fetched",
            # Captured before db.close() above - `tool` is detached by now, so read
            # the plain int rather than touching the instance again.
            tool_id=tool_id,
            details={
                "hostname": _normalize_hostname(payload.hostname or payload.page_url),
                "mailbox": mailbox_entry["email_address"],
            },
        )
        db.commit()

    await run_in_threadpool(_record_auth_link_audit)

    return {"success": True, "authLink": auth_link}


@router.post("/extension/totp", dependencies=[Depends(require_extension_caller)])
def get_extension_totp(
    payload: OtpRequestPayload,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = _find_extension_tool(db, payload)
    if not tool:
        raise HTTPException(status_code=404, detail="No matching tool found for this page")
    if not _tool_uses_extension_autofill(tool):
        raise HTTPException(status_code=400, detail="Tool is not configured for extension auto-fill")

    extension_ticket = (payload.extension_ticket or "").strip()
    if not extension_ticket:
        raise _extension_ticket_error()

    ticket_payload = _decode_ticket(extension_ticket)
    if ticket_payload.get("kind") != "extension_autofill":
        raise _extension_ticket_error()
    if int(ticket_payload.get("userId") or 0) != current_user.id:
        raise _extension_ticket_error()
    if int(ticket_payload.get("toolId") or 0) != tool.id:
        raise _extension_ticket_error()

    credential = _resolve_tool_credential(db, tool.id, current_user.id)
    if not credential:
        raise HTTPException(status_code=403, detail="You are not assigned to this tool.")
    _ensure_seat_and_assignment(db, tool, current_user)  # round 9 (SEC-B3-01): seat holder too

    totp_tool = tool
    totp_credential = credential
    encrypted_totp_secret = credential.totp_secret_encrypted
    if not encrypted_totp_secret:
        fallback_tool, fallback_credential = _resolve_chatgpt_totp_fallback(
            db,
            tool=tool,
            credential=credential,
            user_id=current_user.id,
        )
        if fallback_tool and fallback_credential:
            totp_tool = fallback_tool
            totp_credential = fallback_credential
            encrypted_totp_secret = fallback_credential.totp_secret_encrypted

    if not encrypted_totp_secret:
        raise HTTPException(
            status_code=404,
            detail=f"No TOTP secret configured for tool '{tool.name}'. Ask an admin to add it in the dashboard.",
        )

    raw_totp_secret = decrypt_secret(encrypted_totp_secret)
    if not raw_totp_secret:
        raise HTTPException(status_code=500, detail="TOTP secret could not be decrypted")

    try:
        totp_config = parse_totp_config(raw_totp_secret)
        otp, expires_in_sec = generate_totp_code(totp_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Stored TOTP configuration is invalid: {exc}") from exc

    _add_audit(
        db,
        actor_id=current_user.id,
        action="extension_totp_generated",
        tool_id=tool.id,
        credential_id=totp_credential.id,
        target_user_id=totp_credential.user_id,
        details={
            "hostname": _normalize_hostname(payload.hostname or payload.page_url),
            "credentialScope": totp_credential.scope,
            "expiresInSec": expires_in_sec,
            "totpSourceToolSlug": totp_tool.slug,
            "totpSourceToolName": totp_tool.name,
        },
    )
    db.commit()

    return {"success": True, "otp": otp, "expiresInSec": expires_in_sec}


@router.get("/tools/{tool_id}/credentials")
def list_credentials(
    tool_id: int,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id).first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")
    credentials = (
        db.query(ITPortalToolCredential)
        .filter(ITPortalToolCredential.tool_id == tool_id)
        .order_by(ITPortalToolCredential.scope.asc(), ITPortalToolCredential.updated_at.desc())
        .all()
    )
    serialized_credentials = [_serialize_credential_summary(item) for item in credentials]

    canonical_tool_slug = _canonical_tool_slug_for_tool(tool)
    if _tool_supports_shared_company_credential_assignments(canonical_tool_slug):
        company_credential_ids = {
            credential.id
            for credential in credentials
            if credential.scope == "company"
        }
        latest_user_records = _latest_user_credential_records_for_tool(db, tool_id)
        assigned_user_ids = sorted({
            user_id
            for user_id, row in latest_user_records.items()
            if row.is_active and row.linked_credential_id in company_credential_ids
        })
        users_by_id = {}
        if assigned_user_ids:
            users_by_id = {
                user.id: user
                for user in db.query(User).options(defer(User.avatar))
                .filter(User.id.in_(assigned_user_ids), User.is_deleted == False)
                .all()
            }

        assignments_by_credential_id: dict[int, list[dict]] = {}
        for user_id, row in latest_user_records.items():
            linked_credential_id = row.linked_credential_id
            if not row.is_active or linked_credential_id not in company_credential_ids:
                continue
            user = users_by_id.get(user_id)
            if not user:
                continue
            assignments_by_credential_id.setdefault(linked_credential_id, []).append(
                {
                    "id": user.id,
                    "name": user.name,
                    "email": user.email,
                }
            )

        for item in serialized_credentials:
            assigned_users = assignments_by_credential_id.get(item["id"], [])
            item["assignedUsers"] = sorted(
                assigned_users,
                key=lambda user: f"{user.get('name') or ''} {user.get('email') or ''}".strip().lower(),
            )
            item["assignedUserIds"] = [user["id"] for user in item["assignedUsers"]]

    return {"success": True, "credentials": serialized_credentials}


@router.post("/tools/{tool_id}/credentials")
def upsert_credential(
    tool_id: int,
    payload: CredentialUpsertPayload,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id).first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")
    canonical_tool_slug = _canonical_tool_slug_for_tool(tool)
    scope = _validate_scope(payload)
    login_method = _normalize_credential_login_method(canonical_tool_slug, payload.login_method)

    if scope == "user":
        user = db.query(User).filter(User.id == payload.user_id, User.is_deleted == False).first()
        if not user:
            raise HTTPException(status_code=404, detail="Target user not found")
    elif payload.linked_credential_id:
        raise HTTPException(status_code=400, detail="Only user credentials can link to a saved company credential")

    if payload.assigned_user_ids is not None and (
        scope != "company"
        or not _tool_supports_shared_company_credential_assignments(canonical_tool_slug)
    ):
        raise HTTPException(status_code=400, detail="User assignment lists are only supported for shared company credentials")

    linked_credential = None
    if payload.linked_credential_id:
        linked_credential = (
            db.query(ITPortalToolCredential)
            .filter(
                ITPortalToolCredential.id == payload.linked_credential_id,
                ITPortalToolCredential.tool_id == tool_id,
                ITPortalToolCredential.scope == "company",
                ITPortalToolCredential.is_active == True,
            )
            .first()
        )
        if not linked_credential:
            raise HTTPException(status_code=404, detail="Linked shared credential not found")

    creating_new_shared_company_credential = (
        scope == "company"
        and _tool_supports_shared_company_credential_assignments(canonical_tool_slug)
        and not payload.credential_id
        and payload.create_new
    )
    if creating_new_shared_company_credential:
        has_login_identifier = bool((payload.login_identifier or "").strip())
        has_password = bool((payload.password or "").strip())
        if not has_login_identifier or (
            not has_password and not _credential_password_is_optional(canonical_tool_slug, login_method)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "New shared Claude credentials require the sign-in email address."
                    if canonical_tool_slug == "claude"
                    else "New shared Google-login credentials require the Google email address."
                    if canonical_tool_slug in {"behance", "chatgpt", "enhancor", "freepik", "genspark", "heygen", "kling", "kling-ai", "klingai", "pinterest", "suno", "epidemic-sound", "splice"} and login_method == "google"
                    else "New shared company credentials require both username/email and password"
                ),
            )

    credential = None
    if payload.credential_id:
        credential = (
            db.query(ITPortalToolCredential)
            .filter(
                ITPortalToolCredential.id == payload.credential_id,
                ITPortalToolCredential.tool_id == tool_id,
            )
            .first()
        )
        if not credential:
            raise HTTPException(status_code=404, detail="Credential not found")
        if credential.scope != scope:
            raise HTTPException(status_code=400, detail="Credential scope does not match this update")
        if scope == "user" and credential.user_id != payload.user_id:
            raise HTTPException(status_code=400, detail="Credential user does not match this update")
    elif not (scope == "company" and _tool_supports_shared_company_credential_assignments(canonical_tool_slug) and payload.create_new):
        credential = (
            db.query(ITPortalToolCredential)
            .filter(
                ITPortalToolCredential.tool_id == tool_id,
                ITPortalToolCredential.scope == scope,
                ITPortalToolCredential.user_id == (payload.user_id if scope == "user" else None),
            )
            .order_by(ITPortalToolCredential.created_at.desc())
            .first()
        )

    created = credential is None
    if credential is None:
        credential = ITPortalToolCredential(
            tool_id=tool_id,
            scope=scope,
            user_id=payload.user_id if scope == "user" else None,
            created_by=current_user.id,
        )
        db.add(credential)

    effective_linked_credential = linked_credential
    if scope == "user" and not effective_linked_credential and _payload_has_credential_content(payload):
        source_credential = _resolve_linked_company_credential(
            db,
            credential,
            canonical_tool_slug=canonical_tool_slug,
        ) or credential
        effective_linked_credential = _ensure_reusable_company_credential(
            db,
            tool_id=tool_id,
            canonical_tool_slug=canonical_tool_slug,
            payload=payload,
            actor_id=current_user.id,
            target_user_id=payload.user_id,
            source_credential=source_credential,
        )

    renewal_config_before = None
    if scope == "user" and effective_linked_credential:
        credential.login_method = _normalize_credential_login_method(
            canonical_tool_slug,
            effective_linked_credential.login_method,
        )
        credential.login_identifier_encrypted = None
        credential.password_encrypted = None
        credential.backup_codes_encrypted = None
        credential.totp_secret_encrypted = None
        credential.api_key_encrypted = None
        credential.notes = None
        credential.renewal_date = None
        # Tool Renew configuration belongs to the company account being
        # linked to, not to this per-user pointer row -- reset to defaults
        # rather than carrying a stale copy.
        credential.credit_enabled = False
        credential.renewal_type = DEFAULT_RENEWAL_TYPE
        credential.auto_renew = False
        credential.credit_reset = CREDIT_RESET_CYCLE
        credential.purchase_date = None
        credential.tool_cost = None
    else:
        # A brand-new credential always gets the (possibly defaulted)
        # normalized method. An existing one only has it overwritten when the
        # caller actually sent login_method - otherwise a partial update that
        # only touches one field (e.g. AdminToolRenewalsTab.jsx saving just a
        # renewal date, with no login_method in its payload) would silently
        # reset a Google-login credential back to "email_password".
        if created or payload.login_method is not None:
            credential.login_method = login_method
        if payload.login_identifier is not None:
            normalized_login_identifier = (payload.login_identifier or "").strip()
            credential.login_identifier_encrypted = (
                encrypt_secret(normalized_login_identifier)
                if normalized_login_identifier
                else None
            )
        if payload.password is not None:
            credential.password_encrypted = (
                encrypt_secret(payload.password)
                if payload.password
                else None
            )
        if payload.backup_codes is not None:
            backup_codes = _normalize_backup_codes(payload.backup_codes)
            credential.backup_codes_encrypted = (
                encrypt_secret(json.dumps(backup_codes))
                if backup_codes
                else None
            )
        if payload.totp_secret is not None:
            normalized_totp_secret = _normalize_totp_secret(payload.totp_secret)
            credential.totp_secret_encrypted = (
                encrypt_secret(normalized_totp_secret)
                if normalized_totp_secret
                else None
            )
        if payload.api_key is not None:
            normalized_api_key = (payload.api_key or "").strip()
            credential.api_key_encrypted = (
                encrypt_secret(normalized_api_key)
                if normalized_api_key
                else None
            )
        if payload.notes is not None:
            credential.notes = payload.notes.strip() or None
        # Snapshot before mutating so the audit entry below can record
        # old -> new for exactly the fields this feature is required to be
        # auditable for (requirement 16: credits, cost, renewal type,
        # purchase date, auto-renew).
        renewal_config_before = _renewal_config_snapshot(credential)
        if payload.renewal_date is not None:
            credential.renewal_date = _parse_optional_date(payload.renewal_date)
        if payload.credit_enabled is not None:
            credential.credit_enabled = payload.credit_enabled
        if payload.renewal_type is not None:
            if not is_valid_renewal_type(payload.renewal_type):
                raise HTTPException(status_code=400, detail=f"renewal_type must be one of {', '.join(RENEWAL_TYPES)}")
            credential.renewal_type = normalize_renewal_type(payload.renewal_type)
        if payload.auto_renew is not None:
            credential.auto_renew = payload.auto_renew
        if payload.credit_reset is not None:
            if not is_valid_credit_reset(payload.credit_reset):
                raise HTTPException(status_code=400, detail=f"credit_reset must be one of {', '.join(CREDIT_RESETS)}")
            credential.credit_reset = normalize_credit_reset(payload.credit_reset)
        if payload.purchase_date is not None:
            credential.purchase_date = _parse_optional_date(payload.purchase_date, field_label="purchase date")
        if payload.tool_cost is not None:
            if payload.tool_cost < 0:
                raise HTTPException(status_code=400, detail="tool_cost must be 0 or greater")
            credential.tool_cost = payload.tool_cost
        _apply_plan_rules(credential)
    if scope == "user":
        credential.linked_credential_id = effective_linked_credential.id if effective_linked_credential else None
    else:
        credential.linked_credential_id = None
    credential.is_active = payload.is_active
    credential.updated_by = current_user.id
    credential.updated_at = datetime.utcnow()

    db.flush()
    if scope == "company" and _tool_supports_shared_company_credential_assignments(canonical_tool_slug) and payload.assigned_user_ids is not None:
        _apply_shared_credential_assignments(
            db,
            tool_id=tool_id,
            credential=credential,
            assigned_user_ids=payload.assigned_user_ids,
            actor_id=current_user.id,
        )
    audit_details = {
        "scope": scope,
        "linkedCredentialId": credential.linked_credential_id,
        "assignedUserCount": len(payload.assigned_user_ids or []),
    }
    if renewal_config_before is not None:
        renewal_config_after = _renewal_config_snapshot(credential)
        if renewal_config_after != renewal_config_before:
            audit_details["renewalConfig"] = {"before": renewal_config_before, "after": renewal_config_after}
    _add_audit(
        db,
        actor_id=current_user.id,
        action="credential_created" if created else "credential_updated",
        tool_id=tool_id,
        credential_id=credential.id,
        target_user_id=credential.user_id,
        details=audit_details,
    )
    db.commit()
    db.refresh(credential)
    serialized = _serialize_credential_summary(credential)
    if credential.scope == "company":
        _attach_tool_renew_fields(db, credential, serialized)
    return {"success": True, "credential": serialized}


@router.delete("/tools/{tool_id}/credentials/{credential_id}")
def delete_credential(
    tool_id: int,
    credential_id: int,
    current_user: User = Depends(require_admin_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id).first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")

    credential = (
        db.query(ITPortalToolCredential)
        .filter(
            ITPortalToolCredential.id == credential_id,
            ITPortalToolCredential.tool_id == tool_id,
        )
        .first()
    )
    if not credential:
        raise HTTPException(status_code=404, detail="Credential not found")

    if not credential.is_active:
        return {"success": True}

    now = datetime.utcnow()
    deactivated_link_count = 0

    if credential.scope == "company":
        linked_user_rows = (
            db.query(ITPortalToolCredential)
            .filter(
                ITPortalToolCredential.tool_id == tool_id,
                ITPortalToolCredential.scope == "user",
                ITPortalToolCredential.linked_credential_id == credential.id,
                ITPortalToolCredential.is_active == True,
            )
            .all()
        )
        for row in linked_user_rows:
            row.is_active = False
            row.updated_by = current_user.id
            row.updated_at = now
        deactivated_link_count = len(linked_user_rows)

    credential.is_active = False
    credential.updated_by = current_user.id
    credential.updated_at = now

    _add_audit(
        db,
        actor_id=current_user.id,
        action="credential_deleted",
        tool_id=tool_id,
        credential_id=credential.id,
        target_user_id=credential.user_id,
        details={
            "scope": credential.scope,
            "deactivatedLinkedUserCount": deactivated_link_count,
        },
    )
    db.commit()
    return {"success": True}


@router.post("/tools/{tool_id}/launch")
def launch_tool(
    tool_id: int,
    request: Request,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    # Row lock: two users clicking Launch on a single-seat tool at the same
    # instant must not both win the lock - the second request's SELECT blocks
    # here until the first request's transaction commits (or rolls back),
    # then re-reads the now-updated row.
    # PERF-007 (round 10): only single-seat tools need that lock. Every other launch
    # held a FOR UPDATE on the tool row through decryption and the audit insert, so
    # simultaneous launches of a shared tool queued behind each other.
    tool = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True)
        .first()
    )
    if tool and tool.single_seat:
        tool = (
            db.query(ITPortalTool)
            .filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True)
            .populate_existing()
            .with_for_update()
            .first()
        )
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")

    credential = _resolve_tool_credential(db, tool.id, current_user.id)
    if not credential:
        raise HTTPException(status_code=403, detail="You are not assigned to this tool.")

    if tool.single_seat:
        holder_id = _single_seat_lock_holder_id(tool)
        if holder_id and holder_id != current_user.id:
            holder = db.query(User).filter(User.id == holder_id).first()
            holder_label = (holder.name or holder.email) if holder else "another user"
            holder_contact = f" ({holder.email})" if holder and holder.email else ""
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{tool.name} is currently in use by {holder_label}{holder_contact}. "
                    "Ask them to close it, or wait until they're done."
                ),
            )
        tool.active_session_user_id = current_user.id
        tool.active_session_started_at = datetime.utcnow()
        tool.active_session_heartbeat_at = None

    revealed = None
    canonical_tool_slug = _canonical_tool_slug_for_tool(tool)
    force_extension_autofill_launch = _tool_uses_extension_autofill(tool) and tool.launch_mode != "extension_autofill"
    effective_extension_autofill = _tool_uses_extension_autofill(tool)
    revealed_login_method = _normalize_credential_login_method(canonical_tool_slug, credential.login_method)
    # The dashboard only shows "Copy username / Copy password" for manual
    # launches (Tools.jsx credential-panel). Automation and extension
    # auto-fill tools get no secrets here at all: the extension fetches them
    # from /extension/credential with its launch ticket. Backup codes, API
    # keys and notes are never sent to the web page (SEC-014).
    reveal_secrets_to_dashboard = tool.launch_mode != "automation" and not effective_extension_autofill
    revealed = {
        "scope": credential.scope,
        "loginMethod": revealed_login_method,
        "loginIdentifier": decrypt_secret(credential.login_identifier_encrypted) if reveal_secrets_to_dashboard else None,
        "password": decrypt_secret(credential.password_encrypted) if reveal_secrets_to_dashboard else None,
    }

    launch_url = tool.login_url or tool.website_url
    launch_server_time = int(time.time())
    extension_ticket = None
    extension_ticket_expires_at = None
    usage_tracking_ticket = None
    usage_tracking_ticket_expires_at = None
    if tool.launch_mode == "automation" and not force_extension_autofill_launch:
        ticket = _sign_ticket(
            {
                "kind": "automation_launch",
                "toolId": tool.id,
                "userId": current_user.id,
                "exp": int(time.time()) + 60,
            }
        )
        launch_url = _automation_launch_url(request, ticket)
    elif effective_extension_autofill:
        # "iat" lets the extension rebase "exp" onto the user's own clock - a PC
        # whose clock/timezone is off otherwise sees every fresh ticket as
        # already expired ("Not authorized yet"). _decode_ticket still enforces
        # "exp" against the server clock.
        extension_ticket_expires_at = launch_server_time + EXTENSION_AUTOFILL_TICKET_TTL_SEC
        extension_ticket = _sign_ticket(
            {
                "kind": "extension_autofill",
                "toolId": tool.id,
                "userId": current_user.id,
                "iat": launch_server_time,
                "exp": extension_ticket_expires_at,
            }
        )
        usage_tracking_ticket_expires_at = launch_server_time + USAGE_TRACKING_TICKET_TTL_SEC
        usage_tracking_ticket = _sign_ticket(
            {
                "kind": "tool_usage_tracking",
                "toolId": tool.id,
                "userId": current_user.id,
                "iat": launch_server_time,
                "exp": usage_tracking_ticket_expires_at,
            }
        )

    _add_audit(
        db,
        actor_id=current_user.id,
        action="tool_launched",
        tool_id=tool.id,
        credential_id=credential.id if credential else None,
        target_user_id=credential.user_id if credential else None,
        details={
            "launchMode": tool.launch_mode,
            "effectiveLaunchMode": "extension_autofill" if effective_extension_autofill else tool.launch_mode,
            "credentialScope": credential.scope if credential else None,
        },
    )
    db.commit()

    return {
        "success": True,
        "launchUrl": launch_url,
        "autoLogin": tool.launch_mode == "automation" and not force_extension_autofill_launch,
        "extensionAutoFill": effective_extension_autofill,
        "extensionTicket": extension_ticket,
        "extensionTicketExpiresAt": extension_ticket_expires_at,
        "usageTrackingTicket": usage_tracking_ticket,
        "usageTrackingTicketExpiresAt": usage_tracking_ticket_expires_at,
        "serverTime": launch_server_time,
        "tool": _serialize_tool(tool, credential=credential, active_session_holder=current_user if tool.single_seat else None),
        "credential": revealed,
    }


@router.post("/tools/{tool_id}/session/release")
def release_tool_session(
    tool_id: int,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    """Frees a single-seat tool's lock. Called by the browser extension when
    the launched tab closes (see content-semrush.js / background-main.js),
    and by the dashboard's manual "Release" button for when that hook is
    missed (browser crash, force-quit, lost network)."""
    tool = (
        db.query(ITPortalTool)
        .filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True)
        .with_for_update()
        .first()
    )
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")

    if not tool.single_seat or not tool.active_session_user_id:
        return {"success": True, "released": False}

    is_holder = tool.active_session_user_id == current_user.id
    if not is_holder and not has_any_role(current_user, {"admin"}):
        raise HTTPException(status_code=403, detail="Only the current holder or an admin can release this tool.")

    tool.active_session_user_id = None
    tool.active_session_started_at = None
    tool.active_session_heartbeat_at = None
    db.commit()
    return {"success": True, "released": True}


@router.get("/usage-report")
def get_tool_usage_report(
    tool_slug: Optional[str] = None,
    selected_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    is_admin = has_any_role(current_user, {"admin"})
    if user_id and not is_admin and int(user_id) != int(current_user.id):
        raise HTTPException(status_code=403, detail="You can only view your own usage.")

    parsed_selected_date = _parse_report_date(selected_date, "selected_date")
    parsed_date_from = _parse_report_date(date_from, "date_from")
    parsed_date_to = _parse_report_date(date_to, "date_to")
    if parsed_selected_date:
        parsed_date_from = parsed_selected_date
        parsed_date_to = parsed_selected_date
    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        raise HTTPException(status_code=400, detail="date_from cannot be later than date_to")

    normalized_tool_slug = _canonical_tool_slug(tool_slug or "")
    base_query = (
        db.query(ITPortalToolUsageEvent, User, ITPortalTool)
        .join(User, User.id == ITPortalToolUsageEvent.user_id)
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolUsageEvent.tool_id)
    )

    if normalized_tool_slug and normalized_tool_slug != "tool":
        base_query = base_query.filter(ITPortalTool.slug.in_({
            normalized_tool_slug,
            "kling" if normalized_tool_slug == "kling-ai" else normalized_tool_slug,
            "kling-ai" if normalized_tool_slug in {"kling", "klingai"} else normalized_tool_slug,
            "klingai" if normalized_tool_slug in {"kling", "kling-ai"} else normalized_tool_slug,
        }))
    if parsed_date_from:
        base_query = base_query.filter(ITPortalToolUsageEvent.event_date >= parsed_date_from)
    if parsed_date_to:
        base_query = base_query.filter(ITPortalToolUsageEvent.event_date <= parsed_date_to)
    if is_admin:
        if user_id:
            base_query = base_query.filter(ITPortalToolUsageEvent.user_id == int(user_id))
    else:
        base_query = base_query.filter(ITPortalToolUsageEvent.user_id == current_user.id)

    safe_credits_burned = _safe_usage_credits_expression()

    aggregate_rows = (
        db.query(
            ITPortalToolUsageEvent.event_date.label("event_date"),
            ITPortalToolUsageEvent.user_id.label("user_id"),
            ITPortalToolUsageEvent.credential_id.label("credential_id"),
            User.name.label("user_name"),
            User.email.label("user_email"),
            func.count(ITPortalToolUsageEvent.id).label("generate_clicks"),
            func.coalesce(func.sum(safe_credits_burned), 0).label("total_credits_burned"),
            func.coalesce(func.sum(ITPortalToolUsageEvent.expected_credits), 0).label("total_expected_credits"),
            func.max(ITPortalToolUsageEvent.created_at).label("last_event_at"),
        )
        .join(User, User.id == ITPortalToolUsageEvent.user_id)
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolUsageEvent.tool_id)
        .filter(_not_expected_lock_click())
    )
    if normalized_tool_slug and normalized_tool_slug != "tool":
        aggregate_rows = aggregate_rows.filter(ITPortalTool.slug.in_({
            normalized_tool_slug,
            "kling" if normalized_tool_slug == "kling-ai" else normalized_tool_slug,
            "kling-ai" if normalized_tool_slug in {"kling", "klingai"} else normalized_tool_slug,
            "klingai" if normalized_tool_slug in {"kling", "kling-ai"} else normalized_tool_slug,
        }))
    if parsed_date_from:
        aggregate_rows = aggregate_rows.filter(ITPortalToolUsageEvent.event_date >= parsed_date_from)
    if parsed_date_to:
        aggregate_rows = aggregate_rows.filter(ITPortalToolUsageEvent.event_date <= parsed_date_to)
    if is_admin:
        if user_id:
            aggregate_rows = aggregate_rows.filter(ITPortalToolUsageEvent.user_id == int(user_id))
    else:
        aggregate_rows = aggregate_rows.filter(ITPortalToolUsageEvent.user_id == current_user.id)
    aggregate_rows = (
        aggregate_rows
        .group_by(
            ITPortalToolUsageEvent.event_date,
            ITPortalToolUsageEvent.user_id,
            ITPortalToolUsageEvent.credential_id,
            User.name,
            User.email,
        )
        .order_by(
            ITPortalToolUsageEvent.event_date.desc(),
            User.name.asc(),
            User.email.asc(),
            ITPortalToolUsageEvent.credential_id.asc(),
        )
        .all()
    )

    summary_row = (
        db.query(
            func.count(ITPortalToolUsageEvent.id).label("event_count"),
            func.count(func.distinct(ITPortalToolUsageEvent.user_id)).label("user_count"),
            func.coalesce(func.sum(safe_credits_burned), 0).label("total_credits_burned"),
            func.coalesce(func.sum(ITPortalToolUsageEvent.expected_credits), 0).label("total_expected_credits"),
        )
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolUsageEvent.tool_id)
        .filter(_not_expected_lock_click())
    )
    if normalized_tool_slug and normalized_tool_slug != "tool":
        summary_row = summary_row.filter(ITPortalTool.slug.in_({
            normalized_tool_slug,
            "kling" if normalized_tool_slug == "kling-ai" else normalized_tool_slug,
            "kling-ai" if normalized_tool_slug in {"kling", "klingai"} else normalized_tool_slug,
            "klingai" if normalized_tool_slug in {"kling", "kling-ai"} else normalized_tool_slug,
        }))
    if parsed_date_from:
        summary_row = summary_row.filter(ITPortalToolUsageEvent.event_date >= parsed_date_from)
    if parsed_date_to:
        summary_row = summary_row.filter(ITPortalToolUsageEvent.event_date <= parsed_date_to)
    if is_admin:
        if user_id:
            summary_row = summary_row.filter(ITPortalToolUsageEvent.user_id == int(user_id))
    else:
        summary_row = summary_row.filter(ITPortalToolUsageEvent.user_id == current_user.id)
    summary_row = summary_row.one()

    recent_event_rows = (
        base_query
        .order_by(ITPortalToolUsageEvent.created_at.desc())
        .limit(80)
        .all()
    )
    deduped_recent_events = _dedupe_usage_events([
        event for event, _, _ in recent_event_rows
        if not _is_unconfirmed_expected_lock_event(event)
    ])
    deduped_recent_event_ids = {event.id for event in deduped_recent_events[:30]}
    recent_events = [
        row
        for row in recent_event_rows
        if row[0].id in deduped_recent_event_ids
    ][:30]

    grouped_event_meta = {}
    for event, _, _ in recent_events:
        key = (event.event_date.isoformat() if event.event_date else "", int(event.user_id or 0), int(event.credential_id or 0))
        if key not in grouped_event_meta:
            grouped_event_meta[key] = event.metadata_json or {}

    latest_current_credits = None
    for event, _, _ in recent_events:
        credits_after = _normalize_usage_integer(event.credits_after)
        if credits_after is not None:
            latest_current_credits = credits_after
            break
        credits_before = _normalize_usage_integer(event.credits_before)
        if credits_before is not None:
            latest_current_credits = credits_before
            break
        metadata_current_credits = None
        if isinstance(event.metadata_json, dict):
            metadata_current_credits = _normalize_usage_integer(event.metadata_json.get("currentCredits"))
        if metadata_current_credits is not None:
            latest_current_credits = metadata_current_credits
            break

    credential_ids = set()
    for row in aggregate_rows:
        if row.credential_id:
            credential_ids.add(int(row.credential_id))
    for event, _, _ in recent_events:
        if event.credential_id:
            credential_ids.add(int(event.credential_id))

    credential_map = {}
    if credential_ids:
        credentials = (
            db.query(ITPortalToolCredential)
            .filter(ITPortalToolCredential.id.in_(credential_ids))
            .all()
        )
        credential_map = {
            credential.id: {
                "scope": credential.scope,
                "loginIdentifier": _safe_decrypt_secret(credential.login_identifier_encrypted),
            }
            for credential in credentials
        }

    def _resolve_usage_credential_label(credential_id: Optional[int], metadata: Optional[dict] = None) -> str:
        credential_label = (credential_map.get(credential_id) or {}).get("loginIdentifier", "")
        if credential_label:
            return credential_label
        if isinstance(metadata, dict):
            return (
                f"{metadata.get('credentialLabel') or metadata.get('klingAccountLabel') or ''}".strip()
            )
        return ""

    return {
        "success": True,
        "isAdmin": is_admin,
        "rows": [
            {
                "date": row.event_date.isoformat() if row.event_date else None,
                "userId": row.user_id,
                "credentialId": row.credential_id,
                "credentialScope": (credential_map.get(row.credential_id) or {}).get("scope", ""),
                "credentialLabel": _resolve_usage_credential_label(
                    row.credential_id,
                    grouped_event_meta.get((
                        row.event_date.isoformat() if row.event_date else "",
                        int(row.user_id or 0),
                        int(row.credential_id or 0),
                    )) or {},
                ),
                "userName": row.user_name or "",
                "userEmail": row.user_email or "",
                "generateClicks": int(row.generate_clicks or 0),
                "creditsBurned": float(row.total_credits_burned or 0),
                "expectedCredits": float(row.total_expected_credits or 0),
                "lastEventAt": row.last_event_at.isoformat() if row.last_event_at else None,
            }
            for row in aggregate_rows
        ],
        "summary": {
            "generateClicks": int(summary_row.event_count or 0),
            "userCount": int(summary_row.user_count or 0),
            "creditsBurned": float(summary_row.total_credits_burned or 0),
            "expectedCredits": float(summary_row.total_expected_credits or 0),
            "currentCredits": latest_current_credits,
        },
        "recentEvents": [
            {
                **_usage_event_to_safe_dict(event),
                "toolName": tool_item.name,
                "toolSlug": tool_item.slug,
                "credentialScope": (credential_map.get(event.credential_id) or {}).get("scope", ""),
                "credentialLabel": _resolve_usage_credential_label(event.credential_id, event.metadata_json),
                "userName": user.name or "",
                "userEmail": user.email or "",
            }
            for event, user, tool_item in recent_events
        ],
    }


def _kling_export_window(date_from, date_to):
    """Round 9 (PERF-B3-06): the Kling usage exports loaded every matching event
    (with the whole User row, avatar included) with no required range and no
    cap. No dates -> the last 366 days; a longer range is refused."""
    max_days = max(1, int(os.getenv("KLING_EXPORT_MAX_DAYS") or 366))
    if not date_to:
        # Open-ended "from X" keeps meaning "X up to today" (as on screen); +1 day
        # so an India-time event dated "today" is never cut before 05:30 IST.
        date_to = (datetime.utcnow() + timedelta(days=1)).date()
    if not date_from:
        date_from = date_to - timedelta(days=max_days - 1)
    if (date_to - date_from).days + 1 > max_days:
        raise HTTPException(status_code=400, detail=f"Pick a period of at most {max_days} days for this export")
    return date_from, date_to


def _kling_export_max_rows() -> int:
    return max(1, int(os.getenv("KLING_EXPORT_MAX_ROWS") or 200_000))


def _refuse_cut_kling_export(rows) -> None:
    """A billing export is never silently cut: over the cap -> ask for a shorter period."""
    cap = _kling_export_max_rows()
    if len(rows) > cap:
        raise HTTPException(status_code=400, detail=f"More than {cap:,} events in this period - pick a shorter period")


@router.get("/usage-report/kling/export")
def export_kling_usage_report(
    selected_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user_id: Optional[int] = None,
    credential_id: Optional[int] = None,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    is_admin = has_any_role(current_user, {"admin"})
    if user_id and not is_admin and int(user_id) != int(current_user.id):
        raise HTTPException(status_code=403, detail="You can only export your own usage.")

    parsed_selected_date = _parse_report_date(selected_date, "selected_date")
    parsed_date_from = _parse_report_date(date_from, "date_from")
    parsed_date_to = _parse_report_date(date_to, "date_to")
    if parsed_selected_date:
        parsed_date_from = parsed_selected_date
        parsed_date_to = parsed_selected_date
    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        raise HTTPException(status_code=400, detail="date_from cannot be later than date_to")
    parsed_date_from, parsed_date_to = _kling_export_window(parsed_date_from, parsed_date_to)  # round 9 (PERF-B3-06)

    kling_slugs = {"kling", "kling-ai", "klingai"}
    query = (
        db.query(ITPortalToolUsageEvent, User, ITPortalTool)
        .options(defer(User.avatar))  # round 9 (PERF-B3-06): never the base64 avatar per event
        .join(User, User.id == ITPortalToolUsageEvent.user_id)
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolUsageEvent.tool_id)
        .filter(ITPortalTool.slug.in_(kling_slugs))
        .filter(_not_expected_lock_click())
    )
    if parsed_date_from:
        query = query.filter(ITPortalToolUsageEvent.event_date >= parsed_date_from)
    if parsed_date_to:
        query = query.filter(ITPortalToolUsageEvent.event_date <= parsed_date_to)
    if is_admin:
        if user_id:
            query = query.filter(ITPortalToolUsageEvent.user_id == int(user_id))
    else:
        query = query.filter(ITPortalToolUsageEvent.user_id == current_user.id)
    if credential_id:
        query = query.filter(ITPortalToolUsageEvent.credential_id == int(credential_id))

    event_rows = (
        query
        .order_by(ITPortalToolUsageEvent.created_at.asc(), ITPortalToolUsageEvent.id.asc())
        .limit(_kling_export_max_rows() + 1)
        .all()
    )
    _refuse_cut_kling_export(event_rows)
    deduped_event_ids = {
        event.id
        for event in _dedupe_usage_events([
            event for event, _, _ in event_rows if not _is_unconfirmed_expected_lock_event(event)
        ])
    }
    event_rows = [row for row in event_rows if row[0].id in deduped_event_ids]

    credential_ids = {int(event.credential_id) for event, _, _ in event_rows if event.credential_id}
    credential_map = {}
    if credential_ids:
        credentials = (
            db.query(ITPortalToolCredential)
            .filter(ITPortalToolCredential.id.in_(credential_ids))
            .all()
        )
        credential_map = {
            credential.id: {
                "scope": credential.scope,
                "loginIdentifier": _safe_decrypt_secret(credential.login_identifier_encrypted),
            }
            for credential in credentials
        }

    def _credential_label(event: ITPortalToolUsageEvent) -> str:
        credential = credential_map.get(event.credential_id) or {}
        credential_label = f"{credential.get('loginIdentifier') or ''}".strip()
        if credential_label:
            return credential_label
        metadata = event.metadata_json if isinstance(event.metadata_json, dict) else {}
        return f"{metadata.get('credentialLabel') or metadata.get('klingAccountLabel') or ''}".strip()

    rows = []
    for event, user, _tool in event_rows:
        safe_event = _usage_event_to_safe_dict(event)
        metadata = safe_event.get("metadata") if isinstance(safe_event.get("metadata"), dict) else {}
        created_at = _serialize_india_datetime(event.created_at) or ""
        prompt_capture = metadata.get("promptCapture") if isinstance(metadata.get("promptCapture"), dict) else {}
        prompt = f"{event.prompt_text or prompt_capture.get('text') or ''}".strip()
        numeric_kling_ids, kgen_ids, other_kling_ids = _split_usage_event_kling_ids(metadata, event)
        rows.append([
            created_at,
            user.name or "",
            user.email or "",
            _credential_label(event),
            prompt,
            _usage_event_media_links(metadata),
            safe_event.get("creditsBurned") if safe_event.get("creditsBurned") is not None else "",
            _truth_label(_usage_pipeline_value(metadata, event, "promptCaptured")),
            _truth_label(_usage_pipeline_value(metadata, event, "taskIdCaptured")),
            _usage_event_task_ids(metadata, event),
            numeric_kling_ids,
            kgen_ids,
            other_kling_ids,
            _usage_event_task_id_stage(metadata, event),
            _truth_label(_usage_pipeline_value(metadata, event, "networkSeen")),
            _truth_label(_usage_pipeline_value(metadata, event, "assetSeen")),
            _truth_label(_usage_pipeline_value(metadata, event, "assetMatched")),
            _truth_label(_usage_pipeline_value(metadata, event, "outputCaptured")),
            _truth_label(_usage_pipeline_value(metadata, event, "tradeSeen")),
            _truth_label(_usage_pipeline_value(metadata, event, "tradeMatched")),
            _truth_label(_usage_pipeline_value(metadata, event, "creditCaptured")),
            _join_export_values((metadata.get("pipelineDiagnostics") or {}).get("missingReasons") or metadata.get("pipelineMissingReasons")),
        ])

    workbook = _build_simple_xlsx(
        [
            "Date/Time",
            "User",
            "User Email",
            "Kling ID",
            "Prompt",
            "Media Links",
            "Credit",
            "Prompt Captured",
            "TaskId Captured",
            "Task IDs",
            "Numeric Kling IDs",
            "Kgen IDs",
            "Other IDs",
            "TaskId Capture Stage",
            "Network Seen",
            "Asset Seen",
            "Asset Matched",
            "Output Captured",
            "Trade Seen",
            "Trade Matched",
            "Credit Captured",
            "Missing Reasons",
        ],
        rows,
        sheet_name="Kling Usage",
    )
    from_label = parsed_date_from.isoformat() if parsed_date_from else "all"
    to_label = parsed_date_to.isoformat() if parsed_date_to else from_label
    filename = f"kling-usage-{from_label}-to-{to_label}.xlsx"
    # The workbook is already built; don't keep the connection while it streams.
    db.close()
    return StreamingResponse(
        io.BytesIO(workbook),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.get("/usage-report/kling/export/raw")
def export_kling_raw_usage_report(
    selected_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user_id: Optional[int] = None,
    credential_id: Optional[int] = None,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    is_admin = has_any_role(current_user, {"admin"})
    if user_id and not is_admin and int(user_id) != int(current_user.id):
        raise HTTPException(status_code=403, detail="You can only export your own usage.")

    parsed_selected_date = _parse_report_date(selected_date, "selected_date")
    parsed_date_from = _parse_report_date(date_from, "date_from")
    parsed_date_to = _parse_report_date(date_to, "date_to")
    if parsed_selected_date:
        parsed_date_from = parsed_selected_date
        parsed_date_to = parsed_selected_date
    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        raise HTTPException(status_code=400, detail="date_from cannot be later than date_to")
    parsed_date_from, parsed_date_to = _kling_export_window(parsed_date_from, parsed_date_to)  # round 9 (PERF-B3-06)

    kling_slugs = {"kling", "kling-ai", "klingai"}
    query = (
        db.query(ITPortalToolUsageEvent, User, ITPortalTool)
        .options(defer(User.avatar))  # round 9 (PERF-B3-06): never the base64 avatar per event
        .join(User, User.id == ITPortalToolUsageEvent.user_id)
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolUsageEvent.tool_id)
        .filter(ITPortalTool.slug.in_(kling_slugs))
    )
    if parsed_date_from:
        query = query.filter(ITPortalToolUsageEvent.event_date >= parsed_date_from)
    if parsed_date_to:
        query = query.filter(ITPortalToolUsageEvent.event_date <= parsed_date_to)
    if is_admin:
        if user_id:
            query = query.filter(ITPortalToolUsageEvent.user_id == int(user_id))
    else:
        query = query.filter(ITPortalToolUsageEvent.user_id == current_user.id)
    if credential_id:
        query = query.filter(ITPortalToolUsageEvent.credential_id == int(credential_id))

    event_rows = (
        query
        .order_by(ITPortalToolUsageEvent.created_at.asc(), ITPortalToolUsageEvent.id.asc())
        .limit(_kling_export_max_rows() + 1)
        .all()
    )
    _refuse_cut_kling_export(event_rows)

    credential_ids = {int(event.credential_id) for event, _, _ in event_rows if event.credential_id}
    credential_map = {}
    if credential_ids:
        credentials = (
            db.query(ITPortalToolCredential)
            .filter(ITPortalToolCredential.id.in_(credential_ids))
            .all()
        )
        credential_map = {
            credential.id: {
                "scope": credential.scope,
                "loginIdentifier": _safe_decrypt_secret(credential.login_identifier_encrypted),
            }
            for credential in credentials
        }

    def _credential_label(event: ITPortalToolUsageEvent) -> str:
        credential = credential_map.get(event.credential_id) or {}
        credential_label = f"{credential.get('loginIdentifier') or ''}".strip()
        if credential_label:
            return credential_label
        metadata = event.metadata_json if isinstance(event.metadata_json, dict) else {}
        return f"{metadata.get('credentialLabel') or metadata.get('klingAccountLabel') or ''}".strip()

    rows = []
    for event, user, tool in event_rows:
        metadata = event.metadata_json if isinstance(event.metadata_json, dict) else {}
        numeric_kling_ids, kgen_ids, other_kling_ids = _split_usage_event_kling_ids(metadata, event)
        rows.append([
            int(event.id or 0),
            _serialize_india_datetime(event.created_at) or "",
            event.event_date.isoformat() if event.event_date else "",
            user.name or "",
            user.email or "",
            tool.name or "",
            tool.slug or "",
            event.event_type or "",
            event.status or "",
            event.source or "",
            _credential_label(event),
            int(event.credential_id or 0) if event.credential_id else "",
            (credential_map.get(event.credential_id) or {}).get("scope", ""),
            event.prompt_text or "",
            event.model_label or "",
            event.duration_label or "",
            event.resolution_label or "",
            event.expected_credits if event.expected_credits is not None else "",
            event.credits_before if event.credits_before is not None else "",
            event.credits_after if event.credits_after is not None else "",
            event.credits_burned if event.credits_burned is not None else "",
            event.external_event_id or "",
            event.generation_id or "",
            event.request_id or "",
            event.fingerprint or "",
            event.schema_version if event.schema_version is not None else "",
            event.confidence if event.confidence is not None else "",
            _usage_event_task_ids(metadata, event),
            numeric_kling_ids,
            kgen_ids,
            other_kling_ids,
            _usage_event_media_links(metadata),
            json.dumps(metadata, ensure_ascii=True, sort_keys=True),
        ])

    workbook = _build_simple_xlsx(
        [
            "Event ID",
            "Captured At",
            "Event Date",
            "User",
            "User Email",
            "Tool",
            "Tool Slug",
            "Event Type",
            "Status",
            "Source",
            "Kling ID",
            "Credential ID",
            "Credential Scope",
            "Prompt",
            "Model",
            "Duration",
            "Resolution",
            "Expected Credits",
            "Credits Before",
            "Credits After",
            "Credits Burned Raw",
            "External Event ID",
            "Generation ID",
            "Request ID",
            "Fingerprint",
            "Schema Version",
            "Confidence",
            "Task IDs",
            "Numeric Kling IDs",
            "Kgen IDs",
            "Other IDs",
            "Media Links",
            "Raw Metadata JSON",
        ],
        rows,
        sheet_name="Kling Raw Usage",
    )
    from_label = parsed_date_from.isoformat() if parsed_date_from else "all"
    to_label = parsed_date_to.isoformat() if parsed_date_to else from_label
    filename = f"kling-raw-usage-{from_label}-to-{to_label}.xlsx"
    # The workbook is already built; don't keep the connection while it streams.
    db.close()
    return StreamingResponse(
        io.BytesIO(workbook),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": content_disposition(filename)},
    )


@router.get("/launch-history")
def get_tool_launch_history(
    selected_date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user_id: Optional[int] = None,
    tool_id: Optional[int] = None,
    current_user: User = Depends(get_current_user_with_workplace_tools_access),
    db: Session = Depends(get_operational_db),
):
    is_admin = has_any_role(current_user, {"admin"})
    if user_id and not is_admin and int(user_id) != int(current_user.id):
        raise HTTPException(status_code=403, detail="You can only view your own tool usage.")

    parsed_selected_date = _parse_report_date(selected_date, "selected_date")
    parsed_date_from = _parse_report_date(date_from, "date_from")
    parsed_date_to = _parse_report_date(date_to, "date_to")
    if parsed_selected_date:
        parsed_date_from = parsed_selected_date
        parsed_date_to = parsed_selected_date
    if parsed_date_from and parsed_date_to and parsed_date_from > parsed_date_to:
        raise HTTPException(status_code=400, detail="date_from cannot be later than date_to")

    query = (
        db.query(ITPortalToolAudit, User, ITPortalTool)
        .join(User, User.id == ITPortalToolAudit.actor_id)
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolAudit.tool_id)
        .filter(ITPortalToolAudit.action == "tool_launched")
    )

    if parsed_date_from:
        query = query.filter(ITPortalToolAudit.created_at >= datetime.combine(parsed_date_from, datetime.min.time()))
    if parsed_date_to:
        query = query.filter(ITPortalToolAudit.created_at <= datetime.combine(parsed_date_to, datetime.max.time()))
    if tool_id:
        query = query.filter(ITPortalToolAudit.tool_id == int(tool_id))
    if is_admin:
        if user_id:
            query = query.filter(ITPortalToolAudit.actor_id == int(user_id))
    else:
        query = query.filter(ITPortalToolAudit.actor_id == current_user.id)

    history_rows = (
        query
        .order_by(ITPortalToolAudit.created_at.desc())
        .limit(200)
        .all()
    )

    related_events_by_audit_id = {}
    if history_rows:
        launch_audits = [audit for audit, _, _ in history_rows if audit.created_at]
        launch_user_ids = {int(audit.actor_id) for audit in launch_audits if audit.actor_id}
        launch_tool_ids = {int(audit.tool_id) for audit in launch_audits if audit.tool_id}
        min_launch_at = min((audit.created_at for audit in launch_audits), default=None)
        max_launch_at = max((audit.created_at for audit in launch_audits), default=None)

        usage_events = []
        if launch_user_ids and launch_tool_ids and min_launch_at and max_launch_at:
            usage_events = (
                db.query(ITPortalToolUsageEvent)
                .filter(ITPortalToolUsageEvent.user_id.in_(launch_user_ids))
                .filter(ITPortalToolUsageEvent.tool_id.in_(launch_tool_ids))
                .filter(ITPortalToolUsageEvent.created_at >= min_launch_at)
                .filter(ITPortalToolUsageEvent.created_at <= max_launch_at + timedelta(hours=2))
                .order_by(ITPortalToolUsageEvent.created_at.asc())
                .all()
            )

        audits_by_pair = {}
        for audit in launch_audits:
            audits_by_pair.setdefault((int(audit.actor_id), int(audit.tool_id)), []).append(audit)
        for audits in audits_by_pair.values():
            audits.sort(key=lambda item: item.created_at or datetime.min)

        for event in usage_events:
            if _is_unconfirmed_expected_lock_event(event):
                continue
            if not event.created_at:
                continue
            matching_audits = audits_by_pair.get((int(event.user_id), int(event.tool_id)), [])
            for index, audit in enumerate(matching_audits):
                launch_at = audit.created_at
                if not launch_at or event.created_at < launch_at:
                    continue
                next_launch_at = matching_audits[index + 1].created_at if index + 1 < len(matching_audits) else None
                session_end_at = min(
                    [candidate for candidate in (next_launch_at, launch_at + timedelta(hours=2)) if candidate]
                )
                if event.created_at >= session_end_at:
                    continue
                related_events_by_audit_id.setdefault(audit.id, []).append(event)
                break

        related_events_by_audit_id = {
            audit_id: _dedupe_usage_events(events)[:5]
            for audit_id, events in related_events_by_audit_id.items()
        }

    summary_query = (
        db.query(
            func.count(ITPortalToolAudit.id).label("launch_count"),
            func.count(func.distinct(ITPortalToolAudit.actor_id)).label("user_count"),
            func.count(func.distinct(ITPortalToolAudit.tool_id)).label("tool_count"),
            func.max(ITPortalToolAudit.created_at).label("last_launched_at"),
        )
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolAudit.tool_id)
        .filter(ITPortalToolAudit.action == "tool_launched")
    )
    if parsed_date_from:
        summary_query = summary_query.filter(ITPortalToolAudit.created_at >= datetime.combine(parsed_date_from, datetime.min.time()))
    if parsed_date_to:
        summary_query = summary_query.filter(ITPortalToolAudit.created_at <= datetime.combine(parsed_date_to, datetime.max.time()))
    if tool_id:
        summary_query = summary_query.filter(ITPortalToolAudit.tool_id == int(tool_id))
    if is_admin:
        if user_id:
            summary_query = summary_query.filter(ITPortalToolAudit.actor_id == int(user_id))
    else:
        summary_query = summary_query.filter(ITPortalToolAudit.actor_id == current_user.id)
    summary_row = summary_query.one()

    return {
        "success": True,
        "isAdmin": is_admin,
        "rows": [
            {
                "id": audit.id,
                "toolId": audit.tool_id,
                "toolName": tool.name,
                "toolSlug": tool.slug,
                "toolCategory": tool.category,
                "userId": user.id,
                "userName": user.name or "",
                "userEmail": user.email or "",
                "launchMode": (audit.details_json or {}).get("launchMode") or "",
                "effectiveLaunchMode": (audit.details_json or {}).get("effectiveLaunchMode") or "",
                "credentialScope": (audit.details_json or {}).get("credentialScope") or "",
                "clickedAt": _serialize_utc_datetime(audit.created_at),
                "relatedActivity": [
                    _usage_event_to_safe_dict(event)
                    for event in related_events_by_audit_id.get(audit.id, [])
                ],
            }
            for audit, user, tool in history_rows
        ],
        "summary": {
            "launchCount": int(summary_row.launch_count or 0),
            "userCount": int(summary_row.user_count or 0),
            "toolCount": int(summary_row.tool_count or 0),
            "lastLaunchedAt": _serialize_utc_datetime(summary_row.last_launched_at),
        },
    }


@router.get("/launch/{ticket}", response_class=HTMLResponse)
def launch_with_ticket(
    ticket: str,
    db: Session = Depends(get_operational_db),
    session_user: Optional[User] = Depends(get_optional_session_user),
):
    payload = _decode_ticket(ticket)
    tool_id = int(payload.get("toolId") or 0)
    user_id = int(payload.get("userId") or 0)
    if not tool_id or not user_id:
        raise HTTPException(status_code=400, detail="Invalid launch ticket")
    if payload.get("kind") != "automation_launch":
        raise HTTPException(status_code=400, detail="Invalid launch ticket")
    # SEC-048 (round 10): the page renders the plaintext password, so the link is no
    # longer a bearer token. It opens only in the browser of the person it was made for
    # (their dashboard session cookie travels with the dashboard's own navigation), and
    # only once - a copied / logged / forwarded URL is refused.
    if session_user is None or session_user.id != user_id:
        raise HTTPException(status_code=403, detail="Open the tool from the dashboard while signed in as yourself.")
    if not claim_ticket(db, "launch", ticket, user_id=user_id, exp_epoch=int(payload.get("exp") or 0) or None):
        raise HTTPException(status_code=410, detail="This launch link was already used. Launch the tool again from the dashboard.")
    launch_user = db.query(User).filter(User.id == user_id).first()
    if not launch_user or not launch_user.is_active or launch_user.is_deleted:  # round 9 (SEC-B3-06)
        raise HTTPException(status_code=400, detail="Invalid launch ticket")
    enforce_workplace_tools_access(launch_user, db)

    tool = db.query(ITPortalTool).filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True).first()
    if not tool:
        raise HTTPException(status_code=404, detail="Tool not found")
    if tool.launch_mode != "automation":
        raise HTTPException(status_code=400, detail="Tool is not configured for auto-login")

    credential = _resolve_tool_credential(db, tool.id, user_id)
    if not credential:
        raise HTTPException(status_code=403, detail="You are not assigned to this tool.")

    _add_audit(
        db,
        actor_id=user_id,
        action="tool_auto_login_submitted",
        tool_id=tool.id,
        credential_id=credential.id,
        target_user_id=credential.user_id,
        details={"credentialScope": credential.scope},
    )
    db.commit()

    return HTMLResponse(
        content=_render_auto_login_page(tool, credential),
        headers={
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )
