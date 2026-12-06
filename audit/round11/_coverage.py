"""Round 11: list changed code files that no round-9 batch covers, and the batch components."""
import pathlib
import re

root = pathlib.Path(".")
batched = set()
for b in pathlib.Path("audit/round9/batches").glob("*.txt"):
    for line in b.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("##"):
            batched.add(line.strip())
changed = [l.strip().replace(chr(92), "/") for l in open("audit/round9/rebuild_inputs/round9_changed_files.txt", encoding="utf-8") if l.strip()]
skip = re.compile(r"(^|/)tests?/|\.test\.|_smoke|\.md$|\.json$|\.txt$|^audit/|\.patch$|^handoff/")
missing = [c for c in changed if c not in batched and (root / c).exists() and not skip.search(c)
           and c.startswith(("backend/", "my-dashboard/"))]
print(len(changed), "changed;", len(missing), "not in any batch:")
print("\n".join(sorted(missing)))
for b in sorted(pathlib.Path("audit/round9/batches").glob("*.txt")):
    print(b.name, [l[3:].split(" |")[0] for l in b.read_text(encoding="utf-8").splitlines() if l.startswith("## ")])
