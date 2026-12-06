"""Re-verification of every FIXED finding, saved to disk as it happens.

  python audit/_fix_verify.py setup    # (once) writes audit/fix-verify/batches/*.json + STATUS.md
  python audit/_fix_verify.py report   # any time, even mid-run: merges results/*.jsonl -> REPORT.md + STATUS.md

Each verifier agent appends one JSON line per finding to results/batch-XX.jsonl the moment it
finishes that finding, so nothing is lost if the session stops. To resume: run `report`, then
re-run an agent only for the IDs STATUS.md lists as not done (the prompt is in STATUS.md).
"""
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "audit" / "fix-verify"
BATCHES = DIR / "batches"
RESULTS = DIR / "results"

GROUPS = {
    "01-tasks-a": ["Tasks API"],
    "02-tasks-b": ["Tasks API"],
    "03-auth": ["Auth & Sessions", "Frontend Auth & API Client"],
    "04-core-infra": ["App Core & Background Jobs", "Data Layer & Migrations", "Deploy & Config"],
    "05-files-reports": ["File Upload & Storage", "Upload / R2 storage", "Reports & Credit Reports",
                         "Credit report / Reports (generation outputs)"],
    "06-tools-capture-ext": ["IT Tools Vault & Extension Sessions", "Provider Capture APIs",
                             "Extension Background & Credentials", "Edge Worker"],
    "07-messaging-frontend": ["Messaging & Notifications", "Realtime, Push & Activity Hooks", "Messaging UI",
                              "Workspace Tools Launcher", "Frontend Shell & Shared UI"],
    "08-ui-misc": None,  # everything else
}

VERDICTS = ["fixed", "partially_fixed", "not_fixed", "regression"]


def load_findings():
    return json.loads((ROOT / "audit" / "findings.json").read_text(encoding="utf-8"))


