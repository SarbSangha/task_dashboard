"""Branch-by-branch check of routers/activity_router.py's
apply_activity_counters (no database: transient UserActivity objects).

Run from backend/:  venv/Scripts/python.exe tests/activity_counters_smoke.py
"""
import sys
from datetime import date, datetime, timezone

sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8")

import main  # noqa: E402,F401  - import order: avoids the facts/ai_report import cycle
from models_new import UserActivity  # noqa: E402
from routers.activity_router import (  # noqa: E402
    DAY_SECONDS,
    LEGACY_DEVICE_KEY,
    MAX_DEVICES_PER_DAY,
    apply_activity_counters,
)

TODAY = date(2026, 11, 13)
T0 = int(datetime(2026, 11, 13, 9, 0, tzinfo=timezone.utc).timestamp())
DEV_A = "devA-1234567890"
DEV_B = "devB-1234567890"
failures = []


def check(name, condition, detail=""):
    print(("PASS  " if condition else "FAIL  ") + name + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        failures.append(name)


def row(active=0, idle=0, away=0, devices=None, last_seen=None):
    r = UserActivity(user_id=1, date=TODAY, active_time=active, idle_time=idle, away_time=away,
                     device_counters_json=devices, last_seen=last_seen)
    return r


def apply(r, a, i, w, device=DEV_A, day=TODAY, ts=T0, throttle=True):
    return apply_activity_counters(r, active=a, idle=i, away=w, device_id=device, counter_day=day,
                                   today=TODAY, now_ts=ts, throttle=throttle)


# 1. The reported bug: 2 h, reload (same browser keeps its total), 1 h more = 3 h.
r = row()
apply(r, 7200, 0, 0, ts=T0)
apply(r, 10800, 0, 0, ts=T0 + 3600)
check("same browser across a reload adds up (3 h)", r.active_time == 10800, r.active_time)

# 2. Two browsers/devices are summed, not max'ed.
r = row()
apply(r, 3600, 60, 0, device=DEV_A, ts=T0)
apply(r, 1800, 0, 120, device=DEV_B, ts=T0 + 5)
check("two devices summed", (r.active_time, r.idle_time, r.away_time) == (5400, 60, 120),
      (r.active_time, r.idle_time, r.away_time))

# 3. Device B 5 s after device A is NOT throttled (old rule starved it forever).
r = row()
apply(r, 100, 0, 0, device=DEV_A, ts=T0)
outcome = apply(r, 100, 0, 0, device=DEV_B, ts=T0 + 5)
check("other device within 20 s is not throttled", outcome == "applied", outcome)

# 4. Same device within 20 s is throttled and changes nothing.
r = row()
apply(r, 100, 0, 0, ts=T0)
outcome = apply(r, 999, 0, 0, ts=T0 + 10)
check("same device within 20 s throttled", outcome == "throttled" and r.active_time == 100, (outcome, r.active_time))

# 5. ...but end-session (throttle=False) always applies.
outcome = apply(r, 150, 0, 0, ts=T0 + 11, throttle=False)
check("end-session applies even inside 20 s", outcome == "applied" and r.active_time == 150, (outcome, r.active_time))

# 6. Totals never go down (late / out-of-order request).
r = row()
apply(r, 500, 50, 5, ts=T0)
apply(r, 300, 10, 1, ts=T0 + 60)
check("lower values never reduce totals", (r.active_time, r.idle_time, r.away_time) == (500, 50, 5),
      (r.active_time, r.idle_time, r.away_time))

# 7. Counters for another day are ignored (row untouched).
r = row(active=40)
outcome = apply(r, 9999, 0, 0, day=date(2026, 11, 12), ts=T0)
check("counters for another day ignored", outcome == "ignored" and r.active_time == 40 and r.device_counters_json is None,
      (outcome, r.active_time, r.device_counters_json))

# 8. Rollout: a row that already has old totals is kept under the legacy key,
#    and the new device adds on top - no loss, no double count.
r = row(active=3600, idle=100, away=50)
apply(r, 600, 0, 0, device=DEV_A, ts=T0)
check("existing totals kept + new device added", (r.active_time, r.idle_time, r.away_time) == (4200, 100, 50),
      (r.active_time, r.idle_time, r.away_time))
check("existing totals sit under the legacy key", r.device_counters_json.get(LEGACY_DEVICE_KEY, [None])[0] == 3600,
      r.device_counters_json)

# 9. Rollout: an OLD dashboard still open (no device_id) keeps the old max()
#    rule on that same legacy key - its growing per-page total is not added twice.
last_seen = datetime(2026, 11, 13, 8, 0)  # an hour before T0
r = row(active=3600, last_seen=last_seen)
apply(r, 3700, 0, 0, device=None, day=None, ts=T0)
check("old dashboard: max() on the legacy key", r.active_time == 3700, r.active_time)
apply(r, 3800, 0, 0, device=None, day=None, ts=T0 + 60)
check("old dashboard keeps growing without doubling", r.active_time == 3800, r.active_time)

# 10. Old dashboard: legacy throttle still uses last_seen (20 s).
r = row(active=10, last_seen=datetime(2026, 11, 13, 9, 0, 0))
outcome = apply(r, 20, 0, 0, device=None, day=None, ts=T0 + 5)
check("old dashboard throttled by last_seen", outcome == "throttled" and r.active_time == 10, (outcome, r.active_time))

# 11. An invalid device id is treated like an old dashboard (legacy key).
r = row()
apply(r, 70, 0, 0, device="bad id!", ts=T0)
check("invalid device id -> legacy key", list(r.device_counters_json) == [LEGACY_DEVICE_KEY], r.device_counters_json)

# 12. Per-value clamp at one day, and sum clamp at one day (late in the day, so the
#     round-10 elapsed-time budget below allows a near-full day per device).
T_LATE = int(datetime(2026, 11, 13, 23, 58, tzinfo=timezone.utc).timestamp())
r = row()
apply(r, 10 ** 9, 0, 0, device=DEV_A, ts=T_LATE)
apply(r, 80_000, 0, 0, device=DEV_B, ts=T_LATE + 1)
check("values and sums clamped to 24 h", r.active_time == DAY_SECONDS, r.active_time)

# 15. SEC-033 (round 10): a browser can't claim more time than really passed.
r = row()
apply(r, DAY_SECONDS, 0, 0, ts=T0)  # 09:00 UTC: only 9 h of the day have passed
check("first report capped at the time since the day began", r.active_time <= 9 * 3600 + 120, r.active_time)
r = row()
apply(r, 600, 0, 0, ts=T0)
apply(r, 600 + 50_000, 0, 0, ts=T0 + 60)  # +50,000 s claimed one minute later
check("growth capped at the server time since the last report", r.active_time <= 600 + 60 + 120, r.active_time)
r = row()
apply(r, 600, 100, 0, ts=T0)
apply(r, 1200, 400, 0, ts=T0 + 3600)  # +900 s in an hour: normal use, untouched
check("normal heartbeats are not scaled", (r.active_time, r.idle_time) == (1200, 400), (r.active_time, r.idle_time))
r = row()
apply(r, DAY_SECONDS, 0, 0, device=None, day=None, ts=T0)  # leaving device_id off
check("no device id doesn't skip the budget (legacy key)", r.active_time <= 9 * 3600 + 120, r.active_time)

# 13. Device cap: the 21st device falls back to the legacy key (JSON stays bounded).
r = row()
for n in range(MAX_DEVICES_PER_DAY):
    apply(r, 10, 0, 0, device=f"device-{n:04d}-xyz", ts=T0 + n)
apply(r, 10, 0, 0, device="device-extra-xyz", ts=T0 + 100)
check("device keys capped", len(r.device_counters_json) <= MAX_DEVICES_PER_DAY + 1
      and "device-extra-xyz" not in r.device_counters_json, len(r.device_counters_json))

# 14. Malformed stored JSON does not crash and is dropped.
r = row(devices={"x": "junk", DEV_A: [1, 2]}, active=0)
apply(r, 30, 0, 0, ts=T0)
check("malformed stored entries ignored", r.active_time == 30 and set(r.device_counters_json) == {DEV_A},
      r.device_counters_json)

print()
print("FAILURES:", len(failures), failures if failures else "")
sys.exit(1 if failures else 0)
