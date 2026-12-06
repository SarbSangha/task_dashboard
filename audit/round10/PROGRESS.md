# Round 10 - fixing the original-audit open bugs one by one (started 2026-11-30, office PC)

User decisions (2026-11-30): extensions may be edited (local only - no release / signing / publishing);
fixes that change what capture records are accepted (log each change); ARCH-003/005/007 stay plan only.

Before the first edit of a file: `python audit/round10/snap.py <path>` (adds it to the patch list and saves the
original when the zip has none). Log each fix in audit/FIX_LOG.md ("Round 10"), test in
backend/tests/round10_original_fixes_smoke.py, then mark it below and in audit/findings.json.

Status: `todo` / `done` / `skipped (why)` / `ask` (needs the user).

## A. Backend, small and contained
| ID | Status | Note |
|---|---|---|
| BUG-009 | done | it_tools_router: new _not_expected_lock_click() coalesces event_type/source, used by all 3 usage-report queries - generate_clicks (and any event) with NULL source no longer vanish (NOT(a AND NULL) was NULL). Test: round10 BUG-009. |
| PERF-007 | done | it_tools_router.launch_tool reads the tool without a lock; only single-seat tools are re-read with FOR UPDATE (populate_existing). Shared tools no longer queue launches. Test: round10 PERF-007. |
| BUG-022 | done | generation_records_router: claim and revoke-claim load the record with FOR UPDATE - a second simultaneous claimer now waits, re-reads 'resolved' and gets 409. Test: round10 BUG-022. |
| REL-007 | done | generation_recovery.import_generation_recovery_audit: on failure rollback first, then re-get the audit and mark it failed in a clean transaction (error capped at 2000 chars). Partial imports are no longer committed and the audit never sticks at 'started'. Test: round10 REL-007. |
| SEC-046 | done | utils/url_safety.external_redirect: /api/files/open, /download and /thumbnail redirect to an external url only for navigations from our own pages (Sec-Fetch-Site same-origin/same-site, or same-host Referer); from an email / other site they show an escaped 'leaving RMW' page naming the host. Thumbnai |
| SEC-050 | done | envato/freepik/heygen/higgsfield POST /sync/cursor: actor is mandatory (no session/ticket -> refused, nothing written), credential resolved with the capture own/launched rule; a client credential_id that isn't theirs -> 403. The extension sends session + tickets and no credential_id, so its walker i |
| SEC-030 | done | credit_report_router /output/{tool}/{id} and /download: allowed for Usage & Spend (credit_report) grantees - the report and RMW AI links - or the generation's own owner (_output_owner_ids per tool: Kling usage event / record owner, conversation owner, source owner_user_id); everyone else 404. Test:  |
| REL-010 | done | claude_code/router: _gunzip_capped rejects truncated gzip (400) and reads multi-member bodies under the same total cap (trailing zero padding OK); receive_logs checks the token then db.close() before streaming the body, and re-resolves the token for the write. Test: round10 REL-010; existing claude/ |
| BUG-010 | done | New table consumed_extension_tickets (models_new.ConsumedExtensionTicket, digest only) + utils/ticket_claims: /extension/otp and /extension/auth-link pre-check the ticket before the mailbox poll and claim it atomically (primary key, all workers, survives restarts) once a code/link is found - a secon |
| SEC-048 | done | it_tools_router GET /launch/{ticket}: refused (403) unless the browser's dashboard session is the ticket's own user, and single-use via the consumed_extension_tickets claim (kind 'launch'; a replay -> 410). The ticket already expires in 60 s. Test: round10 SEC-048. |
| SEC-060 | done | sheet_activity_router._scope keeps only memberships with 'open' on; sheets_router.create_sheet: a non-admin can't register a spreadsheet whose edit history is already tracked (403), and a non-admin's sheet whose first read fails is unregistered (400). sheet_access_smoke creates the sheet_activity ta |
| SEC-033 | done | activity_router._within_elapsed_budget: a browser's counters can't grow by more than the server time since its last report (+120 s slack); a first report of the day (or the legacy no-device key) is capped at the time since the day began; over-claims are scaled down. Normal heartbeats untouched. acti |
| SEC-027 | done | flow/asset_upload.upload_asset: caller must be the capture's owner, an admin, or assigned to Flow (capture_access.ensure_can_push_media); only a missing/broken file can be filled (good file -> 409); only mp4/webm/jpeg/png/webp (SVG refused) and the bytes are sniffed and must match the label. The ext |
| SEC-020 | done | credential_crypto: MultiFernet - encrypt with TOOL_CREDENTIAL_ENCRYPTION_KEY (else SECRET_KEY-derived, unchanged), decrypt also with TOOL_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS and the SECRET_KEY-derived key, so moving to a dedicated key loses nothing; reencrypt() rotates a value; dev literal refused in |
| SEC-051 | done | credit_report/output_media.open_output_stream: after connecting, the peer IP actually connected to must be public (utils/safe_fetch._peer_is_public, the mirror rule) - a DNS answer that flips to an internal address between the check and the connect is refused. Also credit_report_smoke updated for SE |
| LEAK-009 | done | clients_router /api/clients/active and tasks_router /api/tasks/my-active read X-Usage-Ticket / X-Extension-Ticket headers first (query still accepted for already-released extensions); both extension folders send the tickets as headers at all 42 call sites (22 files). Deploy the backend before releas |

