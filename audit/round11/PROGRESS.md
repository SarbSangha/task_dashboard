# Round 11 - full re-audit with the agents (started 2026-12-01, office PC)

User: "run the agents again to find the bugs in the system".
Brief: `audit/round11/AGENT_BRIEF.md` - batches: `audit/round11/batches/*.txt` (round 9's + round-10 files +
extension batches E1 / E2) - known findings: `audit/round11/existing_findings_compact.txt` (331).
Results: `audit/round11/results/<agent>-<batch>.jsonl` (one finding per line, appended as found - a stopped
agent can be restarted with the same prompt; it skips ids already in its file).
Run at most 2 agents at a time.

| Wave | Agents | Status |
|---|---|---|
| 1 | security-B1, bug-B1 | done: security-B1 10 (2 high, 3 medium, 5 low); bug-B1 7 (1 high, 3 medium, 3 low) |
| 2 | security-B2, bug-B2 | done: security-B2 7 (5 medium, 2 low); bug-B2 7 (4 medium, 3 low) |
| 3 | security-B3, bug-B3 | done: security-B3 7 (4 medium, 3 low); bug-B3 9 (9 low) |
| 4 | security-B4, bug-B4 | done: security-B4 8 (1 medium, 7 low); bug-B4 8 (6 medium, 2 low) |
| 5 | security-B5, bug-B5 | done: security-B5 7 (3 medium, 4 low); bug-B5 8 (3 medium, 5 low) |
| 6 | security-B6, bug-B6 | done: security-B6 8 (3 medium, 5 low); bug-B6 11 (4 medium, 7 low) |
| 7 | frontend-F1, frontend-F2 | done: F1 4 (1 medium, 3 low); F2 6 (3 medium, 3 low) |
| 8 | frontend-F3, frontend-F4 | done: F3 6 (4 medium, 2 low); F4 11 (3 medium, 8 low) |
| 9 | frontend-F5, architect (whole system) | F5 done (6: 3 medium, 3 low); architect: cut off by a login error after 3 findings, restarted (resumes from its file) |
| 10 | security-E (E1+E2), bug-E (E1+E2) | done: security-E 6 (2 medium, 3 low, 1 info); bug-E 9 (6 medium, 3 low) |
| 11 | adversarial-verifier V1-V6 (`_merge.py` -> `verify/Vn_input.json`; brief `VERIFY_BRIEF.md`) | V1, V2 done (all verdicts saved before a usage-limit cut-off; both highs confirmed, 4 duplicates, 6 downgraded, 1 new medium in V1_new.jsonl); ALL DONE (V1-V6): 160 reported -> 152 confirmed open (2 high, 50 medium, 99 low, 1 info), 8 duplicates, 0 dismissed as wrong, 20 downgraded, 1 new medium from the verifier |

**Result (2026-12-01):** verdicts applied by `_apply_verdicts.py` -> `findings.json`; report `AUDIT_REPORT_ROUND11.md`
(`_write_report.py`); `audit/OPEN_BUGS.md` regenerated with a round-11 section. NOTHING FIXED YET - waiting for the
user's go-ahead on what to fix (suggested order: the 2 highs, then the 8 medium crash-risk items, then the round-10
regressions, then the rest by component). Fixes should follow the round-10 routine (snap.py before the first edit of a
file, tests in a new `backend/tests/round11_fixes_smoke.py`, FIX_LOG, rebuild the patch).

Raw merged list: `findings_raw.json` (159 after the architect finished; 6 ids from security-B3 got an `s` suffix because bug-B3 used the same numbers). Architect's two self-corrections are in the `author_note` field.

After the verifier: merge into `audit/round11/findings.json`, report to the user, ask before fixing.

**Fixes (2026-12-01, office PC):** user: "fix all the crash and freeze bugs first" -> the 13 crash_risk findings are FIXED
(SEC-R11-B1-09, SEC-R11-B1-02, SEC-R11-B3-05, SEC-R11-B6-02, PERF-R11-B4-04, PERF-R11-B3-04, BUG-R11-B4-03, BUG-R11-B4-08,
BUG-R11-F2-03, BUG-R11-F4-05, BUG-R11-F4-09, BUG-R11-F4-03, PERF-R11-A-02). Details: audit/FIX_LOG.md "Round 11";
statuses in findings.json (status fixed + fix_note); tests backend/tests/round11_fixes_smoke.py and
cursor-extension/test/collector.test.js; report regenerated (`_write_report.py`, now with a Fixed section).
Still open: 139 (0 high, 42 medium, 96 low, 1 info) - next: the round-10 regressions (prior_id), then the rest by component.
