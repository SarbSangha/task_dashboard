"""A tool's own subscription -> Tool Renewals (utils/tool_subscription.py, Claude first).

Run from backend/:  python tests/tool_subscription_smoke.py

Uses the shape of Claude's /api/organizations/{uuid}/subscription_details seen
live on 2026-11-25. Covers: parsing (interval, currency, next charge, a
cancelled plan, price in major/minor units, plan from capabilities), storing
one row per account, syncing the account (renewal date, monthly + auto-renew,
cost only in rupees, audit), never touching an account matched by a guess or
a not-purchased one, keeping a known plan/price, and the Tool Renewals view.
"""

import os
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from models_new import (  # noqa: E402
    Base, ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, ToolSubscriptionEvent, ToolSubscriptionSnapshot, User,
)
from utils import tool_subscription as ts  # noqa: E402

failures = 0


def check(condition, message):
    global failures
    print(("ok   - " if condition else "FAIL - ") + message)
    if not condition:
        failures += 1


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine, tables=[
    User.__table__, ITPortalTool.__table__, ITPortalToolCredential.__table__, ITPortalToolAudit.__table__,
    ToolSubscriptionSnapshot.__table__, ToolSubscriptionEvent.__table__,
])

# The live response (2026-11-25), as far as it was visible.
LIVE = {
    "billing_interval": "monthly", "currency": "USD", "eligible_for_past_due_cycle_reset": None,
    "gift_details": None, "has_discounts": False, "has_schedule": False, "manual_pause_scheduled_at": None,
    "next_charge_at": "2026-11-26T12:42:34Z", "next_charge_date": "2026-11-26",
    "payment_auth_hosted_invoice_url": None, "plan_ending_at": None, "plan_ending_before": None,
}

# ── parsing ──
p = ts.parse_claude_subscription(LIVE, plan="Pro", organization_id="org-1")
check(p["interval"] == "monthly" and p["currency"] == "USD" and p["status"] == "active", "interval, currency, active")
check(p["nextChargeDate"] == date(2026, 11, 26) and p["nextChargeAt"] == datetime(2026, 11, 26, 12, 42, 34), "next charge (UTC)")
check(p["amount"] is None and "next_charge_date" in p["fieldNames"], "no price in the visible part; field names kept")
check(ts.parse_claude_subscription({**LIVE, "next_charge_amount": 20})["amount"] == Decimal("20.00"), "price in major units")
check(ts.parse_claude_subscription({**LIVE, "amount_cents": 2000})["amount"] == Decimal("20.00"), "price in cents")
check(ts.parse_claude_subscription({**LIVE, "price": {"amount": 20, "currency": "USD"}})["amount"] == Decimal("20.00"), "nested price")
ending = ts.parse_claude_subscription({**LIVE, "plan_ending_at": "2026-12-01T00:00:00Z"})
check(ending["status"] == "cancelled" and ending["nextChargeDate"] is None and ending["endsAt"] == datetime(2026, 12, 1),
      "a plan ending: cancelled, no next charge, ends date")
check(ts.parse_claude_subscription({"foo": 1}) is None and ts.parse_claude_subscription([]) is None, "not a subscription -> None")
check(ts.claude_plan_from_capabilities(["chat", "claude_pro"]) == "Pro"
      and ts.claude_plan_from_capabilities(["claude_max", "claude_pro"]) == "Max"
      and ts.claude_plan_from_capabilities(["raven"]) == "Team" and ts.claude_plan_from_capabilities([]) is None,
      "plan from organization capabilities")

# ── storing + syncing ──
db = SessionLocal()
admin = User(email="a@x.test", name="Admin", hashed_password="x", is_active=True)
db.add(admin)
tool = ITPortalTool(name="Claude", slug="claude", website_url="https://claude.ai")
db.add(tool)
db.flush()
acct = ITPortalToolCredential(tool_id=tool.id, scope="company", is_active=True, renewal_type="MANUAL",
                              renewal_date=date(2026, 11, 20), tool_cost=Decimal("1764"))
