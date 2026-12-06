"""Round 10: record one finding's result.

    python audit/round10/mark.py <ID> <done|skipped|ask|todo> "<what was changed / why>" [--new <file> ...]

Updates the row in audit/round10/PROGRESS.md, appends a line to audit/FIX_LOG.md (section
"Round 10"), and for done: sets status=fixed + appends to fix_note in audit/findings.json.
--new adds brand-new files (e.g. a new test) to the patch list WITHOUT a baseline copy.
"""
import datetime
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROGRESS = ROOT / "audit" / "round10" / "PROGRESS.md"
LOG = ROOT / "audit" / "FIX_LOG.md"
FINDINGS = ROOT / "audit" / "findings.json"
LIST = ROOT / "audit" / "round9" / "rebuild_inputs" / "round9_changed_files.txt"

args = sys.argv[1:]
new_files = []
if "--new" in args:
    i = args.index("--new")
    new_files, args = args[i + 1:], args[:i]
fid, status, note = args[0], args[1], " ".join(args[2:]).strip()
one_line = " ".join(note.split()).replace("|", "/")

text = PROGRESS.read_text(encoding="utf-8")
row = re.compile(rf"^\| {re.escape(fid)} \|[^\n]*$", re.M)
if not row.search(text):
    sys.exit(f"{fid} not in PROGRESS.md")
text = row.sub(f"| {fid} | {status} | {one_line[:300]} |", text, count=1)
PROGRESS.write_text(text, encoding="utf-8")

log = LOG.read_text(encoding="utf-8")
if "## Round 10" not in log:
    log += ("\n\n## Round 10 - original-audit open bugs, one by one (2026-11-30, office PC)\n"
            "User: 'fix the original audit one by one'; extensions allowed (local only), capture-record changes accepted,\n"
            "ARCH-003/005/007 plan only. Tracker audit/round10/PROGRESS.md, test backend/tests/round10_original_fixes_smoke.py.\n")
stamp = datetime.date.today().isoformat()
log = log.rstrip("\n") + f"\n- {stamp} {fid} {status.upper()} - {one_line}\n"
LOG.write_text(log, encoding="utf-8")

if status == "done":
    data = json.loads(FINDINGS.read_text(encoding="utf-8"))
    items = data["findings"] if isinstance(data, dict) else data
    for f in items:
        if f.get("id") == fid:
            f["status"] = "fixed"
            f["fix_note"] = ((f.get("fix_note") or "") + f" | Round 10 ({stamp}): {one_line}").lstrip(" |")
    FINDINGS.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

if new_files:
    listed = {l.strip() for l in LIST.read_text(encoding="utf-8").splitlines() if l.strip()}
    with LIST.open("a", encoding="utf-8") as fh:
        for rel in new_files:
            rel = rel.replace("\\", "/")
            if rel not in listed:
                fh.write(rel + "\n")
print(f"{fid}: {status}")
