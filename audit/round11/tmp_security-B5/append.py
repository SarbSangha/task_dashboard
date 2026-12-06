import json, sys
B = chr(92)
s = open(sys.argv[1], encoding='utf-8').read()
s = s.replace(B + 'n', '@@NL@@').replace(B + '"', chr(39)).replace(B, '/').replace('@@NL@@', B + 'n')
f = json.loads(s)
open('audit/round11/results/security-B5.jsonl', 'a', encoding='utf-8').write(json.dumps(f, ensure_ascii=False) + chr(10))
print('appended', f['id'])
