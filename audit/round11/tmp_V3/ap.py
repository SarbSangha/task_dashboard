import json,sys
p=r'd:/Sarbjeet Singh/RMW EYE/bug fixed/task_dashboard/audit/round11/verify/'+sys.argv[1]
for line in sys.stdin.read().strip().splitlines():
    if line.strip():
        o=json.loads(line)
        open(p,'a',encoding='utf-8').write(json.dumps(o,ensure_ascii=False)+'\n')
        print('ok',o.get('id'))
