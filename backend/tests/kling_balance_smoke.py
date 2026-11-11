"""Kling's own credit balance -> dashboard "credits left" (utils/kling_balance.py).

Run from backend/:  python tests/kling_balance_smoke.py

Uses the shape of a real /api/account/pointAndTicket response (amounts in
hundredths of a credit). Covers parsing, one snapshot per change, account
resolution through the launch audit, the extension endpoint, the Usage & Spend
live-balances endpoint, and that a missing table never breaks the caller.
"""

import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, Numeric, create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (loads before utils.credit_report: avoids an import cycle)
from models_new import (  # noqa: E402
    Base, ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, ToolCreditBalanceSnapshot, User,
)
from utils.kling_balance import (  # noqa: E402
    latest_balances, parse_kling_points, record_kling_balance, safe_latest_balances, serialize_snapshot,
)

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

NOW_MS = 1793883640314
KLING_DATA = {                       # trimmed from a real Kling response
    "points": [{"orderId": "947283798297821238", "type": "reward", "amount": 20000, "balance": 2100,
                "startTime": 1793878575979, "endTime": 1796556975979, "trial": False,
                "name": "inviter_invitation_20000_point_reward"}],
    "futurePoints": [],
    "tickets": [{"orderId": "944730089047720021", "type": "hq_5s", "packageType": "reward", "amount": 3, "balance": 3,
                 "startTime": 1793269724240, "endTime": 1795948124240},
                {"type": "hq_10s", "amount": 1, "balance": 0, "endTime": 1795948124240}],
    "nextApplyTime": 1793923200000,
    "total": 2100,
}


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def make_row(db, model, n, **values):
    for column in model.__table__.columns:
        if column.primary_key or column.name in values or column.foreign_keys:
            continue
        is_identity = column.name.endswith(("_id", "_uuid")) or column.name in {"identifier", "reference"}
        if is_identity and column.type.python_type is str:
            values[column.name] = f"{column.name}-{n}"
        elif not (column.nullable or column.default is not None or column.server_default is not None):
            t = column.type
            values[column.name] = (False if isinstance(t, Boolean) else n if isinstance(t, (Integer, Numeric, Float))
                                   else datetime.utcnow() if isinstance(t, DateTime) else date.today()
                                   if isinstance(t, Date) else f"{column.name}-{n}")
    row = model(**values)
    db.add(row)
    db.flush()
    return row


# ── parsing ──
parsed = parse_kling_points(KLING_DATA)
check(parsed["total"] == 21.0, "total 2100 hundredths = 21 credits (the dialog's 'Remaining Credits 21')")
check((parsed["membership"], parsed["topup"], parsed["bonus"]) == (0.0, 0.0, 21.0), "a reward pot counts as Bonus (0 + 0 + 21)")
check(parsed["tickets"] == [{"type": "hq_5s", "left": 3, "expiresAt": parsed["tickets"][0]["expiresAt"]}],
      "3 free 5s video tickets kept, used-up ticket dropped")
check(parsed["soonestExpiryCredits"] == 21.0 and parsed["soonestExpiryAt"].startswith("2026-12-06"),
      "21 credits expire on 6 Dec 2026 (the referral bonus's expiry)")
check(parse_kling_points({"points": []}) is None and parse_kling_points("x") is None, "non-balance payloads rejected")
membership = parse_kling_points({"total": 4500, "points": [
    {"type": "membership_daily", "name": "daily_free", "balance": 2500},
    {"type": "purchase", "name": "top up", "balance": 1000},
    {"type": "reward", "name": "referral", "balance": 1000}]})
check((membership["membership"], membership["topup"], membership["bonus"]) == (25.0, 10.0, 10.0),
      "membership / top-up / bonus split")

