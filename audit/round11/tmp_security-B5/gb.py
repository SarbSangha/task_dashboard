import ast, sys, glob
files = sys.argv[1:]
for f in files:
    tree = ast.parse(open(f, encoding='utf-8').read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'group_by':
            for arg in node.args:
                if isinstance(arg, ast.Call):
                    consts = [n for n in ast.walk(arg) if isinstance(n, ast.Constant) and isinstance(n.value, (str, int, float)) and not isinstance(n.value, bool)]
                    if True:
                        print(f, node.lineno, ast.unparse(arg)[:140])
