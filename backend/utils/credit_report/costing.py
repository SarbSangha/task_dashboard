"""
Credit Consumption Report - what each generation cost in rupees.

Every tool counts in its own credits (a Kling credit is not a Freepik
credit), so credits are never added across tools for money. Each Charged
generation gets a rupee figure instead, by how the company pays for the tool:

* Pay-per-use (Kling, HeyGen, Splice): credits x the account's own current
  rate (Admin Queue -> Tool Renew, tool_renewal_service.account_credit_rates),
  whatever day the generation happened: correcting an account's rate
  re-prices every generation of that account. An account with no rate is
  "Rate not set": ₹0 in every sum and "Not set" on its log rows -- never
  another account's rate, its tool's rate or a global default.

* Subscriptions (every other tracked tool): each company account's fee
  (it_portal_tool_credentials.tool_cost, monthly unless configured annual),
  pro-rated to the report period by days, is shared across that account's
  Charged generations by size:
      Freepik    credits charged, or Freepik's own estimate on an
                 unlimited-plan generation (it charges 0 but records the cost)
      Figma      the AI credits Figma reported for the prompt
      ElevenLabs credits from the character counter; when the counter did not
                 move, the text length (1 credit per character, est.);
                 0 for a free preview model
      others     one equal share per generation (no per-item cost, est.)
  An account with no generations in the period is "Paid, not used": its
  fee counts in total spend but belongs to no person or client.
* Every other company tool with an active fee (Semrush, Canva...) is
  "Paid, not tracked": the dashboard captures no usage for it, but its fee
  still counts in total spend, so the total is what the company pays.

The facts query (facts.facts_subquery) applies these rules in SQL through
rate_sql / fee_sql / account_sql below, so every sheet sums the same figure.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import Float, Integer, case, cast, func, literal
from sqlalchemy.orm import Session

from models_new import ITPortalTool, ITPortalToolCredential
from utils.tool_renewal_service import account_credit_rates

PAY_PER_USE = "Pay-per-use"
SUBSCRIPTION = "Subscription"
PAY_PER_USE_TOOLS = ("Kling", "HeyGen", "Splice")
SUBSCRIPTION_TOOLS = ("Freepik", "ElevenLabs", "Higgsfield", "Suno", "Envato", "Epidemic Sound", "Flow",
                      "ChatGPT", "Claude", "Grammarly", "Figma")

# it_portal_tools name / slug (lower case) -> the report's tool name.
TOOL_ALIASES = {
    "kling": "Kling", "kling-ai": "Kling", "klingai": "Kling",
    "heygen": "HeyGen", "splice": "Splice",
    "freepik": "Freepik", "magnific": "Freepik", "elevenlabs": "ElevenLabs", "eleven labs": "ElevenLabs",
    "higgsfield": "Higgsfield",
    "suno": "Suno", "envato": "Envato", "envato elements": "Envato", "epidemic sound": "Epidemic Sound",
    "epidemicsound": "Epidemic Sound", "epidemic-sound": "Epidemic Sound", "flow": "Flow",
    "chatgpt": "ChatGPT", "chat gpt": "ChatGPT", "openai": "ChatGPT",
    "claude": "Claude", "claude ai": "Claude", "claude.ai": "Claude",
    "grammarly": "Grammarly", "grammarly-docs": "Grammarly", "grammarly docs": "Grammarly",
    "figma": "Figma",
}


def report_tool(name: Optional[str], slug: Optional[str] = None) -> Optional[str]:
    for value in (slug, name):
        key = (value or "").strip().lower()
        if key in TOOL_ALIASES:
            return TOOL_ALIASES[key]
    return None


# How a plan's fee counts in a period (the "Plan fees" toggle on Usage & Spend):
#   spread  the fee spread evenly over the plan's own length (a yearly plan / 12
#           a month, a quarterly / 3...), pro-rated to the period by days;
#   paid    the fee counts in full in the period that holds its payment day
#           (purchase date, then each renewal - utils/credit_report/purchases.py).
FEE_MODE_SPREAD = "spread"
FEE_MODE_PAID = "paid"
FEE_MODES = (FEE_MODE_SPREAD, FEE_MODE_PAID)


def normalize_fee_mode(value) -> str:
    text = f"{value or ''}".strip().lower()
    return text if text in FEE_MODES else FEE_MODE_SPREAD


def plan_months(renewal_type: Optional[str], purchase_date: Optional[date], renewal_date: Optional[date],
                billing: Optional[str] = None) -> int:
    """How many months one payment of the account's cost covers:
    the plan type from Tool Renewals (yearly 12, half-yearly 6, quarterly 3,
    monthly 1); for custom dates the months from purchase to renewal date
    (13 Dec 2025 -> 13 Dec 2026 = 12); otherwise the report's billing setting
    (annual 12), else 1 (monthly)."""
    from utils.tool_renewal_service import PLAN_PERIOD_MONTHS, normalize_renewal_type
    months = PLAN_PERIOD_MONTHS.get(normalize_renewal_type(renewal_type))
    if months:
        return months
    if purchase_date and renewal_date and renewal_date > purchase_date:
        span = (renewal_date.year - purchase_date.year) * 12 + (renewal_date.month - purchase_date.month)
        if renewal_date.day < purchase_date.day:
            span -= 1
        if span >= 1:
            return span
    return 12 if (billing or "").lower() == "annual" else 1


def period_fee(monthly: float, start: date, end: date) -> float:
    """A monthly fee pro-rated to [start, end] by days, month by month."""
    total, day = 0.0, start
    while day <= end:
        days_in_month = calendar.monthrange(day.year, day.month)[1]
        month_end = date(day.year, day.month, days_in_month)
        last = min(month_end, end)
        total += monthly * ((last - day).days + 1) / days_in_month
        day = last + timedelta(days=1)
    return total


@dataclass
class Account:
    id: int
    tool: str
    label: str
    monthly_fee: Optional[float]    # None = no fee entered
    billing: str                    # "monthly" | "annual"
    renewal_type: str
    renewal_date: Optional[date]
    auto_renew: bool
    is_active: bool
    period_fee: float = 0.0
    tracked: bool = True                 # False: an AI tool whose usage the dashboard does not capture
    frequency_unconfirmed: bool = False  # the fee may be monthly or annual: being checked
    plan_months: int = 1                 # months one payment covers (see plan_months)
    undated: bool = False                # "paid" mode, but no purchase/renewal date: spread instead


@dataclass
class CostSetup:
    start: date
    end: date
    rates: dict = field(default_factory=dict)             # account id -> its own ₹ per credit
    accounts: dict = field(default_factory=dict)          # subscription accounts: id -> Account
    other_accounts: list = field(default_factory=list)    # active AI subscriptions with no usage tracked
    default_account: dict = field(default_factory=dict)   # tool -> account id for rows with no account
    fee_mode: str = FEE_MODE_SPREAD

    @property
    def undated_accounts(self) -> list:
        """Paid-mode accounts with a fee but no date to place its payment on."""
        return [a for a in (*self.accounts.values(), *self.other_accounts) if a.undated]

    # ------------------------------------------------------------------ #
    # Python twins (tests, previous period checks)
    # ------------------------------------------------------------------ #
    def rate_on(self, tool: str, account: Optional[int], day: date) -> tuple:
        """(rupees per credit, rate not set?) for a pay-per-use generation.
        The account's own rate whatever the day; 0.0 when it has none."""
        rate = self.rates.get(account) if account is not None else None
        return (rate, False) if rate is not None else (0.0, True)

    @property
    def subscription_total(self) -> float:
        return sum(a.period_fee for a in self.accounts.values())

    # ------------------------------------------------------------------ #
    # SQL
    # ------------------------------------------------------------------ #
    def account_sql(self, tool_col, account_col):
        """The row's account; a row with none goes to its tool's only account."""
        whens = [(tool_col == tool, literal(acc, Integer)) for tool, acc in sorted(self.default_account.items())]
        if not whens:
            return account_col
        return func.coalesce(account_col, case(*whens, else_=cast(literal(None), Integer)))

    def rate_sql(self, tool_col, account_col, day_col) -> tuple:
        """(rate expression, rate-not-set 0/1 expression) for pay-per-use rows.
        Only the row's own account's rate: 0 and flagged when it has none.
        tool_col and day_col are unused (kept so callers need not change)."""
        whens = [(account_col == acc, literal(rate, Float)) for acc, rate in sorted(self.rates.items())]
        if not whens:
            return literal(0.0, Float), literal(1, Integer)
        rate = case(*whens, else_=literal(0.0, Float))
        not_set = case(*[(account_col == acc, 0) for acc, _r in sorted(self.rates.items())], else_=1)
        return rate, not_set

    def fee_sql(self, account_col):
        """The account's fee for the whole report period (0 when none)."""
        whens = [(account_col == a.id, literal(a.period_fee, Float)) for a in self.accounts.values() if a.period_fee]
        return case(*whens, else_=literal(0.0, Float)) if whens else literal(0.0, Float)


