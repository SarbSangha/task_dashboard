# Round 11 - adversarial verification brief

ROOT: `d:\Sarbjeet Singh\RMW EYE\bug fixed\task_dashboard`  SKILL_DIR: `ROOT\.claude\skills\code-audit`
Read `SKILL_DIR/references/scoring.md` and `SKILL_DIR/references/expert-mindset.md` first.

You are the skeptical second reviewer. Your input file (named in your prompt, `audit/round11/verify/Vn_input.json`)
holds findings from the round-11 reviewers. For EACH finding, open the cited file/line and try to DISPROVE it:
- Is the quoted evidence really there (same file, near that line)? Is the trigger actually reachable
  (auth required? input validated earlier? a middleware / dependency / DB constraint / frontend check that
  prevents it)? Does the described impact really follow?
- Is the severity right per scoring.md (don't inflate, don't soften)? Is `crash_risk` honest?
- Is it the same issue as another finding? `possible_duplicate_of` lists candidates (same file / nearby line, or
  same prior_id) - two reviewers covered every backend batch, so cross-agent duplicates are common. Keep the
  better-evidenced one, mark the other `duplicate` with `duplicate_of`.
- Is it really new? `audit/round11/existing_findings_compact.txt` has all 331 earlier findings; if it is the
  same issue as an earlier one that is `open` / `accepted` / `dismissed`, mark it `duplicate` with
  `duplicate_of` = that earlier id. If it is a regression or an incomplete fix of an earlier `fixed` one, keep it
  and set `prior_id`.
- Several findings concern code changed in round 10 (see the "Round 10" sections of `audit/FIX_LOG.md`) -
  check the current code, not what the fix log describes.

READ-ONLY: never modify source. Don't start the server. **Never import backend modules or connect to any
database** (importing backend code loads `backend/.env`, the user's test DB). Small standalone checks are fine:
`backend/venv_old_office_pc/Scripts/python.exe -c` with no backend imports, or `node -e`.

## Output - SAVE AS YOU GO
Append ONE JSON line per finding, as soon as you decide, to `audit/round11/verify/Vn_verdicts.jsonl` (your prompt
names the file). Before starting, read that file if it exists and skip ids already in it (you may be a restarted
run). Use an inline one-liner, e.g.
`backend/venv_old_office_pc/Scripts/python.exe -c "import json,sys; open(r'PATH','a',encoding='utf-8').write(json.dumps(json.load(sys.stdin),ensure_ascii=False)+'\n')" <<'EOF' ... EOF`
Do not create helper scripts in shared folders (use `audit/round11/tmp_Vn/` if you need one). Only append.
```json
{"id": "BUG-R11-B1-02", "verdict": "confirmed|downgraded|upgraded|dismissed|duplicate",
 "severity": "final severity", "confidence": "confirmed|likely|possible", "crash_risk": true,
 "duplicate_of": "other id if verdict=duplicate", "prior_id": "corrected earlier id or null",
 "reason": "one or two sentences with the file:line you checked", "fix_correction": "optional"}
```
If you find a NEW serious issue while checking (critical / high / medium), append it in the normal finding shape
(see `audit/round11/AGENT_BRIEF.md`) to `audit/round11/verify/Vn_new.jsonl` with id `<PREFIX>-R11-Vn-NN`.

Work in short steps (one grep or <=150-line slice per tool call). Do the high and medium findings first, then
the lows. Final message: SHORT - counts per verdict, and the most important corrections.
