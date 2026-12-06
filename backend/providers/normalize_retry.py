"""One normalization step with a retry for a lost insert race (BUG-014, round 10).

Every provider's normalize_capture_events runs each capture event in its own SAVEPOINT.
When two requests normalize the same never-seen generation at once, the loser's INSERT
hits the generation table's unique index (IntegrityError) and its event used to be
dropped "for this cycle" - but nothing re-ran it, so a newer snapshot it carried (status
completed, credits) was lost for good. Postgres raises that error only after the winner
committed, so the row is visible now: one retry takes the normalizer's ordinary update
path (its staleness guard keeps whichever snapshot is newer).

Round 11 (REL-R11-B4-05): the same one retry now also covers transient database errors
(a deadlock between two batches, a lock / statement timeout, a serialization failure),
and an event that still fails - for any reason - is recorded in capture_normalize_retries
(on its own short session, so the record survives even when the batch's transaction is
lost). services/capture_retry_sweep.py re-runs recorded events with back-off until they
are projected, instead of the event being lost for good.
"""
import logging
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from utils.db_errors import is_transient_db_error

logger = logging.getLogger(__name__)
FIRST_RETRY_AFTER = timedelta(minutes=5)


def _rollback_quietly(savepoint) -> bool:
    try:
        savepoint.rollback()
        return True
    except Exception:  # noqa: BLE001 - the connection itself is gone; the caller's rollback handles it
        return False


def dotted(obj) -> str:
    """'module:qualname' for a function or a class."""
    return f"{obj.__module__}:{obj.__qualname__}"


def record_normalize_failure(normalize, event, exc: BaseException) -> None:
    """Remember a capture event whose normalization failed, for the retry sweep. Best effort:
    a failure here is logged, never raised (the event itself is stored losslessly anyway)."""
    event_id = getattr(event, "id", None)
    if event_id is None:
        return
    try:
        import database_config
        from models_new import CaptureNormalizeRetry

        normalizer, event_model = dotted(normalize), dotted(type(event))
        with database_config.OperationalSessionLocal() as db:
            row = (db.query(CaptureNormalizeRetry)
                   .filter(CaptureNormalizeRetry.normalizer == normalizer, CaptureNormalizeRetry.event_id == int(event_id))
                   .first())
            now = datetime.utcnow()
            if row is None:
                db.add(CaptureNormalizeRetry(normalizer=normalizer, event_model=event_model, event_id=int(event_id),
                                             attempts=0, last_error=f"{type(exc).__name__}: {exc}"[:1000],
                                             next_attempt_at=now + FIRST_RETRY_AFTER, created_at=now, updated_at=now))
            else:
                row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                row.updated_at = now
            db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("could not record the failed normalization of %s event %s", type(event).__name__, event_id)


def normalize_with_race_retry(db: Session, normalize, event, *, record_failure: bool = True):
    """normalize(db, event) in a savepoint; one retry after a unique-key race or a transient
    database error. A failure that remains is recorded for the retry sweep (unless
    record_failure=False - the sweep itself) and raised with the savepoint rolled back."""
    savepoint = db.begin_nested()
    try:
        result = normalize(db, event)
        savepoint.commit()
        return result
    except IntegrityError:
        _rollback_quietly(savepoint)
    except BaseException as exc:
        rolled_back = _rollback_quietly(savepoint)
        if not (rolled_back and isinstance(exc, Exception) and is_transient_db_error(exc)):
            if record_failure and isinstance(exc, Exception):
                record_normalize_failure(normalize, event, exc)
            raise
    savepoint = db.begin_nested()
    try:
        result = normalize(db, event)
        savepoint.commit()
        return result
    except BaseException as exc:
        _rollback_quietly(savepoint)
        if record_failure and isinstance(exc, Exception):
            record_normalize_failure(normalize, event, exc)
        raise
