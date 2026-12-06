"""Smoke tests for services/telegram_alerts.py (Admin Queue -> Telegram Alerts).

Telegram itself is faked (telegram_call is swapped for a recorder), so this
runs offline. Covers: personal links (/start <code>) and bad codes, a group
the bot was added to, the daily digest (timing, group vs. "assigned only"
person), instant alerts only after the digest and only for a new stage,
quiet hours, the multi-worker lease, a group upgraded to a supergroup, long
message splitting, and the admin router's snapshot/preview.
"""
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
os.environ.pop("FRONTEND_URL", None)
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from models_new import (  # noqa: E402
    AppSetting,
    Base,
    GenerationRecord,
    ITPortalTool,
    ITPortalToolCredential,
    ITPortalToolUsageEvent,
    ToolCreditBalanceSnapshot,
    ToolCreditRate,
    User,
)
from services import telegram_alerts as ta  # noqa: E402
from utils.credential_crypto import encrypt_secret  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine, tables=[
    User.__table__, ITPortalTool.__table__, ITPortalToolCredential.__table__, ITPortalToolUsageEvent.__table__,
    ToolCreditRate.__table__, GenerationRecord.__table__, ToolCreditBalanceSnapshot.__table__, AppSetting.__table__,
])

TODAY = datetime.utcnow().date()
GROUP = -100123
STAFF_CHAT = 555


def check(condition, message):
    if not condition:
        raise AssertionError(message)


# ── Fake Telegram ────────────────────────────────────────────────────────

SENT: list[tuple[object, str]] = []
UPDATES: list[dict] = []
MIGRATED = {}  # old chat id -> new chat id: sending to old fails like Telegram does


def fake_call(token, method, payload=None, timeout=15):
    check(token == "123456:FAKE-TOKEN-abcdefghijklmnop", "the stored token is decrypted and used")
    payload = payload or {}
    if method == "getMe":
        return {"username": "rmw_test_bot", "first_name": "RMW eye"}
    if method == "getUpdates":
        out = [u for u in UPDATES if u["update_id"] >= payload.get("offset", 0)]
        return out
    if method == "sendMessage":
        if payload["chat_id"] in MIGRATED:
            raise ta.TelegramError("Bad Request: group chat was upgraded to a supergroup chat",
                                   migrate_to=MIGRATED[payload["chat_id"]], status=400)
        check(len(payload["text"]) <= 4096, "every part fits Telegram's limit")
        SENT.append((payload["chat_id"], payload["text"]))
        return {"message_id": len(SENT)}
    raise AssertionError(f"unexpected Telegram method {method}")


ORIGINAL_CALL = ta.telegram_call
ta.telegram_call = fake_call


def sent_to(chat_id) -> list[str]:
    return [text for chat, text in SENT if chat == chat_id]


def at_ist(day: date, hour: int, minute: int = 0) -> datetime:
    """A naive UTC datetime for this IST wall-clock time."""
    return datetime.combine(day, time(hour, minute)) - timedelta(hours=5, minutes=30)


# ── Data ─────────────────────────────────────────────────────────────────


