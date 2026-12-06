# Round 9 audit - brief for every reviewer agent

ROOT (repo root): `d:\task_dashboard (4) (2)\task_dashboard`
SKILL_DIR: `d:\task_dashboard (4) (2)\task_dashboard\.claude\skills\code-audit`
Read `SKILL_DIR/references/expert-mindset.md` and your checklist before starting.

## The system
RMW EYE: FastAPI backend (`backend/`, Python 3.12, SQLAlchemy 2, Postgres via a pooler, Redis optional;
production = 2 uvicorn workers behind nginx, background sweeps in the FastAPI lifespan) and a React 18 + Vite
dashboard (`my-dashboard/`). FastAPI 0.165 / Starlette 1.10. Browser extensions are OUT of scope this round.

## This is a re-audit (round 9, after 8 fix rounds)
- `audit/round9/existing_findings_compact.txt` lists all 148 earlier findings with status
  (fixed / open / dismissed / accepted). Full details: `audit/findings.json`.
- If a finding of yours is the same issue as an earlier one, set `"prior_id": "<ID>"`. If an earlier
  finding marked **fixed** is still broken or the fix introduced a new bug, report it with `prior_id` and
  say so in `impact` ("fix incomplete" / "regression"). Don't spend time re-reporting earlier **open** items
  unless they are worse than recorded. NEW issues are what matters most.
- Shared helpers from the fixes (good to check for misuse): utils/url_safety.py, utils/session_user.py,
  utils/permissions.py, services/job_lease.py, utils/safe_fetch.py, utils/db_locks.py, utils/capture_guard.py,
  utils/xlsx_safe.py, utils/receipts.py, my-dashboard/src/utils/safeUrl.js.

## What the user wants most
**Bugs - especially anything that can crash or freeze the backend**: unhandled exceptions -> 500s on common
paths, worker crash / OOM, blocking the event loop (sync DB/IO inside `async def`), DB connection-pool
exhaustion or connections held across slow IO, startup/lifespan failures, unbounded loops/recursion/memory,
deadlocks, background jobs that die silently or spin. **Dashboard**: render crashes / white screen
(null/undefined from API data, missing error boundaries), unhandled promise rejections, infinite re-render or
effect loops, stale-response races, memory leaks (listeners, intervals, sockets), broken flows.
Security issues too, but bugs/crashes first.

## Rules
- READ-ONLY. Never modify source files. Do not start the server, do not call the network or production.
  You may run small Python checks with `backend/venv/Scripts/python.exe` (set
  `DATABASE_URL=postgresql://p:p@localhost:5432/p`) or `node` to confirm a behaviour.
- Skip node_modules, venv, venv_old_office_pc, dist, __pycache__, audit/.
- Every finding needs file, line, quoted evidence (max ~6 lines) and a concrete trigger. No evidence -> no finding.
- Severity per `SKILL_DIR/references/scoring.md`; honest confidence (confirmed / likely / possible).
- Never print a real secret value (first 4 chars + `****`).
- `component` must be EXACTLY one of the component names in your batch file (the `## ` headings);
  `layer` must match it. Set `effort` and `exposure` on every finding.

## Output - SAVE AS YOU GO
An earlier run lost all work when the agents stalled. So: **as soon as you have confirmed a finding, append it
immediately** as ONE line of JSON to the results file named in your prompt (`audit/round9/results/<name>.jsonl`),
e.g. with a heredoc piped to `backend/venv/Scripts/python.exe -c "import json,sys; f=json.load(sys.stdin);
open(PATH,'a',encoding='utf-8').write(json.dumps(f, ensure_ascii=False)+'\n')"`. Never wait until the end.
Keep the review focused: aim for the most serious ~10-20 findings in your batch, then stop. Work in short
steps (small greps and file slices, not whole huge files at once). Shape of each line:
```json
{"id": "<PREFIX>-<batch>-NN", "title": "...", "category": "security|bug|leak-secret|leak-resource|performance|scalability|reliability|architecture|maintainability",
 "severity": "critical|high|medium|low|info", "confidence": "confirmed|likely|possible",
 "component": "...", "layer": "backend|frontend|infra", "file": "backend/x.py", "line": 42,
 "locations": ["optional more file:line"], "evidence": "...", "trigger": "...", "impact": "...",
 "fix": "...", "verify": "...", "effort": "S|M|L", "exposure": "public|authenticated|internal",
 "cwe": "CWE-...", "prior_id": "optional earlier ID", "crash_risk": true}
```
`crash_risk: true` when it can crash/freeze the backend process or white-screen the dashboard.
ID prefixes: SEC, BUG, LEAK, PERF, CHK, REL, ARCH, MNT.

Your final message (returned to the lead) must be SHORT: the results path (.jsonl), counts by severity, how many
have crash_risk, and the 5 most important titles. Do not paste the JSON.

## Scanner leads (confirm in code before reporting; scanners are leads, not findings)
- bandit B608 SQL built from strings: backend/routers/reports_router.py:3249; B610 extra(): backend/utils/credit_report/dashboard_workbook.py:1658
- bandit B310 urlopen scheme: backend/providers/chatgpt/media.py:99
- bandit B324 sha1/md5 (likely non-security ids; dismiss unless used for secrets): it_tools_router.py:2556/2575, tasks_router.py:3724/4069/6161, reports_router.py:3916, notification_bus.py:48, sheets/ranking_sync.py:73
- bandit B110/B112 (25+4 try/except pass/continue) - check whether any of them hides a crash on a hot path
- npm audit my-dashboard: 0 vulnerabilities. pip-audit: failed (network) - not checked.

## IMPORTANT - file hygiene (several agents share the machine)
Do NOT create helper scripts with generic names in the shared scratchpad - other agents overwrite them and
findings end up in the wrong file. Append with an inline one-liner (`python -c` + heredoc on stdin) that
names YOUR results file explicitly, or put any helper in `audit/round9/tmp_<your results name>/`. Only APPEND
to your own results file; never rewrite or delete lines in any results file.
