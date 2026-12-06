"""URL scheme checks for links that end up as <a href>, window.location or an
iframe src in the dashboard (SEC-015 / SEC-029 in AUDIT_REPORT.md).

Two strengths:
- has_script_scheme(): True for javascript:, vbscript: and data: links (after
  the same whitespace/control-character clean-up a browser does). Use it for
  links people type into tasks and chats: plain "www.site.com/x" or relative
  values keep working, only executable schemes are refused.
- safe_web_url(): returns the value only if it is an http(s) URL, else None.
  Use it for URLs that must be real web addresses (captured output links).
"""

import re
from typing import Optional
from urllib.parse import urlsplit

_SCRIPT_SCHEMES = {"javascript", "vbscript", "data"}
# Browsers drop ASCII tab/newline anywhere in a URL and C0 controls/space at the ends.
_INNER_STRIP = re.compile(r"[\t\n\r]")


def _browser_clean(value) -> str:
    text = _INNER_STRIP.sub("", str(value or ""))
    return text.strip("".join(chr(c) for c in range(0x21)))


def _scheme(value) -> str:
    cleaned = _browser_clean(value)
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*):", cleaned)
    return match.group(1).lower() if match else ""


def has_script_scheme(value) -> bool:
    return _scheme(value) in _SCRIPT_SCHEMES


def safe_web_url(value) -> Optional[str]:
    text = str(value or "").strip()
    if not text or _scheme(text) not in {"http", "https"}:
        return None
    try:
        if not urlsplit(_browser_clean(text)).netloc:
            return None
    except ValueError:
        return None
    return text


def strip_script_url(value):
    """None for an executable-scheme link, the value unchanged otherwise."""
    return None if has_script_scheme(value) else value


_LINK_LIST_FIELDS = ("links", "result_links")
_ATTACHMENT_LIST_FIELDS = ("attachments", "result_attachments")
SCRIPT_LINK_ERROR = "Links must be web addresses (http:// or https://)."


def _find_script_link(model) -> Optional[str]:
    for name in _LINK_LIST_FIELDS:
        for value in getattr(model, name, None) or []:
            if has_script_scheme(value):
                return name
    for name in _ATTACHMENT_LIST_FIELDS:
        for item in getattr(model, name, None) or []:
            if isinstance(item, dict) and any(has_script_scheme(item.get(k)) for k in ("url", "href", "link")):
                return name
    return None


try:  # pydantic v2
    from pydantic import BaseModel as _PydanticBase, model_validator

    class SafeLinksModel(_PydanticBase):
        """Base for request bodies that carry links or attachments: any
        javascript:/data:/vbscript: value in links, result_links, attachments
        or result_attachments is a 422, for every route that uses the model
        (SEC-015 / FIX2-03). New payload models with links should inherit it."""

        @model_validator(mode="after")
        def _no_script_links(self):
            field = _find_script_link(self)
            if field:
                raise ValueError(f"{field}: {SCRIPT_LINK_ERROR}")
            return self
except ImportError:  # pragma: no cover
    SafeLinksModel = None


def install_url_column_guard() -> None:
    """Before every flush, clear any javascript:/data:/vbscript: value from a
    string column whose name ends in "_url" on any model (captured provider
    URLs: media_url, canonical_asset_url, conversation_url, share_url, ...).
    One guard instead of patching every provider's normalization (FIX2-02).
    Idempotent."""
    global _GUARD_INSTALLED
    if _GUARD_INSTALLED:
        return
    from sqlalchemy import event, inspect as sa_inspect
    from sqlalchemy.orm import Session

    def _scrub(session, _flush_context, _instances):
        for obj in list(session.new) + list(session.dirty):
            try:
                columns = sa_inspect(obj).mapper.column_attrs
            except Exception:  # noqa: BLE001 - not a mapped object
                continue
            for attr in columns:
                if not attr.key.endswith("_url"):
                    continue
                value = getattr(obj, attr.key, None)
                if isinstance(value, str) and has_script_scheme(value):
                    # NOT NULL columns get "" (a None would fail the whole write).
                    nullable = all(getattr(col, "nullable", True) for col in attr.columns)
                    setattr(obj, attr.key, None if nullable else "")

    event.listen(Session, "before_flush", _scrub)
    _GUARD_INSTALLED = True


