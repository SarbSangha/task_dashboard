"""Print the Sheet Activity key for one spreadsheet (SEC-059, round 10).

Each spreadsheet's Apps Script keeps its OWN key in the WEBHOOK_SECRET script property
(Extensions -> Apps Script -> Project Settings -> Script properties), not the shared
SHEET_ACTIVITY_WEBHOOK_SECRET. The key only works for that spreadsheet.

Run from backend/, with SHEET_ACTIVITY_WEBHOOK_SECRET set exactly as on the server:
    python scripts/sheet_activity_key.py <spreadsheet id> [<spreadsheet id> ...]

The spreadsheet id is the long part of the sheet's URL: /spreadsheets/d/<id>/edit
Once every sheet has its own key, set SHEET_ACTIVITY_ACCEPT_SHARED_SECRET=0 on the server.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import database_config  # noqa: E402,F401  (importing it reads backend/.env, like the app)


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    from fastapi import HTTPException

    from routers.sheet_activity_router import spreadsheet_key

    for spreadsheet_id in sys.argv[1:]:
        try:
            print(f"{spreadsheet_id}  ->  WEBHOOK_SECRET = {spreadsheet_key(spreadsheet_id.strip())}")
        except HTTPException as exc:
            sys.exit(f"SHEET_ACTIVITY_WEBHOOK_SECRET is not set (or shorter than 24 characters): {exc.detail}")


if __name__ == "__main__":
    main()
