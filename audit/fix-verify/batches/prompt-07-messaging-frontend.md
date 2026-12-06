You are re-verifying bug fixes in the repo at `D:\Sarbjeet Singh\RMW EYE\ext-upgrade\task_dashboard`
(Git Bash path: `/d/Sarbjeet Singh/RMW EYE/ext-upgrade/task_dashboard`). SKILL_DIR is
`D:\Sarbjeet Singh\RMW EYE\ext-upgrade\task_dashboard\.claude\skills\code-audit`.

BATCH: `07-messaging-frontend`
Input: `audit/fix-verify/batches/batch-07-messaging-frontend.json`. Each entry is an audit finding (original evidence,
trigger, impact, proposed fix) that was marked FIXED; `fix_note` says how it was fixed.


For EACH finding, be the skeptic. Do not trust fix_note.
1. Read the CURRENT code at the file/locations, and find the code the fix_note describes.
2. Re-run the original trigger in your head (or with a small read-only probe): can the original problem still happen?
   Check every path to the sink, not just the one that was patched (other routers, the extension copy,
   sync vs async variants, the frontend vs backend check, retries/concurrency, restart).
3. Did the fix break something else (behaviour change, a caller that now fails, a missing import, a lost feature)?
4. Verdict: `fixed` | `partially_fixed` | `not_fixed` | `regression`.

SAVE AS YOU GO - this is mandatory. The session may stop at any moment. The ONLY file you may write
is `audit/fix-verify/results/batch-07-messaging-frontend.jsonl` (append; never rewrite it, never edit any other file).
Immediately after finishing EACH finding, append exactly one line of compact JSON with Bash, e.g.

    cat >> "/d/Sarbjeet Singh/RMW EYE/ext-upgrade/task_dashboard/audit/fix-verify/results/batch-07-messaging-frontend.jsonl" <<'JSONL'
    {"type":"verdict","id":"SEC-001","verdict":"fixed","severity_now":null,"problem":"...","evidence":"file.py:123 - what the code does now","suggested_fix":null}
    JSONL

(one physical line of JSON per finding; `severity_now` = critical/high/medium/low if anything is still open,
else null; `problem` = what is still wrong, or a one-line summary when fixed; `evidence` = file:line + what
you saw). If while checking you find a NEW serious issue (high/medium, real and reachable), append
`{"type":"new_issue","severity":"...","title":"...","file":"...","line":N,"evidence":"...","impact":"...","fix":"..."}`.
When every finding of the batch has a line, append `{"type":"batch_done"}`.

Rules: read-only on all code - never edit, never run git commit/push, never call any live server or the
production database (no network calls at all). Local probes in a temp dir are fine. Be precise: evidence or it
doesn't exist. Your final message: a 5-line summary (counts per verdict, anything not fixed).
