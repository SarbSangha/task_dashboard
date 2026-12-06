"""Cross-tool "Buffer" client feed.

"Buffer" is an ordinary GenerationClient (see models_new.py) selectable from
the same Task/Client picker every provider's capture flow already gates
Generate/Download behind (see utils/client_gate.py). Tagging a generation or
download with the Buffer client marks it as speculative/stock content not
tied to a real customer.

Unlike every other client-scoped view in this codebase (always single-
provider - see reports_router.py's per-provider client breakdowns), the
Buffer tab needs to show activity from EVERY tool in one place. No single
table covers that: GenerationRecord is a cross-provider projection but only
for 7 providers' generations, and it silently drops Envato/Freepik's
"download of an existing asset" events by design (see EnvatoDownload's and
FreepikDownload's own docstrings) and has no rows at all for epidemicsound,
splice, or grammarly_docs.

So this module fans out to every source table that carries linked_client_id,
normalizes each into one common row shape (including a best-effort media
type - image/video/audio/other - since only Envato has a real per-row type
column; everything else is classified by provider/tool-name heuristics, see
_classify_* below), and merges/sorts/paginates them in Python rather than
one SQL UNION across ~9 structurally different tables (the media-type and
title rules are Python heuristics). Round 10 (PERF-B6-09): two phases - a
light scan of every item's small columns (exact counts / totals / paging,
no per-source cap) and full rows for the requested page only; see SOURCES.

One source is not tool-captured at all: BufferSelfUpload holds files a user
uploads directly (see routers/buffer_router.py's /self-uploads endpoints and
that model's own docstring for why it has no linked_client_id to filter on).
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from models_new import BufferSelfUpload, GenerationRecord, User
from providers.envato.models import EnvatoGeneration, EnvatoDownload
from providers.freepik.models import FreepikGeneration, FreepikDownload
from providers.epidemicsound.models import EpidemicDownload, EpidemicAdaptation
from providers.splice.models import SpliceDownload
from providers.grammarly_docs.models import GrammarlyDocSession
from utils import r2_storage

MEDIA_IMAGE = "image"
MEDIA_VIDEO = "video"
MEDIA_AUDIO = "audio"
MEDIA_OTHER = "other"
ALL_MEDIA_TYPES = frozenset({MEDIA_IMAGE, MEDIA_VIDEO, MEDIA_AUDIO, MEDIA_OTHER})

# GenerationRecord has no per-row media-type column of its own (see this
# module's docstring) - these providers are single-medium enough in practice
# that a per-provider default is accurate without inspecting each row's
# metadata_json.
GENERATION_RECORD_PROVIDER_MEDIA_TYPE = {
    "heygen": MEDIA_VIDEO,
    "flow": MEDIA_VIDEO,
    "kling": MEDIA_VIDEO,
    "higgsfield": MEDIA_VIDEO,
    "suno": MEDIA_AUDIO,
    "elevenlabs": MEDIA_AUDIO,
}
# GenerationRecord also carries envato/freepik projections (see those
# providers' normalization.py), but those two providers' OWN richer tables
# (EnvatoGeneration/FreepikGeneration, queried separately below) are the
# source of truth here instead, since only those carry real per-row item
# type/tool fields. Excluding them from the GenerationRecord fetch avoids
# double-counting the same generation from two different tables.
GENERATION_RECORD_EXCLUDED_PROVIDERS = frozenset({"envato", "freepik"})

def _classify_envato_item_type(item_type: Optional[str]) -> str:
    text = (item_type or "").lower()
    if "video" in text:
        return MEDIA_VIDEO
    if "image" in text or "vector" in text:
        return MEDIA_IMAGE
    if "voice" in text or "music" in text or "sound" in text:
        return MEDIA_AUDIO
    return MEDIA_OTHER


def _classify_freepik(tool, tool_name, mode, service, slug) -> str:
    combined = " ".join(filter(None, [tool, tool_name, mode, service, slug])).lower()
    if any(key in combined for key in ("video", "clip", "animate", "motion")):
        return MEDIA_VIDEO
    if any(key in combined for key in ("voice", "speech", "music", "sound", "audio")):
        return MEDIA_AUDIO
    if any(key in combined for key in ("image", "photo", "art", "upscale", "expand", "relight", "style", "background")):
        return MEDIA_IMAGE
    # Freepik's catalog skews overwhelmingly image/photo - an unrecognized
    # tool name is far more likely a new image feature than genuinely "other".
    return MEDIA_IMAGE


@dataclass
class BufferFeedItem:
    id: str
    provider: str
    kind: str  # "generation" | "download"
    media_type: str
    title: str
    asset_url: Optional[str]
    owner_user_id: Optional[int]
    created_at: Optional[datetime]
    # Only meaningful for provider == "self-upload" (the row's real
    # buffer_self_uploads.id, for the self-upload-only rename/tag/download
    # endpoints in routers/buffer_router.py) - every other source leaves
    # this None, since their own capture rows have no such per-item actions
    # from this feed view.
    raw_id: Optional[int] = None
    file_path: Optional[str] = None
    tags: Optional[list] = None
    # Filled in by _resolve_owner_names below, after pagination - every
    # source only carries owner_user_id (a bare FK) on its own row, and
    # resolving every fetched item's name (rather than just the returned
    # page's) would mean N extra User lookups nobody ever sees.
    owner_name: Optional[str] = None
    # Private R2 copy of the asset (admin upload or mirror). Turned into a
    # fresh signed URL for the returned page only, by _resolve_asset_urls -
    # the provider's own URLs (Freepik's CDN especially) are signed and
    # expire, which left Buffer cards blank while the tool's own tab, which
    # already shows the R2 copy, still had the image.
    asset_key: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "rawId": self.raw_id,
            "provider": self.provider,
            "kind": self.kind,
            "mediaType": self.media_type,
            "title": self.title,
            "assetUrl": self.asset_url,
            "filePath": self.file_path,
            "tags": self.tags or [],
            "ownerUserId": self.owner_user_id,
            "ownerName": self.owner_name,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
        }


def _admin_media_key(admin_edit_json) -> Optional[str]:
    media = admin_edit_json.get("media") if isinstance(admin_edit_json, dict) else None
    key = media.get("key") if isinstance(media, dict) else None
    return key or None


def _resolve_asset_urls(items: list[BufferFeedItem]) -> None:
    """Swaps in a fresh signed URL for every item with a private R2 copy.
    Falls back to the provider URL already on the item if signing fails."""
    keyed = [item for item in items if item.asset_key]
    if not keyed or not r2_storage.is_configured():
        return
    client = r2_storage.shared_client()
    for item in keyed:
        try:
            item.asset_url = r2_storage.generate_presigned_url(item.asset_key, client=client, inline=True)
        except Exception:
            pass


def _resolve_owner_names(db: Session, items: list[BufferFeedItem]) -> None:
    """Sets .owner_name on each item in place - one batched User query for
    every distinct owner on the page, instead of a per-item lookup (or,
    worse, leaving the frontend to show the bare ownerUserId as "User #N",
    which is what it fell back to before this existed)."""
    owner_ids = {item.owner_user_id for item in items if item.owner_user_id}
    if not owner_ids:
        return

    names_by_id = {
        user_id: name
        for user_id, name in db.query(User.id, User.name).filter(User.id.in_(owner_ids)).all()
    }
    for item in items:
        if item.owner_user_id:
            item.owner_name = names_by_id.get(item.owner_user_id)

# ── Round 10 (PERF-B6-09): two-phase feed ───────────────────────────────────
# Phase 1 reads only the few small columns every row needs for sorting, the
# media-type chips, the search and the counts (id, created_at, title / type
# columns, tags) from every source - no per-source cap of 300 / 2,000 any
# more, so totals and counts are exact and every item is reachable. Phase 2
# loads the full rows for the ~24 items on the requested page only.
# LIGHT_SCAN_MAX is a safety net per source (far above Buffer's volume); if a
# source ever reaches it, hasMore stays true past the counted total.
LIGHT_SCAN_MAX = 50_000


@dataclass(frozen=True)
class _Source:
    name: str                 # id prefix, e.g. "envato-download"
    model: Any
    light: tuple              # extra small columns for phase 1
    where: Callable           # (model, client_id) -> list of filters
    media: Callable           # (row) -> media type
    title: Callable           # (row) -> display title (also what search matches)
    build: Callable           # (full row, media, title) -> BufferFeedItem
    tags: Callable = lambda row: None
    item_id: Optional[Callable] = None  # (row) -> feed id, default f"{name}-{id}"


def _id_of(source: _Source, row) -> str:
    return source.item_id(row) if source.item_id else f"{source.name}-{row.id}"


def _by_client(model, client_id):
    return [model.linked_client_id == client_id]


def _by_client_not_archived(model, client_id):
    return [model.linked_client_id == client_id, model.archived_at.is_(None)]


def _genrec_provider(row) -> str:
    return (row.provider or "unknown").lower()


SOURCES: tuple[_Source, ...] = (
    _Source(
        "envato-generation", EnvatoGeneration, ("item_type", "title", "prompt"), _by_client_not_archived,
        media=lambda r: _classify_envato_item_type(r.item_type),
        title=lambda r: r.title or r.prompt or "Envato generation",
        build=lambda row, media, title: BufferFeedItem(
            id=f"envato-generation-{row.id}", provider="envato", kind="generation", media_type=media, title=title,
            asset_url=row.thumbnail_url or row.canvas_url or row.fallback_url,
            asset_key=_admin_media_key(row.admin_edit_json), owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        "envato-download", EnvatoDownload, ("item_type", "asset_title"), _by_client,
        media=lambda r: _classify_envato_item_type(r.item_type),
        title=lambda r: r.asset_title or "Envato download",
        build=lambda row, media, title: BufferFeedItem(
            id=f"envato-download-{row.id}", provider="envato", kind="download", media_type=media, title=title,
            asset_url=row.asset_thumbnail_url or row.asset_source_url, asset_key=row.mirrored_asset_key,
            owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        "freepik-generation", FreepikGeneration,
        ("tool", "tool_name", "mode", "service", "slug", "prompt", "input_prompt", "name_field"), _by_client_not_archived,
        media=lambda r: _classify_freepik(r.tool, r.tool_name, r.mode, r.service, r.slug),
        title=lambda r: r.prompt or r.input_prompt or r.name_field or "Freepik generation",
        build=lambda row, media, title: BufferFeedItem(
            id=f"freepik-generation-{row.id}", provider="freepik", kind="generation", media_type=media, title=title,
            asset_url=row.thumbnail_url or row.preview_url or row.large_preview_url,
            asset_key=_admin_media_key(row.admin_edit_json) or row.mirrored_asset_key or row.mirrored_thumbnail_key,
            owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        "freepik-download", FreepikDownload, ("asset_title",), _by_client,
        media=lambda r: MEDIA_IMAGE,
        title=lambda r: r.asset_title or "Freepik download",
        build=lambda row, media, title: BufferFeedItem(
            id=f"freepik-download-{row.id}", provider="freepik", kind="download", media_type=media, title=title,
            asset_url=row.asset_thumbnail_url or row.asset_source_url,
            owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        "generation-record", GenerationRecord, ("provider", "prompt_text"),
        # A card an admin deleted archives its record; keep it out of Buffer too.
        lambda model, client_id: [model.linked_client_id == client_id,
                                  model.provider.notin_(GENERATION_RECORD_EXCLUDED_PROVIDERS),
                                  model.archived_at.is_(None)],
        media=lambda r: GENERATION_RECORD_PROVIDER_MEDIA_TYPE.get(_genrec_provider(r), MEDIA_OTHER),
        title=lambda r: r.prompt_text or f"{_genrec_provider(r).title()} generation",
        build=lambda row, media, title: BufferFeedItem(
            id=f"{_genrec_provider(row)}-generation-{row.id}", provider=_genrec_provider(row), kind="generation",
            media_type=media, title=title, asset_url=row.canonical_asset_url,
            owner_user_id=row.owner_user_id, created_at=row.created_at),
        item_id=lambda r: f"{_genrec_provider(r)}-generation-{r.id}",
    ),
    _Source(
        "epidemicsound-download", EpidemicDownload, ("asset_title",), _by_client,
        media=lambda r: MEDIA_AUDIO,
        title=lambda r: r.asset_title or "Epidemic Sound download",
        build=lambda row, media, title: BufferFeedItem(
            id=f"epidemicsound-download-{row.id}", provider="epidemic-sound", kind="download", media_type=media,
            title=title, asset_url=row.asset_source_url, owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        "epidemicsound-adaptation", EpidemicAdaptation, ("original_track_title", "prompt"), _by_client,
        media=lambda r: MEDIA_AUDIO,
        title=lambda r: r.original_track_title or r.prompt or "Epidemic Sound adaptation",
        build=lambda row, media, title: BufferFeedItem(
            id=f"epidemicsound-adaptation-{row.id}", provider="epidemic-sound", kind="generation", media_type=media,
            title=title, asset_url=row.media_url, owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        "splice-download", SpliceDownload, ("asset_title",), _by_client,
        media=lambda r: MEDIA_AUDIO,
        title=lambda r: r.asset_title or "Splice download",
        build=lambda row, media, title: BufferFeedItem(
            id=f"splice-download-{row.id}", provider="splice", kind="download", media_type=media, title=title,
            asset_url=row.preview_mp3_url or row.asset_source_url, owner_user_id=row.owner_user_id,
            created_at=row.created_at),
    ),
    _Source(
        "grammarly-docs", GrammarlyDocSession, ("doc_title",), _by_client,
        media=lambda r: MEDIA_OTHER,
        title=lambda r: r.doc_title or "Grammarly document",
        build=lambda row, media, title: BufferFeedItem(
            id=f"grammarly-docs-{row.id}", provider="grammarly", kind="generation", media_type=media, title=title,
            asset_url=row.doc_url or row.page_url, owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
    _Source(
        # No linked_client_id filter - see BufferSelfUpload's own docstring for why
        # every row in this table is unconditionally Buffer content.
        "self-upload", BufferSelfUpload, ("media_type", "title", "original_filename", "tags"),
        lambda model, client_id: [],
        media=lambda r: r.media_type or MEDIA_OTHER,
        title=lambda r: r.title or r.original_filename or "Self upload",
        tags=lambda r: [tag.strip() for tag in (r.tags or "").split(",") if tag.strip()],
        build=lambda row, media, title: BufferFeedItem(
            id=f"self-upload-{row.id}", raw_id=row.id, provider="self-upload", kind="upload", media_type=media,
            title=title, asset_url=row.asset_url, file_path=row.file_path,
            tags=[tag.strip() for tag in (row.tags or "").split(",") if tag.strip()],
            owner_user_id=row.owner_user_id, created_at=row.created_at),
    ),
)


@dataclass
class _Entry:
    source: int
    row_id: int
    created_at: Optional[datetime]
    media_type: str
    title: str
    tags: Optional[list]


def _scan_sources(db: Session, client_id: int) -> tuple[list[_Entry], bool]:
    """Phase 1: every Buffer item's light columns. (entries, a source hit LIGHT_SCAN_MAX)."""
    entries: list[_Entry] = []
    capped = False
    for index, source in enumerate(SOURCES):
        model = source.model
        columns = [model.id, model.created_at] + [getattr(model, name) for name in source.light]
        rows = (
            db.query(*columns)
            .filter(*source.where(model, client_id))
            .order_by(model.created_at.desc(), model.id.desc())
            .limit(LIGHT_SCAN_MAX)
            .all()
        )
        capped = capped or len(rows) >= LIGHT_SCAN_MAX
        for row in rows:
            entries.append(_Entry(index, row.id, row.created_at, source.media(row), source.title(row), source.tags(row)))
    return entries, capped


