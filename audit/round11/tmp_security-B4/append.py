import json,sys
f=json.load(sys.stdin)
open(r'd:/Sarbjeet Singh/RMW EYE/bug fixed/task_dashboard/audit/round11/results/security-B4.jsonl','a',encoding='utf-8').write(json.dumps(f,ensure_ascii=False)+'\n')
print('ok',f['id'])
