"""Round 11: write AUDIT_REPORT_ROUND11.md from audit/round11/findings.json.

    python audit/round11/_write_report.py
"""
import collections
import datetime
import json

R = "audit/round11/"
ORDER = ["critical", "high", "medium", "low", "info"]
fs = json.load(open(R + "findings.json", encoding="utf-8"))
confirmed = [f for f in fs if f.get("status") != "dismissed"]
fixed = [f for f in confirmed if f.get("status") == "fixed"]
live = [f for f in confirmed if f.get("status") != "fixed"]
dead = [f for f in fs if f.get("status") == "dismissed"]
out = []
w = out.append


def cell(s, n=170):
    s = " ".join(str(s or "").split()).replace("|", "/")
    return s if len(s) <= n else s[: n - 1] + "…"


def flags(f):
    bits = []
    if f.get("crash_risk"):
        bits.append("crash")
    if f.get("prior_id"):
        bits.append(f"prior {f['prior_id']}")
    if f.get("severity_before_verification"):
        bits.append(f"was {f['severity_before_verification']}")
    return ", ".join(bits)


w(f"# Round 11 audit report - task_dashboard ({datetime.date.today().isoformat()})\n")
w("Full re-audit after round 10 (the first review of round 10's ~150 changed files): 21 reviewer runs "
  "(security / bug / frontend / architect over 13 batches incl. the extensions) and 6 adversarial-verifier runs over "
  "every finding. Numbers below are AFTER verification.\n")
w("| | Count |\n|---|---|")
w(f"| Findings reported | {len(fs)} |")
w(f"| Dismissed / merged as duplicates by the verifier | {len(dead)} |")
w(f"| Confirmed | {len(confirmed)} |")
w(f"| Fixed so far (see 'Fixed' below and audit/FIX_LOG.md, Round 11) | {len(fixed)} |")
w(f"| **Still open** | **{len(live)}** |")
for s in ORDER:
    n = sum(1 for f in live if f.get("severity") == s)
    if n:
        w(f"| &nbsp;&nbsp;{s} | {n} |")
w(f"| Can crash / freeze a worker, white-screen the dashboard or stop capture | {sum(1 for f in live if f.get('crash_risk'))} |")
w(f"| Regressions or incomplete earlier fixes (have `prior_id`) | {sum(1 for f in live if f.get('prior_id'))} |")
w(f"| Brand new | {sum(1 for f in live if not f.get('prior_id'))} |")
w("")
w("## Fixed\n")
w("| ID | Sev | Area | Problem | Fixed on | Test |\n|---|---|---|---|---|---|")
for f in fixed:
    w(f"| {f['id']} | {f['severity']} | {cell(f.get('component'), 40)} | {cell(f.get('title'), 150)} | {f.get('fixed_on', '')} | {cell(f.get('test'), 80)} |")
w("")
w("## What to fix first (still open)\n")
w("Every high, and every medium that can crash / freeze something or is a regression of a round-10 change:\n")
first = [f for f in live if f.get("severity") == "high" or (f.get("severity") == "medium" and (f.get("crash_risk") or (f.get("prior_id") or "").startswith(("ARCH-006", "SEC-0", "BUG-0", "PERF-0", "MNT-0", "SEC-B", "BUG-B", "PERF-B", "REL-B"))))]
w("| ID | Sev | Area | Problem | Flags |\n|---|---|---|---|---|")
for f in first:
    w(f"| {f['id']} | {f['severity']} | {cell(f.get('component'), 40)} | {cell(f.get('title'), 150)} | {flags(f)} |")
w("")
w("## All still-open findings by component\n")
by_comp = collections.defaultdict(list)
for f in live:
    by_comp[(f.get("layer"), f.get("component"))].append(f)
for (layer, comp), items in sorted(by_comp.items(), key=lambda kv: (kv[0][0] or "", kv[0][1] or "")):
    items.sort(key=lambda f: (ORDER.index(f.get("severity", "info")), f["id"]))
    w(f"### {comp} ({layer}) - {len(items)}\n")
    w("| ID | Sev | Problem | File | Flags |\n|---|---|---|---|---|")
    for f in items:
        w(f"| {f['id']} | {f['severity']} | {cell(f.get('title'), 160)} | `{cell(f.get('file'), 60)}:{f.get('line')}` | {flags(f)} |")
    w("")
w("## Dismissed or merged\n")
w("| ID | Why |\n|---|---|")
for f in dead:
    w(f"| {f['id']} | {cell(f.get('dismissed_reason'), 200)} |")
w("")
w("## Files\n")
w("- `audit/round11/findings.json` - the list with statuses (fix from this); `findings_raw.json` - before verification;\n"
  "  `results/*.jsonl` - each reviewer's raw output; `verify/V*_verdicts.jsonl` - the verifier's verdict per finding;\n"
  "  `AGENT_BRIEF.md`, `VERIFY_BRIEF.md`, `batches/` - what the agents were given; `PROGRESS.md` - the run log.")
open(R + "AUDIT_REPORT_ROUND11.md", "w", encoding="utf-8").write("\n".join(out) + "\n")
print("wrote", R + "AUDIT_REPORT_ROUND11.md", "-", len(live), "live,", len(dead), "dismissed")
