"""Mark items in FIX_ALL_PROGRESS.md (and findings.json). Usage:
  python audit/round9/_mark.py x "note" ID [ID...]     x = fixed, ~ = skipped, p = plan-only
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
mark, note, ids = sys.argv[1], sys.argv[2], sys.argv[3:]
prog = HERE / "FIX_ALL_PROGRESS.md"
lines = prog.read_text(encoding="utf-8").splitlines()
for i, line in enumerate(lines):
    for fid in ids:
        if line.startswith("- [") and f"] {fid} (" in line:
            lines[i] = f"- [{mark}]" + line[5:]
prog.write_text("\n".join(lines) + "\n", encoding="utf-8")
status = {"x": "fixed", "~": "accepted", "p": "open"}[mark]
path = HERE / "findings.json"
data = json.loads(path.read_text(encoding="utf-8"))
for f in data:
    if f["id"] in ids:
        f["status"] = status
        f["fix_note"] = note
path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
left = sum(1 for line in lines if line.startswith("- [ ]"))
print(f"marked {len(ids)} as {status}; {left} left")
