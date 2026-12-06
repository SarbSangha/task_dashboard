# Merge audit/raw/agent-*.json + audit/raw/lead-findings.json into audit/findings.json.
# Renumbers ids per prefix (SEC-001...), keeps the reviewer id in "source_id", and flags likely
# duplicates (same file + nearby line + same category) for manual review instead of silently dropping them.
import glob, json, re, sys
from collections import defaultdict

SEV = ["critical", "high", "medium", "low", "info"]
items, problems = [], []
for path in sorted(glob.glob("audit/raw/agent-*.json")) + glob.glob("audit/raw/lead-findings.json"):
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        problems.append(f"{path}: unreadable ({e})"); continue
    if isinstance(data, dict):
        data = data.get("findings") or data.get("new_findings") or []
    for x in data:
        if isinstance(x, dict):
            x["source"] = path.split("agent-")[-1].replace(".json", "") if "agent-" in path else "lead"
            items.append(x)

def norm_file(f):
    return (f or "").replace("\\", "/").lstrip("./")

for x in items:
    x["file"] = norm_file(x.get("file"))
    if isinstance(x.get("line"), str) and x["line"].isdigit():
        x["line"] = int(x["line"])

# duplicate detection
groups = defaultdict(list)
for x in items:
    groups[(x["file"], x.get("category"))].append(x)
dups = []
for key, xs in groups.items():
    xs.sort(key=lambda z: z.get("line") or 0)
    for a, b in zip(xs, xs[1:]):
        if isinstance(a.get("line"), int) and isinstance(b.get("line"), int) and abs(a["line"] - b["line"]) <= 15:
            dups.append((a.get("id"), a["source"], b.get("id"), b["source"], key[0], a.get("line"), b.get("line")))

items.sort(key=lambda x: (SEV.index(x["severity"]) if x.get("severity") in SEV else 9, x.get("component", ""), x["file"]))
counters = defaultdict(int)
for x in items:
    m = re.match(r"([A-Z]+)", str(x.get("id", "")))
    prefix = m.group(1) if m else "MNT"
    counters[prefix] += 1
    x["source_id"] = x.get("id")
    x["id"] = f"{prefix}-{counters[prefix]:03d}"

json.dump(items, open("audit/findings.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
print(f"merged {len(items)} findings from {len(set(x['source'] for x in items))} sources -> audit/findings.json")
for p in problems: print("PROBLEM:", p)
print(f"possible duplicates ({len(dups)}):")
idmap = {(x["source_id"], x["source"]): x["id"] for x in items}
for a, sa, b, sb, f, la, lb in dups:
    print(f"  {idmap.get((a, sa))} [{sa}] ~ {idmap.get((b, sb))} [{sb}]  {f}:{la}/{lb}")
