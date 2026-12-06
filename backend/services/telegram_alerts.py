# services/telegram_alerts.py
"""
Telegram alerts for tool renewals and credits (Admin Queue -> Tool Renewals ->
Telegram alerts).

Three app_settings rows:
  telegram_alerts        what the admin configures: the bot token (encrypted),
                         which groups/people get messages, the digest time.
                         Only the admin API writes it.
  telegram_alerts_state  what the bot has learned and done: Telegram's update
                         offset, chats it has seen, people who linked their
                         Telegram, alert stages already sent, a short log.
                         Only this module writes it, always through
                         _update_state (re-read under a row lock, then
                         changed), so a cycle and an admin click never
                         overwrite each other's changes.
  telegram_alerts_lease  its updated_at is a lease: with several uvicorn
                         workers only one runs a cycle at a time.

A cycle (main.py, every TELEGRAM_ALERTS_INTERVAL_SECONDS):
  1. reads new bot updates (getUpdates, no webhook needed): groups the bot was
     added to, and people who opened their personal link
     (t.me/<bot>?start=<code>), which links that chat to a dashboard user
  2. once a day after digestTime (IST): the daily digest of every account
     that needs attention
  3. after that day's digest and before 21:00 IST: an instant alert for each
     account that newly reached a stage (renews in 7/3/1 days or today,
     overdue, credits low, credits used up) -- each stage is sent once

Account status comes from utils/tool_renewal_service, the same functions the
Tool Renewals tab uses, so the messages agree with the page. When the tool
itself reported a balance (utils/tool_balance), that balance is used for the
credit alerts, as the page shows it instead of the computed figure.
"""
from __future__ import annotations
from utils.safe_compare import equal_secret  # round 9 (BUG-B3-03)

import copy
import hashlib
import hmac
import html
import logging
import os
import re
import secrets
import time
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Optional

import httpx
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer, Session
from sqlalchemy.orm.attributes import flag_modified

from models_new import AppSetting, ITPortalTool, ITPortalToolCredential, User
from utils import tool_renewal_service as trs
from utils.credential_crypto import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

SETTINGS_KEY = "telegram_alerts"
STATE_KEY = "telegram_alerts_state"
LEASE_KEY = "telegram_alerts_lease"

IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
API_BASE = "https://api.telegram.org"


def api_base() -> str:
    """TELEGRAM_API_BASE lets the server reach Telegram through a relay you
    control (e.g. a Cloudflare Worker) when its own internet address is
    throttled or blocked by Telegram."""
    return ((os.getenv("TELEGRAM_API_BASE") or "").strip() or API_BASE).rstrip("/")
MESSAGE_LIMIT = 3900          # Telegram's hard limit is 4096; leave room
LEASE_HOLD = timedelta(minutes=4)
INSTANT_ALERTS_UNTIL_HOUR = 21  # IST; later alerts wait for the next digest
RENEWAL_STAGES = (7, 3, 1, 0)   # days before a manual renewal
AUTO_RENEW_STAGES = (3,)        # one heads-up before an automatic charge
SENT_KEEP_DAYS = 120
LOG_KEEP = 25
SCOPES = ("all", "assigned")

DEFAULT_SETTINGS = {
    "enabled": False,
    "botTokenEnc": None,
    "botUsername": None,
    "botName": None,
    "linkSecret": None,
    "digestEnabled": True,
    "digestTime": "09:30",
    "digestWhenClear": False,
    "instantAlerts": True,
    "instantFrom": "09:00",     # IST window for instant alerts
    "instantUntil": "21:00",
    "digestDays": [0, 1, 2, 3, 4, 5, 6],   # Mon=0 .. Sun=6
    "alertTypes": {"overdue": True, "renewal": True, "auto_renew": True, "credits_low": True, "credits_out": True},
    "reminderDays": list(RENEWAL_STAGES),  # days before a manual renewal
    "autoRenewDays": list(AUTO_RENEW_STAGES),
    "lowCreditPercent": 10,
    "staleBalanceDays": 0,      # 0 = always use the tool's reported balance
    "showCost": True,
    "mutedAccounts": [],        # company credential ids that never alert
    # Which tools/accounts alert at all. tools: {"<toolId>": {"enabled": bool,
    # "accounts": "all" | [credential ids]}}. "all" includes accounts bought
    # later; a list is exactly those accounts. Tools missing from the map
    # (added after the last save) follow newToolsIncluded.
    "tools": {},
    "newToolsIncluded": True,
    "assignedOnly": False,      # only accounts with at least one user assigned
    # "uploadsReport": the AI Library uploads report's own settings (see uploads_report_config;
    # edited in AI Library -> Telegram report, never by the Telegram alerts screen).
    "groups": [],   # [{chatId, title, enabled, topics: all|renewals|credits}]
    "people": [],   # [{userId, scope: all|assigned, enabled, topics}]
}


class TelegramError(RuntimeError):
    def __init__(self, message: str, *, migrate_to=None, status: Optional[int] = None,
                 retry_after: Optional[int] = None):
        super().__init__(message)
        self.migrate_to = migrate_to
        self.status = status
        self.retry_after = retry_after  # seconds, when Telegram rate-limits (HTTP 429)


# A bot token as BotFather issues it: "<digits>:<35-ish url-safe chars>".
TOKEN_PATTERN = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,50}$")
# Answer well before the browser's 15 s request timeout, so the admin always
# sees Telegram's real problem instead of a bare "timeout exceeded".
API_TIMEOUT_SECONDS = 10
RATE_LIMIT_WAIT_MAX = 5  # wait out a 429 inside a send only when it's this short
# Background work has no browser waiting on it, so it can give a slow
# Telegram much longer (run_cycle sets this for its own thread).
BACKGROUND_TIMEOUT_SECONDS = 30
VERIFY_TIMEOUT_SECONDS = 60
_call_timeout: ContextVar[float] = ContextVar("telegram_call_timeout", default=API_TIMEOUT_SECONDS)


# ── Settings / state storage ─────────────────────────────────────────────


def _row(db: Session, key: str, *, lock: bool = False) -> Optional[AppSetting]:
    query = db.query(AppSetting).filter(AppSetting.key == key)
    if lock:
        query = query.with_for_update()
    return query.first()


def _ensure_row(db: Session, key: str, value: dict, *, updated_at: Optional[datetime] = None) -> None:
    if _row(db, key) is not None:
        return
    try:
        with db.begin_nested():
            row = AppSetting(key=key, value_json=value)
            if updated_at is not None:
                row.updated_at = updated_at
            db.add(row)
    except IntegrityError:
        pass  # another worker created it first
    db.commit()


def load_settings(db: Session) -> dict:
    row = _row(db, SETTINGS_KEY)
    value = dict(DEFAULT_SETTINGS)
    value.update((row.value_json or {}) if row else {})
    return value


def save_settings(db: Session, value: dict, user_id: Optional[int] = None) -> dict:
    """Admin writes (plus the bot name, once verify_bot fetches it). Always keeps a
    link secret so personal links stay stable."""
    merged = dict(DEFAULT_SETTINGS)
    merged.update(value)
    if not merged.get("linkSecret"):
        merged["linkSecret"] = secrets.token_hex(16)
    row = _row(db, SETTINGS_KEY, lock=True)
    if row is None:
        db.add(AppSetting(key=SETTINGS_KEY, value_json=merged, updated_by_user_id=user_id))
    else:
        row.value_json = copy.deepcopy(merged)
        flag_modified(row, "value_json")
        if user_id is not None:  # the background check keeps the last admin's name
            row.updated_by_user_id = user_id
    db.commit()
    return merged


def load_state(db: Session) -> dict:
    row = _row(db, STATE_KEY)
    return dict((row.value_json or {}) if row else {})


def _update_state(db: Session, change: Callable[[dict], None]) -> dict:
    """Re-read the state under a row lock, apply `change`, save. Every state
    write goes through here so concurrent writers merge instead of clobbering."""
    _ensure_row(db, STATE_KEY, {})
    row = _row(db, STATE_KEY, lock=True)
    # Deep copy: nested dicts (links, chats) changed in place would otherwise
    # still be the loaded objects, and the JSON column would look unchanged.
    state = copy.deepcopy(row.value_json or {})
    change(state)
    row.value_json = state
    flag_modified(row, "value_json")
    db.commit()
    return state