def setup(db):
    admin = User(email="admin@x.in", name="Administrator", hashed_password="x", is_active=True, is_deleted=False, is_admin=True)
    staff = User(email="neha@x.in", name="Neha", hashed_password="x", is_active=True, is_deleted=False)
    db.add_all([admin, staff])
    db.commit()
    tools = {}
    for slug in ("claude", "elevenlabs", "chatgpt", "kling", "figma"):
        tool = ITPortalTool(name=slug.title(), slug=slug, website_url="https://example.com")
        db.add(tool)
        db.commit()
        tools[slug] = tool

    def account(slug, login, **kw):
        cred = ITPortalToolCredential(tool_id=tools[slug].id, scope="company", is_active=True,
                                      login_identifier_encrypted=encrypt_secret(login), **kw)
        db.add(cred)
        db.commit()
        return cred

    claude = account("claude", "digital@ctm.co.in", renewal_type="MANUAL", renewal_date=TODAY + timedelta(days=3),
                     tool_cost=9448)
    eleven = account("elevenlabs", "neha@rmwcreative.in", renewal_type="MONTHLY", auto_renew=True,
                     purchase_date=TODAY - timedelta(days=1), renewal_date=TODAY + timedelta(days=29), tool_cost=2016)
    chatgpt = account("chatgpt", "tools@ritzmediaworld.com", renewal_type="MONTHLY", auto_renew=True,
                      purchase_date=TODAY - timedelta(days=25), renewal_date=TODAY + timedelta(days=5), tool_cost=1764)
    kling = account("kling", "kling@x.in", renewal_type="MANUAL", renewal_date=TODAY - timedelta(days=2), tool_cost=3000)
    figma = account("figma", "figma@x.in", renewal_type="MANUAL", renewal_date=TODAY + timedelta(days=40), tool_cost=1000)
    # ElevenLabs reported its own balance: 620 of 171,613 left -> low.
    db.add(ToolCreditBalanceSnapshot(tool_id=tools["elevenlabs"].id, credential_id=eleven.id, total_credits=620,
                                     period_total_credits=171613, last_seen_at=datetime.utcnow() - timedelta(days=6),
                                     captured_at=datetime.utcnow() - timedelta(days=6)))
    # Neha has a seat on the ElevenLabs account only.
    db.add(ITPortalToolCredential(tool_id=tools["elevenlabs"].id, scope="user", user_id=staff.id,
                                  linked_credential_id=eleven.id, is_active=True))
    db.commit()
    return SimpleNamespace(admin=admin, staff=staff, claude=claude, eleven=eleven, chatgpt=chatgpt,
                           kling=kling, figma=figma)


