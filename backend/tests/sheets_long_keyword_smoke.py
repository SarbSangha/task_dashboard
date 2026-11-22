"""Keyword-ranking sheet poll: an over-long keyword cell, and poll error handling.

Run from backend/:  python tests/sheets_long_keyword_smoke.py

Live failure this guards (2026-11-18, sheet 2, tab RitzMediaWorld, row 68):
a ~600-character cell (a comma-separated list of keywords) overflowed
keywords.row_key VARCHAR(600) / keyword_norm VARCHAR(500), failing the WHOLE
sheet's sync on every poll; poll_sheet's `finally: db.commit()` then raised
PendingRollbackError, hiding the real error and keeping the poll lease.

SQLite does not enforce VARCHAR lengths, so this test installs a hook that
rejects over-long values exactly like Postgres does (DataError /
StringDataRightTruncation) - otherwise it would pass against the bug.
"""

import io
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from openpyxl import Workbook  # noqa: E402
from sqlalchemy import create_engine, event, exc as sa_exc  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import database_config  # noqa: E402
from models_new import (  # noqa: E402
    Base, ContentRequest, Keyword, RankingCheck, RankingRun, RequestEvent, SheetActivity, TrackedSheet, User,
)
import services.sheets as S  # noqa: E402
from services.sheets.ranking import normalize_keyword  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine, tables=[m.__table__ for m in (
    User, TrackedSheet, ContentRequest, Keyword, RankingRun, RankingCheck, RequestEvent, SheetActivity)])
database_config.OperationalSessionLocal = SessionLocal

# ── enforce VARCHAR(n) like Postgres ──
LIMITS = {}
for table in (Keyword.__table__, RankingRun.__table__, RankingCheck.__table__, TrackedSheet.__table__):
    for column in table.columns:
        length = getattr(column.type, "length", None)
        if length:
            LIMITS[(table.name, column.name)] = length


class StringDataRightTruncation(Exception):
    pass


@event.listens_for(engine, "before_cursor_execute")
def _enforce_varchar(conn, cursor, statement, parameters, context, executemany):
    words = statement.split()
    if len(words) < 3 or words[0] not in ("INSERT", "UPDATE"):
        return
    table = words[2] if words[0] == "INSERT" else words[1]
    compiled = getattr(context, "compiled", None)
    names = list(getattr(compiled, "positiontup", None) or [])
    is_batch = executemany and parameters and isinstance(parameters[0], (tuple, list, dict))
    rows = parameters if is_batch else [parameters]
    for row in rows:
        pairs = row.items() if isinstance(row, dict) else zip(names, row)
        for name, value in pairs:
            limit = LIMITS.get((table, name))
            if limit and isinstance(value, str) and len(value) > limit:
                raise sa_exc.DataError(statement, parameters, StringDataRightTruncation(
                    f"value too long for type character varying({limit})"))


TAB = "RitzMediaWorld"
# The exact kind of cell from the live log (~600 chars).
LONG_CELL = (
    "best real estate creative agency, top 5 creative agency in India, top 10 creative agency in India, "
    "top real estate creative agency, top 10 creative agency for real estate, best creative agency in Delhi, "
    "creative agency in Noida for real estate, real estate branding agency in India, best real estate ad agency, "
    "top creative advertising agency for builders, creative agency for property developers in India, "
    "best creative agency in Gurgaon for real estate, creative digital marketing agency for real estate, "
    "creative marketing agency for real estate in noida, top creative agency in india for real estate brands"
)
assert len(LONG_CELL) > 600, len(LONG_CELL)
SHORT = [(1, "best creative agency", "https://ritzmediaworld.com/a"),
         (2, "seo company noida", "https://ritzmediaworld.com/b")]


