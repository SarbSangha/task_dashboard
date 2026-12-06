"""Record the 2026-11-30 lows fix-check in audit/round9/findings.json."""
import json

import os
P = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "findings.json")  # audit/round9/findings.json - ALREADY APPLIED, do not re-run
REPAIRED = {
    "BUG-B6-08": "regression repaired: billing day = the renewal date's own day; a later purchase day wins only when the renewal date is a month's last day (clamped)",
    "SEC-B5-04": "regression repaired: non-Kling/R2 https outputs get an escaped 'leaving RMW' click-through page instead of a 404; production without a secret refuses to sign",
    "BUG-F4-07": "regression repaired: switching sheet / filters resets loadingMore + nextOffset",
    "SEC-B6-26": "ranking parse (Add Sheet + poll) now runs check_workbook_size too",
    "SEC-B1-10": "department user list and own-avatar responses no longer send the raw stored column",
    "BUG-B3-05": "utils/kling_balance _credits/_when reject Infinity/NaN and overflowing epochs",
    "BUG-B3-09": "KlingFilterParams refuses years outside 2000-2100 (search + Kling export)",
    "BUG-B4-03": "_iso_to_utc catches OverflowError on tz conversion",
    "SEC-B4-01": "a push matching another user's asset returns only id / enrichmentStatus",
    "BUG-B4-08": "Cursor CSV ints clamped to the Integer range",
    "PERF-B4-07": "client_event_id index on envato/splice/epidemic capture events (model + migration)",
    "SEC-B3-07": "/api/generations/filters hides Kling account labels from non-admins",
    "LEAK-B6-05": "edge memCache 512 KB cap now uses the JSON text length (callers held parsed objects)",
    "BUG-F2-02": "failed load of an uncached department clears the list and shows an error",
    "BUG-F4-05": "assistant turns cut to 40,000 characters before sending",
    "BUG-F5-04": "first-page reload resets nextOffset",
    "BUG-F2-06": "per-row save chain (in order) + keepalive page-hide save",
    "BUG-F2-09": "detail panels clear the previous item on selection change; owner failure token-guarded; export needs loaded detail",
    "BUG-F3-04": "older-history paging restarts when a thread is reopened; a dropped page no longer marks it exhausted",
    "SEC-B5-01": "SMTP failures shown as categories; raw error only in the server log",
    "PERF-B6-09": "feed returns hasMore (a source hit the fetch cap and the page was full); Explorer pages on it",
    "SEC-B1-03": "reserves SUPER_ADMIN_EMAIL or DEFAULT_ADMIN_EMAIL - the address startup uses",
    "BUG-B3-08": "admin credit set/reset lock usage event then card (capture's order) - no deadlock. Left: recovery import holds card locks until its single commit",
    "PERF-F4-02": "duplicate invalidate+refetch after a status change removed. Left: add_comment doesn't bump updated_at, so an open workflow window misses others' new comments until reopened",
}
STILL_PARTLY = {
    "PERF-B3-01": "full-mode openpyxl workbook still holds every sheet's rows in memory (export slot + row budget only)",
    "PERF-B5-11": "full-mode workbook with 50k tasks + history remains (connection released, slot + cap only)",
    "BUG-B5-12": "Usage Intelligence still counts every Kling event type as a generation",
    "BUG-B3-10": "duplicate-insert race fixed; install id re-pointed to whoever is signed in on that browser - by design (random id only that browser knows)",
    "SEC-B6-25": "XFF trust fixed in code; uvicorn still binds 0.0.0.0 in ecosystem.config.cjs - deployment change for the user",
    "SEC-B6-21": "allow-list in; registered sheets share one secret, so one can post for another - needs per-sheet secrets (Apps Script side)",
    "SEC-B6-22": "UA-bound key + 60 s KV; hits aren't revalidated, so a replayed token from the same browser works up to 60 s",
    "REL-B2-09": "4 MB SO_RCVBUF request is capped by the Linux kernel default (~416 KB) unless net.core.rmem_max is raised; no batching",
    "SEC-B4-07": "task/client/account links protected; a teammate's event still overwrites the owner's prompt / video URLs",
    "SEC-B5-09": "sha256 pin lives in the same repo; still .xlsm by default, VBA unsigned",
}
data = json.load(open(P, encoding="utf-8"))
by_id = {f["id"]: f for f in data}
for fid, note in REPAIRED.items():
    f = by_id[fid]
    f["status"] = "fixed"
    f["fix_note"] = (f.get("fix_note") or "") + f" | Verifier 2026-11-30: {note}."
for fid, note in STILL_PARTLY.items():
    f = by_id[fid]
    f["status"] = "open"
    base = f.get("fix_note") or ""
    if not base.lower().startswith("partly"):
        base = "Partly fixed: " + base
    f["fix_note"] = base + f" | Verifier 2026-11-30, still open: {note}."
json.dump(data, open(P, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
print("updated", len(REPAIRED), "repaired,", len(STILL_PARTLY), "still partly")
