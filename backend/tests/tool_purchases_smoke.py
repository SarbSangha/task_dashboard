"""Usage & Spend "Tool purchases": each payment on the day it was made
(utils/credit_report/purchases.py).

Run from backend/:  python tests/tool_purchases_smoke.py

Builds company/user tool accounts plus Tool Renew audit history on SQLite
and checks which payments land in a period, as paid or still due.
"""

import os
import sys
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, Numeric, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (loads before utils.credit_report: avoids an import cycle)
from models_new import Base, ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, User  # noqa: E402
from utils.credit_report.purchases import DUE, PAID, load_tool_purchases  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
TODAY = date(2026, 11, 5)


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def make_row(db, model, n, **values):
    for column in model.__table__.columns:
        if column.primary_key or column.name in values or column.foreign_keys:
            continue
        if not (column.nullable or column.default is not None or column.server_default is not None):
            t = column.type
            values[column.name] = (False if isinstance(t, Boolean) else n if isinstance(t, (Integer, Numeric, Float))
                                   else datetime.utcnow() if isinstance(t, DateTime) else TODAY
                                   if isinstance(t, Date) else f"{column.name}-{n}")
    row = model(**values)
    db.add(row)
    db.flush()
    return row


def run(db, start, end, **kw):
    return load_tool_purchases(db, start, end, today=TODAY, **kw)


def paid_on(result, account_id):
    return sorted((i["date"], i["amountRupees"], i["source"]) for i in result["items"]
                  if i["accountId"] == account_id and i["status"] == PAID)


def due_on(result, account_id):
    return sorted((i["date"], i["amountRupees"]) for i in result["items"]
                  if i["accountId"] == account_id and i["status"] == DUE)