def workbook(rows, run_values=None):
    wb = Workbook()
    ws = wb.active
    ws.title = TAB
    ws["A1"] = "RitzMediaWorld - Keyword Ranking Tracker"
    ws.cell(5, 1, "S.No"); ws.cell(5, 2, "Keyword"); ws.cell(5, 3, "Live URL")
    ws.cell(5, 4, datetime(2026, 11, 17)); ws.cell(6, 4, "Position"); ws.cell(6, 5, "AI Overview")
    ws.merge_cells(start_row=5, start_column=4, end_row=5, end_column=5)
    for i, (sno, kw, url) in enumerate(rows):
        ws.cell(7 + i, 1, sno); ws.cell(7 + i, 2, kw); ws.cell(7 + i, 3, url)
        ws.cell(7 + i, 4, (run_values or {}).get(i, 5)); ws.cell(7 + i, 5, "Yes")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


sheet_bytes = {}
S.fetch_workbook_bytes = lambda sid: sheet_bytes[sid]
_n = {"i": 0}


def new_sheet(db, data):
    _n["i"] += 1
    sid = f"sheet-{_n['i']}"
    sheet_bytes[sid] = data
    s = TrackedSheet(name=f"ranking {sid}", sheet_type="keyword_ranking", spreadsheet_id=sid, url="u",
                     tabs_json=[{"name": TAB, "tracked": True}], mapping_json={}, statuses_json={}, config_json={})
    db.add(s)
    db.commit()
    return s


# ── 1. the live failure: long cell among normal rows ──
rows = SHORT + [("Cited keywords", LONG_CELL, None)]
with SessionLocal() as db:
    sheet = new_sheet(db, workbook(rows))
    sheet_id = sheet.id
    first_sid = sheet.spreadsheet_id
    result = S.poll_sheet(db, sheet, datetime(2026, 11, 18, 6), force=True)
    kws = db.query(Keyword).filter_by(sheet_id=sheet_id).order_by(Keyword.row_number).all()
    check("error" not in result and len(kws) == 3, f"sheet with a ~{len(LONG_CELL)}-char keyword cell syncs (was: whole sheet failed)")
    long_kw = kws[2]
    check(long_kw.keyword == LONG_CELL, "full original keyword text is kept")
    check(len(long_kw.keyword_norm) <= 500 and len(long_kw.row_key) <= 600, f"stored key fits the columns ({len(long_kw.keyword_norm)} / {len(long_kw.row_key)} chars)")
    check(all(k.keyword_norm == normalize_keyword(k.keyword) for k in kws[:2]),
          "normal keywords stored exactly as before (no change for anything that fits)")
    check(db.get(TrackedSheet, sheet_id).last_poll_status in ("ok", "warning"), "sheet marked healthy after the poll")
    checks = db.query(RankingCheck).count()
    check(checks == 3, f"ranking results recorded for all 3 rows ({checks})")

# ── 2. next poll: stable, no duplicates ──
with SessionLocal() as db:
    sheet = db.get(TrackedSheet, sheet_id)
    before_key = db.query(Keyword).filter_by(sheet_id=sheet_id, row_number=9).one().row_key
    S.poll_sheet(db, sheet, datetime(2026, 11, 18, 7), force=True)
    kws = db.query(Keyword).filter_by(sheet_id=sheet_id).all()
    after_key = db.query(Keyword).filter_by(sheet_id=sheet_id, row_number=9).one().row_key
    check(len(kws) == 3 and before_key == after_key, "second poll: same 3 keywords, long key identical (stable)")
    check(db.query(RequestEvent).filter(RequestEvent.event_type.in_(("KEYWORD_EDITED", "KEYWORD_REMOVED"))).count() == 0,
          "second poll: no false 'edited'/'removed' events")

# ── 3. two long cells that start the same stay distinct ──
other = LONG_CELL + ", and one more extra keyword at the very end"
sheet_bytes[first_sid] = workbook(rows + [("Cited 2", other, None)])
with SessionLocal() as db:
    sheet = db.get(TrackedSheet, sheet_id)
    S.poll_sheet(db, sheet, datetime(2026, 11, 18, 8), force=True)
    longs = db.query(Keyword).filter(Keyword.sheet_id == sheet_id, Keyword.row_number >= 9).order_by(Keyword.row_number).all()
    check(len(longs) == 2 and longs[0].keyword_norm != longs[1].keyword_norm,
          "two long cells with the same first 480 chars get different keys")

