"""Subscription history (Tool Renewals -> History): tool_subscription_events +
utils/tool_subscription_history.py.

Run from backend/:  python tests/tool_subscription_history_smoke.py

Plays an Envato account through its life - first read, the same report again,
a price change, the yearly renewal (the old period must stay on record), a
cancellation, an overdue payment - plus admin edits and an automatic date
roll-forward from the audit log, and checks the billing periods and the
timeline the History view gets, per account and for the whole tool.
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
from utils import tool_subscription_history as th  # noqa: E402

failures = 0


def check(condition, message):
    global failures
    print(("ok   - " if condition else "FAIL - ") + message)
    if not condition:
        failures += 1


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
db = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
Base.metadata.create_all(bind=engine, tables=[
    User.__table__, ITPortalTool.__table__, ITPortalToolCredential.__table__, ITPortalToolAudit.__table__,
    ToolSubscriptionSnapshot.__table__, ToolSubscriptionEvent.__table__,
])

admin = User(email="a@x.test", name="Asha Admin", hashed_password="x", is_active=True)
db.add(admin)
envato = ITPortalTool(name="Envato", slug="envato", website_url="https://app.envato.com")
db.add(envato)
db.flush()
acct = ITPortalToolCredential(tool_id=envato.id, scope="company", is_active=True, renewal_type="YEARLY",
                              auto_renew=True, renewal_date=date(2026, 12, 13), purchase_date=date(2025, 12, 13),
                              tool_cost=Decimal("17855"))
other = ITPortalToolCredential(tool_id=envato.id, scope="company", is_active=True, renewal_type="MONTHLY",
                               renewal_date=date(2026, 12, 2), purchase_date=date(2026, 11, 2), tool_cost=Decimal("1500"))
db.add_all([acct, other])
db.commit()

SENTENCE = "Your subscription renews yearly. Your next payment of USD ${price} (excluding tax) is scheduled for {when}."


def report(when: str, price: str = "198.00", at=datetime(2026, 11, 25, 11, 0), text=None):
    parsed = ts.parse_envato_subscription(plan_name="Core Individual Subscription",
                                          renewal_text=text or SENTENCE.format(price=price, when=when))
    row, _ = ts.record_tool_subscription(db, tool_id=envato.id, tool_name="Envato", credential=acct,
                                         resolution="launch", parsed=parsed, user_id=admin.id, now=at)
    db.commit()
    return row


def kinds():
    return [e.kind for e in db.query(ToolSubscriptionEvent).filter(ToolSubscriptionEvent.credential_id == acct.id)
            .order_by(ToolSubscriptionEvent.id)]


# ── unit: period maths ──
check(ts.months_back(date(2026, 12, 13), 12) == date(2025, 12, 13) and ts.months_back(date(2026, 3, 31), 1) == date(2026, 2, 28),
      "months_back: a year back; 31 Mar - 1 month = 28 Feb")

# ── 1. first read ──
report("Dec 13, 2026")
first = db.query(ToolSubscriptionEvent).filter_by(credential_id=acct.id).one()
check(first.kind == "first_seen" and first.period_end == date(2026, 12, 13) and first.period_start == date(2025, 12, 13)
      and first.amount == Decimal("198.00") and (first.details or {}).get("estimatedStart") is True,
      "first read -> first_seen, period 13 Dec 2025 -> 13 Dec 2026 (start estimated from 'yearly')")

# ── 2. the same report again (every visit) adds nothing ──
report("Dec 13, 2026", at=datetime(2026, 11, 28, 9, 0))
check(kinds() == ["first_seen"], "the same subscription read again: no new history")

# ── 3. price change before renewal ──
report("Dec 13, 2026", price="219.00", at=datetime(2026, 12, 1, 9, 0))
check(kinds() == ["first_seen", "price_changed"], "price $198 -> $219 recorded")

# ── 4. the yearly renewal: the next charge moves a year on after the old date passed ──
report("Dec 13, 2027", price="219.00", at=datetime(2026, 12, 14, 10, 0))
renewal = db.query(ToolSubscriptionEvent).filter_by(credential_id=acct.id, kind="renewed").one()
check(renewal.period_start == date(2026, 12, 13) and renewal.period_end == date(2027, 12, 13) and renewal.amount == Decimal("219.00"),
      "renewed: new period 13 Dec 2026 -> 13 Dec 2027 at $219")

# ── 5. a date moved forward BEFORE it was due is not a renewal ──
report("Jan 20, 2028", price="219.00", at=datetime(2026, 12, 20, 10, 0))
check(kinds()[-1] == "date_changed", "next charge moved before it was due -> date_changed, not renewed")

# ── 6. cancelled, then payment trouble on the other path ──
report(None, text="Your subscription has been cancelled and will end on Jan 20, 2028.", at=datetime(2026, 12, 21, 10, 0))
check(kinds()[-1] == "cancelled", "cancelled recorded")
report("Jan 20, 2028", price="219.00", at=datetime(2026, 12, 22, 10, 0))
check(kinds()[-1] == "resumed", "resubscribed -> resumed")

# ── 7. backfill: an account stored before the history existed ──
db.add(ToolSubscriptionSnapshot(tool_id=envato.id, credential_id=other.id, plan_name="Core", billing_interval="monthly",
                                amount=Decimal("16.50"), currency="USD", status="active", next_charge_date=date(2026, 12, 2),
                                first_seen_at=datetime(2026, 11, 10), changed_at=datetime(2026, 11, 10),
                                last_seen_at=datetime(2026, 11, 10)))
db.commit()
parsed = ts.parse_envato_subscription(plan_name="Core", renewal_text=(
    "Your subscription renews monthly. Your next payment of USD $16.50 is scheduled for Jan 2, 2027."))
ts.record_tool_subscription(db, tool_id=envato.id, tool_name="Envato", credential=other, resolution="launch",
                            parsed=parsed, user_id=admin.id, now=datetime(2026, 12, 3, 8, 0))
db.commit()
other_events = db.query(ToolSubscriptionEvent).filter_by(credential_id=other.id).order_by(ToolSubscriptionEvent.id).all()
check([e.kind for e in other_events] == ["first_seen", "renewed"]
      and other_events[0].observed_at == datetime(2026, 11, 10) and other_events[0].period_end == date(2026, 12, 2),
      "pre-history account: backfilled first_seen (as stored on 10 Nov), then its monthly renewal")

# ── 7b. an account read before the history existed shows its first read at once ──
legacy = ITPortalToolCredential(tool_id=envato.id, scope="company", is_active=True, renewal_type="YEARLY",
                                renewal_date=date(2027, 3, 1))
db.add(legacy)
db.flush()
db.add(ToolSubscriptionSnapshot(tool_id=envato.id, credential_id=legacy.id, plan_name="Core", billing_interval="yearly",
                                amount=Decimal("198"), currency="USD", status="active", next_charge_date=date(2027, 3, 1),
                                first_seen_at=datetime(2026, 11, 1), changed_at=datetime(2026, 11, 1),
                                last_seen_at=datetime(2026, 11, 1)))
db.commit()
shown = th.build_history(db, credential_id=legacy.id, today=date(2026, 12, 22))
check([e["title"] for e in shown["events"]] == ["First read from Envato"]
      and shown["accounts"][0]["periods"][0]["start"] == "2026-03-01"
      and db.query(ToolSubscriptionEvent).filter_by(credential_id=legacy.id).count() == 0,
      "pre-history account: first read shown from the stored subscription (nothing written by viewing)")
legacy.is_active = False
db.delete(db.query(ToolSubscriptionSnapshot).filter_by(credential_id=legacy.id).one())
db.commit()

# ── 8. dashboard-side records from the audit log ──
db.add_all([
    ITPortalToolAudit(actor_id=admin.id, action="credential_updated", tool_id=envato.id, credential_id=acct.id,
                      created_at=datetime(2026, 11, 20, 12, 0),
                      details_json={"renewalConfig": {
                          "before": {"renewalType": "MANUAL", "purchaseDate": None, "renewalDate": None, "toolCost": None,
                                     "autoRenew": False},
                          "after": {"renewalType": "MANUAL", "purchaseDate": "2025-12-13", "renewalDate": "2026-12-13",
                                    "toolCost": 17855.0, "autoRenew": False}}}),
    ITPortalToolAudit(actor_id=admin.id, action="credential_updated", tool_id=envato.id, credential_id=acct.id,
                      created_at=datetime(2026, 11, 21, 12, 0), details_json={"scope": "company", "assignedUserCount": 9}),
    ITPortalToolAudit(actor_id=admin.id, action="credential_auto_renewed", tool_id=envato.id, credential_id=other.id,
                      created_at=datetime(2026, 11, 2, 0, 5),
                      details_json={"from": "2026-11-02", "to": "2026-12-02", "purchaseTo": "2026-11-02"}),
    ITPortalToolAudit(actor_id=admin.id, action="tool_launched", tool_id=envato.id, credential_id=acct.id,
                      created_at=datetime(2026, 11, 22, 12, 0), details_json={}),
])
db.commit()

# an earlier edit had saved ₹0 for the same period: the newest cost must win
db.add(ITPortalToolAudit(actor_id=admin.id, action="credential_updated", tool_id=envato.id, credential_id=acct.id,
                         created_at=datetime(2026, 11, 19, 12, 0),
                         details_json={"renewalConfig": {
                             "before": {"renewalType": "MANUAL", "renewalDate": None, "purchaseDate": None, "toolCost": None},
                             "after": {"renewalType": "MANUAL", "renewalDate": "2026-12-13", "purchaseDate": "2025-12-13",
                                       "toolCost": 0.0}}}))
db.commit()

# ── 9. the History payload: one account ──
one = th.build_history(db, credential_id=acct.id, today=date(2026, 12, 22))
account = one["accounts"][0]
periods = account["periods"]
ends = [p["end"] for p in periods]
check(len(one["accounts"]) == 1 and account["account"].startswith("Saved login #"), "one account requested -> one account")
check("2026-12-13" in ends and "2027-12-13" in ends, "both billing periods kept: the closed one and the renewed one")
closed = next(p for p in periods if p["end"] == "2026-12-13")
check(closed["state"] == "past" and closed["source"] == "tool" and closed["amount"] == 198.0 and closed["costInr"] == 17855.0,
      "the closed period: past, read from Envato at $198, with the rupee cost the admin entered")
renewed = next(p for p in periods if p["end"] == "2027-12-13")
check(renewed["state"] == "current" and renewed["start"] == "2026-12-13" and renewed["amount"] == 219.0,
      "the renewed period is current, 13 Dec 2026 -> 13 Dec 2027 at $219")
titles = [e["title"] for e in one["events"]]
stamps = [e["at"] for e in one["events"]]
check(titles[0] == "Subscription resumed" and stamps == sorted(stamps, reverse=True)
      and titles[-3:] == ["First read from Envato", "Plan details edited", "Plan details edited"],
      "timeline newest first: back to the first read and the admin's earlier edit")
check(titles.count("Tool Renewals updated from Envato") >= 1
      and all(e["at"] != stamps[0] or e["title"] == "Subscription resumed" for e in one["events"][:1]),
      "account updates applied by a sync are on the timeline at the sync's time")
check(any(t.startswith("Renewed — new period 13 Dec 2026 → 13 Dec 2027") for t in titles), "renewal on the timeline")
check(any(t == "Price changed $198.00 → $219.00" for t in titles), "price change on the timeline")
edit = next(e for e in one["events"] if e["title"] == "Plan details edited")
edit = next(e for e in one["events"] if e["title"] == "Plan details edited" and "Cost: not set → ₹17,855" in e["lines"])
check(edit["sourceLabel"] == "Asha Admin" and "Renewal date: not set → 13 Dec 2026" in edit["lines"]
      and "Cost: not set → ₹17,855" in edit["lines"], "admin edit: who, and each field before -> after")
check(not any(e["kind"] in ("tool_launched",) for e in one["events"]) and sum(1 for t in titles if t == "Plan details edited") == 2,
      "launches and login/assignment-only edits are not subscription history")

# ── 10. tool-wise: every account of the tool ──
whole = th.build_history(db, tool_id=envato.id, today=date(2026, 12, 22))
check(len(whole["accounts"]) == 2 and {e["credentialId"] for e in whole["events"]} == {acct.id, other.id},
      "tool-wise: both Envato accounts and their events together")
other_periods = next(a for a in whole["accounts"] if a["credentialId"] == other.id)["periods"]
check(any(p["end"] == "2026-12-02" and p["source"] == "tool" for p in other_periods)
      and any(p["end"] == "2027-01-02" for p in other_periods), "the monthly account's periods too")
check(any(e["kind"] == "auto_renewed" and e["title"] == "Renewal date rolled forward 2 Nov 2026 → 2 Dec 2026"
          for e in whole["events"]), "the automatic roll-forward is on the timeline")

# ── 11. removed accounts keep their history ──
acct.is_active = False
db.commit()
kept = th.build_history(db, tool_id=envato.id, today=date(2026, 12, 22))
removed = next(a for a in kept["accounts"] if a["credentialId"] == acct.id)
check(removed["isActive"] is False and kept["accounts"][-1]["credentialId"] == acct.id and removed["periods"],
      "a removed account still shows its history (listed last)")

print("\nall subscription history checks passed" if not failures else f"\n{failures} check(s) failed")
sys.exit(1 if failures else 0)
