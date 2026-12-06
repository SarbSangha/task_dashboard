"""Round 10 (original-audit fixes): call BEFORE the first edit of a file.

    python audit/round10/snap.py <repo-relative path> [...]

Adds each path to audit/round9/rebuild_inputs/round9_changed_files.txt (so the patch
rebuild includes it) and, when the originals zip has no copy and no earlier patch
chunk exists, copies the current (untouched) file to audit/round10/baseline/<path>.
Never overwrites an existing baseline copy.
"""
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIST = ROOT / "audit" / "round9" / "rebuild_inputs" / "round9_changed_files.txt"
ZIP = ROOT / "audit" / "round9" / "rebuild_inputs" / "original_files.zip"
PRE = ROOT / "audit" / "round9" / "rebuild_inputs" / "my-fixes.before-round9.patch"
BASE = ROOT / "audit" / "round10" / "baseline"

listed = {line.strip().replace("\\", "/") for line in LIST.read_text(encoding="utf-8").splitlines() if line.strip()}
znames = set(zipfile.ZipFile(ZIP).namelist())
pre_text = PRE.read_text(encoding="utf-8")

for arg in sys.argv[1:]:
    rel = arg.replace("\\", "/").lstrip("./")
    src = ROOT / rel
    if not src.exists():
        print("MISSING", rel)
        continue
    in_zip = ("task_dashboard/" + rel) in znames
    in_pre = f"diff --git a/{rel} " in pre_text
    dest = BASE / rel
    if rel in listed and not in_zip and not in_pre:
        # Already in the patch list with no zip/patch original = created in round 9: its
        # original is EMPTY. A copy now would make the rebuild diff against the edited file.
        print(f"{'new in round 9 (no copy)':40} {rel}")
        continue
    # No zip copy -> keep the before-state here, ALSO when an earlier round changed the file
    # (in_pre): the rebuild reverses that earlier chunk onto this copy to find the original.
    # (Reversing onto the edited file instead silently drops this round's change.)
    if not in_zip and not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        note = "baseline copied"
    else:
        note = "zip/patch has original" if (in_zip or in_pre) else "baseline exists"
    if rel not in listed:
        with LIST.open("a", encoding="utf-8") as fh:
            fh.write(rel + "\n")
        listed.add(rel)
        note += ", added to list"
    print(f"{note:40} {rel}")
