"""Browser extension releases (one-click update) and which version each user runs.

    GET  /api/extension-release/version.json      current release: version, size, sha256, signature, notes, minVersion
    GET  /api/extension-release/extension.zip     the signed release
    POST /api/extension-release/releases          admin: publish (upload version.json + extension.zip)
    GET  /api/extension-release/releases          admin: release history
    GET  /api/extension-release/releases/{v}/extension.zip   admin: download any archived release (for rollback)
    POST /api/extension-release/releases/{v}/make-current   admin: serve an earlier release again
    POST /api/extension-release/installs/report   an extension reports its version (signed-in user)
    GET  /api/extension-release/installs          admin: every install, its user, version, last seen

Publishing: run browser-extension/release_extension.py on the machine that
holds the private signing key, then upload the two files it writes in
Admin Queue -> Extension Versions -> Publish release. The server checks the
signature against the PUBLIC key (backend/extension_release_public_key.txt or
EXTENSION_RELEASE_PUBLIC_KEY), the size/sha256, and that the zip really holds
the announced, newer version - then stores it in the database, so it survives
deploys/restarts (Render's disk does not) and needs no redeploy. Until a
release is uploaded, files in EXTENSION_RELEASE_DIR (default
backend/extension_releases) are served instead - handy for local work.

version.json / extension.zip are public on purpose: the extension checks for
updates before anyone is signed in, and only installs a zip whose signature
matches the public key built into it.

An "install" is one browser profile's copy of the extension: it creates a
random installId once (kept in chrome.storage.local, so it survives updates)
and reports {installId, version, browser} at startup, after every update,
every 6 h and when the user signs in. Tables are created on first use.
"""

import base64
import hashlib
import io
import json
import os
import re
import threading
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.serialization import load_der_public_key
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, LargeBinary, String
from sqlalchemy.orm import Session

from database_config import Base, get_operational_db
from models_new import AppSetting, User
from utils.permissions import get_current_user, require_admin
from utils.lazy_tables import create_tables

router = APIRouter(prefix="/api/extension-release", tags=["Extension release"])

NO_CACHE = {"Cache-Control": "no-store"}
STALE_AFTER = timedelta(days=7)          # not reported for a week: probably removed / unused browser
MAX_ZIP_BYTES = 25 * 1024 * 1024
PUBLIC_KEY_FILE = Path(__file__).resolve().parents[1] / "extension_release_public_key.txt"


def release_dir() -> Path:
    configured = (os.getenv("EXTENSION_RELEASE_DIR") or "").strip()
    return Path(configured) if configured else Path(__file__).resolve().parents[1] / "extension_releases"


def _version_tuple(value: Optional[str]) -> tuple:
    return tuple(int(part) if part.isdigit() else 0 for part in f"{value or ''}".split("."))


class ExtensionRelease(Base):
    """A published release. Exactly one row is current (served to everyone)."""
    __tablename__ = "extension_release_files"

    version = Column(String(32), primary_key=True)
    info_json = Column(JSON, nullable=False)              # the uploaded version.json
    zip_data = Column(LargeBinary, nullable=False)
    size_bytes = Column(Integer, nullable=False)
    sha256 = Column(String(64), nullable=False)
    is_current = Column(Boolean, nullable=False, default=False, index=True)
    uploaded_by = Column(Integer, ForeignKey("users.id"))
    uploaded_at = Column(DateTime, nullable=False, default=datetime.utcnow)


def _file_release() -> Optional[dict]:
    path = release_dir() / "version.json"
    if not path.is_file() or not (release_dir() / "extension.zip").is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _lock_current_flag(db: Session) -> None:
    """Round 9 (BUG-B3-02): two overlapping publish / make-current transactions each
    cleared only the rows current in their own snapshot, leaving TWO current
    releases (the zip and version.json could then disagree). Serialize the flip."""
    from utils.db_locks import xact_lock

    xact_lock(db, "extension-release-current")


def _current_row(db: Session) -> Optional[ExtensionRelease]:
    _ensure_table(db)
    return (db.query(ExtensionRelease).filter(ExtensionRelease.is_current.is_(True))
            .order_by(ExtensionRelease.uploaded_at.desc()).first())


