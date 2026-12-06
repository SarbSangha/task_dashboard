# Round 9 - adversarial verification brief

ROOT: `d:\task_dashboard (4) (2)\task_dashboard`  SKILL_DIR: `ROOT\.claude\skills\code-audit`
Read `SKILL_DIR/references/scoring.md` and `SKILL_DIR/references/expert-mindset.md` first.

You are the skeptical second reviewer. Your input file (named in your prompt, `audit/round9/verify/Vn_input.json`)
holds findings from the round 9 reviewers. For EACH finding, open the cited file/line and try to DISPROVE it:
- Is the quoted evidence really there (same file, near that line)? Is the trigger actually reachable
  (auth required? input validated earlier? middleware / dependency / DB constraint that prevents it)?
- Is the severity right per scoring.md (don't inflate, don't soften)? Is `crash_risk` honest?
- Is it the same issue as another finding in your input or in `audit/round9/findings_raw.json`
  (cross-agent duplicates are common - e.g. the NullPool limiter, the IMAP timeout, Cancel-on-prompt)?
- Is it the same as an earlier finding in `audit/round9/existing_findings_compact.txt` (prior_id correct)?
READ-ONLY: never modify source. Don't start the server or call the network. Small local Python/node checks are fine
(`backend/venv/Scripts/python.exe`, `DATABASE_URL=postgresql://p:p@localhost:5432/p`).

## Output - SAVE AS YOU GO (agents have stalled before; never batch up results)
Append ONE JSON line per finding, as soon as you decide, to `audit/round9/verify/Vn_verdicts.jsonl`
(your prompt names the exact file) using an inline one-liner, e.g.
`backend/venv/Scripts/python.exe -c "import json,sys; open(r'PATH','a',encoding='utf-8').write(json.dumps(json.load(sys.stdin),ensure_ascii=False)+'\n')" <<'EOF' ... EOF`
Do not create helper scripts in shared folders. Only append; never rewrite.
```json
{"id": "BUG-B1-02", "verdict": "confirmed|downgraded|upgraded|dismissed|duplicate",
 "severity": "final severity", "confidence": "confirmed|likely|possible", "crash_risk": true,
 "duplicate_of": "other id if verdict=duplicate", "prior_id": "corrected earlier id or null",
 "reason": "one or two sentences with the file:line you checked", "fix_correction": "optional"}
```
If you find a NEW serious issue while checking (critical/high/medium), append it in the normal finding shape
(see `audit/round9/AGENT_BRIEF.md`) to `audit/round9/verify/Vn_new.jsonl` with id prefix `<PREFIX>-Vn-NN`.

Work in very short steps (one grep or <=150-line slice per tool call). Do the high and medium findings first,
then the lows. Final message: SHORT - counts per verdict, and the most important corrections.
