"""Google Flow: credits left per company account.

Run from backend/:  python tests/flow_balance_smoke.py

utils/tool_balance.parse_flow_credits on the real balance payload (captured
live on flow.google.com, 2026-11-06: the account menu read "50 AI credits"),
the extension endpoint's account matching by the signed-in Google login, and
the Usage & Spend endpoint.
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
from models_new import Base, ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, ToolCreditBalanceSnapshot, User  # noqa: E402
from utils.credential_crypto import encrypt_secret  # noqa: E402
from utils.tool_balance import parse_flow_credits  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

LIVE = [50, 3, 4, 1, None, 50, [1793949954, 176640000]]      # real payload, free account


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
live = parse_flow_credits(LIVE, "k1")
check(live["total"] == 50 and live["periodTotal"] == 50 and live["periodSpent"] == 0 and live["plan"] == "Daily credits",
      "live payload: 50 credits left of the 50 daily (account menu: '50 AI credits')")
check(live["renewsAt"] is None, "the undocumented timestamp is not shown as a refill date")
after = parse_flow_credits([46, 3, 4, 1, None, 46, [1793949954, 0]])     # real, after a 4-credit generation
check(after["total"] == 46 and after["periodTotal"] == 50 and after["periodSpent"] == 4,
      "after spending 4: '46 of 50' (was wrongly '46 of 46' - [5] is daily credits LEFT, not the allowance)")
paid = parse_flow_credits([1046, 2, 4, 1, None, 46, [1793949954, 0]])
check(paid["total"] == 1046 and (paid["membership"], paid["bonus"]) == (1000, 46) and paid["periodTotal"] is None,
      "plan credits on top of the daily ones: split shown, no misleading 'of 50'")
odd = parse_flow_credits([30, 3, 4, 1, None, 40, [1793949954, 0]])
check(odd["total"] == 30 and odd["periodTotal"] is None and odd["pots"] == [],
      "daily-left above the balance (never seen) -> total only, no guess")
check(all(parse_flow_credits(bad) is None for bad in (None, [], ["50", 1, 1, 1, None, 50, []], [True, 0, 0, 0, None, 50, []],
                                                    [-5, 0, 0, 0, None, 50, []], {"x": 1})),
      "non-balance payloads rejected")

# ── endpoint ──
with SessionLocal() as db:
    admin = User(email="a@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    person = User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")
    db.add_all([admin, person])
    db.flush()
    tool = make_row(db, ITPortalTool, 1, name="Flow", slug="flow")
    first = make_row(db, ITPortalToolCredential, 1, tool_id=tool.id, scope="company", is_active=True, user_id=None,
                     login_method="google", login_identifier_encrypted=encrypt_secret("first@company.test"),
                     created_by=admin.id)
    second = make_row(db, ITPortalToolCredential, 2, tool_id=tool.id, scope="company", is_active=True, user_id=None,
                      login_method="google", login_identifier_encrypted=encrypt_secret("Second@Company.test"),
                      created_by=admin.id)
    db.commit()
    IDS = {"tool": tool.id, "first": first.id, "second": second.id}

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
main.app.dependency_overrides[require_credit_report_access] = lambda: None
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == "flow").one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).filter(User.email == "p@example.com").one()
R.enforce_workplace_tools_access = lambda user, db: None
client = TestClient(main.app)
URL = "/api/it-tools/extension/flow/balance"

# Round 9 (SEC-B3-02): naming a company account's login is no longer enough -
# only someone who launched that account from the dashboard may write its balance.
r = client.post(URL, json={"tool_slug": "flow", "credits": [38, 3, 4, 1, None, 38, [1793949954, 0]],
                           "account_email": " second@company.TEST "})
check(r.status_code == 200 and r.json().get("skipped") == R.BALANCE_ACCOUNT_SKIPPED and "credentialId" not in r.json(),
      "a user who never launched that company account can't overwrite its balance")
r2 = client.post(URL, json={"tool_slug": "flow", "credits": [38, 3, 4, 1, None, 38, [1793949954, 0]],
                            "account_email": "nobody@gmail.test"})
check(r2.json().get("skipped") == r.json().get("skipped"),
      "...and the reply is the same as for a non-company login (no company-account oracle)")
with SessionLocal() as db:
    check(db.query(ToolCreditBalanceSnapshot).count() == 0, "...nothing was written")
    _person = db.query(User).filter(User.email == "p@example.com").one().id
    for _cred in (IDS["first"], IDS["second"]):
        db.add(ITPortalToolAudit(action="tool_launched", tool_id=IDS["tool"], actor_id=_person, credential_id=_cred))
    db.commit()

r = client.post(URL, json={"tool_slug": "flow", "credits": [38, 3, 4, 1, None, 38, [1793949954, 0]],
                           "account_email": " second@company.TEST "})
body = r.json()
check(r.status_code == 200 and body["credentialId"] == IDS["second"] and body["resolution"] == "explicit",
      f"signed-in Google login picks its own company Flow account ({r.status_code})")
with SessionLocal() as db:
    snap = db.query(ToolCreditBalanceSnapshot).one()
    check(snap.total_credits == 38 and snap.external_account_id and "@" not in snap.external_account_id,
          "stored 38 left; only a hash of the login is kept, never the address")

r = client.post(URL, json={"tool_slug": "flow", "credits": LIVE, "account_email": "someone@gmail.test"})
check(r.status_code == 200 and r.json().get("skipped"), "a Google account that is no company Flow account is not stored")
with SessionLocal() as db:
    check(db.query(ToolCreditBalanceSnapshot).count() == 1, "...and nothing was written for it")

r = client.post(URL, json={"tool_slug": "flow", "credits": LIVE, "account_email": "first@company.test",
                           "credential_id": IDS["second"]})
check(r.json()["credentialId"] == IDS["first"],
      "the signed-in Google account wins over the account launched from the dashboard (Flow profile switched)")
# FIX1-02: a client-sent credential_id is only trusted with proof - here the
# dashboard launch audit of this person for that account (as in real use: the
# extension's credential_id comes from that launch).
with SessionLocal() as db:
    person_id = db.query(User).filter(User.email == "p@example.com").one().id
    db.add(ITPortalToolAudit(action="tool_launched", tool_id=IDS["tool"], actor_id=person_id,
                             credential_id=IDS["second"]))
    db.commit()
r = client.post(URL, json={"tool_slug": "flow", "credits": LIVE, "credential_id": IDS["second"]})
check(r.json()["credentialId"] == IDS["second"], "with no signed-in login known, the launched account is used")

check(client.post(URL, json={"tool_slug": "flow", "credits": [], "account_email": "first@company.test"}).status_code == 400,
      "a non-balance body is refused")

client.post(URL, json={"tool_slug": "flow", "credits": LIVE, "account_email": "first@company.test"})
flow = next(t for t in client.get("/api/reports/credit/live-balances").json()["tools"] if t["tool"] == "Flow")
check(flow["totalCredits"] == 100 and flow["accountsReported"] == 2,
      "Usage & Spend shows Flow as its own tool, summed over its accounts (50 + 50)")
main.app.dependency_overrides.clear()
print("\nAll Flow balance checks passed.")
