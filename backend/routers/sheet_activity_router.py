"""
Google Sheet edit history (Sheets -> Sheet Activity in the sidebar).

* POST /api/sheet-activity is called by apps-script/Code.gs, not by a
  browser. It is authenticated by the shared secret in the
  X-Sheet-Activity-Secret header (env SHEET_ACTIVITY_WEBHOOK_SECRET), and
  optionally limited to the spreadsheets in SHEET_ACTIVITY_SPREADSHEET_IDS.
* Every GET is gated by the "sheet_activity" Section Access grant (Admin
  Queue -> Section Access); admins always have it.
"""

import hmac
import json
import logging
import os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

import database_config
from utils.http_headers import content_disposition  # round 11 (SEC-R11-B1-01 / BUG-R11-B6-09)
from database_config import get_operational_db
from models_new import User
from services import sheet_activity_service as svc
from utils.permissions import require_sheet_activity_access

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/sheet-activity", tags=["Sheet Activity"])

SECRET_ENV = "SHEET_ACTIVITY_WEBHOOK_SECRET"
SPREADSHEETS_ENV = "SHEET_ACTIVITY_SPREADSHEET_IDS"
MIN_SECRET_LENGTH = 24
MAX_BODY_BYTES = 2_000_000


def _allowed_spreadsheets() -> set:
    return {s.strip() for s in (os.getenv(SPREADSHEETS_ENV) or "").split(",") if s.strip()}


ACCEPT_SHARED_ENV = "SHEET_ACTIVITY_ACCEPT_SHARED_SECRET"


def _master_secret() -> str:
    expected = (os.getenv(SECRET_ENV) or "").strip()
    if len(expected) < MIN_SECRET_LENGTH:
        # Fail closed: an unset or weak secret must never mean "accept anything".
        logger.error("sheet activity webhook called but %s is unset or shorter than %s chars", SECRET_ENV, MIN_SECRET_LENGTH)
        raise HTTPException(status_code=503, detail="Sheet activity webhook is not configured")
    return expected


def spreadsheet_key(spreadsheet_id: str) -> str:
    """SEC-059 (round 10): the key ONE spreadsheet's Apps Script holds (its WEBHOOK_SECRET
    script property): HMAC(master secret, spreadsheet id). The master secret used to sit in
    every sheet's script, readable by every editor of any of those sheets, and posted for
    every spreadsheet. A per-sheet key only works for its own spreadsheet. Print one with
    backend/scripts/sheet_activity_key.py."""
    master = _master_secret()
    return hmac.new(master.encode(), f"sheet-activity:{spreadsheet_id}".encode(), "sha256").hexdigest()


def _shared_secret_accepted() -> bool:
    # On by default so scripts still holding the shared secret keep working until each sheet
    # gets its own key; set SHEET_ACTIVITY_ACCEPT_SHARED_SECRET=0 once all are switched.
    return (os.getenv(ACCEPT_SHARED_ENV) or "1").strip() != "0"


def _check_secret(provided: Optional[str], spreadsheet_ids=None) -> None:
    """The shared secret (while still accepted), or the per-spreadsheet key of EVERY
    spreadsheet in the request (spreadsheet_ids). With spreadsheet_ids=None only the
    header's presence / the shared secret can be checked (early refusal)."""
    master = _master_secret()
    given = (provided or "").strip()
    if not given:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    if hmac.compare_digest(given.encode(), master.encode()):
        if not _shared_secret_accepted():
            raise HTTPException(status_code=401, detail="The shared secret is no longer accepted - use this spreadsheet's own key")
        logger.warning("sheet activity: a script still sends the SHARED secret - give it its own key (SEC-059)")
        return
    if spreadsheet_ids is None:
        return  # a per-sheet key: checked once the spreadsheet ids are known
    ids = {f"{sid}" for sid in spreadsheet_ids}
    if not ids or not all(hmac.compare_digest(given.encode(), spreadsheet_key(sid).encode()) for sid in ids):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")


