"""Round 10, part 2: record the result for a ROUND 9 finding (audit/round9/findings.json).

    python audit/round10/mark9.py <ID> <fixed|accepted|dismissed|open> "<note>"

Appends "Round 10 (date): <note>" to fix_note and sets the status.
"""
import datetime
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATH = ROOT / "audit" / "round9" / "findings.json"

fid, status, note = sys.argv[1], sys.argv[2], sys.argv[3]
assert status in {"fixed", "accepted", "dismissed", "open"}, status
data = json.loads(PATH.read_text(encoding="utf-8"))
items = data if isinstance(data, list) else data["findings"]
hit = [x for x in items if x.get("id") == fid]
assert hit, f"{fid} not found"
for x in hit:
    x["status"] = status
    x["fix_note"] = ((x.get("fix_note") or "") + f" | Round 10 ({datetime.date.today().isoformat()}): {note}").strip(" |")
PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"{fid} -> {status}")
