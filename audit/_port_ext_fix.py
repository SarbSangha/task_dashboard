# Ports the SEC-001 edits from the current extension to the older tool-hub-autologin copy:
# every changed hunk (old text -> new text, with 3 lines of context) is applied only if the
# old text occurs exactly once in the target file.
import difflib, sys
BASE = "audit/baseline/files/browser-extension/tool-hub-autologin-updater-test/"
NEW = "browser-extension/tool-hub-autologin-updater-test/"
OLD = "browser-extension/tool-hub-autologin/"
CTX = 3
ok = True
for name in sys.argv[1:]:
    a = open(BASE + name, encoding="utf-8").read().splitlines(keepends=True)
    b = open(NEW + name, encoding="utf-8").read().splitlines(keepends=True)
    target = open(OLD + name, encoding="utf-8").read()
    applied = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        pre = a[max(0, i1 - CTX):i1]; post = a[i2:i2 + CTX]
        old_chunk = "".join(pre + a[i1:i2] + post); new_chunk = "".join(pre + b[j1:j2] + post)
        count = target.count(old_chunk)
        if count != 1:
            ok = False
            print(f"  SKIPPED in {name} (found {count}x): {''.join(a[i1:i2])[:90]!r}")
            continue
        target = target.replace(old_chunk, new_chunk, 1); applied += 1
    open(OLD + name, "w", encoding="utf-8", newline="").write(target)
    print(f"{name}: {applied} change(s) applied")
sys.exit(0 if ok else 1)