def _latest_release(db: Session) -> Optional[dict]:
    """The release everyone is offered: the current uploaded one, else the local files."""
    return _latest_release_checked(db)[0]


def _latest_release_checked(db: Session) -> tuple:
    """(release, read_ok). read_ok is False when the database could not be read and the
    answer is only the local-file fallback - such an answer must not be cached (round 11)."""
    # Only the small info column: every extension polls this, and loading the
    # row would pull the ~1 MB zip out of the database each time.
    try:
        _ensure_table(db)
        info = (db.query(ExtensionRelease.info_json)
                .filter(ExtensionRelease.is_current.is_(True))
                .order_by(ExtensionRelease.uploaded_at.desc()).limit(1).scalar())
    except Exception:  # noqa: BLE001 - fall back to files if the table is unreachable
        db.rollback()
        return _file_release(), False
    return (dict(info) if info else _file_release()), True


# Round 11 (PERF-R11-B3-04s): the current zip's bytes, per process, keyed by (version, sha256).
# The public download read the whole LargeBinary row (up to 25 MB) out of Postgres on every
# request; now each request reads only the tiny key columns and the bytes come from memory.
_zip_cache: dict = {"key": None, "data": None}
_zip_cache_lock = threading.Lock()


@router.get("/version.json")
def release_version(db: Session = Depends(get_operational_db)):
    info = _latest_release(db)
    if info is None:
        raise HTTPException(status_code=404, detail="No extension release has been published yet.")
    # The admin's minimum required version rides along, so every extension -
    # signed in or not - learns it on its routine update check.
    try:
        info = {**info, "minVersion": _min_version(db)}
    except Exception:  # noqa: BLE001 - a DB hiccup must not stop update checks
        pass
    return JSONResponse(info, headers=NO_CACHE)


@router.get("/extension.zip")
def release_zip(db: Session = Depends(get_operational_db)):
    try:
        _ensure_table(db)
        current = (db.query(ExtensionRelease.version, ExtensionRelease.sha256)
                   .filter(ExtensionRelease.is_current.is_(True))
                   .order_by(ExtensionRelease.uploaded_at.desc()).first())
    except Exception:  # noqa: BLE001
        db.rollback()
        current = None
    if current is not None:
        key = (current.version, current.sha256)
        with _zip_cache_lock:
            data = _zip_cache["data"] if _zip_cache["key"] == key else None
        if data is None:
            data = bytes(db.query(ExtensionRelease.zip_data).filter(ExtensionRelease.version == current.version).scalar() or b"")
            with _zip_cache_lock:
                _zip_cache.update(key=key, data=data)
        version = current.version
        db.close()                                       # don't hold a connection while sending ~1 MB
        # A readable name for people downloading it to install by hand.
        return Response(content=data, media_type="application/zip", headers={
            **NO_CACHE, "Content-Disposition": f'attachment; filename="rmw-tool-hub-extension-{version}.zip"'})
    path = release_dir() / "extension.zip"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No extension release has been published yet.")
    return FileResponse(path, media_type="application/zip", filename="extension.zip", headers=NO_CACHE)


# ---- publishing -------------------------------------------------------------
def _public_key():
    raw = (os.getenv("EXTENSION_RELEASE_PUBLIC_KEY") or "").strip()
    if not raw and PUBLIC_KEY_FILE.is_file():
        raw = PUBLIC_KEY_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        raise HTTPException(status_code=500, detail="The release public key is not configured on the server "
                                                    "(backend/extension_release_public_key.txt).")
    return load_der_public_key(base64.b64decode(raw))