free = ITPortalToolCredential(tool_id=tool.id, scope="company", is_active=True, renewal_type="NOT_PURCHASED")
db.add_all([acct, free])
db.commit()

row, changes = ts.record_tool_subscription(db, tool_id=tool.id, tool_name="Claude", credential=acct,
                                           resolution="explicit", parsed=p, user_id=admin.id)
db.commit()
check(row is not None and row.plan_name == "Pro" and row.next_charge_date == date(2026, 11, 26), "stored for the account")
check(acct.renewal_date == date(2026, 11, 26) and acct.renewal_type == "MONTHLY" and acct.auto_renew is True,
      "account synced: renewal date, monthly, auto-renew")
check(acct.tool_cost == Decimal("1764"), "a USD price never overwrites the rupee cost")
audit = db.query(ITPortalToolAudit).filter(ITPortalToolAudit.action == "credential_synced_from_tool").all()
check(len(audit) == 1 and audit[0].details_json["changes"]["renewal_date"] == ["2026-11-20", "2026-11-26"], "change audited")

row2, changes2 = ts.record_tool_subscription(db, tool_id=tool.id, tool_name="Claude", credential=acct,
                                             resolution="explicit", parsed=ts.parse_claude_subscription(LIVE),
                                             user_id=admin.id)
db.commit()
check(changes2 == {} and row2.id == row.id and row2.plan_name == "Pro", "same report again: no changes, one row, plan kept")
check(db.query(ITPortalToolAudit).filter(ITPortalToolAudit.action == "credential_synced_from_tool").count() == 1, "no extra audit")

inr = ts.parse_claude_subscription({**LIVE, "currency": "INR", "next_charge_amount": 1999})
ts.record_tool_subscription(db, tool_id=tool.id, tool_name="Claude", credential=acct, resolution="launch",
                            parsed=inr, user_id=admin.id)
db.commit()
check(acct.tool_cost == Decimal("1999.00"), "a rupee price fills the cost")

ts.record_tool_subscription(db, tool_id=tool.id, tool_name="Claude", credential=acct, resolution="explicit",
                            parsed=ending, user_id=admin.id)
db.commit()
check(acct.auto_renew is False and acct.renewal_date == date(2026, 12, 1), "a cancelled plan: auto-renew off, ends date")

guessed, none = ts.record_tool_subscription(db, tool_id=tool.id, tool_name="Claude", credential=acct,
                                            resolution="inferred", parsed=p, user_id=admin.id)
check(guessed is None and none == {} and acct.renewal_date == date(2026, 12, 1), "a guessed account is never changed")

ts.record_tool_subscription(db, tool_id=tool.id, tool_name="Claude", credential=free, resolution="explicit",
                            parsed=ts.parse_claude_subscription(LIVE, plan="Pro", organization_id="org-2"), user_id=admin.id)
db.commit()
check(free.renewal_type == "NOT_PURCHASED" and free.renewal_date is None, "a not-purchased account isn't changed")

check(ts.account_for_external_id(db, tool.id, "org-1") == acct.id and ts.account_for_external_id(db, tool.id, "org-2") == free.id,
      "each organization remembered for its own account")
view = ts.serialize_subscription(ts.latest_subscriptions(db, [acct.id])[acct.id], "Claude")
check(view["source"] == "Claude" and view["status"] == "cancelled" and view["endsAt"].startswith("2026-12-01"),
      "Tool Renewals view")
check(ts.latest_subscriptions(db, []) == {}, "no accounts -> nothing")

# ── ChatGPT (shapes seen live 2026-11-25: Plus, billed in INR) ──
ENT = {"has_active_subscription": True, "is_active_subscription_gratis": False, "subscription_plan": "chatgptplusplan",
       "expires_at": "2026-12-06T11:26:48+00:00", "renews_at": "2026-12-06T05:26:48+00:00", "cancels_at": None,
       "billing_period": "monthly", "scheduled_plan_change": None, "billing_currency": "INR", "is_delinquent": False}
