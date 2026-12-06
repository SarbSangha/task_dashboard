"""POST /api/it-tools/extension/suno/balance - Suno's own credit balance.

The extension forwards the credit fields of Suno's billing info whenever
Suno's web app loads it (every page), plus the signed-in Suno login. Stored
per company Suno account for the dashboard's "credits left"
(utils/suno_balance.py, utils/tool_balance.py) - the same path as Kling,
Freepik, HeyGen, ElevenLabs, Higgsfield and Flow (routers/it_tools_router.py).

Whose balance it is: the company Suno account whose stored login is the
signed-in Suno email decides, not the account launched from the dashboard
(Suno can be switched to another login after launch). A Suno login that is
no company account (someone's personal Suno) is not stored. Only a hash of
Suno's own user id is kept to recognise the account later.
"""

import hashlib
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
from utils.suno_balance import SUNO_BILLING_FIELDS, parse_suno_billing

router = APIRouter(prefix="/api/it-tools", tags=["IT Tools"])

SUNO_TOOL_SLUGS = {"suno"}


class SunoBalancePayload(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    billing: dict = Field(default_factory=dict)                  # credit fields of Suno's /a/api/billing/info/
    account_email: Optional[str] = Field(None, max_length=320)   # the Suno login signed in
    account_user_id: Optional[str] = Field(None, max_length=80)  # Suno's own user id for it


@router.post("/extension/suno/balance")
def report_suno_balance(
    payload: SunoBalancePayload,
    request: Request,
    db: Session = Depends(get_operational_db),
):
    tool = _find_extension_tool(db, payload)
    if not tool or (tool.slug or "").strip().lower() not in SUNO_TOOL_SLUGS:
        raise HTTPException(status_code=404, detail="This balance sync is for Suno only")
    current_user = _resolve_usage_event_actor(
        request=request,
        db=db,
        tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)

    billing = {key: payload.billing[key] for key in SUNO_BILLING_FIELDS if key in payload.billing}
    user_key = f"{payload.account_user_id or ''}".strip()
    account_key = hashlib.sha256(f"suno:{user_key}".encode("utf-8")).hexdigest()[:32] if user_key else None
    parsed = parse_suno_billing(billing, account_key)
    if parsed is None:
        raise HTTPException(status_code=400, detail="Not a Suno billing response")

    explicit_credential_id = payload.credential_id
    login = _normalize_login_identifier(payload.account_email)
    if login:
        matched = _balance_account_for_login(db, tool, current_user, login)  # round 9 (SEC-B3-02)
        if matched is None:
            return {"success": True, "changed": False, "skipped": BALANCE_ACCOUNT_SKIPPED}
        explicit_credential_id = matched.id
    return _store_reported_balance(db, tool=tool, user=current_user, explicit_credential_id=explicit_credential_id,
                                   parsed=parsed, scope="ACCOUNT", server_matched=bool(login))
