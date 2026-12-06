# Apply adversarial-verifier verdicts (audit/raw/verify-*.json) to audit/findings.json.
import glob, json, re
from collections import Counter, defaultdict

F = "audit/findings.json"
d = json.load(open(F, encoding="utf-8"))
by = {x["id"]: x for x in d}
SEV = ["critical", "high", "medium", "low", "info"]
CONF = {"confirmed", "likely", "possible"}
counts, unknown, new = Counter(), [], []

for path in sorted(glob.glob("audit/raw/verify-*.json")):
    data = json.load(open(path, encoding="utf-8"))
    tag = path.split("verify-")[-1].replace(".json", "")
    for v in data.get("verifications", []):
        x = by.get(v.get("id"))
        if not x:
            unknown.append(v.get("id")); continue
        verdict = (v.get("verdict") or "").lower()
        counts[verdict] += 1
        x["verification"] = {"by": f"verifier-{tag}", "verdict": verdict, "reason": v.get("reason")}
        if verdict == "dismissed":
            x["status"] = "dismissed"; x["dismissed_reason"] = f"Adversarial verifier: {v.get('reason')}"
            continue
        ns, nc = v.get("new_severity"), v.get("new_confidence")
        if ns in SEV and ns != x["severity"]:
            x["severity_before_verification"] = x["severity"]; x["severity"] = ns
        if nc in CONF:
            x["confidence"] = nc
        fc = v.get("fix_correction")
        if fc and str(fc).lower() not in ("null", "none", ""):
            x["fix"] = f"{x['fix']}\n\nCorrection from verification: {fc}"
    for n in data.get("new_findings", []):
        n["source"] = f"verifier-{tag}"
        new.append(n)

# number new findings into the main sequences
maxn = defaultdict(int)
for x in d:
    m = re.match(r"([A-Z]+)-(\d+)$", x["id"])
    if m: maxn[m.group(1)] = max(maxn[m.group(1)], int(m.group(2)))
for n in new:
    m = re.match(r"(?:NEW-V\d-)?([A-Z]+)?", str(n.get("id", "")))
    cat = n.get("category", "")
    prefix = {"security": "SEC", "leak-secret": "LEAK", "leak-resource": "LEAK", "bug": "BUG", "performance": "PERF",
              "scalability": "CHK", "reliability": "REL", "architecture": "ARCH", "maintainability": "MNT"}.get(cat, "BUG")
    maxn[prefix] += 1
    n["source_id"] = n.get("id"); n["id"] = f"{prefix}-{maxn[prefix]:03d}"
    if isinstance(n.get("line"), str) and n["line"].isdigit(): n["line"] = int(n["line"])
    n["file"] = (n.get("file") or "").replace("\\", "/").lstrip("./")
    d.append(n)

json.dump(d, open(F, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
open_ = [x for x in d if x.get("status") != "dismissed"]
print("verdicts:", dict(counts), "| unknown ids:", unknown)
print("new findings:", [(n["id"], n.get("severity"), n.get("title", "")[:70]) for n in new])
print("open by severity:", Counter(x["severity"] for x in open_))
