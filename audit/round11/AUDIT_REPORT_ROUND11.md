# Round 11 audit report - task_dashboard (2026-12-01)

Full re-audit after round 10 (the first review of round 10's ~150 changed files): 21 reviewer runs (security / bug / frontend / architect over 13 batches incl. the extensions) and 6 adversarial-verifier runs over every finding. Numbers below are AFTER verification.

| | Count |
|---|---|
| Findings reported | 160 |
| Dismissed / merged as duplicates by the verifier | 8 |
| Confirmed | 152 |
| Fixed so far (see 'Fixed' below and audit/FIX_LOG.md, Round 11) | 13 |
| **Still open** | **139** |
| &nbsp;&nbsp;medium | 42 |
| &nbsp;&nbsp;low | 96 |
| &nbsp;&nbsp;info | 1 |
| Can crash / freeze a worker, white-screen the dashboard or stop capture | 0 |
| Regressions or incomplete earlier fixes (have `prior_id`) | 56 |
| Brand new | 83 |

## Fixed

| ID | Sev | Area | Problem | Fixed on | Test |
|---|---|---|---|---|---|
| SEC-R11-B1-02 | high | File Upload & Storage | Profile-photo upload decodes a pixel bomb: a 20 KB PNG passes the 3 MB check and makes shrink_avatar allocate ~0.7-1 GB (only a Pillow warning, no er… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| SEC-R11-B1-09 | high | Auth & Sessions | ARCH-006 regression: login / register / forgot-password now take a SECOND threadpool slot from inside a threadpool slot (from_thread.run -> run_in_th… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| BUG-R11-B4-03 | medium | Provider Capture APIs | HeyGen / Higgsfield / Freepik / Envato credit parsers accept NaN and Infinity: one capture event poisons the Money columns and GenerationRecord.credi… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| BUG-R11-F2-03 | medium | Workspace Tools Launcher | Usage dashboard renders free-form capture metadata (generationSettings.*, aspectRatioLabel, rawGenerationMode) directly as React children: one usage … | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| BUG-R11-F4-03 | medium | Tasks UI | Databank Directory view: a failed sub-folder request is retried immediately and forever (effect loop) - hammers the backend / spins the tab until the… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| BUG-R11-F4-09 | medium | Tasks UI | Infinite load-more retry loop in the virtualized Kling / Databank / Directory grids: a failed 'next page' request re-fires immediately and forever wh… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| PERF-R11-A-02 | medium | Cursor / Claude Code Extension | Cursor extension re-parses the person's ENTIRE Cursor chat history every 5 minutes on the editor's extension-host thread: a synchronous full scan of … | 2026-12-01 | backend/tests/round11_fixes_smoke.py + cursor-extension/test/collector.test.js |
| PERF-R11-B4-04 | medium | Provider Capture APIs | Higgsfield credit-ledger matching loads EVERY Higgsfield capture event ever stored (full JSON payloads) for each ambiguous ledger row, inside the cap… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| SEC-R11-B3-05 | medium | IT Tools Vault & Extension Sessions | Body-size guard does not cover /api/it-tools/extension/*: anonymous POSTs (usage-event, session status/release, Flow/Suno/Epidemic/Kling balances, su… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| SEC-R11-B6-02 | medium | Sheets & Sheet Activity | Sheet-activity and ranking-results webhooks read and JSON-parse an unbounded body for ANY non-empty secret header: the round-10 early check no longer… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| BUG-R11-B4-08 | low | Provider Capture APIs | A NUL byte in one Cursor / Claude Code prompt makes the whole batch 500 on every sync: the Cursor extension re-sends the same window each interval, s… | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| BUG-R11-F4-05 | low | Tasks UI | Tracking panel crashes (error boundary / blank dashboard area) when any listed task has a null status: task.status.replace() is called unguarded | 2026-12-01 | backend/tests/round11_fixes_smoke.py |
| PERF-R11-B3-04 | low | Generation Records, AI Library & Data E… | AI Library history export still builds up to 50,000 rows in a full-mode openpyxl workbook with no concurrency slot, plus an unbounded id->kind query | 2026-12-01 | backend/tests/round11_fixes_smoke.py |

## What to fix first (still open)

Every high, and every medium that can crash / freeze something or is a regression of a round-10 change:

| ID | Sev | Area | Problem | Flags |
|---|---|---|---|---|
| ARCH-R11-01 | medium | Reports & Credit Reports | Kling 'generations' and the day they belong to are defined three different ways: /api/reports/kling/* counts only network_generation rows by ingest t… | prior BUG-B5-12 |
| ARCH-R11-02 | medium | Auth & Sessions | Per-IP failed-login limit is one shared counter for the whole office: 30 wrong passwords from the office NAT in 15 min lock EVERY employee out of log… | prior SEC-018 |
| BUG-R11-B1-03 | medium | File Upload & Storage | Thumbnail single-flight/semaphore waits park threadpool threads for 20-60 s: a gallery of cache misses starves every sync endpoint in the worker | prior PERF-B1-03 |
| BUG-R11-B4-01 | medium | Provider Capture APIs | BUG-014 fix incomplete: ChatGPT normalization still drops the loser of a unique-index race for good (no retry), losing the first prompt/response of a… | prior BUG-014 |
| BUG-R11-B5-01 | medium | Reports & Credit Reports | Credit Report rupee maths now casts every operand to NUMERIC(24,10): one captured credit value >= 1e14 makes the whole Usage & Spend report / Home sp… | prior MNT-003 |
| BUG-R11-B5-02 | medium | Reports & Credit Reports | Usage Intelligence 'recorded twice' Kling dedupe only applied to the facts query: client rows, the per-person generation log and Kling accounts by=us… | prior BUG-B5-12 |
| BUG-R11-F3-03 | medium | Messaging UI | Task chat: a comment send or attachment upload that finishes after switching tasks lands in the NEW task (shown in its chat, uploads attached to its … | prior BUG-023 |
| CHK-R11-A-02 | medium | Sheets & Sheet Activity | Sheets poller re-downloads and fully re-parses EVERY tracked spreadsheet (up to 20 MB .xlsx, openpyxl full mode) every 90 s inside one web worker wit… | prior PERF-011 |
| PERF-R11-B1-07 | medium | Auth & Sessions | Each login now opens 3-4 extra DB connections for rate-limit counters (sequential, each its own session); under a saturated pool each waits the full … | prior ARCH-006 |
| REL-R11-A-02 | medium | App Core & Background Jobs | The response-cache Redis client has timeouts but no circuit breaker: when Redis stalls, every cached GET pays up to 3 x 2 s and every task write pays… | prior REL-B6-02 |
| SEC-R11-B2-02 | medium | Tasks API | Activity clock budget is per client-chosen device id: posting first heartbeats under up to 20 made-up device ids multiplies the claimable active time… | prior SEC-033 |
| SEC-R11-B3-02 | medium | IT Tools Vault & Extension Sessions | BUG-007 fix lets one employee file forged Kling usage events (credits, prompt, job id) under a colleague's name via source=asset_history_discovered | prior BUG-007 |

## All still-open findings by component

### Admin & Roles (backend) - 2

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| SEC-R11-B1-06 | low | SEC-B1-03 fix incomplete: admin direct profile edit (PATCH /api/admin/users/{id}/profile) can set any account's email to the SUPER_ADMIN_EMAIL address - no res… | `backend/routers/admin_router.py:1059` | prior SEC-B1-03 |
| SEC-R11-B1-07 | low | Provider-card 'attach uploaded media' copies and then DELETES any task-attachments/ object named in the body - no proof the admin uploaded it - so another user… | `backend/routers/provider_card_admin_router.py:188` |  |

### App Core & Background Jobs (backend) - 4

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| ARCH-R11-06 | medium | No bulkheads on the shared 40-thread AnyIO pool: every slow feature parks request threads with its own local cap (or none) - thumbnail single-flight waits (60 … | `backend/routers/upload.py:905` |  |
| REL-R11-A-02 | medium | The response-cache Redis client has timeouts but no circuit breaker: when Redis stalls, every cached GET pays up to 3 x 2 s and every task write pays up to 9 x… | `backend/utils/cache.py:216` | prior REL-B6-02 |
| SEC-R11-B6-08 | medium | Redis response cache keys a per-user entry on the session_id COOKIE first, while authentication uses the X-Session-Id header first: two users in one browser ge… | `backend/utils/cache.py:53` |  |
| PERF-R11-B6-06 | low | Round-10 Buffer feed re-reads EVERY Buffer item from all 10 sources (up to 50,000 rows each) on every page request, and its 'light' columns include full prompt… | `backend/utils/buffer_feed.py:343` | prior PERF-B6-09 |

### Auth & Sessions (backend) - 6

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| ARCH-R11-02 | medium | Per-IP failed-login limit is one shared counter for the whole office: 30 wrong passwords from the office NAT in 15 min lock EVERY employee out of login (correc… | `backend/routers/auth_router.py:355` | prior SEC-018 |
| PERF-R11-B1-07 | medium | Each login now opens 3-4 extra DB connections for rate-limit counters (sequential, each its own session); under a saturated pool each waits the full pool timeo… | `backend/utils/db_counters.py:30` | prior ARCH-006 |
| REL-R11-A-01 | medium | Redis rate-limit counters are INCR then a separate EXPIRE: if the EXPIRE is lost (2 s Redis timeout, worker restart / pm2 reload between the two awaits) the ke… | `backend/routers/auth_router.py:241` |  |
| SEC-R11-B1-03 | medium | Round-10 WS ticket endpoint runs blocking Redis I/O (2 GETs, and the 2-4 s reconnect probe) directly on the event loop: a slow or down Redis freezes the whole … | `backend/auth.py:476` |  |
| SEC-R11-B1-05 | medium | Magic-link fetch downloads EVERY message since yesterday in full (RFC822) on each of up to 12 polls - no message cap and no stop at the age cutoff; a busy shar… | `backend/services/otp_mail_service.py:616` |  |
| SEC-R11-B1-04 | low | ARCH-006 regression: a successful login no longer clears the login counters when they live in the DB (no Redis), so the failure slowdown and the 5/min limit ou… | `backend/routers/auth_router.py:403` | prior ARCH-006 |

### Data Layer & Migrations (backend) - 2

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| ARCH-R11-04 | medium | No server-side deadline anywhere on the request path: statement_timeout is off by default and sync handlers are never cancelled, but the dashboard abandons req… | `backend/database_config.py:246` |  |
| LEAK-R11-B6-06 | low | create_fresh_db.py prints the full DATABASE_URL / ARCHIVE_DATABASE_URL (with the Postgres password) to the console | `backend/create_fresh_db.py:24` |  |

### Extension Release (backend) - 2

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B3-09 | low | CHK-003 install-command cache: a refresh racing a publish re-caches the old release for 30 s, and a DB error caches the file fallback (or None) as 'latest' | `backend/routers/extension_release_router.py:525` | prior CHK-003 |
| PERF-R11-B3-04s | low | Unauthenticated GET /api/extension-release/extension.zip reads the ~1 MB (up to 25 MB) release blob out of Postgres on every request, with no cache or rate lim… | `backend/routers/extension_release_router.py:146` | was medium |

### File Upload & Storage (backend) - 8

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B1-03 | medium | Thumbnail single-flight/semaphore waits park threadpool threads for 20-60 s: a gallery of cache misses starves every sync endpoint in the worker | `backend/routers/upload.py:915` | prior PERF-B1-03 |
| PERF-R11-B1-04 | medium | File-access check sequentially scans every task stage submission and task comment (JSON cast to text + LIKE '%key%') on each uncached open/thumbnail/download a… | `backend/utils/file_access.py:275` |  |
| SEC-R11-B1-01 | medium | File download and folder ZIP return 500 for any file or folder whose name has a non-Latin-1 character (curly apostrophe, Hindi, emoji); the opened R2 body is l… | `backend/routers/upload.py:1022` |  |
| SEC-R11-V1-01 | medium | Profile photo too big for Pillow (>179 M px) is stored unchanged and served to every colleague: shrink_avatar's except Exception keeps the original pixel bomb | `backend/utils/avatar_urls.py:97` |  |
| BUG-R11-B1-06 | low | Avatar links 404 on the other worker: unknown keys trigger one table rescan per minute, every concurrent or later miss in that minute is answered 404 | `backend/utils/avatar_urls.py:116` | prior BUG-B1-08 |
| CHK-R11-A-03 | low | POST /api/upload (every task / chat / AI attachment) keeps the auth dependency's DB connection checked out, idle in transaction, while the client streams up to… | `backend/routers/upload.py:751` | was medium |
| SEC-R11-B1-08 | low | BUG-B4-11 fix incomplete: utils/r2_storage still builds a fresh boto3 client from the shared default Session on every put/delete/copy/head/presign call made wi… | `backend/utils/r2_storage.py:69` | prior BUG-B4-11 |
| SEC-R11-B1-10 | low | Unauthenticated GET /api/avatars/<random 32 hex> makes each worker re-read every user's base64 photo from the database once a minute, forever | `backend/utils/avatar_urls.py:123` |  |

### Generation Records, AI Library & Data Export (backend) - 4

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B3-07s | medium | One Kling usage event with a non-text metadata.klingAccountLabel makes the admin Kling RMW Data export fail with 500 for every date range that includes it | `backend/routers/rmw_data_export_router.py:116` |  |
| BUG-R11-B3-06s | low | Any AI Library user can permanently break the AI Library Excel export (500) for admins by failing an upload with a control character in its error text | `backend/routers/ai_library_router.py:739` |  |
| PERF-R11-A-01 | low | Export slot waits and builds hold a pooled DB connection: an RMW / task export waits up to 30 s for the per-worker slot with the auth dependency's connection c… | `backend/routers/rmw_data_export_router.py:1314` |  |
| SEC-R11-B3-01 | low | SEC-B3-07 fix incomplete: favorite, claim, project/collection listings still return the raw metadata_json of other people's generations (any employee, any reco… | `backend/routers/generation_collections_router.py:265` | prior SEC-B3-07 |

### IT Tools Vault & Extension Sessions (backend) - 10

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| CHK-R11-A-01 | medium | Every tool launch's OTP fetch opens its own Gmail IMAP connection and holds it (and a shared 32-thread background-executor thread) for up to 60 s, re-downloadi… | `backend/services/otp_mail_service.py:475` |  |
| SEC-R11-B3-02 | medium | BUG-007 fix lets one employee file forged Kling usage events (credits, prompt, job id) under a colleague's name via source=asset_history_discovered | `backend/routers/it_tools_router.py:4622` | prior BUG-007 |
| BUG-R11-B3-01 | low | OTP endpoint 500s on an out-of-range otp_not_before_epoch_ms: datetime.fromtimestamp overflow is not caught | `backend/routers/it_tools_router.py:4803` |  |
| BUG-R11-B3-02 | low | PERF-008 lazy login-hash repair bumps company credentials' updated_at (onupdate), reordering 'latest' credential lists and showing a false 'updated' time | `backend/routers/it_tools_router.py:3794` |  |
| BUG-R11-B3-03 | low | Tool subscription history: concurrent reports of the same account both diff against the same old snapshot and write duplicate 'renewed' / 'date_changed' / 'pri… | `backend/utils/tool_subscription.py:581` |  |
| BUG-R11-B3-05 | low | Kling usage-event: metadata.occurredAt = 'Infinity' / 1e300 / 1e20 crashes utcfromtimestamp before the range check -> 500 (BUG-B3-07 class, this path missed) | `backend/routers/it_tools_router.py:4113` | prior BUG-B3-07 |
| BUG-R11-B3-06 | low | BUG-007 history-owner rule is not the Credit Report's rule: test/excluded accounts count as starters, so history-only Kling jobs go to a test account or stay w… | `backend/routers/it_tools_router.py:2264` | prior BUG-007 |
| BUG-R11-B3-07 | low | OTP fetch re-decodes the launch ticket AFTER the up-to-60 s mailbox poll: a ticket that expires during the poll throws 410 and the found OTP is discarded | `backend/routers/it_tools_router.py:4871` |  |
| PERF-R11-B3-08 | low | _kling_history_owner runs a 60-day DISTINCT scan of the shared account's usage events for every new history-scan event, inside the per-job advisory lock | `backend/routers/it_tools_router.py:2264` |  |
| SEC-R11-B3-03 | low | SEC-020 fix incomplete: ticket verification accepts SECRET_KEY-derived and raw SECRET_KEY signatures forever, even after a dedicated TOOL_CREDENTIAL_LAUNCH_SEC… | `backend/routers/it_tools_router.py:1681` | prior SEC-020 |

### Messaging & Notifications (backend) - 10

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B2-01 | medium | Group message web-push fan-out: one DB session per member, and a second message in a big group overflows WEB_PUSH_MAX_PENDING (500) so members silently get no … | `backend/routers/tasks_router.py:405` |  |
| BUG-R11-B2-02 | medium | GET /api/groups is Redis-cached 30 s per user and never invalidated by create / add / remove member / send message: a just-created group vanishes from the list… | `backend/routers/groups_router.py:715` |  |
| PERF-R11-B2-05 | medium | Chat thread and group-list queries select the full User entity (with the base64 avatar) per row: a 300-message group page repeats the sender's photo in up to 3… | `backend/routers/groups_router.py:957` | prior ARCH-004 |
| PERF-R11-B2-06 | medium | A member's first open of a group with a long history receipts EVERY past message (no joined_at bound), and the parallel mark-delivered / mark-read pair makes t… | `backend/routers/groups_router.py:366` |  |
| ARCH-R11-03 | low | Realtime fan-out is host-local by design (loopback UDP + a port folder in /tmp) and Redis, even when configured, is never used for it: a second host / Render i… | `backend/utils/notification_bus.py:203` | prior ARCH-006, was medium |
| BUG-R11-B2-03s | low | Purpose color is stored unvalidated (any 4-7 chars, e.g. '#abc'); the Purpose Sheet export then raises ValueError in openpyxl and returns 500 for every user un… | `backend/routers/buffer_router.py:742` | was medium |
| PERF-R11-B2-04 | low | Whole-directory user lists still load every user's base64 avatar: GET /api/direct-messages/users and /api/tasks/users/forward-targets pull all active users' ph… | `backend/routers/direct_messages_router.py:471` | prior ARCH-004 |
| PERF-R11-B2-07 | low | GET /api/direct-messages/conversations window-sorts the caller's ENTIRE DM history (with message text and attachments JSON) on every call, and it runs on every… | `backend/routers/direct_messages_router.py:517` |  |
| REL-R11-B2-05 | low | REL-B2-09 fix incomplete: company-wide fan-outs (extension release announcement to every active user, feature-access and admin notices) still call enqueue() on… | `backend/routers/tasks_router.py:296` | prior REL-B2-09 |
| SEC-R11-B2-07 | low | Removing a group admin keeps their role: when anyone later re-adds them as a member they silently get admin rights back (can remove members, change roles) | `backend/routers/groups_router.py:874` |  |

### Provider Capture APIs (backend) - 12

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B4-01 | medium | BUG-014 fix incomplete: ChatGPT normalization still drops the loser of a unique-index race for good (no retry), losing the first prompt/response of a new conve… | `backend/providers/chatgpt/normalization.py:690` | prior BUG-014 |
| BUG-R11-B4-02 | low | Freepik owner guard bypassed through metadata_json: a teammate's (or any thinner) snapshot replaces the owner's whole metadata, including the prompt and the vi… | `backend/providers/freepik/normalization.py:471` | prior SEC-B4-07 |
| BUG-R11-B4-07 | low | Download / search normalizers always INSERT, so the 'idempotent, safe to re-run' backfill_all (the documented recovery for lost normalizations) duplicates ever… | `backend/providers/freepik/normalization.py:379` | was medium |
| PERF-R11-B4-06 | low | HeyGen / Freepik mirror 'retry' after a partial success re-downloads and re-uploads the already-mirrored video every sweep for up to 6 h, orphaning a new R2 co… | `backend/providers/heygen/asset_mirror.py:154` |  |
| REL-R11-B4-05 | low | BUG-014 fix covers only the unique-key race: any other normalization failure (deadlock between two batches, statement / lock timeout, pooler drop at the chunk … | `backend/providers/normalize_retry.py:24` | prior BUG-014, was medium |
| SEC-R11-B4-01 | low | SEC-B4-07 fix covers only HeyGen/Freepik: Higgsfield, Flow, Suno, ElevenLabs and Envato capture still let a teammate re-attribute someone else's owned generati… | `backend/providers/higgsfield/normalization.py:1121` | prior SEC-B4-07, was medium |
| SEC-R11-B4-02 | low | SEC-B4-05 fix bypass: _safe_stored_content_type checks only the first MIME token and then stores the client's whole string, so mime_type 'video/mp4,text/html' … | `backend/providers/chatgpt/media.py:173` | prior SEC-B4-05 |
| SEC-R11-B4-03 | low | Media-push endpoints in Envato, Splice, Epidemic Sound, ElevenLabs and Suno store the client-chosen content_type (text/html, image/svg+xml) on the R2 object; p… | `backend/providers/envato/router.py:258` | prior SEC-B4-05 |
| SEC-R11-B4-04 | low | ChatGPT capture: any logged-in user's events are merged into another user's conversation by provider_conversation_id - prompts can be added to, or rewritten (m… | `backend/providers/chatgpt/normalization.py:88` |  |
| SEC-R11-B4-06 | low | owner_guard.may_write only compares the URL host: a teammate can re-point another owner's Freepik/HeyGen output link to a different file on the same CDN, and F… | `backend/providers/owner_guard.py:58` | prior SEC-B4-07 |
| SEC-R11-B4-07 | low | Flow asset upload checks 'missing or broken file' before the 150 MB R2 upload but not again after re-loading the row, so a concurrent upload (or a mirror that … | `backend/providers/flow/asset_upload.py:175` | prior SEC-027 |
| SEC-R11-B4-08 | low | Capture ingest's session fallback skips the tool-assignment check that tickets carry: any logged-in employee can file capture events (generations, credits, tas… | `backend/providers/heygen/capture.py:80` |  |

### Reports & Credit Reports (backend) - 14

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| ARCH-R11-01 | medium | Kling 'generations' and the day they belong to are defined three different ways: /api/reports/kling/* counts only network_generation rows by ingest time (creat… | `backend/routers/reports_router.py:1462` | prior BUG-B5-12 |
| ARCH-R11-05 | medium | Which Kling credits are 'real' is decided by two different rules: the Tools usage report zeroes dom_balance_fallback rows without an expected cost and expected… | `backend/routers/it_tools_router.py:2301` | prior ARCH-R11-01 |
| BUG-R11-B5-01 | medium | Credit Report rupee maths now casts every operand to NUMERIC(24,10): one captured credit value >= 1e14 makes the whole Usage & Spend report / Home spend cards … | `backend/utils/credit_report/facts.py:582` | prior MNT-003 |
| BUG-R11-B5-02 | medium | Usage Intelligence 'recorded twice' Kling dedupe only applied to the facts query: client rows, the per-person generation log and Kling accounts by=user still d… | `backend/utils/usage_intelligence/service.py:893` | prior BUG-B5-12 |
| PERF-R11-B5-05 | medium | Live-sheet builds are only coalesced per identical key: every distinct filter/search combination starts another full Usage & Spend build (own pooled connection… | `backend/utils/credit_report/live_cache.py:63` |  |
| SEC-R11-B5-07 | medium | Output download proxy has no overall deadline or size cap: a slow-dripping or endless output URL pins a threadpool thread per download (120 s per read), so a f… | `backend/utils/credit_report/output_media.py:109` |  |
| BUG-R11-B5-03 | low | Round-10 Kling generation rule: rows that no longer count as generations still carry credits/cost, so the daily trend silently drops those credits and credits-… | `backend/utils/usage_intelligence/service.py:2033` | prior BUG-B5-12 |
| BUG-R11-B5-04 | low | _kling_is_generation's EXISTS ignores the dedupe drop list: when the kept starter row is a generate_click and its network_generation copy is dropped, the job c… | `backend/utils/usage_intelligence/service.py:262` | prior BUG-B5-12 |
| BUG-R11-B5-06 | low | AI Tool Usage workbook (/api/reports/ai-workbook.xlsx) bypasses the round-9 date guards: year-9999/0001 dates overflow (500) and the default cycle ends on the … | `backend/utils/ai_report/dataset.py:525` | prior BUG-B5-02 |
| BUG-R11-B5-08 | low | Task bottlenecks: dwell-time and aging figures ignore the period end and are silently truncated at 50,000 rows ordered by task id | `backend/routers/reports_router.py:5459` |  |
| PERF-R11-B5-07 | low | Credit Report exports (full / management / PDF / interactive .xlsm dashboard) have no per-worker export slot: each holds a REPEATABLE READ snapshot connection … | `backend/routers/credit_report_router.py:444` |  |
| SEC-R11-B5-01 | low | Task report export 500s on any task title / description / result / status comment containing a control character (no illegal-XML-char stripping in the new stre… | `backend/utils/xlsx_stream.py:63` |  |
| SEC-R11-B5-05 | low | Same control-character 500 in the other report workbooks: /api/reports/tasks/detail.xlsx (task titles) and the AI workbook (_clip only collapses whitespace, so… | `backend/routers/reports_router.py:5091` |  |
| SEC-R11-B5-06 | low | BUG-B5-02 fix incomplete: /api/reports/credit/purchases does no period bounds check - end=0001-01-0x raises OverflowError (500), and a 0001..9999 window is acc… | `backend/routers/credit_report_router.py:245` | prior BUG-B5-02 |

### Sheets & Sheet Activity (backend) - 10

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B6-02 | medium | Ranking job report with the same keyword twice (duplicate rows, or two spellings that normalise alike) 500s on uq_ranking_checks_keyword_run - autoflush is off… | `backend/services/sheets/ranking_sync.py:368` |  |
| CHK-R11-A-02 | medium | Sheets poller re-downloads and fully re-parses EVERY tracked spreadsheet (up to 20 MB .xlsx, openpyxl full mode) every 90 s inside one web worker with no 'unch… | `backend/services/sheets/__init__.py:133` | prior PERF-011 |
| BUG-R11-B6-03 | low | RankingLog.gs saves a failed report as a hard-sliced JSON string when it exceeds 49,000 chars, so resendRankingLog's JSON.parse fails and the report is silentl… | `apps-script/RankingLog.gs:126` |  |
| BUG-R11-B6-04 | low | Code.gs backup path throws on large multi-cell pastes: newValues (up to 20x20x2,000 chars) is written into ONE _AuditLog cell (50,000-char limit), so when the … | `apps-script/Code.gs:287` |  |
| BUG-R11-B6-09 | low | Sheets CSV exports put the user-chosen sheet name raw into Content-Disposition: any non-Latin-1 character (en dash, curly quote, Hindi, emoji) makes Starlette'… | `backend/routers/sheets_router.py:466` | prior SEC-B5-05 |
| BUG-R11-B6-11 | low | Sheet Activity and Sheets request filters 500 on edge dates: start=0001-01-01 (minus the IST offset) or end=9999-12-31 (+1 day) raise OverflowError in ist_day_… | `backend/services/sheet_activity_service.py:186` | prior BUG-B3-09 |
| PERF-R11-B6-07 | low | Sheets ranking sync / job report re-run the SAME 2,000-row Sheet Activity query once per new, edited or removed keyword (and a 200/500-row query per changed ce… | `backend/services/sheets/ranking_sync.py:96` |  |
| PERF-R11-B6-08 | low | Every ranking view (overview, keywords, alerts, CSVs) loads ALL RankingCheck rows of the sheet with their raw_response JSON (up to 8,000 chars each) into memor… | `backend/services/sheets/ranking_queries.py:136` | was medium |
| SEC-R11-B6-03 | low | SEC-059 rollout is self-defeating: Apps Script checkConfiguration reports 'secret accepted' for ANY key, and both scripts still tell operators to paste the sha… | `apps-script/Code.gs:350` | prior SEC-059 |
| SEC-R11-B6-04 | low | SEC-060 fix only blocks registering spreadsheets that ALREADY have activity rows: a non-admin 'Add Sheets' grantee who registers a link-shared sheet before its… | `backend/routers/sheets_router.py:218` | prior SEC-060 |

### Tasks API (backend) - 5

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B2-03 | medium | A notification send that fails or takes >3 s removes the socket from the hub but leaves it open: ping/pong keeps it alive, so that tab silently receives no rea… | `backend/routers/tasks_router.py:190` |  |
| PERF-R11-B2-06s | medium | Databank (/api/tasks/assets and /assets/directory/*) scans the whole tasks table per request with OFFSET-paged SELECT DISTINCT ... ORDER BY chunks; a media-typ… | `backend/routers/tasks_router.py:4067` |  |
| SEC-R11-B2-01 | medium | PUT /api/tasks/{id}/edit-task skips the status gate: the creator can rewrite assignees, approvers, deadline and department of a submitted, approved or workflow… | `backend/routers/tasks_router.py:7686` |  |
| SEC-R11-B2-02 | medium | Activity clock budget is per client-chosen device id: posting first heartbeats under up to 20 made-up device ids multiplies the claimable active time (SEC-033 … | `backend/routers/activity_router.py:104` | prior SEC-033 |
| BUG-R11-B2-04 | low | add_comment creates notifications but never invalidates the 15 s notifications / outbox-unread caches, and mark_task_seen marks notifications read without inva… | `backend/routers/tasks_router.py:8420` |  |

### AI Library, Sheets & Settings UI (frontend) - 4

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F4-02 | low | Notification Center refetches the whole list on every realtime event with no in-flight guard or sequence check: bursts fire N parallel GETs and an older answer… | `my-dashboard/src/components/settingss/settingsButtons/Notif…:137` |  |
| BUG-R11-F4-08 | low | Notification volume slider saves on every key-up (including Tab / Shift) with no ordering: arrow-key adjustments fire one POST each and an older response can s… | `my-dashboard/src/components/settingss/settingsButtons/Notif…:166` |  |
| BUG-R11-F4-11 | low | AI Library preview jumps to a different file (or closes) whenever the list behind it reloads - it tracks a position index, not the file id, and the list refres… | `my-dashboard/src/components/aiLibrary/AiLibraryPreview.jsx:47` |  |
| SEC-R11-F4-10 | low | AI Library shows any ?drive_error= text from the URL as a trusted in-app error banner (content spoofing / phishing lure) | `my-dashboard/src/components/aiLibrary/AiLibraryPanel.jsx:191` |  |

### Admin Queue UI (frontend) - 1

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F3-04 | low | Login Access bulk 'Disable Login' acts on every selected row incl. the acting admin and other admins (select-all on the 'All' page) - the admin can lock themse… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/a…:310` | was medium |

### Cursor / Claude Code Extension (frontend) - 1

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-E-07 | low | Cursor sync window is 'now minus 3 days', not 'last successful sync minus margin': after any sync outage longer than lookbackDays, the prompts from the gap are… | `cursor-extension/extension.js:131` |  |

### Extension Capture Scripts (frontend) - 9

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-E-01 | medium | Flow and HeyGen capture retry alarms are never handled and their queues are never flushed on startup: a failed upload (or a queue left when the service worker … | `browser-extension/tool-hub-autologin-updater-test/backgroun…:97` |  |
| BUG-R11-E-02 | medium | Claude-in-Chrome capture feeds on its own requests: the sync's GETs to /v1/code/sessions/* fire the onCompleted listener, which bumps lastActivityAt and schedu… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:611` |  |
| BUG-R11-E-03 | low | The flush-backstop alarm that fixed a confirmed 'stranded forever' ChatGPT queue was only added to ChatGPT and Claude: the other 11 capture queues still rely o… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:29` | was medium |
| BUG-R11-E-04 | low | 11 capture queues permanently drop events after ~4 hours of failed uploads, counting 401 'session expired' and 422 batch rejections as attempts, so an expired … | `browser-extension/tool-hub-autologin-updater-test/backgroun…:264` | was medium |
| BUG-R11-E-09 | low | Suno reconciliation cursor advances past clips that are still generating: the walk stops at lastSeenId, so a song that finished while no Suno tab was watching … | `browser-extension/tool-hub-autologin-updater-test/content-s…:1152` |  |
| PERF-R11-E-08 | low | Flow asset sync has no failure memory: assets that can never download are re-fetched every 3 minutes per visible Flow tab forever, and because only the first 1… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:369` |  |
| SEC-R11-E-04 | low | Flow open-bridge trusts any URL whose hostname merely CONTAINS 'accounts.google.com' (and scrapes it out of every fetch/XHR response body): the Labs tab is nav… | `browser-extension/tool-hub-autologin-updater-test/content-f…:553` |  |
| SEC-R11-E-05 | low | Task / client picker is rendered into an OPEN shadow root inside third-party tool pages: the tool site's own JavaScript can read the user's active task titles … | `browser-extension/tool-hub-autologin-updater-test/content-k…:380` |  |
| SEC-R11-E-06 | info | SEC-045 fix applied only to background-main.js: ~35 capture / subscription / task-picker handlers still prefer message.tabId over the real sender tab when pick… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:300` | prior SEC-045 |

### Extension Core & Sync (frontend) - 4

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| SEC-R11-E-01 | medium | Extension accepts a forged or long-expired launch ticket from the tool URL (unsigned payload only): any website can trigger a drive-by wipe of the user's Googl… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:1281` |  |
| BUG-R11-E-06 | low | Per-tab launch map (activeExtensionTabLaunches) and pendingExtensionLaunches are rewritten whole by ~14 unlocked read-modify-write paths: concurrent launches /… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:939` | was medium |
| SEC-R11-E-02 | low | Any tab opened from a launched tool tab inherits its launch: a crafted accounts.google.com OAuth link clicked inside the tool gets the company Google account a… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:875` | was medium |
| SEC-R11-E-03 | low | Any page on localhost / 127.0.0.1 (any port, plain http) is still trusted as the dashboard: it can move the extension's API server to http://localhost:8000 wit… | `browser-extension/tool-hub-autologin-updater-test/backgroun…:560` | prior SEC-004 |

### Frontend Auth & API Client (frontend) - 3

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F1-02 | low | Realtime socket closed with 4409 while its tab is the visible one never reconnects until the user leaves and returns to the tab; repeated 4409s stack visibilit… | `my-dashboard/src/services/api.js:1728` | prior SEC-B2-08 |
| BUG-R11-F1-03 | low | Overlapping fresh checkAuth() calls race: an older /me answer can land last and overwrite the user's newer permissions (and the bootstrap cache) | `my-dashboard/src/context/AuthContext.jsx:161` |  |
| BUG-R11-F1-04 | low | Signed-out visitor on /open-output (or /dashboard) is treated as a 'lost session': the bootstrap /me 401 runs confirmSessionLost + endLostSession and a hard re… | `my-dashboard/src/services/api.js:475` |  |

### Messaging UI (frontend) - 5

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F3-01 | medium | Switching chats while a message is still sending leaves a permanent 'sending' ghost copy in that chat (saved copy now reused for 30 min) | `my-dashboard/src/components/leftsidebar/compofleftsidebar/m…:2648` | prior BUG-F3-03 |
| BUG-R11-F3-02 | medium | Group composer drafts are wiped on every group switch: a later effect clears the text/attachments the draft effect just restored (failed-send text and uploads … | `my-dashboard/src/components/leftsidebar/compofleftsidebar/m…:1788` | prior BUG-F3-01 |
| BUG-R11-F3-03 | medium | Task chat: a comment send or attachment upload that finishes after switching tasks lands in the NEW task (shown in its chat, uploads attached to its next comme… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/m…:362` | prior BUG-023 |
| BUG-R11-F3-05 | low | Inbox Forward / Assign modal: a slow target-list response for a previous task fills the modal opened for the next task (wrong people / departments offered) | `my-dashboard/src/components/leftsidebar/compofleftsidebar/i…:432` |  |
| BUG-R11-F3-06 | low | Pinning a message then switching chats before the server answers puts that message into the NEW chat's pinned bar (and its saved copy) | `my-dashboard/src/components/leftsidebar/compofleftsidebar/m…:3128` |  |

### Realtime, Push & Activity Hooks (frontend) - 1

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F1-01 | low | A 401 on any activity call signs the user out through a side door that skips endLostSession: push subscription, task draft and stored token survive the lost se… | `my-dashboard/src/hooks/useActivityTracker.js:88` | prior LEAK-010, was medium |

### Reports UI (frontend) - 6

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F5-01 | medium | Usage & Spend: a failed live-sheet load (30 s timeout, 500, 403) shows Rs 0 spend, 0 outputs and 'No generations for this selection' instead of an error | `my-dashboard/src/components/reports/ZomatoExcelReportStudio…:317` |  |
| BUG-R11-F5-05 | medium | Usage & Spend Activity tab silently stops at the newest 800 rows: its count, 'Sort by credits/cost', and 'Current tab as CSV' all treat 800 rows as the whole p… | `my-dashboard/src/components/reports/ZomatoExcelReportStudio…:588` |  |
| BUG-R11-F5-03 | low | Usage Intelligence 'Individual' report shows the previously picked person's panel and KPIs under the newly picked name until the new answer lands (keepPrevious… | `my-dashboard/src/components/reports/sections/UsageIntellige…:78` |  |
| BUG-R11-F5-04 | low | Report Builder CSV / Excel / PPT / PDF export buttons have no busy state or guard: each click re-runs buildAll (every live endpoint + drill fetches) and a serv… | `my-dashboard/src/components/reports/reportBuilder/ReportBui…:408` |  |
| BUG-R11-F5-06 | low | Analytics Library search writes every keystroke into the browser history (setSearchParams with replace:false): typing a query adds one Back step per character | `my-dashboard/src/components/reports/reportBuilderV2/ReportB…:75` |  |
| PERF-R11-F5-02 | low | Usage & Spend Account multi-select starts a full live-sheet build (and a purchases query) on every tick, with nothing cancelled | `my-dashboard/src/components/reports/usageSpend/Dropdown.jsx:72` | was medium |

### Tasks UI (frontend) - 4

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F4-01 | low | Assign Task attachments: files added or removed while 'Upload Files' is running are silently undone when the upload finishes (stale files snapshot) | `my-dashboard/src/components/leftsidebar/compofleftsidebar/a…:102` | was medium |
| BUG-R11-F4-04 | low | Databank Directory view: folder groups from a superseded search / media / department / sort filter can overwrite the current ones (cache key ignores the base f… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/t…:952` | prior BUG-026 |
| BUG-R11-F4-06 | low | Tracking 'Hold task': a past or invalid auto-unhold time only shows 'Action failed' - the validation message thrown by buildHoldUntil is dropped | `my-dashboard/src/components/leftsidebar/compofleftsidebar/t…:623` |  |
| PERF-R11-F4-07 | low | Tracking start / submit / forward still reload tracking (and inbox/outbox) 2-3 times per action: useUpdateTaskStatus already invalidates and waits, then the pa… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/t…:617` | prior PERF-F4-02 |

### Workspace Tools Launcher (frontend) - 5

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-F2-02 | low | Usage dashboard 'Day-level consumption' bar chart silently drops every day after the 16th: bars have a 28-unit minimum width inside a fixed 760-wide viewBox, s… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/w…:180` | was medium |
| BUG-R11-F2-05 | low | 'Copy username / Copy password' buttons fail silently: copyToClipboard's rejection is unhandled and a missing Clipboard API returns false with no message | `my-dashboard/src/components/leftsidebar/compofleftsidebar/w…:336` |  |
| BUG-R11-F2-06 | low | Charts view 'Total credits burned' / average / peak day are summed over the date-key list, which getUsageDateRangeKeys silently caps at 1,100 days: a longer ra… | `my-dashboard/src/components/leftsidebar/compofleftsidebar/w…:121` |  |
| SEC-R11-F2-01 | low | SEC-057 regression: launch tickets moved to the #fragment, but 8 content scripts' URL cleanup re-appends location.hash, so the extension ticket and 24 h usage … | `my-dashboard/src/components/leftsidebar/compofleftsidebar/w…:476` | prior SEC-057, was medium |
| SEC-R11-F2-04 | low | SEC-057 fix incomplete: the incognito launch path (always used for ChatGPT and Flow) still copies both tickets into the QUERY string in content-dashboard.js, s… | `browser-extension/tool-hub-autologin-updater-test/content-d…:163` | prior SEC-057 |

### Deploy & Config (infra) - 3

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| REL-R11-A-03 | medium | Every droplet deploy is a full outage that kills in-flight work: both uvicorn workers live in ONE pm2 fork-mode app with no kill_timeout, so 'pm2 reload backen… | `backend/ecosystem.config.cjs:6` |  |
| REL-R11-B6-10 | low | render.yaml deploys with ENVIRONMENT=production and autoDeploy but never runs run_db_migrations.py, and production turns startup schema sync off - every model … | `render.yaml:6` | was medium |
| SEC-R11-B6-05 | low | Production accepts the .env.example placeholder SECRET_KEY (and any short key): sessions are stateless signed tokens, so a copied-but-unedited .env lets anyone… | `backend/.env.example:3` | prior SEC-020, was medium |

### Edge Worker (infra) - 4

| ID | Sev | Problem | File | Flags |
|---|---|---|---|---|
| BUG-R11-B6-01 | low | Edge worker session check (round 10) has no timeout and no memo on origin failure: when the origin is slow or 5xx, every cache hit waits on / re-sends /api/aut… | `my-dashboard/cloudflare/worker.js:266` | prior SEC-B6-22, was medium |
| BUG-R11-B6-05 | low | Edge purge deletes every per-session KV key one by one inside a single Worker invocation (10 prefixes per task change); past Cloudflare's per-invocation KV ope… | `my-dashboard/cloudflare/worker.js:345` |  |
| SEC-R11-B6-01 | low | Edge session check (round 10) is bypassable with a duplicate session_id cookie: the worker keys the cache on the FIRST cookie, the origin's /api/auth/me valida… | `my-dashboard/cloudflare/worker.js:127` | prior SEC-B6-22 |
| SEC-R11-B6-07 | low | Edge session check fails OPEN on any non-401/403 answer, and the caller controls the headers sent to /api/auth/me: an oversized Cookie makes the origin proxy a… | `my-dashboard/cloudflare/worker.js:270` | prior SEC-B6-22 |

## Dismissed or merged

| ID | Why |
|---|---|
| BUG-R11-B1-01 | duplicate of SEC-R11-B1-09: Same root cause and same lines (auth_router.py:260/294/312 reached from from_thread.run at :899/:1059/:1073/:1829). SEC-R11-B1-09 kept: it carries a working standalone rep… |
| PERF-R11-E-05 | duplicate of PERF-R11-A-02: Same code (collector.js:126 full bubble scan, :196 late filter, :46 sql.js whole-file load, extension.js:226 timer) and same fix as PERF-R11-A-02. |
| SEC-R11-B5-02 | duplicate of BUG-R11-B5-01: Same root cause and same lines (facts.py:582/616-621 Numeric(24,10) cast). BUG-R11-B5-01 kept (cites the ingest paths and the unconstrained Money type that makes the cast … |
| SEC-R11-B5-03 | duplicate of PERF-R11-B5-05: Same code (credit_report_router.py:194-224 key + live_cache.shared_build) and same fix; PERF-R11-B5-05 kept. |
| BUG-R11-B1-02 | duplicate of SEC-R11-B1-04: Same code (auth_router.py:403-404 early return without clearing rate_limit_counters rows) and same two effects as SEC-R11-B1-04. |
| BUG-R11-B1-05 | duplicate of SEC-R11-B1-08: Same root cause (r2_storage.build_client() on boto3's default Session, r2_storage.py:67-77) and the same one-line fix; the per-row to_dict call sites should be added to SE… |
| REL-R11-B4-05s | duplicate of BUG-R11-B4-08: Same root cause, same lines (cursor/router.py:319/341, claude_code/router.py:271-284, cursor-extension/extension.js:166) and same fix (strip NUL + per-row savepoint) as BU… |
| SEC-R11-B5-04 | duplicate of PERF-R11-B5-07: Same missing _export_slot on credit_report_router.py export_credit_report/_export_dashboard; PERF-R11-B5-07 kept. |

## Files

- `audit/round11/findings.json` - the list with statuses (fix from this); `findings_raw.json` - before verification;
  `results/*.jsonl` - each reviewer's raw output; `verify/V*_verdicts.jsonl` - the verifier's verdict per finding;
  `AGENT_BRIEF.md`, `VERIFY_BRIEF.md`, `batches/` - what the agents were given; `PROGRESS.md` - the run log.
