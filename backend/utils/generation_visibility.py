"""Which part of a generation record's metadata a viewer may see (round 9 SEC-B3-07, round 11
SEC-R11-B3-01).

metadata_json holds client-reported details - the Kling account label (usually the company
login email), duplicate / reassignment notes, raw capture fields. The owner and admins see
all of it; everyone else only the keys the dashboard needs on a shared card. Every endpoint
that returns a GenerationRecord goes through generation_payload, so no listing (collections,
projects, favourites, ungrouped) can hand out the raw metadata of someone else's record.
"""
from __future__ import annotations

from utils.permissions import has_any_role

PUBLIC_METADATA_KEYS = ("adminCredits", "adminVideo", "source")


def can_see_full_metadata(viewer, generation) -> bool:
    if viewer is None:
        return False
    # Owner first: no role lookup needed for the common case.
    if getattr(generation, "owner_user_id", None) is not None and generation.owner_user_id == getattr(viewer, "id", None):
        return True
    return bool(getattr(viewer, "is_admin", False) or has_any_role(viewer, {"admin", "super_admin"}))


def restrict_metadata(payload: dict, viewer, generation) -> dict:
    """payload (a to_dict()) with its metadata cut down to PUBLIC_METADATA_KEYS for other viewers."""
    if not can_see_full_metadata(viewer, generation):
        meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        payload["metadata"] = {k: meta[k] for k in PUBLIC_METADATA_KEYS if k in meta}
    return payload


def generation_payload(generation, viewer) -> dict:
    return restrict_metadata(generation.to_dict(), viewer, generation)
