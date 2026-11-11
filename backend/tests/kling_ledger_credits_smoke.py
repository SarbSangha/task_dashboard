"""Kling credits from Kling's own ledger (Credit Details -> Consumed).

Run from backend/:  python tests/kling_ledger_credits_smoke.py

Covers utils/kling_trade_credits.apply_kling_trade_rows (match by task id,
hundredths -> credits, admin credits kept, nothing created), the
POST /api/it-tools/extension/kling/trade-credits endpoint, and the rule that
Kling-billed sources beat click-time estimates when usage events merge.
"""

import os
import sys
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import Boolean, Date, DateTime, Float, Integer, Numeric, create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (loads before utils.credit_report: avoids an import cycle)
from models_new import (  # noqa: E402
    Base, GenerationRecord, ITPortalTool, ITPortalToolAudit, ITPortalToolUsageEvent, User,
)
from routers import it_tools_router as R  # noqa: E402
from utils.kling_trade_credits import LEDGER_METADATA_KEY, apply_kling_trade_rows, ledger_credits  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


# SQLAlchemy's recipe so SQLite honours SAVEPOINTs like Postgres does: without
# it, a rolled-back savepoint in the endpoint undoes the whole transaction.
@event.listens_for(engine, "connect")
def _sqlite_no_implicit_begin(dbapi_connection, _record):
    dbapi_connection.isolation_level = None


@event.listens_for(engine, "begin")
def _sqlite_explicit_begin(connection):
    connection.exec_driver_sql("BEGIN")


Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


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


# ── amount conversion ──
check(ledger_credits(-2500) == 25.0, "-2500 hundredths = 25 credits")
check(ledger_credits(-2450) == 24.5, "-2450 = 24.5 (not 2450, the extension's round-hundred guess)")
check(ledger_credits(1500) is None and ledger_credits("x") is None, "refunds and junk are not charges")

with SessionLocal() as db:
    user = User(email="u@example.com", name="Feroz", hashed_password="x", is_admin=False, position="user")
    db.add(user)
    db.flush()
    kling = make_row(db, ITPortalTool, 1, name="Kling", slug="kling", launch_mode="extension_autofill")

    def generation(n, task_id, credits, admin=None):
        event = make_row(db, ITPortalToolUsageEvent, n, tool_id=kling.id, user_id=user.id, credits_burned=credits,
                         source="dom_balance_fallback", generation_id=task_id, metadata_json={"creditSource": "dom_balance_fallback"})
        record = make_row(db, GenerationRecord, n, provider="kling", provider_task_id=task_id,
                          provider_generation_id=task_id, credits_burned=credits, admin_credits=admin,
                          source_usage_event_id=event.id, owner_user_id=user.id)
        return record, event

    wrong, wrong_event = generation(1, "325852130530118", 1.0)            # the video from the report: 1 instead of 25
    right, right_event = generation(2, "325852533301013", 25.0)           # already right
    admin_set, _ = generation(3, "325852000000001", 3.0, admin=40.0)      # an admin fixed it by hand
    db.commit()

    summary = apply_kling_trade_rows(db, [
        {"taskId": "325852130530118", "amount": -2500, "createTime": 1793881048000, "taskType": "m2v_img2video_hq", "type": "consume"},
        {"taskId": 325852533301013, "amount": -2500, "type": "consume"},
        {"taskId": "325852000000001", "amount": -5000, "type": "consume"},
        {"taskId": "999999999999999", "amount": -3000, "type": "consume"},     # not captured by the dashboard
        {"taskId": "325852130530118", "amount": 2500, "type": "refund"},       # refunds are not charges
    ], actor_id=user.id, tool_id=kling.id)
    db.commit()
    db.refresh(wrong); db.refresh(wrong_event); db.refresh(admin_set); db.refresh(right_event)

    check(wrong.credits_burned == 25.0 and wrong_event.credits_burned == 25.0, "1-credit video corrected to 25 (record + event)")
    check(wrong_event.metadata_json[LEDGER_METADATA_KEY]["previousCredits"] == 1.0
          and wrong_event.metadata_json["creditSource"] == "kling_trade_history", "event marked ledger-confirmed, old value kept")
    check(admin_set.credits_burned == 3.0 and admin_set.admin_credits == 40.0, "admin-entered credits left alone")
    check(right_event.metadata_json.get(LEDGER_METADATA_KEY) is not None, "already-right event is marked confirmed too")
    check(summary["corrected"] == 1 and summary["matched"] == 3 and summary["notCaptured"] == 1
          and summary["adminSet"] == 1 and summary["ignoredRows"] == 1, f"summary counts {summary}")
    check(db.query(GenerationRecord).count() == 3, "no generation created for an uncaptured task")
    audit = db.query(ITPortalToolAudit).filter(ITPortalToolAudit.action == "kling_credits_from_ledger").all()
    check(len(audit) == 1 and audit[0].details_json["from"] == 1.0 and audit[0].details_json["to"] == 25.0, "correction audited")
    again = apply_kling_trade_rows(db, [{"taskId": "325852130530118", "amount": -2500}], actor_id=user.id)
    check(again["corrected"] == 0 and again["unchanged"] == 1, "re-sending the same page changes nothing")

