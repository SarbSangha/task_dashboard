# Fix-check brief: the 24 repairs made after the round 9 lows fix-check

You are checking REPAIRS, not auditing from scratch. Repo root: `d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard`
(backend = FastAPI/SQLAlchemy in `backend/`, dashboard = React/Vite in `my-dashboard/`).
SKILL_DIR is `d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard\.claude\skills\code-audit`.

## Background
On 2026-11-30 an earlier verifier run checked every round 9 "low" fix. It found 3 regressions and 21 "partly"
items. All 24 were then repaired, and those repairs have tests but have NOT been re-checked. That is your job.

## Ground rules
- Read-only on source code. Never edit files under backend/ or my-dashboard/.
- Never call any network service, production server or database. `backend/.env` points at a real Supabase
  database: do NOT start the server, run migrations, or run any script that loads `.env` / connects to it.
  Local tests are fine (they use SQLite in memory and set their own placeholder DATABASE_URL):
  `cd backend && PYTHONIOENCODING=utf-8 venv_old_office_pc/Scripts/python.exe -W ignore tests/<file>.py`
  (on this PC the working venv is `venv_old_office_pc`, NOT `venv`).
- The browser extension and cursor-extension are out of scope.

## Inputs
- Your ID list: `audit/round9/fixcheck/repairs/ids_<X>.txt` (one finding id per line).
- Each finding is in `audit/round9/findings.json` (a JSON array). Use its `file`, `line`, `locations`,
  `evidence`, `trigger`, `impact`, `fix`, and `fix_note`. The part of `fix_note` after
  "| Verifier 2026-11-30:" describes the repair you are checking.
- What the earlier verifier said (the problem that was repaired): `audit/round9/fixcheck/lows/all_results.json`
  and `audit/round9/fixcheck/lows/result_*.jsonl` - look up your id there and read its `reason` and `repair`.
- Original code before any round 9 fix: `audit/baseline/files/<same path>` when a copy exists.
- Change log: `audit/FIX_LOG.md`, section "Round 9 lows - adversarial fix-check" (2026-11-30).
- Tests: `backend/tests/round9_lows_smoke.py` (the repair tests are at the end).

## For each finding, decide
1. Does the repair close what the earlier verifier said was still wrong, AND the original problem?
   Re-run the earlier `repair` request and the finding's `trigger` mentally against the current code.
   Check every location, not only the first.
2. Did the repair break anything: callers whose arguments or return values changed, a frontend that now gets a
   different response, a removed feature, a new crash path (None, empty list, missing key, wrong type),
   a lock order that can deadlock, a query that no longer filters, a stale-response guard that now drops the
   right response.
3. Does it change data capture (what gets recorded from the tools, and when)? The owner's rule: it must not.
   If it does, say so in `capture_impact`.
4. Is the fix_note honest (says "Left: ..." when only part was done)?

Verdicts:
- `fixed`: closes the problem, no regression found.
- `partly`: real improvement but part of the trigger still works, or a location was missed.
- `not_fixed`: the trigger still works as before.
- `regression`: the repair breaks something that worked before (say exactly what and how to trigger it).

## Output (save as you go)
Append ONE JSON line per finding to `audit/round9/fixcheck/repairs/result_<X>.jsonl` IMMEDIATELY after deciding
it (do not batch them up at the end; you may be stopped early). Shape:
`{"id": "...", "verdict": "fixed|partly|not_fixed|regression", "reason": "evidence with file:line", "repair": "concrete change needed (empty if fixed)", "capture_impact": "none | what changes"}`
If the result file already has lines (a restart), skip ids already in it.

Be skeptical but precise: do not mark `partly`/`regression` without a concrete file:line and trigger.
Don't spend more than a few minutes per finding. Your final message: counts per verdict and the ids that are
not `fixed`, one line each.
