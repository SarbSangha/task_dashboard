# Fix re-verification - status

_Updated 2026-11-27 17:32. Rebuild: `python audit/_fix_verify.py report`._

**81 of 81 fixed findings re-checked.** New issues found so far: 1.

| Batch | Findings | Checked | Finished | Still to check |
|---|---|---|---|---|
| 01-tasks-a | 9 | 9 | yes | - |
| 02-tasks-b | 8 | 8 | yes | - |
| 03-auth | 11 | 11 | yes | - |
| 04-core-infra | 11 | 11 | yes | - |
| 05-files-reports | 11 | 11 | yes | - |
| 06-tools-capture-ext | 12 | 12 | yes | - |
| 07-messaging-frontend | 12 | 12 | yes | - |
| 08-ui-misc | 7 | 7 | yes | - |

## How to resume after a stop

1. Run `python audit/_fix_verify.py report` (updates this file from whatever was saved).
2. For each batch with IDs under "Still to check", start an **adversarial-verifier** agent with the prompt in
   `audit/fix-verify/AGENT_PROMPT.md`, filling in the batch name, and tell it to check ONLY those IDs
   (it appends to the same results file; already-saved lines are kept).
3. When every batch is finished, run `report` again and read `REPORT.md`.