def setup():
    fixed = [f for f in load_findings() if f.get("status") == "fixed"]
    BATCHES.mkdir(parents=True, exist_ok=True)
    RESULTS.mkdir(parents=True, exist_ok=True)
    taken = set()
    tasks = sorted([f for f in fixed if f["component"] == "Tasks API"], key=lambda f: f["id"])
    half = (len(tasks) + 1) // 2
    plan = {}
    for name, comps in GROUPS.items():
        if name == "01-tasks-a":
            rows = tasks[:half]
        elif name == "02-tasks-b":
            rows = tasks[half:]
        elif comps is None:
            rows = [f for f in fixed if f["id"] not in taken]
        else:
            rows = [f for f in fixed if f["component"] in comps]
        rows = [f for f in rows if f["id"] not in taken]
        taken |= {f["id"] for f in rows}
        keep = ("id", "severity", "category", "component", "title", "file", "line", "locations",
                "evidence", "trigger", "impact", "fix", "fix_note")
        (BATCHES / f"batch-{name}.json").write_text(
            json.dumps([{k: f.get(k) for k in keep} for f in rows], indent=2, ensure_ascii=False), encoding="utf-8")
        plan[name] = [f["id"] for f in rows]
    assert len(taken) == len(fixed), (len(taken), len(fixed))
    (DIR / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    report()
    print(f"{len(fixed)} fixed findings in {len(plan)} batches -> {DIR.relative_to(ROOT)}")


def read_results():
    entries, new_issues, done_batches = {}, [], set()
    for path in sorted(RESULTS.glob("batch-*.jsonl")):
        batch = path.stem.replace("batch-", "")
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                try:  # an agent wrote a bad escape such as \* - keep the line, repair the backslash
                    row = json.loads(re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', line))
                except json.JSONDecodeError:
                    continue  # a line cut off mid-write when a session stopped
            kind = row.get("type", "verdict")
            if kind == "verdict" and row.get("id"):
                row["batch"] = batch
                entries[row["id"]] = row  # last one wins (a resumed run can re-check)
            elif kind == "new_issue":
                row["batch"] = batch
                new_issues.append(row)
            elif kind == "batch_done":
                done_batches.add(batch)
    return entries, new_issues, done_batches


def cell(text, limit=400):
    text = " ".join(str(text or "").split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def report():
    plan = json.loads((DIR / "plan.json").read_text(encoding="utf-8"))
    by_id = {f["id"]: f for f in load_findings()}
    entries, new_issues, done_batches = read_results()
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    total = sum(len(v) for v in plan.values())

    # STATUS.md - what is done, what to resume
    st = [f"# Fix re-verification - status\n\n_Updated {now}. Rebuild: `python audit/_fix_verify.py report`._\n",
          f"**{len(entries)} of {total} fixed findings re-checked.** "
          f"New issues found so far: {len(new_issues)}.\n",
          "| Batch | Findings | Checked | Finished | Still to check |", "|---|---|---|---|---|"]
    missing_all = []
    for name, ids in plan.items():
        missing = [i for i in ids if i not in entries]
        missing_all += missing
        st.append(f"| {name} | {len(ids)} | {len(ids) - len(missing)} | {'yes' if name in done_batches else 'no'} | "
                  f"{', '.join(missing) or '-'} |")
    st.append("""
## How to resume after a stop

1. Run `python audit/_fix_verify.py report` (updates this file from whatever was saved).
2. For each batch with IDs under "Still to check", start an **adversarial-verifier** agent with the prompt in
   `audit/fix-verify/AGENT_PROMPT.md`, filling in the batch name, and tell it to check ONLY those IDs
   (it appends to the same results file; already-saved lines are kept).
3. When every batch is finished, run `report` again and read `REPORT.md`.
""")
    (DIR / "STATUS.md").write_text("\n".join(st), encoding="utf-8")

    # REPORT.md - the findings
    counts = Counter(e.get("verdict") for e in entries.values())
    rp = [f"# Fix re-verification - report\n\n_Updated {now}. {len(entries)} of {total} fixed findings re-checked by the "
          "adversarial-verifier agents (read-only review of the current code). Raw data: `audit/fix-verify/results/*.jsonl`._\n",
          "| Verdict | Count | Meaning |", "|---|---|---|",
          f"| fixed | {counts['fixed']} | The fix holds: the original problem can no longer happen |",
          f"| partially_fixed | {counts['partially_fixed']} | Main path fixed, but a variant or second path still has it |",
          f"| not_fixed | {counts['not_fixed']} | The problem can still happen |",
          f"| regression | {counts['regression']} | The fix broke something else |",
          f"| (not checked yet) | {total - len(entries)} | See STATUS.md |", ""]
    order = {"regression": 0, "not_fixed": 1, "partially_fixed": 2, "fixed": 3}
    problems = sorted([e for e in entries.values() if e.get("verdict") != "fixed"],
                      key=lambda e: (order.get(e.get("verdict"), 9), e["id"]))
    rp.append(f"## Needs attention ({len(problems)})\n")
    if problems:
        rp.append("| ID | Verdict | Sev now | Problem | Evidence | Suggested fix |\n|---|---|---|---|---|---|")
        for e in problems:
            rp.append(f"| {e['id']} | {e.get('verdict')} | {e.get('severity_now') or '-'} | {cell(e.get('problem'))} | "
                      f"{cell(e.get('evidence'), 300)} | {cell(e.get('suggested_fix'), 300)} |")
    else:
        rp.append("_None so far._")
    rp.append(f"\n## New issues the agents found while checking ({len(new_issues)})\n")
    if new_issues:
        rp.append("| Batch | Severity | Title | File | Evidence / why |\n|---|---|---|---|---|")
        for n in new_issues:
            rp.append(f"| {n['batch']} | {n.get('severity')} | {cell(n.get('title'), 200)} | "
                      f"{cell(n.get('file'), 80)}:{n.get('line') or ''} | {cell(n.get('evidence') or n.get('impact'), 400)} |")
    else:
        rp.append("_None so far._")
    rp.append("\n## Confirmed fixed\n")
    rp.append("| ID | Sev | Title | Why the fix holds |\n|---|---|---|---|")
    for e in sorted([e for e in entries.values() if e.get("verdict") == "fixed"], key=lambda e: e["id"]):
        f = by_id.get(e["id"], {})
        rp.append(f"| {e['id']} | {f.get('severity', '')} | {cell(f.get('title'), 140)} | {cell(e.get('evidence') or e.get('problem'), 300)} |")
    (DIR / "REPORT.md").write_text("\n".join(rp) + "\n", encoding="utf-8")
    print(f"report: {len(entries)}/{total} checked, {len(problems)} need attention, {len(new_issues)} new issues; "
          f"not yet checked: {len(missing_all)}")


if __name__ == "__main__":
    {"setup": setup, "report": report}[sys.argv[1] if len(sys.argv) > 1 else "report"]()
