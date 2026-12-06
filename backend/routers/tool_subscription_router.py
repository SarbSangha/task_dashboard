"""POST /api/it-tools/extension/{tool}/subscription - a tool's own subscription
(plan, price, billing period, next charge), forwarded by the browser extension
when the tool's own pages load it. Stored per company account and synced into
Tool Renewals by utils/tool_subscription.py.

Claude: Settings -> Billing loads
    GET https://claude.ai/api/organizations/{uuid}/subscription_details
Figma: Admin -> Billing loads /api/plans/{team|org}/{id}/invoices/upcoming
(the next renewal: date, amount, interval, tier) and .../invoices/open.
Envato: account.envato.com is server-rendered - the extension reads the plan
title and the "Your subscription renews ..." sentence from the page.
Splice: Settings -> Plans - the extension reads each plan card's name, status
badge, price ("$129.99/yr") and info line from the page.
ChatGPT: every page loads /backend-api/accounts/check/v4-2023-04-27 (plan and
next renewal); Settings -> Billing adds /backend-api/subscriptions and
/backend-api/payments/transaction-history (the price paid).
The extension forwards only plan/price/date fields - never payment details.

Which account: the company account whose stored login is the signed-in login
(when the tool exposes it) decides; otherwise the account the tab was
launched with, the tool account (Claude organization / ChatGPT workspace)
matched before, or this person's launch from the dashboard in the last 24 h.
A login that is no company account is not stored, and a guessed account is
never changed.
"""

from datetime import datetime
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database_config import get_operational_db
from models_new import ITPortalToolAudit, ITPortalToolCredential
from services.role_service import ADMIN_ROLE
from utils.credential_crypto import decrypt_secret
from routers.it_tools_router import (
    ExtensionCredentialPayload,
    _canonical_tool_slug_for_tool,
    _credential_for_tool_by_id,
    _find_extension_tool,
    _flow_account_for_login,          # generic: the company account of `tool_id` whose login is `login`
    BALANCE_ACCOUNT_SKIPPED,
    _normalize_login_identifier,
    _resolve_usage_event_actor,
    _resolve_usage_event_credential,
    enforce_workplace_tools_access,
)
from utils.permissions import has_any_role, require_admin
from utils.tool_balance import LAUNCH_LOOKBACK, company_account, resolve_balance_account
from utils.tool_subscription_history import build_history
from utils.tool_subscription import (
    SYNCABLE_RESOLUTIONS,
    account_for_external_id,
    parse_chatgpt_subscription,
    parse_envato_subscription,
    parse_figma_subscription,
    parse_splice_subscription,
    parse_claude_subscription,
    record_tool_subscription,
    serialize_subscription,
)

router = APIRouter(prefix="/api/it-tools", tags=["IT Tools"])


class SubscriptionPayloadBase(ExtensionCredentialPayload):
    usage_ticket: Optional[str] = Field(None, max_length=4000)
    field_names: list[str] = Field(default_factory=list, max_length=200)
    account_email: Optional[str] = Field(None, max_length=320)


class ClaudeSubscriptionPayload(SubscriptionPayloadBase):
    subscription: dict = Field(default_factory=dict)             # plan/price/date fields of subscription_details
    organization_id: Optional[str] = Field(None, max_length=120)
    plan_name: Optional[str] = Field(None, max_length=80)


class ChatGptSubscriptionPayload(SubscriptionPayloadBase):
    account_id: Optional[str] = Field(None, max_length=120)      # the ChatGPT workspace
    plan_type: Optional[str] = Field(None, max_length=40)
    entitlement: dict = Field(default_factory=dict)              # accounts/check entitlement (plan/date fields)
    subscription: dict = Field(default_factory=dict)             # /backend-api/subscriptions (plan/date fields)
    latest_invoice: Optional[dict] = None                        # newest subscription payment: amount/currency/status/date