# ── 4a. long S.No cell (s_no is VARCHAR(40)) no longer fails the sheet ──
long_sno = "Cited keywords - added by the SEO team for the November review"
with SessionLocal() as db:
    sheet = new_sheet(db, workbook([(long_sno, "keyword with a long s no", "https://x.test")]))
    sno_sheet_id, sno_sid = sheet.id, sheet.spreadsheet_id
    result = S.poll_sheet(db, sheet, datetime(2026, 11, 18, 9), force=True)
    kw = db.query(Keyword).filter_by(sheet_id=sno_sheet_id).one()
    check("error" not in result and kw.s_no == long_sno[:40],
          f"new row with a {len(long_sno)}-char S.No syncs; S.No saved cut to 40 chars")
sheet_bytes[sno_sid] = workbook([("Edited S.No that is also far longer than forty characters", "keyword with a long s no", "https://x.test")])
with SessionLocal() as db:
    sheet = db.get(TrackedSheet, sno_sheet_id)
    result = S.poll_sheet(db, sheet, datetime(2026, 11, 18, 10), force=True)
    kw = db.query(Keyword).filter_by(sheet_id=sno_sheet_id).one()
    events = db.query(RequestEvent).filter(RequestEvent.sheet_id == sno_sheet_id,
                                           RequestEvent.event_type.in_(("KEYWORD_EDITED", "KEYWORD_REMOVED", "KEYWORD_ADDED"))).count()
    check("error" not in result and kw.s_no == "Edited S.No that is also far longer than"[:40] and events == 0,
          "existing row's S.No edited to a long value: syncs, updated, no false keyword events")
    check(db.get(TrackedSheet, sno_sheet_id).last_poll_status in ("ok", "warning"), "S.No sheet stays healthy")

# ── 4b. any OTHER database error: real error recorded, lease freed, session usable ──
# The DB hook rejects this keyword text, the same way Postgres rejects a bad value.
REJECT = "keyword the database rejects"
_enforce_reject = {"text": REJECT}


@event.listens_for(engine, "before_cursor_execute")
def _reject_marker(conn, cursor, statement, parameters, context, executemany):
    if statement.startswith("INSERT INTO keywords") and _enforce_reject["text"] in repr(parameters):
        raise sa_exc.DataError(statement, parameters, StringDataRightTruncation(
            "value too long for type character varying(255)"))


with SessionLocal() as db:
    sheet = new_sheet(db, workbook([("1", REJECT, "https://x.test")]))
    sid2 = sheet.id
    sheet.poll_lease_until = datetime(2026, 11, 18, 9) + timedelta(minutes=10)
    db.commit()
    raised = None
    try:
        S.poll_sheet(db, sheet, datetime(2026, 11, 18, 9), force=True)
    except Exception as error:  # noqa: BLE001
        raised = error
    check(isinstance(raised, sa_exc.DataError),
          f"the REAL error surfaces (got {type(raised).__name__}, was PendingRollbackError)")
with SessionLocal() as db:
    s2 = db.get(TrackedSheet, sid2)
    check(s2.last_poll_status == "error", "sheet marked 'error' so the dashboard shows it")
    check("value too long" in (s2.last_poll_error or ""), f"dashboard shows the real reason: {s2.last_poll_error!r}")
    check(s2.poll_lease_until is None, "poll lease released (next poll can run)")
    check(db.query(Keyword).filter_by(sheet_id=sid2).count() == 0, "nothing half-written from the failed poll")

# ── 5. poll_due_sheets (the background job) keeps going past a broken sheet ──
import services.sheets.tracker as T  # noqa: E402
T.claim_poll = lambda *_a, **_k: True   # the background job only polls "due" sheets; make both due
S.claim_poll = T.claim_poll
results = S.poll_due_sheets(SessionLocal)
by_id = {r["sheetId"]: r for r in results}
check(sheet_id in by_id and "error" not in by_id[sheet_id], "background job: healthy sheet still polls fine")
check("value too long" in by_id.get(sid2, {}).get("error", ""), "background job: broken sheet reported with its real error, others unaffected")

print("\nall long-keyword / poll error checks passed")
