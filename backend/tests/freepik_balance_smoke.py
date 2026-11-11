"""Freepik / Magnific credits left, per account (utils/tool_balance.py).

Run from backend/:  python tests/freepik_balance_smoke.py

Uses the shape of a real Magnific /app/api/wallet response (plain credits).
One tool has many accounts: covers per-account storage, matching an account by
its Freepik walletId, the person's-last-launch fallback, the extension
endpoint, and the Usage & Spend endpoint keeping Freepik and Kling totals apart.
"""

import os
import sys
from datetime import date, datetime, timedelta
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
from utils.tool_balance import parse_freepik_wallet  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

WALLET = {                        # credit fields of a real Magnific wallet response
    "walletId": "22ed336d-cd97-4b23-a038-689b5b606266", "status": "active", "product": "MAGNIFIC-M",
    "productName": "Premium+", "credits": 14625, "creditsAvailableWithoutOverage": 14625, "totalCredits": 45000,
    "creditsSpend": 30375, "totalPoolCredits": 0, "availablePoolCredits": 0, "spendableCredits": 14625,
    "spendableScope": "personal", "hasExtraCredits": False, "nextBillingDate": "2026-11-12 07:16:03",
    "creditsNextReset": None,
}
OTHER_WALLET = {**WALLET, "walletId": "9f00aa11-0000-4b23-a038-000000000002", "credits": 3200, "totalCredits": 12000,
                "creditsSpend": 8800, "productName": "Premium", "nextBillingDate": "2026-11-20 10:00:00"}
KLING_DATA = {"total": 2100, "points": [{"type": "reward", "name": "referral", "amount": 20000, "balance": 2100,
                                          "endTime": 1796556975979}], "tickets": []}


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
parsed = parse_freepik_wallet(WALLET)
check(parsed["total"] == 14625 and parsed["periodTotal"] == 45000 and parsed["periodSpent"] == 30375,
      "14,625 left of 45,000 this period, 30,375 spent (the menu's 'Spent 30,375 · Available 14.6K')")
check(parsed["plan"] == "Premium+" and parsed["renewsAt"] == "2026-11-12T07:16:03Z", "plan and renewal date")
check(parsed["externalAccountId"] == WALLET["walletId"], "walletId kept to recognise the account later")
check(parse_freepik_wallet({"walletId": "x"}) is None and parse_freepik_wallet({"credits": -5}) is None
      and parse_freepik_wallet("x") is None, "non-wallet payloads rejected")
pooled = parse_freepik_wallet({**WALLET, "availablePoolCredits": 500, "totalPoolCredits": 1000})
check(pooled["pots"][0]["category"] == "pool" and pooled["pots"][0]["left"] == 500, "team pool credits listed separately")

with SessionLocal() as db:
    person = User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")
    admin = User(email="a@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    db.add_all([person, admin])
    db.flush()
    freepik = make_row(db, ITPortalTool, 1, name="Freepik", slug="freepik")
    kling = make_row(db, ITPortalTool, 2, name="Kling", slug="kling")
    acct_a = make_row(db, ITPortalToolCredential, 1, tool_id=freepik.id, scope="company", is_active=True, created_by=admin.id)
    acct_b = make_row(db, ITPortalToolCredential, 2, tool_id=freepik.id, scope="company", is_active=True, created_by=admin.id)
    acct_c = make_row(db, ITPortalToolCredential, 3, tool_id=freepik.id, scope="company", is_active=True, created_by=admin.id)
    kling_acct = make_row(db, ITPortalToolCredential, 4, tool_id=kling.id, scope="company", is_active=True, created_by=admin.id)
    # The person last launched account B from the dashboard.
    db.add(ITPortalToolAudit(actor_id=person.id, action="tool_launched", tool_id=freepik.id, credential_id=acct_b.id,
                             created_at=datetime.utcnow() - timedelta(minutes=30)))
    db.commit()
    IDS = {"freepik": freepik.id, "kling": kling.id, "a": acct_a.id, "b": acct_b.id, "c": acct_c.id, "k": kling_acct.id}

# ── endpoints ──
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


current_tool = {"slug": "freepik"}
main.app.dependency_overrides[get_operational_db] = override_db
main.app.dependency_overrides[require_credit_report_access] = lambda: None
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == current_tool["slug"]).one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).filter(User.email == "p@example.com").one()
R.enforce_workplace_tools_access = lambda user, db: None
# The person's assigned account (the last resort) is C.
R._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: (
    db.get(ITPortalToolCredential, int(explicit_credential_id or IDS["c"])))
client = TestClient(main.app)


def post_wallet(wallet, credential_id=None):
    body = {"tool_slug": "freepik", "usage_ticket": "t", "wallet": wallet}
    if credential_id:
        body["credential_id"] = credential_id
    return client.post("/api/it-tools/extension/freepik/balance", json=body)


r = post_wallet(WALLET, credential_id=IDS["a"])
check(r.status_code == 200 and r.json()["credentialId"] == IDS["a"] and r.json()["resolution"] == "explicit",
      "the extension's logged-in account A is used")
r = post_wallet({**WALLET, "credits": 14500, "creditsSpend": 30500})
check(r.json()["credentialId"] == IDS["a"] and r.json()["resolution"] == "account",
      "no account sent, but walletId is A's -> A (beats the person's last launch, B)")
r = post_wallet(OTHER_WALLET)
check(r.json()["credentialId"] == IDS["b"] and r.json()["resolution"] == "launch",
      "an unknown wallet -> the account the person last launched (B)")
r = post_wallet(OTHER_WALLET)
check(r.json()["changed"] is False, "the same balance again only refreshes 'last seen'")
r = post_wallet({"credits": "lots"})
check(r.status_code == 400, "a non-wallet body is refused")
current_tool["slug"] = "kling"
check(post_wallet(WALLET).status_code == 404, "the Freepik endpoint refuses other tools")
r = client.post("/api/it-tools/extension/kling/balance", json={"tool_slug": "kling", "usage_ticket": "t",
                                                               "credential_id": IDS["k"], "data": KLING_DATA})
check(r.status_code == 200 and r.json()["balance"]["total"] == 21.0, "Kling still stores through the shared path")

with SessionLocal() as db:
    per_account = {row.credential_id for row in db.query(ToolCreditBalanceSnapshot).all()}
    check(per_account == {IDS["a"], IDS["b"], IDS["k"]}, "one balance history per account, never per tool")

body = client.get("/api/reports/credit/live-balances").json()
tools = {t["tool"]: t for t in body["tools"]}
check(set(tools) == {"Freepik", "Kling"}, "Usage & Spend lists each tool separately")
fp = tools["Freepik"]
check(fp["accounts"] == 3 and fp["accountsReported"] == 2 and fp["totalCredits"] == 14500 + 3200,
      f"Freepik total = A + B = 17,700; C not reported yet ({fp['totalCredits']})")
check(fp["periodTotal"] == 57000 and fp["periodSpent"] == 30500 + 8800 and fp["nextRenewal"].startswith("2026-11-12"),
      "period totals and the next renewal across Freepik accounts")
check(tools["Kling"]["totalCredits"] == 21.0, "Kling's 21 is not added to Freepik's credits")
rows = [r for r in body["rows"] if r["tool"] == "Freepik"]
check([r["balance"] is not None for r in rows] == [True, True, False] and rows[0]["balance"]["plan"] == "Premium+",
      "per-account rows, highest balance first, unreported account last")
main.app.dependency_overrides.clear()
print("\nAll Freepik balance checks passed.")
