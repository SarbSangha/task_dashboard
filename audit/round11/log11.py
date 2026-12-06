"""Append Round 11 part 2 lines to audit/FIX_LOG.md.  python audit/round11/log11.py "ID (sev) DONE - note" ..."""
import datetime
import pathlib
import sys

p = pathlib.Path("audit/FIX_LOG.md")
s = p.read_text(encoding="utf-8").rstrip("\n")
head = "## Round 11, part 2 - backend findings one by one"
if head not in s:
    s += ("\n\n" + head + " (user, 2026-12-02: 'fix the issues in the backend one by one ... fix the issue completely')\n"
          "Order: mediums first, by component. Test: backend/tests/round11_fixes_smoke.py (before # @@NEXT@@). Status: "
          "audit/round11/findings.json via audit/round11/mark11.py.")
today = datetime.date.today().isoformat()
for line in sys.argv[1:]:
    s += f"\n- {today} {line}"
p.write_text(s + "\n", encoding="utf-8")
print("logged", len(sys.argv) - 1)
