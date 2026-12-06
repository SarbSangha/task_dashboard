import json, sys
d = {x["id"]: x for x in json.load(open("findings.json", encoding="utf-8"))}
for i in sys.argv[1:]:
    x = d[i]
    print(f"\n== {i} | {x['file']}:{x.get('line')} | locs={x.get('locations')}")
    print("E:", x["evidence"][:500])
    print("T:", x["trigger"][:300])
    print("F:", x["fix"][:450])
