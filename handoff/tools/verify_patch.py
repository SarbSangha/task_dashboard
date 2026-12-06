import pathlib, re, sys
root = pathlib.Path(sys.argv[1])
patch = (root / "audit/fixes/my-fixes.patch").read_text(encoding="utf-8")
sections = {re.match(r"diff --git a/(\S+)", c).group(1): c for c in re.split(r"(?m)^(?=diff --git )", patch) if c.startswith("diff --git")}
skip_dirs = {"venv", "venv_old_office_pc", "node_modules", "audit", ".claude", "dist", "__pycache__", "release-output"}
missing, checked = [], 0
for p in root.rglob("*"):
    if not p.is_file() or p.suffix not in {".py", ".js", ".jsx", ".json"} or any(part in skip_dirs for part in p.parts):
        continue
    text = p.read_text(encoding="utf-8", errors="ignore")
    if "round 10" not in text.lower():
        continue
    rel = p.relative_to(root).as_posix()
    checked += 1
    sec = sections.get(rel, "")
    added = "\n".join(l for l in sec.splitlines() if l.startswith("+"))
    if "round 10" not in added.lower():
        missing.append(rel)
print("files with round-10 changes:", checked)
print("missing from patch:", missing or "none")