def _signature_ok(data: bytes, signature_b64: str) -> bool:
    try:
        raw = base64.b64decode(f"{signature_b64 or ''}", validate=True)
    except (ValueError, TypeError):
        return False
    if len(raw) != 64:
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        _public_key().verify(der, data, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def _zip_manifest(data: bytes) -> dict:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="extension.zip is not a valid zip file.")
    names = archive.namelist()
    for name in names:
        clean = name.replace("\\", "/")
        if clean.startswith("/") or re.match(r"^[A-Za-z]:", clean) or ".." in clean.split("/"):
            raise HTTPException(status_code=400, detail=f"The zip contains an unsafe path: {name}")
    manifests = sorted((n for n in names if n == "manifest.json" or n.endswith("/manifest.json")), key=len)
    if not manifests:
        raise HTTPException(status_code=400, detail="The zip has no manifest.json.")
    try:
        return json.loads(archive.read(manifests[0]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="The zip's manifest.json is not valid JSON.")


def _release_dict(row, names: dict) -> dict:
    info = row.info_json or {}
    return {
        "version": row.version, "isCurrent": bool(row.is_current), "sizeBytes": row.size_bytes,
        "notes": info.get("notes") or "", "files": info.get("files"), "releasedAt": info.get("releasedAt"),
        "uploadedAt": row.uploaded_at.isoformat() + "Z", "uploadedBy": names.get(row.uploaded_by),
        "rollbackOf": info.get("rollbackOf"), "sha256": row.sha256,
    }


@router.post("/releases")
async def publish_release(
    version_file: UploadFile = File(...),
    zip_file: UploadFile = File(...),
    notify: bool = Form(True),                 # off for test releases: no push to everyone
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    try:
        info = json.loads((await version_file.read(256 * 1024)).decode("utf-8"))
        if not isinstance(info, dict):
            raise ValueError("not an object")
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="version.json is not valid JSON - upload the file the release script wrote.")
    version = f"{info.get('version') or ''}".strip()
    if not re.fullmatch(r"[0-9][0-9.]{0,30}", version) or not info.get("signature"):
        raise HTTPException(status_code=400, detail="version.json is missing its version or signature.")
    data = await zip_file.read(MAX_ZIP_BYTES + 1)
    # Database work runs in the threadpool, never on the event loop (BUG-003).
    def _apply():
        if len(data) > MAX_ZIP_BYTES:
            raise HTTPException(status_code=413, detail="extension.zip is too large.")
        if info.get("size") is not None and int(info["size"]) != len(data):
            raise HTTPException(status_code=400, detail="extension.zip does not match version.json (size). Upload the pair from the same build.")
        digest = hashlib.sha256(data).hexdigest()
        if info.get("sha256") and info["sha256"] != digest:
            raise HTTPException(status_code=400, detail="extension.zip does not match version.json (checksum). Upload the pair from the same build.")
        if not _signature_ok(data, info["signature"]):
            raise HTTPException(status_code=400, detail="Signature check failed - this zip was not signed with your team's release key. Nothing was published.")
        manifest = _zip_manifest(data)
        if manifest.get("version") != version:
            raise HTTPException(status_code=400, detail=f"The zip holds version {manifest.get('version')}, but version.json says {version}.")

        _ensure_table(db)
        current = _latest_release(db)
        if current and _version_tuple(version) <= _version_tuple(current.get("version")):
            raise HTTPException(status_code=409, detail=f"Version {version} is not newer than the current release {current.get('version')}. "
                                                        "Raise the version in manifest.json and build again.")
        if db.get(ExtensionRelease, version) is not None:
            raise HTTPException(status_code=409, detail=f"Version {version} was already published.")
        _lock_current_flag(db)
        db.query(ExtensionRelease).filter(ExtensionRelease.is_current.is_(True)).update({ExtensionRelease.is_current: False})
        db.add(ExtensionRelease(version=version, info_json={**info, "sha256": digest, "size": len(data)}, zip_data=data,
                                size_bytes=len(data), sha256=digest, is_current=True, uploaded_by=current_user.id,
                                uploaded_at=datetime.utcnow()))
        db.commit()
        _clear_command_cache()  # CHK-003 (round 10)
        notified =_announce_release(db, version, f"{info.get('notes') or ''}".strip()) if notify else 0
        return {"success": True, "version": version, "name": manifest.get("name"), "sizeBytes": len(data), "notified": notified}

    return await run_in_threadpool(_apply)


def _announce_release(db: Session, version: str, notes: str) -> int:
    """Live dashboard notification (+ web push) to every active user. Never
    fails the publish: a user who is offline still sees "NEW" on the
    extension icon at its next check."""
    try:
        from routers.tasks_router import notification_dispatcher   # lazy: avoids a router import cycle
        user_ids = [uid for (uid,) in db.query(User.id).filter(User.is_active.is_(True), User.is_deleted.is_(False))]
        payload = {
            "eventType": "extension_release_published",
            "title": f"Extension update {version} is available",
            "message": (f"{notes} — " if notes else "")
                       + "It installs by itself when you step away, or open the extension and click Update.",
            "metadata": {"version": version},
        }
        db.close()   # round 11: nothing below needs the database
        # Round 11 (REL-R11-B2-05): one batched hand-off (one datagram per peer worker for the
        # identical payload) instead of a datagram + a blocking event-loop round trip per user.
        notification_dispatcher.enqueue_many([(uid, payload) for uid in user_ids])
        return len(user_ids)
    except Exception:  # noqa: BLE001 - announcing is best effort
        return 0


@router.get("/releases")
def list_releases(_: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    rows = (db.query(ExtensionRelease.version, ExtensionRelease.info_json, ExtensionRelease.size_bytes,
                     ExtensionRelease.is_current, ExtensionRelease.uploaded_by, ExtensionRelease.uploaded_at,
                     ExtensionRelease.sha256)
            .all())                                      # metadata only, not the zip bytes
    rows = sorted(rows, key=lambda r: _version_tuple(r.version), reverse=True)
    ids = {r.uploaded_by for r in rows if r.uploaded_by}
    names = {u.id: u.name for u in db.query(User).filter(User.id.in_(ids))} if ids else {}
    file_release = _file_release()
    return {"success": True, "releases": [_release_dict(r, names) for r in rows],
            "fallbackFile": (file_release or {}).get("version") if not any(r.is_current for r in rows) else None}


@router.get("/releases/{version}/extension.zip")
def download_release(version: str, _: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    """Any archived release, exactly as uploaded - the input for an emergency
    rollback (release_extension.py rollback --zip ...)."""
    _ensure_table(db)
    row = db.get(ExtensionRelease, version)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown release")
    data = bytes(row.zip_data)
    db.close()
    return Response(content=data, media_type="application/zip", headers={
        **NO_CACHE, "Content-Disposition": f'attachment; filename="rmw-tool-hub-extension-{version}.zip"'})


@router.post("/releases/{version}/make-current")
def make_release_current(version: str, _: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    row = db.get(ExtensionRelease, version)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown release")
    _lock_current_flag(db)
    db.query(ExtensionRelease).filter(ExtensionRelease.is_current.is_(True)).update({ExtensionRelease.is_current: False})
    row.is_current = True
    db.commit()
    _clear_command_cache()  # CHK-003 (round 10)
    return {"success": True, "version": version}


# --------------------------------------------------------------------------- #
# Which version each user runs
# --------------------------------------------------------------------------- #
class ExtensionInstall(Base):
    __tablename__ = "extension_installs"

    install_id = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    version = Column(String(32), nullable=False, index=True)
    previous_version = Column(String(32))
    extension_name = Column(String(120))
    browser = Column(String(120))
    platform = Column(String(60))
    first_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    version_changed_at = Column(DateTime)


class ExtensionUpdateRequest(Base):
    """An admin's "Force update" for one install, and how far it got.
    state: requested -> installing -> done | waiting_user | failed | cancelled."""
    __tablename__ = "extension_update_requests"

    install_id = Column(String(64), primary_key=True)
    target_version = Column(String(32), nullable=False)
    state = Column(String(20), nullable=False, default="requested")
    message = Column(String(300))
    requested_by = Column(Integer, ForeignKey("users.id"))
    requested_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    state_at = Column(DateTime, nullable=False, default=datetime.utcnow)


OPEN_STATES = ("requested", "scheduled", "installing", "waiting_user", "failed")
SETTINGS_KEY = "extension_release"

_table_ready = False
_table_lock = threading.Lock()


def _ensure_table(db: Session) -> None:
    global _table_ready
    if _table_ready:
        return
    with _table_lock:
        if not _table_ready:
            create_tables(db.get_bind(), [
                ExtensionInstall.__table__, ExtensionUpdateRequest.__table__,
                ExtensionRelease.__table__, AppSetting.__table__,
            ])
            _table_ready = True


def _settings_row(db: Session) -> Optional[AppSetting]:
    return db.query(AppSetting).filter(AppSetting.key == SETTINGS_KEY).first()


def _min_version(db: Session) -> Optional[str]:
    _ensure_table(db)
    row = _settings_row(db)
    return ((row.value_json or {}).get("minVersion") or None) if row else None


_SAFE = re.compile(r"[^\w .,;:/()+-]")


def _clean(value: Optional[str], limit: int) -> Optional[str]:
    text = _SAFE.sub("", f"{value or ''}").strip()[:limit]
    return text or None


class InstallReport(BaseModel):
    install_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    version: str = Field(..., min_length=1, max_length=32, pattern=r"^[0-9][0-9.]*$")
    name: Optional[str] = Field(None, max_length=120)
    browser: Optional[str] = Field(None, max_length=120)
    platform: Optional[str] = Field(None, max_length=60)


@router.post("/installs/report")
def report_install(
    payload: InstallReport,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db),
):
    _ensure_table(db)
    now = datetime.utcnow()
    row = db.get(ExtensionInstall, payload.install_id)
    if row is None:
        # Round 9 (BUG-B3-10): the startup and sign-in reports of a new install arrive
        # together; both inserted the same install_id and the loser got a 500.
        from sqlalchemy.exc import IntegrityError

        try:
            with db.begin_nested():
                row = ExtensionInstall(install_id=payload.install_id, first_seen_at=now, version=payload.version)
                db.add(row)
                db.flush()
        except IntegrityError:
            row = db.get(ExtensionInstall, payload.install_id)
            if row is None:
                raise
    elif row.version != payload.version:
        row.previous_version, row.version_changed_at = row.version, now
    row.user_id = current_user.id                 # whoever is signed in on that browser now
    row.version = payload.version
    row.extension_name = _clean(payload.name, 120)
    row.browser = _clean(payload.browser, 120)
    row.platform = _clean(payload.platform, 60)
    row.last_seen_at = now
    request = db.get(ExtensionUpdateRequest, payload.install_id)
    if request and request.state in OPEN_STATES and _version_tuple(payload.version) >= _version_tuple(request.target_version):
        request.state, request.state_at, request.message = "done", now, None      # the forced update landed
    db.commit()
    latest = _latest_release(db)
    outdated = bool(latest and _version_tuple(payload.version) < _version_tuple(latest.get("version")))
    return {"success": True, "latestVersion": (latest or {}).get("version"), "outdated": outdated}


# ---- force update: admin -> one install / every outdated install ----------
def _request_force(db: Session, install_id: str, target: str, admin_id: int) -> None:
    now = datetime.utcnow()
    request = db.get(ExtensionUpdateRequest, install_id)
    if request is None:
        request = ExtensionUpdateRequest(install_id=install_id)
        db.add(request)
    request.target_version, request.state, request.message = target, "requested", None
    request.requested_by, request.requested_at, request.state_at = admin_id, now, now


def _latest_or_409(db: Session) -> str:
    latest = (_latest_release(db) or {}).get("version")
    if not latest:
        raise HTTPException(status_code=409, detail="No release is published yet - build one first.")
    return latest


@router.post("/installs/force-update-outdated")
def force_update_outdated(current_user: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    latest = _latest_or_409(db)
    cutoff = datetime.utcnow() - STALE_AFTER
    targets = [i for i in db.query(ExtensionInstall).filter(ExtensionInstall.last_seen_at >= cutoff)
               if _version_tuple(i.version) < _version_tuple(latest)]
    for install in targets:
        _request_force(db, install.install_id, latest, current_user.id)
    db.commit()
    return {"success": True, "requested": len(targets), "targetVersion": latest}


@router.post("/installs/{install_id}/force-update")
def force_update(install_id: str, current_user: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    latest = _latest_or_409(db)
    install = db.get(ExtensionInstall, install_id)
    if install is None:
        raise HTTPException(status_code=404, detail="Unknown install")
    if _version_tuple(install.version) >= _version_tuple(latest):
        raise HTTPException(status_code=409, detail=f"This browser already runs {install.version}.")
    _request_force(db, install_id, latest, current_user.id)
    db.commit()
    return {"success": True, "targetVersion": latest}


@router.delete("/installs/{install_id}/force-update")
def cancel_force_update(install_id: str, _: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    request = db.get(ExtensionUpdateRequest, install_id)
    if request is not None and request.state in OPEN_STATES:
        request.state, request.state_at = "cancelled", datetime.utcnow()
        db.commit()
    return {"success": True}


# ---- the extension asks "is an update forced on me?" and reports progress ---
# CHK-003 (round 10): every installed extension polls /installs/command. The latest
# release and the minimum version change only when an admin publishes, so this hot path
# reads them from a 30 s per-process cache (cleared at once by publish / make-current /
# settings in this worker; other workers follow within 30 s).
_COMMAND_CACHE_SECONDS = 30
_command_cache = {"at": 0.0, "latest": None, "min": None, "gen": 0}
LAST_SEEN_REFRESH = timedelta(minutes=10)


def _clear_command_cache() -> None:
    _command_cache["at"] = 0.0
    _command_cache["gen"] += 1          # round 11: a refresh that started before this is not stored
    with _zip_cache_lock:
        _zip_cache.update(key=None, data=None)


def _cached_release_facts(db: Session) -> tuple:
    import time as _t

    if _t.monotonic() - _command_cache["at"] <= _COMMAND_CACHE_SECONDS:
        return _command_cache["latest"], _command_cache["min"]
    # Round 11 (BUG-R11-B3-09): a refresh racing a publish used to stamp the OLD release as
    # fresh for 30 s, and a DB error cached the file fallback as "latest". Store only when no
    # clear happened meanwhile and the database answered.
    gen = _command_cache["gen"]
    release, read_ok = _latest_release_checked(db)
    latest = (release or {}).get("version")
    minimum = _min_version(db)
    if read_ok and gen == _command_cache["gen"]:
        _command_cache.update(latest=latest, min=minimum, at=_t.monotonic())
    return latest, minimum


@router.get("/installs/command")
def install_command(install_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    request = db.get(ExtensionUpdateRequest, install_id)
    install = db.get(ExtensionInstall, install_id)
    now = datetime.utcnow()
    if (install is not None and install.user_id == current_user.id
            and (install.last_seen_at is None or now - install.last_seen_at >= LAST_SEEN_REFRESH)):
        # Shows admins which browsers are really alive (a disabled extension or closed
        # Chrome goes quiet). CHK-003 (round 10): refreshed at most every 10 minutes - it
        # was a database write on every poll from every browser.
        install.last_seen_at = now
        db.commit()
    latest, min_version = _cached_release_facts(db)
    # Only while the target can actually be downloaded: after "Make current"
    # rolled back to an older release, the forced version is no longer served
    # and the browser would only be shown "already up to date" again and again.
    forced = bool(request and request.state in OPEN_STATES and install
                  and _version_tuple(install.version) < _version_tuple(request.target_version)
                  and latest and _version_tuple(request.target_version) <= _version_tuple(latest))
    return {"success": True, "forceUpdate": forced, "targetVersion": request.target_version if forced else None,
            # identifies this admin click: a new click re-shows the update page at once
            "requestedAt": request.requested_at.isoformat() + "Z" if forced else None,
            "minVersion": min_version}


class CommandStatus(BaseModel):
    install_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    state: str = Field(..., pattern=r"^(scheduled|installing|waiting_user|failed)$")
    message: Optional[str] = Field(None, max_length=300)


@router.post("/installs/command/status")
def install_command_status(payload: CommandStatus, current_user: User = Depends(get_current_user),
                           db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    request = db.get(ExtensionUpdateRequest, payload.install_id)
    install = db.get(ExtensionInstall, payload.install_id)
    if request is None or request.state not in OPEN_STATES or install is None or install.user_id != current_user.id:
        return {"success": True, "ignored": True}      # only the browser's own signed-in user reports on it
    request.state, request.state_at = payload.state, datetime.utcnow()
    request.message = _clean(payload.message, 300)
    db.commit()
    return {"success": True}


# ---- minimum required version -------------------------------------------------
class ReleaseSettings(BaseModel):
    min_version: Optional[str] = Field(None, max_length=32, pattern=r"^([0-9][0-9.]*)?$")


@router.put("/settings")
def save_release_settings(payload: ReleaseSettings, _: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    value = (payload.min_version or "").strip() or None
    latest = (_latest_release(db) or {}).get("version")
    if value and latest and _version_tuple(value) > _version_tuple(latest):
        raise HTTPException(status_code=400, detail=f"Minimum {value} is newer than the latest release {latest} - nobody could meet it.")
    row = _settings_row(db)
    if row is None:
        row = AppSetting(key=SETTINGS_KEY, value_json={})
        db.add(row)
    row.value_json = {**(row.value_json or {}), "minVersion": value}
    db.commit()
    _clear_command_cache()  # CHK-003 (round 10)
    return {"success": True, "minVersion": value}


@router.get("/installs/mine")
def my_installs(current_user: User = Depends(get_current_user), db: Session = Depends(get_operational_db)):
    """The signed-in user's own browsers (seen in the last 7 days) - lets
    Settings -> Browser Extension say "installed on your account" even when
    the copy in this browser is too old to answer the page's ping."""
    _ensure_table(db)
    cutoff = datetime.utcnow() - STALE_AFTER
    rows = (db.query(ExtensionInstall)
            .filter(ExtensionInstall.user_id == current_user.id, ExtensionInstall.last_seen_at >= cutoff)
            .order_by(ExtensionInstall.last_seen_at.desc())
            .all())
    return {"success": True, "installs": [
        {"version": r.version, "browser": r.browser, "platform": r.platform, "lastSeenAt": r.last_seen_at.isoformat() + "Z"}
        for r in rows
    ]}


@router.get("/installs")
def list_installs(_: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _ensure_table(db)
    latest = (_latest_release(db) or {}).get("version")
    min_version = _min_version(db)
    rows = (db.query(ExtensionInstall, User.name, User.email, ExtensionUpdateRequest)
            .outerjoin(User, User.id == ExtensionInstall.user_id)
            .outerjoin(ExtensionUpdateRequest, ExtensionUpdateRequest.install_id == ExtensionInstall.install_id)
            .order_by(ExtensionInstall.last_seen_at.desc())
            .all())
    now = datetime.utcnow()
    installs, per_version = [], {}
    for install, name, email, request in rows:
        stale = now - install.last_seen_at > STALE_AFTER
        outdated = bool(latest and _version_tuple(install.version) < _version_tuple(latest))
        below_min = bool(min_version and _version_tuple(install.version) < _version_tuple(min_version))
        status = "stale" if stale else ("below_minimum" if below_min else ("outdated" if outdated else "latest"))
        if not stale:
            per_version[install.version] = per_version.get(install.version, 0) + 1
        installs.append({
            "installId": install.install_id, "userId": install.user_id, "userName": name, "userEmail": email,
            "version": install.version, "previousVersion": install.previous_version,
            "extensionName": install.extension_name, "browser": install.browser, "platform": install.platform,
            "firstSeenAt": install.first_seen_at.isoformat() + "Z",
            "lastSeenAt": install.last_seen_at.isoformat() + "Z",
            "versionChangedAt": install.version_changed_at.isoformat() + "Z" if install.version_changed_at else None,
            "status": status,
            "forceUpdate": None if request is None or request.state == "cancelled" else {
                "state": request.state, "targetVersion": request.target_version, "message": request.message or "",
                "requestedAt": request.requested_at.isoformat() + "Z", "stateAt": request.state_at.isoformat() + "Z",
            },
        })
    active = [i for i in installs if i["status"] != "stale"]
    return {
        "success": True,
        "latestVersion": latest,
        "minVersion": min_version,
        "installs": installs,
        "summary": {
            "active": len(active),
            "latest": sum(1 for i in active if i["status"] == "latest"),
            "outdated": sum(1 for i in active if i["status"] in ("outdated", "below_minimum")),
            "belowMinimum": sum(1 for i in active if i["status"] == "below_minimum"),
            "stale": len(installs) - len(active),
            "users": len({i["userId"] for i in active if i["userId"]}),
            "perVersion": dict(sorted(per_version.items(), key=lambda kv: _version_tuple(kv[0]), reverse=True)),
        },
    }