SUB = {"plan_type": "plus", "is_active": True, "seats_in_use": 1, "seats_entitled": 1, "active_start": "2026-05-06T05:26:48Z",
       "active_until": "2026-12-06T05:26:48Z", "billing_period": "monthly", "will_renew": True,
       "cancellation_outcome": None, "billing_currency": "INR", "is_delinquent": False}
INVOICE = {"created_at": "2026-11-06T05:27:49Z", "amount": 169407, "currency": "inr", "status": "paid",
           "product": {"type": "subscription", "plan": "chatgptplusplan"}}

every_page = ts.parse_chatgpt_subscription(entitlement=ENT, plan_type="plus", account_id="ws-1")
check(every_page["plan"] == "Plus" and every_page["interval"] == "monthly" and every_page["currency"] == "INR",
      "ChatGPT every-page check: Plus, monthly, INR")
check(every_page["nextChargeDate"] == date(2026, 12, 6) and every_page["amount"] is None and every_page["status"] == "active",
      "ChatGPT: renews 6 Dec, no price without the billing page")
billing = ts.parse_chatgpt_subscription(entitlement=ENT, subscription=SUB, latest_invoice=INVOICE, account_id="ws-1")
check(billing["amount"] == Decimal("1694.07"), "ChatGPT billing page: price from the last paid invoice (minor units)")
check(ts.parse_chatgpt_subscription(entitlement={**ENT, "has_active_subscription": False}, plan_type="free") is None,
      "a free ChatGPT workspace has nothing to sync")
cancelled = ts.parse_chatgpt_subscription(entitlement={**ENT, "cancels_at": "2026-12-06T05:26:48+00:00"},
                                          subscription={**SUB, "will_renew": False})
check(cancelled["status"] == "cancelled" and cancelled["nextChargeDate"] is None and cancelled["endsAt"] == datetime(2026, 12, 6, 5, 26, 48),
      "a cancelled ChatGPT plan: ends date, no next charge")
check(ts.parse_chatgpt_subscription(entitlement={**ENT, "is_delinquent": True}, plan_type="plus")["status"] == "past_due",
      "a failed payment shows as past due")
unpaid = ts.parse_chatgpt_subscription(entitlement=ENT, subscription=SUB, latest_invoice={**INVOICE, "status": "open"})
check(unpaid["amount"] is None, "an unpaid invoice isn't taken as the price")

gpt = ITPortalTool(name="CHAT GPT", slug="chat-gpt", website_url="https://chatgpt.com")
db.add(gpt)
db.flush()
gpt_acct = ITPortalToolCredential(tool_id=gpt.id, scope="company", is_active=True, renewal_type="MONTHLY",
                                  auto_renew=True, renewal_date=date(2026, 12, 7), tool_cost=Decimal("1764"))
db.add(gpt_acct)
db.commit()
ts.record_tool_subscription(db, tool_id=gpt.id, tool_name="CHAT GPT", credential=gpt_acct, resolution="explicit",
                            parsed=every_page, user_id=admin.id)
db.commit()
check(gpt_acct.renewal_date == date(2026, 12, 6) and gpt_acct.tool_cost == Decimal("1764"),
      "every-page check fixes the date (7 -> 6 Dec), leaves the cost until the price is known")
ts.record_tool_subscription(db, tool_id=gpt.id, tool_name="CHAT GPT", credential=gpt_acct, resolution="explicit",
                            parsed=billing, user_id=admin.id)
db.commit()
check(gpt_acct.tool_cost == Decimal("1694.07"), "billing page fills the rupee cost (1764 -> 1694.07)")
ts.record_tool_subscription(db, tool_id=gpt.id, tool_name="CHAT GPT", credential=gpt_acct, resolution="explicit",
                            parsed=every_page, user_id=admin.id)
db.commit()
snap = ts.latest_subscriptions(db, [gpt_acct.id])[gpt_acct.id]
check(snap.amount == Decimal("1694.07") and gpt_acct.tool_cost == Decimal("1694.07"),
      "a later every-page check keeps the known price")

