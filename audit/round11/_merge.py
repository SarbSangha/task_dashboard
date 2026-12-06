"""Round 11: merge every results/*.jsonl into findings_raw.json and build the verifier inputs.

    python audit/round11/_merge.py

- repairs known slips: '/n' written instead of newlines (security-B5), wrong export path (security-B3)
- flags likely cross-agent duplicates (same file within 40 lines, or same prior_id) as hints for the verifier
- writes verify/V<n>_input.json batches grouped by area (backend auth/tasks, backend tools/capture,
  backend reports/core, frontend, extension + architecture) - about 30 findings each
"""
import json
import re
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
VERIFY = HERE / "verify"
VERIFY.mkdir(exist_ok=True)

FIXES = {
    "BUG-R11-B3-07": [("/api/rmw-data/kling", "/api/rmw-data/export/kling")],
}
# Corrections the architect reported after writing (the results file is append-only).
NOTES = {
    "REL-R11-A-03": "Author's correction: a report run killed mid-send is SKIPPED for that period (the schedule advances its next-run time before sending), not sent twice.",
    "ARCH-R11-05": "Author's correction: with the four example events the other reports total 1,100 credits (not 600); the Tools report's 180 is correct.",
}

findings, bad = [], []
for path in sorted(RESULTS.glob("*.jsonl")):
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            f = json.loads(line)
        except ValueError as exc:
            bad.append(f"{path.name}:{n}: {exc}")
            continue
        f["source"] = path.stem
        for key in ("evidence", "trigger", "impact", "fix", "verify"):
            if isinstance(f.get(key), str) and "/n" in f[key] and "\n" not in f[key]:
                f[key] = f[key].replace("/n", "\n")
        for old, new in FIXES.get(f.get("id"), []):
            for key in ("title", "evidence", "trigger", "impact", "fix", "verify"):
                if isinstance(f.get(key), str):
                    f[key] = f[key].replace(old, new)
        if f.get("id") in NOTES:
            f["author_note"] = NOTES[f["id"]]
        findings.append(f)

# Two agents on one batch (security-B3 / bug-B3) both numbered from 01, so six ids collide.
# Make every id unique by tagging the role: BUG-R11-B3-07 from bug-B3 -> BUG-R11-B3-07 (bug),
# the same id from security-B3 -> BUG-R11-B3-07s.
ids = [f["id"] for f in findings]
for f in findings:
    if ids.count(f["id"]) > 1 and f["source"].startswith("security-"):
        f["original_id"] = f["id"]
        f["id"] = f["id"] + "s"
ids = [f["id"] for f in findings]
dupe_ids = {i for i in ids if ids.count(i) > 1}
assert not dupe_ids, f"duplicate ids: {dupe_ids}"

# duplicate hints: same file & nearby line, or same prior_id
by_file = defaultdict(list)
for f in findings:
    by_file[(f.get("file") or "").replace("\\", "/")].append(f)
hints = defaultdict(set)
for group in by_file.values():
    for a in group:
        for b in group:
            if a is b or a["source"] == b["source"]:
                continue
            la, lb = int(a.get("line") or 0), int(b.get("line") or 0)
            if abs(la - lb) <= 40:
                hints[a["id"]].add(b["id"])
by_prior = defaultdict(list)
for f in findings:
    if f.get("prior_id"):
        by_prior[f["prior_id"]].append(f["id"])
for group in by_prior.values():
    for a in group:
        for b in group:
            if a != b:
                hints[a].add(b)
for f in findings:
    if hints.get(f["id"]):
        f["possible_duplicate_of"] = sorted(hints[f["id"]])

(HERE / "findings_raw.json").write_text(json.dumps(findings, indent=1, ensure_ascii=False), encoding="utf-8")

AREA = {
    "B1": "V1", "B2": "V1",
    "B3": "V2", "B4": "V2",
    "B5": "V3", "B6": "V3",
    "F1": "V4", "F2": "V4", "F3": "V4", "F4": "V5", "F5": "V5",
    "E": "V6", "architect": "V6",
}


def area_of(f):
    src = f["source"]
    key = src.split("-")[-1] if "-" in src else src
    return AREA.get(key, "V6")


batches = defaultdict(list)
for f in findings:
    batches[area_of(f)].append(f)
for name, items in sorted(batches.items()):
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    items.sort(key=lambda x: (order.get(x.get("severity"), 9), x["id"]))
    (VERIFY / f"{name}_input.json").write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
    print(name, len(items), {s: sum(1 for i in items if i.get("severity") == s) for s in order})

print(f"\n{len(findings)} findings from {len(list(RESULTS.glob('*.jsonl')))} files; {len(hints)} with duplicate hints")
for b in bad:
    print("BAD LINE:", b)
