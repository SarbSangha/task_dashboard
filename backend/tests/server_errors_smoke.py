"""Server error log (Admin Queue -> Server Errors): utils/server_errors.py,
routers/server_errors_router.py and main.py's crash handling.

Run from backend/:  python tests/server_errors_smoke.py

Sends real requests through the whole app (its middleware and routers) to
test-only endpoints - a crash whose message carries an email, a password, a
token and SQL values; a 502; a slow request - against an in-memory database,
then reads them back through the admin API: the browser gets a reference code
and nothing of the exception, the log groups repeats, cleans messages, knows
the endpoint (not the real id), the user and the code line, can be searched by
reference, resolved, and reopens when it happens again.
"""

import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
os.environ["SERVER_ERROR_LOG"] = "on"          # this test checks the log itself, on its own database
os.environ["SERVER_ERROR_FLUSH_SECONDS"] = "60"
os.environ["SLOW_REQUEST_LOG_MS"] = "1000"
os.environ["STATE_MACHINE_PERSIST"] = "off"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
sys.stdout.reconfigure(encoding="utf-8")

import main  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import database_config  # noqa: E402
from auth import _get_session_serializer  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from models_new import User  # noqa: E402
from utils import server_errors as se  # noqa: E402
from utils.permissions import require_admin  # noqa: E402

failures = 0


def check(condition, message):
    global failures
    print(("ok   - " if condition else "FAIL - ") + message)
    if not condition:
        failures += 1


# ── an in-memory database for the log and the admin API ──
engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
User.__table__.create(bind=engine)
se.ServerErrorLog.__table__.create(bind=engine)
with SessionLocal() as db:
    db.add_all([User(id=1, email="admin@x.test", name="Asha Admin", hashed_password="x", is_active=True),
                User(id=7, email="w@x.test", name="Ravi Worker", hashed_password="x", is_active=True)])
    db.commit()
database_config.OperationalSessionLocal = SessionLocal


def _db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


admin = SessionLocal().get(User, 1)
main.app.dependency_overrides[get_operational_db] = _db
main.app.dependency_overrides[require_admin] = lambda: admin


# ── test-only endpoints ──
def crash(item_id: int):
    raise ValueError(
        f"insert failed for item {item_id}: duplicate key DETAIL:  Key (email)=(ravi@company.test) already exists "
        "password=hunter2 Bearer abc.def.ghi token=sk_live_FAKE123abc "
        "postgresql://dbuser:s3cret@db.host:5432/app [SQL: INSERT INTO users (email) VALUES (%(email)s)] "
        "[parameters: {'email': 'ravi@company.test'}]")


def bad_gateway():
    return JSONResponse(status_code=502, content={"detail": "Tool did not answer"})


def slow():
    time.sleep(1.1)
    return {"ok": True}


main.app.add_api_route("/zz-test/crash/{item_id}", crash, methods=["POST"])
main.app.add_api_route("/zz-test/bad-gateway", bad_gateway, methods=["GET"])
main.app.add_api_route("/zz-test/slow", slow, methods=["GET"])

client = TestClient(main.app, raise_server_exceptions=False)
token = _get_session_serializer().dumps({"user_id": 7})

# ── 1. a crash: the browser sees a reference, never the exception ──
res = client.post("/zz-test/crash/4821", headers={"X-Session-Id": token})
body = res.json()
ref = body.get("reference") or ""
check(res.status_code == 500 and ref.startswith("ERR-") and len(ref) == 10, f"crash -> 500 with a reference ({ref})")
check(ref in body.get("detail", "") and not any(s in res.text for s in ("ravi@", "hunter2", "s3cret", "INSERT", "ValueError")),
      "the response carries no exception text, SQL, email or password")
client.post("/zz-test/crash/99", headers={"X-Session-Id": token})

# ── 2. a 502 answer and a slow request ──
client.get("/zz-test/bad-gateway")
client.get("/zz-test/slow")

# ── 3. read back through the admin API (it flushes first) ──
listing = client.get("/api/admin/server-errors", params={"state": "all"}).json()
rows = {row["kind"]: row for row in listing["errors"]}
crash_row = rows.get("error") or {}
check(crash_row.get("count") == 2 and crash_row.get("route") == "/zz-test/crash/{item_id}",
      "two crashes on different ids -> one entry, by endpoint template (no real ids)")
