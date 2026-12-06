# Wraps EVERY dynamic JSX href={...} and <iframe src={...}> in my-dashboard/src with safeHref(...)
# (brace/string/template aware), adds the import, backs files up first. Re-runnable.
import os, re, shutil, sys
SRC = "my-dashboard/src"
BACKUP = "audit/baseline/files"
SAFE_START = re.compile(r"""^\s*(safeHref\(|undefined\s*$|['"](/|#|https?://|mailto:|tel:)|`(/|#|https?://|mailto:|tel:))""")

def match_brace(text, i):
    """text[i] == '{'; return index of the matching '}' (JS-aware)."""
    stack = ["{"]; j = i + 1
    while j < len(text) and stack:
        c = text[j]; top = stack[-1]
        if top in "'\"":
            if c == "\\": j += 2; continue
            if c == top: stack.pop()
        elif top == "`":
            if c == "\\": j += 2; continue
            if c == "`": stack.pop()
            elif text.startswith("${", j): stack.append("${"); j += 2; continue
        else:  # inside braces / ${ }
            if c in "'\"`": stack.append(c)
            elif c == "{": stack.append("{")
            elif c == "}": stack.pop()
            elif c == "/" and text.startswith("//", j):
                j = text.find("\n", j); j = len(text) if j < 0 else j; continue
        j += 1
    return j - 1 if not stack else -1

def iframe_src_positions(text):
    for m in re.finditer(r"<iframe\b", text):
        end = text.find(">", m.end())
        seg_start = m.end()
        for a in re.finditer(r"\ssrc=\{", text[seg_start:end if end > 0 else len(text)]):
            yield seg_start + a.end() - 1

total, files = 0, []
for root, _, names in os.walk(SRC):
    for name in names:
        if not name.endswith((".jsx", ".js")) or name == "safeUrl.js":
            continue
        path = os.path.join(root, name).replace("\\", "/")
        text = open(path, encoding="utf-8", newline="").read()
        starts = [m.end() - 1 for m in re.finditer(r"(?<=[\s{(])href=\{", text)] + list(iframe_src_positions(text))
        edits = []
        for s in sorted(set(starts)):
            e = match_brace(text, s)
            if e < 0:
                print("UNBALANCED", path, text.count("\n", 0, s) + 1); sys.exit(1)
            expr = text[s + 1:e]
            if SAFE_START.match(expr):
                continue
            edits.append((s + 1, e, expr))
        if not edits:
            continue
        for s, e, expr in reversed(edits):
            text = text[:s] + f"safeHref({expr.strip()})" + text[e:]
            print(f"{path}:{text.count(chr(10), 0, s) + 1}: {re.sub(r'\s+', ' ', expr.strip())[:80]}")
        if "utils/safeUrl" not in text:
            rel = os.path.relpath(os.path.join(SRC, "utils"), os.path.dirname(path)).replace("\\", "/")
            rel = rel if rel.startswith(".") else "./" + rel
            imports = [m.end() for m in re.finditer(r"^import[\s\S]*?from\s+['\"][^'\"]+['\"];?[ \t]*$", text, re.M)]
            nl = "\r\n" if "\r\n" in text else "\n"
            at = imports[-1] if imports else 0
            text = text[:at] + (nl if imports else "") + f"import {{ safeHref }} from '{rel}/safeUrl';" + ("" if imports else nl) + text[at:]
        dst = os.path.join(BACKUP, path)
        if not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True); shutil.copy2(path, dst)
        open(path, "w", encoding="utf-8", newline="").write(text)
        total += len(edits); files.append(path)
print(f"\nwrapped {total} sinks in {len(files)} files")
