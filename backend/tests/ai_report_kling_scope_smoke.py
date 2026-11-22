"""AI workbook report: Kling counting + the credit_report import cycle.

Run from backend/:  python tests/ai_report_kling_scope_smoke.py

1. `import utils.credit_report` works on its own, before utils.ai_report
   (it used to crash: facts -> usage_intelligence -> ai_report -> dataset ->
   facts, "cannot import name 'CHARGED' from partially initialized module").
2. build_dataset() still applies the Credit Consumption Report's rules to
   Kling - only CHARGED events with a client count - via _load_kling_scope()
   and _KlingScope.where(), whose facts import now happens at call time.
3. The workbook still renders.
Optional: pass a path to also dump the dataset as JSON (old-vs-new compare).
In-memory SQLite; nothing real is touched.
"""

import json
import os
import sys
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


# ── 1. the cycle: credit_report FIRST, nothing imported before it ──
import utils.credit_report  # noqa: E402
from utils.credit_report import CHARGED  # noqa: E402

check(CHARGED == "Charged", "import utils.credit_report works on its own (import cycle fixed)")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from models_new import Base, ITPortalTool, ITPortalToolUsageEvent, User  # noqa: E402
from utils.ai_report import render_ai_workbook  # noqa: E402
from utils.ai_report.dataset import build_dataset  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
for table in Base.metadata.sorted_tables:
    table.create(bind=engine, checkfirst=True)
SessionLocal = sessionmaker(bind=engine)

db = SessionLocal()
alice = User(email="alice@example.test", name="Alice", employee_id="E001", department="Video",
             hashed_password="x", is_active=True, is_deleted=False)
bob = User(email="bob@example.test", name="Bob", employee_id="E002", department="Video",
           hashed_password="x", is_active=True, is_deleted=False)
db.add_all([alice, bob])
db.flush()
kling = ITPortalTool(name="Kling AI", slug="kling", website_url="https://klingai.com",
                     launch_mode="extension_autofill", is_active=True)
db.add(kling)
db.flush()

DAY = date(2026, 11, 10)
n = 0


def event(user, status, credits, client):
    global n
    n += 1
    db.add(ITPortalToolUsageEvent(
        tool_id=kling.id, user_id=user.id, event_type="generation", event_date=DAY, status=status,
        credits_burned=credits, linked_client_name=client, external_event_id=f"job-{n}",
        generation_id=f"gen-{n}", created_at=datetime(2026, 11, 10, 6, n),
    ))


event(alice, "completed", 10, "Acme")    # counts
event(alice, "settled", 20, "Acme")      # counts (settled = charged)
event(alice, "failed", 99, "Acme")       # NOT charged -> excluded
event(alice, "completed", 50, None)      # no client -> excluded
event(bob, "success", 5, "Globex")       # counts
event(bob, "refunded", 70, "Globex")     # NOT charged -> excluded
db.commit()

# ── 2. build the dataset (runs _load_kling_scope + _KlingScope.where) ──
ds = build_dataset(db, start=date(2026, 11, 1), end=date(2026, 11, 30))
emp = {e.name: e for e in ds.employees}
check(emp["Alice"].kling_videos == 2 and emp["Alice"].kling_credits == 30.0,
      "Alice: only her 2 charged, client-linked Kling jobs count (30 credits) - failed + no-client excluded")
check(emp["Bob"].kling_videos == 1 and emp["Bob"].kling_credits == 5.0,
      "Bob: refunded job excluded, 1 charged job counts (5 credits)")
check(emp["Alice"].kling_last == DAY, "last Kling use date correct")

# ── 3. the workbook still renders ──
data, mimetype, filename = render_ai_workbook(ds)
check(len(data) > 1000 and mimetype.endswith("sheet") and filename.endswith(".xlsx"), "AI workbook renders (.xlsx)")
db.close()

if len(sys.argv) > 1:
    def plain(value):
        if is_dataclass(value):
            return plain(asdict(value))
        if isinstance(value, dict):
            return {str(k): plain(v) for k, v in value.items() if k != "generated_at"}
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        return value
    with open(sys.argv[1], "w") as fh:
        json.dump(plain(ds), fh, sort_keys=True, default=str)

print("\nall AI report Kling scope checks passed")
