# Fix-check brief: round 9 "lows" batch

You are checking FIXES, not auditing from scratch. Repo root: `d:\task_dashboard (4) (2)\task_dashboard`
(backend = FastAPI/SQLAlchemy in `backend/`, dashboard = React/Vite in `my-dashboard/`).
SKILL_DIR is `d:\task_dashboard (4) (2)\task_dashboard\.claude\skills\code-audit`.

## Ground rules
- Read-only on source code. Never edit files under backend/ or my-dashboard/.
- Never call any network service, production server or database. Local reading only; you may run
  local tests: `cd backend && PYTHONIOENCODING=utf-8 venv/Scripts/python.exe tests/<file>.py`.
- The browser extension is out of scope.

## Inputs
- Your ID list: `audit/round9/fixcheck/lows/ids_<X>.txt` (one finding id per line).
- Each finding is in `audit/round9/findings.json` (a JSON array). Use its `file`, `line`, `locations`,
  `evidence`, `trigger`, `impact`, `fix`, and especially `fix_note` (what was changed).
- Original code before the fixes: `audit/baseline/files/<same path>` when a copy exists. Compare it with the
  current file to see the change. If there is no baseline copy, read the fix_note and the current code.
- Change log: `audit/FIX_LOG.md` (entries dated 2026-11-29 cover this batch).
- Tests for this batch: `backend/tests/round9_lows_smoke.py`.

## For each finding, decide
1. Does the change actually close the problem described (re-run the `trigger` mentally against the current code)?
   Look at every location the finding lists, not only the first one.
2. Did the change break anything: callers whose arguments or return values changed, a frontend that now gets a
   different response, a removed feature, a new crash path (None, empty list, missing key, wrong type),
   a lock that can deadlock, a query that no longer filters, a stale-response guard that now drops the right response.
3. Is the fix_note honest (e.g. it says "partly" when only part was done)?

Verdicts:
- `fixed`: closes the problem, no regression found.
- `partly`: real improvement but part of the trigger still works, or a location was missed.
- `not_fixed`: the trigger still works as before.
- `regression`: the change breaks something that worked before (say exactly what and how to trigger it).

## Output (save as you go)
Append ONE JSON line per finding to `audit/round9/fixcheck/lows/result_<X>.jsonl` IMMEDIATELY after deciding it
(do not batch them up at the end; you may be stopped early). Shape:
`{"id": "...", "verdict": "fixed|partly|not_fixed|regression", "reason": "evidence with file:line", "repair": "concrete change needed (empty if fixed)"}`
If the result file already has lines (a restart), skip ids already in it.

Be skeptical but precise: do not mark `partly`/`regression` without a concrete file:line and trigger.
Don't spend more than a few minutes per finding. Your final message: counts per verdict and the ids that are
not `fixed`, one line each.
