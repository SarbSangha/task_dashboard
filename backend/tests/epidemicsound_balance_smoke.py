"""Epidemic Sound's own credit balance -> dashboard "credits left" (utils/epidemicsound_balance.py).

Run from backend/:  python tests/epidemicsound_balance_smoke.py

FREE is a real /json/workspace/credits/info response (2026-11-19, the
account page showed "Balance 2,500"); TOPPED_UP adds one-time credits.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.epidemicsound_balance import parse_epidemicsound_credits  # noqa: E402

FREE = {
    "workspace_id": "ws-1", "total": 2500, "used": 0, "remaining": 2500, "renewal_policy": "periodic",
    "renews_at": "2026-11-21T06:41:24.578114Z", "renewable_total": 2500, "renewable_used": 0,
    "otc_total": 0, "otc_used": 0,
}
TOPPED_UP = {**FREE, "total": 252500, "used": 1000, "remaining": 251500, "renewable_total": 250000,
             "renewable_used": 400, "otc_total": 2500, "otc_used": 600}

checks = 0


def check(label, condition):
    global checks
    assert condition, label
    checks += 1
    print(f"ok - {label}")


free = parse_epidemicsound_credits(FREE, "Free")
check("free: credits left = Epidemic's remaining (the Balance shown)", free["total"] == 2500)
check("free: plan, 0 of 2,500 used", free["plan"] == "Free" and free["periodTotal"] == 2500 and free["periodSpent"] == 0)
check("free: renews on the date Epidemic gives", free["renewsAt"] == "2026-11-21T06:41:24.578114Z")
check("free: only the plan-credits pot", [p["type"] for p in free["pots"]] == ["renewable"])
check("free: workspace id kept to recognise the account", free["externalAccountId"] == "ws-1")

top = parse_epidemicsound_credits(TOPPED_UP)
check("topped up: plan + one-time split", top["membership"] == 249600 and top["topup"] == 1900 and top["total"] == 251500)
check("topped up: one-time credits pot listed", [p["type"] for p in top["pots"]] == ["renewable", "one_time"])
check("non-periodic credits have no renewal", parse_epidemicsound_credits({**FREE, "renewal_policy": "none"})["renewsAt"] is None)

check("not a credits response -> None", parse_epidemicsound_credits({"sessionData": {}}) is None)
check("absurd balance rejected", parse_epidemicsound_credits({**FREE, "remaining": 10 ** 9}) is None)

print(f"\nall {checks} Epidemic Sound balance checks passed")