def require_webhook_secret(x_sheet_activity_secret: Optional[str] = Header(None, alias="X-Sheet-Activity-Secret")) -> None:
    """Dependency form of the early check, so a missing secret (or a shared one no longer
    accepted) is refused before the request body is even validated. Handlers that know the
    spreadsheet id finish the check with _check_secret(..., {spreadsheet_id})."""
    _check_secret(x_sheet_activity_secret)


def _validation_detail(exc: ValidationError) -> list:
    # Field locations and messages only - never echo the submitted values.
    return [{"loc": ".".join(str(p) for p in err.get("loc", ())), "msg": err.get("msg")} for err in exc.errors()][:20]


@router.post("")
async def receive_sheet_activity(
    request: Request,
    source: str = Query("webhook", description="webhook | resend | backfill"),
    x_sheet_activity_secret: Optional[str] = Header(None, alias="X-Sheet-Activity-Secret"),
    db: Session = Depends(get_operational_db),
):
    _check_secret(x_sheet_activity_secret)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        payload = json.loads(body or b"null")
        events = svc.parse_events(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_detail(exc))
    except ValueError as exc:  # bad JSON or wrong shape
        raise HTTPException(status_code=422, detail=f"Malformed payload: {exc}")

    # SEC-059 (round 10): a per-sheet key must belong to every spreadsheet in the batch.
    _check_secret(x_sheet_activity_secret, {ev.spreadsheetId for ev in events})
    allowed = _allowed_spreadsheets()
    if allowed:
        foreign = {ev.spreadsheetId for ev in events} - allowed
        if foreign:
            raise HTTPException(status_code=403, detail="Spreadsheet is not allowed")
    # In the threadpool so the DB work never blocks the event loop.
    result = await run_in_threadpool(svc.ingest, db, events, source=source if source in svc.SOURCES else "webhook")
    return {"success": True, **result}


