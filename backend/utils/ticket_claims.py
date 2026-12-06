"""One-time use of extension launch tickets (BUG-010, round 10).

claim_ticket() inserts a row keyed by (kind, sha256(ticket)); the primary key makes it
atomic across workers and hosts, so two simultaneous OTP / auth-link fetches with the
same ticket can't both hand out a code. The router claims only after a successful
fetch, so a failed fetch can still be retried with the same launch (as before);
ticket_used() is the fast pre-check before the mailbox poll. Only digests are stored.
"""

import hashlib
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models_new import ConsumedExtensionTicket

DEFAULT_TTL = timedelta(hours=1)


def _digest(ticket: str) -> str:
    return hashlib.sha256((ticket or "").encode("utf-8")).hexdigest()


def claim_ticket(db: Session, kind: str, ticket: str, *, user_id: Optional[int] = None,
                 exp_epoch: Optional[int] = None) -> bool:
    """True if this call claimed the ticket; False if it was already used."""
    now = datetime.utcnow()
    expires_at = datetime.utcfromtimestamp(int(exp_epoch)) if exp_epoch else now + DEFAULT_TTL
    # Keep the table small: expired claims can never matter again (their tickets fail
    # the signature-expiry check first).
    db.query(ConsumedExtensionTicket).filter(ConsumedExtensionTicket.expires_at < now).delete(synchronize_session=False)
    db.add(ConsumedExtensionTicket(kind=kind, ticket_digest=_digest(ticket), user_id=user_id,
                                   claimed_at=now, expires_at=max(expires_at, now + timedelta(minutes=1))))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def ticket_used(db: Session, kind: str, ticket: str) -> bool:
    """Fast pre-check (not atomic - claim_ticket is the real guard)."""
    now = datetime.utcnow()
    return db.query(ConsumedExtensionTicket.ticket_digest).filter(
        ConsumedExtensionTicket.kind == kind, ConsumedExtensionTicket.ticket_digest == _digest(ticket),
        ConsumedExtensionTicket.expires_at >= now,
    ).first() is not None

