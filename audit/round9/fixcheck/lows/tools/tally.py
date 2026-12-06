import collections
import glob
import json
import re

import os
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # audit/round9/fixcheck/lows
c = collections.Counter()
bad = []
rows = []
for f in sorted(glob.glob(BASE + r"\result_*.jsonl")):
    for n, line in enumerate(open(f, encoding="utf-8")):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            d = json.loads(re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", line))
            print("repaired escape in", f.split("\\")[-1], "line", n + 1)
        c[d["verdict"]] += 1
        rows.append(d)
        if d["verdict"] != "fixed":
            bad.append((d["id"], d["verdict"]))
print(dict(c), sum(c.values()))
print(bad)
json.dump(rows, open(BASE + r"\all_results.json", "w", encoding="utf-8"), indent=1)
