"""Higgsfield: credits left per account, and credits for generations of
models the ledger table doesn't name yet.

Run from backend/:  python tests/higgsfield_balance_smoke.py

1. utils/tool_balance.parse_higgsfield_credits on the real /fnf/user shape
   (Settings -> Subscription: "Monthly credits left 0 / 10"), the extension
   endpoint, and the Usage & Spend endpoint.
2. providers/higgsfield/normalization._single_uncredited_generation_near: a
   "spend" ledger row for an unmapped model attaches to the ONE generation
   created within the tight window - never with two candidates, never for
   non-generation rows, never to a generation already charged.
"""

import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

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
from providers.higgsfield.models import HiggsfieldGeneration  # noqa: E402
from providers.higgsfield.normalization import _single_uncredited_generation_near  # noqa: E402
from utils.tool_balance import parse_higgsfield_credits  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

FREE = {"plan_type": "free", "billing_period": None, "subscription_credits": 0, "total_plan_credits": 10,
        "package_credits": 0, "bonus_credits": 0, "bonus_credits_expire_at": None, "daily_credits": 0,
        "next_credit_allocation_at": None, "plan_ends_at": None,
        "workspace_id": "5192fdae-efcd-442a-aa4f-c4750f375091", "workspace_type": "private"}
PRO = {**FREE, "plan_type": "pro", "subscription_credits": 420, "total_plan_credits": 600, "package_credits": 100,
       "bonus_credits": 50, "bonus_credits_expire_at": "2026-12-01T00:00:00+00:00", "daily_credits": 5,
       "next_credit_allocation_at": "2026-12-04T07:00:00+00:00", "workspace_id": "ws-pro"}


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


# ── 1. parsing ──
free = parse_higgsfield_credits(FREE)
check(free["total"] == 0 and free["periodTotal"] == 10 and free["periodSpent"] == 10 and free["plan"] == "Free",
      "free plan: 0 left of 10 (Settings -> Subscription: 'Monthly credits left 0 / 10')")
pro = parse_higgsfield_credits(PRO)
check(pro["total"] == 575 and (pro["membership"], pro["topup"], pro["bonus"]) == (420, 100, 55),
      "left = monthly 420 + bought 100 + bonus 50 + daily 5 = 575")
check(pro["periodSpent"] == 180 and pro["renewsAt"].startswith("2026-12-04")
      and pro["soonestExpiryCredits"] == 50 and pro["soonestExpiryAt"].startswith("2026-12-01"),
      "spent this period, next allocation, bonus expiry")
check(pro["externalAccountId"] == "ws-pro", "workspace id kept to recognise the account")
check(parse_higgsfield_credits({"plan_type": "free"}) is None and parse_higgsfield_credits(None) is None,
      "non-credit payloads rejected")

# ── 2. ledger fallback for unmapped models ──
with SessionLocal() as db:
    admin = User(email="a@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    person = User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")
    db.add_all([admin, person])
    db.flush()
    tool = make_row(db, ITPortalTool, 1, name="Higgsfield", slug="higgsfield")
    t0 = datetime(2026, 7, 17, 7, 58, 50)
    lone = make_row(db, HiggsfieldGeneration, 1, provider="higgsfield", tool_id=tool.id, preset_category="seedream_v4_5",
                    provider_created_at=t0, credit_ledger_json=[])
    pair_a = make_row(db, HiggsfieldGeneration, 2, provider="higgsfield", tool_id=tool.id, preset_category="nano_banana",
                      provider_created_at=t0 + timedelta(hours=1), credit_ledger_json=[])
    make_row(db, HiggsfieldGeneration, 3, provider="higgsfield", tool_id=tool.id, preset_category="flux_2",
             provider_created_at=t0 + timedelta(hours=1, seconds=4), credit_ledger_json=[])
    charged = make_row(db, HiggsfieldGeneration, 4, provider="higgsfield", tool_id=tool.id, preset_category="seedream_v4_5",
                       provider_created_at=t0 + timedelta(hours=2),
                       credit_ledger_json=[{"tx_id": "tx-old", "total_credits": -300, "action": "spend"}])
    db.commit()
    event = SimpleNamespace(tool_id=tool.id, credential_id=None)

    def row(at, action="spend", credits=-250, tx="tx-new", name="Seedream 4.5"):
        return {"tx_id": tx, "action": action, "total_credits": credits, "display_name": name,
                "created_at": (at + timedelta(milliseconds=90)).isoformat() + "Z"}

    hit = _single_uncredited_generation_near(db, event, row(t0))
    check(hit is not None and hit.id == lone.id, "an unmapped model's charge attaches to the one generation beside it")
    check(_single_uncredited_generation_near(db, event, row(t0 + timedelta(hours=1))) is None,
          "two generations within 15s -> stays unmatched (never guesses)")
    check(_single_uncredited_generation_near(db, event, row(t0, action="deduct", name="Subscription Cancelled")) is None,
          "a subscription deduction never attaches to a generation")
    check(_single_uncredited_generation_near(db, event, row(t0, action="refund", credits=250)) is None,
          "refunds and grants are not used by this fallback")
    check(_single_uncredited_generation_near(db, event, row(t0 + timedelta(hours=2))) is None,
          "a generation that already has its charge is not charged twice")
    check(_single_uncredited_generation_near(db, event, row(t0 + timedelta(minutes=5))) is None,
          "nothing within 15s -> no match")
    check(_single_uncredited_generation_near(db, SimpleNamespace(tool_id=tool.id, credential_id=777), row(t0)) is None,
          "a charge on another Higgsfield account never lands on this account's generation")
    IDS = {"tool": tool.id}

# ── 1b. endpoint + Usage & Spend ──
with SessionLocal() as db:
    acct = make_row(db, ITPortalToolCredential, 1, tool_id=IDS["tool"], scope="company", is_active=True,
                    created_by=db.query(User).first().id)
    db.commit()
    IDS["acct"] = acct.id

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
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == "higgsfield").one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).filter(User.email == "p@example.com").one()
R.enforce_workplace_tools_access = lambda user, db: None
R._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: (
    db.get(ITPortalToolCredential, int(explicit_credential_id)) if explicit_credential_id else None)
client = TestClient(main.app)
r = client.post("/api/it-tools/extension/higgsfield/balance",
                json={"tool_slug": "higgsfield", "usage_ticket": "t", "credential_id": IDS["acct"], "credits": PRO})
check(r.status_code == 200 and r.json()["balance"]["total"] == 575, f"endpoint stores 575 credits left ({r.status_code})")
check(client.post("/api/it-tools/extension/higgsfield/balance",
                  json={"tool_slug": "higgsfield", "usage_ticket": "t", "credits": {"x": 1}}).status_code == 400,
      "a non-credit body is refused")
hf = next(t for t in client.get("/api/reports/credit/live-balances").json()["tools"] if t["tool"] == "Higgsfield")
check(hf["totalCredits"] == 575 and hf["accountsReported"] == 1 and hf["periodTotal"] == 600,
      "Usage & Spend shows Higgsfield as its own tool")
main.app.dependency_overrides.clear()
print("\nAll Higgsfield checks passed.")