check(crash_row.get("errorType") == "ValueError" and "tests/server_errors_smoke.py" in crash_row.get("codeLocation", ""),
      f"error type and our code line ({crash_row.get('codeLocation')})")
msg = crash_row.get("message", "")
check(not any(s in msg for s in ("ravi@company", "hunter2", "s3cret", "sk_live", "abc.def.ghi", "VALUES (%(email)s)", "'email': 'ravi")),
      f"message cleaned of email, password, token, connection password and SQL values: {msg[:160]}…")
check("insert failed for item" in msg and "Key (email)=(…) already exists" in msg and "[SQL: …]" in msg,
      "…while keeping what went wrong")
check(se.clean_message("could not reach ravi@company.test") == "could not reach <email>"
      and se.clean_message("password reset failed") == "password reset failed",
      "a loose email is masked; ordinary words like 'password reset' are left alone")
check(crash_row.get("users") == [{"id": 7, "name": "Ravi Worker"}], "the user who hit it (from the signed session)")
check(ref in crash_row.get("sampleRefs", []), "the reference is on the entry")
status_row = rows.get("status") or {}
check(status_row.get("errorType") == "HTTP 502" and status_row.get("lastStatus") == 502, "a 502 answer is logged")
slow_row = rows.get("slow") or {}
check(slow_row.get("route") == "/zz-test/slow" and (slow_row.get("maxElapsedMs") or 0) >= 1000, "a slow request is logged with its time")
check(listing["counts"]["open"] == 3 and listing["counts"]["error"] == 1, "counts by state and kind")

# ── 4. search by reference, filter by kind ──
found = client.get("/api/admin/server-errors", params={"state": "all", "q": ref}).json()["errors"]
check(len(found) == 1 and found[0]["id"] == crash_row["id"], "search by the reference a user reports")
only_slow = client.get("/api/admin/server-errors", params={"kind": "slow"}).json()["errors"]
check([r["kind"] for r in only_slow] == ["slow"], "filter by kind")

# ── 5. resolve, then it happens again -> reopens ──
client.post(f"/api/admin/server-errors/{crash_row['id']}/resolve", json={"note": "fixed the insert"})
check(client.get("/api/admin/server-errors").json()["counts"]["open"] == 2, "resolved leaves the open list")
client.post("/zz-test/crash/5", headers={"X-Session-Id": token})
again = next(r for r in client.get("/api/admin/server-errors").json()["errors"] if r["kind"] == "error")
check(again["status"] == "open" and again["reopenedCount"] == 1 and again["count"] == 3, "happened again -> reopened by itself")

# ── 5b. every pooled connection busy -> 503 "retry", not a crash ──
from sqlalchemy.exc import TimeoutError as PoolTimeout  # noqa: E402


def pool_exhausted():
    raise PoolTimeout("QueuePool limit of size 15 overflow 10 reached, connection timed out, timeout 5.00")


main.app.add_api_route("/zz-test/pool-exhausted", pool_exhausted, methods=["GET"])
busy = client.get("/zz-test/pool-exhausted")
check(busy.status_code == 503 and busy.headers.get("retry-after") == "2" and "QueuePool" not in busy.text,
      "connection pool exhausted -> 503 with Retry-After (no internals in the answer)")
busy_rows = [r for r in client.get("/api/admin/server-errors", params={"kind": "status"}).json()["errors"]
             if r["route"] == "/zz-test/pool-exhausted"]
check(busy_rows and busy_rows[0]["errorType"] == "HTTP 503", "…and it shows under Server Errors as an HTTP 503")
check("database" in client.get("/api/admin/server-errors").json(), "the list carries the database connection status")

# ── 6. admin only ──
main.app.dependency_overrides.pop(require_admin)
check(client.get("/api/admin/server-errors").status_code in (401, 403), "not signed in as admin -> refused")

# ── 7. off for test scripts unless turned on ──
os.environ.pop("SERVER_ERROR_LOG")
check(not se.enabled(), "off by default inside test scripts")

print("\nall server error checks passed" if not failures else f"\n{failures} check(s) failed")
sys.exit(1 if failures else 0)
