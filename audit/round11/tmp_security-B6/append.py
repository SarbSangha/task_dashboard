import json, sys
p = sys.argv[1]
f = json.loads(open(p, encoding='utf-8').read(), strict=False)
open(r'd:/Sarbjeet Singh/RMW EYE/bug fixed/task_dashboard/audit/round11/results/security-B6.jsonl', 'a', encoding='utf-8').write(json.dumps(f, ensure_ascii=False) + '\n')
print('ok', f['id'])
