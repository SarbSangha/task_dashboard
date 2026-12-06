"""Round 9: update audit/fixes/my-fixes.patch for the files changed in round 9 only (no git in this copy)."""
import re, subprocess, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "audit" / "baseline" / "files"
OUT = ROOT / "audit" / "fixes" / "my-fixes.patch"
changed = [l.strip() for l in open(sys.argv[1], encoding="utf-8") if l.strip() and not l.startswith("[")]

def split(t):
    out = {}
    for c in re.split(r"(?m)^(?=diff --git )", t):
        m = re.match(r"diff --git a/(\S+)", c)
        if m: out[m.group(1)] = c
    return out

old = split(OUT.read_text(encoding="utf-8"))
def diff(base_bytes, rel):
    with tempfile.TemporaryDirectory() as tmp:
        b = Path(tmp) / "base"; b.write_bytes(base_bytes)
        t = subprocess.run(["git", "diff", "--no-index", "--ignore-cr-at-eol", str(b), str(ROOT / rel)], capture_output=True).stdout.decode("utf-8", "replace")
    t = re.sub(r"^(diff --git |--- )\"?a/.*?(?=\s|$)", lambda m: m.group(1) + "a/" + rel, t, flags=re.M)
    t = re.sub(r"^diff --git a/\S+ \"?b/.*$", f"diff --git a/{rel} b/{rel}", t, flags=re.M)
    return re.sub(r"^\+\+\+ \"?b/.*$", f"+++ b/{rel}", t, flags=re.M)

report = []
for rel in changed:
    base = BASE / rel
    if base.exists():
        old[rel] = diff(base.read_bytes(), rel); report.append(("baseline", rel))
    elif rel not in old or "@@ -0,0 " in old[rel]:
        old[rel] = diff(b"", rel); report.append(("new file", rel))
    else:
        # tracked file without a baseline: rebuild its HEAD version by reverse-applying the old chunk
        pre = BASE / (rel.replace("backend/tests/", "backend/tests_") + ".round9")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / rel; work.parent.mkdir(parents=True, exist_ok=True)
            work.write_bytes(pre.read_bytes())
            (Path(tmp) / "c.patch").write_text(old[rel], encoding="utf-8")
            r = subprocess.run(["git", "apply", "-R", "--unsafe-paths", "--directory=.", "c.patch"], cwd=tmp, capture_output=True, text=True)
            if r.returncode != 0:
                print("REVERSE FAILED", rel, r.stderr); continue
            old[rel] = diff(work.read_bytes(), rel); report.append(("rebuilt HEAD", rel))
OUT.write_text("".join(old[k] for k in sorted(old)), encoding="utf-8", newline="\n")
for kind, rel in report: print(f"{kind:13} {rel}")
print(len(old), "files in patch")
