"""Round 9: apply verify/V*_verdicts.jsonl + V*_new.jsonl to findings_raw.json -> audit/round9/findings.json."""
import json, glob, collections
R = "audit/round9/"
fs = {f["id"]: f for f in json.load(open(R + "findings_raw.json", encoding="utf-8"))}
missing = set(fs)
for path in sorted(glob.glob(R + "verify/V*_verdicts.jsonl")):
    for line in open(path, encoding="utf-8"):
        if not line.strip():
            continue
        v = json.loads(line)
        f = fs.get(v["id"])
        if f is None:
            print("verdict for unknown id", v["id"]); continue
        missing.discard(v["id"])
        f["verification"] = {"by": path.rsplit("/", 1)[-1].split("_")[0], "verdict": v["verdict"], "reason": v.get("reason", "")}
        if v.get("severity") and v["severity"] != f["severity"]:
            f["severity_before_verification"] = f["severity"]; f["severity"] = v["severity"]
        for k in ("confidence", "crash_risk"):
            if k in v and v[k] is not None:
                f[k] = v[k]
        if "prior_id" in v:
            f["prior_id"] = v["prior_id"] or None
        if v.get("fix_correction"):
            f["fix"] = f.get("fix", "") + " | Verifier: " + v["fix_correction"]
        if v["verdict"] == "dismissed":
            f["status"] = "dismissed"; f["dismissed_reason"] = v.get("reason", "")
        elif v["verdict"] == "duplicate":
            f["status"] = "dismissed"; f["dismissed_reason"] = f"duplicate of {v.get('duplicate_of')}: " + v.get("reason", "")
            f["duplicate_of"] = v.get("duplicate_of")
# lead's root-cause merges recommended by the verifiers
MERGE = {
    "BUG-F3-05": ("BUG-F4-02", "same showPrompt(...) ?? '' root cause (Cancel/Esc still runs the action) - one root finding"),
    "SEC-B4-03": ("SEC-050", "already recorded as open SEC-050; these are extra locations (HeyGen, Higgsfield, Envato /sync/cursor)"),
}
for fid, (to, why) in MERGE.items():
    if fid in fs:
        fs[fid]["status"] = "dismissed"; fs[fid]["duplicate_of"] = to
        fs[fid]["dismissed_reason"] = f"duplicate of {to}: {why}"
        if to in fs:
            fs[to].setdefault("locations", []).extend([f"{fs[fid]['file']}:{fs[fid].get('line')}"] + fs[fid].get("locations", []))
for path in sorted(glob.glob(R + "verify/V*_new.jsonl")):
    for line in open(path, encoding="utf-8"):
        if line.strip():
            n = json.loads(line); n["source"] = "verifier"
            if n.get("file", "").startswith("backend/main.py"):
                n["component"], n["layer"] = "App Core & Background Jobs", "backend"
            fs[n["id"]] = n
out = sorted(fs.values(), key=lambda f: (f.get("status") == "dismissed", ["critical","high","medium","low","info"].index(f["severity"]), f["id"]))
json.dump(out, open(R + "findings.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
live = [f for f in out if f.get("status") != "dismissed"]
print("total", len(out), "live", len(live), "dismissed/duplicate", len(out) - len(live))
print("live by severity", dict(collections.Counter(f["severity"] for f in live)))
print("live crash_risk", sum(1 for f in live if f.get("crash_risk")), "| new (no prior_id)", sum(1 for f in live if not f.get("prior_id")), "| extends earlier", sum(1 for f in live if f.get("prior_id")))
print("not yet verified:", sorted(missing))
