import json, sys
f = json.loads(sys.stdin.buffer.read().decode("utf-8"))
p = r"d:/Sarbjeet Singh/RMW EYE/bug fixed/task_dashboard/audit/round11/results/security-B1.jsonl"
open(p, "a", encoding="utf-8").write(json.dumps(f, ensure_ascii=False) + "\n")
print("ok", f["id"])