## B. Capture data (user accepted the change)
| ID | Status | Note |
|---|---|---|
| BUG-007 | done | it_tools_router usage-event create: a Kling asset_history_discovered event (a job only a history scan saw) is credited to the one person who started Kling jobs on that account within +-30 days (_kling_history_owner, the Credit Report's sole-starter rule); otherwise it stays with the scanner flagged  |
| BUG-008 | done | it_tools_router usage-event: event_date from historical_occurred_at / now is the IST day (_ist_date, +5:30) in all three places (create, update, lifecycle-only update) - a 00:00-05:30 IST generation was dated the UTC day before and, being earlier, overwrote the extension's IST date. Existing rows: r |
| BUG-013 | done | db_migrations.ensure_null_credential_capture_indexes (run from the Postgres schema step): partial unique index ux_<table>_nullcred_event on (provider, client_event_id) WHERE credential_id IS NULL for all 11 capture-event tables; each in a savepoint - a table that already holds duplicate rows is skip |
| BUG-014 | done | New providers/normalize_retry.normalize_with_race_retry: each capture event is normalized in a savepoint and, after a unique-key race (IntegrityError - raised only once the winner committed), retried once, which takes the normalizer's update path so the newer snapshot (completed status, credits) lan |

## C. Dashboard
| ID | Status | Note |
|---|---|---|
| BUG-026 | done | TrendingsPanel.jsx: a Databank 'load more' request remembers the filter key (media type, department, search, sort) it was made for and drops its answer (and its error) if the filters changed while it was in flight. Test: round10 dashboard checks. |
| BUG-027 | done | Tools.jsx usage poll: the launch-history refresh now gets the same AbortController as the usage refresh (aborted when filters change / on unmount) and ignores an answer after abort. Test: round10 dashboard checks. |
| PERF-010 | done | New my-dashboard/src/utils/visiblePoll.js whenVisible(): wraps a setInterval callback to skip ticks while the tab is hidden and never overlap a still-running call; applied to 15 capture-center polls (Explorer metrics, Developer Tools live feeds, ChatGPT live feed, Cursor devices). Tools.jsx usage po |
| SEC-057 | done | Tools.jsx buildExtensionLaunchUrl and the extension's appendExtensionLaunchParamsToUrl (both folders) put the extension / usage tickets only in the #fragment, which browsers never send to the third-party tool's server; every content script already reads the fragment (checked all of them). The tool s |

## D. Extensions (local only)
| ID | Status | Note |
|---|---|---|
| BUG-005 | done | Both extension folders: background-main.js usage-event retry queue - enqueue runs under a promise-chain lock, a flush merges its results into the LATEST queue under the lock (it wrote back its pre-upload snapshot, deleting every report queued during the upload), and a second flush joins the running  |
| LEAK-006 | done | 12 auto-login content scripts x 2 folders (claude, envato, epidemicsound, figma, google, grammarly, heygen, higgsfield, microsoft, semrush, splice, suno): a 5 s check disconnects the page-wide subtree MutationObserver and clears the 4 s keep-alive once STATE.settled, and re-attaches both with the sa |
| SEC-045 | done | background-main.js (both folders): the 10 credential / OTP / OTP-baseline / auth-link / TOTP / task & client picker handlers use the browser's real sender tab (sender.tab.id) first and message.tabId only when there is none (the extension's own pages) - a content script could name another tab's id an |
| PERF-005 | done | content-dashboard.js (both folders): the duplicate 5 s sync interval and duplicate visibilitychange listener removed; the single 3 s poll drops to every 30 s while the dashboard tab is hidden (capture keeps its token; focus / visibility / storage events still resync at once). background-main.js sync |
| MNT-001 | done | content-chatgpt-network.js (both folders): the raw-frame archive (up to 3000 untruncated frames) only records while capture DEBUG is on, and window.__rmwRawFrameArchive / __rmwExportRawFrames / __rmwClearRawFrameArchive exist only then; turning debug off empties the archive and removes the hooks. Ch |
| SEC-063 | done | background-claude-capture.js getClaudeCaptureUploadSettings (both folders): an event pinned to a non-allow-listed apiBase (a poisoned value from before SEC-001, still in the persisted Claude queue) is uploaded to the current trusted server instead of the foreign one. Extension tests green. |
| LEAK-005 | done | cursor-extension/lib/claudeSetup.js: settings.json.bak is written with our OTEL_EXPORTER_OTLP_HEADERS bearer token blanked (only when the file reports to us; a person's own collector headers are kept), so Disconnect leaves no token on disk and an older .bak is overwritten clean on the next write. Te |
| SEC-021 | done | cursor-extension/package.json: dashboardUrl, trackerToken, serverUrl, userName, apiKey, sendPromptText, maxPromptChars, fetchAccountUsage and databasePath are scope 'machine' (only the person's own settings, never a repo's .vscode/settings.json), and capabilities.untrustedWorkspaces = limited with t |
| LEAK-007 | done | browser-extension/release_extension.py: init-key writes the signing key encrypted (BestAvailableEncryption, passphrase >= 12 chars from a hidden prompt or RMW_SIGNING_PASSPHRASE, owner-only file mode where supported); new encrypt-key command encrypts an existing plain key in place with the same publ |

## E. Large / needs steps outside the repo (check with the user first)
| ID | Status | Note |
|---|---|---|
| SEC-022 | partly | Server side (the extension can't make page data trustworthy: anything a MAIN-world script reads, the page can forge, and MV3 background scripts can't read response bodies): utils/kling_trade_credits now counts a ledger row repeated in one report once (one forged batch multiplied a generation's cost) |
| CHK-003 | done | extension_release_router /installs/command: last_seen_at written at most every 10 min (was a DB write on every poll from every browser); latest release + minimum version read from a 30 s per-process cache, cleared at once by publish / make-current / the minimum-version setting. Updater extension: fo |
| PERF-008 | done | New utils/login_hash.py + ITPortalToolCredential.login_hash / login_hash_kid (indexed, migration adds them): a model listener keeps HMAC(key, normalized login) in step with every login write. it_tools_router._flow_account_for_login (Flow / Suno / Epidemic balance, subscription routes) finds the acco |
| MNT-003 | done | Round 10 part 2 - storage: new database_config.Money = Numeric(asdecimal=False) on the 29 money / credit columns of 11 tables (usage events, generation records, balance snapshots, ranking runs, Claude Code, Cursor, Envato, Figma, Freepik, HeyGen, Higgsfield): exact NUMERIC in the database, floats in |
| MNT-005 | partly | First, safe step of the split: the usage dashboard's 28 helpers and its 4 chart components (699 lines, self-contained) moved unchanged out of Tools.jsx into usageHelpers.js and UsageCharts.jsx, and normalizeToolSlug into toolSlug.js (shared). Tools.jsx 4,816 -> 4,137 lines. eslint 0 errors, still 22 |
| SEC-059 | done | sheet_activity_router: per-spreadsheet keys - spreadsheet_key(id) = HMAC(SHEET_ACTIVITY_WEBHOOK_SECRET, id); POST /api/sheet-activity and /api/sheets/ranking-results accept a key only for the spreadsheet(s) in the request. The shared secret is still accepted (logged warning) until SHEET_ACTIVITY_ACC |
| SEC-061 | done | Extension versions raised (updater 0.1.103 -> 0.1.104, tool-hub-autologin 0.1.91 -> 0.1.92). release_extension.py build refuses any .js that trusts a whole hosting domain (DASHBOARD_HOST_SUFFIXES or a bare '.onrender.com' / '.workers.dev' suffix; comments ignored) - the old 0.1.103 zip has 8 such li |
| ARCH-006 | done | Login / forgot-password / register rate limits and the failed-login counters: when Redis is not configured they now count in a shared database table (new rate_limit_counters + utils/db_counters.py, one atomic INSERT ... ON CONFLICT DO UPDATE ... RETURNING), not per-worker memory (N workers = N x loo |

## Plan only (not fixed): ARCH-003, ARCH-005, ARCH-007
