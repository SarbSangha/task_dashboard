"""GET /api/avatars/{key}: a profile photo by the link utils/avatar_urls.py
made for it. No session: the key is a hash of the photo itself (see there)."""

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from database_config import get_operational_db
from utils.avatar_urls import avatar_image

router = APIRouter(prefix="/api/avatars", tags=["Avatars"])

# The link changes when the photo does, so a browser may keep it for good;
# "private" keeps shared caches (the edge worker) from storing it.
CACHE_FOREVER = "private, max-age=31536000, immutable"


@router.get("/{key}")
def get_avatar_image(key: str, db: Session = Depends(get_operational_db)):
    found = avatar_image(db, key)
    if found is None:
        raise HTTPException(status_code=404, detail="Avatar not found")
    media_type, content = found
    return Response(content=content, media_type=media_type, headers={
        "Cache-Control": CACHE_FOREVER,
        # An SVG photo opened on its own must not run script on this origin.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        "X-Content-Type-Options": "nosniff",
    })
