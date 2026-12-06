"""Notification sounds: admin-uploaded custom sounds + each user's on/off and volume.

The dashboard plays a sound when a realtime notification arrives (see
my-dashboard/src/hooks/useBackgroundRealtimeAlerts.js). Three kinds:

    messages   direct + group chat messages (and the test notification)
    tasks      task / workflow-stage notifications
    admin      new admin requests (sign-up, password) - admins only receive these

An admin can upload one sound per kind (Settings -> Notifications); a kind
without an upload keeps the built-in chime. Every user can switch sounds off
and set the volume. Self-contained: both tables are defined here and created
on first use; sounds are stored in the database (they are small, capped at
MAX_SOUND_BYTES) so no file storage is needed.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, LargeBinary, String
from sqlalchemy.orm import Session

from database_config import Base, get_operational_db
from models_new import User
from utils.permissions import get_current_user, require_admin
from utils.lazy_tables import create_tables

router = APIRouter(prefix="/api/notification-sounds", tags=["Notification sounds"])

CATEGORIES = ("messages", "tasks", "admin")
CATEGORY_LABELS = {"messages": "Chat messages", "tasks": "Task notifications", "admin": "Admin alerts"}
MAX_SOUND_BYTES = 1024 * 1024          # a notification sound is a second or two
DEFAULT_VOLUME = 80

# Browsers decide what they can play by content, not by the name; the file's
# own first bytes are checked so a renamed non-audio file is rejected.
_FORMATS = (
    ("audio/mpeg", lambda b: b[:3] == b"ID3" or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0)),
    ("audio/wav", lambda b: b[:4] == b"RIFF" and b[8:12] == b"WAVE"),
    ("audio/ogg", lambda b: b[:4] == b"OggS"),
    ("audio/mp4", lambda b: b[4:8] == b"ftyp"),
    ("audio/webm", lambda b: b[:4] == b"\x1aE\xdf\xa3"),
)


class NotificationSound(Base):
    __tablename__ = "notification_sounds"

    category = Column(String(20), primary_key=True)
    file_name = Column(String(255), nullable=False)
    mime_type = Column(String(40), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    data = Column(LargeBinary, nullable=False)
    uploaded_by = Column(Integer, ForeignKey("users.id"))
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class NotificationSoundPreference(Base):
    __tablename__ = "notification_sound_prefs"

    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    enabled = Column(Boolean, nullable=False, default=True)
    volume = Column(Integer, nullable=False, default=DEFAULT_VOLUME)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


_tables_ready = False
_tables_lock = threading.Lock()


def _ensure_tables(db: Session) -> None:
    global _tables_ready
    if _tables_ready:
        return
    with _tables_lock:
        if not _tables_ready:
            create_tables(db.get_bind(), [NotificationSound.__table__, NotificationSoundPreference.__table__])
            _tables_ready = True


def _check_category(category: str) -> str:
    if category not in CATEGORIES:
        raise HTTPException(status_code=404, detail="Unknown sound type")
    return category


def _version(sound: NotificationSound) -> str:
    return str(int((sound.updated_at or datetime.utcnow()).timestamp()))


def _sounds_payload(db: Session) -> dict:
    # Metadata only - the audio itself is fetched per sound, by version.
    rows = {
        row.category: row
        for row in db.query(
            NotificationSound.category, NotificationSound.file_name, NotificationSound.size_bytes,
            NotificationSound.mime_type, NotificationSound.updated_at,
        )
    }
    out = {}
    for category in CATEGORIES:
        row = rows.get(category)
        out[category] = {
            "label": CATEGORY_LABELS[category],
            "custom": row is not None,
            "fileName": row.file_name if row else None,
            "sizeBytes": row.size_bytes if row else None,
            "mimeType": row.mime_type if row else None,
            "version": _version(row) if row else None,
            "updatedAt": row.updated_at.isoformat() + "Z" if row and row.updated_at else None,
        }
    return out


def _preference(db: Session, user_id: int) -> dict:
    pref = db.get(NotificationSoundPreference, user_id)
    return {"enabled": bool(pref.enabled) if pref else True,
            "volume": int(pref.volume) if pref else DEFAULT_VOLUME}


# --------------------------------------------------------------- everyone ---
@router.get("")
def get_sound_settings(current_user: User = Depends(get_current_user), db: Session = Depends(get_operational_db)):
    _ensure_tables(db)
    return {"success": True, **_preference(db, current_user.id), "sounds": _sounds_payload(db),
            "maxBytes": MAX_SOUND_BYTES}


class PreferencePayload(BaseModel):
    enabled: bool = True
    volume: int = Field(DEFAULT_VOLUME, ge=0, le=100)


@router.put("/preferences")
def save_preferences(
    payload: PreferencePayload,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_operational_db),
):
    _ensure_tables(db)
    pref = db.get(NotificationSoundPreference, current_user.id)
    if pref is None:
        pref = NotificationSoundPreference(user_id=current_user.id)
        db.add(pref)
    pref.enabled, pref.volume, pref.updated_at = payload.enabled, payload.volume, datetime.utcnow()
    db.commit()
    return {"success": True, **_preference(db, current_user.id)}


@router.get("/{category}/file")
def get_sound_file(category: str, _: User = Depends(get_current_user), db: Session = Depends(get_operational_db)):
    _check_category(category)
    _ensure_tables(db)
    sound = db.get(NotificationSound, category)
    if sound is None:
        raise HTTPException(status_code=404, detail="No custom sound for this type")
    data, mime, version = bytes(sound.data), sound.mime_type, _version(sound)
    db.close()
    # The client asks with ?v=<version>, so a cached copy is never stale.
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=86400", "ETag": f'"{category}-{version}"'})


# ------------------------------------------------------------------ admin ---
@router.post("/{category}")
async def upload_sound(
    category: str,
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_operational_db),
):
    _check_category(category)
    data = await file.read(MAX_SOUND_BYTES + 1)
    # Database work runs in the threadpool, never on the event loop (BUG-003).
    def _apply():
        if not data:
            raise HTTPException(status_code=400, detail="The file is empty.")
        if len(data) > MAX_SOUND_BYTES:
            raise HTTPException(status_code=413, detail=f"Sound files can be at most {MAX_SOUND_BYTES // 1024} KB.")
        mime = next((m for m, matches in _FORMATS if matches(data)), None)
        if mime is None:
            raise HTTPException(status_code=400, detail="That is not a supported audio file. Use MP3, WAV, OGG, M4A or WebM.")
        _ensure_tables(db)
        sound = db.get(NotificationSound, category)
        if sound is None:
            sound = NotificationSound(category=category)
            db.add(sound)
        sound.file_name = (file.filename or f"{category}-sound").strip()[:255] or f"{category}-sound"
        sound.mime_type, sound.size_bytes, sound.data = mime, len(data), data
        sound.uploaded_by, sound.updated_at = current_user.id, datetime.utcnow()
        db.commit()
        return {"success": True, "sounds": _sounds_payload(db)}

    return await run_in_threadpool(_apply)


@router.delete("/{category}")
def reset_sound(category: str, _: User = Depends(require_admin), db: Session = Depends(get_operational_db)):
    _check_category(category)
    _ensure_tables(db)
    sound = db.get(NotificationSound, category)
    if sound is not None:
        db.delete(sound)
        db.commit()
    return {"success": True, "sounds": _sounds_payload(db)}