def _acquire_lease(db: Session, now: datetime) -> bool:
    _ensure_row(db, LEASE_KEY, {}, updated_at=datetime(2000, 1, 1))
    result = db.execute(
        update(AppSetting)
        .where(AppSetting.key == LEASE_KEY, AppSetting.updated_at < now - LEASE_HOLD)
        .values(updated_at=now)
    )
    db.commit()
    return result.rowcount == 1


def bot_token(settings: dict) -> Optional[str]:
    try:
        return decrypt_secret(settings.get("botTokenEnc"))
    except RuntimeError:
        logger.warning("Telegram bot token can't be decrypted (encryption key changed?)")
        return None


# ── Telegram Bot API ─────────────────────────────────────────────────────


def telegram_call(token: str, method: str, payload: Optional[dict] = None,
                  timeout: Optional[float] = None) -> object:
    timeout = timeout or _call_timeout.get()
    # TELEGRAM_PROXY (e.g. http://user:pass@proxy:3128) for a server whose
    # network blocks api.telegram.org; HTTPS_PROXY is honoured as usual too.
    proxy = (os.getenv("TELEGRAM_PROXY") or "").strip() or None
    try:
        response = httpx.post(f"{api_base()}/bot{token}/{method}", json=payload or {},
                              timeout=httpx.Timeout(timeout, connect=min(6.0, timeout)), proxy=proxy)
    except httpx.ConnectTimeout:
        raise TelegramError(
            "Couldn't connect to api.telegram.org within 6 seconds. This server's network (firewall, proxy "
            "or VPN) may be blocking Telegram. Use “Diagnose connection” for details.", status=504) from None
    except httpx.TimeoutException:
        raise TelegramError(
            f"Connected to Telegram, but it didn't answer within {timeout:g} seconds. Try again in a minute, "
            "or use “Diagnose connection” for details.", status=504) from None
    except ImportError:
        raise TelegramError("TELEGRAM_PROXY is a SOCKS proxy, which needs one more package: "
                            "pip install socksio (then restart the backend).", status=502) from None
    except httpx.HTTPError as exc:
        # Never str(exc): it can carry the URL, which carries the token.
        raise TelegramError(f"Could not reach Telegram ({exc.__class__.__name__}). Check this server's "
                            "internet access to api.telegram.org.", status=502) from None
    try:
        body = response.json()
    except ValueError:
        raise TelegramError(f"Telegram answered HTTP {response.status_code}", status=response.status_code) from None
    if not body.get("ok"):
        params = body.get("parameters") or {}
        retry_after = params.get("retry_after")
        description = body.get("description") or f"HTTP {response.status_code}"
        if response.status_code == 429 and retry_after:
            description = (f"Telegram is limiting requests for this bot right now. "
                           f"Wait {int(retry_after)} seconds, then try again.")
        raise TelegramError(description, migrate_to=params.get("migrate_to_chat_id"),
                            status=response.status_code,
                            retry_after=int(retry_after) if retry_after else None)
    return body.get("result")


def get_bot_info(token: str, timeout: Optional[float] = None) -> dict:
    me = telegram_call(token, "getMe", timeout=timeout)
    return {"username": me.get("username"), "name": me.get("first_name")}


def verify_bot(db: Session, settings: dict, timeout: float = VERIFY_TIMEOUT_SECONDS) -> bool:
    """A token saved while Telegram was slow or rate-limiting has no bot name
    yet: fetch it, giving Telegram up to `timeout` seconds. A token Telegram
    rejects is reported as invalid. Returns True once the bot is known."""
    if settings.get("botUsername"):
        return True
    token = bot_token(settings)
    if not token:
        return False
    _release_connection(db)
    try:
        info = get_bot_info(token, timeout=timeout)
    except TelegramError as exc:
        if exc.status in (401, 404):
            raise TelegramError("Telegram says the saved token isn't valid. Copy it again from @BotFather "
                                "and connect it again.", status=400) from None
        raise
    fresh = load_settings(db)
    if bot_token(fresh) == token:  # the admin didn't change it meanwhile
        fresh.update({"botUsername": info["username"], "botName": info["name"]})
        save_settings(db, fresh)
        settings.update(fresh)
    return True


