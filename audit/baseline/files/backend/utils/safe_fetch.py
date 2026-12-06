"""Server-side download of a URL that came from captured (untrusted) data -
SEC-028 / LEAK-002 in AUDIT_REPORT.md.

The asset mirrors used `http_client.get(url, follow_redirects=True).content`
on URLs taken straight from extension capture payloads:
- SSRF: any host was fetched, including internal / cloud-metadata addresses,
  and the body was stored in R2 and served back - a full read-back.
- Memory: the whole file (videos of hundreds of MB) was held in RAM in the web
  process, with no size cap.

fetch_to_spool():
- http/https only; every hop (redirects are followed manually) must resolve
  to public addresses only (output_media._public_host);
- after connecting, the actual peer IP is checked as well, so a DNS answer
  that changes between the check and the connect (rebinding) is refused
  before any of the body is read;
- Content-Length above max_bytes is refused up front, and the streamed body
  is cut off at max_bytes;
- the body goes to a SpooledTemporaryFile (RAM up to 16 MB, then disk).
"""

import ipaddress
import os
import tempfile
from typing import Tuple
from urllib.parse import urljoin, urlparse

import httpx

from utils.credit_report.output_media import _public_host

MAX_REDIRECTS = 5
SPOOL_IN_MEMORY_BYTES = 16 * 1024 * 1024


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


MIRROR_MAX_BYTES = _int_env("MIRROR_MAX_BYTES", 1024 * 1024 * 1024)


class FetchRefused(Exception):
    """The URL, a redirect target, the connected address or the size is not allowed."""


def _peer_is_public(response: httpx.Response) -> bool:
    stream = response.extensions.get("network_stream")
    if stream is None:
        return True  # transport without peer info (e.g. a test MockTransport)
    try:
        peer = stream.get_extra_info("server_addr")
    except Exception:  # noqa: BLE001 - transport doesn't expose it
        return True
    if not peer:
        return True
    ip = ipaddress.ip_address(peer[0])
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified)


def fetch_to_spool(http_client: httpx.Client, url: str, *, timeout: float, max_bytes: int = None) -> Tuple[object, str, int]:
    """GET `url` safely. Returns (file object positioned at 0, content type,
    size in bytes). The caller must close the file object. Raises FetchRefused
    for a disallowed target/size, httpx errors for network/HTTP failures."""
    limit = int(max_bytes or MIRROR_MAX_BYTES)
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        parsed = urlparse(current)
        if parsed.scheme not in ("http", "https") or not _public_host(current):
            raise FetchRefused(f"host not allowed: {parsed.hostname or current[:60]}")
        with http_client.stream("GET", current, timeout=timeout, follow_redirects=False) as response:
            if not _peer_is_public(response):
                raise FetchRefused("connected address is not public")
            if response.is_redirect and response.headers.get("location"):
                current = urljoin(current, response.headers["location"])
                continue
            if response.status_code >= 400:
                # Callers format errors with exc.response.text; a streamed
                # response can't be read after the stream closes, so attach
                # the first 64 KB of the error page to a plain Response.
                snippet = b""
                for chunk in response.iter_bytes(16 * 1024):
                    snippet += chunk
                    if len(snippet) >= 64 * 1024:
                        break
                failed = httpx.Response(response.status_code, headers=response.headers,
                                        content=snippet[:64 * 1024], request=response.request)
                raise httpx.HTTPStatusError(
                    f"HTTP {response.status_code} for {current[:120]}", request=response.request, response=failed,
                )
            declared = int(response.headers.get("content-length") or 0)
            if declared > limit:
                raise FetchRefused(f"file is {declared} bytes, limit {limit}")
            spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_IN_MEMORY_BYTES)
            total = 0
            try:
                for chunk in response.iter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > limit:
                        raise FetchRefused(f"file exceeds the {limit}-byte limit")
                    spool.write(chunk)
            except BaseException:
                spool.close()
                raise
            spool.seek(0)
            return spool, response.headers.get("content-type", "application/octet-stream"), total
    raise FetchRefused("too many redirects")
