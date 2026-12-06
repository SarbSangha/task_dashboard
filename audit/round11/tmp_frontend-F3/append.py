import json,sys
f=json.load(sys.stdin)
p=r'd:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard\audit\round11\results\frontend-F3.jsonl'
open(p,'a',encoding='utf-8').write(json.dumps(f, ensure_ascii=False)+'\n')
print('ok', f['id'])
