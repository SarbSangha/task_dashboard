# Open bugs - task_dashboard

_Made 2026-12-02 from `audit/findings.json` and `audit/round9/findings.json` (everything whose status is not fixed / dismissed / accepted)._

| List | Open | By severity |
|---|---|---|
| Original audit | 5 | medium 4, low 1 |
| Round 9 re-audit | 1 | low 1 |
| Round 11 re-audit (2026-12-01, verified; the 13 crash / freeze items are fixed) | 0 |  |

Notes:

- Round 11 (2026-12-01): a full agent re-audit after round 10 found and verified 152 items; the 13 that could crash or freeze something (2 high, 8 medium, 3 low) were fixed the same day (audit/FIX_LOG.md, Round 11; test backend/tests/round11_fixes_smoke.py). Section 0 lists what is still open; see audit/round11/AUDIT_REPORT_ROUND11.md.
- Round 10 (2026-11-30) fixed 39 original-audit items (MNT-003 finished in part 2) and, in part 2, closed 10 of the 11 round-9 items (8 fixed, SEC-B5-09 accepted, BUG-B3-10 not exploitable); see audit/FIX_LOG.md.
- ARCH-003 / ARCH-005 / ARCH-007: major architecture work you will do later (plans in audit/refactor-plans.md).
- SEC-B6-25 is a deployment change, waiting on your review of the explanation.
- Several fixed items still need a step from you to take effect (migrations, extension 0.1.104 publish, signing-key encryption, per-sheet Apps Script keys) - see YOUR STEP(S) in audit/FIX_LOG.md.

## 0. Round 11 re-audit - 0 still open (13 crash / freeze items fixed 2026-12-01)

Full detail and a 'fix first' list: `audit/round11/AUDIT_REPORT_ROUND11.md`.

| # | ID | Severity | Area | Problem | Why it is still open |
|---|---|---|---|---|---|

## 1. Round 9 re-audit - 1 open

| # | ID | Severity | Area | Problem | Why it is still open |
|---|---|---|---|---|---|
| 1 | SEC-B6-25 | low | Deploy & Config | PM2 config binds uvicorn to 0.0.0.0:8000 behind nginx: if the port is reachable, clients bypass nginx (TLS, body limits) and, because _request_ip trusts the right-most X-Forwarded-For entry unconditionally, can spoof their IP and reset the login rate limit | Round 11 verifier: confirmed - ecosystem.config.cjs:7-15 binds 0.0.0.0:8000 and auth_router.py:159-169 trusts the right-most XFF entry when TRUSTED_PROXY_HOPS=1, which is attacker-chosen if port 8000 is reachable directly. Whether it is reachable depe |

## 2. Original audit - 5 open

| # | ID | Severity | Area | Problem | Why it is still open |
|---|---|---|---|---|---|
| 1 | ARCH-003 | medium | Data Layer & Migrations | Schema is managed by four overlapping mechanisms with no version table; one 2.5k-line transaction issues 202 non-concurrent CREATE INDEX | Round 11 verifier: confirmed - db_migrations.py runs 202 CREATE INDEX inside engine.begin(). _skip_existing_index (1546-1551) skips indexes that already exist, so the locking risk applies only to new indexes, but the design issue stands. |
| 2 | ARCH-005 | medium | Extension Capture Scripts | Duplicated client code: two ~87k-line extension trees and 11 near-identical task-modal content scripts | Round 11 verifier: confirmed - The duplicated trees and task-modal scripts exist as described; maintainability. |
| 3 | SEC-022 | medium | Extension Capture Scripts | Usage, credit-ledger and balance telemetry is accepted from page-forgeable window.postMessage and uploaded with the user's session | Round 11 verifier: confirmed - The source/origin checks in content-kling.js do not stop any script in the MAIN world from posting the same message, so an employee can forge telemetry about shared company accounts. |
| 4 | ARCH-007 | medium | Provider Capture APIs | Ownership/identity resolution is copy-pasted into ~13 provider pipelines; this is the root cause behind the merge_duplicate_* / reset_misattributed_* repair scripts | Round 11 verifier: confirmed - The attribution logic is copied as described, and the repair scripts are the symptom. |
| 5 | MNT-005 | low | Workspace Tools Launcher | Tools.jsx is a 4,785-line component holding launch, credential admin, mailbox, usage and reporting state | Deferred: extension / tools / capture area the owner asked not to touch in this pass. |
