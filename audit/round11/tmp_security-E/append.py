import json, sys
PATH = r"d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard\audit\round11\results\security-E.jsonl"
f = json.load(sys.stdin)
open(PATH, 'a', encoding='utf-8').write(json.dumps(f, ensure_ascii=False) + '\n')
print('ok', f['id'])
