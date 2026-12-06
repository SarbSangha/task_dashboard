import json,sys
p=r"d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard\audit\round11\results\frontend-F4.jsonl"
f=json.load(sys.stdin)
open(p,'a',encoding='utf-8').write(json.dumps(f,ensure_ascii=False)+'\n')
print("ok",f["id"])
