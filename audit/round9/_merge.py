"""Round 9: merge results/*.jsonl -> findings_raw.json (dedupe by id, validate). Read-only on source."""
import json, glob, collections
R = "audit/round9/"
comps = {c["component"]: c["layer"] for c in json.load(open(R + "inventory.json", encoding="utf-8"))}
prior = {f["id"]: f for f in json.load(open("audit/findings.json", encoding="utf-8"))}
by_id, problems = {}, []
for path in sorted(glob.glob(R + "results/*.jsonl")):
    for n, line in enumerate(open(path, encoding="utf-8"), 1):
        if not line.strip():
            continue
        try:
            f = json.loads(line)
        except json.JSONDecodeError as e:
            problems.append(f"{path}:{n} bad json {e}"); continue
        f.setdefault("source", path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1].replace(".jsonl", ""))
        old = by_id.get(f["id"])
        # keep the richest copy of a duplicated id (stray lines written to another agent's file)
        if old is None or len(json.dumps(f)) > len(json.dumps(old)):
            by_id[f["id"]] = f
# merge notes from the agents
DROP = {"BUG-F2-03": "duplicate of open BUG-027 (launch-history refresh not aborted)"}
by_id.pop("BUG-F2-03", None)
if "PERF-F2-01" in by_id:
    by_id["PERF-F2-01"]["prior_id"] = "PERF-010"
for f in by_id.values():
    if f.get("component") not in comps:
        problems.append(f"{f['id']}: unknown component {f.get('component')!r}")
    elif comps[f["component"]] != f.get("layer"):
        problems.append(f"{f['id']}: layer {f.get('layer')} != {comps[f['component']]}")
    p = f.get("prior_id")
    if p:
        for pid in [x.strip() for x in str(p).replace("/", ",").split(",") if x.strip()]:
            if pid not in prior:
                problems.append(f"{f['id']}: prior_id {pid} not in audit/findings.json")
    for k in ("file", "line", "evidence", "trigger", "severity", "confidence", "effort", "exposure"):
        if f.get(k) in (None, ""):
            problems.append(f"{f['id']}: missing {k}")
out = sorted(by_id.values(), key=lambda f: (["critical","high","medium","low","info"].index(f["severity"]), f["id"]))
json.dump(out, open(R + "findings_raw.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
c = collections.Counter(f["severity"] for f in out)
print(len(out), "findings", dict(c), "crash_risk:", sum(1 for f in out if f.get("crash_risk")),
      "with prior_id:", sum(1 for f in out if f.get("prior_id")))
print("dropped:", DROP)
print("problems:", len(problems)); print("\n".join(problems[:40]))