def _resolve_account(db: Session, *, tool, user, payload, external_id: Optional[str]) -> tuple:
    """(company account or None, how it was matched, skip reason or None)."""
    login = _normalize_login_identifier(payload.account_email)
    if login:
        matched = _flow_account_for_login(db, tool.id, login)
        if matched is None:
            # Round 9 (SEC-B3-02): same answer as "not an account you launched" below,
            # so this endpoint no longer tells anyone which emails are company accounts.
            return None, None, BALANCE_ACCOUNT_SKIPPED
        return matched, "explicit", None
    known = account_for_external_id(db, tool.id, external_id)
    if known and not int(payload.credential_id or 0):
        # `known` is derived server-side from the provider's account id, not
        # sent by the client, so the unrestricted lookup is right here; the
        # _may_update launch check still decides whether it may be changed.
        return company_account(_credential_for_tool_by_id(db, tool.id, known), db), "account", None
    credential, resolution = resolve_balance_account(
        db, tool_id=tool.id, user_id=user.id, explicit_credential_id=payload.credential_id,
        external_account_id=None,
        fallback=lambda credential_id: _resolve_usage_event_credential(
            db, tool_id=tool.id, user_id=user.id, explicit_credential_id=credential_id),
    )
    return credential, resolution, None


def _may_update(db: Session, *, user, tool_id: int, credential) -> bool:
    """Only an account this person is actually using may be changed: one they
    launched from the dashboard in the last 24 h, or one sharing that launched
    account's login (another workspace of the same sign-in). Admins always.
    Without this, any employee could post a made-up plan/date/cost for any
    company account (the launch tickets name the tool and person, not the account)."""
    if has_any_role(user, {ADMIN_ROLE}):
        return True
    launched = {row[0] for row in (
        db.query(ITPortalToolAudit.credential_id)
        .filter(ITPortalToolAudit.action == "tool_launched", ITPortalToolAudit.tool_id == tool_id,
                ITPortalToolAudit.actor_id == user.id, ITPortalToolAudit.credential_id.isnot(None),
                ITPortalToolAudit.created_at >= datetime.utcnow() - LAUNCH_LOOKBACK)
        .all())}
    if not launched:
        return False
    launched_company = {getattr(company_account(db.get(ITPortalToolCredential, cid), db), "id", None) for cid in launched}
    if credential.id in launched or credential.id in launched_company:
        return True

    def login(cred):
        try:
            return _normalize_login_identifier(decrypt_secret(cred.login_identifier_encrypted))
        except RuntimeError:
            return ""

    target = login(credential)
    if not target:
        return False
    for cid in launched_company:
        other = db.get(ITPortalToolCredential, cid) if cid else None
        if other is not None and other.tool_id == tool_id and login(other) == target:
            return True
    return False


def _report(db: Session, request: Request, payload, *, tool_slug: str, label: str,
            parse: Callable[[], Optional[dict]], no_plan: str) -> dict:
    tool = _find_extension_tool(db, payload)
    if not tool or _canonical_tool_slug_for_tool(tool) != tool_slug:
        raise HTTPException(status_code=404, detail=f"This subscription sync is for {label} only")
    current_user = _resolve_usage_event_actor(
        request=request, db=db, tool=tool,
        usage_ticket=f"{payload.usage_ticket or ''}".strip(),
        extension_ticket=f"{payload.extension_ticket or ''}".strip(),
    )
    enforce_workplace_tools_access(current_user, db)

    parsed = parse()
    if parsed is None:
        return {"success": True, "changed": False, "skipped": no_plan}

    credential, resolution, skipped = _resolve_account(db, tool=tool, user=current_user, payload=payload,
                                                       external_id=parsed.get("externalAccountId"))
    if skipped:
        return {"success": True, "changed": False, "skipped": skipped}
    if credential is not None and resolution in SYNCABLE_RESOLUTIONS and not _may_update(
            db, user=current_user, tool_id=tool.id, credential=credential):
        return {"success": True, "changed": False, "skipped": BALANCE_ACCOUNT_SKIPPED}
    try:
        snapshot, changes = record_tool_subscription(
            db, tool_id=tool.id, tool_name=tool.name, credential=credential, resolution=resolution,
            parsed=parsed, user_id=current_user.id,
        )
        db.commit()
    except IntegrityError:
        # Two tabs reported the same new account at once: the other one won.
        db.rollback()
        raise HTTPException(status_code=409, detail="This subscription is being saved by another tab - try again")
    if snapshot is None:
        return {"success": True, "changed": False, "resolution": resolution,
                "skipped": f"Not sure which company {label} account this is - launch {label} from the dashboard"}
    return {"success": True, "changed": bool(changes), "credentialId": credential.id, "resolution": resolution,
            "applied": {key: value[1] for key, value in changes.items()},
            "subscription": serialize_subscription(snapshot, tool.name)}


