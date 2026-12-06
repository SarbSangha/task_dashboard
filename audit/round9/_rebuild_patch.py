"""Rebuild audit/fixes/my-fixes.patch = pre-round-9 patch + every round-9 changed file,
each diffed against its ORIGINAL (pre-round-1) version:
  * pre-round-9 chunk is a new file  -> original is empty
  * pre-round-9 chunk modifies it    -> original = reverse-apply(chunk) on the zip copy (zip = state after round 8)
  * no pre-round-9 chunk             -> original = zip copy (or empty if the file is new in round 9)
No baselines involved, so a baseline first made in round 9 can't drop earlier-round chunks."""
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # the task_dashboard folder (portable - works on any PC)
INPUTS = ROOT / "audit" / "round9" / "rebuild_inputs"
PRE = INPUTS / "my-fixes.before-round9.patch"
# Round-8 copies of every round-9 file, cut from the PC-move zip "task_dashboard (4) (2).zip".
ZIP = INPUTS / "original_files.zip"
OUT = Path(sys.argv[1])
lists = sys.argv[2:] or [str(INPUTS / "round9_changed_files.txt")]


def split(t):
    out = {}
    for c in re.split(r"(?m)^(?=diff --git )", t):
        m = re.match(r"diff --git a/(\S+)", c)
        if m:
            out[m.group(1)] = c
    return out


def diff(base_bytes, rel):
    with tempfile.TemporaryDirectory() as tmp:
        b = Path(tmp) / "base"
        b.write_bytes(base_bytes)
        t = subprocess.run(["git", "diff", "--no-index", "--ignore-cr-at-eol", str(b), str(ROOT / rel)],
                           capture_output=True).stdout.decode("utf-8", "replace")
    t = re.sub(r"^(diff --git |--- )\"?a/.*?(?=\s|$)", lambda m: m.group(1) + "a/" + rel, t, flags=re.M)
    t = re.sub(r"^diff --git a/\S+ \"?b/.*$", f"diff --git a/{rel} b/{rel}", t, flags=re.M)
    return re.sub(r"^\+\+\+ \"?b/.*$", f"+++ b/{rel}", t, flags=re.M)


import datetime as _dt
_CUT = _dt.datetime(2026, 11, 28).timestamp()


def norm(data: bytes) -> bytes:
    return b"\n".join(line.rstrip() for line in data.replace(b"\r\n", b"\n").split(b"\n"))


def old_baseline(rel):
    b = ROOT / "audit" / "baseline" / "files" / rel
    return b if b.exists() and b.stat().st_mtime < _CUT else None


pre = split(PRE.read_text(encoding="utf-8"))
patch = dict(pre)
zf = zipfile.ZipFile(ZIP)
znames = set(zf.namelist())
changed = []
for lst in lists:
    for line in open(lst, encoding="utf-8"):
        rel = line.strip().replace("\\", "/")
        if rel and not rel.startswith("[") and rel not in changed:
            changed.append(rel)

report = []
for rel in changed:
    zname = "task_dashboard/" + rel
    chunk = pre.get(rel)
    if not (ROOT / rel).exists():
        report.append(("MISSING", rel))
        continue
    if chunk and ("@@ -0,0 " in chunk or "new file mode" in chunk):
        base, how = b"", "new (earlier round)"
    elif chunk and zname not in znames:
        # Round 10: a file changed in rounds 1-8 with no zip copy, edited again now. Its
        # original = the earlier chunk reversed onto the CURRENT file (works when the new
        # edits don't overlap the old hunks; otherwise reported and the old chunk is kept).
        # A round-10 "before" copy (audit/round10/baseline) is used first when present -
        # needed where the new edit sits next to an old hunk (models_new.py).
        r10 = ROOT / "audit" / "round10" / "baseline" / rel
        source = r10 if r10.exists() else ROOT / rel
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / rel
            work.parent.mkdir(parents=True, exist_ok=True)
            work.write_bytes(source.read_bytes())
            (Path(tmp) / "c.patch").write_text(chunk, encoding="utf-8")
            r = subprocess.run(["git", "apply", "-R", "--ignore-whitespace", "c.patch"], cwd=tmp, capture_output=True, text=True)
            if r.returncode != 0:
                report.append(("NO ZIP COPY (old chunk kept)", rel + " " + r.stderr.strip()[:200]))
                continue
            base = work.read_bytes()
            how = "original via reverse on round10 baseline" if r10.exists() else "original via reverse on current"
    elif chunk:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / rel
            work.parent.mkdir(parents=True, exist_ok=True)
            work.write_bytes(zf.read(zname))
            (Path(tmp) / "c.patch").write_text(chunk, encoding="utf-8")
            r = subprocess.run(["git", "apply", "-R", "--ignore-whitespace", "c.patch"], cwd=tmp, capture_output=True, text=True)
            if r.returncode != 0:
                if old_baseline(rel):
                    base, how = old_baseline(rel).read_bytes(), "original = old baseline"
                else:
                    report.append(("REVERSE FAILED", rel + " " + r.stderr.strip()[:200]))
                    continue
            else:
                base, how = work.read_bytes(), "original via reverse"
                ob = old_baseline(rel)
                if ob and norm(ob.read_bytes()) != norm(base):
                    how = "MISMATCH vs baseline"
    elif zname in znames:
        base, how = zf.read(zname), "original = zip"
    elif (ROOT / "audit" / "round10" / "baseline" / rel).exists():
        # Original-audit round (2026-11-30): files first edited then, copied before the edit.
        base, how = (ROOT / "audit" / "round10" / "baseline" / rel).read_bytes(), "original = round10 baseline"
    else:
        base, how = b"", "new (round 9)"
    d = diff(base, rel)
    if d.strip():
        patch[rel] = d
    else:
        patch.pop(rel, None)
    report.append((how, rel))

OUT.write_text("".join(patch[k] for k in sorted(patch)), encoding="utf-8", newline="\n")
for how, rel in report:
    print(f"{how:22} {rel}")
print(len(patch), "files in patch;", len(changed), "round-9 files")