# ── Figma (team Admin -> Billing, shapes seen live 2026-11-25) ──
UPCOMING = {"billing_interval": "month", "issued_at": "2026-12-15T05:22:46Z", "past_due_at": "2026-12-15T05:22:46Z",
            "period_starts_at": "2026-12-15T05:22:46Z", "period_ends_at": "2027-01-15T05:22:46Z", "total": 5900,
            "subtotal": 5900, "currency": "usd", "state": "pending", "subtype": "subscription_renewed",
            "tier": "pro", "plan_parent_type": "team"}
OPEN = [{"issued_at": "2026-11-15T05:22:46Z", "past_due_at": "2026-11-15T05:22:46Z", "state": "open", "total": 6568,
         "currency": "usd"}]
NOW = datetime(2026, 11, 25, 12, 0, 0)
fig = ts.parse_figma_subscription(upcoming=UPCOMING, plan_parent_id="team:151", now=NOW)
check(fig["plan"] == "Professional" and fig["interval"] == "monthly" and fig["currency"] == "USD"
      and fig["amount"] == Decimal("59.00"), "Figma: Professional, monthly, $59.00 (cents)")
check(fig["nextChargeDate"] == date(2026, 12, 15) and fig["status"] == "active" and fig["externalAccountId"] == "team:151",
      "Figma: next charge from the upcoming invoice, team id kept")
check(ts.parse_figma_subscription(upcoming=UPCOMING, open_invoices=OPEN, now=NOW)["status"] == "past_due",
      "Figma: an overdue open invoice -> past_due")
check(ts.parse_figma_subscription(upcoming=UPCOMING, open_invoices=[{**OPEN[0], "past_due_at": "2026-12-30T00:00:00Z"}],
                                  now=NOW)["status"] == "active", "Figma: an open invoice not yet due stays active")
check(ts.parse_figma_subscription(upcoming=None) is None and ts.parse_figma_subscription(upcoming={"tier": "pro"}) is None,
      "Figma: no upcoming invoice / no date -> None")
check(ts.parse_figma_subscription(upcoming={**UPCOMING, "tier": "org", "billing_interval": "year"})["plan"] == "Organization",
      "Figma: org tier label")

figma = ITPortalTool(name="Figma", slug="figma", website_url="https://www.figma.com")
db.add(figma)
db.flush()
fig_acct = ITPortalToolCredential(tool_id=figma.id, scope="company", is_active=True, renewal_type="MONTHLY",
                                  auto_renew=True, renewal_date=date(2026, 12, 10), tool_cost=Decimal("5000"))
db.add(fig_acct)
db.commit()
ts.record_tool_subscription(db, tool_id=figma.id, tool_name="Figma", credential=fig_acct, resolution="launch",
                            parsed=fig, user_id=admin.id)
db.commit()
check(fig_acct.renewal_date == date(2026, 12, 15) and fig_acct.tool_cost == Decimal("5000")
      and fig_acct.renewal_type == "MONTHLY", "Figma: date synced, the rupee cost untouched by a USD price")
check(ts.account_for_external_id(db, figma.id, "team:151") == fig_acct.id, "Figma: team remembered for next time")

# ── Envato (account.envato.com, read off the page live 2026-11-25) ──
LIVE_ENVATO = ("Your subscription renews yearly. Your next payment of USD $198.00 (excluding tax) is scheduled for "
               "Dec 13, 2026 — in 18 days.")
env = ts.parse_envato_subscription(plan_name="Core Individual Subscription", renewal_text=LIVE_ENVATO)
check(env["plan"] == "Core Individual" and env["interval"] == "yearly" and env["currency"] == "USD"
      and env["amount"] == Decimal("198.00"), "Envato: Core Individual, yearly, USD 198.00")
check(env["nextChargeDate"] == date(2026, 12, 13) and env["status"] == "active" and env["endsAt"] is None,
      "Envato: next payment 13 Dec 2026")
monthly = ts.parse_envato_subscription(plan_name="Core", renewal_text=(
    "Your subscription renews monthly. Your next payment of $16.50 is scheduled for 5 January 2027."))
check(monthly["interval"] == "monthly" and monthly["currency"] == "USD" and monthly["amount"] == Decimal("16.50")
      and monthly["nextChargeDate"] == date(2027, 1, 5), "Envato: monthly, symbol-only price, day-first date")
