"""Round 11: apply verify/V*_verdicts.jsonl + V*_new.jsonl to findings_raw.json -> audit/round11/findings.json.

    python audit/round11/_apply_verdicts.py
"""
import collections
import glob
import json

R = "audit/round11/"
ORDER = ["critical", "high", "medium", "low", "info"]
fs = {f["id"]: f for f in json.load(open(R + "findings_raw.json", encoding="utf-8"))}
missing = set(fs)
for path in sorted(glob.glob(R + "verify/V*_verdicts.jsonl")):
    for line in open(path, encoding="utf-8"):
        if not line.strip():
            continue
        v = json.loads(line)
        f = fs.get(v["id"])
        if f is None:
            print("verdict for unknown id", v["id"])
            continue
        missing.discard(v["id"])
        f["status"] = "open"
        f["verification"] = {"by": path.replace("\\", "/").rsplit("/", 1)[-1].split("_")[0],
                             "verdict": v["verdict"], "reason": v.get("reason", "")}
        if v.get("severity") and v["severity"] != f.get("severity"):
            f["severity_before_verification"] = f.get("severity")
            f["severity"] = v["severity"]
        for k in ("confidence", "crash_risk"):
            if k in v and v[k] is not None:
                f[k] = v[k]
        if "prior_id" in v:
            f["prior_id"] = v["prior_id"] or None
        if v.get("fix_correction"):
            f["fix"] = (f.get("fix") or "") + " | Verifier: " + v["fix_correction"]
        if v["verdict"] == "dismissed":
            f["status"] = "dismissed"
            f["dismissed_reason"] = v.get("reason", "")
        elif v["verdict"] == "duplicate":
            f["status"] = "dismissed"
            f["duplicate_of"] = v.get("duplicate_of")
            f["dismissed_reason"] = f"duplicate of {v.get('duplicate_of')}: " + v.get("reason", "")
            keeper = fs.get(v.get("duplicate_of"))
            if keeper is not None:
                keeper.setdefault("locations", [])
                loc = f"{f.get('file')}:{f.get('line')}"
                if loc not in keeper["locations"]:
                    keeper["locations"].append(loc)
                keeper.setdefault("also_reported_as", []).append(f["id"])
for path in sorted(glob.glob(R + "verify/V*_new.jsonl")):
    for line in open(path, encoding="utf-8"):
        if line.strip():
            n = json.loads(line)
            n["source"] = "verifier"
            n["status"] = "open"
            n["verification"] = {"by": "verifier", "verdict": "confirmed", "reason": "found by the verifier itself"}
            fs[n["id"]] = n

out = sorted(fs.values(), key=lambda f: (f.get("status") == "dismissed", ORDER.index(f.get("severity", "info")), f["id"]))
json.dump(out, open(R + "findings.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
live = [f for f in out if f.get("status") != "dismissed"]
print("total", len(out), "| live", len(live), "| dismissed / duplicate", len(out) - len(live))
print("live by severity", {s: sum(1 for f in live if f.get("severity") == s) for s in ORDER})
print("live crash_risk", sum(1 for f in live if f.get("crash_risk")),
      "| new (no prior_id)", sum(1 for f in live if not f.get("prior_id")),
      "| regression / incomplete fix", sum(1 for f in live if f.get("prior_id")))
print("by area", dict(collections.Counter(f.get("layer") for f in live)))
if missing:
    print("NOT YET VERIFIED:", sorted(missing))
