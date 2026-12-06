"""Round 9 (SEC-B2-07): forwarded-message metadata built on the server.

The client used to send the whole forward_metadata dict ("Forwarded from
#management", sender names, ids) and it was stored and re-broadcast verbatim, so
anyone could fake a forward from a chat or person they never saw. Now only the
source type and message ids are taken from the client; every id must be a message
the sender can read, and the label / senders / times come from the database."""
from datetime import datetime
from typing import Optional

MAX_FORWARDED_IDS = 50


def build_forward_metadata(db, user, raw) -> Optional[dict]:
    from models_new import DirectMessage, GroupChat, GroupChatMember, GroupChatMessage, User

    if not isinstance(raw, dict):
        return None
    mode = raw.get("sourceMode")
    ids = []
    for value in raw.get("messageIds") or []:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    ids = list(dict.fromkeys(ids))[:MAX_FORWARDED_IDS]
    if mode not in ("group", "direct") or not ids:
        return None

    if mode == "group":
        member_groups = db.query(GroupChatMember.group_id).filter(
            GroupChatMember.user_id == user.id, GroupChatMember.is_active == True  # noqa: E712
        )
        rows = (
            db.query(GroupChatMessage, User)
            .join(User, User.id == GroupChatMessage.sender_id)
            .filter(GroupChatMessage.id.in_(ids), GroupChatMessage.group_id.in_(member_groups),
                    GroupChatMessage.deleted_at.is_(None))
            .order_by(GroupChatMessage.id.asc())
            .all()
        )
        if not rows:
            return None
        group_ids = {message.group_id for message, _sender in rows}
        if len(group_ids) == 1:
            group = db.get(GroupChat, next(iter(group_ids)))
            label = group.name if group else "a group"
        else:
            label = "several groups"
    else:
        rows = (
            db.query(DirectMessage, User)
            .join(User, User.id == DirectMessage.sender_id)
            .filter(DirectMessage.id.in_(ids), DirectMessage.deleted_at.is_(None),
                    (DirectMessage.sender_id == user.id) | (DirectMessage.recipient_id == user.id))
            .order_by(DirectMessage.id.asc())
            .all()
        )
        if not rows:
            return None
        others = {message.recipient_id if message.sender_id == user.id else message.sender_id for message, _ in rows}
        if len(others) == 1:
            other = db.get(User, next(iter(others)))
            label = other.name if other else "a chat"
        else:
            label = "several chats"

    return {
        "sourceMode": mode,
        "sourceLabel": label,
        "forwardedAt": datetime.utcnow().isoformat() + "Z",
        "messageIds": [message.id for message, _sender in rows],
        "messages": [
            {
                "id": message.id,
                "senderId": message.sender_id,
                "senderName": sender.name or "Unknown",
                "createdAt": message.created_at.isoformat() if message.created_at else None,
                "attachmentCount": len(message.attachments_json or []),
            }
            for message, sender in rows
        ],
    }
