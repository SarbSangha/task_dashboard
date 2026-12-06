"""Round 10 (SEC-B4-07): what a teammate's capture event may change on a generation
someone ELSE already owns.

On a shared HeyGen / Freepik account every teammate's browser sees everyone's videos in
the account listing, and each sighting is a capture event for that generation. Round 9
stopped those events from re-attributing it (task / client link, account). This covers
the rest of the owner's content:

* the prompt / script text is only filled in when empty, never replaced;
* an output link may be refreshed (signed links expire, and a teammate's listing
  legitimately carries the fresh one) but only to the SAME host as the stored link -
  never re-pointed at another site (which the asset mirror would then download).

Provider state (status, credits, timestamps, duration, ...) still merges as before.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

OWNERSHIP_STATUS_RESOLVED = "resolved"  # the same value in every provider's constants.py


def is_other_owners_row(generation: Any, event: Any, *, is_new: bool) -> bool:
    """True when the stored generation belongs to someone other than this event's user."""
    return (
        not is_new
        and getattr(generation, "ownership_status", None) == OWNERSHIP_STATUS_RESOLVED
        and getattr(generation, "owner_user_id", None) is not None
        and getattr(event, "user_id", None) is not None
        and event.user_id != generation.owner_user_id
    )


def _host(url: Optional[str]) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def may_write(
    generation: Any,
    field_name: str,
    value: Any,
    *,
    other_owners_row: bool,
    prompt_fields: Iterable[str],
    url_fields: Iterable[str],
) -> bool:
    """Whether this field may be written from this event (the caller has already
    decided the value is worth writing, e.g. not None)."""
    if not other_owners_row:
        return True
    current = getattr(generation, field_name, None)
    if field_name in prompt_fields:
        return current in (None, "")
    if field_name in url_fields:
        if current in (None, ""):
            return True
        # Round 11 (SEC-R11-B4-06): the same FILE only - host AND path unchanged, just a fresh
        # signature / query (signed links expire). Comparing the host alone let a teammate
        # re-point the owner's output to another file on the same CDN (then mirrored as theirs).
        return _same_file(current, value)
    return True


def _same_file(current: Any, value: Any) -> bool:
    try:
        a, b = urlsplit(str(current or "")), urlsplit(str(value or ""))
    except ValueError:
        return False
    return bool(a.hostname) and (a.hostname or "").lower() == (b.hostname or "").lower() and a.path == b.path


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def merge_metadata(generation: Any, field_name: str, incoming: Any, *, is_new: bool, other_owners_row: bool,
                   own_rows: str = "merge") -> None:
    """Round 11 (BUG-R11-B4-02): a metadata dict (metadata_json / source_metadata_json) is merged,
    never replaced wholesale from someone else's event: a teammate's snapshot may ADD keys the
    stored dict lacks, but never replace the owner's (prompt, duration...). On the owner's own
    rows `own_rows` decides: "merge" (keys added / updated, nothing erased by a thinner
    snapshot) or "replace" (the provider's original behaviour)."""
    stored = getattr(generation, field_name, None)
    if is_new or not stored:
        if incoming is not None or is_new:
            setattr(generation, field_name, incoming)
        return
    if not incoming or not isinstance(incoming, dict) or not isinstance(stored, dict):
        if incoming and not other_owners_row and own_rows == "replace":
            setattr(generation, field_name, incoming)
        return
    if not other_owners_row and own_rows == "replace":
        setattr(generation, field_name, incoming)
        return
    merged = dict(stored)
    for key, value in incoming.items():
        if other_owners_row and not _empty(merged.get(key)):
            continue
        merged[key] = value
    setattr(generation, field_name, merged)


def guarded_merge(generation: Any, fields: dict, *, is_new: bool, other_owners_row: bool,
                  prompt_fields: Optional[Iterable[str]] = None, url_fields: Optional[Iterable[str]] = None,
                  metadata_fields: Iterable[str] = ("metadata_json", "source_metadata_json"),
                  own_metadata: str = "merge", skip: Iterable[str] = ()) -> None:
    """Round 11 (SEC-R11-B4-01): the field merge every provider normalizer shares. A None never
    overwrites; on someone else's generation prompt fields only fill gaps and URL fields only
    refresh the same file (may_write); metadata dicts are merged (merge_metadata).
    prompt_fields / url_fields default to every field named '*prompt*' / '*_url'."""
    names = set(fields)
    prompts = set(prompt_fields) if prompt_fields is not None else {n for n in names if "prompt" in n}
    urls = set(url_fields) if url_fields is not None else {n for n in names if n.endswith("_url")}
    meta = set(metadata_fields)
    skipped = set(skip)
    for field_name, value in fields.items():
        if field_name in meta or field_name in skipped:
            continue
        if (is_new or value is not None) and may_write(
            generation, field_name, value, other_owners_row=other_owners_row,
            prompt_fields=prompts, url_fields=urls,
        ):
            setattr(generation, field_name, value)
    for field_name in meta:
        if field_name in fields and field_name not in skipped:
            merge_metadata(generation, field_name, fields[field_name], is_new=is_new,
                           other_owners_row=other_owners_row, own_rows=own_metadata)


def apply_attribution(generation: Any, event: Any, *, other_owners_row: bool) -> None:
    """Round 9 / 11 (SEC-B4-07, SEC-R11-B4-01): a teammate's event on someone else's generation may
    refresh provider state, but the account and the task / client link are only filled in when
    empty, never replaced. On the owner's own rows a task / client link is sticky (set only from
    an event that carries one)."""
    generation.tool_id = event.tool_id
    if not other_owners_row or getattr(generation, "credential_id", None) is None:
        generation.credential_id = event.credential_id
    if event.linked_task_id is not None and (not other_owners_row or generation.linked_task_id is None):
        generation.linked_task_id = event.linked_task_id
        generation.linked_task_name = event.linked_task_name
    if event.linked_client_id is not None and (not other_owners_row or generation.linked_client_id is None):
        generation.linked_client_id = event.linked_client_id
        generation.linked_client_name = event.linked_client_name
