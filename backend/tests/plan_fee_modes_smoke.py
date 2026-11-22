"""Plan fees in Total spent: "spread" over the plan vs "paid" on the payment day
(utils/credit_report/costing.py: plan_months, load_cost_setup fee_mode).

Run from backend/:  python tests/plan_fee_modes_smoke.py

The Envato case that was wrong: Rs 17,934 a YEAR, bought 13 Dec 2025, renews
13 Dec 2026 (Tool Renewals "Custom dates"). It used to count as a monthly
fee - Rs 17,722 in a 30-day window.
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
from models_new import Base, ITPortalTool, ITPortalToolCredential  # noqa: E402
from utils.credit_report.costing import (  # noqa: E402
    FEE_MODE_PAID, FEE_MODE_SPREAD, load_cost_setup, normalize_fee_mode, plan_months,
)
from utils.credit_report.display import DisplayConfig  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
TODAY = date(2026, 11, 19)
START, END = date(2026, 10, 21), date(2026, 11, 19)      # the "30 days" in the report
checks = 0


def check(condition, message):
    global checks
    if not condition:
        raise AssertionError(message)
    checks += 1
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


# ── plan length ──
check(plan_months("MANUAL", date(2025, 12, 13), date(2026, 12, 13)) == 12, "custom dates 13 Dec 2025 -> 13 Dec 2026 = a 12-month plan")
check(plan_months("YEARLY", None, None) == 12 and plan_months("QUARTERLY", None, None) == 3
      and plan_months("HALF_YEARLY", None, None) == 6 and plan_months("MONTHLY", None, None) == 1, "plan types from Tool Renewals")
check(plan_months("MANUAL", None, None) == 1 and plan_months("MANUAL", None, None, "annual") == 12,
      "no plan type or dates: the report's billing setting, else monthly")
check(plan_months("MANUAL", date(2026, 1, 20), date(2026, 4, 10)) == 2, "custom dates count whole months only")
check(normalize_fee_mode("PAID") == "paid" and normalize_fee_mode("bogus") == "spread", "unknown modes fall back to spread")

with SessionLocal() as db:
    envato_tool = make_row(db, ITPortalTool, 1, name="Envato", slug="envato")
    chatgpt_tool = make_row(db, ITPortalTool, 2, name="ChatGPT", slug="chatgpt")
    canva_tool = make_row(db, ITPortalTool, 3, name="Canva", slug="canva")

    def account(tool, n, **values):
        values.update(scope="company", is_active=True)
        return make_row(db, ITPortalToolCredential, n, tool_id=tool.id, **values)

    envato = account(envato_tool, 11, renewal_type="MANUAL", purchase_date=date(2025, 12, 13),
                     renewal_date=date(2026, 12, 13), tool_cost=17934)
    chatgpt = account(chatgpt_tool, 12, renewal_type="MONTHLY", auto_renew=True, purchase_date=date(2026, 9, 5),
                      renewal_date=date(2026, 11, 5), tool_cost=1700)     # renewal 5 Nov due, not rolled yet
    canva = account(canva_tool, 13, renewal_type="MANUAL", tool_cost=3953)  # no dates at all
    db.commit()

    display = DisplayConfig()
    spread = load_cost_setup(db, START, END, display, fee_mode=FEE_MODE_SPREAD, today=TODAY)
    paid = load_cost_setup(db, START, END, display, fee_mode=FEE_MODE_PAID, today=TODAY)
    december = load_cost_setup(db, date(2025, 12, 1), date(2025, 12, 31), display, fee_mode=FEE_MODE_PAID, today=TODAY)

    e_spread = spread.accounts[envato.id].period_fee
    check(abs(e_spread - 17934 / 12 * (11 / 31 + 19 / 30)) < 0.01 and 1450 < e_spread < 1500,
          f"spread: Envato is 1/12 of its yearly fee a month - Rs {e_spread:,.0f} for 21 Oct-19 Nov (was Rs 17,722)")
    check(spread.accounts[envato.id].monthly_fee == 17934 / 12, "spread: Envato's monthly equivalent is fee / 12")
    check(paid.accounts[envato.id].period_fee == 0, "paid: Envato counts Rs 0 for 21 Oct-19 Nov (bought 13 Dec 2025)")
    check(december.accounts[envato.id].period_fee == 17934, "paid: Envato counts the full Rs 17,934 in December 2025")

    check(paid.accounts[chatgpt.id].period_fee == 1700, "paid: a monthly plan counts once, on its 5 Nov renewal")
    check(abs(spread.accounts[chatgpt.id].period_fee - 1700 * (11 / 31 + 19 / 30)) < 0.01,
          "spread: a monthly plan is pro-rated by days as before")

    canva_paid = next(a for a in paid.other_accounts if a.id == canva.id)
    check(canva_paid.undated and canva_paid.period_fee > 0 and [a.id for a in paid.undated_accounts] == [canva.id],
          "paid: a plan with no purchase or renewal date is spread instead, and listed as undated")
    check(not spread.undated_accounts, "spread: nothing is listed as undated")
    check(paid.fee_mode == "paid" and spread.fee_mode == "spread", "the mode used is reported")

print(f"\nall {checks} plan fee mode checks passed")
