"""/api/admin/server-errors: crashes, other 5xx answers and slow requests the
server saw (Admin Queue -> Server Errors). Admin only. See utils/server_errors.py."""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, or_, text
from sqlalchemy.orm import Session

from database_config import get_operational_db
from models_new import User
from utils import server_errors
from utils.permissions import require_admin

router = APIRouter(prefix="/api/admin/server-errors", tags=["Server errors"])

KIND_LABELS = {"error": "Crash", "status": "Error response", "slow": "Slow request"}


class ResolvePayload(BaseModel):
    note: Optional[str] = Field(None, max_length=2000)


def _database_status(db: Session) -> dict:
    """How the database connections look right now - the early warning for
    connections that are not given back. `pool` is this server process only
    (production runs two); `server` is Postgres's view of everyone."""
    out: dict = {"pool": None, "server": None}
    try:
        from database_config import operational_engine
        pool = operational_engine.pool
        if hasattr(pool, "checkedout"):
            out["pool"] = {"size": pool.size(), "inUse": pool.checkedout(), "idle": pool.checkedin(),
                           "overflow": max(0, pool.overflow()), "status": pool.status()}
        else:
            out["pool"] = {"status": pool.status()}
    except Exception:  # noqa: BLE001 - a nicety; never break the page
        pass
    if db.get_bind().dialect.name != "postgresql":
        return out
    try:
        with db.begin_nested():
            rows = db.execute(text(
                "SELECT coalesce(state, 'unknown') AS state, count(*) AS n, "
                "max(extract(epoch FROM (now() - state_change)))::int AS oldest_s "
                "FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "GROUP BY 1")).all()
            limit = db.execute(text("SHOW max_connections")).scalar()
        states = {row.state: {"count": int(row.n), "oldestSeconds": row.oldest_s} for row in rows}
        out["server"] = {
            "maxConnections": int(limit) if limit else None,
            "total": sum(v["count"] for v in states.values()),
            "active": states.get("active", {}).get("count", 0),
            "idle": states.get("idle", {}).get("count", 0),
            "idleInTransaction": states.get("idle in transaction", {}).get("count", 0)
            + states.get("idle in transaction (aborted)", {}).get("count", 0),
            "oldestIdleInTransactionSeconds": max(
                (states.get(k, {}).get("oldestSeconds") or 0) for k in ("idle in transaction", "idle in transaction (aborted)")
            ) or None,
        }
    except Exception:  # noqa: BLE001 - not allowed to read pg_stat_activity, or a pooler that hides it
        pass
    return out


@router.get("")
def list_server_errors(
    state: str = Query("open", pattern="^(open|resolved|all)$"),
    kind: str = Query("all", pattern="^(all|error|status|slow)$"),
    q: Optional[str] = Query(None, max_length=120),
    _: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    server_errors.flush_now()                     # include what this worker saw in the last seconds
    server_errors.ensure_table(db.get_bind())
    Log = server_errors.ServerErrorLog
    query = db.query(Log)
    if state != "all":
        query = query.filter(Log.status == state)
    if kind != "all":
        query = query.filter(Log.kind == kind)
    search = (q or "").strip()
    if search:
        like = f"%{search.lower()}%"
        # A reference code (ERR-XXXXXX) is matched inside the JSON list as text.
        query = query.filter(or_(
            func.lower(Log.route).like(like), func.lower(Log.error_type).like(like),
            func.lower(Log.message).like(like), func.lower(Log.code_location).like(like),
            func.lower(cast(Log.sample_refs, String)).like(like),
        ))
    rows = query.order_by(Log.last_seen_at.desc()).limit(500).all()

    counts = {"open": 0, "resolved": 0, "all": 0, "error": 0, "status": 0, "slow": 0}
    for status, kind_value, n in db.query(Log.status, Log.kind, func.count(Log.id)).group_by(Log.status, Log.kind):
        counts["all"] += n
        counts[status] = counts.get(status, 0) + n
        if status == "open":
            counts[kind_value] = counts.get(kind_value, 0) + n

    user_ids = {uid for row in rows for uid in (row.sample_user_ids or [])}
    names = dict(db.query(User.id, User.name).filter(User.id.in_(user_ids)).all()) if user_ids else {}
    resolver_ids = {row.resolved_by for row in rows if row.resolved_by}
    resolvers = dict(db.query(User.id, User.name).filter(User.id.in_(resolver_ids)).all()) if resolver_ids else {}
    items = []
    for row in rows:
        item = row.to_dict()
        item["kindLabel"] = KIND_LABELS.get(row.kind, row.kind)
        item["users"] = [{"id": uid, "name": names.get(uid) or f"User #{uid}"} for uid in item["sampleUserIds"]]
        item["resolvedByName"] = resolvers.get(row.resolved_by)
        items.append(item)
    return {"success": True, "errors": items, "counts": counts, "logger": server_errors.stats(),
            "database": _database_status(db)}


def _row_or_404(db: Session, error_id: int):
    server_errors.ensure_table(db.get_bind())
    row = db.query(server_errors.ServerErrorLog).filter(server_errors.ServerErrorLog.id == error_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    return row


@router.post("/{error_id}/resolve")
def resolve_server_error(error_id: int, payload: ResolvePayload, current_user: User = Depends(require_admin),
                         db: Session = Depends(get_operational_db)):
    row = _row_or_404(db, error_id)
    row.status, row.resolved_at, row.resolved_by = "resolved", datetime.utcnow(), current_user.id
    row.resolution_note = (payload.note or "").strip() or None
    db.commit()
    return {"success": True, "error": row.to_dict()}


@router.post("/{error_id}/reopen")
def reopen_server_error(error_id: int, _: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    row = _row_or_404(db, error_id)
    row.status, row.resolved_at, row.resolved_by, row.resolution_note = "open", None, None, None
    db.commit()
    return {"success": True, "error": row.to_dict()}
