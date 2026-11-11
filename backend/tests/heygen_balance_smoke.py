"""HeyGen credits left, per account (utils/tool_balance.py).

Run from backend/:  python tests/heygen_balance_smoke.py

Uses the shape of a real /v1/space/usage.member response as the extension
trims it (Usage & History: "573 remaining", 27 used of 600, resets 4 Dec).
Covers parsing (plan + rollover credits, free per-feature credits), several
HeyGen accounts matched by workspace id, the extension endpoint, and the
Usage & Spend endpoint keeping HeyGen's total apart from other tools.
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
from models_new import Base, ITPortalTool, ITPortalToolAudit, ITPortalToolCredential, User  # noqa: E402
from utils.tool_balance import parse_heygen_usage  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

USAGE = {                          # trimmed from a real HeyGen response
    "workspaceId": "7554588ce71f4de9a76c4c96e46636f3", "workspaceName": "it", "tier": "creator",
    "tierId": "creator_600_ap", "planName": None, "price": 29, "period": "month", "isPaid": True,
    "expiredTs": 1796367981, "periodStart": "2026-11-04T07:06:21",
    "quotas": {
        "avatar_iv_free_credit": {"amount": 3, "total": 3},
        "plan_credit": {"amount": 573, "total": 600},
        "tts_shared_free_ms": {"amount": 600000, "total": 600000},
        "video_upscale_free_credit": {"amount": 1, "total": 1},
        "podcast_free_credit": {"amount": 0, "total": 1},
    },
}
SECOND = {**USAGE, "workspaceId": "aa00000000000000000000000000000b", "tier": "team",
          "quotas": {"plan_credit": {"amount": 1200, "total": 2000}, "rollover_credit": {"amount": 150, "total": 150}}}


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
parsed = parse_heygen_usage(USAGE)
check(parsed["total"] == 573 and parsed["periodTotal"] == 600 and parsed["periodSpent"] == 27,
      "573 remaining of 600, 27 used (Usage & History)")
check(parsed["plan"] == "Creator" and parsed["renewsAt"].startswith("2026-12-04"), "plan Creator, resets on Dec 4")
check({t["type"]: t["left"] for t in parsed["tickets"]} == {"Avatar IV": 3, "Video upscale": 1},
      "free per-feature credits listed; used-up ones and voice milliseconds left out")
check(parsed["externalAccountId"] == USAGE["workspaceId"], "workspace id kept to recognise the account")
second = parse_heygen_usage(SECOND)
check(second["total"] == 1350 and [p["category"] for p in second["pots"]] == ["plan", "rollover"],
      "rollover credits add to what's left (1,200 + 150)")
check(parse_heygen_usage({"quotas": {}}) is None and parse_heygen_usage({"quotas": {"plan_credit": {"amount": "x"}}}) is None
      and parse_heygen_usage(None) is None, "non-usage payloads rejected")

with SessionLocal() as db:
    person = User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")
    admin = User(email="a@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    db.add_all([person, admin])
    db.flush()
    heygen = make_row(db, ITPortalTool, 1, name="HeyGen", slug="heygen")
    acct_a = make_row(db, ITPortalToolCredential, 1, tool_id=heygen.id, scope="company", is_active=True, created_by=admin.id)
    acct_b = make_row(db, ITPortalToolCredential, 2, tool_id=heygen.id, scope="company", is_active=True, created_by=admin.id)
    db.add(ITPortalToolAudit(actor_id=person.id, action="tool_launched", tool_id=heygen.id, credential_id=acct_b.id,
                             created_at=datetime.utcnow() - timedelta(minutes=10)))
    db.commit()
    IDS = {"a": acct_a.id, "b": acct_b.id}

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
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == "heygen").one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).filter(User.email == "p@example.com").one()
R.enforce_workplace_tools_access = lambda user, db: None
R._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: (
    db.get(ITPortalToolCredential, int(explicit_credential_id)) if explicit_credential_id else None)
client = TestClient(main.app)


def post(usage, credential_id=None):
    body = {"tool_slug": "heygen", "usage_ticket": "t", "usage": usage}
    if credential_id:
        body["credential_id"] = credential_id
    return client.post("/api/it-tools/extension/heygen/balance", json=body)


r = post(USAGE, credential_id=IDS["a"])
check(r.status_code == 200 and r.json()["credentialId"] == IDS["a"] and r.json()["balance"]["total"] == 573,
      "account A stores 573 credits left")
r = post({**USAGE, "quotas": {**USAGE["quotas"], "plan_credit": {"amount": 560, "total": 600}}})
check(r.json()["credentialId"] == IDS["a"] and r.json()["resolution"] == "account",
      "no account sent, but the workspace is A's -> A (not the last launch, B)")
r = post(SECOND)
check(r.json()["credentialId"] == IDS["b"] and r.json()["resolution"] == "launch", "a new workspace -> the last launch, B")
check(post({"quotas": {}}).status_code == 400, "a non-usage body is refused")

body = client.get("/api/reports/credit/live-balances").json()
hg = next(t for t in body["tools"] if t["tool"] == "HeyGen")
check(hg["accounts"] == 2 and hg["accountsReported"] == 2 and hg["totalCredits"] == 560 + 1350,
      f"HeyGen total = A + B = 1,910 ({hg['totalCredits']})")
check(hg["periodTotal"] == 2600 and hg["freeTickets"] == 4 and hg["nextRenewal"].startswith("2026-12-04"),
      "period totals, free credits and the next reset across HeyGen accounts")
main.app.dependency_overrides.clear()
print("\nAll HeyGen balance checks passed.")
