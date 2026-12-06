# routers/telegram_alerts_router.py
"""Admin Queue -> Telegram Alerts: connect a Telegram bot, choose the groups
and people that get tool renewal / credit alerts, preview and send the digest.
The sending itself lives in services/telegram_alerts.py."""
import html
import re
from datetime import datetime, timedelta
from typing import Annotated, Optional, Union

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from database_config import get_operational_db
from models_new import User
from services import telegram_alerts as ta
from utils.credential_crypto import encrypt_secret
from utils.permissions import require_admin

router = APIRouter(prefix="/api/telegram-alerts", tags=["Telegram Alerts"])

GROUP_TYPES = ("group", "supergroup", "channel")
ChatId = Union[int, str]


class TokenIn(BaseModel):
    token: str = Field(..., min_length=20, max_length=200)


HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"
TOPICS = "^(all|renewals|credits)$"


class GroupIn(BaseModel):
    chatId: ChatId
    title: str = Field("", max_length=200)
    enabled: bool = True
    topics: str = Field("all", pattern=TOPICS)


class PersonIn(BaseModel):
    userId: int
    scope: str = Field("all", pattern="^(all|assigned)$")
    enabled: bool = True
    topics: str = Field("all", pattern=TOPICS)


class AlertTypesIn(BaseModel):
    overdue: bool = True
    renewal: bool = True
    auto_renew: bool = True
    credits_low: bool = True
    credits_out: bool = True


class ToolRuleIn(BaseModel):
    enabled: bool = True
    accounts: Union[str, list[int]] = "all"   # "all" (incl. accounts bought later) or chosen ids

    @field_validator("accounts")
    @classmethod
    def _accounts(cls, value):
        if isinstance(value, str) and value != "all":
            raise ValueError('accounts must be "all" or a list of account ids')
        return value


class SettingsIn(BaseModel):
    enabled: bool = False
    digestEnabled: bool = True
    digestTime: str = Field("09:30", pattern=HHMM)
    digestDays: list[Annotated[int, Field(ge=0, le=6)]] = Field(default_factory=lambda: list(range(7)), max_length=7)
    digestWhenClear: bool = False
    instantAlerts: bool = True
    instantFrom: str = Field("09:00", pattern=HHMM)
    instantUntil: str = Field("21:00", pattern=HHMM)
    alertTypes: AlertTypesIn = Field(default_factory=AlertTypesIn)
    reminderDays: list[Annotated[int, Field(ge=0, le=60)]] = Field(default_factory=lambda: [7, 3, 1, 0], max_length=8)
    autoRenewDays: list[Annotated[int, Field(ge=0, le=30)]] = Field(default_factory=lambda: [3], max_length=4)
    lowCreditPercent: int = Field(10, ge=1, le=90)
    staleBalanceDays: int = Field(0, ge=0, le=60)
    showCost: bool = True
    tools: dict[str, ToolRuleIn] = Field(default_factory=dict, max_length=500)
    newToolsIncluded: bool = True
    assignedOnly: bool = False
    groups: list[GroupIn] = Field(default_factory=list, max_length=20)
    people: list[PersonIn] = Field(default_factory=list, max_length=500)


class MuteIn(BaseModel):
    muted: bool


class DiagnoseIn(BaseModel):
    token: Optional[str] = Field(None, max_length=200)


class ChatIn(BaseModel):
    chatId: ChatId


def _plain(text: Optional[str]) -> Optional[str]:
    return html.unescape(re.sub(r"<[^>]+>", "", text)) if text else text