# ── merging usage events: Kling-billed beats a click-time estimate ──
choose = R._choose_usage_credits_burned
check(choose(1.0, 25.0, "dom_balance_fallback", "trade_history_reconciled", 0.95, 0.5) == 25.0,
      "ledger 25 replaces a balance-drop 1 even at lower confidence")
check(choose(3.0, 32.0, "wallet_reconciled", "asset_show_price_reconciled", 0.9, 0.6) == 32.0,
      "Kling's listed price replaces a higher-ranked wallet reading")
check(choose(25.0, 2.0, "trade_history_reconciled", "wallet_reconciled", 0.6, 0.99) == 25.0,
      "a later estimate cannot replace a Kling-billed value")
check(choose(10.0, 12.0, "dom_balance_fallback", "fetch_response", 0.5, 0.5) == 12.0,
      "between two estimates the old ranking still decides")
class _Event:
    metadata_json = {LEDGER_METADATA_KEY: {"credits": 25}}


check(R.is_ledger_confirmed(_Event()) and not R.is_ledger_confirmed(None), "is_ledger_confirmed reads the marker")

# ── the endpoint ──
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from database_config import get_operational_db  # noqa: E402

def override_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

main.app.dependency_overrides[get_operational_db] = override_db
R._find_extension_tool = lambda db, payload: db.query(ITPortalTool).filter(ITPortalTool.slug == "kling").one()
R._resolve_usage_event_actor = lambda **kw: kw["db"].query(User).first()
R.enforce_workplace_tools_access = lambda user, db: None
with SessionLocal() as db:
    rec = db.query(GenerationRecord).filter(GenerationRecord.provider_task_id == "325852533301013").one()
    rec.credits_burned = 2.0
    db.commit()
client = TestClient(main.app)
r = client.post("/api/it-tools/extension/kling/trade-credits", json={
    "tool_slug": "kling", "hostname": "kling.ai", "usage_ticket": "t",
    "rows": [{"taskId": "325852533301013", "amount": -2500, "type": "consume", "createTime": 1793881051818}],
})
check(r.status_code == 200 and r.json()["corrected"] == 1, f"endpoint corrects 2 -> 25 ({r.status_code} {r.text[:120]})")
with SessionLocal() as db:
    check(db.query(GenerationRecord).filter(GenerationRecord.provider_task_id == "325852533301013").one().credits_burned == 25.0,
          "endpoint change is committed")


# Kling's billed price (a history row) stays once set, however the event's
# source label reads: a later click-time update must not put 3 back.
def usage(source, credits, confidence):
    return client.post("/api/it-tools/extension/usage-event", json={
        "tool_slug": "kling", "hostname": "kling.ai", "usage_ticket": "t", "event_type": "generate_click",
        "status": "settled", "generation_id": "325852999900001", "source": source, "credits_burned": credits,
        "confidence": confidence, "metadata": {"klingTaskId": "325852999900001", "generationMode": "video"},
    })


# Warm-up on another job: the endpoint's first call inspects tables on a
# connection that, in this single-connection SQLite setup, is the request's own
# - its rollback would discard that first request's writes (not so on Postgres).
client.post("/api/it-tools/extension/usage-event", json={
    "tool_slug": "kling", "hostname": "kling.ai", "usage_ticket": "t", "event_type": "generate_click",
    "status": "settled", "generation_id": "325852999900999", "source": "fetch_response", "credits_burned": 1,
})
steps = [usage("fetch_response", 3, 0.6), usage("trade_history_reconciled", 25, 0.5), usage("wallet_reconciled", 3, 0.99)]
check(all(r.status_code == 200 for r in steps), f"usage events accepted ({[r.status_code for r in steps]} {[r.text[:300] for r in steps if r.status_code != 200]})")
with SessionLocal() as db:
    events = db.query(ITPortalToolUsageEvent).filter(ITPortalToolUsageEvent.generation_id == "325852999900001").all()
    check(len(events) == 1 and events[0].credits_burned == 25.0,
          f"billed 25 survives a later wallet reading of 3 ({[(e.source, e.credits_burned) for e in events]})")
main.app.dependency_overrides.clear()
print("\nAll Kling ledger credit checks passed.")
