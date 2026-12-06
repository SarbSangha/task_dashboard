"""Round 11 fixes: mark findings fixed (or dismissed / accepted) in audit/round11/findings.json.

    python audit/round11/mark11.py fixed  ID "fix note" [test path]
    python audit/round11/mark11.py dismissed ID "reason"
    python audit/round11/mark11.py list [component substring]     # open backend items
"""
import datetime
import json
import sys

PATH = "audit/round11/findings.json"
fs = json.load(open(PATH, encoding="utf-8"))
by_id = {f["id"]: f for f in fs}
cmd = sys.argv[1]
if cmd == "list":
    want = (sys.argv[2] if len(sys.argv) > 2 else "").lower()
    rows = [f for f in fs if f.get("status") == "open" and f.get("layer") in ("backend", "infra")
            and want in (f.get("component") or "").lower()]
    for f in sorted(rows, key=lambda f: (f["severity"] != "medium", f["component"], f["id"])):
        print(f"{f['id']:16} {f['severity']:7} {f['component'][:34]:34} {f['title'][:110]}")
    print(len(rows), "open")
    sys.exit(0)
fid, note = sys.argv[2], sys.argv[3]
f = by_id[fid]
assert f.get("status") == "open", (fid, f.get("status"))
f["status"] = cmd
f["fixed_on" if cmd == "fixed" else "closed_on"] = datetime.date.today().isoformat()
f["fix_note" if cmd == "fixed" else "dismissed_reason"] = note
if len(sys.argv) > 4:
    f["test"] = sys.argv[4]
json.dump(fs, open(PATH, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
print(cmd, fid)