def _snapshot(db: Session) -> dict:
    settings = ta.load_settings(db)
    rule = ta.rules(settings)
    state = ta.load_state(db)
    links = state.get("links") or {}
    chats = state.get("chats") or {}
    users = (
        db.query(User.id, User.name, User.email, User.is_admin, User.is_active)
        .filter(User.is_deleted == False)  # noqa: E712
        .order_by(User.name.asc())
        .all()
    )
    users_by_id = {u.id: u for u in users}

    people = []
    for person in settings.get("people") or []:
        user = users_by_id.get(int(person.get("userId") or 0))
        if not user:
            continue
        link = links.get(str(user.id)) or {}
        people.append({
            "userId": user.id,
            "name": user.name,
            "email": user.email,
            "isAdmin": bool(user.is_admin),
            "isActive": bool(user.is_active),
            "scope": person.get("scope") or "all",
            "topics": ta._topics(person.get("topics")),
            "enabled": person.get("enabled", True),
            "linked": bool(link),
            "chatId": link.get("chatId"),
            "telegramName": link.get("telegramName"),
            "linkedAt": link.get("linkedAt"),
            "linkUrl": ta.link_url(settings, user.id),
        })

    groups = []
    for group in settings.get("groups") or []:
        chat = chats.get(str(group.get("chatId"))) or {}
        groups.append({**group, "topics": ta._topics(group.get("topics")), "removed": bool(chat.get("removed"))})
    chosen = {str(g.get("chatId")) for g in groups}
    available = [
        {"chatId": c["chatId"], "title": c.get("title"), "type": c.get("type"), "seenAt": c.get("seenAt")}
        for c in chats.values()
        if c.get("type") in GROUP_TYPES and not c.get("removed") and str(c.get("chatId")) not in chosen
    ]

    return {
        "configured": bool(settings.get("botTokenEnc")),
        "verified": bool(settings.get("botUsername")),
        "botUsername": settings.get("botUsername"),
        "botName": settings.get("botName"),
        "enabled": bool(settings.get("enabled")),
        "digestEnabled": bool(settings.get("digestEnabled")),
        "digestTime": settings.get("digestTime") or "09:30",
        "digestWhenClear": bool(settings.get("digestWhenClear")),
        "instantAlerts": bool(settings.get("instantAlerts")),
        "instantFrom": settings.get("instantFrom") or "09:00",
        "instantUntil": settings.get("instantUntil") or "21:00",
        "digestDays": sorted(rule.digest_days),
        "alertTypes": rule.types,
        "reminderDays": list(rule.reminder_days),
        "autoRenewDays": list(rule.auto_days),
        "lowCreditPercent": round(rule.low_share * 100),
        "staleBalanceDays": rule.stale_days,
        "showCost": rule.show_cost,
        "mutedAccounts": sorted(rule.muted),
        "tools": rule.tools,
        "newToolsIncluded": rule.new_tools,
        "assignedOnly": rule.assigned_only,
        "groups": groups,
        "availableGroups": sorted(available, key=lambda c: (c.get("title") or "").lower()),
        "people": people,
        "users": [{"id": u.id, "name": u.name, "email": u.email, "isAdmin": bool(u.is_admin)}
                  for u in users if u.is_active],
        "lastRunAt": state.get("lastRunAt"),
        "lastDigestDate": state.get("lastDigestDate"),
        "lastError": state.get("lastError"),
        "log": state.get("log") or [],
    }


def _telegram_http_error(exc: "ta.TelegramError", *, token_check: bool = False) -> HTTPException:
    """Telegram's problem as an HTTP error the page can show. Never a 401:
    the dashboard treats any 401 as "your session expired" and signs out."""
    if exc.retry_after:
        return HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(exc.retry_after)})
    if token_check and exc.status in (401, 404):
        return HTTPException(status_code=400, detail="Telegram says this token isn't valid. Copy the whole token "
                                                     "again from @BotFather (digits, a colon, then letters).")
    if exc.status in (502, 504):
        return HTTPException(status_code=exc.status, detail=str(exc))
    return HTTPException(status_code=502, detail=f"Telegram: {exc}")


def _clean_token(raw: Optional[str]) -> str:
    token = "".join((raw or "").split())  # pasted tokens often carry spaces or a line break
    if token.lower().startswith("bot") and ":" in token:
        token = token[3:]  # "bot123:ABC" copied from an API URL
    return token


def _require_bot(db: Session) -> dict:
    settings = ta.load_settings(db)
    if not ta.bot_token(settings):
        raise HTTPException(status_code=400, detail="Connect a Telegram bot first.")
    return settings


