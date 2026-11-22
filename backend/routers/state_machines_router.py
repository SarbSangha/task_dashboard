"""/api/state-machines: every declared lifecycle (states, labels, allowed next
states, the columns that carry it), what the observer has seen break them,
and the saved issue log admins review (Admin Queue -> Lifecycle Issues).
Admin-only: it describes internal workflows. See backend/state_machines/."""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database_config import get_operational_db
from models_new import User
from state_machines import all_machines, get, violations
from state_machines import persist
from state_machines.observe import status
from utils.permissions import require_admin

router = APIRouter(prefix="/api/state-machines", tags=["State machines"])

PROBLEM_LABELS = {
    "unknown_state": "Unknown status value",
    "illegal_transition": "Status change not allowed",
    "leaves_terminal": "Changed after it was final",
}


@router.get("")
def list_state_machines(_: User = Depends(require_admin)):
    return {"success": True, **status(), "machines": [m.to_dict() for m in all_machines()],
            "violations": violations()}


# ── saved issue log (declared before /{name}, which would swallow "issues") ──
class ResolvePayload(BaseModel):
    note: Optional[str] = Field(None, max_length=2000)


def _machine_info() -> dict:
    return {m.name: {"description": m.description, "labels": m.labels} for m in all_machines()}


@router.get("/issues")
def list_issues(
    state: str = Query("open", pattern="^(open|resolved|all)$"),
    machine: Optional[str] = Query(None, max_length=80),
    _: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    persist.flush_now()                       # include what this worker saw in the last seconds
    persist.ensure_table(db.get_bind())
    query = db.query(persist.StateMachineIssue)
    if state != "all":
        query = query.filter(persist.StateMachineIssue.status == state)
    if machine:
        query = query.filter(persist.StateMachineIssue.machine == machine)
    rows = query.order_by(persist.StateMachineIssue.last_seen_at.desc()).limit(500).all()
    every = db.query(persist.StateMachineIssue.status).all()
    info = _machine_info()
    items = []
    for row in rows:
        item = row.to_dict()
        item["problemLabel"] = PROBLEM_LABELS.get(row.problem, row.problem)
        item["machineDescription"] = (info.get(row.machine) or {}).get("description", "")
        items.append(item)
    return {
        "success": True,
        "issues": items,
        "counts": {"open": sum(1 for (s,) in every if s == "open"),
                   "resolved": sum(1 for (s,) in every if s == "resolved"),
                   "all": len(every)},
        "machines": sorted({row.machine for row in rows} | ({machine} if machine else set())),
        "logger": persist.stats(),
    }


def _issue_or_404(db: Session, issue_id: int):
    persist.ensure_table(db.get_bind())
    row = db.query(persist.StateMachineIssue).filter(persist.StateMachineIssue.id == issue_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Issue not found")
    return row


@router.post("/issues/{issue_id}/resolve")
def resolve_issue(
    issue_id: int,
    payload: ResolvePayload,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    row = _issue_or_404(db, issue_id)
    row.status, row.resolved_at, row.resolved_by = "resolved", datetime.utcnow(), current_user.id
    row.resolution_note = (payload.note or "").strip() or None
    db.commit()
    return {"success": True, "issue": row.to_dict()}


@router.post("/issues/{issue_id}/reopen")
def reopen_issue(
    issue_id: int,
    _: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    row = _issue_or_404(db, issue_id)
    row.status, row.resolved_at, row.resolved_by = "open", None, None
    db.commit()
    return {"success": True, "issue": row.to_dict()}


@router.get("/{name}")
def get_state_machine(name: str, _: User = Depends(require_admin)):
    try:
        machine = get(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown state machine")
    return {"success": True, "machine": machine.to_dict(),
            "violations": [v for v in violations() if v["machine"] == name]}
