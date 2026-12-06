"""Round 11 (SEC-R11-B4-04): what a capture event from someone OTHER than a captured
conversation's owner may change in it (ChatGPT and Claude share these tables).

On a shared ChatGPT / Claude account every teammate sees the same threads, and
provider_conversation_id alone found the record - so another user's event could rewrite
the owner's prompts (message_edited) and replace stored turns. The rule now, the same one
providers/owner_guard.py applies to generations:

* an edit of an existing prompt is only accepted from the conversation's owner;
* a turn that is already stored (same provider message id) is never replaced by another
  user's event;
* a NEW turn another user adds (a teammate continuing the thread) is still recorded - it
  happened - but tagged with who captured it (prompt_metadata_json.capturedByUserId), so it
  is not silently credited to the owner.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

OWNERSHIP_STATUS_RESOLVED = "resolved"


def is_foreign_event(record: Any, event: Any) -> bool:
    """True when the record has a resolved owner and this event comes from someone else."""
    return (
        getattr(record, "ownership_status", None) == OWNERSHIP_STATUS_RESOLVED
        and getattr(record, "owner_user_id", None) is not None
        and getattr(event, "user_id", None) is not None
        and int(event.user_id) != int(record.owner_user_id)
    )


def foreign_event_allowed(db, record: Any, event: Any, *, prompt_model, response_model,
                          edit_types: tuple, prompt_types: tuple, response_types: tuple) -> bool:
    """Whether another user's event may be applied to the owner's conversation."""
    event_type = getattr(event, "event_type", None)
    if event_type in edit_types:
        logger.info("conversation guard: ignoring %s from user %s on conversation %s owned by user %s",
                    event_type, event.user_id, record.id, record.owner_user_id)
        return False
    message_id = getattr(event, "provider_message_id", None)
    if message_id and event_type in prompt_types:
        model = prompt_model
    elif message_id and event_type in response_types:
        model = response_model
    else:
        return True
    exists = (db.query(model.id)
              .filter(model.conversation_id == record.id, model.provider_message_id == message_id)
              .first())
    return exists is None


def tag_foreign_prompt(result: Any, event: Any, prompt_model) -> None:
    """Mark a turn another user added to the owner's conversation with its real author."""
    if isinstance(result, prompt_model):
        result.prompt_metadata_json = {**(result.prompt_metadata_json or {}), "capturedByUserId": int(event.user_id)}