ended = ts.parse_envato_subscription(plan_name="Core Individual Subscription",
                                     renewal_text="Your subscription has been cancelled and will end on Dec 13, 2026.")
check(ended["status"] == "cancelled" and ended["nextChargeDate"] is None and ended["endsAt"] == datetime(2026, 12, 13),
      "Envato: a cancelled plan -> ends date, no next charge")
check(ts.parse_envato_subscription(plan_name="x", renewal_text="Your subscription renews yearly.") is None
      and ts.parse_envato_subscription(plan_name="x", renewal_text=None) is None, "Envato: no date -> None")

envato = ITPortalTool(name="Envato", slug="envato", website_url="https://app.envato.com")
db.add(envato)
db.flush()
env_acct = ITPortalToolCredential(tool_id=envato.id, scope="company", is_active=True, renewal_type="MONTHLY",
                                  auto_renew=True, renewal_date=date(2026, 12, 1), tool_cost=Decimal("16000"))
db.add(env_acct)
db.commit()
ts.record_tool_subscription(db, tool_id=envato.id, tool_name="Envato", credential=env_acct, resolution="launch",
                            parsed=env, user_id=admin.id)
db.commit()
check(env_acct.renewal_type == "YEARLY" and env_acct.renewal_date == date(2026, 12, 13) and env_acct.auto_renew is True
      and env_acct.tool_cost == Decimal("16000"), "Envato: yearly + 13 Dec synced, rupee cost untouched")

# ── Splice (splice.com/profile/plans card, read off the page live 2026-11-25) ──
LIVE_SPLICE = [{"name": "Sounds+", "status": "Canceled", "price": "$129.99/yr", "info": "Canceled on November 19, 2026"}]
sp = ts.parse_splice_subscription(cards=LIVE_SPLICE)
check(sp["plan"] == "Sounds+" and sp["interval"] == "yearly" and sp["currency"] == "USD" and sp["amount"] == Decimal("129.99"),
      "Splice: Sounds+, yearly, USD 129.99")
check(sp["status"] == "cancelled" and sp["nextChargeDate"] is None and sp["endsAt"] is None,
      "Splice: 'Canceled on' is when it was cancelled - not taken as an end or charge date")
active = ts.parse_splice_subscription(cards=[
    {"name": "Sounds+", "status": "Canceled", "price": "$129.99/yr", "info": "Canceled on November 19, 2026"},
    {"name": "Creator", "status": "", "price": "$19.99/mo", "info": "Renews on December 11, 2026"},
])
check(active["plan"] == "Creator" and active["interval"] == "monthly" and active["status"] == "active"
      and active["nextChargeDate"] == date(2026, 12, 11), "Splice: the active card wins; renews -> next charge")
ends = ts.parse_splice_subscription(cards=[{"name": "Sounds+", "status": "Canceled", "price": "$129.99/yr",
                                            "info": "Access until November 17, 2027"}])
check(ends["status"] == "cancelled" and ends["endsAt"] == datetime(2027, 11, 17), "Splice: 'until <date>' -> end date")
check(ts.parse_splice_subscription(cards=[{"name": "x", "price": "free"}]) is None
      and ts.parse_splice_subscription(cards=[]) is None, "Splice: no priced card -> None")

splice = ITPortalTool(name="Splice", slug="splice", website_url="https://splice.com")
db.add(splice)
db.flush()
sp_acct = ITPortalToolCredential(tool_id=splice.id, scope="company", is_active=True, renewal_type="MONTHLY",
                                 auto_renew=True, renewal_date=date(2026, 12, 9), tool_cost=Decimal("11000"))
db.add(sp_acct)
db.commit()
ts.record_tool_subscription(db, tool_id=splice.id, tool_name="Splice", credential=sp_acct, resolution="launch",
                            parsed=sp, user_id=admin.id)
