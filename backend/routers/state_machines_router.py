"""GET /api/state-machines: every declared lifecycle (states, labels, allowed
next states, the columns that carry it) and what the observer has seen break
them since this worker started. For people, the frontend and agents alike;
see backend/state_machines/."""

from fastapi import APIRouter, Depends, HTTPException

from models_new import User
from state_machines import all_machines, get, violations
from state_machines.observe import status
from utils.permissions import require_user

router = APIRouter(prefix="/api/state-machines", tags=["State machines"])


@router.get("")
def list_state_machines(_: User = Depends(require_user)):
    return {"success": True, **status(), "machines": [m.to_dict() for m in all_machines()],
            "violations": violations()}


@router.get("/{name}")
def get_state_machine(name: str, _: User = Depends(require_user)):
    try:
        machine = get(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown state machine")
    return {"success": True, "machine": machine.to_dict(),
            "violations": [v for v in violations() if v["machine"] == name]}
