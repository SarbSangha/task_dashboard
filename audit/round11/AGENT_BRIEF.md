# Round 11 audit - brief for every reviewer agent

ROOT (repo root): `d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard`
SKILL_DIR: `d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard\.claude\skills\code-audit`
Read `SKILL_DIR/references/expert-mindset.md` and your checklist before starting.

## The system
RMW EYE: FastAPI backend (`backend/`, Python 3.12, SQLAlchemy 2, psycopg 3, Postgres via a pooler, Redis optional;
production = 2 uvicorn workers behind nginx, background sweeps in the FastAPI lifespan), a React 18 + Vite
dashboard (`my-dashboard/`, plus a Cloudflare edge worker `my-dashboard/cloudflare/worker.js`), Chrome MV3
extensions (live tree: `browser-extension/tool-hub-autologin-updater-test/`) and a Cursor / VS Code extension
(`cursor-extension/`). **Extensions are IN scope this round.**

## This is a re-audit (round 11, after 10 fix rounds)
- `audit/round11/existing_findings_compact.txt` lists all 331 earlier findings (original audit + round 9) with
  status. Full details: `audit/findings.json`, `audit/round9/findings.json`.
- Same issue as an earlier one -> set `"prior_id": "<ID>"`. An earlier finding marked **fixed** that is still
  broken, or whose fix introduced a new bug -> report it with `prior_id` and say "fix incomplete" / "regression"
  in `impact`. Don't re-report earlier open / accepted / dismissed items unless they are worse than recorded.
  NEW issues are what matters most.
- **Round 10 changed a lot of code that no reviewer has looked at yet - give it extra attention.** Its log is the
  "Round 10" sections of `audit/FIX_LOG.md` (one line per fix, naming the files). Notable new pieces:
  WS ticket (`backend/auth.py` create_ws_ticket / verify_ws_ticket, `/api/tasks/ws/ticket` in tasks_router.py),
  `utils/db_counters.py` (rate limits in the DB), `utils/login_hash.py`, `utils/ticket_claims.py`,
  `providers/normalize_retry.py`, `providers/owner_guard.py`, `utils/xlsx_stream.py` (write-only exports),
  `utils/buffer_feed.py` (two-phase feed), `utils/notification_bus.py` publish_many (batched datagrams),
  `database_config.Money` + `db_migrations.ensure_money_numeric_columns` (Float -> NUMERIC), the edge worker's
  session check, `services/api.js` realtime ticket / backoff, `GroupMessagePanel.jsx` thread switching,
  `utils/visiblePoll.js`, the extensions' queue locks (background-main.js, background-chatgpt-capture.js).

## What the user wants most
**Bugs - especially anything that can crash or freeze the backend**: unhandled exceptions -> 500s on common
paths, worker crash / OOM, blocking the event loop (sync DB / IO inside `async def`), connection-pool exhaustion or
connections held across slow IO, startup / lifespan failures, unbounded loops / memory, deadlocks, background jobs
that die silently or spin, wrong numbers in reports. **Dashboard**: render crashes / white screen, unhandled
promise rejections, effect loops, stale-response races, leaks (listeners, intervals, sockets), broken flows.
**Extensions**: lost or duplicated capture events, races in storage read-modify-write, unbounded storage / queues,
messages accepted from untrusted senders, service-worker lifecycle bugs (state lost on restart), leaks.
Security issues too, but bugs / crashes first.

## Rules
- READ-ONLY. Never modify source files. Do not start the server. Do not call the network.
- **Never connect to any database.** Importing backend modules loads `backend/.env` (the user's test database) -
  so don't import backend code. Read code instead. Small standalone checks are fine (`python -c` with no backend
  imports, or `node -e`). Python on this PC: `backend/venv_old_office_pc/Scripts/python.exe`.
- Skip node_modules, venv, venv_old_office_pc, dist, __pycache__, audit/, handoff/, release-output/, and the old
  extension tree `browser-extension/tool-hub-autologin/` (a near-copy of the live one).
- Every finding needs file, line, quoted evidence (max ~6 lines) and a concrete trigger. No evidence -> no finding.
- Severity per `SKILL_DIR/references/scoring.md`; honest confidence (confirmed / likely / possible).
- Never print a real secret value (first 4 chars + `****`).
- `component` must be EXACTLY one of the component names in your batch file (the `## ` headings); `layer` must
  match it. Set `effort` and `exposure` on every finding.

## Output - SAVE AS YOU GO
**As soon as you have confirmed a finding, append it immediately** as ONE line of JSON to the results file named
in your prompt (`audit/round11/results/<name>.jsonl`), e.g. a heredoc piped to
`backend/venv_old_office_pc/Scripts/python.exe -c "import json,sys; f=json.load(sys.stdin);
open(PATH,'a',encoding='utf-8').write(json.dumps(f, ensure_ascii=False)+'\n')"`. Never wait until the end. Before
starting, read your results file if it exists and skip ids already in it (you may be a restarted run).
Aim for the most serious ~10-20 findings in your batch, then stop. Work in short steps (small greps and file
slices, not whole huge files). Shape of each line:
```json
{"id": "<PREFIX>-R11-<batch>-NN", "title": "...", "category": "security|bug|leak-secret|leak-resource|performance|scalability|reliability|architecture|maintainability",
 "severity": "critical|high|medium|low|info", "confidence": "confirmed|likely|possible",
 "component": "...", "layer": "backend|frontend|infra", "file": "backend/x.py", "line": 42,
 "locations": ["optional more file:line"], "evidence": "...", "trigger": "...", "impact": "...",
 "fix": "...", "verify": "...", "effort": "S|M|L", "exposure": "public|authenticated|internal",
 "cwe": "CWE-...", "prior_id": "optional earlier ID", "crash_risk": true}
```
`crash_risk: true` when it can crash / freeze the backend, white-screen the dashboard, or break capture.
ID prefixes: SEC, BUG, LEAK, PERF, CHK, REL, ARCH, MNT.

Your final message (returned to the lead) must be SHORT: the results path, counts by severity, how many have
crash_risk, and the 5 most important titles. Do not paste the JSON.

## File hygiene (several agents share the machine)
Don't create helper scripts with generic names anywhere shared. Append with an inline one-liner that names YOUR
results file explicitly, or put helpers in `audit/round11/tmp_<your results name>/`. Only APPEND to your own
results file; never rewrite or delete lines in any results file.