def main():
    db = SessionLocal()
    d = setup(db)

    # Nothing connected: a cycle is a no-op.
    check(ta.run_cycle(db) == {"skipped": "no bot"}, "no bot -> skipped")

    settings = ta.save_settings(db, {
        "enabled": True, "botTokenEnc": encrypt_secret("123456:FAKE-TOKEN-abcdefghijklmnop"),
        "botUsername": "rmw_test_bot", "digestTime": "09:30",
        "groups": [{"chatId": GROUP, "title": "RMW Tools", "enabled": True}],
        "people": [{"userId": d.admin.id, "scope": "all", "enabled": True},
                   {"userId": d.staff.id, "scope": "assigned", "enabled": True}],
    })
    check(settings["linkSecret"], "a link secret is created")
    code = ta.link_code(settings, d.staff.id)
    check(ta.link_url(settings, d.staff.id) == f"https://t.me/rmw_test_bot?start={code}", "personal link url")
    check(ta._user_from_code(settings, code) == d.staff.id, "own code verifies")
    check(ta._user_from_code(settings, code[:-1] + ("0" if code[-1] != "0" else "1")) is None, "tampered code rejected")
    check(ta._user_from_code(settings, f"u{d.admin.id}_{code.split('_')[1]}") is None, "code is tied to its user")

    # ── Bot updates: group added, Neha links, a stranger presses Start ──
    UPDATES.extend([
        {"update_id": 10, "my_chat_member": {"chat": {"id": GROUP, "type": "group", "title": "RMW Tools"},
                                             "old_chat_member": {"status": "left"},
                                             "new_chat_member": {"status": "member"}}},
        {"update_id": 11, "message": {"chat": {"id": STAFF_CHAT, "type": "private", "first_name": "Neha"},
                                      "text": f"/start {code}"}},
        {"update_id": 12, "message": {"chat": {"id": 777, "type": "private", "first_name": "Someone"},
                                      "text": "/start u1_badbadbadbad"}},
    ])
    result = ta.poll_updates(db, ta.load_settings(db))
    check(result == {"updates": 3, "linked": 1, "chats": 3}, f"poll result {result}")
    state = ta.load_state(db)
    check(state["updateOffset"] == 13, "offset confirms read updates")
    check(state["links"][str(d.staff.id)]["chatId"] == STAFF_CHAT, "Neha is linked")
    check(str(d.admin.id) not in state["links"], "a bad code links no one")
    check("RMW eye bot added" in sent_to(GROUP)[0], "group greeted")
    check("Linked to RMW eye as <b>Neha</b>" in sent_to(STAFF_CHAT)[0], "Neha told she is linked")
    check("personal link" in sent_to(777)[0], "stranger told to use a personal link")
    check(ta.poll_updates(db, ta.load_settings(db)) == {"updates": 0}, "updates are read once")
    SENT.clear()

    # ── What needs attention ──
    accounts = {a["tool"]: a for a in ta.collect_accounts(db)}
    kinds = {tool: sorted(x["kind"] for x in ta.account_alerts(a)) for tool, a in accounts.items()}
    check(kinds["Claude"] == ["renewal"], f"Claude renewal stage {kinds}")
    check(kinds["Kling"] == ["overdue"], "Kling overdue")
    check(kinds["Elevenlabs"] == ["credits_low"], "ElevenLabs low on its reported balance")
    check(kinds["Chatgpt"] == [], "auto-renew 5 days out has no alert stage yet")
    check(kinds["Figma"] == [], "Figma fine")
    check(accounts["Elevenlabs"]["assignedUserIds"] == [d.staff.id], "seat counted")

    # ── Before digest time: nothing goes out (instant alerts wait for the digest) ──
    t = at_ist(TODAY, 8, 0)
    check("digest" not in ta.run_cycle(db, now=t) and not SENT, "nothing before 09:30")

    # ── Digest ──
    t = at_ist(TODAY, 9, 35)
    result = ta.run_cycle(db, now=t)
    check(result.get("digest") == 2, f"digest to group + Neha (admin not linked): {result}")
    group_digest = sent_to(GROUP)[0]
    for needle in ("Overdue (1)", "Kling", "Renewing soon (2)", "Claude", "renew in 3 days",
                   "Chatgpt", "auto-renews in 5 days", "₹11,212", "Credits (1)", "620 of 171,613 left (0.4%)",
                   "may be out of date"):
        check(needle in group_digest, f"group digest has {needle!r}:\n{group_digest}")
    check("Figma" not in group_digest, "fine accounts are not listed")
    neha_digest = sent_to(STAFF_CHAT)[0]
    check("Your tool renewals" in neha_digest and "Elevenlabs" in neha_digest, "Neha gets her account")
    check("Claude" not in neha_digest and "Kling" not in neha_digest, "Neha only sees accounts she is assigned")
    check(ta.load_state(db)["lastDigestDate"] == TODAY.isoformat(), "digest date set")
    check(result.get("alerts") in (None, 0), "digest covered every alert")
    SENT.clear()

    # Lease: a second worker at the same moment is turned away.
    check(ta.run_cycle(db, now=t) == {"skipped": "another worker"}, "lease blocks a second worker")

    # ── Later the same day: no repeats ──
    t = at_ist(TODAY, 10, 0)
    ta.run_cycle(db, now=t)
    check(not SENT, "no repeat digest or alerts")

    # ── A new stage: Claude is now due tomorrow -> one instant alert to the group ──
    d.claude.renewal_date = TODAY + timedelta(days=1)
    db.commit()
    t = at_ist(TODAY, 10, 10)
    result = ta.run_cycle(db, now=t)
    check(result.get("alerts") == 1, f"one alert message: {result}")
    check("Tool alert" in sent_to(GROUP)[0] and "renew tomorrow" in sent_to(GROUP)[0], "alert text")
    check(not sent_to(STAFF_CHAT), "Neha isn't assigned to Claude")
    SENT.clear()
    t = at_ist(TODAY, 10, 20)
    ta.run_cycle(db, now=t)
    check(not SENT, "the stage is sent once")

    # ── Quiet hours: a new stage at 22:00 IST waits ──
    d.claude.renewal_date = TODAY
    db.commit()
    t = at_ist(TODAY, 22, 0)
    ta.run_cycle(db, now=t)
    check(not SENT, "no instant alerts after 21:00 IST")
    d.claude.renewal_date = TODAY + timedelta(days=1)  # put it back for the next checks
    db.commit()

    # ── A group upgraded to a supergroup: retried on the new id, remembered ──
    MIGRATED[GROUP] = -100999
    entries = ta.send_digest(db, ta.load_settings(db), force_when_clear=True)
    check(all(e["ok"] for e in entries), f"sends succeed after migration: {entries}")
    check(sent_to(-100999), "digest went to the new supergroup id")
    check(ta.load_state(db)["migrations"][str(GROUP)] == -100999, "migration remembered")
    SENT.clear()
    ta.send_digest(db, ta.load_settings(db), force_when_clear=True)
    check(sent_to(-100999) and not sent_to(GROUP), "next send goes straight to the new id")
    SENT.clear()

    # ── Long messages split on line breaks ──
    parts = ta._chunks("\n".join(f"line {i} " + "x" * 80 for i in range(200)))
    check(len(parts) > 1 and all(len(p) <= ta.MESSAGE_LIMIT for p in parts), "chunks fit")
    check(sum(p.count("line ") for p in parts) == 200, "no line lost")

    # ── Digest when everything is fine ──
    fine = [a for a in ta.collect_accounts(db) if a["tool"] == "Figma"]
    check(ta.build_digest(fine, today_ist=TODAY, when_clear=False) is None, "clear digest skipped by default")
    check("All clear" in ta.build_digest(fine, today_ist=TODAY, when_clear=True), "clear digest when asked")

    # ── Rules (admin options) ──
    def kinds_with(**opts):
        s = {**ta.load_settings(db), **opts}
        return {a["tool"]: sorted(x["kind"] for x in ta.account_alerts(a, s)) for a in ta.collect_accounts(db, s)}

    check(kinds_with(mutedAccounts=[d.kling.id])["Kling"] == [], "a muted account never alerts")
    # Which tools / accounts alert
    check(kinds_with(tools={str(d.kling.tool_id): {"enabled": False}})["Kling"] == [], "a switched-off tool never alerts")
    check(kinds_with(tools={str(d.kling.tool_id): {"enabled": True, "accounts": [999]}})["Kling"] == [],
          "an account not in the tool's chosen list doesn't alert")
    check(kinds_with(tools={str(d.kling.tool_id): {"enabled": True, "accounts": [d.kling.id]}})["Kling"] == ["overdue"],
          "a chosen account alerts")
    check(kinds_with(tools={str(d.kling.tool_id): {"enabled": True, "accounts": "all"}})["Kling"] == ["overdue"],
          "'all' includes every account (and ones bought later)")
    only_kling = {str(d.kling.tool_id): {"enabled": True, "accounts": "all"}}
    off = kinds_with(tools=only_kling, newToolsIncluded=False)
    check(off["Kling"] == ["overdue"] and off["Claude"] == [] and off["Elevenlabs"] == [],
          "tools missing from the map follow 'include tools added later'")
    assigned = kinds_with(assignedOnly=True)
    check(assigned["Elevenlabs"] == ["credits_low"] and assigned["Kling"] == [] and assigned["Claude"] == [],
          "assigned-only keeps just accounts with users on them")
    check(kinds_with(alertTypes={"overdue": False})["Kling"] == [], "an alert type can be turned off")
    check(kinds_with(alertTypes={"credits_low": False})["Elevenlabs"] == [], "credits-low can be turned off")
    check(kinds_with(reminderDays=[0])["Claude"] == [], "Claude (tomorrow) has no stage when only 'on the day' is chosen")
    check(kinds_with(reminderDays=[14])["Figma"] == [], "Figma (40 days) is outside a 14-day reminder")
    check(kinds_with(reminderDays=[45])["Figma"] == ["renewal"], "a 45-day reminder catches Figma")
    check(kinds_with(autoRenewDays=[7])["Chatgpt"] == ["auto_renew"], "auto-renew heads-up days are configurable")
    check(kinds_with(lowCreditPercent=1)["Elevenlabs"] == ["credits_low"], "0.4% is under a 1% threshold")
    s = {**ta.load_settings(db), "lowCreditPercent": 1}
    eleven = [a for a in ta.collect_accounts(db, s) if a["tool"] == "Elevenlabs"][0]
    check(eleven["creditState"] == "low", "low threshold applied")
    check(kinds_with(staleBalanceDays=3)["Elevenlabs"] == [], "a 6-day-old balance is ignored with a 3-day limit")
    no_cost = ta.build_digest(ta.collect_accounts(db), today_ist=TODAY, when_clear=False,
                              settings={**ta.load_settings(db), "showCost": False})
    check("₹" not in no_cost, "costs can be hidden")
    credits_only = ta.build_digest(ta.collect_accounts(db), today_ist=TODAY, when_clear=False, topics="credits")
    check("Elevenlabs" in credits_only and "Kling" not in credits_only and "Claude" not in credits_only,
          "a credits-only chat gets only credit lines")
    renewals_only = ta.build_digest(ta.collect_accounts(db), today_ist=TODAY, when_clear=False, topics="renewals")
    check("Kling" in renewals_only and "Elevenlabs" not in renewals_only, "a renewals-only chat gets only renewals")
    weekday = at_ist(TODAY, 10, 0).replace(tzinfo=None)
    now_ist = (weekday + timedelta(hours=5, minutes=30)).replace(tzinfo=ta.IST)
    other_days = [x for x in range(7) if x != now_ist.weekday()]
    check(not ta._digest_due({"digestEnabled": True, "digestDays": other_days, "digestTime": "09:00"}, {}, now_ist),
          "no digest on an unchosen weekday")
    check(ta._digest_due({"digestEnabled": True, "digestDays": [now_ist.weekday()], "digestTime": "09:00"}, {}, now_ist),
          "digest on a chosen weekday")
    check(ta._in_instant_window({"instantFrom": "20:00", "instantUntil": "02:00"}, now_ist.replace(hour=23)),
          "an overnight window wraps midnight")
    check(not ta._in_instant_window({"instantFrom": "20:00", "instantUntil": "02:00"}, now_ist.replace(hour=12)),
          "outside an overnight window")
    check(ta._in_instant_window({"instantFrom": "00:00", "instantUntil": "00:00"}, now_ist.replace(hour=3)),
          "same start and end = around the clock")

    # ── Router ──
    from routers import telegram_alerts_router as r
    admin = db.get(User, d.admin.id)

    # Settings round-trip keeps the new options and the muted list.
    r.mute_account(d.figma.id, r.MuteIn(muted=True), db=db, current_user=admin)
    snap = r.get_telegram_alerts(db=db, current_user=admin)["data"]
    body = r.SettingsIn(**{k: snap[k] for k in r.SettingsIn.model_fields if k in snap})
    body.lowCreditPercent = 20
    body.groups[0].topics = "credits"
    r.update_settings(body, db=db, current_user=admin)
    snap = r.get_telegram_alerts(db=db, current_user=admin)["data"]
    check(snap["lowCreditPercent"] == 20 and snap["groups"][0]["topics"] == "credits", "options saved")
    check(snap["mutedAccounts"] == [d.figma.id], "saving settings keeps muted accounts")
    r.mute_account(d.figma.id, r.MuteIn(muted=False), db=db, current_user=admin)

    # Send one account now: the credits-only group skips Kling's overdue
    # renewal; nobody else sees Kling -> nothing to send.
    SENT.clear()
    try:
        r.notify_account(d.kling.id, db=db, current_user=admin)
        check(False, "Kling has no receiver once the group only takes credits")
    except r.HTTPException as exc:
        check(exc.status_code == 400, "no receiver -> 400")
    result = r.notify_account(d.eleven.id, db=db, current_user=admin)
    check(len(result["sent"]) == 2, f"ElevenLabs goes to the group and Neha: {result}")
    check("Tool update" in sent_to(-100999)[0] and "Sent by Administrator" in sent_to(-100999)[0], "manual text")
    SENT.clear()
    body.groups[0].topics = "all"
    r.update_settings(body, db=db, current_user=admin)
    r.notify_account(d.figma.id, db=db, current_user=admin)
    check("✅" in sent_to(-100999)[0] and "Figma" in sent_to(-100999)[0], "a fine account sends its status")
    SENT.clear()

    snap = r.get_telegram_alerts(db=db, current_user=admin)["data"]
    check(snap["configured"] and snap["botUsername"] == "rmw_test_bot", "snapshot bot")
    check("botTokenEnc" not in snap and "linkSecret" not in snap, "secrets never returned")
    people = {p["userId"]: p for p in snap["people"]}
    check(people[d.staff.id]["linked"] and not people[d.admin.id]["linked"], "link status per person")
    check(people[d.admin.id]["linkUrl"].startswith("https://t.me/rmw_test_bot?start=u"), "link url in snapshot")
    preview = r.preview(db=db, current_user=admin)["data"]
    check("<b>" not in preview["text"] and "Kling" in preview["text"], "preview is plain text")
    check(preview["needAttention"] == 3, f"preview count {preview}")
    r.unlink_person(d.staff.id, db=db, current_user=admin)
    check(str(d.staff.id) not in ta.load_state(db)["links"], "unlink removes the chat")

    # ── Errors from Telegram reach the page in plain words ──
    import httpx

    def http_status(fn):
        try:
            fn()
        except r.HTTPException as exc:
            return exc.status_code, exc.detail, exc.headers or {}
        return None, None, {}

    status, detail, _ = http_status(lambda: r.connect_bot(r.TokenIn(token="not-a-token-at-all-xxxxxxxxxxxx"), db=db, current_user=admin))
    check(status == 400 and "doesn't look like a bot token" in detail, "bad token format is caught before Telegram")

    real_post = ta.httpx.post
    ta.telegram_call = ORIGINAL_CALL  # exercise the real client against a fake HTTP layer

    def fake_post(status_code, body):
        return lambda *a, **k: httpx.Response(status_code, json=body, request=httpx.Request("POST", "https://x"))

    good = "123456789:" + "A" * 35
    ta.httpx.post = fake_post(429, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 18",
                                    "parameters": {"retry_after": 18}})
    # Connect while Telegram rate-limits: the token is valid (a bad one gets
    # 401), so it's saved and the bot's name is fetched later.
    saved_settings = ta.load_settings(db)
    saved_state = ta.load_state(db)
    result = r.connect_bot(r.TokenIn(token=good), db=db, current_user=admin)
    check(result["pendingSeconds"] == 18 and result["data"]["configured"] and not result["data"]["verified"],
          f"rate-limited connect saves the token: {result.get('pendingSeconds')}")
    check(ta.bot_token(ta.load_settings(db)) == good, "token stored")
    status, detail, headers = http_status(lambda: r.verify_bot_now(db=db, current_user=admin))
    check(status == 429 and headers.get("Retry-After") == "18" and "Wait 18 seconds" in detail, f"429 mapped: {detail}")
    ta.httpx.post = fake_post(200, {"ok": True, "result": {"username": "new_bot", "first_name": "New"}})
    snap = r.verify_bot_now(db=db, current_user=admin)["data"]
    check(snap["verified"] and snap["botUsername"] == "new_bot", "Check now fetches the bot's name")
    # Put the original test bot back for the checks below.
    ta.save_settings(db, saved_settings)
    ta._update_state(db, lambda st: (st.clear(), st.update(saved_state)))
    ta.httpx.post = fake_post(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
    status, detail, _ = http_status(lambda: r.connect_bot(r.TokenIn(token=f" bot{good}\n"), db=db, current_user=admin))
    check(status == 400 and "isn't valid" in detail, "Telegram's 401 becomes a 400 (a 401 would sign the admin out)")

    def raising(exc):
        def post(*a, **k):
            raise exc
        return post
    ta.httpx.post = raising(httpx.ConnectTimeout("timed out"))
    status, detail, _ = http_status(lambda: r.connect_bot(r.TokenIn(token=good), db=db, current_user=admin))
    check(status == 504 and "Couldn't connect" in detail and good not in detail, f"connect timeout mapped: {detail}")
    # Telegram slow for this bot: Connect still saves the token (verified later).
    saved_settings = ta.load_settings(db)
    saved_state = ta.load_state(db)
    ta.httpx.post = raising(httpx.ReadTimeout("timed out"))
    result = r.connect_bot(r.TokenIn(token=good), db=db, current_user=admin)
    check(result["pendingSeconds"] and not result["data"]["verified"] and result["data"]["configured"],
          "a slow Telegram doesn't block Connect")
    check(ta.load_state(db).get("pausedUntil") in (None, saved_state.get("pausedUntil")), "no pause without a named wait")
    # The background check verifies it later; a token Telegram rejects is reported.
    ta.httpx.post = fake_post(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
    try:
        ta.verify_bot(db, ta.load_settings(db))
        check(False, "a rejected token must raise")
    except ta.TelegramError as exc:
        check("isn't valid" in str(exc), "rejected token reported")
    ta.httpx.post = fake_post(200, {"ok": True, "result": {"username": "slow_bot", "first_name": "Slow"}})
    check(ta.verify_bot(db, ta.load_settings(db)) and ta.load_settings(db)["botUsername"] == "slow_bot", "verified later")
    check(ta._call_timeout.get() == ta.API_TIMEOUT_SECONDS, "request timeout untouched outside the cycle")
    ta.save_settings(db, saved_settings)
    ta._update_state(db, lambda st: (st.clear(), st.update(saved_state)))

    # Diagnose: each step reported, token never echoed.
    ta.httpx.post = fake_post(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
    diag = r.diagnose_connection(r.DiagnoseIn(token=good), db=db, current_user=admin)
    names = [st["step"] for st in diag["steps"]]
    check(names[0] == "Route to Telegram" and any("DNS" in n for n in names) and any("token" in n for n in names), f"steps {names}")
    check(not diag["ok"] and "isn't valid" in diag["steps"][-1]["detail"], "bad token reported in plain words")
    check(good not in str(diag), "token never echoed")
    ta.httpx.post = fake_post(200, {"ok": True, "result": {"username": "rmw_test_bot"}})
    diag = r.diagnose_connection(r.DiagnoseIn(token=None), db=db, current_user=admin)
    check(diag["ok"] and "@rmw_test_bot" in diag["steps"][-1]["detail"], f"stored token used when none typed: {diag}")

    # Background cycle backs off when Telegram rate-limits it.
    ta.httpx.post = fake_post(429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 600}})
    t = at_ist(TODAY + timedelta(days=1), 11, 0)  # after the 22:00 cycle above, so the lease is free
    result = ta.run_cycle(db, now=t)
    check("limiting" in (result.get("error") or ""), f"cycle reports the rate limit: {result}")
    check(ta.run_cycle(db, now=t + timedelta(minutes=5)) == {"skipped": "rate limited"}, "cycle waits it out")
    ta.httpx.post = fake_post(200, {"ok": True, "result": []})
    check(ta.run_cycle(db, now=t + timedelta(minutes=11)).get("skipped") is None, "and resumes afterwards")
    check(ta.load_state(db).get("pausedUntil") is None, "pause cleared after a good cycle")
    ta.httpx.post = real_post
    ta.telegram_call = fake_call

    db.close()
    print("telegram_alerts_smoke: all checks passed")


if __name__ == "__main__":
    main()