def _key(text) -> str:
    return "".join(str(text or "").lower().split())


def load_cost_setup(db: Session, start: date, end: date, display, fee_mode: str = FEE_MODE_SPREAD,
                    today: Optional[date] = None) -> CostSetup:
    fee_mode = normalize_fee_mode(fee_mode)
    setup = CostSetup(start=start, end=end, fee_mode=fee_mode)
    untracked = {_key(t): t for t in display.untracked_ai_tools}
    c, t = ITPortalToolCredential, ITPortalTool
    # Named columns only: the report's read-only role cannot (and need not) read login secrets.
    rows = (db.query(c.id, c.scope, c.tool_cost, c.renewal_type, c.renewal_date, c.auto_renew, c.is_active,
                     c.purchase_date, t.name, t.slug)
            .join(t, c.tool_id == t.id).all())
    paid_by_account: dict = {}
    if fee_mode == FEE_MODE_PAID:
        # Each payment on its own day (purchase date, earlier purchases, renewals).
        from .purchases import PAID, load_tool_purchases
        for item in load_tool_purchases(db, start, end, display=display, today=today)["items"]:
            if item["status"] == PAID:
                paid_by_account[item["accountId"]] = paid_by_account.get(item["accountId"], 0.0) + item["amountRupees"]
    for cred in rows:
        name = report_tool(cred.name, cred.slug)
        if (cred.scope or "company") != "company":
            continue
        if name in PAY_PER_USE_TOOLS:
            continue
        # Every other company tool the company pays for (Semrush, Canva...)
        # is "Paid, not tracked": its fee counts in total spend even though
        # the dashboard captures no usage for it, so total spend is what the
        # company actually pays.
        other = None
        if name not in SUBSCRIPTION_TOOLS:
            other = (untracked.get(_key(cred.name)) or untracked.get(_key(cred.slug))
                     or (cred.name or cred.slug or "").strip() or f"Tool {cred.id}")
        name = name if name in SUBSCRIPTION_TOOLS else other
        billing = display.billing.get(cred.id, "monthly")
        fee = float(cred.tool_cost) if cred.tool_cost is not None else None
        # One payment covers the plan's own length: a yearly plan is fee / 12 a
        # month, not the whole fee every month.
        months = plan_months(cred.renewal_type, cred.purchase_date, cred.renewal_date, billing)
        monthly = fee / months if fee is not None else None
        spread_fee = period_fee(monthly, start, end) if monthly else 0.0
        undated = False
        if fee_mode == FEE_MODE_PAID and fee:
            if cred.purchase_date or cred.renewal_date:
                this_period = paid_by_account.get(cred.id, 0.0)
            else:
                this_period, undated = spread_fee, True     # no day to put the payment on: spread it
        else:
            this_period = spread_fee
        account = Account(
            id=cred.id, tool=name, label=display.account_label(cred.id, name), monthly_fee=monthly,
            billing="annual" if months == 12 else billing,
            renewal_type=(cred.renewal_type or "MANUAL"), renewal_date=cred.renewal_date,
            auto_renew=bool(cred.auto_renew), is_active=bool(cred.is_active),
            period_fee=this_period,
            tracked=not other, frequency_unconfirmed=cred.id in display.billing_unconfirmed,
            plan_months=months, undated=undated,
        )
        if other:
            if account.is_active and account.monthly_fee and account.period_fee:
                setup.other_accounts.append(account)
            continue
        setup.accounts[cred.id] = account
    setup.rates = account_credit_rates(db)
    by_tool = {}
    for a in setup.accounts.values():
        by_tool.setdefault(a.tool, []).append(a)
    for tool, accounts in by_tool.items():
        for pick in ([a for a in accounts if a.is_active and a.monthly_fee], [a for a in accounts if a.is_active],
                     accounts):
            if len(pick) == 1:
                setup.default_account[tool] = pick[0].id
                break
    return setup


__all__ = ["PAY_PER_USE", "SUBSCRIPTION", "PAY_PER_USE_TOOLS", "SUBSCRIPTION_TOOLS", "CostSetup", "Account",
           "load_cost_setup", "period_fee", "report_tool", "FEE_MODE_SPREAD", "FEE_MODE_PAID", "FEE_MODES",
           "normalize_fee_mode", "plan_months"]