# Round 11 (PERF-R11-B6-06): the light scan of a client, reused for a few seconds. Infinite
# scroll, a chip change and every search keystroke each re-ran all 10 source queries (with
# their prompt texts); now consecutive page requests share one scan. New captured items show
# within BUFFER_FEED_SCAN_CACHE_SECONDS; a self-upload change clears it at once (buffer_router).
SCAN_CACHE_SECONDS = float(os.getenv("BUFFER_FEED_SCAN_CACHE_SECONDS") or 20)
_SCAN_CACHE_MAX_CLIENTS = 32
_scan_cache: dict = {}
_scan_cache_lock = threading.Lock()


def invalidate_scan_cache() -> None:
    with _scan_cache_lock:
        _scan_cache.clear()


def _cached_scan(db: Session, client_id: int) -> tuple[list[_Entry], bool]:
    now = time.monotonic()
    with _scan_cache_lock:
        hit = _scan_cache.get(client_id)
        if hit and now - hit[0] < SCAN_CACHE_SECONDS:
            return hit[1], hit[2]
    entries, capped = _scan_sources(db, client_id)
    with _scan_cache_lock:
        if len(_scan_cache) >= _SCAN_CACHE_MAX_CLIENTS:
            _scan_cache.pop(next(iter(_scan_cache)))
        _scan_cache[client_id] = (now, entries, capped)
    return entries, capped


