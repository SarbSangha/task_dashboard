"""Flow prompts: Flow titles a generation with the prompt's first ~32
characters + "..." (metadata.displayName). The extension now sends the full
prompt typed in the composer (content-flow.js withFullFlowPrompt); here: the
backend keeps that full prompt when a later snapshot carries the short title
again (providers/flow/normalization.py is_cut_title_of).

Run from backend/:  python tests/flow_prompt_title_smoke.py
"""

import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
sys.stdout.reconfigure(encoding="utf-8")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from models_new import Base, GenerationRecord  # noqa: E402
from providers.flow.models import FlowGeneration  # noqa: E402
from providers.flow.normalization import is_cut_title_of, normalize_capture_event  # noqa: E402

failures = 0


def check(condition, message):
    global failures
    print(("ok   - " if condition else "FAIL - ") + message)
    if not condition:
        failures += 1


FULL = "Regenerate frame without stamp in the corner, keep the paper texture and warm light"
TITLE = "Regenerate frame without stamp i..."

check(is_cut_title_of(TITLE, FULL), "Flow's title is recognised as the cut-off start of the prompt")
check(is_cut_title_of("Regenerate  frame without STAMP i…", FULL), "…also with a single-character ellipsis, case and spacing")
check(not is_cut_title_of("Something else entirely i...", FULL), "a different prompt is not")
check(not is_cut_title_of("Regenerate", FULL), "a one-word title without an ellipsis is a real prompt, not a cut")
check(not is_cut_title_of(TITLE, None) and not is_cut_title_of(None, FULL), "missing values -> no")
LONG = ("A photorealistic image of a luxury high-rise residential tower in Delhi NCR, captured at golden hour with warm sunlight "
        "reflecting off its glass facade. A few residents stroll along stone pathways while soft clouds drift across a pastel sky.")
check(is_cut_title_of("Residential tower and residents ...", LONG),
      "user report 2026-12-01: Flow's SUMMARY title (every word in the prompt) is recognised as the cut title")
check(not is_cut_title_of("Boy paragliding over hills ...", LONG) and not is_cut_title_of("Tower ...", LONG),
      "... a summary about something else, or a single word, is not")
check(is_cut_title_of("Residential tower in Delhi NCR", LONG),
      "third report 2026-12-01: a summary title with NO ellipsis is recognised too")
check(not is_cut_title_of("Create an excel page", LONG), "... but not an unrelated one")
RACE = ("Cinematic shot of a sleek red Formula race car that speeds along a coastal mountain road at sunset, dust and gravel "
        "flying from the rear tyres, low tracking camera, motion blur, golden light, 9:16 vertical, photorealistic.")
check(is_cut_title_of("Red racing car speeding", RACE),
      "fourth report 2026-12-01: a paraphrased summary ('speeding' for 'speeds', 'racing' for 'race') is recognised")

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
import providers.flow.models  # noqa: E402,F401  (every Flow table: rates, captures)
Base.metadata.create_all(bind=engine)


def event(event_id, display_name, update_time):
    return SimpleNamespace(
        id=event_id, event_type="workflow", ownership_confidence="session", tool_id=None, user_id=None,
        credential_id=None, captured_at=datetime(2026, 11, 25, 12, 24), attribution_source="session",
        provider="flow", client_event_id=f"evt-{event_id}", provider_creation_id=None, provider_family_id=None,
        linked_task_id=None, linked_task_name=None, linked_client_id=None, linked_client_name=None,
        capture_version=None, extension_version=None, created_at=datetime(2026, 11, 25, 12, 24),
        payload_json={"name": "f5e03a27-5593-435c-aa02-1a959f9b86f4", "projectId": "ab147247",
                      "metadata": {"displayName": display_name, "createTime": "2026-11-25T12:23:00Z",
                                   "updateTime": update_time, "primaryMediaId": "f5e03a27-5593-435c-aa02-1a959f9b86f4",
                                   "batchId": "flowgen_1"}},
    )


with SessionLocal() as db:
    try:
        first = normalize_capture_event(db, event(1, FULL, "2026-11-25T12:23:10Z"))
        db.commit()
        check(first is not None and first.prompt == FULL and first.prompt_length == len(FULL),
              "the full prompt (sent by the extension) is stored")
        later = normalize_capture_event(db, event(2, TITLE, "2026-11-25T12:23:40Z"))
        db.commit()
        check(later.prompt == FULL and later.prompt_length == len(FULL),
              "a later snapshot with Flow's short title does not shorten it")
        other = normalize_capture_event(db, event(3, "A completely new prompt", "2026-11-25T12:24:10Z"))
        db.commit()
        check(other.prompt == "A completely new prompt", "a genuinely changed prompt still replaces it")
    except Exception as exc:  # noqa: BLE001
        check(False, f"normalization ran ({type(exc).__name__}: {exc})")

print("\nall flow prompt title checks passed" if not failures else f"\n{failures} check(s) failed")
sys.exit(1 if failures else 0)
