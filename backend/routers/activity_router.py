import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Cookie, Header, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import defer, Session
from sqlalchemy.orm.attributes import flag_modified

from auth import get_request_session_token, resolve_session_user
from database_config import get_operational_db
from models_new import ActivityStatus, Task, User, UserActivity
from utils.datetime_utils import normalize_to_utc_naive, serialize_utc_datetime, utcnow_naive
from utils.permissions import require_faculty, resolve_roles
from utils.session_user import get_optional_session_user


router = APIRouter(prefix="/api/activity", tags=["Activity"])


class HeartbeatPayload(BaseModel):
    status: ActivityStatus
    active_seconds: int = Field(ge=0, default=0)
    idle_seconds: int = Field(ge=0, default=0)
    away_seconds: int = Field(ge=0, default=0)
    # Ignored: the server's own clock decides the day and last_seen (a PC with
    # a wrong clock used to file activity under the wrong day). Still accepted
    # so older dashboards keep validating.
    timestamp: Optional[datetime] = None
    # Sent by dashboards from 2026-11-13: the counters are this browser's
    # running totals for counter_day (UTC), kept across page reloads.
    device_id: Optional[str] = Field(default=None, max_length=100)
    counter_day: Optional[date] = None


class StatusPayload(BaseModel):
    status: ActivityStatus
    timestamp: Optional[datetime] = None  # ignored, see HeartbeatPayload


class EndSessionPayload(StatusPayload):
    # The last counters of the closing browser, so time since the previous
    # heartbeat is not lost. Optional: older dashboards send none.
    active_seconds: Optional[int] = Field(default=None, ge=0)
    idle_seconds: Optional[int] = Field(default=None, ge=0)
    away_seconds: Optional[int] = Field(default=None, ge=0)
    device_id: Optional[str] = Field(default=None, max_length=100)
    counter_day: Optional[date] = None


# ---------------------------------------------------------------------------
# Activity counters
#
# Each browser keeps running totals for the day (active/idle/away seconds) and
# sends them with every heartbeat. They used to be stored as max(old, new),
# so a page reload (which restarted the counters at 0) or a second device lost
# time: 2 h, reload, 1 h more was recorded as 2 h. Now each browser's totals
# are kept separately in device_counters_json and the columns hold their sum.
# ---------------------------------------------------------------------------
DAY_SECONDS = 24 * 60 * 60
HEARTBEAT_MIN_GAP_SECONDS = 20
MAX_DEVICES_PER_DAY = 20
# Old dashboards (no device_id) and whatever the row already held before the
# first new-style heartbeat share this key, with the old max() behaviour, so
# a dashboard still open across the deploy is never counted twice.
LEGACY_DEVICE_KEY = "_legacy"
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _clamp_seconds(value) -> int:
    try:
        return max(0, min(DAY_SECONDS, int(value or 0)))
    except (TypeError, ValueError):
        return 0


def _read_device_counters(row) -> dict:
    """The row's per-browser counters as {key: [active, idle, away, ts]},
    dropping anything malformed. Seeds the legacy key from the columns the
    first time, so totals recorded before this change are kept."""
    devices = {}
    raw = row.device_counters_json if isinstance(row.device_counters_json, dict) else {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, list) and len(value) == 4:
            devices[key] = [_clamp_seconds(value[0]), _clamp_seconds(value[1]), _clamp_seconds(value[2]),
                            int(value[3]) if isinstance(value[3], (int, float)) else 0]
    if not devices and ((row.active_time or 0) or (row.idle_time or 0) or (row.away_time or 0)):
        devices[LEGACY_DEVICE_KEY] = [_clamp_seconds(row.active_time), _clamp_seconds(row.idle_time),
                                      _clamp_seconds(row.away_time), 0]
    return devices


ELAPSED_SLACK_SECONDS = 120


def _within_elapsed_budget(previous, incoming, *, today: date, now_ts: int) -> list:
    """SEC-033 (round 10): the counters are the browser's own claims. One browser can't
    add more active + idle + away time than really passed on the SERVER clock since
    its last report (plus slack for timer jitter), and its first report of the day
    can't exceed the time since the day began - a single request could post a full
    day of active time before. Growth over the budget is scaled down proportionally."""
    base = list(previous[:3]) if previous is not None else [0, 0, 0]
    if previous is not None and previous[3]:
        budget = max(0, now_ts - int(previous[3])) + ELAPSED_SLACK_SECONDS
    else:  # first report today, or a legacy entry seeded from the columns (no timestamp)
        day_start = int(datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc).timestamp())
        budget = max(0, now_ts - day_start) + ELAPSED_SLACK_SECONDS
    growth = [max(0, incoming[i] - base[i]) for i in range(3)]
    total = sum(growth)
    if total <= budget:
        return incoming
    factor = budget / total
    return [base[i] + int(growth[i] * factor) for i in range(3)]


