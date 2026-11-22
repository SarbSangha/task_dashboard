"""Suno's own credit balance -> dashboard "credits left" (utils/suno_balance.py).

Run from backend/:  python tests/suno_balance_smoke.py

The free-account payload is the credit fields of a real
https://suno.com/a/api/billing/info/ response (2026-11-19); the paid one
adds the fields a subscription carries.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.suno_balance import SUNO_BILLING_FIELDS, parse_suno_billing  # noqa: E402

FREE = {
    "is_active": False, "is_past_due": False, "credits": 0, "subscription_type": False,
    "monthly_usage": 0, "monthly_limit": 100, "total_credits_left": 100, "visuals_credits_left": 0,
    "download_usage": {"current_period_downloads_used": 0, "current_period_downloads_limit": 0,
                       "additional_download_remaining": 7, "current_period_download_top_ups_purchased": 0,
                       "current_period_download_top_up_purchase_limit": 10},
}

PAID = {
    "is_active": True, "subscription_type": "premier", "credits": 500,
    "monthly_usage": 2500, "monthly_limit": 10000, "total_credits_left": 8000, "visuals_credits_left": 1200,
    "renews_on": "2026-12-05T10:00:00Z",
    "download_usage": {"current_period_downloads_used": 12, "current_period_downloads_limit": 60,
                       "additional_download_remaining": 0},
}

checks = 0


def check(label, condition):
    global checks
    assert condition, label
    checks += 1
    print(f"ok - {label}")


free = parse_suno_billing(FREE, "acct-1")
check("free: credits left = Suno's total_credits_left", free["total"] == 100)
check("free: plan is Free, 0 of 100 used", free["plan"] == "Free" and free["periodTotal"] == 100 and free["periodSpent"] == 0)
check("free: plan credits pot, no extra-credits pot", [p["type"] for p in free["pots"]] == ["plan_credits"])
check("free: visual credits and downloads listed", free["tickets"] == [
    {"type": "Visual credits", "left": 0, "expiresAt": None}, {"type": "Downloads", "left": 7, "expiresAt": None}])
check("free: account key kept", free["externalAccountId"] == "acct-1")

paid = parse_suno_billing(PAID)
check("paid: total, plan credits + extra credits", paid["total"] == 8000 and paid["membership"] == 7500 and paid["topup"] == 500)
check("paid: plan name and renewal", paid["plan"] == "Premier" and paid["renewsAt"] == "2026-12-05T10:00:00Z")
check("paid: downloads = period left + bought", paid["tickets"][1]["left"] == 48)

check("not a billing response -> None", parse_suno_billing({"clips": []}) is None)
check("absurd balance rejected", parse_suno_billing({**FREE, "total_credits_left": 10 ** 9}) is None)
check("negative balance rejected", parse_suno_billing({**FREE, "total_credits_left": -5}) is None)
check("every field the parser reads is on the allow-list",
      {"total_credits_left", "monthly_limit", "monthly_usage", "credits", "visuals_credits_left",
       "download_usage", "renews_on", "subscription_type"} <= set(SUNO_BILLING_FIELDS))

print(f"\nall {checks} Suno balance checks passed")