def diagnose(token: Optional[str], *, check_format: bool = True) -> list[dict]:
    """Step-by-step check of this server's path to Telegram, for the admin
    page: DNS, reaching the API at all (with a dummy token), then the real
    token with a longer wait. Never returns or logs the token."""
    import socket

    steps: list[dict] = []

    def step(name: str, fn):
        started = time.monotonic()
        try:
            detail = fn()
            steps.append({"step": name, "ok": True, "detail": detail, "seconds": round(time.monotonic() - started, 2)})
            return True
        except Exception as exc:  # noqa: BLE001 - every failure is a finding here
            message = str(exc) if isinstance(exc, (TelegramError, OSError)) else exc.__class__.__name__
            steps.append({"step": name, "ok": False, "detail": message[:300],
                          "seconds": round(time.monotonic() - started, 2)})
            return False

    from urllib.parse import urlparse
    host = urlparse(api_base()).hostname or "api.telegram.org"

    def dns():
        addresses = sorted({a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
        return ", ".join(addresses)

    def reach():
        try:
            telegram_call("123456789:" + "A" * 35, "getMe", timeout=15)
        except TelegramError as exc:
            if exc.status == 401:
                return "Telegram answered"
            raise
        return "Telegram answered"

    def real_token():
        try:
            info = telegram_call(token, "getMe", timeout=25)
        except TelegramError as exc:
            if exc.status in (401, 404):
                raise TelegramError("Telegram says this token isn't valid. Copy it again from @BotFather.") from None
            if exc.retry_after or exc.status == 504:
                # The dummy request above was answered at once, so this server
                # reaches Telegram fine: Telegram itself is holding back this
                # bot's requests (it does this to some newly created bots, and
                # under its own rate limits). Nothing to fix on this side.
                raise TelegramError(
                    f"{exc} Telegram answered this server at once for a test request, so your connection is "
                    "fine: Telegram itself is holding back requests for this bot. This happens on Telegram's "
                    "side (for example to newly created bots). Your token is saved if you pressed Connect, and "
                    "RMW eye keeps retrying in the background; it connects by itself once Telegram lets it.",
                    status=exc.status, retry_after=exc.retry_after) from None
            raise
        return f"Token works: @{info.get('username')}"

    proxy = (os.getenv("TELEGRAM_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or "").strip()
    route = "through a proxy" if proxy else "direct"
    if host != "api.telegram.org":
        route += f", via relay {host}"
    steps.append({"step": "Route to Telegram", "ok": True, "detail": route.capitalize(), "seconds": 0})
    if step(f"Find {host} (DNS)", dns) and step("Reach Telegram from this server", reach):
        if not token:
            steps.append({"step": "Check your bot token", "ok": None, "seconds": 0,
                          "detail": "Skipped: paste the token above to check it as well."})
        else:
            if not check_format or TOKEN_PATTERN.match(token):
                step("Check your bot token (waits up to 25 s)", real_token)
            else:
                steps.append({"step": "Check your bot token", "ok": False, "seconds": 0,
                              "detail": "That doesn't look like a bot token (123456789:AAH…)."})
    return steps


def _chunks(text: str) -> list[str]:
    """Split on line breaks so no message passes Telegram's size limit and no
    HTML tag is cut in half (every tag here opens and closes on one line)."""
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > MESSAGE_LIMIT:  # a single huge line: hard split
            parts.append(line[:MESSAGE_LIMIT])
            line = line[MESSAGE_LIMIT:]
        if current and len(current) + 1 + len(line) > MESSAGE_LIMIT:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


def send_message(token: str, chat_id, text: str) -> object:
    """Send HTML text to one chat. Returns the chat id that worked: a group
    upgraded to a supergroup gets a new id, which Telegram tells us once."""
    for part in _chunks(text):
        payload = {"chat_id": chat_id, "text": part, "parse_mode": "HTML", "disable_web_page_preview": True}
        try:
            telegram_call(token, "sendMessage", payload)
        except TelegramError as exc:
            if exc.migrate_to:
                chat_id = exc.migrate_to
            elif exc.retry_after and exc.retry_after <= RATE_LIMIT_WAIT_MAX:
                time.sleep(exc.retry_after)  # a short flood wait: ride it out once
            else:
                raise
            telegram_call(token, "sendMessage", {**payload, "chat_id": chat_id})
    return chat_id


# ── Personal links ───────────────────────────────────────────────────────


def link_code(settings: dict, user_id: int) -> Optional[str]:
    secret = settings.get("linkSecret")
    if not secret:
        return None
    sig = hmac.new(secret.encode(), str(int(user_id)).encode(), hashlib.sha256).hexdigest()[:12]
    return f"u{int(user_id)}_{sig}"


def link_url(settings: dict, user_id: int) -> Optional[str]:
    code = link_code(settings, user_id)
    username = settings.get("botUsername")
    return f"https://t.me/{username}?start={code}" if code and username else None


def _user_from_code(settings: dict, code: str) -> Optional[int]:
    code = (code or "").strip()
    if not code.startswith("u") or "_" not in code:
        return None
    try:
        user_id = int(code[1:].split("_", 1)[0])
    except ValueError:
        return None
    expected = link_code(settings, user_id)
    return user_id if expected and equal_secret(expected, code) else None  # round 9 (BUG-B3-03)


def _chat_title(chat: dict) -> str:
    if chat.get("title"):
        return chat["title"]
    name = " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p)
    return name or (f"@{chat['username']}" if chat.get("username") else str(chat.get("id")))


def poll_updates(db: Session, settings: dict) -> dict:
    """Read the bot's new updates once (no long polling): remember chats,
    link people who opened their personal link, greet new groups. Telegram
    keeps unread updates for 24 hours, so the cycle calling this every few
    minutes never misses one."""
    token = bot_token(settings)
    if not token:
        return {"updates": 0}
    offset = int(load_state(db).get("updateOffset") or 0)
    _release_connection(db)
    updates = telegram_call(token, "getUpdates", {
        "offset": offset, "timeout": 0, "allowed_updates": ["message", "my_chat_member"],
    }) or []
    if not updates:
        return {"updates": 0}

    now_iso = datetime.utcnow().isoformat() + "Z"
    seen: dict[str, dict] = {}
    links: dict[str, dict] = {}
    migrations: dict[str, object] = {}
    replies: list[tuple[object, str]] = []
    last_id = offset - 1

    def remember(chat: dict, **extra):
        key = str(chat["id"])
        entry = seen.get(key) or {}
        entry.update({"chatId": chat["id"], "type": chat.get("type"), "title": _chat_title(chat),
                      "username": chat.get("username"), "seenAt": now_iso})
        entry.update(extra)
        seen[key] = entry

    for item in updates:
        last_id = max(last_id, int(item.get("update_id") or 0))
        member = item.get("my_chat_member")
        if member and member.get("chat"):
            chat = member["chat"]
            status = (member.get("new_chat_member") or {}).get("status")
            old_status = (member.get("old_chat_member") or {}).get("status")
            removed = status in ("left", "kicked")
            remember(chat, removed=removed)
            if not removed and old_status in ("left", "kicked", None) and chat.get("type") != "private":
                replies.append((chat["id"],
                                "👋 <b>RMW eye bot added.</b>\nAn admin can now choose this group in "
                                "<i>Admin Queue → Tool Renewals → Telegram alerts</i> to get tool renewal and credit alerts here."))
        message = item.get("message")
        if not message or not message.get("chat"):
            continue
        chat = message["chat"]
        if message.get("migrate_to_chat_id"):
            migrations[str(chat["id"])] = message["migrate_to_chat_id"]
        remember(chat, removed=False)
        text = (message.get("text") or "").strip()
        if chat.get("type") == "private" and text.startswith("/start"):
            parts = text.split(maxsplit=1)
            user_id = _user_from_code(settings, parts[1]) if len(parts) > 1 else None
            user = db.query(User).filter(User.id == user_id, User.is_deleted == False).first() if user_id else None  # noqa: E712
            if user:
                links[str(user.id)] = {"chatId": chat["id"], "telegramName": _chat_title(chat), "linkedAt": now_iso}
                replies.append((chat["id"],
                                f"✅ Linked to RMW eye as <b>{html.escape(user.name or user.email)}</b>.\n"
                                "You'll get tool renewal and credit alerts here."))
            else:
                replies.append((chat["id"],
                                "👋 Hi! To get RMW eye alerts here, open the personal link your admin "
                                "sends you (Admin Queue → Tool Renewals → Telegram alerts)."))

    def change(state: dict):
        state["updateOffset"] = max(int(state.get("updateOffset") or 0), last_id + 1)
        chats = state.setdefault("chats", {})
        for key, entry in seen.items():
            chats[key] = {**chats.get(key, {}), **entry}
        for old, new in migrations.items():
            state.setdefault("migrations", {})[old] = new
            if old in chats:
                chats[old]["removed"] = True
        people_links = state.setdefault("links", {})
        for user_id, link in links.items():
            # One chat belongs to one person: a re-link moves it.
            for other in [k for k, v in people_links.items() if v.get("chatId") == link["chatId"]]:
                people_links.pop(other, None)
            people_links[user_id] = link

    _update_state(db, change)
    for chat_id, text in replies:
        try:
            send_message(token, chat_id, text)
        except TelegramError as exc:
            logger.info("Telegram reply to %s failed: %s", chat_id, exc)
    return {"updates": len(updates), "linked": len(links), "chats": len(seen)}


# ── Rules (admin options) ────────────────────────────────────────────────

ALERT_TYPES = ("overdue", "renewal", "auto_renew", "credits_low", "credits_out")
TOPIC_OF = {"overdue": "renewals", "renewal": "renewals", "auto_renew": "renewals",
            "credits_low": "credits", "credits_out": "credits"}
TOPICS = ("all", "renewals", "credits")


def _hhmm(value, default: tuple) -> tuple:
    try:
        hour, minute = (int(p) for p in str(value).split(":", 1))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (TypeError, ValueError):
        pass
    return default


def _days(value, default, upper: int) -> tuple:
    if value is None:
        value = default
    try:
        days = {int(d) for d in value if 0 <= int(d) <= upper}
    except (TypeError, ValueError):
        days = set(default)
    return tuple(sorted(days, reverse=True))


def rules(settings: Optional[dict]) -> SimpleNamespace:
    """The admin's options with defaults filled in and values clamped."""
    settings = settings or {}
    types = settings.get("alertTypes") or {}
    try:
        low_percent = min(90, max(1, int(settings.get("lowCreditPercent") or 10)))
    except (TypeError, ValueError):
        low_percent = 10
    try:
        stale_days = min(60, max(0, int(settings.get("staleBalanceDays") or 0)))
    except (TypeError, ValueError):
        stale_days = 0
    digest_days = settings.get("digestDays")
    try:
        digest_set = set(range(7)) if digest_days is None else {int(d) for d in digest_days if 0 <= int(d) <= 6}
    except (TypeError, ValueError):
        digest_set = set(range(7))
    return SimpleNamespace(
        types={t: bool(types.get(t, True)) for t in ALERT_TYPES},
        reminder_days=_days(settings.get("reminderDays"), RENEWAL_STAGES, 60),
        auto_days=_days(settings.get("autoRenewDays"), AUTO_RENEW_STAGES, 30),
        low_share=low_percent / 100,
        stale_days=stale_days,
        show_cost=bool(settings.get("showCost", True)),
        muted={int(i) for i in settings.get("mutedAccounts") or [] if str(i).lstrip("-").isdigit()},
        instant_from=_hhmm(settings.get("instantFrom"), (9, 0)),
        instant_until=_hhmm(settings.get("instantUntil"), (INSTANT_ALERTS_UNTIL_HOUR, 0)),
        digest_days=digest_set,
        tools={str(k): v for k, v in (settings.get("tools") or {}).items() if isinstance(v, dict)},
        new_tools=bool(settings.get("newToolsIncluded", True)),
        assigned_only=bool(settings.get("assignedOnly", False)),
    )


# ── Accounts and what needs attention ────────────────────────────────────

_CREDENTIAL_ATTRS = [attr.key for attr in sa_inspect(ITPortalToolCredential).column_attrs]


def _detached(credential: ITPortalToolCredential) -> SimpleNamespace:
    # Rolling an auto-renewal forward in memory must never be written back
    # here; the Tool Renewals page does that (and audits it) when opened.
    return SimpleNamespace(**{key: getattr(credential, key) for key in _CREDENTIAL_ATTRS})


def _account_label(credential: ITPortalToolCredential) -> str:
    try:
        identifier = decrypt_secret(credential.login_identifier_encrypted)
    except RuntimeError:
        identifier = None
    return identifier or f"Saved login #{credential.id}"


def _assigned_users(db: Session, credential_ids: list[int]) -> dict[int, set[int]]:
    """{company credential id: user ids with an active seat on it}, using each
    person's newest seat row per tool, as the Tool Renewals tab counts them."""
    if not credential_ids:
        return {}
    rows = (
        db.query(ITPortalToolCredential.tool_id, ITPortalToolCredential.user_id,
                 ITPortalToolCredential.linked_credential_id, ITPortalToolCredential.is_active)
        .filter(ITPortalToolCredential.scope == "user", ITPortalToolCredential.user_id.isnot(None))
        .order_by(ITPortalToolCredential.updated_at.desc(), ITPortalToolCredential.created_at.desc())
        .all()
    )
    wanted = set(credential_ids)
    newest: dict[tuple[int, int], tuple] = {}
    for row in rows:
        newest.setdefault((row.tool_id, row.user_id), row)
    out: dict[int, set[int]] = {}
    for row in newest.values():
        if row.is_active and row.linked_credential_id in wanted:
            out.setdefault(row.linked_credential_id, set()).add(int(row.user_id))
    return out


def _older_than(iso: Optional[str], days: int) -> bool:
    if not iso or days <= 0:
        return False
    try:
        seen = datetime.fromisoformat(iso.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return False
    return datetime.utcnow() - seen > timedelta(days=days)


def in_alert_scope(rule: SimpleNamespace, tool_id: int, account_id: int, assigned_count: int) -> bool:
    """Whether the admin's tool/account choices include this account."""
    if rule.assigned_only and not assigned_count:
        return False
    tool_rule = rule.tools.get(str(tool_id))
    if tool_rule is None:
        return rule.new_tools
    if not tool_rule.get("enabled", True):
        return False
    accounts = tool_rule.get("accounts", "all")
    if accounts in (None, "all"):
        return True  # every account of the tool, including ones bought later
    try:
        return int(account_id) in {int(a) for a in accounts}
    except (TypeError, ValueError):
        return True


def collect_accounts(db: Session, settings: Optional[dict] = None, today: Optional[date] = None,
                     account_id: Optional[int] = None) -> list[dict]:
    """Every active company account (or just `account_id`) with its renewal
    and credit position under the admin's rules."""
    from utils.tool_balance import safe_latest_balances, serialize_snapshot

    rule = rules(settings)
    today = today or datetime.utcnow().date()
    query = (
        db.query(ITPortalToolCredential, ITPortalTool.name)
        .join(ITPortalTool, ITPortalTool.id == ITPortalToolCredential.tool_id)
        .filter(ITPortalToolCredential.scope == "company", ITPortalToolCredential.is_active.is_(True),
                ITPortalTool.is_active.is_(True))
    )
    if account_id is not None:
        query = query.filter(ITPortalToolCredential.id == account_id)
    rows = query.all()
    ids = [cred.id for cred, _ in rows]
    live_by_id = safe_latest_balances(db, ids)
    seats = _assigned_users(db, ids)
    accounts = []
    for cred, tool_name in rows:
        acct = _detached(cred)
        trs.process_auto_renewal(db, acct, today)
        plan = trs.normalize_renewal_type(acct.renewal_type)
        if plan == trs.NOT_PURCHASED:
            continue
        rate = trs.get_current_rate(db, cred.id) if acct.credit_enabled else None
        usage = trs.credit_usage(db, acct, rate=rate, today=today) if rate is not None else None
        status = trs.calculate_renewal_status(acct, usage["remaining"] if usage else None, today=today,
                                              total_credits=usage["total"] if usage else None)

        credits = None
        live = serialize_snapshot(live_by_id.get(cred.id))
        if live and live.get("total") is not None and not _older_than(live.get("lastSeenAt"), rule.stale_days):
            # What the tool reported wins, as on the page (unless the admin
            # chose to ignore balances older than N days).
            total = live.get("periodTotal")
            credits = {"left": float(live["total"]), "total": float(total) if total else None,
                       "live": True, "stale": bool(live.get("stale")), "seenAt": live.get("lastSeenAt"),
                       "period": f"{total}:{live.get('renewsAt') or ''}"}
        elif usage is not None:
            credits = {"left": usage["remaining"], "total": usage["total"], "live": False, "stale": False,
                       "seenAt": None, "period": usage["periodStart"].isoformat() if usage["periodStart"] else ""}
        credit_state = None
        if credits and credits["total"]:
            share = credits["left"] / credits["total"]
            credit_state = "out" if credits["left"] <= 0 else "low" if share <= rule.low_share else None
        elif credits and credits["left"] <= 0:
            credit_state = "out"

        accounts.append({
            "id": cred.id,
            "toolId": cred.tool_id,
            "tool": tool_name,
            "account": _account_label(cred),
            "plan": plan,
            "planLabel": trs.plan_label(plan),
            "autoRenew": bool(acct.auto_renew) and plan in trs.PLAN_PERIOD_MONTHS,
            "cost": float(acct.tool_cost) if acct.tool_cost is not None and plan not in trs.NO_COST_TYPES else None,
            "renewalDate": acct.renewal_date,
            "daysLeft": status.get("daysLeft"),
            "status": status.get("status"),
            "credits": credits,
            "creditState": credit_state,
            "assignedUserIds": sorted(seats.get(cred.id, set())),
            # Muted from the row, or outside the tool/account choices: either
            # way no automatic alert (a manual "Send now" still works).
            "muted": cred.id in rule.muted
            or not in_alert_scope(rule, cred.tool_id, cred.id, len(seats.get(cred.id, ()))),
        })
    accounts.sort(key=lambda a: (a["tool"].lower(), a["account"].lower()))
    return accounts


def _stage(days_left: int, stages: tuple) -> Optional[int]:
    reached = [s for s in stages if days_left <= s]
    return min(reached) if reached else None


def account_alerts(account: dict, settings: Optional[dict] = None, *, include_muted: bool = False) -> list[dict]:
    """The conditions this account is in right now that the rules alert on,
    each with a dedupe key that changes when the situation does (a new
    renewal date or stage, a new credit period)."""
    if account.get("muted") and not include_muted:
        return []
    rule = rules(settings)
    alerts = []
    days = account["daysLeft"]
    renewal = account["renewalDate"].isoformat() if account["renewalDate"] else ""
    if account["status"] == trs.STATUS_RENEWAL_REQUIRED:
        alerts.append({"kind": "overdue", "rank": 0, "key": f"overdue:{account['id']}:{renewal}"})
    elif days is not None and days >= 0:
        stages = rule.auto_days if account["autoRenew"] else rule.reminder_days
        stage = _stage(days, stages)
        if stage is not None:
            alerts.append({"kind": "auto_renew" if account["autoRenew"] else "renewal",
                           "rank": 2 if days <= 1 else 3 if days <= 3 else 5,
                           "key": f"renew:{account['id']}:{renewal}:{stage}"})
    if account["creditState"]:
        period = account["credits"]["period"]
        alerts.append({"kind": f"credits_{account['creditState']}",
                       "rank": 1 if account["creditState"] == "out" else 4,
                       "key": f"credits_{account['creditState']}:{account['id']}:{period}"})
    return [a for a in alerts if rule.types.get(a["kind"], True)]


def _topic_ok(alert: dict, topics: Optional[str]) -> bool:
    return topics in (None, "", "all") or TOPIC_OF.get(alert["kind"]) == topics


# ── Message text ─────────────────────────────────────────────────────────


def _num(value) -> str:
    return f"{value:,.0f}"


def _money(value) -> str:
    return f"₹{value:,.0f}" if value is not None else ""


def _day(value: date) -> str:
    return f"{value.day} {value.strftime('%b')}"


def _ago(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        seen = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    hours = (datetime.now(timezone.utc) - seen).total_seconds() / 3600
    return f"{max(1, round(hours))}h ago" if hours < 48 else f"{round(hours / 24)}d ago"


def _relative(days: int) -> str:
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days == -1:
        return "yesterday"
    return f"in {days} days" if days > 0 else f"{-days} days ago"


def _who(account: dict) -> str:
    return f"<b>{html.escape(account['tool'])}</b> · {html.escape(account['account'])}"


def _credits_text(account: dict) -> str:
    credits = account["credits"]
    of = f" of {_num(credits['total'])}" if credits.get("total") else ""
    pct = f" ({credits['left'] / credits['total'] * 100:.1f}%)" if credits.get("total") else ""
    source = ""
    if credits.get("live"):
        source = f" · updated {_ago(credits.get('seenAt'))}" + (" (may be out of date)" if credits.get("stale") else "")
    return f"{_num(credits['left'])}{of} left{pct}{source}"


def alert_line(account: dict, alert: dict, show_cost: bool = True) -> str:
    kind = alert["kind"]
    cost = f" · {_money(account['cost'])}" if show_cost and account["cost"] is not None else ""
    days = account["daysLeft"]
    if kind == "overdue":
        return f"🔴 {_who(account)} — renewal overdue, was due {_day(account['renewalDate'])} ({_relative(days)}){cost}"
    if kind == "renewal":
        return f"🟠 {_who(account)} — renew {_relative(days)} ({_day(account['renewalDate'])}){cost}"
    if kind == "auto_renew":
        return f"🔵 {_who(account)} — auto-renews {_relative(days)} ({_day(account['renewalDate'])}){cost}"
    icon, what = ("⛔", "credits used up") if kind == "credits_out" else ("🟡", "credits low")
    return f"{icon} {_who(account)} — {what}: {_credits_text(account)}"


def status_line(account: dict, show_cost: bool = True) -> str:
    """One account's position when nothing is wrong with it (manual send)."""
    parts = [_who(account), html.escape(account["planLabel"])]
    if account["renewalDate"] and account["daysLeft"] is not None:
        verb = "auto-renews" if account["autoRenew"] else "renews"
        parts.append(f"{verb} {_day(account['renewalDate'])} ({_relative(account['daysLeft'])})")
    if account["credits"]:
        parts.append(f"credits {_credits_text(account)}")
    if show_cost and account["cost"] is not None:
        parts.append(_money(account["cost"]))
    return "✅ " + " · ".join(parts)


def _dashboard_hint() -> str:
    base = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    where = "Admin Queue → Tool Renewals"
    return f'<a href="{html.escape(base)}/dashboard/admin-queue">{where}</a>' if base.startswith("http") else where


def build_digest(accounts: list[dict], *, today_ist: date, when_clear: bool, personal: bool = False,
                 settings: Optional[dict] = None, topics: str = "all") -> Optional[str]:
    rule = rules(settings)
    overdue, renewing, credit_lines = [], [], []
    renew_cost = 0.0
    for account in accounts:
        for alert in account_alerts(account, settings):
            if not _topic_ok(alert, topics):
                continue
            line = alert_line(account, alert, rule.show_cost)
            if alert["kind"] == "overdue":
                overdue.append((alert["rank"], line))
            elif alert["kind"] in ("renewal", "auto_renew"):
                renewing.append((account["daysLeft"], line))
                renew_cost += account["cost"] or 0
            else:
                credit_lines.append((alert["rank"], line))
        # Auto-renewals within the week that haven't reached an alert stage
        # yet still belong in the week's outlook.
        days = account["daysLeft"]
        stage = _stage(days, rule.auto_days) if days is not None and days >= 0 else None
        if (account["autoRenew"] and not account.get("muted") and rule.types["auto_renew"]
                and _topic_ok({"kind": "auto_renew"}, topics)
                and days is not None and 0 <= days <= trs.DUE_SOON_DAYS and stage is None
                and account["status"] != trs.STATUS_RENEWAL_REQUIRED):
            renewing.append((days, alert_line(account, {"kind": "auto_renew"}, rule.show_cost)))
            renew_cost += account["cost"] or 0
    if not (overdue or renewing or credit_lines) and not when_clear:
        return None

    title = "Your tool renewals & credits" if personal else "Tool renewals & credits"
    lines = [f"🔔 <b>RMW eye · {title}</b>", today_ist.strftime("%a %d %b %Y")]
    if not (overdue or renewing or credit_lines):
        lines += ["", "✅ All clear — no renewal is coming up and no account is low on credits."]
        return "\n".join(lines)
    if overdue:
        lines += ["", f"<b>Overdue ({len(overdue)})</b>"] + [l for _, l in sorted(overdue)]
    if renewing:
        total = f" · {_money(renew_cost)}" if renew_cost and rule.show_cost else ""
        lines += ["", f"<b>Renewing soon ({len(renewing)}){total}</b>"] + [l for _, l in sorted(renewing)]
    if credit_lines:
        lines += ["", f"<b>Credits ({len(credit_lines)})</b>"] + [l for _, l in sorted(credit_lines)]
    lines += ["", f"Open {_dashboard_hint()}"]
    return "\n".join(lines)


# ── AI Library uploads report (user requests, 2026-12-01) ──────────────────
#
# Its own Telegram message, set up in AI Library -> Telegram report (admins). Everything
# is in settings["uploadsReport"] (UPLOADS_REPORT_DEFAULTS below): when it goes (time,
# days), which period it covers, what it shows, who is expected to upload, which clients
# count and which chats get it. The Telegram alerts screen saves only its own keys, so it
# never overwrites this block.

UPLOADS_PERIODS = ("today", "window", "yesterday", "since_last", "this_week", "last_7_days", "this_month", "last_30_days")
UPLOADS_INCLUDE_DEFAULTS = {
    "totals": True,          # "5 files · 1.2 GB · 3 uploaders"
    "people": True,          # the Uploaded list
    "peopleFiles": True,     # ... with each person's file count
    "peopleSize": True,      # ... and size
    "peopleClients": True,   # ... and their clients
    "clients": True,         # the By client list
    "clientFiles": True,     # ... with file counts
    "clientSize": True,      # ... and size
    "clientPeople": True,    # ... and how many people
    "missing": True,         # the Did not upload list
    "fileNames": False,      # file names under each person
}
UPLOADS_REPORT_DEFAULTS = {
    "enabled": True,
    "time": "18:30",                 # IST
    "days": [0, 1, 2, 3, 4, 5],      # Mon..Sat
    "period": "today",
    "windowFrom": "09:00",           # period "window": from this time today until the report time
    "title": "AI Library uploads",
    "include": dict(UPLOADS_INCLUDE_DEFAULTS),
    "maxFileNames": 10,              # per person, when fileNames is on
    "expected": "access",            # "access": people with the AI Library Section Access grant; "selected": userIds
    "userIds": [],
    "clients": "all",                # "all" or "selected": clientIds only
    "clientIds": [],
    "recipients": "everything",      # "everything": chats that get every alert; "selected": chatIds
    "chatIds": [],
}
PERIOD_LABELS = {
    "today": "Today", "window": "Working hours", "yesterday": "Yesterday", "since_last": "Since the last report",
    "this_week": "This week", "last_7_days": "Last 7 days", "this_month": "This month", "last_30_days": "Last 30 days",
}


def uploads_report_config(settings: Optional[dict]) -> dict:
    """The report's settings with defaults filled in and bad values replaced."""
    raw = (settings or {}).get("uploadsReport")
    raw = raw if isinstance(raw, dict) else {}
    cfg = copy.deepcopy(UPLOADS_REPORT_DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if k in UPLOADS_REPORT_DEFAULTS and k != "include"})
    include = raw.get("include") if isinstance(raw.get("include"), dict) else {}
    cfg["include"] = {k: bool(include.get(k, d)) for k, d in UPLOADS_INCLUDE_DEFAULTS.items()}
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["time"] = "%02d:%02d" % _hhmm(cfg.get("time"), (18, 30))
    cfg["windowFrom"] = "%02d:%02d" % _hhmm(cfg.get("windowFrom"), (9, 0))
    days = cfg["days"] if isinstance(cfg["days"], list) else UPLOADS_REPORT_DEFAULTS["days"]
    cfg["days"] = sorted({int(d) for d in days if isinstance(d, int) and 0 <= d <= 6})
    if cfg["period"] not in UPLOADS_PERIODS:
        cfg["period"] = "today"
    cfg["title"] = (str(cfg.get("title") or "").strip() or UPLOADS_REPORT_DEFAULTS["title"])[:80]
    try:
        cfg["maxFileNames"] = max(1, min(50, int(cfg.get("maxFileNames") or 10)))
    except (TypeError, ValueError):
        cfg["maxFileNames"] = 10
    for key, choices in (("expected", ("access", "selected")), ("clients", ("all", "selected")),
                         ("recipients", ("everything", "selected"))):
        if cfg[key] not in choices:
            cfg[key] = choices[0]
    for key in ("userIds", "clientIds"):
        cfg[key] = sorted({int(v) for v in (cfg[key] if isinstance(cfg[key], list) else []) if str(v).lstrip("-").isdigit()})
    cfg["chatIds"] = [str(v) for v in (cfg["chatIds"] if isinstance(cfg["chatIds"], list) else []) if str(v).strip()][:50]
    return cfg


def _ist_midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=IST)


def report_window(cfg: dict, now_ist: datetime, last_sent_at: Optional[str] = None) -> tuple[datetime, datetime, str]:
    """(start, end, label) in IST for the report's period, ending at now_ist."""
    today = now_ist.date()
    period = cfg.get("period", "today")
    end = now_ist
    if period == "yesterday":
        start, end = _ist_midnight(today - timedelta(days=1)), _ist_midnight(today)
        label = (today - timedelta(days=1)).strftime("%a %d %b %Y")
        return start, end, label
    if period == "window":
        hour, minute = _hhmm(cfg.get("windowFrom"), (9, 0))
        start = datetime(today.year, today.month, today.day, hour, minute, tzinfo=IST)
        if start > now_ist:                      # sent before the window opens: yesterday's window
            start -= timedelta(days=1)
    elif period == "since_last":
        start = _ist_midnight(today)
        if last_sent_at:
            try:
                start = datetime.fromisoformat(last_sent_at.rstrip("Z")).replace(tzinfo=timezone.utc).astimezone(IST)
            except ValueError:
                pass
    elif period == "this_week":
        start = _ist_midnight(today - timedelta(days=today.weekday()))
    elif period == "last_7_days":
        start = _ist_midnight(today - timedelta(days=6))
    elif period == "this_month":
        start = _ist_midnight(today.replace(day=1))
    elif period == "last_30_days":
        start = _ist_midnight(today - timedelta(days=29))
    else:                                        # today
        start = _ist_midnight(today)
    if start.date() == end.date():
        label = f"{start.strftime('%a %d %b %Y')}, {start.strftime('%I:%M %p').lstrip('0')}–{end.strftime('%I:%M %p').lstrip('0')}"
        if period == "today":
            label = f"{start.strftime('%a %d %b %Y')} (until {end.strftime('%I:%M %p').lstrip('0')})"
    else:
        label = f"{start.strftime('%d %b')} – {end.strftime('%d %b %Y')}"
    return start, end, label


def _size(num_bytes) -> str:
    value = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _utc_naive(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def collect_uploads(db: Session, day: Optional[date] = None, *, start: Optional[datetime] = None,
                    end: Optional[datetime] = None, cfg: Optional[dict] = None) -> dict:
    """Finished AI Library uploads between start and end (IST-aware; or the whole IST `day`),
    per person and per client, and the expected uploaders who uploaded nothing. Expected =
    people with the AI Library Section Access grant (admins see AI Library without one, so
    they appear only when they uploaded), or the hand-picked list (cfg expected=selected)."""
    from sqlalchemy import func
    from models_new import AiLibraryUpload, UserFeatureAccess

    cfg = cfg or uploads_report_config({})
    if day is not None:
        start, end = _ist_midnight(day), _ist_midnight(day + timedelta(days=1))
    finished_at = func.coalesce(AiLibraryUpload.completed_at, AiLibraryUpload.created_at)
    query = (
        db.query(AiLibraryUpload.user_id, AiLibraryUpload.user_name, AiLibraryUpload.client_id,
                 AiLibraryUpload.client_name, AiLibraryUpload.size_bytes, AiLibraryUpload.file_name)
        .filter(AiLibraryUpload.status == "complete",
                finished_at >= _utc_naive(start), finished_at < _utc_naive(end))
    )
    if cfg["clients"] == "selected":
        query = query.filter(AiLibraryUpload.client_id.in_(cfg["clientIds"] or [-1]))
    rows = query.order_by(finished_at.asc()).all()

    people: dict = {}
    clients: dict = {}
    for user_id, user_name, _client_id, client_name, size, file_name in rows:
        person = people.setdefault(user_id or f"name:{user_name}", {"name": user_name or "Unknown", "files": 0,
                                                                     "bytes": 0, "clients": {}, "fileNames": []})
        person["files"] += 1
        person["bytes"] += int(size or 0)
        person["fileNames"].append(file_name or "")
        client = client_name or "No client"
        person["clients"][client] = person["clients"].get(client, 0) + 1
        entry = clients.setdefault(client, {"files": 0, "bytes": 0, "people": set()})
        entry["files"] += 1
        entry["bytes"] += int(size or 0)
        entry["people"].add(user_id or user_name)

    users = db.query(User.id, User.name, User.email).filter(User.is_active == True, User.is_deleted == False)  # noqa: E712
    if cfg["expected"] == "selected":
        users = users.filter(User.id.in_(cfg["userIds"] or [-1]))
    else:
        users = users.join(UserFeatureAccess, UserFeatureAccess.user_id == User.id).filter(
            UserFeatureAccess.feature == "ai_library")
    names = {u.id: (u.name or u.email or f"User #{u.id}") for u in users.distinct().all()}
    for key, person in people.items():  # the current name, not the one saved on the upload
        if key in names:
            person["name"] = names[key]
    missing = sorted((name for uid, name in names.items() if uid not in people), key=str.lower)
    return {
        "day": day or start.date(),
        "start": start,
        "end": end,
        "files": sum(p["files"] for p in people.values()),
        "bytes": sum(p["bytes"] for p in people.values()),
        "people": sorted(people.values(), key=lambda p: (-p["files"], p["name"].lower())),
        "clients": sorted(({"name": k, "files": v["files"], "bytes": v["bytes"], "people": len(v["people"])}
                           for k, v in clients.items()), key=lambda c: (-c["files"], c["name"].lower())),
        "missing": missing,
        "expectedCount": len(names),
    }


def _plural(n: int, word: str, plural: Optional[str] = None) -> str:
    return f"{n} {word if n == 1 else (plural or word + 's')}"


def build_uploads_section(summary: dict, cfg: Optional[dict] = None, label: Optional[str] = None) -> str:
    esc = html.escape
    cfg = cfg or uploads_report_config({})
    inc = cfg["include"]
    label = label or summary["day"].strftime("%a %d %b %Y")
    lines = [f"📁 <b>RMW eye · {esc(cfg['title'])}</b>", esc(label)]
    if summary["files"]:
        if inc["totals"]:
            lines.append(f"{_plural(summary['files'], 'file')} · {_size(summary['bytes'])} · "
                         f"{_plural(len(summary['people']), 'uploader')}")
        if inc["people"]:
            lines += ["", f"<b>Uploaded ({len(summary['people'])})</b>"]
            for person in summary["people"]:
                parts = []
                if inc["peopleFiles"] or inc["peopleSize"]:
                    count = _plural(person["files"], "file") if inc["peopleFiles"] else ""
                    size = _size(person["bytes"]) if inc["peopleSize"] else ""
                    parts.append(f"{count} ({size})" if count and size else (count or size))
                if inc["peopleClients"]:
                    parts.append(", ".join(f"{esc(name)} {count}" if inc["peopleFiles"] else esc(name) for name, count in
                                           sorted(person["clients"].items(), key=lambda kv: (-kv[1], kv[0].lower()))))
                lines.append(f"✅ {esc(person['name'])}" + (f" — {' · '.join(p for p in parts if p)}" if any(parts) else ""))
                if inc["fileNames"]:
                    shown = person["fileNames"][: cfg["maxFileNames"]]
                    lines += [f"    · {esc(name[:80])}" for name in shown]
                    if len(person["fileNames"]) > len(shown):
                        lines.append(f"    · … and {len(person['fileNames']) - len(shown)} more")
        if inc["clients"]:
            lines += ["", f"<b>By client ({len(summary['clients'])})</b>"]
            for client in summary["clients"]:
                parts = []
                if inc["clientFiles"]:
                    parts.append(_plural(client["files"], "file"))
                if inc["clientSize"]:
                    parts.append(_size(client["bytes"]))
                if inc["clientPeople"]:
                    parts.append(_plural(client["people"], "person", "people"))
                lines.append(f"• {esc(client['name'])}" + (f" — {' · '.join(parts)}" if parts else ""))
    else:
        lines.append("No files were uploaded.")
    if inc["missing"]:
        if summary["missing"]:
            lines += ["", f"<b>Did not upload ({len(summary['missing'])})</b>"]
            lines += [f"❌ {esc(name)}" for name in summary["missing"]]
        elif summary["files"] and summary.get("expectedCount", 1):
            lines += ["", "Everyone expected to upload did."]
    return "\n".join(lines)


def _gets_uploads(dest: dict, cfg: Optional[dict] = None) -> bool:
    cfg = cfg or uploads_report_config({})
    if cfg["recipients"] == "selected":
        return str(dest.get("chatId")) in set(cfg["chatIds"])
    return dest.get("scope") == "all" and dest.get("topics", "all") == "all"


def uploads_report_days(settings: dict) -> set:
    return set(uploads_report_config(settings)["days"])


def _uploads_report_due(settings: dict, state: dict, now_ist: datetime) -> bool:
    cfg = uploads_report_config(settings)
    if not cfg["enabled"]:
        return False
    if state.get("lastUploadsReportDate") == now_ist.date().isoformat():
        return False
    if now_ist.weekday() not in set(cfg["days"]):
        return False
    return (now_ist.hour, now_ist.minute) >= _hhmm(cfg["time"], (18, 30))


def build_uploads_report(db: Session, settings: dict, *, now_ist: Optional[datetime] = None,
                         cfg: Optional[dict] = None) -> str:
    now_ist = now_ist or datetime.now(IST)
    cfg = cfg or uploads_report_config(settings)
    start, end, label = report_window(cfg, now_ist, load_state(db).get("lastUploadsReportAt"))
    return build_uploads_section(collect_uploads(db, start=start, end=end, cfg=cfg), cfg, label)


def send_uploads_report(db: Session, settings: dict, *, now_ist: Optional[datetime] = None, only_chat=None,
                        scheduled: bool = False) -> list[dict]:
    """The report to its recipients (or just only_chat, for a test - any linked chat)."""
    now_ist = now_ist or datetime.now(IST)
    cfg = uploads_report_config(settings)
    text = build_uploads_report(db, settings, now_ist=now_ist, cfg=cfg)
    entries = deliver(db, settings, "uploads",
                      lambda dest: text if (only_chat is not None or _gets_uploads(dest, cfg)) else None,
                      only_chat=only_chat)
    if scheduled and any(e["ok"] for e in entries):  # "since the last report" counts from here
        stamp = now_ist.astimezone(timezone.utc).replace(tzinfo=None).isoformat() + "Z"
        _update_state(db, lambda s: s.__setitem__("lastUploadsReportAt", stamp))
    return entries


def build_alert_message(items: list[tuple[dict, dict]], show_cost: bool = True) -> str:
    lines = ["⚠️ <b>RMW eye · Tool alert</b>"]
    lines += [alert_line(account, alert, show_cost) for account, alert in sorted(items, key=lambda i: i[1]["rank"])]
    lines += ["", f"Open {_dashboard_hint()}"]
    return "\n".join(lines)


# ── Who receives what ────────────────────────────────────────────────────


def _resolve_chat(state: dict, chat_id):
    migrations = state.get("migrations") or {}
    seen = set()
    while str(chat_id) in migrations and str(chat_id) not in seen:
        seen.add(str(chat_id))
        chat_id = migrations[str(chat_id)]
    return chat_id


def _topics(value) -> str:
    return value if value in TOPICS else "all"


def destinations(db: Session, settings: dict, state: dict) -> list[dict]:
    out, used = [], set()
    for group in settings.get("groups") or []:
        if not group.get("enabled", True) or group.get("chatId") in (None, ""):
            continue
        chat_id = _resolve_chat(state, group["chatId"])
        if str(chat_id) in used:
            continue
        used.add(str(chat_id))
        out.append({"chatId": chat_id, "label": group.get("title") or str(chat_id), "kind": "group",
                    "scope": "all", "topics": _topics(group.get("topics")), "userId": None})
    links = state.get("links") or {}
    people = [p for p in settings.get("people") or [] if p.get("enabled", True)]
    user_ids = [int(p["userId"]) for p in people if str(p.get("userId")) in links]
    users = {u.id: u for u in db.query(User).options(defer(User.avatar)).filter(User.id.in_(user_ids)).all()} if user_ids else {}
    for person in people:
        link = links.get(str(person.get("userId")))
        user = users.get(int(person["userId"])) if link else None
        if not link or not user or user.is_deleted or not user.is_active:
            continue
        chat_id = _resolve_chat(state, link["chatId"])
        if str(chat_id) in used:
            continue
        used.add(str(chat_id))
        out.append({"chatId": chat_id, "label": user.name or user.email, "kind": "person",
                    "scope": person.get("scope") if person.get("scope") in SCOPES else "all",
                    "topics": _topics(person.get("topics")), "userId": user.id})
    return out


def _visible(accounts: list[dict], dest: dict) -> list[dict]:
    if dest["scope"] != "assigned":
        return accounts
    return [a for a in accounts if dest["userId"] in a["assignedUserIds"]]


def _log_entry(kind: str, dest: dict, ok: bool, error: Optional[str] = None) -> dict:
    return {"at": datetime.utcnow().isoformat() + "Z", "kind": kind, "to": dest["label"],
            "toKind": dest["kind"], "ok": ok, "error": error}


def _release_connection(db: Session) -> None:
    """Give the session's database connection back before a Telegram call:
    each can wait up to 30 s (more when Telegram rate-limits), and a
    connection held idle in a transaction meanwhile counts against the pool
    every other request needs. Only reads happened before the call sites, so
    the commit writes nothing; the next query simply takes a connection again."""
    if db.in_transaction():
        db.commit()


def deliver(db: Session, settings: dict, kind: str, build: Callable[[dict], Optional[str]],
            only_chat=None) -> list[dict]:
    """Send `build(dest)` to every destination (or just `only_chat`); a None
    text skips that destination. Returns log entries (also saved to state)."""
    token = bot_token(settings)
    if not token:
        raise TelegramError("No bot is connected")
    state = load_state(db)
    outgoing = []
    for dest in destinations(db, settings, state):
        if only_chat is not None and str(dest["chatId"]) != str(only_chat):
            continue
        text = build(dest)
        if text:
            outgoing.append((dest, text))
    _release_connection(db)          # every message is built; now only network
    entries = []
    for dest, text in outgoing:
        try:
            new_id = send_message(token, dest["chatId"], text)
            if str(new_id) != str(dest["chatId"]):
                old = dest["chatId"]
                _update_state(db, lambda s: s.setdefault("migrations", {}).__setitem__(str(old), new_id))
            entries.append(_log_entry(kind, dest, True))
        except TelegramError as exc:
            logger.warning("Telegram %s to %s failed: %s", kind, dest["label"], exc)
            entries.append(_log_entry(kind, dest, False, str(exc)))
    if entries:
        _update_state(db, lambda s: s.__setitem__("log", (entries + (s.get("log") or []))[:LOG_KEEP]))
    return entries


def _mark_sent(db: Session, keys: list[str], today_ist: date) -> None:
    if not keys:
        return
    cutoff = (today_ist - timedelta(days=SENT_KEEP_DAYS)).isoformat()

    def change(state: dict):
        sent = {k: v for k, v in (state.get("sent") or {}).items() if v >= cutoff}
        for key in keys:
            sent.setdefault(key, today_ist.isoformat())
        state["sent"] = sent

    _update_state(db, change)


def send_digest(db: Session, settings: dict, *, accounts: Optional[list[dict]] = None,
                now_ist: Optional[datetime] = None, only_chat=None, force_when_clear: bool = False) -> list[dict]:
    now_ist = now_ist or datetime.now(IST)
    accounts = collect_accounts(db, settings) if accounts is None else accounts

    def build(dest):
        visible = _visible(accounts, dest)
        personal = dest["scope"] == "assigned"
        when_clear = force_when_clear or (bool(settings.get("digestWhenClear")) and not personal)
        return build_digest(visible, today_ist=now_ist.date(), when_clear=when_clear, personal=personal,
                            settings=settings, topics=dest["topics"])

    entries = deliver(db, settings, "digest", build, only_chat=only_chat)
    # Whatever the digest reported needs no separate instant alert today.
    if only_chat is None and any(e["ok"] for e in entries):
        _mark_sent(db, [alert["key"] for a in accounts for alert in account_alerts(a, settings)], now_ist.date())
    return entries


def send_instant_alerts(db: Session, settings: dict, accounts: list[dict], now_ist: datetime) -> list[dict]:
    rule = rules(settings)
    sent = load_state(db).get("sent") or {}
    fresh = [(a, alert) for a in accounts for alert in account_alerts(a, settings) if alert["key"] not in sent]
    if not fresh:
        return []

    def build(dest):
        visible_ids = {a["id"] for a in _visible(accounts, dest)}
        items = [(a, alert) for a, alert in fresh if a["id"] in visible_ids and _topic_ok(alert, dest["topics"])]
        return build_alert_message(items, rule.show_cost) if items else None

    entries = deliver(db, settings, "alert", build)
    # Mark them sent even if no destination wanted them, so they don't
    # build up and fire as one big batch when someone is added later.
    if not entries or any(e["ok"] for e in entries):
        _mark_sent(db, [alert["key"] for _, alert in fresh], now_ist.date())
    return entries


def notify_account(db: Session, settings: dict, account_id: int, sent_by: str) -> list[dict]:
    """Admin's "Send to Telegram now" on one Tool Renewals row: its current
    alerts (or, when it's fine, its status) to everyone who sees that account.
    Works on a muted account too: the admin asked for it explicitly."""
    accounts = collect_accounts(db, settings, account_id=account_id)
    if not accounts:
        raise TelegramError("That account isn't active, or isn't purchased")
    account = accounts[0]
    rule = rules(settings)
    alerts = account_alerts(account, settings, include_muted=True)

    def build(dest):
        if not _visible([account], dest):
            return None
        mine = [a for a in alerts if _topic_ok(a, dest["topics"])]
        if alerts and not mine:
            return None  # its problems are on a topic this chat doesn't take
        lines = [alert_line(account, a, rule.show_cost) for a in sorted(mine, key=lambda a: a["rank"])]
        body = lines or [status_line(account, rule.show_cost)]
        return "\n".join(["📣 <b>RMW eye · Tool update</b>", *body, "",
                          f"<i>Sent by {html.escape(sent_by)}</i> · Open {_dashboard_hint()}"])

    return deliver(db, settings, "manual", build)


def _digest_due(settings: dict, state: dict, now_ist: datetime) -> bool:
    if not settings.get("digestEnabled"):
        return False
    if state.get("lastDigestDate") == now_ist.date().isoformat():
        return False
    if now_ist.weekday() not in rules(settings).digest_days:
        return False
    hour, minute = _hhmm(settings.get("digestTime"), (9, 30))
    return (now_ist.hour, now_ist.minute) >= (hour, minute)


def _in_instant_window(settings: dict, now_ist: datetime) -> bool:
    rule = rules(settings)
    now = (now_ist.hour, now_ist.minute)
    start, end = rule.instant_from, rule.instant_until
    if start == end:
        return True                       # same time = around the clock
    if start < end:
        return start <= now < end
    return now >= start or now < end      # e.g. 20:00 -> 02:00


def run_cycle(db: Session, now: Optional[datetime] = None) -> dict:
    """One background pass. Safe to call from every worker: the lease lets
    only one of them through per LEASE_HOLD."""
    now = now or datetime.utcnow()
    settings = load_settings(db)
    if not bot_token(settings):
        return {"skipped": "no bot"}
    paused_until = load_state(db).get("pausedUntil")
    if paused_until and now.isoformat() < paused_until:
        return {"skipped": "rate limited"}  # Telegram asked us to wait
    if not _acquire_lease(db, now):
        return {"skipped": "another worker"}
    now_ist = now.replace(tzinfo=timezone.utc).astimezone(IST)
    today = now_ist.date().isoformat()
    result: dict = {}
    timeout_token = _call_timeout.set(BACKGROUND_TIMEOUT_SECONDS)
    try:
        verify_bot(db, settings)  # no-op once the bot's name is known
        result["poll"] = poll_updates(db, settings)
        if settings.get("enabled"):
            state = load_state(db)
            accounts = collect_accounts(db, settings)
            if _digest_due(settings, state, now_ist):
                entries = send_digest(db, settings, accounts=accounts, now_ist=now_ist)
                result["digest"] = len(entries)
                # All sends failed: leave the day open so the next cycle retries.
                if not entries or any(e["ok"] for e in entries):
                    _update_state(db, lambda s: s.__setitem__("lastDigestDate", today))
                state = load_state(db)
            # Instant alerts wait for the day's digest so the morning doesn't
            # bring the same news twice; on a day with no digest (turned off,
            # or not a digest weekday) they just follow the time window.
            digest_today = bool(settings.get("digestEnabled")) and now_ist.weekday() in rules(settings).digest_days
            digest_done = not digest_today or state.get("lastDigestDate") == today
            if settings.get("instantAlerts") and digest_done and _in_instant_window(settings, now_ist):
                result["alerts"] = len(send_instant_alerts(db, settings, accounts, now_ist))
            if _uploads_report_due(settings, load_state(db), now_ist):
                try:
                    entries = send_uploads_report(db, settings, now_ist=now_ist, scheduled=True)
                except Exception:  # noqa: BLE001 - the renewals side must not stop over this report
                    db.rollback()
                    logger.exception("Telegram AI Library uploads report failed")
                    entries = []
                result["uploads"] = len(entries)
                # No destination, or at least one delivered: done for today. All failed: retry next cycle.
                if not entries or any(e["ok"] for e in entries):
                    _update_state(db, lambda s: s.__setitem__("lastUploadsReportDate", today))
        _update_state(db, lambda s: s.update({"lastRunAt": now.isoformat() + "Z", "lastError": None,
                                               "pausedUntil": None}))
    except Exception as exc:  # noqa: BLE001 - recorded for the admin page, retried next cycle
        db.rollback()
        logger.exception("Telegram alerts cycle failed")
        message = str(exc) if isinstance(exc, TelegramError) else f"{exc.__class__.__name__}: {exc}"
        retry_after = getattr(exc, "retry_after", None)
        paused = (now + timedelta(seconds=retry_after)).isoformat() if retry_after else None
        _update_state(db, lambda s: s.update({"lastRunAt": now.isoformat() + "Z", "lastError": message[:300],
                                               "pausedUntil": paused}))
        result["error"] = message
    finally:
        _call_timeout.reset(timeout_token)
    return result
