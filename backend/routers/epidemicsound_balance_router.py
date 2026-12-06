"""POST /api/it-tools/extension/epidemic-sound/balance - Epidemic Sound's own credit balance.

The extension forwards Epidemic Sound's /json/workspace/credits/info response
whenever its web app loads it (every page: the "Credits - Balance" menu),
plus the signed-in login and the workspace's plan. Stored per company
Epidemic Sound account for the dashboard's "credits left"
(utils/epidemicsound_balance.py, utils/tool_balance.py) - the same path as
Suno (routers/suno_balance_router.py) and the tools in routers/it_tools_router.py.

Whose balance it is: the company account whose stored login is the signed-in
Epidemic Sound login decides (Epidemic Sound can be switched to another
login after launch). A login that is no company account is not stored.
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy.orm import Session

from database_config import get_operational_db
from routers.it_tools_router import (
    ExtensionCredentialPayload,
    _find_extension_tool,
    _balance_account_for_login,       # round 9: company account of that login, only if this user may update it
    BALANCE_ACCOUNT_SKIPPED,
    _normalize_login_identifier,
    _resolve_usage_event_actor,
    _store_reported_balance,
    enforce_workplace_tools_access,
)
from utils.epidemicsound_balance import EPIDEMIC_CREDIT_FIELDS, parse_epidemicsound_credits

router = APIRouter(prefix="/api/it-tools", tags=["IT Tools"])

EPIDEMIC_TOOL_SLUGS = {"epidemic-sound", "epidemicsound", "epidemic", "epidemic-sounds"}


class EpidemicSoundBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    credits: dict = Field(default_factory=dict)                  # Epidemic Sound's /json/workspace/credits/info
    plan_name: Optional[str] = Field(None, max_length=80)        # the workspace's plan (e.g. "Free")
    account_email: Optional[str] = Field(None, max_length=320)   # the Epidemic Sound login signed in


@router.post("/extension/epidemic-sound/balance")
def report_epidemicsound_balance(
    payload: EpidemicSoundBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in EPIDEMIC_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for Epidemic Sound only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)

    credits = {key: payload.credits[key] for key in EPIDEMIC_CREDIT_FIELDS if key in payload.credits}
    parsed = parse_epidemicsound_credits(credits, payload.plan_name)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not an Epidemic Sound credits response")

    explicit_credential_id = payload.credential_id
    login = _normalize_login_identifier(payload.account_email)
    if login:
        matched = _balance_account_for_login(db, tool, current_user, login)  # round 9 (SEC-B3-02)
        if matched is None:
            return {"success": True, "changed": False, "skipped": BALANCE_ACCOUNT_SKIPPED}
        explicit_credential_id = matched.id
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=explicit_credential_id,
                                   parsed=parsed, scope="WORKSPACE", server_matched=bool(login))