class FigmaSubscriptionPayload(SubscriptionPayloadBase):
    plan_parent_type: Optional[str] = Field(None, max_length=20)   # team / org
    plan_parent_id: Optional[str] = Field(None, max_length=120)     # the Figma team / organization id
    upcoming: Optional[dict] = None                                 # next invoice: date/amount/interval/tier fields
    open_invoices: list[dict] = Field(default_factory=list, max_length=50)   # unpaid: state/issued_at/past_due_at


@router.get("/admin/subscription-history")
def subscription_history(tool_id: Optional[int] = None, credential_id: Optional[int] = None,
                         current_user=Depends(require_admin), db: Session = Depends(get_operational_db)):
    """Tool Renewals -> History: billing periods and a timeline of every change,
    for one account (credential_id), a whole tool (tool_id) or everything."""
    return {"success": True, **build_history(db, tool_id=tool_id, credential_id=credential_id)}


@router.post("/extension/claude/subscription")
def report_claude_subscription(payload: ClaudeSubscriptionPayload, request: Request,
                               db: Session = Depends(get_operational_db)):
    def parse():
        parsed = parse_claude_subscription(payload.subscription, plan=payload.plan_name,
                                           organization_id=payload.organization_id,
                                           field_names=payload.field_names)
        if parsed is None:
            raise HTTPException(status_code=400, detail="Not a Claude subscription response")
        return parsed

    return _report(db, request, payload, tool_slug="claude", label="Claude", parse=parse,
                   no_plan="No Claude subscription in this response")


@router.post("/extension/chatgpt/subscription")
def report_chatgpt_subscription(payload: ChatGptSubscriptionPayload, request: Request,
                                db: Session = Depends(get_operational_db)):
    def parse():
        return parse_chatgpt_subscription(
            entitlement=payload.entitlement, subscription=payload.subscription, plan_type=payload.plan_type,
            latest_invoice=payload.latest_invoice, account_id=payload.account_id, field_names=payload.field_names,
        )

    return _report(db, request, payload, tool_slug="chatgpt", label="ChatGPT", parse=parse,
                   no_plan="This ChatGPT workspace has no paid plan")


class EnvatoSubscriptionPayload(SubscriptionPayloadBase):
    plan_name: Optional[str] = Field(None, max_length=120)       # [data-testid=dashboardTitle]
    renewal_text: Optional[str] = Field(None, max_length=500)    # "Your subscription renews ... scheduled for <date>"


@router.post("/extension/envato/subscription")
def report_envato_subscription(payload: EnvatoSubscriptionPayload, request: Request,
                               db: Session = Depends(get_operational_db)):
    def parse():
        return parse_envato_subscription(plan_name=payload.plan_name, renewal_text=payload.renewal_text,
                                         field_names=payload.field_names)

    return _report(db, request, payload, tool_slug="envato", label="Envato", parse=parse,
                   no_plan="No Envato renewal date on this page")


class SpliceSubscriptionPayload(SubscriptionPayloadBase):
    # Plans page cards: [{name, status, price, info}] - "Sounds+", "Canceled", "$129.99/yr", "Canceled on ..."
    cards: list[dict] = Field(default_factory=list, max_length=10)


@router.post("/extension/splice/subscription")
def report_splice_subscription(payload: SpliceSubscriptionPayload, request: Request,
                               db: Session = Depends(get_operational_db)):
    def parse():
        cards = [{key: f"{card.get(key) or ''}"[:200] for key in ("name", "status", "price", "info")}
                 for card in payload.cards[:10] if isinstance(card, dict)]
        return parse_splice_subscription(cards=cards, field_names=payload.field_names)

    return _report(db, request, payload, tool_slug="splice", label="Splice", parse=parse,
                   no_plan="No Splice plan on this page")


@router.post("/extension/figma/subscription")
def report_figma_subscription(payload: FigmaSubscriptionPayload, request: Request,
                              db: Session = Depends(get_operational_db)):
    def parse():
        parent = f"{payload.plan_parent_type or 'team'}:{payload.plan_parent_id}" if payload.plan_parent_id else None
        return parse_figma_subscription(upcoming=payload.upcoming, open_invoices=payload.open_invoices,
                                        plan_parent_id=parent, field_names=payload.field_names)

    return _report(db, request, payload, tool_slug="figma", label="Figma", parse=parse,
                   no_plan="No upcoming Figma invoice in this response")
