"""Writes HANDOFF.md at the repo root: the whole audit-and-fix story, for a new
Claude session (or a person) to resume from. The narrative is below; the bug
tables come straight from audit/findings.json so they are always exact.

Run from the repo root:  python audit/_write_handoff.py
"""
import json
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
findings = json.loads((ROOT / "audit" / "findings.json").read_text(encoding="utf-8"))
scores = json.loads((ROOT / "audit" / "scores.json").read_text(encoding="utf-8"))
SEV = ["critical", "high", "medium", "low"]


def status(f):
    return f.get("status") or "open"


def cell(text, limit=260):
    text = " ".join(str(text or "").split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def round_of(f):
    note = f.get("fix_note") or ""
    if note.startswith("Round 5"):
        return "Round 5 - low findings"
    if note.startswith("Round 6"):
        return "Round 6 - remaining non-tools lows"
    if note.startswith("Round 8"):
        return "Round 8 - server protection next to the capture code"
    if f["severity"] in ("critical", "high"):
        return "Rounds 1-3 - critical and high"
    return "Round 4 - medium findings (and lows fixed alongside)"


counts = {s: Counter(status(f) for f in findings if f["severity"] == s) for s in SEV}
fixed = [f for f in findings if status(f) == "fixed"]
open_ = [f for f in findings if status(f) == "open"]
closed = [f for f in findings if status(f) in ("dismissed", "accepted")]

out = []
w = out.append

w(f"""# HANDOFF - code audit and bug fixing on task_dashboard

_Last updated {date.today().isoformat()}. Regenerate with `python audit/_write_handoff.py` (the tables are built from `audit/findings.json`)._

**To the Claude session reading this:** this file is the complete record of an earlier session. Read it fully
before doing anything. Then confirm the setup (section 3), run the tests (section 7), and continue from
section 9 ("Next step") - ask the user before starting new fixes.

---

## 1. Ground rules (the user's standing instructions - follow them exactly)

1. **Local code only.** Never `git commit`, never `git push`, never deploy, never call the live/production
   servers or database. Changes stay in the working tree for the user to review. If a workflow (including the
   code-audit skill) says "commit", skip it and list the changed files instead.
2. **Do not touch the browser extension** (`browser-extension/`, `cursor-extension/`). In round 9 the user
   APPROVED fixes in the tools (IT tools vault, launch links) and capture code (provider capture APIs, usage events,
   asset mirrors, generation records) - but **capture behaviour must not change** (what gets recorded, and when).
   For anything new in those areas, ask first.
8. **HOD/SPOC scope = their own department** (stage edits + forward); approve-anywhere (SEC-034) stays.
   **Signup stays as is** (SEC-B1-05 accepted). **`/api/files` checks access per record** (SEC-B1-04, done).
3. **Session token stays in localStorage** (SEC-008 - the extension relies on it). SEC-034 was kept as is.
4. **Refactors ARCH-003, ARCH-005, ARCH-007 are "plan only"** - plans are in `audit/refactor-plans.md`; do not implement.
5. **Reports use India time** (REPORTS_TIMEZONE, default Asia/Kolkata).
6. Before editing a file for the first time in a fix round, copy its original to `audit/baseline/files/<same path>`
   (only if no copy exists yet) so `audit/_build_patch.py` can diff it.
7. Write for the user in plain words; they are not deep in the code. Short status updates while working.

## 2. The project in one paragraph

`task_dashboard` is the RMW EYE system: a **FastAPI backend** (`backend/`, Python 3.12, SQLAlchemy 2, Postgres via a
pooler, Redis optional) and a **React 18 + Vite dashboard** (`my-dashboard/`), plus **Chrome MV3 extensions**
(`browser-extension/`) and a **Cursor/VS Code extension** (`cursor-extension/`) that capture AI-tool usage.
Production: the backend runs as 2 uvicorn workers on a droplet behind nginx, deployed by `.github/workflows/deploy.yml`
on push to `main`; `render.yaml` describes a Render setup too. FastAPI here is 0.165: included routers are wrapped
(`_IncludedRouter`), so list routes with `app.openapi()["paths"]` or `route.effective_candidates()`.

## 3. How the audit is set up (redo this on a new PC)

The user built a custom audit kit: **source** `D:\\Sarbjeet Singh\\Skill\\code-audit-kit` (on the office PC).
It was reviewed, 6 bugs in it were fixed, and it was **installed into this project** - the fixed copy is what is
in the zip:

| What | Where (inside this folder) |
|---|---|
| The `/code-audit` skill (phases, scoring, scripts) | `.claude/skills/code-audit/` (`SKILL.md`, `references/`, `scripts/validate_findings.py`, `scripts/run_scanners.sh`) |
| 5 agents it uses | `.claude/agents/security-auditor.md`, `bug-hunter.md`, `frontend-auditor.md`, `architect-reviewer.md`, `adversarial-verifier.md` |
| Project Claude settings | `.claude/settings.json` |

`.claude/` is gitignored, so it only travels in the zip, not in git. On the home PC:

1. Unzip the whole folder anywhere and open it in VS Code with Claude Code. Claude Code picks up
   `.claude/skills` and `.claude/agents` from the project automatically - type `/code-audit` to check it is listed.
2. **Python venv:** `backend/venv` was made on the office PC and may not work on another machine. If
   `backend/venv/Scripts/python.exe --version` fails, recreate it:
   `cd backend && py -3.12 -m venv venv && venv\\Scripts\\pip install -r requirements.txt`
   If only another Python is installed (the home PC had only 3.14): `winget install --id Python.Python.3.12 --scope user`,
   then `%LOCALAPPDATA%\\Programs\\Python\\Python312\\python.exe -m venv venv`. (Home PC, 2026-11-27: done; the
   office venv was kept as `backend/venv_old_office_pc`.)
   **Which venv works where (checked 2026-11-30):** on the OFFICE PC (Windows user Admin) use
   `backend/venv_old_office_pc` - `backend/venv` is the home PC's and fails there with "No Python at ...". On the HOME
   PC use `backend/venv`. Keep both folders. Run the backend without activating:
   `cd backend; .\\venv_old_office_pc\\Scripts\\python.exe -m uvicorn main:app --reload --port 8000` (office PC).
   The Supabase DB in `backend/.env` is the user's LOCAL TEST database (not production); migrations were run on
   it 2026-11-30 (`revoked_sessions` was missing and broke login with 503s).
3. **Dashboard:** `cd my-dashboard && npm ci` (Node 20+; the office PC had Node 24).
4. **Claude's memory** lives outside this folder (`%USERPROFILE%/.claude/projects/<project>/memory/`), so it does not
   travel. A copy of all 5 notes (as of 2026-11-30) is in `.claude/memory-backup/` - ask Claude on the new PC to
   "restore the memory notes from .claude/memory-backup". Everything in them is also in section 1 above.
4b. **Claude's scratchpad** (a temp folder) does not travel either. Everything still needed from it was copied in:
   patch-rebuild inputs -> `audit/round9/rebuild_inputs/`, verifier helpers + the findings backup taken before the
   fix-check -> `audit/round9/fixcheck/lows/tools/`. Nothing else in it is needed.
4c. **Rebuild the patch** (after any new fix): add the changed file paths to
   `audit/round9/rebuild_inputs/round9_changed_files.txt`, then
   `backend/venv/Scripts/python.exe audit/round9/_rebuild_patch.py audit/fixes/my-fixes.patch`.
   It needs only files inside this folder (and `git` on PATH for `git diff --no-index`). Checked 2026-11-30: it
   reproduces the current 281-file patch byte for byte.
5. If the copy has no `.github/` folder (the zip did not carry it), `round6_remaining_fixes_smoke.py` skips its
   deploy-workflow checks and still passes.
6. Nothing needs a real database: all tests use SQLite in memory and a placeholder `DATABASE_URL`.

How the audit was run: `/code-audit` inventoried every component (`audit/inventory.json`, `audit/components.json`),
ran scanners (npm audit, bandit/pip-audit where available - raw output in `audit/raw/`), sent the
security, bug, frontend and architecture agents over the components in parallel, merged and de-duplicated their
findings (`audit/_merge.py`, `audit/_dedupe.py`), then the **adversarial-verifier** agent tried to disprove each one
(false positives dismissed, severities corrected - `audit/_apply_verdicts.py`), and `validate_findings.py` computed the
scores. Result: `AUDIT_REPORT.md` (human report) and `audit/findings.json` (the list we fix from). After the first
fix rounds, the verifier was run again against the fixes ("run the agent to find the vulnerability in the bugs we
fixed") and its findings were fixed too.

## 3b. The agents - what each does, and every run so far

**The 5 agents** (definitions in `.claude/agents/*.md`, all read-only - tools Read, Grep, Glob, Bash - model opus;
each one is given `SKILL_DIR` = `.claude/skills/code-audit` in its prompt and reads its checklist from there):

| Agent | Job | Checklist it reads |
|---|---|---|
| `security-auditor` | Backend + infra security: injection, auth, authorization, SSRF, deserialisation, exposed secrets, misconfig | `references/backend-checklist.md` |
| `bug-hunter` | Backend logic bugs, race conditions, unhandled errors, memory/resource leaks, performance | `references/backend-checklist.md` |
| `frontend-auditor` | React dashboard: XSS, exposed secrets, token storage, memory leaks, render bugs, performance | `references/frontend-checklist.md` |
| `architect-reviewer` | One run over the whole system: choke points, scalability limits, single points of failure | `references/chokepoints.md` |
| `adversarial-verifier` | Tries to DISPROVE each finding (or each fix), corrects severity, hunts what the others missed | `references/scoring.md` |

All of them also read `references/expert-mindset.md`. The skill (`SKILL.md`) says when each runs; the scorer
is `scripts/validate_findings.py`.

**How to run them well (learned the hard way):** at most **2 agents at once** (more stalled); give each a written
brief file + an ids/files list; make it **append one JSON line per item to a results file as it goes** so a stopped
agent can be restarted (it skips ids already in the file). The briefs contain the absolute repo path
`d:/task_dashboard (4) (2)/task_dashboard` - if the folder lives elsewhere on the new PC, change that line in the brief.

**Every agent run, with its brief and raw output:**

| Run | Agents | Brief / input | Output |
|---|---|---|---|
| Rounds 1-8 original audit | security / bug / frontend / architect + verifier | `.claude/skills/code-audit/SKILL.md` | `AUDIT_REPORT.md`, `audit/findings.json`, `audit/raw/` |
| Re-verify all 81 fixes (rounds 1-8) | 8 x adversarial-verifier | `audit/fix-verify/AGENT_PROMPT.md`, `batches/`, `plan.json` | `audit/fix-verify/results/*.jsonl`, `REPORT.md`, `STATUS.md` |
| Round 9 re-audit | 6 security (B1-B6), 6 bug (B1-B6), 5 frontend (F1-F5), 1 architecture | `audit/round9/AGENT_BRIEF.md`, file lists `audit/round9/batches/B*.txt`, `F*.txt` | `audit/round9/results/<kind>-<batch>.jsonl` |
| Round 9 verification of every finding | 6 x adversarial-verifier (V1-V6) | `audit/round9/VERIFY_BRIEF.md`, `audit/round9/verify/V*_input.json` | `audit/round9/verify/V*_verdicts.jsonl` (+ `V5_new.jsonl` new findings); applied by `audit/round9/_apply_verdicts.py` |
| Round 9 fix-check: first 24 fixes | adversarial-verifier | fix_notes in `audit/round9/findings.json` | `audit/round9/fixcheck/batch1.jsonl`, `batch2.jsonl` |
| Round 9 fix-check: mediums | adversarial-verifier | same | `fixcheck/batch3.jsonl`, `batch4a.jsonl`, `batch4b.jsonl` |
| SEC-B1-04 per-record file access | adversarial-verifier x 2 rounds | same | `fixcheck/batch5.jsonl` |
| Round 9 fix-check: all 115 lows (2026-11-30) | 5 x adversarial-verifier (a, b, c1, c2, d) | `audit/round9/fixcheck/lows/BRIEF.md` + `ids_<x>.txt` | `fixcheck/lows/result_<x>.jsonl`, merged `all_results.json` (`tools/tally.py`); verdicts recorded by `tools/verifier_notes.py` (already applied - don't re-run) |

Results: 81 fixed, 31 partly, 3 regressions in the lows run; all regressions + 21 partly repaired, 10 left open
(listed in the ROUND 9 section). **Not yet run:** a verifier pass over those 24 repairs (see "Next step").

## 4. Where everything is

| File | What it is |
|---|---|
| `AUDIT_REPORT.md` | The original audit report (scores, every finding with evidence) |
| `audit/findings.json` | **The live list**: every finding with `status` (fixed / open / dismissed / accepted) and `fix_note` (how it was fixed or why it is left) |
| `audit/scores.json` | Scores recomputed after each round |
| `audit/refactor-plans.md` | Plans for ARCH-003, ARCH-005, ARCH-007 (plan only) |
| `audit/fixes/my-fixes.patch` | One diff of **every** change made by the fix rounds (rebuild: `python audit/_build_patch.py`) |
| `audit/baseline/files/` | Original copies of every edited file (the patch's "before"); `uncommitted-before-fixes.patch` = the user's own uncommitted work that existed before the audit |
| `audit/_build_patch.py` | Rebuilds the patch: `python audit/_build_patch.py [new files...]` |
| **Warning** | `_build_patch.py` needs the git repo (`.git/`) for files without a baseline copy. In a copy without `.git/` (the zip) it diffs them against an empty file and drops missing files (deploy.yml). Round 8 was spliced into the old patch by hand for that reason - without git, only replace the chunks of files you changed. |
| `audit/_write_handoff.py` | Rebuilds this file |
| `audit/fix-verify/` | **Re-verification of all fixed bugs** by 8 adversarial-verifier agents: `STATUS.md` (what's checked / what to resume), `REPORT.md` (results), `results/*.jsonl` (raw, saved line by line), `batches/` (inputs + per-batch prompts), `AGENT_PROMPT.md`. Script: `python audit/_fix_verify.py report` |
| `backend/tests/round2..6_*_smoke.py`, `route_auth_guard_smoke.py` | Tests proving each round's fixes |
| `backend/tests/public_routes_allowlist.txt` | Reviewed list of endpoints that are allowed to have no shared login check |

## 5. Score and counts now

Overall score **{scores['overall']['score']}/100, grade {scores['overall']['grade']}** (weighted by lines of code).

| Severity | Fixed | Left (open) | Closed without a fix |
|---|---|---|---|""")
for s in SEV:
    c = counts[s]
    w(f"| {s.title()} | {c['fixed']} | {c['open']} | {c['dismissed'] + c['accepted']} |")
w(f"| **Total ({len(findings)})** | **{len(fixed)}** | **{len(open_)}** | **{len(closed)}** |")
w("""
"Closed without a fix" = the adversarial review proved it was not a real problem (dismissed), or the user chose to
keep the behaviour (accepted: SEC-008 session token in localStorage, SEC-034).

## 6. What was done, round by round

1. **Kit review** - fixed 6 bugs in the user's audit kit and installed it here.
2. **Audit** - full run, report written.
3. **Round 1 - the first 5 critical/high bugs** the user picked from the report (see the "Rounds 1-3" table).
4. **Round 2** - the verifier agent attacked those fixes; its findings were fixed. "Make sure issues fix once for all."
5. **Round 3** - the remaining high findings (17), plus the `asset_upload.py` DB-connection-hold fix.
6. **Round 4 - medium findings.** Decisions taken with the user: India time for reports, SEC-034 keep as is,
   refactors plan only, nothing in tools/capture.
7. **Round 5 - low findings**, again skipping extension/tools/capture.
8. **Round 6 - the 5 remaining lows outside tools**: durable logout, one shared login check + route guard test,
   deploy workflow pinning, dashboard dependency upgrades, Content-Security-Policy.
9. **Round 7** - the leftovers found by re-verifying every fix (10 items, see `audit/FIX_LOG.md`).
10. **Round 8 - server protection next to the capture code** (the user said yes, on the condition that capture keeps
   working exactly as before): SEC-026 body-size limits, CHK-005 capture/events concurrency cap (both in the new
   `utils/capture_guard.py`, wired in `main.py`), REL-005 mirror sweeps never overlap (`singleton_job(no_overlap=True)`).
   No capture/provider/extension file was changed. Kill switch: `CAPTURE_GUARD_DISABLED=true`.

Shared helpers introduced along the way (reuse them): `utils/url_safety.py` (safe links, `*_url` column guard),
`my-dashboard/src/utils/safeUrl.js` (`safeHref`), `utils/session_user.py` + `utils/permissions.py`
(`get_current_user`, `get_optional_user`, `require_roles`), `services/job_lease.py` (`@singleton_job`),
`utils/safe_fetch.py` (`fetch_to_spool`), `utils/db_locks.py` (`xact_lock`), `providers/capture_access.py`,
`utils/xlsx_safe.py`, `utils/receipts.py`, `RevokedSession` table (auth.py `persist_session_revocation`).
""")

w("## 7. How to check everything still works\n")
w("""```bash
# backend - every smoke test (expected: all pass; 101 at handoff - skip files starting with _ , they are helpers)
cd backend
for t in tests/*_smoke.py; do PYTHONIOENCODING=utf-8 venv/Scripts/python.exe -W ignore "$t" >/dev/null 2>&1 && echo "ok   $t" || echo "FAIL $t"; done

# dashboard (expected: 0 errors; ~228 old warnings are normal)
cd ../my-dashboard
npx eslint src
npx vite build --outDir ../../dist-check      # build OUTSIDE the repo; don't overwrite my-dashboard/dist
npm run smoke:render && npm run smoke:api && npm audit   # expected: render 14 passed, api 5 passed, 0 vulnerabilities

# after changing findings.json: recompute scores
cd .. && backend/venv/Scripts/python.exe .claude/skills/code-audit/scripts/validate_findings.py audit/findings.json --inventory audit/inventory.json --out audit/scores.json
```
""")

w("## 8. Every fixed bug and how it was fixed\n")
for rnd in ["Rounds 1-3 - critical and high", "Round 4 - medium findings (and lows fixed alongside)",
            "Round 5 - low findings", "Round 6 - remaining non-tools lows",
            "Round 8 - server protection next to the capture code"]:
    rows = [f for f in fixed if round_of(f) == rnd]
    if not rows:
        continue
    w(f"### {rnd} ({len(rows)})\n")
    w("| ID | Sev | Problem | How it was fixed |\n|---|---|---|---|")
    for f in sorted(rows, key=lambda f: (SEV.index(f["severity"]), f["id"])):
        w(f"| {f['id']} | {f['severity']} | {cell(f['title'], 160)} | {cell(f.get('fix_note'), 320)} |")
    w("")

w("## 9. What is left, and why\n")
w("""Nothing outside the extension / tools / capture area is left. Every open item below is open **on purpose**.

**Re-verification of all 81 fixed bugs is DONE** (8 adversarial-verifier agents, results in `audit/fix-verify/REPORT.md`):
44 hold, 36 partly fixed (9 still medium, 27 low), 1 not fixed (BUG-024), 0 regressions, 1 NEW medium bug caused by the
SEC-018 fix (anyone can lock any account out of login: the per-account counter counts attempts before the password check).
`findings.json` statuses were NOT changed by this - the leftovers live only in REPORT.md.

**Round 7 is DONE (all 10 below fixed and tested - details and files in `audit/FIX_LOG.md`, test `backend/tests/round7_verify_fixes_smoke.py`; full suite 96/96).** Anything new: keep logging in `audit/FIX_LOG.md` the same way (STARTED / DONE lines).

**Round 7 list (done):**
1. NEW login lock-out (auth_router.py login: count only failed passwords; add a per-IP limit - also closes SEC-018).
2. BUG-012 Retry posts to the wrong group (GroupMessagePanel.jsx: use context.optimisticMessage.groupId).
3. BUG-015 report filters still comparing UTC columns to IST bounds (reports_router.py - wrap with _utc_bound).
4. SEC-031 unescaped xlsx exports (reports_router.py:4922 tasks/detail.xlsx and others - use xlsx_safe).
5. BUG-029 report PDF links for Kling still need login (_direct_asset_url -> signed /api/reports/asset link).
6. BUG-017 revoked workflow tasks can be reopened via /actions/start and PATCH /stages.
7. BUG-003 /api/auth/me serializes the user on the event loop (move to threadpool).
8. PERF-011 sheet export parses the whole workbook in memory (openpyxl read_only + cell cap).
9. BUG-024 (not fixed) WS closes before accept -> browser sees 1006: accept, then close 4401; client handles it.
10. SEC-041 logout: write the DB revocation before touching Redis. BUG-028: copy id/number/title before commit.
LEAK-003 needs git (`git rm --cached` of 17 tracked db/log/upload files, maybe history purge, SECRET_KEY rotation) -
the user's decision, not Claude's. Tools-area leftovers (batch 06) are recorded only.

**Still open after round 7 (ask the user):** LEAK-003 git clean-up (their decision); BUG-017 forwarding not limited to
the HOD/SPOC's own department (authorization rule to agree first); the ~27 low leftovers in `audit/fix-verify/REPORT.md`
(e.g. SEC-013 body-less CSRF endpoints, SEC-055 old push rows, PERF-003 DM read receipts, LEAK-010 server-side push
cleanup, SEC-053 'Open in new tab' + brandName escaping, LEAK-011 draft autosave race, BUG-016 backfill).

**Round 8 is DONE** (the user said yes; capture must keep working exactly as before) - SEC-026, CHK-005, REL-005,
logged in `audit/FIX_LOG.md`, test `backend/tests/round8_capture_guards_smoke.py`, full suite 97/97. How each one
protects without changing capture:
- **SEC-026** body limits on every write to `/api/providers/...`, each ABOVE the route's own existing cap
  (100 MB media -> 140 MB, 25 MB audio -> 40 MB, 8 MB attachments -> 24 MB, Flow 150 MB -> 160 MB, admin media 90 -> 100 MB,
  event batches and the rest 64 MB = `CAPTURE_MAX_BODY_MB`). Claude Code OTLP keeps its own limit.
- **CHK-005** at most `CAPTURE_INGEST_MAX_CONCURRENT` (6) capture/events batches per worker; others wait up to
  `CAPTURE_INGEST_QUEUE_SECONDS` (15 s), then 503 + Retry-After. Every extension capture queue retries a failed batch
  (the test checks all 13 providers in both extension folders), so a 503 only delays capture.
- **REL-005** a mirror sweep still running after its timeout makes the next cycle skip (and keeps the lease).
- Watch the server log after deploying for `Capture body refused (413)` / `Capture ingest busy (503)` /
  `previous run still going` lines; `CAPTURE_GUARD_DISABLED=true` turns the two request guards off.
- Not done (they need capture-code changes, ask first): max_length on media_base64 in the schemas, moving
  normalization out of the request, a time budget inside the mirror loops.

## ROUND 9 (2026-11-29) - full re-audit + fixes  <- READ THIS FIRST

**Re-audit:** 18 agents (6 security, 6 bug, 5 frontend, 1 architecture) + adversarial verification of every finding.
Everything is in `audit/round9/`: `AUDIT_REPORT_ROUND9.md` (report, fix plan in section 10), `findings.json` (the round 9
live list with statuses - separate from the old `audit/findings.json`), `scores.json`. Backend + dashboard only;
extensions out of scope. Agents stalled when run many at once - run at most 2 in parallel and make them save as they go.

**Round 9 fixes (24 findings fixed, score C 74 -> B 79, no high left):** logged in `audit/FIX_LOG.md` ("Round 9 fixes"),
test `backend/tests/round9_fixes_smoke.py`, each batch re-checked by the adversarial-verifier
(`audit/round9/fixcheck/batch1.jsonl`, `batch2.jsonl`) and every partly/regression item repaired.
User decisions this round: tools/capture fixes SEC-B3-01/02/08 + REL-B4-02 allowed; **HOD/SPOC stage edits + forward
limited to their own department** (approve-anywhere SEC-034 stays). New env knobs: REGISTER_RATE_LIMIT_ATTEMPTS/_WINDOW_SECONDS,
REDIS_SOCKET_TIMEOUT_SECONDS, THUMBNAIL_MAX_PIXELS, CAPTURE_MEDIA_MAX_CONCURRENT, CAPTURE_MEDIA_ANON_MAX_CONCURRENT,
CAPTURE_MEDIA_QUEUE_SECONDS, CAPTURE_MEDIA_IDLE_SECONDS, CAPTURE_MEDIA_BODY_SECONDS, CAPTURE_MEDIA_MIN_BYTES_PER_SEC.
**Round 9 mediums (also done, score B 79 -> B 87):** 34 more findings fixed (`audit/FIX_LOG.md` "Round 9 mediums"),
test `backend/tests/round9_mediums_smoke.py`, re-checked by the verifier in `fixcheck/batch3.jsonl`, `batch4a.jsonl`,
`batch4b.jsonl`; every regression / user-visible partly item repaired (incl. a SEC-B3-05 capture regression - see the log).
User approved the remaining tools/capture mediums ("continue with the remaining fixes"). Partly fixed, still open:
PERF-B5-11, PERF-B3-01 (export memory), BUG-B5-12 (Kling per-person owner rule). More env knobs: RMW_EXPORT_MAX_TOTAL_ROWS,
RMW_EXPORT_MAX_CONCURRENT, GENERATION_RECOVERY_MAX_DAYS, KLING_EXPORT_MAX_DAYS, KLING_EXPORT_MAX_ROWS,
MIRROR_FETCH_DEADLINE_SECONDS, MIRROR_TRANSIENT_RETRY_HOURS, IMAP_TIMEOUT_SECONDS, REPORT_FILTERS_CACHE_SECONDS,
TASK_EXPORT_MAX_HISTORY_ROWS, THUMBNAIL_MAX_CONCURRENT.
Patch: rebuilt with `audit/round9/_rebuild_patch.py` (pre-round-9 patch + each round 9 file diffed against its original,
reconstructed from the PC-move zip; no git here). Use it instead of `_splice_patch.py`, which mishandles files whose
baseline copy was first made in round 9. Run tests with PYTHONIOENCODING=utf-8 when output goes to a file (rupee sign).

**Decisions taken:** SEC-B1-04 per-record file access DONE (utils/file_access.py, test round9_file_access_smoke.py, two verifier
rounds in fixcheck/batch5.jsonl); SEC-B1-05 leftovers ACCEPTED (signup stays as is). Full suite 100/100.
**Round 9 lows ("fix all the bugs one by one", 2026-11-29) - DONE, score B 87 -> A 100:** every remaining round 9
finding worked (tracker `audit/round9/FIX_ALL_PROGRESS.md`, log `audit/FIX_LOG.md`, test `backend/tests/round9_lows_smoke.py`).
**Lows fix-check (2026-11-30):** 5 adversarial-verifier runs over all 115 (`audit/round9/fixcheck/lows/`): 81 fixed,
31 partly, 3 regressions. All 3 regressions + 21 partly items repaired the same day (FIX_LOG "Round 9 lows -
adversarial fix-check"); the repairs themselves were not re-verified by an agent. Score now A 99: round9/findings.json
165 fixed, 7 dismissed, 1 accepted, 10 open = still partly (PERF-B3-01, PERF-B5-11, BUG-B5-12, BUG-B3-10 by design,
SEC-B6-25 deploy, SEC-B6-21 per-sheet Apps Script secret, SEC-B6-22, REL-B2-09 kernel, SEC-B4-07, SEC-B5-09 .xlsm -
macro binary sha256-pinned in dashboard_workbook.VBA_PROJECT_SHA256).
Deploy notes from the lows: Telegram relay Worker needs ALLOWED_BOT_ID; bind uvicorn to 127.0.0.1 (trusted-proxy XFF);
tools with an http:// auto-login address stop auto-filling until changed to https; drifted renewal rows need a one-off
data fix; after rebuilding vbaProject.bin update VBA_PROJECT_SHA256; raise net.core.rmem_max to 4 MB on the droplet
(REL-B2-09); existing DBs get 3 new capture-event indexes on the next migration. Patch rebuilt: 281 files. Checkpoint after the fix-check repairs (2026-11-30): backend 101/101, eslint 0 errors, build OK, render smoke 14, API smoke 5 (3 old tests updated for the batched fan-out and no-overlap jobs).
""")
reason = lambda f: "Plan only (refactor)" if (f.get("fix_note") or "").startswith("Planned") else (
    "Extension / tools / capture - user said don't touch" if any(k in (f.get("fix_note") or "").lower() for k in ("tools", "capture", "extension"))
    else cell(f.get("fix_note"), 120))
for s in SEV:
    rows = [f for f in open_ if f["severity"] == s]
    if not rows:
        continue
    w(f"### Open - {s} ({len(rows)})\n")
    w("| ID | Component | Problem | Why it is left |\n|---|---|---|---|")
    for f in sorted(rows, key=lambda f: (f["component"], f["id"])):
        w(f"| {f['id']} | {cell(f['component'], 60)} | {cell(f['title'], 200)} | {reason(f)} |")
    w("")

w("""## 10. Things the user must do outside this folder (before deploying)

- **nginx on the droplet** (not in the repo) needs, in the dashboard server block:
  `add_header X-Frame-Options DENY;` and `add_header Content-Security-Policy "frame-ancestors 'none'";`
  and HSTS: `add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;` (round 9 SEC-B6-29)
- After pushing, **click through the main dashboard screens once in a browser**: the new CSP is only active in the
  production build (only the login page was browser-tested locally).
- **Release the extension** (SEC-061, the only open high): the SEC-001 fix is in the code but the signed zip /
  manifest version were not bumped - the user deliberately left extension work for later.
- **Round 9 deploy steps** (from the fixes):
  - **Bind uvicorn to 127.0.0.1** in `ecosystem.config.cjs` on the droplet (SEC-B6-25) - the code now trusts
    X-Forwarded-For only from the local proxy.
  - **Raise `net.core.rmem_max` to 4 MB** on the droplet (`sysctl -w net.core.rmem_max=4194304`, and persist it in
    `/etc/sysctl.d/`) so the 4 MB notification buffer takes effect (REL-B2-09).
  - **`SECRET_KEY` or `REPORT_LINK_SECRET` must be set** in production, or report output links return 503
    (production already refuses to start without `SECRET_KEY`).
  - **Telegram relay Worker** needs the `ALLOWED_BOT_ID` variable.
  - Tools with an **http:// auto-login address** stop auto-filling until the address is changed to https.
  - **Drifted tool renewal dates** need a one-off data fix (rows whose billing day slid after a short month).
  - After rebuilding the Excel macro `vbaProject.bin`, update `VBA_PROJECT_SHA256` in
    `backend/utils/credit_report/dashboard_workbook.py` (the download refuses a mismatching macro).
  - The next DB migration adds 3 indexes (`ix_<table>_client_event_id` on the envato / splice / epidemicsound
    capture-event tables) - automatic via `db_migrations.py`.
  - Apps Script sheets still share one secret (SEC-B6-21): per-sheet secrets are an Apps Script change.
- The `revoked_sessions` table (durable logout) is created automatically by `create_all` / `run_db_migrations.py`.
- New env knobs added by the fixes (all have safe defaults): `WEB_PUSH_MAX_PENDING`, `ASYNCIO_DEFAULT_THREADS`,
  `ASSISTANT_MAX_INFLIGHT_PER_USER`, `ASSISTANT_MAX_INFLIGHT`, `REPORTS_TIMEZONE`, `UPLOAD_MAX_BYTES`,
  `SHEETS_MAX_EXPORT_BYTES`, `CAPTURE_MAX_BODY_MB`, `CAPTURE_INGEST_MAX_CONCURRENT`,
  `CAPTURE_INGEST_QUEUE_SECONDS`, `CAPTURE_GUARD_DISABLED` - not in `backend/.env.example`; grep the name in `backend/` to see its default.

## 11. Resume in one message

Paste this to Claude on the new PC:

> Read HANDOFF.md fully. Follow its ground rules (local only, no commit/push, don't touch the extension, capture
> behaviour must not change). Restore the memory notes from .claude/memory-backup. Check the setup in section 3 and
> run the checks in section 7, tell me the results, then ask me about the next step.

**Done 2026-11-30 (office PC):** the 24 repaired items were re-checked by 2 adversarial-verifier runs
(`audit/round9/fixcheck/repairs/`: BRIEF.md, ids_r1/r2.txt, result_r1/r2.jsonl): 18 fixed, 6 partly, 0 regressions,
no capture impact. The 6 were repaired the same day (FIX_LOG "Round 9 repairs - verifier re-check"; tests at the
end of `backend/tests/round9_lows_smoke.py`): BUG-B3-05, BUG-B4-03, SEC-B5-04, SEC-B3-07, PERF-B6-09, BUG-F2-06.
Verifier r3 over those 6 (`ids_r3.txt` -> `result_r3.jsonl`): 4 fixed; PERF-B6-09 was a regression and was
REVERTED (Buffer feed back to its earlier state, finding open again - needs the SQL UNION rewrite); SEC-B3-07: the
RMW Data Kling export was NOT admin-only, so (user decision) non-admin grant holders now get no Kling account
column / table / filter / search. Patch rebuilt (281 files). `audit/OPEN_BUGS.md` lists every open finding.

## ROUND 10 (2026-11-30, office PC) - the original audit's open bugs, one by one

User decisions: extensions may be edited (LOCAL ONLY - no version bump / signing / publishing); fixes that
change what capture records are accepted; ARCH-003/005/007 stay plan only. Tracker: `audit/round10/PROGRESS.md`
(status + what changed per finding). Log: `audit/FIX_LOG.md` "Round 10". Test:
`backend/tests/round10_original_fixes_smoke.py` (+ updated older tests, + extension `tests/queue_lock_smoke.js`
in both folders, + `cursor-extension/test/claudeSetup.test.js`). Helpers: `audit/round10/snap.py` (run BEFORE
first edit of a file), `audit/round10/mark.py` (record a result). Before-round-10 copies: `audit/round10/baseline/`;
`audit/round9/_rebuild_patch.py` now uses them (patch 373 files; every round-10 file checked present).
DONE: batches A-D (33) and batch E (8): SEC-061, SEC-059, PERF-008, CHK-003, ARCH-006 fixed; SEC-022, MNT-003,
MNT-005 PARTLY (left on purpose - see PROGRESS.md: page data can't be made trustworthy; Float storage columns need a
production table rewrite; the Tools.jsx state split needs click-through tests first). Plan only: ARCH-003/005/007.
Final checks: backend suite, extension tests 46/46, cursor 9/9, eslint 0 errors / 228 warnings, build, render 14,
api 5. Migrations run on the LOCAL TEST Supabase (consumed_extension_tickets, rate_limit_counters, login_hash columns,
11 ux_*_nullcred_event indexes). Patch: 382 files, all 132 round-10 files verified present.

**Deploy steps from round 10 (the user's):** run `run_db_migrations.py` (2 new tables, 2 columns + 11 indexes; a table with old
duplicate rows is skipped with a warning); run `backend/backfill_kling_dates.py` (dry run, then `--apply`) for
BUG-008's old rows; deploy the BACKEND before releasing the extension (LEAK-009 headers); encrypt the release
key once: `python browser-extension/release_extension.py encrypt-key` (LEAK-007); rebuild the Cursor .vsix
with a version bump for SEC-021; publish extension 0.1.104 (built + signed in browser-extension/release-output/0.1.104/)
and set the minimum version to 0.1.104 (SEC-061); give each Apps Script sheet its own key
(backend/scripts/sheet_activity_key.py), then SHEET_ACTIVITY_ACCEPT_SHARED_SECRET=0 (SEC-059); manual check with the real extension (auto-login on 2-3 tools - LEAK-006;
captures appear under the right person).

**Next step (as of 2026-11-30):** round 10 is complete. Optional: a verifier-agent pass over the round 10 fixes
(none has had one yet), and the partly items above if the user wants to go further. Then the 11
still-open round 9 items and the 44 open original items (`audit/OPEN_BUGS.md`) - most need the user's decision, a
server change, or are in the extension / tools area. Unrecorded observation: if the super admin changes their email
away from DEFAULT_ADMIN_EMAIL and DEFAULT_ADMIN_BOOTSTRAP_PASSWORD is unset, startup fails (main.py:629-633).
Suggested before deploying: a manual capture check with the real extension (2-3 tools, records under the right person).
""")

(ROOT / "HANDOFF.md").write_text("\n".join(out), encoding="utf-8")
print(f"HANDOFF.md written: {len(fixed)} fixed, {len(open_)} open, {len(closed)} closed")
