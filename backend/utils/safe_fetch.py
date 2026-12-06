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
import time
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


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def ip_is_public(value: str) -> bool:
    """Round 9 (SEC-B6-23): allow-list, not a deny-list of flags - 100.64.0.0/10
    (carrier NAT), 192.0.0.0/24 and friends are neither private nor reserved in
    ipaddress but are not reachable public hosts either. IPv4-mapped / NAT64 IPv6
    forms are unwrapped first. Shared by the mirrors and the Credit Report media."""
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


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
    return ip_is_public(peer[0])


def _fetch_deadline_seconds() -> float:
    try:
        return max(10.0, float(os.getenv("MIRROR_FETCH_DEADLINE_SECONDS") or 300))
    except ValueError:
        return 300.0


def fetch_to_spool(http_client: httpx.Client, url: str, *, timeout: float, max_bytes: int = None) -> Tuple[object, str, int]:
    """GET `url` safely. Returns (file object positioned at 0, content type,
    size in bytes). The caller must close the file object. Raises FetchRefused
    for a disallowed target/size, httpx errors for network/HTTP failures."""
    limit = int(max_bytes or MIRROR_MAX_BYTES)
    # Round 9 (REL-B6-03): an overall deadline. `timeout` is per network read, so
    # a server dripping a byte every few seconds pinned a mirror thread for hours
    # (and, with no_overlap, held up the next sweeps). ReadTimeout = transient.
    deadline = time.monotonic() + _fetch_deadline_seconds()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout(f"download deadline passed for {current[:120]}")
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
                # Round 9 (REL-B4-06): RAW bytes - decoding the first 64 KB of a
                # gzip/br error page raised DecodingError and hid the HTTP status
                # (so a 5xx looked like a broken file). The snippet is stored
                # without the content-encoding header.
                snippet = b""
                try:
                    for chunk in response.iter_raw(16 * 1024):
                        snippet += chunk
                        if len(snippet) >= 64 * 1024:
                            break
                    raw_bytes = True
                except httpx.StreamConsumed:  # already read (e.g. a buffered response): decoded content
                    snippet, raw_bytes = (response.content or b"")[:64 * 1024], False
                drop = ("content-length", "transfer-encoding") + (() if raw_bytes else ("content-encoding",))
                plain_headers = {k: v for k, v in response.headers.items() if k.lower() not in drop}
                if raw_bytes:
                    plain_headers.pop("content-encoding", None)
                    plain_headers.pop("Content-Encoding", None)
                failed = httpx.Response(response.status_code, headers=plain_headers,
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
                # No chunk_size: pieces are yielded as they arrive, so the deadline is
                # checked even when a server drips far less than 1 MB.
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise FetchRefused(f"file exceeds the {limit}-byte limit")
                    if time.monotonic() > deadline:
                        raise httpx.ReadTimeout(f"download deadline passed after {total} bytes")
                    spool.write(chunk)
            except BaseException:
                spool.close()
                raise
            spool.seek(0)
            return spool, response.headers.get("content-type", "application/octet-stream"), total
    raise FetchRefused("too many redirects")
