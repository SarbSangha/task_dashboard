# HANDOFF - code audit and bug fixing on task_dashboard

> **Newer file: read `HANDOFF_HOME.md` first** (2026-11-30 evening). It has the current ground rules, status and open
> items; where this file disagrees (e.g. "don't touch the extension", "ARCH plan only"), HANDOFF_HOME.md wins.

_Last updated 2026-11-30. Regenerate with `python audit/_write_handoff.py` (the tables are built from `audit/findings.json`)._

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

The user built a custom audit kit: **source** `D:\Sarbjeet Singh\Skill\code-audit-kit` (on the office PC).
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
   `cd backend && py -3.12 -m venv venv && venv\Scripts\pip install -r requirements.txt`
   If only another Python is installed (the home PC had only 3.14): `winget install --id Python.Python.3.12 --scope user`,
   then `%LOCALAPPDATA%\Programs\Python\Python312\python.exe -m venv venv`. (Home PC, 2026-11-27: done; the
   office venv was kept as `backend/venv_old_office_pc`.)
   **Which venv works where (checked 2026-11-30):** on the OFFICE PC (Windows user Admin) use
   `backend/venv_old_office_pc` - `backend/venv` is the home PC's and fails there with "No Python at ...". On the HOME
   PC use `backend/venv`. Keep both folders. Run the backend without activating:
   `cd backend; .\venv_old_office_pc\Scripts\python.exe -m uvicorn main:app --reload --port 8000` (office PC).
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

Overall score **93/100, grade C** (weighted by lines of code).

| Severity | Fixed | Left (open) | Closed without a fix |
|---|---|---|---|
| Critical | 1 | 0 | 0 |
| High | 19 | 0 | 3 |
| Medium | 44 | 4 | 15 |
| Low | 58 | 2 | 2 |
| **Total (148)** | **122** | **6** | **20** |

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

## 7. How to check everything still works