_GUARD_INSTALLED = False


# The extension stores captured media (e.g. Kling MediaSource videos) through
# POST /upload with relative path "tool-captures/<tool>", so the object key is
# task-attachments/<timestamp_ms>/tool-captures/... and the record keeps our
# own "/api/files/open?path=<key>" link. That link needs a login, so the server
# must never fetch it over HTTP (no session) - it signs the key directly.
_CAPTURE_KEY = re.compile(r"^task-attachments/\d+/tool-captures/[^?#\\]+$")
_FILE_PROXY_PATHS = ("/api/files/open", "/api/files/download")


def own_capture_key(value) -> Optional[str]:
    """The R2 key behind one of our own /api/files/open|download links, but only
    for extension tool captures (never an arbitrary key), else None."""
    from urllib.parse import parse_qs

    text = _browser_clean(value)
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("", "http", "https") or parts.path.rstrip("/") not in _FILE_PROXY_PATHS:
        return None
    key = (parse_qs(parts.query).get("path") or [""])[0].replace("\\", "/").lstrip("/")
    if not key or ".." in key.split("/") or not _CAPTURE_KEY.match(key):
        return None
    return key


def sign_own_capture_link(value) -> Optional[str]:
    """A fresh signed R2 URL for our own capture link, or None if `value` isn't
    one (or R2 is not configured)."""
    key = own_capture_key(value)
    if not key:
        return None
    try:
        from utils import r2_storage

        if r2_storage.is_configured():
            return r2_storage.generate_presigned_url(key)
    except Exception:  # noqa: BLE001 - caller falls back to its normal handling
        return None
    return None


# ---- SEC-046 (round 10): redirect-through for external file links -------------------------

def _leaving_page_html(url: str) -> str:
    import html as _html

    host = _html.escape(urlsplit(url).hostname or "")
    href = _html.escape(url, quote=True)
    return (
        "<!doctype html><meta charset=utf-8><meta name=referrer content=no-referrer>"
        "<title>Open link</title><body style=\"font-family:system-ui;max-width:40rem;margin:4rem auto;padding:0 1rem\">"
        f"<p>This link goes to <b>{host}</b>, outside RMW.</p>"
        f"<p><a href=\"{href}\" rel=\"noopener noreferrer\">Continue to {host}</a></p></body>"
    )


def external_redirect(request, url: str, *, allow_subresource: bool = False):
    """Redirect to an external http(s) URL taken from a query parameter, without being
    an open redirect.

    Navigations started on our own pages (Sec-Fetch-Site same-origin / same-site, or a
    same-host Referer on browsers without fetch metadata) go straight through - the
    dashboard's own "open file" links are unchanged. A navigation from anywhere else
    (an email, another site) gets a page naming the destination host instead of a silent
    307, so /api/files/open?url=https://evil can't be used as a trusted-looking phishing
    link. allow_subresource: <img>/<video> loads (thumbnails) may always redirect - they
    can't navigate the user anywhere.
    """
    from fastapi.responses import HTMLResponse, RedirectResponse

    headers = request.headers
    site = (headers.get("sec-fetch-site") or "").lower()
    dest = (headers.get("sec-fetch-dest") or "").lower()
    if allow_subresource and dest and dest not in ("document", "iframe", "frame", "embed", "object"):
        return RedirectResponse(url=url, status_code=307)
    if site in ("same-origin", "same-site"):
        return RedirectResponse(url=url, status_code=307)
    if not site:
        referer_host = (urlsplit(headers.get("referer") or "").hostname or "").lower()
        own_host = (request.url.hostname or "").lower()
        if referer_host and own_host and referer_host == own_host:
            return RedirectResponse(url=url, status_code=307)
    return HTMLResponse(
        _leaving_page_html(url),
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"},
    )