db.commit()
check(sp_acct.renewal_type == "YEARLY" and sp_acct.auto_renew is False and sp_acct.renewal_date == date(2026, 12, 9)
      and sp_acct.tool_cost == Decimal("11000"), "Splice: yearly, auto-renew off, date and rupee cost left alone")

# ── review fixes (2026-11-25) ──
per_month = ts.parse_envato_subscription(plan_name="Core", renewal_text=(
    "Your subscription renews monthly. Your next payment of $16.50 per month is scheduled for Jan 2, 2027."))
check(per_month["currency"] == "USD" and per_month["amount"] == Decimal("16.50"),
      "Envato: a word after the price ('per') is not taken as the currency")
check(ts.parse_envato_subscription(plan_name="x", renewal_text=(
    "Your subscription renews yearly. Your next payment of 198.00 EUR is scheduled for Dec 13, 2026."))["currency"] == "EUR",
      "Envato: a currency code after the amount still counts")
pending = ts.parse_splice_subscription(cards=[{"name": "Sounds+", "status": "Pending", "price": "$129.99/yr",
                                               "info": "Renews on December 11, 2026"}])
check(pending["status"] == "active" and pending["nextChargeDate"] == date(2026, 12, 11),
      "Splice: a 'Pending' badge is not read as 'ending' (cancelled)")

pack = ITPortalToolCredential(tool_id=gpt.id, scope="company", is_active=True, renewal_type="CREDIT_CONSUMPTION",
                              renewal_date=None, tool_cost=Decimal("1200"))
db.add(pack)
db.commit()
_, pack_changes = ts.record_tool_subscription(db, tool_id=gpt.id, tool_name="CHAT GPT", credential=pack,
                                              resolution="explicit", parsed=billing, user_id=admin.id)
db.commit()
check(pack_changes == {} and pack.renewal_type == "CREDIT_CONSUMPTION" and pack.renewal_date is None
      and pack.tool_cost == Decimal("1200") and ts.latest_subscriptions(db, [pack.id]).get(pack.id) is not None,
      "a credit pack the admin chose keeps its plan, dates and cost (the report is still stored)")

# Only an account the person launched (or one sharing its login) may be changed; admins always.
from unittest import mock  # noqa: E402

from routers import tool_subscription_router as tsr  # noqa: E402

worker = User(email="w@x.test", name="Worker", hashed_password="x", is_active=True)
db.add(worker)
db.flush()
launched, sibling, stranger = (
    ITPortalToolCredential(tool_id=figma.id, scope="company", is_active=True, login_identifier_encrypted="L1"),
    ITPortalToolCredential(tool_id=figma.id, scope="company", is_active=True, login_identifier_encrypted="L1b"),
    ITPortalToolCredential(tool_id=figma.id, scope="company", is_active=True, login_identifier_encrypted="L2"),
)
db.add_all([launched, sibling, stranger])
db.flush()
logins = {"L1": "design@x.test", "L1b": "Design@X.test", "L2": "other@x.test"}
with mock.patch.object(tsr, "decrypt_secret", side_effect=lambda v: logins.get(v)), \
        mock.patch.object(tsr, "has_any_role", side_effect=lambda user, roles: user.id == admin.id):
    check(not tsr._may_update(db, user=worker, tool_id=figma.id, credential=launched),
          "no launch in the last 24 h -> may not change any account")
    db.add(ITPortalToolAudit(actor_id=worker.id, action="tool_launched", tool_id=figma.id, credential_id=launched.id,
                             created_at=datetime.utcnow(), details_json={}))
    db.commit()
    check(tsr._may_update(db, user=worker, tool_id=figma.id, credential=launched), "the launched account -> allowed")
    check(tsr._may_update(db, user=worker, tool_id=figma.id, credential=sibling),
          "another account with the same login (case-insensitive) -> allowed")
    check(not tsr._may_update(db, user=worker, tool_id=figma.id, credential=stranger),
          "a different company account -> refused")
    check(tsr._may_update(db, user=admin, tool_id=figma.id, credential=stranger), "admins may update any account")

print("\nall tool subscription checks passed" if not failures else f"\n{failures} check(s) failed")
sys.exit(1 if failures else 0)