```bash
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

## 8. Every fixed bug and how it was fixed

### Rounds 1-3 - critical and high (20)

| ID | Sev | Problem | How it was fixed |
|---|---|---|---|
| SEC-001 | critical | Any *.workers.dev / *.onrender.com page is trusted as the dashboard: it can retarget the extension API base and steal the real session token (and receive all c… | Extension trusts only exact dashboard hosts (no *.onrender.com / *.workers.dev / *.ritzmediaworld.* wildcards), reads the session cookie only for the validated server, cleans a poisoned stored apiBase at startup. Both extension folders. Test: tests/dashboard_origin_smoke.js |
| ARCH-002 | high | Background sweeps have no claim/lease: with 2 uvicorn workers every outbox row, report schedule and asset mirror runs twice | Generic background_job_leases table + @singleton_job on all 9 lifespan job cycles: one worker runs each job, takeover when the owner dies; report schedules are claimed (next_run_at advanced) before sending. Test: round3_fixes_smoke.py |
| BUG-003 | high | 23 async def task handlers run synchronous SQLAlchemy work on the event loop | 20 task handlers are plain def (threadpool) with cache invalidation via _await_from_thread; OTP/auth-link, Cursor CSV, release publish and sound upload DB work moved to run_in_threadpool. Guard test no_event_loop_db_smoke.py fails on any new async route doing DB work on the loop (it flags all 20 originals). \| Round 7… |
| CHK-001 | high | Auth dependencies in tasks/approvals/drafts/archive/activity swallow every exception into 401, and the SPA logs users out on any 401: DB/Redis overload becomes… | One shared get_optional_session_user (utils/session_user.py) for tasks/drafts/archive/activity: only a real 401 means 'no user', pool/Redis errors reach the 503 handlers; the dashboard confirms with /api/auth/me before logging out. Test: round3_fixes_smoke.py |
| LEAK-002 | high | Asset mirror sweeps load whole provider videos into memory (response.content) with no size cap, inside the web process | Mirrors stream into a SpooledTemporaryFile and upload with put_fileobj; declared and streamed size capped. Test: round3_fixes_smoke.py |
| SEC-002 | high | Unauthenticated employee directory: /api/auth/department/{name}/users | /api/auth/department/{name}/users requires login (/departments stays public for the Register page). Test: backend/tests/link_safety_smoke.py |
| SEC-003 | high | Dashboard-only launch gating is client-side only: /extension/credential returns decrypted password and all 2FA backup codes without a launch ticket | Ticket mandatory + bound to user/tool, web-page origins refused, single-seat tools give the password only to the current seat holder. Remaining by design: an assigned employee scripting outside the browser can still read their own tool's shared password (needs a server-side login design to remove). |
| SEC-006 | high | Unauthenticated POST /upload lets anyone store unlimited arbitrary files in the company R2 bucket | POST /upload requires login, has a size limit (UPLOAD_MAX_BYTES) and stores HTML/SVG/XML/JS as downloads. Test: file_access_smoke.py |
| SEC-007 | high | Unauthenticated thumbnail and folder-zip endpoints read whole objects into memory and run ffmpeg/Pillow on attacker-uploaded content | Thumbnail checks the object size before reading it; ffmpeg limited to local files; folder zip capped (items/bytes) and built in a temp file. Test: file_access_smoke.py |
| SEC-009 | high | IDOR: any employee can fetch the decrypted password of any credential via credential_id | /extension/credential resolves only the caller's assigned credential; a foreign credential_id gets 403. Test: backend/tests/credential_access_smoke.py |
| SEC-010 | high | Unauthenticated gzip bomb on Claude Code OTLP endpoint: the body is decompressed without a limit before the token is checked | OTLP token checked before the body is read; body read in chunks to the limit; gzip decompression capped. Test: backend/tests/otlp_body_limits_smoke.py |
| SEC-012 | high | Legacy /api/approvals router lets any logged-in user approve/reject any task and list every submitted task | Legacy /api/approvals router unmounted in main.py. Test: link_safety_smoke.py |
| SEC-013 | high | Cross-site WebSocket hijacking / CSRF: cookie-authenticated notification socket and body-less POSTs have no Origin or CSRF check while the session cookie is Sa… | Notifications WebSocket accepts only the rmw-token subprotocol (no cookie / query fallback), so another site can't open it with the user's cookie. Test: round3_fixes_smoke.py |
| SEC-014 | high | Tool launch response ships the shared account decrypted login, 2FA backup codes and API key to every assigned user browser, even for extension-autofill tools | Launch response no longer contains backupCodes, apiKey or notes; login/password only for manual-launch tools. Test: credential_access_smoke.py Round 2: the launch response's extensionTicket can no longer be swapped for the password from a web page - /extension/credential\|totp\|otp\|auth-link require a chrome-extensio… |
| SEC-015 | high | Stored URLs rendered as href / window.location target without scheme check (javascript: links -> stored XSS) | safeHref() on 21 dashboard links + OpenOutputPage/assistant/preview; server refuses javascript:/data:/vbscript: task links (422), drops them from attachments, resolve_output_url returns http(s) only. Test: link_safety_smoke.py |
| SEC-028 | high | SSRF in background asset mirrors: any URL from a captured payload is fetched server-side with no host allowlist, followed redirects and no size limit | utils/safe_fetch.fetch_to_spool used by all 4 asset mirrors: http(s) + public hosts on every hop, connected peer IP re-checked, size cap (MIRROR_MAX_BYTES). Test: round3_fixes_smoke.py |
| SEC-029 | high | Unauthenticated media-push endpoints let anyone replace a generation stored asset and set its canonical URL | All 6 media-push endpoints require login and ownership / tool assignment (providers/capture_access.py); javascript: URLs already blocked by the *_url guard. Test: round3_fixes_smoke.py |
| SEC-044 | high | Edge worker reflects any *.workers.dev / *.onrender.com / localhost / 192.168.* origin with credentials, compares the purge secret non-constant-time, and marks… | Edge worker: exact configured origins only (localhost only with ALLOW_LOCALHOST_ORIGINS=true), private Cache-Control for per-session responses, constant-time purge secret compare. |
| SEC-061 | high | SEC-001 fix is not released: manifest version unchanged (0.1.103) and the signed release-output/extension.zip still contains the *.workers.dev / *.onrender.com… | Round 10 (2026-11-30): Extension versions raised (updater 0.1.103 -> 0.1.104, tool-hub-autologin 0.1.91 -> 0.1.92). release_extension.py build refuses any .js that trusts a whole hosting domain (DASHBOARD_HOST_SUFFIXES or a bare '.onrender.com' / '.workers.dev' suffix; comments ignored) - the old 0.1.103 zip has 8 suc… |
| SEC-064 | high | SEC-015 fix incomplete: ~16 dashboard links still render raw captured provider URLs as href (stored XSS), and provider ingest has no scheme check (Suno media p… | Systemic: before_flush guard clears javascript:/data:/vbscript: from every *_url column on every model; safeHref on all 60 remaining dynamic hrefs/iframe srcs + 4 navigations; ESLint no-restricted-syntax + react/jsx-no-script-url fail any new unchecked href. Test: round2_fixes_smoke.py |

### Round 4 - medium findings (and lows fixed alongside) (71)

| ID | Sev | Problem | How it was fixed |
|---|---|---|---|
| ARCH-001 | medium | Ten long-running background sweeps share the API process and asyncio's small default thread pool with request-path work | Default asyncio executor sized explicitly at startup (ASYNCIO_DEFAULT_THREADS, default 32). |
| ARCH-004 | medium | users.avatar (base64, up to ~400 KB) is a regular column; 123 db.query(User) sites load it and only 12 defer it | 33 user-list queries that never read avatars now skip the column (defer); sites that read avatars, directly or via helpers, are unchanged. |
| ARCH-006 | medium | Per-process in-memory state breaks with 2 workers / 2 hosts: OTP single-use tickets, presence sockets, avatar cache, rate limits, realtime bus | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): Login / forgot-password / register rate limits and the failed-login counters: when Redis is not configured they now count in a shared database table (new rate_limit_counters + utils/db_counters.py, one a… |
| BUG-001 | medium | Kling usage-event dedupe is check-then-insert with no unique key: concurrent/retried POSTs create duplicate usage events (root cause of merge_duplicate_kling_u… | Kling/usage-event check-then-insert serialized per (tool, account, job) with pg_advisory_xact_lock (utils/db_locks.py). Optional later: unique index after merging existing duplicates. |
| BUG-004 | medium | Lost updates on Task.metadata_json: concurrent approvals and worker submissions overwrite each other (no row lock) | 15 mutating task handlers load the task with SELECT ... FOR UPDATE (safe now that they run in the threadpool). Test: round3_fixes_smoke.py |
| BUG-005 | medium | ChatGPT capture queue and usage-event retry queue use unlocked read-modify-write on chrome.storage - concurrent events are silently lost | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): Both extension folders: background-main.js usage-event retry queue - enqueue runs under a promise-chain lock, a flush merges its results into the LATEST queue under the lock (it wrote back its pre-upload… |
| BUG-006 | medium | Password-reset link is dead: /reset-password route is not registered | /reset-password route added; production refuses to email a localhost reset link when FRONTEND_URL is missing. |
| BUG-007 | medium | Kling history-scan usage events are owned by whoever's browser listed the job, so usage reports credit the viewer | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): it_tools_router usage-event create: a Kling asset_history_discovered event (a job only a history scan saw) is credited to the one person who started Kling jobs on that account within +-30 days (_kling_hi… |
| BUG-008 | medium | Kling event_date is stored as a UTC date for history events and server fallbacks, and the 'earliest wins' rule overwrites the extension's IST date | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): it_tools_router usage-event: event_date from historical_occurred_at / now is the IST day (_ist_date, +5:30) in all three places (create, update, lifecycle-only update) - a 00:00-05:30 IST generation was … |
| BUG-012 | medium | Retrying a failed group message sends it to whichever group is open now, not its original group | Failed group messages retry to their own group. \| Round 7: rollback keeps the group the message was sent from; not inserted into another open group. |
| BUG-014 | medium | Normalization that loses a concurrent-insert race is dropped for good: the newer snapshot (completed status, credits) is never re-normalized | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): New providers/normalize_retry.normalize_with_race_retry: each capture event is normalized in a savepoint and, after a unique-key race (IntegrityError - raised only once the winner committed), retried onc… |
| BUG-015 | medium | Reports module buckets by UTC days (naive start_dt, func.date(created_at), date.today()) while the Credit Report uses IST, so the same period gives different t… | Reports filter and bucket by REPORTS_TIMEZONE days (default Asia/Kolkata): 100 filters, 34 day buckets, local 'today'. \| Round 7: 18 remaining UTC-vs-IST comparisons wrapped with _utc_bound; test scans the whole file. |
| BUG-016 | medium | Plain tasks completed via approve_task never get completed_at, so completion reports undercount | Model listener stamps completed_at whenever a task becomes COMPLETED (every path). |
| BUG-017 | medium | assign/forward have no source-state guard: completed or revoked (cancelled) tasks can be reopened | assign / forward refuse completed, cancelled or rejected tasks. \| Round 7: workflow sync never changes a cancelled/rejected task; stage endpoints and stage start refuse closed tasks. |
| BUG-018 | medium | Realtime notifications are sent before the transaction commits | Task realtime notifications are sent only after the commit; a rollback drops them. |
| BUG-029 | medium | Regression: Kling outputs stored as /api/files/open?path= URLs can no longer be downloaded server-side or opened from no-login report links | Own /api/files/open capture links are signed server-side (utils/url_safety.sign_own_capture_link) in resolve_output_url and /api/reports/asset; only task-attachments/<ts>/tool-captures/ keys. Test: round2_fixes_smoke.py \| Round 7: _direct_asset_url signs own extension-capture links as 7-day R2 URLs (the PDF path neve… |
| CHK-002 | medium | Auth treats Redis as a hard single point of failure in production: one Redis blip fails every authenticated request for 30 s | Session checks tolerate a Redis outage (signed token + DB revocation still enforced) instead of failing every request for 30 s. |
| LEAK-001 | medium | NullPool connection limiter releases a slot it never acquired on every saturation, so the cap ratchets upward | Connection limiter tracks a slot per connection record and only releases slots it took; the cap no longer creeps up on saturation. Test: round3_fixes_smoke.py |
| LEAK-003 | medium | Runtime data committed to git: SQLite DBs with user hashes and encrypted credential/TOTP rows, uploads, and uvicorn logs containing session tokens and staff em… | .gitignore now covers *.db, uvicorn logs and audit/raw; tracked copies still need `git rm --cached` (owner's step, no commits made). |
| PERF-002 | medium | Silent realtime events (typing, read receipts, reactions) trigger inbox, outbox and notification refetches on every client | Shared isSilentRealtimeEvent(); inbox/outbox/notification badges ignore typing/receipt/reaction events. |
| PERF-003 | medium | mark-delivered/mark-read load every message id in the conversation's whole history on every call | mark-delivered / mark-read query only messages that still need a receipt. |
| PERF-004 | medium | Activity tracker sets AuthProvider state every second, re-rendering the whole dashboard at 1 Hz | Activity clock moved to its own context (useActivity); the auth context value is memoized and stable. |
| PERF-011 | medium | Sheets poller loads the whole exported workbook (up to 50 MB compressed) with openpyxl in full mode inside the web workers | Sheet export streamed with a byte cap (SHEETS_MAX_EXPORT_BYTES, default 20 MB) instead of loading it whole first. \| Round 7: .xlsx inspected before parsing (declared cells <= SHEETS_MAX_CELLS, uncompressed XML <= SHEETS_MAX_UNCOMPRESSED_BYTES). |
| REL-003 | medium | /api/health returns 503 for optional Redis, the archive DB or a saturated limiter, so Render restarts the API under load | New /api/health/live liveness endpoint (render.yaml health-checks it); /api/health returns 503 only when the operational DB is down; no raw error text. |
| REL-009 | medium | RMW AI chat has no concurrency or spend cap: each request holds a sync threadpool slot for up to 6 LLM rounds, so one user can stall a worker | RMW AI chat limited to ASSISTANT_MAX_INFLIGHT_PER_USER (2) and ASSISTANT_MAX_INFLIGHT (8) concurrent chats. |
| SEC-004 | medium | Plain-HTTP dashboard variants, localhost (any port) and 192.168.x.x are trusted as the dashboard; session token is sent over cleartext HTTP / to any local serv… | Office LAN IP 192.168.1.15 removed from both extensions (manifest, content script, background); only localhost/127.0.0.1 kept for local development. Test: dashboard_origin_smoke.js |
| SEC-005 | medium | Unauthenticated read of any private R2 object via /api/files/open, /download, /download-folder, /thumbnail | /api/files/open, /thumbnail, /download, /download-folder require login. Test: backend/tests/file_access_smoke.py |
| SEC-016 | medium | Production CORS allowlist with credentials includes the http:// dashboard origin, localhost and a LAN IP | Production CORS defaults are only the https dashboards; http:// and dev origins only outside production; the *.onrender.com wildcard switch is removed. |
| SEC-017 | medium | Sessions of deactivated (rejected) users stay valid: is_active is never checked after login | resolve_session_user refuses users with is_active False on every request. |
| SEC-018 | medium | Login and forgot-password rate limits bypassed by spoofing X-Forwarded-For | Client IP taken from the proxy-appended right of X-Forwarded-For (TRUSTED_PROXY_HOPS); extra per-account login limit (LOGIN_EMAIL_RATE_LIMIT_ATTEMPTS). \| Round 7: per-IP failed-login limit added (spraying); per-account counter counts failures only and slows instead of blocking (the round-5 version let anyone lock any… |
| SEC-025 | medium | Balance endpoints let any user overwrite any company account's credit balance via credential_id | Closed by FIX1-02 (balance endpoints use the strict credential lookup). |
| SEC-027 | medium | Flow asset upload lets any ticketed user overwrite any generation mirrored video or image | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): flow/asset_upload.upload_asset: caller must be the capture's owner, an admin, or assigned to Flow (capture_access.ensure_can_push_media); only a missing/broken file can be filled (good file -> 409); only… |
| SEC-030 | medium | Generation output URL/download endpoints only need require_user: any employee can enumerate record_id and fetch every other user AI output | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): credit_report_router /output/{tool}/{id} and /download: allowed for Usage & Spend (credit_report) grantees - the report and RMW AI links - or the generation's own owner (_output_owner_ids per tool: Kling… |
| SEC-031 | medium | Spreadsheet formula injection in XLSX exports (task report, buffer sheet, report library); CSV exporters sanitise, XLSX exporters do not | xlsx_safe() on the task report and report-library XLSX exports (buffer / data exports left: capture area). \| Round 7: neutralize_formulas() before all 13 saves of formula-free workbooks (tasks detail, buffer, data export, AI library, usage intelligence, AI report). |
| SEC-033 | medium | Activity clock trusts client-reported active/idle seconds: an employee can post a full day of active time | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): activity_router._within_elapsed_budget: a browser's counters can't grow by more than the server time since its last report (+120 s slack); a first report of the day (or the legacy no-device key) is cappe… |
| SEC-035 | medium | /api/tasks/reference-suggestions cached with vary_by_user=False: cache hits skip the in-body auth check and serve company project data to unauthenticated calle… | cache_response skips the cache when the endpoint's auth resolved no user, so the handler's 401 always runs. |
| SEC-059 | medium | Sheet Activity webhook secret lives in a container-bound Apps Script, so every spreadsheet editor can read it and forge audit history for any spreadsheet | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): sheet_activity_router: per-spreadsheet keys - spreadsheet_key(id) = HMAC(SHEET_ACTIVITY_WEBHOOK_SECRET, id); POST /api/sheet-activity and /api/sheets/ranking-results accept a key only for the spreadsheet… |
| SEC-060 | medium | Sheet Activity scope ignores the per-sheet open permission, and an Add Sheets grantee can register any spreadsheet id to read its full edit history | Deferred: tools / capture area (or trust item) the owner asked not to touch in this pass. \| Round 10 (2026-11-30): sheet_activity_router._scope keeps only memberships with 'open' on; sheets_router.create_sheet: a non-admin can't register a spreadsheet whose edit history is already tracked (403), and a non-admin's she… |
| SEC-062 | medium | Remaining credential_id IDOR: usage-event attaches any credential to the caller events and /usage-report then returns that credential decrypted login identifier | _resolve_usage_event_credential honours a client credential_id only if it is the caller's own credential or one they launched in the last 24 h (launch audit); server-matched ids use _credential_for_tool_by_id. Test: round2_fixes_smoke.py, flow_balance_smoke.py |
| SEC-065 | medium | Server-side javascript: link check skipped on task create, workflow stage submit, drafts and DM attachments | SafeLinksModel base on all 8 link-carrying request models (task create/update/stage submit/comment/result edit, draft, DM, group): script links -> 422 for every route. Test: round2_fixes_smoke.py |
| SEC-066 | medium | Presigned/multipart upload path (the dashboard's default) bypasses the new active-content and size guards | Safe content type applied in _build_attachment_record (all upload paths); presign rejects > DIRECT_UPLOAD_MAX_BYTES; single PUT and every multipart part signed for exact length; complete deletes oversized objects; old .html/.svg open as downloads; SPA sends the server-signed type. Test: round2_fixes_smoke.py |
| SEC-067 | medium | POST /upload still spools the entire multipart body to temp disk for anonymous callers: auth and UPLOAD_MAX_BYTES run only after FastAPI parses the form | POST /upload parses the multipart body only after get_current_user, with a Content-Length cap (UPLOAD_MAX_REQUEST_BYTES). Test: round2_fixes_smoke.py |
| BUG-009 | low | Kling usage-report excludes every generate_click with NULL source: NOT(a AND b) is NULL in SQL | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): it_tools_router: new _not_expected_lock_click() coalesces event_type/source, used by all 3 usage-report queries - generate_clicks (and any event) with NULL source no longer vanish (NOT(a AND NULL) was NULL).… |
| BUG-010 | low | OTP / auth-link one-time ticket guard is racy, in-process, and purged before the ticket expires | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): New table consumed_extension_tickets (models_new.ConsumedExtensionTicket, digest only) + utils/ticket_claims: /extension/otp and /extension/auth-link pre-check the ticket before the mailbox poll and claim it… |
| BUG-013 | low | Capture-event idempotency key includes a nullable credential_id, so the unique index does not dedupe events whose credential could not be resolved (11 provider… | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): db_migrations.ensure_null_credential_capture_indexes (run from the Postgres schema step): partial unique index ux_<table>_nullcred_event on (provider, client_event_id) WHERE credential_id IS NULL for all 11 … |
| BUG-022 | low | Generation claim is check-then-act without a row lock: two users can both 'win' a claim | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): generation_records_router: claim and revoke-claim load the record with FOR UPDATE - a second simultaneous claimer now waits, re-reads 'resolved' and gets 409. Test: round10 BUG-022. |
| BUG-026 | low | Databank 'load more' response from an old filter is merged into the new filter's results | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): TrendingsPanel.jsx: a Databank 'load more' request remembers the filter key (media type, department, search, sort) it was made for and drops its answer (and its error) if the filters changed while it was in … |
| BUG-027 | low | Launch-history refresh in the usage poll is not aborted, so an old response can overwrite rows for new filters | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): Tools.jsx usage poll: the launch-history refresh now gets the same AbortController as the usage refresh (aborted when filters change / on unmount) and ignores an answer after abort. Test: round10 dashboard c… |
| CHK-003 | low | Fleet-wide fixed-interval polling: every extension polls /installs/command every 60 s (~7 queries + 1 write) and every Tools tab polls single-seat status every… | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): extension_release_router /installs/command: last_seen_at written at most every 10 min (was a DB write on every poll from every browser); latest release + minimum version read from a 30 s per-process cache, c… |
| LEAK-005 | low | Cursor extension leaves the Claude Code OTLP bearer token in ~/.claude/settings.json.bak after disconnect | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): cursor-extension/lib/claudeSetup.js: settings.json.bak is written with our OTEL_EXPORTER_OTLP_HEADERS bearer token blanked (only when the file reports to us; a person's own collector headers are kept), so Di… |
| LEAK-006 | low | Auto-login MutationObservers on document.body subtree and 4s keep-alive intervals are never disconnected after login settles | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): 12 auto-login content scripts x 2 folders (claude, envato, epidemicsound, figma, google, grammarly, heygen, higgsfield, microsoft, semrush, splice, suno): a 5 s check disconnects the page-wide subtree Mutati… |
| LEAK-007 | low | Extension release signing key written to disk unencrypted | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): browser-extension/release_extension.py: init-key writes the signing key encrypted (BestAvailableEncryption, passphrase >= 12 chars from a hidden prompt or RMW_SIGNING_PASSPHRASE, owner-only file mode where s… |
| LEAK-009 | low | 24-hour usage/extension tickets sent in query strings to /api/clients/active | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): clients_router /api/clients/active and tasks_router /api/tasks/my-active read X-Usage-Ticket / X-Extension-Ticket headers first (query still accepted for already-released extensions); both extension folders … |
| MNT-001 | low | ChatGPT MAIN-world raw-frame archive (3000 untruncated frames) and export/clear hooks are always on and exposed on window | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): content-chatgpt-network.js (both folders): the raw-frame archive (up to 3000 untruncated frames) only records while capture DEBUG is on, and window.__rmwRawFrameArchive / __rmwExportRawFrames / __rmwClearRaw… |
| PERF-005 | low | Dashboard tab polls the service worker twice (3s and 5s) and writes sessionTokenSyncedAt to storage on every tick | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): content-dashboard.js (both folders): the duplicate 5 s sync interval and duplicate visibilitychange listener removed; the single 3 s poll drops to every 30 s while the dashboard tab is hidden (capture keeps … |
| PERF-007 | low | Every tool launch takes a FOR UPDATE lock on the tool row, even for non-single-seat tools, held through decryption and audit insert | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): it_tools_router.launch_tool reads the tool without a lock; only single-seat tools are re-read with FOR UPDATE (populate_existing). Shared tools no longer queue launches. Test: round10 PERF-007. |
| PERF-008 | low | Flow/Suno balance POSTs decrypt every company credential on every page load to find the signed-in account | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): New utils/login_hash.py + ITPortalToolCredential.login_hash / login_hash_kid (indexed, migration adds them): a model listener keeps HMAC(key, normalized login) in step with every login write. it_tools_router… |
| PERF-010 | low | Admin polling in Tools and capture centers keeps running in hidden tabs and minimized windows, with no in-flight guard | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): New my-dashboard/src/utils/visiblePoll.js whenVisible(): wraps a setInterval callback to skip ticks while the tab is hidden and never overlap a still-running call; applied to 15 capture-center polls (Explore… |
| REL-007 | low | Recovery import's failure handler commits without rolling back: the audit stays 'started' forever, or partial writes commit | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): generation_recovery.import_generation_recovery_audit: on failure rollback first, then re-get the audit and mark it failed in a clean transaction (error capped at 2000 chars). Partial imports are no longer co… |
| REL-010 | low | OTLP gunzip silently accepts truncated/multi-member gzip, and the handler now holds a pooled DB connection while the body streams | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): claude_code/router: _gunzip_capped rejects truncated gzip (400) and reads multi-member bodies under the same total cap (trailing zero padding OK); receive_logs checks the token then db.close() before streami… |
| SEC-020 | low | Vault encryption key, session signing and launch-ticket HMAC all derive from SECRET_KEY; hard-coded fallback has no production guard | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): credential_crypto: MultiFernet - encrypt with TOOL_CREDENTIAL_ENCRYPTION_KEY (else SECRET_KEY-derived, unchanged), decrypt also with TOOL_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS and the SECRET_KEY-derived key, so… |
| SEC-021 | low | Cursor extension: serverUrl/apiKey/databasePath/sendPromptText are workspace-overridable, so a repo's .vscode/settings.json can redirect prompt history | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): cursor-extension/package.json: dashboardUrl, trackerToken, serverUrl, userName, apiKey, sendPromptText, maxPromptChars, fetchAccountUsage and databasePath are scope 'machine' (only the person's own settings,… |
| SEC-045 | low | Background trusts message.tabId over sender.tab.id for credential/OTP/TOTP/auth-link requests (confused deputy) | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): background-main.js (both folders): the 10 credential / OTP / OTP-baseline / auth-link / TOTP / task & client picker handlers use the browser's real sender tab (sender.tab.id) first and message.tabId only whe… |
| SEC-046 | low | Open redirect on /api/files/open, /thumbnail and /download for any http(s) URL | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): utils/url_safety.external_redirect: /api/files/open, /download and /thumbnail redirect to an external url only for navigations from our own pages (Sec-Fetch-Site same-origin/same-site, or same-host Referer);… |
| SEC-048 | low | Auto-login URL /launch/TICKET is an unauthenticated, replayable bearer link that renders the plaintext password | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): it_tools_router GET /launch/{ticket}: refused (403) unless the browser's dashboard session is the ticket's own user, and single-use via the consumed_extension_tickets claim (kind 'launch'; a replay -> 410). … |
| SEC-050 | low | Unauthenticated /sync/cursor writes: anyone can overwrite reconciliation cursors for any credential_id | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): envato/freepik/heygen/higgsfield POST /sync/cursor: actor is mandatory (no session/ticket -> refused, nothing written), credential resolved with the capture own/launched rule; a client credential_id that isn… |
| SEC-051 | low | Output download proxy validates DNS then lets httpx resolve again (DNS-rebinding TOCTOU) on URLs from captured, extension-supplied data | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): credit_report/output_media.open_output_stream: after connecting, the peer IP actually connected to must be public (utils/safe_fetch._peer_is_public, the mirror rule) - a DNS answer that flips to an internal … |
| SEC-054 | low | WebSocket still accepts the session token in the query string (logged by uvicorn/nginx access logs) | Fixed with SEC-013 (session token no longer accepted in the WebSocket query string). |
| SEC-056 | low | get_current_user_from_session (tasks, archive, activity, approvals) skips the session device-fingerprint check that permissions.get_current_user enforces | Fixed with utils/session_user.get_optional_session_user (shared session dependency). |
| SEC-057 | low | Extension and usage tickets are put in the third-party tool URL's query string | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): Tools.jsx buildExtensionLaunchUrl and the extension's appendExtensionLaunchParamsToUrl (both folders) put the extension / usage tickets only in the #fragment, which browsers never send to the third-party too… |
| SEC-063 | low | Startup clean-up misses the persisted Claude capture queue: events pinned to a foreign apiBase are still uploaded there after the fix | Deferred: extension / tools / capture area the owner asked not to touch in this pass. \| Round 10 (2026-11-30): background-claude-capture.js getClaudeCaptureUploadSettings (both folders): an event pinned to a non-allow-listed apiBase (a poisoned value from before SEC-001, still in the persisted Claude queue) is upload… |

### Round 5 - low findings (23)

| ID | Sev | Problem | How it was fixed |
|---|---|---|---|
| BUG-011 | low | Read-receipt check-then-insert races into unique-constraint 500s; the client fires delivered and read concurrently | Round 5: utils/receipts.insert_receipts_safely - savepoint insert, on a unique clash the existing receipt is updated (groups + direct messages). |
| BUG-020 | low | Draft task-number sequence is read-modify-write without a lock; concurrent saves collide | Round 5: generate_task_number locks the sequence row (FOR UPDATE); first-of-year row created in a savepoint with IntegrityError retry. |
| BUG-021 | low | Login is retried automatically on 429 and timeouts | Round 5: login retried only when the request never reached the server, or on 503. |
| BUG-023 | low | Task chat panel shows the previous task's comments or history when you switch tasks quickly | Round 5: TaskChatPanel drops chat/history responses for a task the panel has switched away from; loading flags reset on switch. |
| BUG-024 | low | The notifications WebSocket reconnects forever after the server closes it for auth reasons | Round 5: WebSocket close 1008 confirms the session; logs out if gone, otherwise reconnects. \| Round 7: socket accepted then closed 4401/1013 (closing before accept showed the browser 1006); client also checks after 3 failed opens. |
| BUG-025 | low | Report tables double-escape names and titles (R&D shows as R&amp;D in PDF and Excel export) | Round 5: table row builders pass raw values; simpleTableHtml escapes each cell once. |
| BUG-028 | low | create_task can return 400 after the task is already committed, and there is no idempotency key, so a retry creates a duplicate | Round 5: create_task post-commit steps wrapped; a committed task always returns success. \| Round 7: id/number/title copied before commit; the fallback never reloads the expired task. |
| LEAK-008 | low | Raw storage/boto exception text returned to unauthenticated callers | Round 5: upload._storage_error logs the boto error and returns 404 or a fixed 500 (12 sites). |
| LEAK-010 | low | The session-expiry redirect skips web-push cleanup, so a shared PC keeps showing the previous user's notifications | Round 5: endLostSession removes the browser push subscription before redirecting. |
| LEAK-011 | low | Task draft (title, details, assignees) left in un-namespaced localStorage after logout | Round 5: local task draft cleared on logout and on a lost session (clearLocalTaskDraft). |
| MNT-002 | low | Client admin check accepts any position containing 'admin', unlike the server | Round 5: usePermissions takes admin only from the server isAdmin flag. |
| MNT-004 | low | Task handlers turn every exception into HTTP 400 with the raw exception text | Round 5: _raise_task_error - IntegrityError 409 fixed text, ValueError 400, rest to global handlers. |
| PERF-006 | low | Login page loads the whole dashboard bundle: Dashboard, Leftside and the large panels are imported eagerly | Round 5: Dashboard lazy-loaded in App.jsx (own chunk); login/reset pages no longer load it. |
| PERF-009 | low | Every task mutation runs 9 full-keyspace Redis SCANs inline before responding | Round 5: namespace invalidation is an INCR of cache:ver:<ns>; cached keys carry the version. |
| PERF-012 | low | Thumbnail failures are never cached: any logged-in user can loop /api/files/thumbnail on a 200 MB object (full RAM read + two 25 s ffmpeg runs per call) | Round 5: thumbnail failures (413/415/unreadable) cached 24h, bounded at 5000 entries. |
| REL-006 | low | Startup admin bootstrap is not guarded, so a DB blip at boot crashes the app | Round 5: admin bootstrap lookup/commit wrapped in SQLAlchemyError handling; startup continues. |
| REL-008 | low | Web-push backlog is unbounded: one task is created per event and only concurrency is limited | Round 5: web-push backlog capped (WEB_PUSH_MAX_PENDING, default 500); drops counted in status. |
| SEC-038 | low | RMW AI output link opens an external URL in a tab that keeps window.opener (reverse tabnabbing) | Round 5: output tab opener nulled before navigation. |
| SEC-040 | low | Public /api/health and /api/system/status return raw exception text and internal counts; OpenAPI docs enabled in production | Round 5: /api/system/status needs an admin and returns only the error class; /docs, /redoc, /openapi.json off in production. |
| SEC-042 | low | Login reveals account state and deletion reason before the password is checked | Round 5: login verifies the password before revealing deleted/inactive/domain state. |
| SEC-052 | low | Report library export renders an admin-supplied raw HTML snapshot with the default WeasyPrint URL fetcher (file:// and internal URLs) when WeasyPrint is instal… | Round 5: WeasyPrint url_fetcher loads data: URLs only. |
| SEC-053 | low | Report preview renders generated HTML in an unsandboxed srcDoc iframe and with document.write into a same-origin tab | Round 5: report preview iframe sandboxed (allow-same-origin allow-modals, no scripts). |
| SEC-055 | low | Blind SSRF via the web-push subscription endpoint (any URL; server POSTs to it) | Round 5: push subscription endpoint must be https on a known browser push service. |

### Round 6 - remaining non-tools lows (5)

| ID | Sev | Problem | How it was fixed |
|---|---|---|---|
| ARCH-008 | low | No central authorization layer: 7 copies of the session dependency and 34 inline role checks alongside 316 Depends(require_admin) | Round 6: auth_router.get_current_user and the approvals copy (bare except -> mass logout) now ARE the shared utils.permissions dependencies; permissions exports get_current_user / get_optional_user / require_roles. tests/route_auth_guard_smoke.py fails when a new endpoint has no shared auth and is not on the reviewed … |
| MNT-006 | low | Frontend dependencies with known advisories (axios, react-router-dom, vite toolchain) | Round 6: npm audit fix + axios 1.21.1, react-router-dom 7.18.7, vite 6.4.6 (+ plugin-react 4.7.0, esbuild 0.25). npm audit: 0 vulnerabilities. Build, lint, render/api smoke scripts and dev server checked. |
| SEC-041 | low | Logout is not durable: revocation lives in process memory or an evictable Redis key, and the stateless token path revives it | Round 6: logout also writes a revoked_sessions row (token digest, 30-day expiry, purged as new rows arrive); checked inside the user lookup every authenticated request already makes (no extra query). Survives restarts, other workers and Redis eviction. \| Round 7: logout writes the DB revocation before the Redis step;… |
| SEC-043 | low | CI/deploy hygiene: SSH deploy key handed to third-party actions pinned to mutable tags with debug on; floating Python ranges; unused python-jose 3.3.0 (known C… | Round 6: all 4 actions pinned to full commit SHAs (same versions), debug off, workflow token read-only, deploys serialized; unused python-jose removed. Not done: a hashed lock file (needs resolving on the droplet's Python/Linux), Render autoDeploy left on. |
| SEC-047 | low | No Content-Security-Policy on the SPA | Round 6: CSP <meta> added to production builds (vite plugin): script-src self (inline theme scripts moved to /theme-init.js, /theme-body.js), no eval, object-src none, base-uri/form-action self; img/media/frame/connect stay open to https: (direct uploads, many tool hosts). frame-ancestors/X-Frame-Options headers on th… |

### Round 8 - server protection next to the capture code (3)

| ID | Sev | Problem | How it was fixed |
|---|---|---|---|
| REL-005 | medium | asyncio.wait_for around to_thread does not stop timed-out mirror sweeps: they keep running, overlap the next cycle and re-process the same 'pending' rows | Round 8: singleton_job(no_overlap=True) on the 5 mirror sweeps: while a timed-out run is still going in this process the next cycle is skipped and the lease kept (no second copy here or on another worker); a run stuck longer than the lease ttl stops renewing it so another worker can take over. Mirror code unchanged. N… |
| SEC-026 | medium | No request body size limit: unauthenticated endpoints parse arbitrarily large JSON (e.g. unbounded media_base64) before any check | Round 8: utils/capture_guard.CaptureRequestGuard (ASGI, wired in main.py inside CORS) limits every write to /api/providers/... - Content-Length checked before reading, chunked bodies counted while streaming -> 413. Limits sit above each route's own cap (100 MB media 140 MB, 25 MB audio/media 40 MB, 8 MB attachments 24… |
| CHK-005 | low | Capture ingest normalizes up to 200 events inline in the request, holding one DB connection for hundreds of queries | Round 8: CaptureRequestGuard lets at most CAPTURE_INGEST_MAX_CONCURRENT (6) POST .../capture/events batches run at once per worker; others wait up to CAPTURE_INGEST_QUEUE_SECONDS (15) without a thread or DB connection, then 503 + Retry-After. All 13 extension capture queues keep and retry a failed batch (checked by th… |

## 9. What is left, and why

Nothing outside the extension / tools / capture area is left. Every open item below is open **on purpose**.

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

### Open - medium (4)

| ID | Component | Problem | Why it is left |
|---|---|---|---|
| ARCH-003 | Data Layer & Migrations | Schema is managed by four overlapping mechanisms with no version table; one 2.5k-line transaction issues 202 non-concurrent CREATE INDEX | Plan only (refactor) |
| ARCH-005 | Extension Capture Scripts | Duplicated client code: two ~87k-line extension trees and 11 near-identical task-modal content scripts | Plan only (refactor) |
| SEC-022 | Extension Capture Scripts | Usage, credit-ledger and balance telemetry is accepted from page-forgeable window.postMessage and uploaded with the user's session | Extension / tools / capture - user said don't touch |
| ARCH-007 | Provider Capture APIs | Ownership/identity resolution is copy-pasted into ~13 provider pipelines; this is the root cause behind the merge_duplicate_* / reset_misattributed_* repair scripts | Plan only (refactor) |

### Open - low (2)

| ID | Component | Problem | Why it is left |
|---|---|---|---|
| MNT-003 | Reports & Credit Reports | Credits and rupee amounts are floats end to end (Float columns and Float rupee arithmetic in the cost SQL) | Extension / tools / capture - user said don't touch |
| MNT-005 | Workspace Tools Launcher | Tools.jsx is a 4,785-line component holding launch, credential admin, mailbox, usage and reporting state | Extension / tools / capture - user said don't touch |

## 10. Things the user must do outside this folder (before deploying)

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
