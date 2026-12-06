"""Rebuild audit/fixes/my-fixes.patch: every audit fix, as one diff.

Base for each file: audit/baseline/files/<path> (snapshot taken before the first
edit), else the HEAD version for a tracked file, else empty (a new file).
Targets: the files already in the patch, every baseline snapshot, and the extra
paths given on the command line. Run from the repo root:
    python audit/_build_patch.py [new/or/edited/path ...]
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "audit" / "baseline" / "files"
OUT = ROOT / "audit" / "fixes" / "my-fixes.patch"
VARIANT = re.compile(r"\.(orig|round\d+)$")

targets = set()
if OUT.exists():
    targets |= set(re.findall(r"^\+\+\+ b/(.+)$", OUT.read_text(encoding="utf-8", errors="replace"), re.M))
targets |= {p.relative_to(BASE).as_posix() for p in BASE.rglob("*") if p.is_file() and not VARIANT.search(p.name)}
targets |= {a.replace("\\", "/") for a in sys.argv[1:]}

chunks = []
with tempfile.TemporaryDirectory() as tmp:
    for rel in sorted(targets):
        cur = ROOT / rel
        if not cur.exists():
            print("skip (missing now):", rel)
            continue
        base = Path(tmp) / rel
        base.parent.mkdir(parents=True, exist_ok=True)
        if (BASE / rel).exists():
            base.write_bytes((BASE / rel).read_bytes())
        else:
            shown = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=ROOT, capture_output=True)
            base.write_bytes(shown.stdout if shown.returncode == 0 else b"")
        diff = subprocess.run(["git", "diff", "--no-index", "--ignore-cr-at-eol", str(base), str(cur)],
                              cwd=ROOT, capture_output=True)
        text = diff.stdout.decode("utf-8", errors="replace")
        if not text.strip():
            continue
        # Readable headers: a/<path> b/<path>
        text = re.sub(r"^(diff --git |--- )\"?a/.*?(?=\s|$)", lambda m: m.group(1) + "a/" + rel, text, count=0, flags=re.M)
        text = re.sub(r"^diff --git a/\S+ \"?b/.*$", f"diff --git a/{rel} b/{rel}", text, flags=re.M)
        text = re.sub(r"^\+\+\+ \"?b/.*$", f"+++ b/{rel}", text, flags=re.M)
        chunks.append(text)
OUT.write_text("".join(chunks), encoding="utf-8", newline="\n")
print(f"{len(chunks)} files -> {OUT.relative_to(ROOT)}")