with SessionLocal() as db:
    user = User(email="u@example.com", name="Feroz", hashed_password="x", is_admin=False, position="user")
    admin = User(email="a@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    db.add_all([user, admin])
    db.flush()
    kling = make_row(db, ITPortalTool, 1, name="Kling", slug="kling")
    account = make_row(db, ITPortalToolCredential, 1, tool_id=kling.id, scope="company", is_active=True, created_by=admin.id)
    other = make_row(db, ITPortalToolCredential, 2, tool_id=kling.id, scope="company", is_active=True, created_by=admin.id)
    db.commit()

    t0 = datetime(2026, 11, 5, 12, 0)
    snap, changed = record_kling_balance(db, tool_id=kling.id, credential=account, resolution="explicit",
                                         scope="PERSONAL", parsed=parsed, user_id=user.id, now=t0)
    db.commit()
    check(changed, "first report stored")
    _, changed = record_kling_balance(db, tool_id=kling.id, credential=account, resolution="explicit",
                                      scope="PERSONAL", parsed=parsed, user_id=user.id, now=t0 + timedelta(minutes=5))
    db.commit()
    check(not changed and db.query(ToolCreditBalanceSnapshot).count() == 1, "same balance again: no new row")
    check(db.query(ToolCreditBalanceSnapshot).one().last_seen_at == t0 + timedelta(minutes=5), "...only last_seen_at moves")
    spent = parse_kling_points({**KLING_DATA, "total": 0, "points": [{**KLING_DATA["points"][0], "balance": 0}]})
    _, changed = record_kling_balance(db, tool_id=kling.id, credential=account, resolution="explicit",
                                      scope="PERSONAL", parsed=spent, user_id=user.id, now=t0 + timedelta(minutes=9))
    db.commit()
    latest = latest_balances(db, [account.id, other.id])
    check(changed and latest[account.id].total_credits == 0.0 and other.id not in latest,
          "a new balance becomes the latest; unreported account has none")
    data = serialize_snapshot(latest[account.id], now=t0 + timedelta(hours=30))
    check(data["stale"] and data["total"] == 0.0, "a balance not reported for a day is marked stale")

# ── a missing table never breaks the caller ──
with SessionLocal() as db:
    db.execute(text("ALTER TABLE tool_credit_balance_snapshots RENAME TO tool_credit_balance_snapshots_off"))
    db.commit()
    check(safe_latest_balances(db, [1]) == {}, "no table yet -> {} instead of an error")
    check(db.query(User).count() == 2, "...and the session still works afterwards")
    db.execute(text("ALTER TABLE tool_credit_balance_snapshots_off RENAME TO tool_credit_balance_snapshots"))
    db.commit()

# ── the endpoints ──
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from routers import it_tools_router as R  # noqa: E402
from utils.permissions import require_credit_report_access  # noqa: E402


def override_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


main.app.dependency_overrides[get_operational_db] = override_db
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == "kling").one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).filter(User.email == "u@example.com").one()
R.enforce_workplace_tools_access = lambda user, db: None
R._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: (
    db.get(ITPortalToolCredential, int(explicit_credential_id)) if explicit_credential_id else None)
client = TestClient(main.app)

with SessionLocal() as db:      # the person launched the *other* account from the dashboard an hour ago
    db.add(ITPortalToolAudit(actor_id=db.query(User).filter(User.email == "u@example.com").one().id,
                             action="tool_launched", tool_id=1, credential_id=2,
                             created_at=datetime.utcnow() - timedelta(hours=1)))
    db.commit()
r = client.post("/api/it-tools/extension/kling/balance",
                json={"tool_slug": "kling", "usage_ticket": "t", "scope": "PERSONAL", "data": KLING_DATA})
check(r.status_code == 200 and r.json()["credentialId"] == 2 and r.json()["balance"]["total"] == 21.0,
      f"no account from the extension -> the person's last launch is used ({r.status_code})")
r = client.post("/api/it-tools/extension/kling/balance",
                json={"tool_slug": "kling", "usage_ticket": "t", "credential_id": 1, "data": KLING_DATA})
check(r.status_code == 200 and r.json()["credentialId"] == 1, "the extension's own account wins")
r = client.post("/api/it-tools/extension/kling/balance", json={"tool_slug": "kling", "usage_ticket": "t", "data": {"x": 1}})
check(r.status_code == 400, "a non-balance body is refused")

main.app.dependency_overrides[require_credit_report_access] = lambda: None
r = client.get("/api/reports/credit/live-balances")
body = r.json()
kling_total = next(t for t in body["tools"] if t["tool"] == "Kling")
check(r.status_code == 200 and kling_total["accounts"] == 2 and kling_total["accountsReported"] == 2
      and kling_total["totalCredits"] == 42.0 and kling_total["freeTickets"] == 6,
      f"Usage & Spend sums Kling's two accounts: 21 + 21 credits, 6 tickets ({kling_total.get('totalCredits')})")
check(kling_total["bonus"] == 42.0 and kling_total["soonestExpiry"]["credits"] == 21.0, "split and next expiry included")
main.app.dependency_overrides.clear()
print("\nAll Kling balance checks passed.")