def _load_page(db: Session, page: list[_Entry]) -> list[BufferFeedItem]:
    """Phase 2: full rows for the page only - one query per source on the page."""
    wanted: dict[int, list[int]] = {}
    for entry in page:
        wanted.setdefault(entry.source, []).append(entry.row_id)
    loaded: dict[tuple[int, int], Any] = {}
    for index, ids in wanted.items():
        model = SOURCES[index].model
        for row in db.query(model).filter(model.id.in_(ids)).all():
            loaded[(index, row.id)] = row
    items = []
    for entry in page:
        row = loaded.get((entry.source, entry.row_id))
        if row is None:  # deleted between the two phases
            continue
        items.append(SOURCES[entry.source].build(row, entry.media_type, entry.title))
    return items


def _fetch_all(db: Session, client_id: int) -> list[BufferFeedItem]:
    """Every Buffer item, fully loaded (newest first) - for callers that need them all."""
    entries, _capped = _scan_sources(db, client_id)
    entries.sort(key=lambda e: (e.created_at or datetime.min, -e.source, e.row_id), reverse=True)
    return _load_page(db, entries)


def get_buffer_feed(
    db: Session,
    *,
    client_id: int,
    media_type: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 24,
    offset: int = 0,
) -> dict:
    """Merged, filtered, paginated Buffer feed, plus per-media-type counts for the
    filter chip badges. Round 10 (PERF-B6-09): counts, total and paging are exact
    across every source (light scan of all items, full rows for the page only)."""
    limit = max(1, int(limit or 24))
    offset = max(0, int(offset or 0))
    entries, capped = _cached_scan(db, client_id)

    counts = {media: 0 for media in ALL_MEDIA_TYPES}
    for entry in entries:
        counts[entry.media_type] = counts.get(entry.media_type, 0) + 1
    counts["all"] = len(entries)

    filtered = list(entries)          # the cached scan is shared - never sorted in place
    if media_type and media_type in ALL_MEDIA_TYPES:
        filtered = [entry for entry in filtered if entry.media_type == media_type]

    normalized_q = (q or "").strip().lower()
    if normalized_q:
        # Title OR tags, substring match (only self-uploads carry tags).
        def _matches_query(entry: _Entry) -> bool:
            if normalized_q in (entry.title or "").lower():
                return True
            return any(normalized_q in (tag or "").lower() for tag in (entry.tags or []))

        filtered = [entry for entry in filtered if _matches_query(entry)]

    # Newest first; ties broken the same way on every request so pages never overlap.
    filtered.sort(key=lambda e: (e.created_at or datetime.min, -e.source, e.row_id), reverse=True)

    total = len(filtered)
    page = _load_page(db, filtered[offset:offset + limit])
    _resolve_owner_names(db, page)
    _resolve_asset_urls(page)
    return {
        "items": [item.to_dict() for item in page],
        "total": total,
        "hasMore": offset + limit < total or (capped and offset + limit >= total and len(page) == limit),
        "counts": counts,
    }
