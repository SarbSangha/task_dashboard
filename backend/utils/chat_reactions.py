"""Round 9 (BUG-B2-02): reaction upsert that survives two quick taps.

Check-then-insert raced on ux_chat_message_reactions_scope_message_user: both
requests saw no row, both inserted, the loser returned a 500. The insert now runs
in a savepoint; on the unique conflict the other request's row is updated."""
from sqlalchemy.exc import IntegrityError

from models_new import ChatMessageReaction


def upsert_reaction(db, *, scope: str, message_id: int, user_id: int, emoji: str, now) -> None:
    def _existing():
        return (
            db.query(ChatMessageReaction)
            .filter(
                ChatMessageReaction.message_scope == scope,
                ChatMessageReaction.message_id == message_id,
                ChatMessageReaction.user_id == user_id,
            )
            .first()
        )

    reaction = _existing()
    if reaction is None:
        try:
            with db.begin_nested():
                db.add(ChatMessageReaction(message_scope=scope, message_id=message_id, user_id=user_id,
                                           emoji=emoji, created_at=now, updated_at=now))
                db.flush()
            return
        except IntegrityError:
            reaction = _existing()
            if reaction is None:
                raise
    reaction.emoji = emoji
    reaction.updated_at = now