def _within_day_budget(devices: dict, key: str, previous, incoming: list, *, today: date, now_ts: int) -> list:
    """Round 11 (SEC-R11-B2-02): the per-browser budget alone was per client-chosen device id -
    first reports under 20 made-up ids each claimed "the time since the day began" (3 ids at
    08:00 UTC = 24 h). The user's day as a whole now can't hold more active + idle + away time
    than has passed since it began (plus slack); this report's growth is cut to fit."""
    day_start = int(datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    budget = max(0, now_ts - day_start) + ELAPSED_SLACK_SECONDS
    others = sum(sum(value[:3]) for k, value in devices.items() if k != key)
    base = list(previous[:3]) if previous is not None else [0, 0, 0]
    growth = [max(0, incoming[i] - base[i]) for i in range(3)]
    room = budget - others - sum(base)
    if sum(growth) <= max(0, room):
        return incoming
    if room <= 0:
        return base
    factor = room / sum(growth)
    return [base[i] + int(growth[i] * factor) for i in range(3)]


def apply_activity_counters(row, *, active, idle, away, device_id, counter_day, today: date, now_ts: int,
                            throttle: bool) -> str:
    """Record one browser's running totals on today's row.

    Returns "applied", "throttled" (same browser reported < 20 s ago; nothing
    changed) or "ignored" (the counters are for another day; nothing changed).
    """
    valid_device = isinstance(device_id, str) and bool(_DEVICE_ID_RE.match(device_id))
    if valid_device and counter_day is not None and counter_day != today:
        # The browser's day (UTC, server-corrected) disagrees with ours, e.g.
        # right around midnight: those totals belong to another day's row.
        return "ignored"

    devices = _read_device_counters(row)
    key = device_id if valid_device else LEGACY_DEVICE_KEY
    if key not in devices and len(devices) >= MAX_DEVICES_PER_DAY:
        # Bound the JSON. An extra browser falls back to the old max() rule.
        key = LEGACY_DEVICE_KEY

    previous = devices.get(key)
    if throttle and previous is not None:
        if key == LEGACY_DEVICE_KEY:
            last_seen = normalize_to_utc_naive(row.last_seen)
            recent = bool(last_seen) and 0 <= now_ts - int(last_seen.replace(tzinfo=timezone.utc).timestamp()) < HEARTBEAT_MIN_GAP_SECONDS
        else:
            # Per browser: two devices whose heartbeats happen to land a few
            # seconds apart must not keep throttling each other forever.
            recent = 0 <= now_ts - previous[3] < HEARTBEAT_MIN_GAP_SECONDS
        if recent:
            return "throttled"

    incoming = [_clamp_seconds(active), _clamp_seconds(idle), _clamp_seconds(away)]
    if previous is not None:
        # Totals only grow; a late or repeated request must not lower them.
        incoming = [max(previous[i], incoming[i]) for i in range(3)]
    # Every key, the legacy one too - leaving device_id off must not skip the budget.
    incoming = _within_elapsed_budget(previous, incoming, today=today, now_ts=now_ts)
    incoming = _within_day_budget(devices, key, previous, incoming, today=today, now_ts=now_ts)
    devices[key] = incoming + [now_ts]

    row.device_counters_json = devices
    flag_modified(row, "device_counters_json")
    row.active_time = min(DAY_SECONDS, sum(value[0] for value in devices.values()))
    row.idle_time = min(DAY_SECONDS, sum(value[1] for value in devices.values()))
    row.away_time = min(DAY_SECONDS, sum(value[2] for value in devices.values()))
    return "applied"


# Shared dependency (utils/session_user.py): only a real auth failure means
# "no user"; pool/Redis errors now reach the 503 handlers instead of
# turning into 401s that log everyone out (CHK-001).
get_current_user_from_session = get_optional_session_user

def role_set(user: User) -> set[str]:
    return resolve_roles(user)


def ensure_authenticated(user: Optional[User]) -> User:
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def resolve_activity_date(activity_date: Optional[date] = None) -> date:
    return activity_date or utcnow_naive().date()


def get_activity_by_date(db: Session, user_id: int, activity_date: date) -> Optional[UserActivity]:
    return (
        db.query(UserActivity)
        .filter(UserActivity.user_id == user_id, UserActivity.date == activity_date)
        .first()
    )


def get_or_create_today_activity(
    db: Session,
    user: User,
    now: datetime,
    *,
    status: ActivityStatus,
    logout_time: Optional[datetime] = None,
    total_session_duration: Optional[int] = None,
    lock: bool = False,
) -> tuple[UserActivity, bool]:
    """`lock` takes a row lock for a read-modify-write of the counters, so two
    browsers of the same user reporting at once cannot overwrite each other's
    entry in device_counters_json. Held only until the handler commits."""
    today = now.date()

    def _find():
        query = db.query(UserActivity).filter(UserActivity.user_id == user.id, UserActivity.date == today)
        return (query.with_for_update() if lock else query).first()

    row = _find()
    if row:
        return row, False

    row = UserActivity(
        user_id=user.id,
        date=today,
        login_time=now,
        logout_time=logout_time,
        status=status,
        last_seen=now,
        heartbeat_count=0,
        total_session_duration=total_session_duration or 0,
    )
    db.add(row)
    try:
        db.flush()
        return row, True
    except (IntegrityError, OperationalError):
        # Another concurrent request may have created today's row first.
        db.rollback()
        existing = _find()
        if existing:
            return existing, False
        raise


def serialize_activity(row: UserActivity, user: Optional[User] = None) -> dict:
    return {
        "id": row.id,
        "userId": row.user_id,
        "name": user.name if user else None,
        "email": user.email if user else None,
        "department": user.department if user else None,
        "position": user.position if user else None,
        "date": row.date.isoformat() if row.date else None,
        "loginTime": serialize_utc_datetime(row.login_time),
        "logoutTime": serialize_utc_datetime(row.logout_time),
        "totalSessionDuration": row.total_session_duration or 0,
        "activeTime": row.active_time or 0,
        "idleTime": row.idle_time or 0,
        "awayTime": row.away_time or 0,
        "status": row.status.value if row.status else ActivityStatus.OFFLINE.value,
        "lastSeen": serialize_utc_datetime(row.last_seen),
        "heartbeatCount": row.heartbeat_count or 0,
    }


def compute_productivity(active_time: int, total_time: int) -> float:
    if total_time <= 0:
        return 0.0
    return round((active_time / total_time) * 100.0, 2)


def get_activity_day_range(activity_date: date) -> tuple[datetime, datetime]:
    day_start = datetime.combine(activity_date, datetime.min.time())
    day_end = datetime.combine(activity_date + timedelta(days=1), datetime.min.time())
    return day_start, day_end


def get_tasks_done_counts(db: Session, user_ids: list[int], activity_date: date) -> dict[int, int]:
    target_user_ids = [user_id for user_id in user_ids if user_id is not None]
    if not target_user_ids:
        return {}

    day_start, day_end = get_activity_day_range(activity_date)
    return {
        submitted_by: count
        for submitted_by, count in (
            db.query(Task.submitted_by, func.count(Task.id))
            .filter(
                Task.submitted_by.in_(target_user_ids),
                Task.updated_at >= day_start,
                Task.updated_at < day_end,
            )
            .group_by(Task.submitted_by)
            .all()
        )
    }


def serialize_empty_activity(user: User, activity_date: date) -> dict:
    return {
        "id": None,
        "userId": user.id,
        "name": user.name,
        "email": user.email,
        "department": user.department,
        "position": user.position,
        "date": activity_date.isoformat(),
        "loginTime": None,
        "logoutTime": None,
        "totalSessionDuration": 0,
        "activeTime": 0,
        "idleTime": 0,
        "awayTime": 0,
        "status": ActivityStatus.OFFLINE.value,
        "lastSeen": None,
        "heartbeatCount": 0,
    }


def serialize_activity_snapshot(
    row: Optional[UserActivity],
    user: User,
    activity_date: date,
    *,
    tasks_done: int = 0,
) -> dict:
    item = serialize_activity(row, user) if row else serialize_empty_activity(user, activity_date)
    item["productivity"] = compute_productivity(item["activeTime"], item["totalSessionDuration"])
    item["tasksDone"] = tasks_done or 0
    return item


@router.post("/start-session")
def start_session(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    user = ensure_authenticated(current_user)
    now = utcnow_naive()
    row, created = get_or_create_today_activity(db, user, now, status=ActivityStatus.ACTIVE)

    if not created:
        if not row.login_time:
            row.login_time = now
    row.status = ActivityStatus.ACTIVE
    row.last_seen = now
    row.logout_time = None

    db.commit()
    db.refresh(row)
    return {"success": True, "data": serialize_activity(row, user)}


@router.post("/heartbeat")
def heartbeat(
    payload: HeartbeatPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    user = ensure_authenticated(current_user)
    now = utcnow_naive()
    row, _ = get_or_create_today_activity(db, user, now, status=payload.status, lock=True)

    # Soft rate limit: at most one persisted heartbeat per browser every 20 s.
    # Extras are a no-op rather than a 429, to avoid retry storms.
    outcome = apply_activity_counters(
        row,
        active=payload.active_seconds,
        idle=payload.idle_seconds,
        away=payload.away_seconds,
        device_id=payload.device_id,
        counter_day=payload.counter_day,
        today=now.date(),
        now_ts=int(now.replace(tzinfo=timezone.utc).timestamp()),
        throttle=True,
    )
    server_time = serialize_utc_datetime(now)
    if outcome == "throttled":
        db.rollback()  # release the row lock
        return {"success": True, "skipped": True, "reason": "heartbeat_throttled", "serverTime": server_time}

    row.status = payload.status
    row.last_seen = now
    row.heartbeat_count = (row.heartbeat_count or 0) + 1
    login_time = normalize_to_utc_naive(row.login_time)
    if login_time:
        row.total_session_duration = int((now - login_time).total_seconds())

    db.commit()
    # The dashboard does not use the row, so it is not re-read or sent back
    # (this is the most frequent request in the app). serverTime lets a
    # browser with a wrong clock still file its counters under the right day.
    return {"success": True, "serverTime": server_time, "countersIgnored": outcome == "ignored"}


@router.post("/update-status")
def update_status(
    payload: StatusPayload,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    user = ensure_authenticated(current_user)
    now = utcnow_naive()
    row, _ = get_or_create_today_activity(db, user, now, status=payload.status)
    row.status = payload.status
    row.last_seen = now
    login_time = normalize_to_utc_naive(row.login_time)
    if login_time:
        row.total_session_duration = int((now - login_time).total_seconds())

    db.commit()
    # expire_on_commit is off, so the row still holds what was just written.
    return {"success": True, "data": serialize_activity(row, user)}


@router.post("/end-session")
def end_session(
    payload: Optional[EndSessionPayload] = None,
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    user = ensure_authenticated(current_user)
    now = utcnow_naive()
    row, _ = get_or_create_today_activity(
        db,
        user,
        now,
        status=ActivityStatus.OFFLINE,
        logout_time=now,
        total_session_duration=0,
        lock=True,
    )
    if payload is not None and payload.device_id and payload.active_seconds is not None:
        apply_activity_counters(
            row,
            active=payload.active_seconds,
            idle=payload.idle_seconds,
            away=payload.away_seconds,
            device_id=payload.device_id,
            counter_day=payload.counter_day,
            today=now.date(),
            now_ts=int(now.replace(tzinfo=timezone.utc).timestamp()),
            throttle=False,
        )
    row.status = ActivityStatus.OFFLINE
    row.logout_time = now
    row.last_seen = now
    login_time = normalize_to_utc_naive(row.login_time)
    if login_time:
        row.total_session_duration = int((now - login_time).total_seconds())

    db.commit()
    return {"success": True, "data": serialize_activity(row, user)}


@router.get("/my-activity")
def my_activity(
    activity_date: Optional[date] = Query(None, alias="date"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    user = ensure_authenticated(current_user)
    target_date = resolve_activity_date(activity_date)
    row = get_activity_by_date(db, user.id, target_date)
    if not row:
        return {"success": True, "data": None}
    task_counts = get_tasks_done_counts(db, [user.id], target_date)
    return {
        "success": True,
        "data": serialize_activity_snapshot(
            row,
            user,
            target_date,
            tasks_done=task_counts.get(user.id, 0),
        ),
    }


@router.get("/users/{user_id}")
def user_activity(
    user_id: int,
    activity_date: Optional[date] = Query(None, alias="date"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    current_user = ensure_authenticated(current_user)
    target_date = resolve_activity_date(activity_date)
    target_user = (
        db.query(User)
        .filter(User.id == user_id, User.is_active == True)
        .first()
    )
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    roles = resolve_roles(current_user)
    same_user = current_user.id == target_user.id
    same_department_hod = "hod" in roles and (current_user.department or "") == (target_user.department or "")
    if not (same_user or "admin" in roles or "faculty" in roles or same_department_hod):
        raise HTTPException(status_code=403, detail="Access denied")

    row = get_activity_by_date(db, target_user.id, target_date)
    task_counts = get_tasks_done_counts(db, [target_user.id], target_date)
    return {
        "success": True,
        "data": serialize_activity_snapshot(
            row,
            target_user,
            target_date,
            tasks_done=task_counts.get(target_user.id, 0),
        ),
    }


@router.get("/department")
def department_activity(
    activity_date: Optional[date] = Query(None, alias="date"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(get_current_user_from_session),
):
    user = ensure_authenticated(current_user)
    roles = role_set(user)
    if "hod" not in roles and "admin" not in roles:
        raise HTTPException(status_code=403, detail="Only HOD/Admin can view department activity")

    target_date = resolve_activity_date(activity_date)
    users = db.query(User).options(defer(User.avatar)).filter(User.is_active == True, User.department == user.department).all()
    user_ids = [u.id for u in users]

    rows = (
        db.query(UserActivity)
        .filter(UserActivity.date == target_date, UserActivity.user_id.in_(user_ids))
        .all()
        if user_ids
        else []
    )
    row_by_user = {r.user_id: r for r in rows}

    task_counts = get_tasks_done_counts(db, user_ids, target_date)

    data = []
    for member in users:
        row = row_by_user.get(member.id)
        # Use submitted_by as practical "tasks done" metric for the selected day.
        data.append(
            serialize_activity_snapshot(
                row,
                member,
                target_date,
                tasks_done=task_counts.get(member.id, 0),
            )
        )

    return {"success": True, "count": len(data), "data": data}


@router.get("/all-users")
def all_users_activity(
    activity_date: Optional[date] = Query(None, alias="date"),
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_faculty),
):
    user = ensure_authenticated(current_user)

    target_date = resolve_activity_date(activity_date)
    users = db.query(User).options(defer(User.avatar)).filter(User.is_active == True).all()
    user_ids = [member.id for member in users]
    rows = (
        db.query(UserActivity)
        .filter(UserActivity.date == target_date, UserActivity.user_id.in_(user_ids))
        .all()
        if user_ids
        else []
    )
    row_by_user = {r.user_id: r for r in rows}
    task_counts = get_tasks_done_counts(db, user_ids, target_date)

    data = []
    for member in users:
        row = row_by_user.get(member.id)
        data.append(
            serialize_activity_snapshot(
                row,
                member,
                target_date,
                tasks_done=task_counts.get(member.id, 0),
            )
        )
    return {"success": True, "count": len(data), "data": data}


@router.get("/live-stats")
def live_stats(
    db: Session = Depends(get_operational_db),
    current_user: User = Depends(require_faculty),
):
    user = ensure_authenticated(current_user)

    today = utcnow_naive().date()
    total_users = db.query(func.count(User.id)).filter(User.is_active == True).scalar() or 0
    rows = db.query(UserActivity).filter(UserActivity.date == today).all()

    active = 0
    idle = 0
    away = 0
    offline = 0

    # Users with no activity today are offline
    users_with_rows = {r.user_id for r in rows}
    offline += max(total_users - len(users_with_rows), 0)

    stale_cutoff = utcnow_naive() - timedelta(seconds=90)
    for row in rows:
        last_seen = normalize_to_utc_naive(row.last_seen)
        if row.status == ActivityStatus.ACTIVE and last_seen and last_seen >= stale_cutoff:
            active += 1
        elif row.status == ActivityStatus.IDLE:
            idle += 1
        elif row.status == ActivityStatus.AWAY:
            away += 1
        else:
            offline += 1

    return {
        "success": True,
        "data": {
            "active": active,
            "idle": idle,
            "away": away,
            "offline": offline,
            "totalUsers": total_users,
            "timestamp": serialize_utc_datetime(utcnow_naive()),
        },
    }
