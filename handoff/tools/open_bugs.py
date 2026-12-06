import json, sys, datetime

ROOT = sys.argv[1]
OUT = sys.argv[2]
SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
CLOSED = {"fixed", "dismissed", "accepted"}


def load(path):
    d = json.load(open(f"{ROOT}/{path}", encoding="utf-8"))
    items = d["findings"] if isinstance(d, dict) else d
    rows = [x for x in items if x.get("status") not in CLOSED]
    rows.sort(key=lambda x: (SEV_ORDER.get(x.get("severity"), 9), x.get("component", ""), x.get("id", "")))
    return rows


def clean(s):
    return " ".join(str(s or "").split()).replace("|", "\\|")


def why(x):
    if x.get("verification"):
        v = x["verification"]
        return f"Round 11 verifier: {v.get('verdict')} - {v.get('reason', '')[:220]}"
    note = x.get("fix_note") or x.get("reason") or ""
    if not note:
        comp = (x.get("component") or "").lower()
        if x.get("id", "").startswith("ARCH-00"):
            return "Plan only (refactor) - see audit/refactor-plans.md"
        if any(k in comp for k in ("extension", "capture", "tools", "cursor", "generation", "claude code", "sheet", "report", "file upload", "tasks")):
            return "Extension / tools / capture area - left until you say yes"
        return "Not started"
    return note


def table(rows, f):
    f.write("| # | ID | Severity | Area | Problem | Why it is still open |\n|---|---|---|---|---|---|\n")
    for i, x in enumerate(rows, 1):
        f.write(f"| {i} | {x.get('id')} | {x.get('severity')} | {clean(x.get('component'))} | "
                f"{clean(x.get('title') or x.get('problem'))} | {clean(why(x))} |\n")


old = load("audit/findings.json")
r9 = load("audit/round9/findings.json")
r11 = load("audit/round11/findings.json")


def counts(rows):
    c = {}
    for x in rows:
        c[x.get("severity")] = c.get(x.get("severity"), 0) + 1
    return ", ".join(f"{k} {c[k]}" for k in sorted(c, key=lambda k: SEV_ORDER.get(k, 9)))


with open(OUT, "w", encoding="utf-8") as f:
    f.write("# Open bugs - task_dashboard\n\n")
    f.write(f"_Made {datetime.date.today().isoformat()} from `audit/findings.json` and `audit/round9/findings.json` "
            "(everything whose status is not fixed / dismissed / accepted)._\n\n")
    f.write("| List | Open | By severity |\n|---|---|---|\n")
    f.write(f"| Original audit | {len(old)} | {counts(old)} |\n")
    f.write(f"| Round 9 re-audit | {len(r9)} | {counts(r9)} |\n")
    f.write(f"| Round 11 re-audit (2026-12-01, verified; the 13 crash / freeze items are fixed) | {len(r11)} | {counts(r11)} |\n\n")
    NOTES = ['Round 11 (2026-12-01): a full agent re-audit after round 10 found and verified 152 items; the 13 that could crash or freeze something (2 high, 8 medium, 3 low) were fixed the same day (audit/FIX_LOG.md, Round 11; test backend/tests/round11_fixes_smoke.py). Section 0 lists what is still open; see audit/round11/AUDIT_REPORT_ROUND11.md.',
             'Round 10 (2026-11-30) fixed 39 original-audit items (MNT-003 finished in part 2) and, in part 2, closed 10 of the 11 round-9 items (8 fixed, SEC-B5-09 accepted, BUG-B3-10 not exploitable); see audit/FIX_LOG.md.', 'ARCH-003 / ARCH-005 / ARCH-007: major architecture work you will do later (plans in audit/refactor-plans.md).', 'SEC-B6-25 is a deployment change, waiting on your review of the explanation.', 'Several fixed items still need a step from you to take effect (migrations, extension 0.1.104 publish, signing-key encryption, per-sheet Apps Script keys) - see YOUR STEP(S) in audit/FIX_LOG.md.']
    f.write("Notes:\n\n" + "".join("- " + n + "\n" for n in NOTES) + "\n")
    f.write(f"## 0. Round 11 re-audit - {len(r11)} still open (13 crash / freeze items fixed 2026-12-01)\n\n")
    f.write("Full detail and a 'fix first' list: `audit/round11/AUDIT_REPORT_ROUND11.md`.\n\n")
    table(r11, f)
    f.write(f"\n## 1. Round 9 re-audit - {len(r9)} open\n\n")
    table(r9, f)
    f.write(f"\n## 2. Original audit - {len(old)} open\n\n")
    table(old, f)

print(len(old), len(r9))
