"""ElevenLabs credits left, per account (utils/tool_balance.py).

Run from backend/:  python tests/elevenlabs_balance_smoke.py

Uses the shape of a real /v1/user/subscription response (credits are
"characters": left = character_limit - character_count). Covers parsing,
several ElevenLabs accounts matched by workspace id, the extension endpoint,
and the Usage & Spend endpoint keeping ElevenLabs' total apart.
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
from utils.tool_balance import parse_elevenlabs_subscription  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

FREE = {"tier": "free", "status": "free", "character_count": 0, "character_limit": 10000,
        "next_character_count_reset_unix": 1796494002, "billing_period": "monthly_period",
        "character_refresh_period": "monthly_period", "currency": "usd", "max_credit_limit_extension": 0}
CREATOR = {**FREE, "tier": "creator", "status": "active", "character_count": 41250, "character_limit": 100000}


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
free = parse_elevenlabs_subscription(FREE, "573909c45bfd491f9793d66ed1ba456d")
check(free["total"] == 10000 and free["periodTotal"] == 10000 and free["periodSpent"] == 0, "free plan: 10,000 left of 10,000")
check(free["plan"] == "Free" and free["renewsAt"].startswith("2026-12-05"), "plan and next reset")
check(free["externalAccountId"] == "573909c45bfd491f9793d66ed1ba456d", "workspace id kept to recognise the account")
creator = parse_elevenlabs_subscription(CREATOR)
check(creator["total"] == 58750 and creator["periodSpent"] == 41250 and creator["plan"] == "Creator",
      "Creator: 100,000 - 41,250 used = 58,750 left")
check(parse_elevenlabs_subscription({**CREATOR, "character_count": 120000})["total"] == 0, "never below zero")
check(parse_elevenlabs_subscription({"tier": "free"}) is None and parse_elevenlabs_subscription("x") is None,
      "non-subscription payloads rejected")

with SessionLocal() as db:
    person = User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")
    admin = User(email="a@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin")
    db.add_all([person, admin])
    db.flush()
    tool = make_row(db, ITPortalTool, 1, name="ElevenLabs", slug="elevenlabs")
    acct_a = make_row(db, ITPortalToolCredential, 1, tool_id=tool.id, scope="company", is_active=True, created_by=admin.id)
    acct_b = make_row(db, ITPortalToolCredential, 2, tool_id=tool.id, scope="company", is_active=True, created_by=admin.id)
    db.add(ITPortalToolAudit(actor_id=person.id, action="tool_launched", tool_id=tool.id, credential_id=acct_b.id,
                             created_at=datetime.utcnow() - timedelta(minutes=5)))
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
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == "elevenlabs").one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).filter(User.email == "p@example.com").one()
R.enforce_workplace_tools_access = lambda user, db: None
R._resolve_usage_event_credential = lambda db, tool_id, user_id, explicit_credential_id=None: (
    db.get(ITPortalToolCredential, int(explicit_credential_id)) if explicit_credential_id else None)
client = TestClient(main.app)


def post(subscription, workspace_id=None, credential_id=None):
    body = {"tool_slug": "elevenlabs", "usage_ticket": "t", "subscription": subscription, "workspace_id": workspace_id}
    if credential_id:
        body["credential_id"] = credential_id
    return client.post("/api/it-tools/extension/elevenlabs/balance", json=body)


r = post(CREATOR, "ws-a", credential_id=IDS["a"])
check(r.status_code == 200 and r.json()["credentialId"] == IDS["a"] and r.json()["balance"]["total"] == 58750,
      "account A stores 58,750 credits left")
r = post({**CREATOR, "character_count": 50000}, "ws-a")
check(r.json()["credentialId"] == IDS["a"] and r.json()["resolution"] == "account",
      "no account sent, workspace is A's -> A (not the last launch, B)")
r = post(FREE, "ws-b")
check(r.json()["credentialId"] == IDS["b"] and r.json()["resolution"] == "launch", "a new workspace -> the last launch, B")
check(post({"tier": "free"}).status_code == 400, "a non-subscription body is refused")

body = client.get("/api/reports/credit/live-balances").json()
el = next(t for t in body["tools"] if t["tool"] == "ElevenLabs")
check(el["accounts"] == 2 and el["accountsReported"] == 2 and el["totalCredits"] == 50000 + 10000,
      f"ElevenLabs total = A + B = 60,000 ({el['totalCredits']})")
check(el["periodTotal"] == 110000 and el["periodSpent"] == 50000, "period totals across ElevenLabs accounts")
main.app.dependency_overrides.clear()
print("\nAll ElevenLabs balance checks passed.")
