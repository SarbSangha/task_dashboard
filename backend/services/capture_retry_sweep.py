"""Re-run capture events whose normalization failed (round 11, REL-R11-B4-05).

providers/normalize_retry.py records every capture event whose normalization still failed
after its one retry (a deadlock, a timeout, a pooler drop at the commit, a bug) in
capture_normalize_retries. This sweep (main.py, every CAPTURE_RETRY_SWEEP_INTERVAL_SECONDS,
one worker) re-runs each due event through the same normalizer - the normalizers are
idempotent - and removes the record once it succeeds. A failure waits 5 min, 10, 20, 40,
80 then gives up after MAX_ATTEMPTS, keeping the record (with its last error) for a look.
"""
from __future__ import annotations

import importlib
import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
BATCH = 100
_ALLOWED_PREFIX = "providers."   # only the app's own normalizers / capture models are ever imported


def _resolve(path: str):
    module_name, _, qualname = (path or "").partition(":")
    if not module_name.startswith(_ALLOWED_PREFIX) or not qualname:
        raise ValueError(f"refusing to load {path!r}")
    obj = importlib.import_module(module_name)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    return obj


def run_sweep(limit: int = BATCH) -> dict:
    import database_config
    from models_new import CaptureNormalizeRetry
    from providers.normalize_retry import normalize_with_race_retry

    stats = {"due": 0, "projected": 0, "failed": 0, "gone": 0}
    db = database_config.OperationalSessionLocal()
    try:
        now = datetime.utcnow()
        due = [(r.id, r.normalizer, r.event_model, r.event_id) for r in (
            db.query(CaptureNormalizeRetry)
            .filter(CaptureNormalizeRetry.attempts < MAX_ATTEMPTS, CaptureNormalizeRetry.next_attempt_at <= now)
            .order_by(CaptureNormalizeRetry.next_attempt_at.asc())
            .limit(limit)
            .all()
        )]
        db.rollback()
        stats["due"] = len(due)
        for row_id, normalizer, event_model, event_id in due:
            try:
                normalize = _resolve(normalizer)
                model = _resolve(event_model)
                event = db.get(model, event_id)
                if event is None:            # the raw event is gone - nothing to project
                    db.query(CaptureNormalizeRetry).filter(CaptureNormalizeRetry.id == row_id).delete()
                    db.commit()
                    stats["gone"] += 1
                    continue
                normalize_with_race_retry(db, normalize, event, record_failure=False)
                db.query(CaptureNormalizeRetry).filter(CaptureNormalizeRetry.id == row_id).delete()
                db.commit()
                stats["projected"] += 1
            except Exception as exc:  # noqa: BLE001 - recorded on the row, tried again later
                db.rollback()
                stats["failed"] += 1
                row = db.get(CaptureNormalizeRetry, row_id)
                if row is not None:
                    row.attempts = int(row.attempts or 0) + 1
                    row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                    row.updated_at = datetime.utcnow()
                    row.next_attempt_at = row.updated_at + timedelta(minutes=5 * (2 ** row.attempts))
                    db.commit()
                if row is not None and row.attempts >= MAX_ATTEMPTS:
                    logger.warning("capture event %s (%s) still fails after %s attempts: %s",
                                   event_id, normalizer, row.attempts, row.last_error)
    finally:
        db.close()
    return stats