with SessionLocal() as db:
    admin = User(email="admin@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    db.add(admin)
    db.flush()
    kling = make_row(db, ITPortalTool, 1, name="Kling", slug="kling")
    heygen = make_row(db, ITPortalTool, 2, name="HeyGen", slug="heygen")
    canva = make_row(db, ITPortalTool, 3, name="Canva", slug="canva")

    def account(tool, n, **values):
        values.setdefault("scope", "company")
        values.setdefault("is_active", True)
        return make_row(db, ITPortalToolCredential, n, tool_id=tool.id, created_by=admin.id, **values)

    def audit(cred, action, details):
        db.add(ITPortalToolAudit(tool_id=cred.tool_id, credential_id=cred.id, actor_id=admin.id, action=action,
                                 details_json=details, created_at=datetime(2026, 1, 1)))

    # 1. Monthly auto-renew whose renewals were never rolled forward (IT Tools page not opened).
    monthly = account(kling, 10, renewal_type="MONTHLY", auto_renew=True, tool_cost=1000,
                      purchase_date=date(2026, 8, 10), renewal_date=date(2026, 9, 10))
    # 2. Quarterly auto-renew rolled forward once over two periods (audit), then two more pending.
    quarterly = account(heygen, 11, renewal_type="QUARTERLY", auto_renew=True, tool_cost=3000,
                        purchase_date=date(2026, 5, 1), renewal_date=date(2026, 8, 1))
    audit(quarterly, "credential_auto_renewed", {"from": "2026-02-01", "to": "2026-08-01",
                                                 "purchaseFrom": "2025-11-01", "purchaseTo": "2026-05-01"})
    # 3. Credit pack re-bought (edit history), plus a 3-day date correction that is not a purchase.
    pack = account(kling, 12, renewal_type="CREDIT_CONSUMPTION", tool_cost=600, purchase_date=date(2026, 9, 15))
    audit(pack, "credential_updated", {"renewalConfig": {
        "before": {"purchaseDate": "2026-06-01", "toolCost": 500, "renewalType": "CREDIT_CONSUMPTION"},
        "after": {"purchaseDate": "2026-09-12", "toolCost": 600, "renewalType": "CREDIT_CONSUMPTION"}}})
    audit(pack, "credential_updated", {"renewalConfig": {
        "before": {"purchaseDate": "2026-09-12", "toolCost": 600, "renewalType": "CREDIT_CONSUMPTION"},
        "after": {"purchaseDate": "2026-09-15", "toolCost": 600, "renewalType": "CREDIT_CONSUMPTION"}}})
    # 4. Manual monthly plan: renewal ahead is due; an overdue one is not "paid".
    manual = account(canva, 13, renewal_type="MONTHLY", auto_renew=False, tool_cost=800,
                     purchase_date=date(2026, 10, 20), renewal_date=date(2026, 11, 20))
    overdue = account(canva, 14, renewal_type="MONTHLY", auto_renew=False, tool_cost=800,
                      purchase_date=date(2026, 9, 1), renewal_date=date(2026, 10, 1))
    # 5. Never counted: free plan, not purchased, zero cost, a person's own account.
    free = account(kling, 15, renewal_type="FREE", tool_cost=999, purchase_date=date(2026, 10, 1))
    unbought = account(kling, 16, renewal_type="NOT_PURCHASED", tool_cost=999, purchase_date=date(2026, 10, 1))
    zero = account(kling, 17, renewal_type="CREDIT_CONSUMPTION", tool_cost=0, purchase_date=date(2026, 10, 1))
    personal = account(kling, 18, scope="user", user_id=admin.id, renewal_type="CREDIT_CONSUMPTION",
                       tool_cost=700, purchase_date=date(2026, 10, 1))
    # 6. Deactivated account: its past purchase still happened, nothing is due.
    retired = account(heygen, 19, renewal_type="MONTHLY", auto_renew=False, is_active=False, tool_cost=400,
                      purchase_date=date(2026, 10, 3), renewal_date=date(2026, 11, 3 + 20))
    db.commit()

    year = run(db, date(2026, 1, 1), TODAY)
    check(paid_on(year, monthly.id) == [("2026-08-10", 1000.0, "purchase"), ("2026-09-10", 1000.0, "auto_renewal"),
                                        ("2026-10-10", 1000.0, "auto_renewal")],
          "monthly auto-renew: purchase + renewals not yet rolled forward count as paid")
    check([d for d, _a, _s in paid_on(year, quarterly.id)] == ["2026-02-01", "2026-05-01", "2026-08-01", "2026-11-01"],
          "quarterly auto-renew: audited renewals + pending ones, May 1 counted once")
    check(paid_on(year, pack.id) == [("2026-06-01", 500.0, "history"), ("2026-09-15", 600.0, "purchase")],
          "credit pack: earlier purchase from edit history at its old cost; 3-day correction ignored")
    check(paid_on(year, manual.id) == [("2026-10-20", 800.0, "purchase")], "manual plan: its purchase date")
    check(paid_on(year, overdue.id) == [("2026-09-01", 800.0, "purchase")],
          "overdue manual renewal is not counted as paid")
    for cred, why in [(free, "free plan"), (unbought, "not purchased"), (zero, "zero cost"), (personal, "user account")]:
        check(not paid_on(year, cred.id), f"{why} is never a purchase")
    check(paid_on(year, retired.id) == [("2026-10-03", 400.0, "purchase")], "deactivated account keeps its past purchase")

    november = run(db, date(2026, 11, 1), date(2026, 11, 30))
    check(due_on(november, monthly.id) == [("2026-11-10", 1000.0)], "auto-renew after today is due, not paid")
    check(due_on(november, manual.id) == [("2026-11-20", 800.0)], "manual renewal ahead is due")
    check(not due_on(november, retired.id), "deactivated account has nothing due")
    check(not due_on(november, overdue.id), "overdue renewal (date passed) is not due")
    check(november["paidRupees"] == 3000.0 and november["paidCount"] == 1, "November paid so far: the quarterly renewal")
    check(november["dueRupees"] == 1800.0 and november["dueCount"] == 2, "November due: Rs 1,000 + Rs 800")

    only_kling = run(db, date(2026, 1, 1), TODAY, tool="Kling")
    check({i["tool"] for i in only_kling["items"]} == {"Kling"}, "Tool filter keeps one tool")
    one_login = run(db, date(2026, 1, 1), TODAY, account_ids=[pack.id])
    check({i["accountId"] for i in one_login["items"]} == {pack.id}, "Account filter keeps one login")
    check(year["paidRupees"] == sum(i["amountRupees"] for i in year["items"] if i["status"] == PAID),
          "paid total is the sum of paid items")
    check(year["items"] == sorted(year["items"], key=lambda i: (i["date"], i["tool"], i["account"]), reverse=True),
          "newest first")

print("\nAll tool purchase checks passed.")
