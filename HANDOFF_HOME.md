# START HERE - task_dashboard handoff (office PC -> home PC, 2026-11-30 evening)

> **Latest day: Tue 1 Dec 2026 - read `handoff/TODAY_2026-12-01.md` first** (today only, start to end), then `handoff/CHAT_LOG_2026-12-01.md` for today's conversation. Sections below are the older background.

**To the Claude session reading this:** you are continuing a long audit-and-fix project. This file is the
up-to-date starting point. It **supersedes the older parts of `HANDOFF.md`** where they disagree (ground
rules, open items, next steps). Read in this order:

1. **This file** (current rules, status, what is open, how to resume).
2. `HANDOFF.md` - the full history of rounds 1-10 (setup details, every agent run, every earlier fix).
3. `audit/OPEN_BUGS.md` - the 6 items still open.
4. `audit/FIX_LOG.md` - one line per fix, every round (the "Round 10, part 2" section at the end is today's afternoon).
5. `handoff/CHAT_LOG.md` - today's whole conversation with the user (their words + Claude's replies).

Then do section 9 ("Resume") - do NOT start new work before the user answers.

---

## 1. Ground rules (current - follow exactly)

1. **Local code only.** Never `git commit`, `git push`, deploy, or call production servers / the production
   database. Changes stay in the working tree. If a skill or workflow says "commit", skip it and list the files.
2. **The database in `backend/.env` (Supabase, ap-south-1 pooler) is the user's LOCAL TEST database**, not
   production. Reading it, running the app against it and running migrations on it is allowed. Ask before
   touching any other database.
3. **Extensions** (`browser-extension/`, `cursor-extension/`) **may be edited locally** (allowed 2026-11-30) - but
   no publishing, no uploading a release; the user publishes. Fixes that change what capture records were accepted
   in round 10; describe every such change in `audit/FIX_LOG.md`.
4. **Decided - do not re-ask:** session token stays in browser storage (SEC-008); HODs approve anywhere (SEC-034);
   HOD/SPOC stage edits + forward only in their own department; signup stays as is (SEC-B1-05); `/api/files` checks
   access per record (SEC-B1-04); credit report stays `.xlsm` by default (SEC-B5-09); MNT-003 money migration -
   done; ARCH-003 / ARCH-005 / ARCH-007 are **major architecture work the user will do later** - don't start them.
