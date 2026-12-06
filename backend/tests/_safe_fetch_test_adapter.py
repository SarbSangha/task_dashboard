"""Lets the asset-mirror smoke tests' fake httpx clients (which only had
.get()) drive utils/safe_fetch.fetch_to_spool, now that the mirrors stream
downloads (SEC-028 / LEAK-002). Test fixtures use made-up CDN hostnames, so
the public-DNS check is replaced by "allowed" here; tests/round3_fixes_smoke.py
covers the real refusal of private / internal addresses."""

from contextlib import contextmanager

from utils import r2_storage, safe_fetch


class _StreamedFake:
    def __init__(self, outcome):
        self._content = getattr(outcome, "content", b"") or b""
        self.headers = dict(getattr(outcome, "headers", {}) or {})
        self.headers.setdefault("content-length", str(len(self._content)))
        self.status_code = 200
        self.is_redirect = False
        self.extensions = {}
        self.request = None

    def iter_bytes(self, chunk_size=65536):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i:i + chunk_size]


def install(fake_client_cls) -> None:
    @contextmanager
    def stream(self, method, url, timeout=None, follow_redirects=False):  # noqa: ARG001
        outcome = self.get(url, timeout=timeout)
        outcome.raise_for_status()  # keeps each test's own error behaviour
        yield _StreamedFake(outcome)

    fake_client_cls.stream = stream
    safe_fetch._public_host = lambda url: True
    r2_storage.put_fileobj = lambda key, fileobj, *, content_type="application/octet-stream", client=None: \
        r2_storage.put_object(key, fileobj.read(), content_type=content_type, client=client)