def _parse_day(value: Optional[str], name: str):
    if not value:
        return None
    try:
        day = datetime.strptime(value.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a date in YYYY-MM-DD format")
    # Round 11 (BUG-R11-B6-11): 0001-01-01 / 9999-12-31 overflowed the IST shift / "+1 day" -> 500.
    if not 2000 <= day.year <= 2100:
        raise HTTPException(status_code=400, detail=f"{name} is out of range (years 2000-2100)")
    return day


def _scope(db: Session, viewer: User) -> Optional[frozenset]:
    """Admins see every spreadsheet; others only the ones assigned to them
    in the Sheets section with the "open" permission (SEC-060, round 10: a member
    whose "open" was switched off still read the sheet's whole edit history here)."""
    from models_new import TrackedSheet
    from services.sheets.queries import sheet_permissions_for

    perms = sheet_permissions_for(db, viewer)
    if perms is None:
        return None
    ids = [sheet_id for sheet_id, p in perms.items() if p.get("open")]
    # Round 11 (SEC-R11-B6-04): a sheet the viewer registered themselves (membership they granted
    # themselves) shows in the Sheets tab, but its edit history needs an admin's approval - a
    # link-shared sheet registered before its audit script started exposed every later edit.
    from models_new import TrackedSheetMember

    self_added = {sid for (sid,) in db.query(TrackedSheetMember.sheet_id).filter(
        TrackedSheetMember.user_id == viewer.id, TrackedSheetMember.added_by == viewer.id)}
    ids = [sheet_id for sheet_id in ids if sheet_id not in self_added]
    rows = db.query(TrackedSheet.spreadsheet_id).filter(TrackedSheet.id.in_(ids or [-1])).all()
    return frozenset(sid for (sid,) in rows)


def _filters(user, sheet, changeType, start, end, q, scope=None) -> svc.ActivityFilters:
    f = svc.ActivityFilters(
        spreadsheet_ids=scope,
        user=(user or "").strip() or None,
        sheet=(sheet or "").strip() or None,
        change_type=(changeType or "").strip().upper() or None,
        start=_parse_day(start, "start"),
        end=_parse_day(end, "end"),
        q=(q or "").strip() or None,
    )
    if f.change_type and f.change_type not in svc.CHANGE_TYPES:
        raise HTTPException(status_code=400, detail=f"Unknown change type: {changeType}")
    if f.start and f.end and f.start > f.end:
        raise HTTPException(status_code=400, detail="start must be on or before end")
    return f


class _KeyCheckIn(BaseModel):
    spreadsheetId: str = Field(..., min_length=1, max_length=128)


@router.post("/key-check")
def check_webhook_key(
    payload: _KeyCheckIn,
    x_sheet_activity_secret: Optional[str] = Header(None, alias="X-Sheet-Activity-Secret"),
):
    """Round 11 (SEC-R11-B6-03): what Code.gs / RankingLog.gs checkConfiguration call. Verifies
    the key against THIS spreadsheet (the old check posted {} and read the 422 as "accepted",
    so any per-sheet key - a typo, another sheet's - passed). Records nothing."""
    _check_secret(x_sheet_activity_secret, {payload.spreadsheetId})
    allowed = _allowed_spreadsheets()
    if allowed and payload.spreadsheetId not in allowed:
        raise HTTPException(status_code=403, detail="Spreadsheet is not allowed")
    shared = hmac.compare_digest((x_sheet_activity_secret or "").strip().encode(), _master_secret().encode())
    return {"success": True, "sharedSecret": shared,
            "note": "This script still holds the SHARED secret - give it its own key (scripts/sheet_activity_key.py)" if shared else None}


@router.get("")
def list_sheet_activity(
    user: Optional[str] = Query(None, description="Editor email, or 'unknown'"),
    sheet: Optional[str] = Query(None),
    changeType: Optional[str] = Query(None),
    start: Optional[str] = Query(None, description="YYYY-MM-DD (IST)"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD (IST)"),
    q: Optional[str] = Query(None, description="Search values, formulas, ranges, tabs, users"),
    page: int = Query(1, ge=1),
    pageSize: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_operational_db),
    viewer: User = Depends(require_sheet_activity_access),
):
    f = _filters(user, sheet, changeType, start, end, q, _scope(db, viewer))
    return {"success": True, **svc.list_events(db, f, page, pageSize)}


@router.get("/summary")
def sheet_activity_summary(
    user: Optional[str] = Query(None),
    sheet: Optional[str] = Query(None),
    changeType: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    viewer: User = Depends(require_sheet_activity_access),
):
    return {"success": True, **svc.summary(db, _filters(user, sheet, changeType, start, end, q, _scope(db, viewer)))}


@router.get("/options")
def sheet_activity_options(
    db: Session = Depends(get_operational_db),
    viewer: User = Depends(require_sheet_activity_access),
):
    return {"success": True, **svc.options(db, svc.ActivityFilters(spreadsheet_ids=_scope(db, viewer)))}


@router.get("/export.csv")
def export_sheet_activity(
    user: Optional[str] = Query(None),
    sheet: Optional[str] = Query(None),
    changeType: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    db: Session = Depends(get_operational_db),
    viewer: User = Depends(require_sheet_activity_access),
):
    f = _filters(user, sheet, changeType, start, end, q, _scope(db, viewer))
    name = f"sheet-activity_{f.start or 'all'}_to_{f.end or 'now'}.csv"
    # The request's session is only for the access check: release it, and
    # stream from a session the generator owns, so the download never
    # outlives the connection it reads from.
    db.close()

    def stream():
        export_db = database_config.OperationalSessionLocal()
        try:
            yield from svc.csv_rows(export_db, f)
        finally:
            export_db.close()

    return StreamingResponse(
        stream(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": content_disposition(name)},
    )