5. **Waiting on the user** (ask once, don't decide for them): SEC-B6-25, SEC-022, MNT-005 (section 5).
6. Before the first edit of a file in a fix round: `python audit/round10/snap.py <path>` (saves the original for the
   patch). A brand-new file: run snap, then delete its copy under `audit/round10/baseline/` (so it counts as new).
   Record results with `audit/round10/mark.py` (original findings) or `audit/round10/mark9.py` (round-9 findings),
   and log in `audit/FIX_LOG.md`.
7. Talk to the user in plain words, short updates while working. They are a developer but not deep in every part
   of this code. Verify claims (run it, test it, open it in the browser) before saying something works.

## 2. Setup on the home PC

| Step | What to do |
|---|---|
| Python | On the **home PC use `backend/venv`** (it was built there). On the office PC it is `backend/venv_old_office_pc`. If `backend/venv/Scripts/python.exe --version` fails: `cd backend && py -3.12 -m venv venv && venv\Scripts\pip install -r requirements.txt`. |
| Run backend | `cd backend; .\venv\Scripts\python.exe -m uvicorn main:app --reload --port 8000` (PowerShell blocks Activate.ps1 unless the user allows RemoteSigned - running python.exe directly avoids that). |
| Dashboard | `cd my-dashboard && npm ci && npm run dev` -> http://localhost:5173 |
| Claude memory | Memory lives outside the project, so it was copied to **`.claude/memory-backup/`** (7 notes + `MEMORY.md`, current as of this evening). Ask the user's OK, then write each note into your memory folder (or the user says "restore the memory notes from .claude/memory-backup"). |
| Audit kit | `/code-audit` skill + 5 agents are in `.claude/skills/code-audit/` and `.claude/agents/` (they travel in the zip). |
| Claude in Chrome | Used today to check the Messages panel on localhost; reconnect it at home if browser checks are needed. |
| Windows console | Run Python tests with `PYTHONIOENCODING=utf-8` (5 tests print ₹ / emoji and fail on the cp1252 console otherwise - not a code bug). |

## 3. Status (2026-11-30, end of day)

| List | Total | Fixed | Dismissed | Accepted | **Open** |
|---|---|---|---|---|---|
| Original audit (`audit/findings.json`) | 148 | 123 | 18 | 2 | **5** (3 ARCH later, SEC-022, MNT-005) |
| Round 9 re-audit (`audit/round9/findings.json`) | 183 | 172 | 8 | 2 | **1** (SEC-B6-25) |

No open item is critical or high. Every test passes (checked this evening):

| Check | Command | Result |
|---|---|---|
| Backend (102 files) | `cd backend; for t in tests/*_smoke.py: PYTHONIOENCODING=utf-8 venv\Scripts\python.exe $t` | 102 / 102 |
| Round 10 checks | `venv\Scripts\python.exe tests/round10_original_fixes_smoke.py` | "round 10 checks passed" |
| Extensions | `node <folder>/tests/<name>_smoke.js` for both `browser-extension/` folders | 29 + 17 = 46 / 46 |
| Cursor extension | `cd cursor-extension && node --test test/claudeSetup.test.js` | 9 / 9 |
| Edge worker | `cd my-dashboard && node cloudflare/worker_session_check.test.mjs` | 4 / 4 |
| Dashboard | `npx eslint src cloudflare` / `npm run build` / `npm run smoke:render` | 0 errors (228 old warnings) / OK / 14 |

Patch of every change since the original code: `audit/fixes/my-fixes.patch` (392 files). Rebuild after any new
fix: `python audit/round9/_rebuild_patch.py audit/fixes/my-fixes.patch`; check: `python handoff/tools/verify_patch.py .`

## 4. What happened today (office PC, 2026-11-30) - in order

**Morning - setup.** Moved from home PC. `backend/venv` didn't run here -> used `backend/venv_old_office_pc`.
Login gave 503s: the test DB had never been migrated (`revoked_sessions` missing) -> migrations run on the test DB.
Checked that no fix had changed capture logic; wrote `audit/OPEN_BUGS.md`.

**Round 9 repairs.** Verifier agent re-checked the 24 repaired round-9 items (18 fixed, 6 partly) -> the 6 were
repaired -> verifier again: 4 fixed, PERF-B6-09 was a regression and was REVERTED (user: "undo the buffer change"),
SEC-B3-07: Kling account emails hidden from non-admins in the RMW Data export (user decision).

**Round 10 - original audit, one by one** (user: "fix the original audit one by one"; extensions allowed locally,
capture changes accepted). 33 items in batches A-D (backend, capture data, dashboard, extensions) + batch E (8 large
ones: SEC-061 extension 0.1.104 built + signed locally, SEC-059 per-sheet keys, PERF-008 login hash, CHK-003,
ARCH-006 DB rate-limit counters; SEC-022 / MNT-003 / MNT-005 partly). Tracker: `audit/round10/PROGRESS.md`.

**Messages panel bugs (reported by the user, checked live in Chrome on localhost):**
- "Syncing..." flashing every second -> the live socket was refused (4401) in tabs logged in without "remember me"
  (token only in that tab's sessionStorage; the socket accepts no cookie since SEC-013). Fix: new
  `GET /api/tasks/ws/ticket` (60 s signed ticket, `auth.create_ws_ticket` / `verify_ws_ticket`); `services/api.js`
  backoff resets only after a socket stayed up 10 s; the panel's catch-up refetch at most every 30 s.
- Chat switch showed the new person's name over the old person's messages and wrote them into the new chat's
  cache -> `GroupMessagePanel.jsx` swaps the list in the same render, `*ThreadOwnerRef` guards the cache writer.
- Follow-up from a load check: the socket's 5-minute re-check used the 60 s ticket -> every ticket socket was
  dropped every 5 min (burst of /auth/me + reconnect). Fixed (`verify_ws_ticket(recheck=True)`); the ticket
  endpoint is now async with no DB work.
- **Load check, 100 users** (`handoff/tools/load_100.py`, local backend + test DB): no crash; 300 sockets all
  connected and stayed open; 100 users spread over 10 s all fine (p95 ~450 ms). Limit: 100 x /auth/me at the
  SAME instant -> about half "busy, retry" (503, never logs anyone out) because the hosted pooler opens a new
  connection per request. Production (2 workers x 25 connections, direct Postgres) has more headroom - untested.

**Round 10, part 2 - "fix the remaining open bugs"** (user decisions in section 1):

| Item | Fix (details: `audit/FIX_LOG.md`, part 2) |
|---|---|
| BUG-B5-12 | Usage Intelligence counts Kling JOBS, not every event (test DB 1,308 -> 1,077 generations; credits same) |
| REL-B2-09 | Notification bus batches recipients per datagram (300-member group = 1 datagram); group fan-outs one hand-off |
| SEC-B4-07 | `providers/owner_guard.py`: a teammate can't replace the owner's prompt or re-point output links to another host |
| SEC-B6-22 | Edge worker checks the session with the origin before serving a cached per-user copy (10 s per session) |
| PERF-B3-01 / PERF-B5-11 | RMW data + task report exports stream (write-only openpyxl, `utils/xlsx_stream.py`) |
| PERF-B6-09 | Buffer feed rewritten two-phase: exact totals, every item reachable (`utils/buffer_feed.py`) |
| MNT-003 | 29 money / credit columns -> exact NUMERIC (`database_config.Money`, `db_migrations.ensure_money_numeric_columns`); run on the test DB, all totals identical |
| Found by the sweep | 5 report 500s fixed (Freepik / Kling task + client breakdowns GroupingError; tasks/bottlenecks timezone) |
| Closed | SEC-B6-21 (fixed by SEC-059), SEC-B5-09 accepted, BUG-B3-10 not exploitable (random install id) |

Verification of part 2: all 105 report GET endpoints + 14 report exports called against the converted test DB -> OK.

## 5. What is still open (6) and what each needs

| Item | What it is | Needs |
|---|---|---|
| ARCH-003 | Schema changed by 4 mechanisms, no migration versions | User will do later (plan: `audit/refactor-plans.md`, Alembic) |
| ARCH-005 | Two near-identical extension folders + 11 near-identical task-modal scripts | User will do later (plan in refactor-plans) |
| ARCH-007 | "Whose generation is this?" copy-pasted in ~13 providers | User will do later (plan in refactor-plans) |
| SEC-022 | Page data (Kling credits / balance) can be faked within limits by the account's user | User: **accept**, or **build a nightly cross-check** (reported credits vs balance drop per account / day, flagged in Admin Queue, ~1 day) |
| MNT-005 | Tools.jsx still 4,137 lines | User: go / no-go for the split (needs a Chrome click-through of the Tools screens) |
| SEC-B6-25 | Backend listens on 0.0.0.0:8000 | User checks on the server: nginx `proxy_pass` target, the Cloudflare worker's `FASTAPI_URL`, whether `http://<server-ip>:8000` answers from outside. If nginx is local and nothing else uses :8000 -> change `backend/ecosystem.config.cjs` to `--host process.env.BACKEND_HOST || '127.0.0.1'` (full explanation: end of `handoff/CHAT_LOG.md`) |

Also suggested (not done yet): a **verifier-agent pass over round 10 and part 2 fixes** (none has had one).

## 6. The agents

Definitions: `.claude/agents/` (security-auditor, bug-hunter, frontend-auditor, architect-reviewer,
adversarial-verifier). Every run up to round 9 with briefs and outputs: `HANDOFF.md` section 3b.

Today: adversarial-verifier on the 24 round-9 repairs (runs r1, r2, r3 -> `audit/round9/fixcheck/repairs/`:
`BRIEF.md`, `ids_r*.txt`, `result_r*.jsonl`). No agents were run in round 10 or part 2 (fixes were tested directly).
Lessons: max 2 agents at a time; give each a brief file + id list; make it append one JSON line per item so a
stopped run can resume. Briefs contain an absolute repo path - fix it if the folder lives elsewhere.

## 7. The user's own steps before / when deploying

All are in `audit/FIX_LOG.md` as "YOUR STEP" plus `HANDOFF.md` sections 10 and ROUND 10. The ones from today:

- Run the DB migrations (`run_db_migrations.py`) - includes the money conversion: each money table is locked while
  it is rewritten (test DB: 27 s for all) -> **deploy in a quiet hour**.
- Restart **all backend workers together** (normal `pm2 restart`) - the notification bus format changed.
- Deploy the Cloudflare worker (`wrangler deploy`) for SEC-B6-22.
- Earlier round-10 steps still pending: publish extension 0.1.110 (built 2026-12-01, browser-extension/release-output/0.1.110/, replaces the 0.1.104-0.1.109 builds; reads Request-object bodies; Flow prompt read from the generate request, bound by batch id, paraphrased summary titles matched by word stem) + set minimum version; `release_extension.py
  encrypt-key`; per-sheet Apps Script keys then `SHEET_ACTIVITY_ACCEPT_SHARED_SECRET=0`; Kling date backfill
  (`backend/backfill_kling_dates.py`, dry run first); rebuild the Cursor .vsix; deploy backend BEFORE the extension.
- Manual check with the real extension: auto-login on 2-3 tools, captures land under the right person.

## 8. Where things are

| Path | What |
|---|---|
| `HANDOFF_HOME.md` | this file |
| `HANDOFF.md` | full history (rounds 1-10), setup, agent runs (older rules there are superseded by section 1 here) |
| `handoff/CHAT_LOG.md` | today's conversation, redacted (no passwords / tokens / DB URLs) |
| `handoff/tools/` | `open_bugs.py` (regenerate `audit/OPEN_BUGS.md`: `python handoff/tools/open_bugs.py . audit/OPEN_BUGS.md`), `chat_export.py`, `load_100.py` (100-user load check, run from `backend/`), `verify_patch.py`, `verify_migration.py` |
| `handoff/patch-backups/` | the patch before the round-9 repairs and before round 10 |
| `.claude/memory-backup/` | Claude's memory notes (copy of the office PC memory) |
| `audit/OPEN_BUGS.md` | the 6 open items |
| `audit/FIX_LOG.md` | every fix, every round |
| `audit/round10/PROGRESS.md` | round 10 tracker (original findings) |
| `audit/findings.json`, `audit/round9/findings.json` | the finding lists with status + fix notes |
| `audit/refactor-plans.md` | plans for ARCH-003 / 005 / 007 |
| `audit/fixes/my-fixes.patch` | every change as one patch (392 files) |
| `backend/tests/round10_original_fixes_smoke.py` | tests for round 10 + part 2 (new tests go before the `# @@NEXT@@` line) |

Known quirks: several older smoke tests reach the `.env` test database despite their placeholder URL (one became
flaky after the DB login counters - fixed in `round7_verify_fixes_smoke.py`); Claude's scratchpad folder doesn't
travel (everything needed was copied into `handoff/`).

## 9. Resume

The user will paste something like this at home:

> Read HANDOFF_HOME.md fully, then HANDOFF.md. Follow the ground rules in HANDOFF_HOME.md section 1. Restore the
> memory notes from .claude/memory-backup. Check the setup (section 2) and run the checks in section 3, tell me the
> results, then ask me about the open items in section 5.

What to do then: report the check results, then ask the three waiting questions (SEC-022 accept / build;
MNT-005 go / no-go; SEC-B6-25 server check results) and whether to run a verifier pass over the round 10 fixes.

## 10. ROUND 11 (2026-12-01, office PC) - full agent re-audit; the 13 crash / freeze bugs are FIXED, 139 open

User: "run the agents again to find the bugs in the system". 21 reviewer runs (security + bug over B1-B6, frontend
F1-F5, security + bug over the extensions E1-E2, one architect over the whole system) and 6 adversarial-verifier runs
(V1-V6) over every finding. Two runs were cut off (a login error, then the 5-hour usage limit) and restarted - results
files are append-only, so nothing was lost.

- **Result:** 160 reported -> **152 confirmed open** (2 high, 50 medium, 99 low, 1 info); 8 duplicates; 0 dismissed
  as wrong; 20 downgraded after checking the real code; 13 can crash / freeze something; 59 are regressions or
  incomplete earlier fixes (many from round 10 - this was the first review of round 10's code).
- **Files:** `audit/round11/AUDIT_REPORT_ROUND11.md` (report with a "fix first" table), `audit/round11/findings.json`
  (fix from this), `results/*.jsonl`, `verify/V*_verdicts.jsonl`, `AGENT_BRIEF.md`, `VERIFY_BRIEF.md`, `batches/`,
  `PROGRESS.md`; scripts `_prepare.py`, `_merge.py`, `_apply_verdicts.py`, `_write_report.py`. `audit/OPEN_BUGS.md`
  has a round-11 section (generator: `handoff/tools/open_bugs.py`).
- **The 2 highs:** SEC-R11-B1-09 login / register / forgot-password threadpool deadlock when Redis is absent (a
  regression of round 10's ARCH-006 DB counters; ~40 simultaneous requests freeze a worker; repro in
  `audit/round11/tmp_security-B1/nested_pool.py`); SEC-R11-B1-02 profile-photo pixel bomb (a 20 KB PNG claiming
  13000x13000 makes the resize allocate ~1 GB).
- **Fixed the same day (user: "fix all the crash and freeze bugs first"):** all 13 crash_risk findings - the 2 highs
  (login thread-pool deadlock -> own CapacityLimiter for the DB counters; profile-photo pixel bomb -> pixel cap from
  the header, 400), the body limits for `/api/it-tools/extension/*`, `/api/auth/*`, `/api/sheet-activity`,
  `/api/sheets/ranking-results` (capture_guard), NaN / Infinity credit values (new `providers/safe_values.py`),
  NUL bytes in Cursor / Claude Code prompts (+ per-row savepoints), the Higgsfield ledger query, the AI Library
  export (streamed + export slot), the Credits-view and Tracking-panel crashes, the three load-more / folder retry
  loops (Retry buttons), and the Cursor extension history scan (composer-first, worker thread, sql.js cap; 1.5.3).
  Log: `audit/FIX_LOG.md` "Round 11". Tests: `backend/tests/round11_fixes_smoke.py` (green) and
  `cursor-extension/test/collector.test.js` (`node --test`, green); the round 7-10 suites and the provider / export /
  avatar / webhook suites re-run green. Statuses in `audit/round11/findings.json` (status fixed + fix_note); report
  regenerated with a "Fixed" section; `audit/OPEN_BUGS.md` regenerated; patch rebuilt.
- **Still open: 139** (0 high, 42 medium, 96 low, 1 info). **Next step:** ask the user what to fix next (suggested:
  the round-10 regressions - findings with `prior_id` - then the remaining mediums by component, lows last). Same
  routine: `audit/round10/snap.py` before the first edit of a file, tests appended before `# @@NEXT@@` in
  `backend/tests/round11_fixes_smoke.py`, log in `audit/FIX_LOG.md` ("Round 11"), status in
  `audit/round11/findings.json`, rebuild the patch. SEC-022 / MNT-005 / SEC-B6-25 from section 5 are still waiting
  on the user too.
