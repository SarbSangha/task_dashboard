"""Round 11: build batches (round 9's + round-10 files + extension) and the known-findings list."""
import json
import pathlib

ROOT = pathlib.Path(".")
R9 = ROOT / "audit" / "round9" / "batches"
OUT = ROOT / "audit" / "round11"
(OUT / "batches").mkdir(parents=True, exist_ok=True)
(OUT / "results").mkdir(parents=True, exist_ok=True)

ADD = {  # batch -> component heading -> extra files (added in round 10)
    "B1": {"Auth & Sessions": ["backend/utils/db_counters.py", "backend/utils/login_hash.py", "backend/utils/safe_compare.py"],
           "File Upload & Storage": ["backend/utils/file_access.py"]},
    "B2": {"Messaging & Notifications": ["backend/utils/chat_forward.py", "backend/utils/chat_reactions.py",
                                         "backend/utils/chat_unread.py"]},
    "B3": {"IT Tools Vault & Extension Sessions": ["backend/utils/ticket_claims.py"],
           "Generation Records, AI Library & Data Export": ["backend/utils/xlsx_stream.py"]},
    "B4": {"Provider Capture APIs": ["backend/providers/normalize_retry.py", "backend/providers/owner_guard.py",
                                     "backend/providers/sync_cursor_common.py", "backend/utils/mirror_errors.py"]},
    "B6": {"App Core & Background Jobs": ["backend/utils/db_errors.py"],
           "Sheets & Sheet Activity": ["backend/scripts/sheet_activity_key.py"]},
    "F1": {"Frontend Shell & Shared UI": ["my-dashboard/src/components/common/AppErrorBoundary.jsx",
                                          "my-dashboard/src/utils/visiblePoll.js"]},
    "F2": {"Workspace Tools Launcher": [
        "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/UsageCharts.jsx",
        "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/toolSlug.js",
        "my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/usageHelpers.js"]},
}

for src in sorted(R9.glob("*.txt")):
    name = src.stem
    lines = src.read_text(encoding="utf-8").splitlines()
    out, current = [], None
    for line in lines:
        out.append(line)
        if line.startswith("## "):
            current = line[3:].split(" |")[0]
            for extra in ADD.get(name, {}).get(current, []):
                if (ROOT / extra).exists():
                    out.append(extra)
    (OUT / "batches" / src.name).write_text("\n".join(out) + "\n", encoding="utf-8")

EXT = "browser-extension/tool-hub-autologin-updater-test"
e1 = ["## Extension Core & Sync | layer=frontend | criticality=high",
      f"{EXT}/manifest.json", f"{EXT}/background-main.js", f"{EXT}/background-updater.js",
      f"{EXT}/content-dashboard.js", "",
      "## Cursor / Claude Code Extension | layer=frontend | criticality=medium",
      "cursor-extension/extension.js"] + sorted(p.as_posix() for p in (ROOT / "cursor-extension" / "lib").glob("*.js"))
e2 = ["## Extension Capture Scripts | layer=frontend | criticality=high"] + sorted(
    p.as_posix() for p in (ROOT / EXT).glob("background-*-capture.js")) + [
    f"{EXT}/content-kling.js", f"{EXT}/content-chatgpt-media-capture.js", f"{EXT}/content-suno-capture.js",
    f"{EXT}/content-kling-task-modal.js  (representative of the 11 near-identical content-*-task-modal.js)"]
(OUT / "batches" / "E1.txt").write_text("\n".join(e1) + "\n", encoding="utf-8")
(OUT / "batches" / "E2.txt").write_text("\n".join(e2) + "\n", encoding="utf-8")

rows = []
for path, label in (("audit/findings.json", "original"), ("audit/round9/findings.json", "round9")):
    data = json.loads((ROOT / path).read_text(encoding="utf-8"))
    for f in data if isinstance(data, list) else data["findings"]:
        rows.append(f"{f['id']} | {label} | {f.get('status') or 'open'} | {f.get('severity')} | "
                    f"{f.get('component')} | {f.get('file')}:{f.get('line')} | {(f.get('title') or '')[:140]}")
(OUT / "existing_findings_compact.txt").write_text(
    "# Every earlier finding: id | list | status | severity | component | file:line | title\n" + "\n".join(rows) + "\n",
    encoding="utf-8")
print(len(rows), "known findings;", sorted(p.name for p in (OUT / "batches").glob("*.txt")))
