# Cross-component pass: fold duplicate findings into one root finding (kept), mark the rest dismissed.
import json
F = "audit/findings.json"
d = json.load(open(F, encoding="utf-8")); by = {x["id"]: x for x in d}
MERGE = {  # keep: [duplicates]
 "SEC-003": ["SEC-024"], "SEC-014": ["LEAK-004"], "SEC-012": ["BUG-002"], "SEC-010": ["REL-001"],
 "SEC-008": ["SEC-019"], "SEC-015": ["SEC-011", "SEC-036", "SEC-037"], "ARCH-002": ["REL-002"],
 "ARCH-001": ["PERF-001"], "BUG-003": ["CHK-004"], "SEC-035": ["BUG-019"], "BUG-010": ["SEC-049"],
 "ARCH-003": ["REL-004"], "SEC-031": ["SEC-023", "SEC-032"], "SEC-034": ["SEC-039"],
}
SEV = ["critical", "high", "medium", "low", "info"]
for keep, dups in MERGE.items():
    k = by[keep]; locs = list(k.get("locations") or [])
    for dup in dups:
        x = by[dup]
        locs += [f"{x['file']}:{x.get('line')}"] + list(x.get("locations") or [])
        if SEV.index(x["severity"]) < SEV.index(k["severity"]): k["severity"] = x["severity"]
        if x.get("confidence") == "confirmed": k["confidence"] = "confirmed"
        k.setdefault("merged_from", []).append(f"{dup} ({x['source']}): {x['title']}")
        x["status"] = "dismissed"; x["dismissed_reason"] = f"Duplicate of {keep}; merged in the cross-component pass."
    seen = set(); k["locations"] = [l for l in locs if not (l in seen or seen.add(l)) and l != f"{k['file']}:{k.get('line')}"]
# lead finding from the dependency scan
d.append({"id": "MNT-006", "title": "Frontend dependencies with known advisories (axios, react-router-dom, vite toolchain)",
 "category": "maintainability", "severity": "low", "confidence": "confirmed", "component": "Deploy & Config", "layer": "infra",
 "file": "my-dashboard/package.json", "line": 1,
 "evidence": "npm audit (audit/raw/npm-audit__my-dashboard.json): 20 advisories (14 high, 5 moderate, 1 low). Direct: axios 1.0.0-1.19.0, react-router-dom 7.0.0-pre.0-7.14.1, vite <=6.4.3",
 "trigger": "npm audit in my-dashboard/. The high advisories are dev-server/build-time (vite, rollup, postcss, esbuild) or SSR/RSC-only (react-router turbo-stream); axios NO_PROXY SSRF and validateStatus prototype-pollution need server-side/Node use.",
 "impact": "No runtime exploit shown in this SPA; the dev server (npm run dev) is exposed to the esbuild/vite advisories on a developer machine. Keeping a known-vulnerable baseline hides real future advisories in the noise.",
 "fix": "cd my-dashboard && npm audit fix; then bump axios to the latest 1.x, react-router-dom to the latest 7.x and vite per npm audit's suggestion (vite major bump: run npm run build + the render smoke script).",
 "verify": "npm audit --omit=dev shows 0 high; npm run build and npm run lint pass.", "effort": "S", "exposure": "internal", "source": "lead"})
json.dump(d, open(F, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
open_ = [x for x in d if x.get("status") != "dismissed"]
print(f"total {len(d)}, open {len(open_)}, dismissed {len(d)-len(open_)}")
from collections import Counter; print(Counter(x["severity"] for x in open_))