@router.get("")
def get_telegram_alerts(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    return {"success": True, "data": _snapshot(db)}


@router.put("/token")
def connect_bot(body: TokenIn, db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    token = _clean_token(body.token)
    if not ta.TOKEN_PATTERN.match(token):
        raise HTTPException(status_code=400, detail="That doesn't look like a bot token. It should look like "
                                                    "123456789:AAH…, as @BotFather sends it.")
    pending = None
    pause = None
    ta._release_connection(db)   # no connection held while Telegram answers (up to 8 s)
    try:
        info = ta.get_bot_info(token, timeout=8)
    except ta.TelegramError as exc:
        # Only a definite "no" stops here: a wrong token (401/404) or no route
        # to Telegram at all. When Telegram is merely slow or busy for this
        # bot, save the token and let the background check (which waits up
        # to a minute) fetch the bot's name; nobody has to sit and wait.
        slow_or_busy = exc.retry_after or (exc.status == 504 and "didn't answer" in str(exc))
        if not slow_or_busy:
            raise _telegram_http_error(exc, token_check=True)
        info = {"username": None, "name": None}
        pending = exc.retry_after or 60
        pause = exc.retry_after
    settings = ta.load_settings(db)
    previous = ta.bot_token(settings)
    settings.update({"botTokenEnc": encrypt_secret(token), "botUsername": info["username"], "botName": info["name"]})
    ta.save_settings(db, settings, current_user.id)
    if previous != token:
        # Chats and personal links belong to the old bot: people must press
        # Start on the new one before it may message them.
        ta._update_state(db, lambda s: [s.pop(k, None) for k in ("updateOffset", "chats", "links", "migrations")])
    if pause:  # Telegram named a wait: the background check honours it
        ta._update_state(db, lambda s: s.update({"pausedUntil": (datetime.utcnow() + timedelta(seconds=pause)).isoformat()}))
    return {"success": True, "data": _snapshot(db), "pendingSeconds": pending}


@router.post("/verify")
def verify_bot_now(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    """Fetch the saved bot's name from Telegram now (after a rate-limited Connect)."""
    settings = _require_bot(db)
    try:
        ta.verify_bot(db, settings, timeout=40)
    except ta.TelegramError as exc:
        raise _telegram_http_error(exc)
    return {"success": True, "data": _snapshot(db)}


@router.delete("/token")
def disconnect_bot(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    settings = ta.load_settings(db)
    settings.update({"botTokenEnc": None, "enabled": False})
    ta.save_settings(db, settings, current_user.id)
    return {"success": True, "data": _snapshot(db)}


@router.put("/settings")
def update_settings(body: SettingsIn, db: Session = Depends(get_operational_db),
                    current_user: User = Depends(require_admin)):
    settings = ta.load_settings(db)
    seen_people = set()
    people = []
    for person in body.people:
        if person.userId in seen_people:
            continue
        seen_people.add(person.userId)
        people.append(person.model_dump())
    settings.update({
        **body.model_dump(exclude={"groups", "people"}),
        "digestDays": sorted(set(body.digestDays)),
        "reminderDays": sorted(set(body.reminderDays), reverse=True),
        "autoRenewDays": sorted(set(body.autoRenewDays), reverse=True),
        "groups": [g.model_dump() for g in body.groups],
        "people": people,
    })
    ta.save_settings(db, settings, current_user.id)
    return {"success": True, "data": _snapshot(db)}


@router.post("/refresh-chats")
def refresh_chats(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    """Read the bot's messages now instead of waiting for the next cycle
    (new groups, people who just opened their link)."""
    settings = _require_bot(db)
    try:
        result = ta.poll_updates(db, settings)
    except ta.TelegramError as exc:
        raise _telegram_http_error(exc)
    return {"success": True, "data": _snapshot(db), "result": result}


@router.delete("/people/{user_id}/link")
def unlink_person(user_id: int, db: Session = Depends(get_operational_db),
                  current_user: User = Depends(require_admin)):
    ta._update_state(db, lambda s: (s.get("links") or {}).pop(str(user_id), None))
    return {"success": True, "data": _snapshot(db)}


@router.post("/test")
def send_test(body: ChatIn, db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    settings = _require_bot(db)
    state = ta.load_state(db)
    known = {str(c.get("chatId")) for c in (state.get("chats") or {}).values()}
    known |= {str(link.get("chatId")) for link in (state.get("links") or {}).values()}
    known |= {str(g.get("chatId")) for g in settings.get("groups") or []}
    if str(body.chatId) not in known:
        raise HTTPException(status_code=404, detail="That chat hasn't talked to the bot yet.")
    text = ("✅ <b>Test from RMW eye</b>\nTool renewal and credit alerts will arrive here.\n"
            f"<i>Sent by {html.escape(current_user.name or current_user.email)}</i>")
    ta._release_connection(db)
    try:
        ta.send_message(ta.bot_token(settings), ta._resolve_chat(state, body.chatId), text)
    except ta.TelegramError as exc:
        raise _telegram_http_error(exc)
    return {"success": True}


@router.get("/preview")
def preview(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    """The digest as it would go to a group right now (as plain text)."""
    settings = ta.load_settings(db)
    accounts = ta.collect_accounts(db, settings)
    today = datetime.now(ta.IST).date()
    text = ta.build_digest(accounts, today_ist=today, when_clear=True, settings=settings)
    attention = sum(1 for a in accounts if ta.account_alerts(a, settings))
    return {"success": True, "data": {"text": _plain(text), "accountsChecked": len(accounts),
                                      "needAttention": attention}}


# ── AI Library uploads report (AI Library -> Telegram report) ─────────────


class UploadsIncludeIn(BaseModel):
    totals: bool = True
    people: bool = True
    peopleFiles: bool = True
    peopleSize: bool = True
    peopleClients: bool = True
    clients: bool = True
    clientFiles: bool = True
    clientSize: bool = True
    clientPeople: bool = True
    missing: bool = True
    fileNames: bool = False


class UploadsReportIn(BaseModel):
    enabled: bool = True
    time: str = Field("18:30", pattern=HHMM)
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5], max_length=7)
    period: str = Field("today", pattern="^(" + "|".join(ta.UPLOADS_PERIODS) + ")$")
    windowFrom: str = Field("09:00", pattern=HHMM)
    title: str = Field("AI Library uploads", max_length=80)
    include: UploadsIncludeIn = Field(default_factory=UploadsIncludeIn)
    maxFileNames: int = Field(10, ge=1, le=50)
    expected: str = Field("access", pattern="^(access|selected)$")
    userIds: list[int] = Field(default_factory=list, max_length=1000)
    clients: str = Field("all", pattern="^(all|selected)$")
    clientIds: list[int] = Field(default_factory=list, max_length=1000)
    recipients: str = Field("everything", pattern="^(everything|selected)$")
    chatIds: list[ChatId] = Field(default_factory=list, max_length=50)


class UploadsSendIn(BaseModel):
    chatId: Optional[ChatId] = None   # a test to one linked chat; None = the report's recipients


def _uploads_payload(db: Session) -> dict:
    from models_new import GenerationClient, UserFeatureAccess

    settings = ta.load_settings(db)
    state = ta.load_state(db)
    cfg = ta.uploads_report_config(settings)
    granted = {uid for (uid,) in db.query(UserFeatureAccess.user_id).filter(UserFeatureAccess.feature == "ai_library").all()}
    users = (
        db.query(User.id, User.name, User.email, User.is_admin)
        .filter(User.is_active == True, User.is_deleted == False)  # noqa: E712
        .order_by(User.name.asc())
        .all()
    )
    clients = db.query(GenerationClient.id, GenerationClient.name, GenerationClient.is_active).order_by(GenerationClient.name.asc()).all()
    chats = []
    if settings.get("botTokenEnc"):
        for dest in ta.destinations(db, settings, state):
            chats.append({"chatId": str(dest["chatId"]), "label": dest["label"], "kind": dest["kind"],
                          "getsEverything": dest["scope"] == "all" and dest["topics"] == "all"})
    now_ist = datetime.now(ta.IST)
    start, end, label = ta.report_window(cfg, now_ist, state.get("lastUploadsReportAt"))
    return {
        "config": cfg,
        "periods": [{"value": p, "label": ta.PERIOD_LABELS[p]} for p in ta.UPLOADS_PERIODS],
        "users": [{"id": u.id, "name": u.name or u.email, "email": u.email, "isAdmin": bool(u.is_admin),
                   "hasAccess": u.id in granted} for u in users],
        "clients": [{"id": c.id, "name": c.name, "active": bool(c.is_active)} for c in clients],
        "chats": chats,
        "botReady": bool(settings.get("botTokenEnc")) and bool(settings.get("enabled")),
        "botUsername": settings.get("botUsername"),
        "lastSentDate": state.get("lastUploadsReportDate"),
        "lastSentAt": state.get("lastUploadsReportAt"),
        "nowWindow": {"from": start.isoformat(), "to": end.isoformat(), "label": label},
        "preview": _plain(ta.build_uploads_report(db, settings, now_ist=now_ist, cfg=cfg)),
    }


@router.get("/uploads-report")
def get_uploads_report(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    return {"success": True, "data": _uploads_payload(db)}


@router.put("/uploads-report")
def save_uploads_report(body: UploadsReportIn, db: Session = Depends(get_operational_db),
                        current_user: User = Depends(require_admin)):
    settings = ta.load_settings(db)
    value = body.model_dump()
    value["chatIds"] = [str(c) for c in value["chatIds"]]
    settings["uploadsReport"] = ta.uploads_report_config({"uploadsReport": value})
    ta.save_settings(db, settings, current_user.id)
    return {"success": True, "data": _uploads_payload(db)}


@router.post("/uploads-report/preview")
def preview_uploads_report(body: UploadsReportIn, db: Session = Depends(get_operational_db),
                           current_user: User = Depends(require_admin)):
    """The report as it would look right now with these (unsaved) settings."""
    settings = ta.load_settings(db)
    value = body.model_dump()
    value["chatIds"] = [str(c) for c in value["chatIds"]]
    cfg = ta.uploads_report_config({"uploadsReport": value})
    now_ist = datetime.now(ta.IST)
    start, end, label = ta.report_window(cfg, now_ist, ta.load_state(db).get("lastUploadsReportAt"))
    return {"success": True, "data": {"text": _plain(ta.build_uploads_report(db, settings, now_ist=now_ist, cfg=cfg)),
                                      "window": {"from": start.isoformat(), "to": end.isoformat(), "label": label}}}


@router.post("/uploads-report/send")
def send_uploads_report_now(body: UploadsSendIn, db: Session = Depends(get_operational_db),
                            current_user: User = Depends(require_admin)):
    """The report now, with the saved settings (a test; the daily one still goes at its time)."""
    settings = _require_bot(db)
    try:
        entries = ta.send_uploads_report(db, settings, only_chat=body.chatId)
    except ta.TelegramError as exc:
        raise _telegram_http_error(exc)
    if not entries:
        raise HTTPException(status_code=400, detail="No chat gets this report yet - link a group or a person, "
                                                    "or choose who gets it under Send to.")
    return {"success": True, "data": _uploads_payload(db), "sent": entries}


@router.post("/send-digest")
def send_digest_now(db: Session = Depends(get_operational_db), current_user: User = Depends(require_admin)):
    settings = _require_bot(db)
    try:
        entries = ta.send_digest(db, settings, force_when_clear=True)
    except ta.TelegramError as exc:
        raise _telegram_http_error(exc)
    if not entries:
        raise HTTPException(status_code=400, detail="No linked group or person to send to yet.")
    return {"success": True, "data": _snapshot(db), "sent": entries}


@router.put("/accounts/{account_id}/mute")
def mute_account(account_id: int, body: MuteIn, db: Session = Depends(get_operational_db),
                 current_user: User = Depends(require_admin)):
    """Stop (or restart) alerts for one Tool Renewals account."""
    settings = ta.load_settings(db)
    muted = {int(i) for i in settings.get("mutedAccounts") or []}
    if body.muted:
        muted.add(account_id)
    else:
        muted.discard(account_id)
    settings["mutedAccounts"] = sorted(muted)
    ta.save_settings(db, settings, current_user.id)
    return {"success": True, "mutedAccounts": settings["mutedAccounts"]}


@router.post("/accounts/{account_id}/notify")
def notify_account(account_id: int, db: Session = Depends(get_operational_db),
                   current_user: User = Depends(require_admin)):
    """Send one account's current position to every chat that sees it."""
    settings = _require_bot(db)
    try:
        entries = ta.notify_account(db, settings, account_id, current_user.name or current_user.email)
    except ta.TelegramError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not entries:
        raise HTTPException(status_code=400, detail="No linked group or person receives this account's alerts.")
    return {"success": True, "sent": entries}


@router.post("/diagnose")
def diagnose_connection(body: DiagnoseIn, db: Session = Depends(get_operational_db),
                        current_user: User = Depends(require_admin)):
    """Step-by-step check of this server's connection to Telegram. Uses the
    token typed in the form, else the connected bot's. Saves nothing."""
    typed = _clean_token(body.token)
    token = typed or ta.bot_token(ta.load_settings(db))  # a stored token was already accepted once
    ta._release_connection(db)   # the checks below can take 40 s and need no database
    steps = ta.diagnose(token or None, check_format=bool(typed))
    return {"success": True, "ok": all(s["ok"] is not False for s in steps),
            "tokenChecked": any(s["step"].startswith("Check your bot token") and s["ok"] is not None for s in steps),
            "steps": steps}
