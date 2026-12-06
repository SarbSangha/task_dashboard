"""File storage endpoints (SEC-005, SEC-006, SEC-007 from AUDIT_REPORT.md).

Run from backend/:  python tests/file_access_smoke.py

No real R2: the storage client is a fake. Checks that /upload and the
/api/files/* endpoints refuse anonymous callers, that a logged-in user still
gets files, and that the size / item limits and the safe content type hold.
"""

import io
import os
import sys
import zipfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from routers import upload as U  # noqa: E402
U._require_file_access = lambda *a, **k: None  # round 9 SEC-B1-04: access rules are tested in round9_file_access_smoke
from routers.auth_router import get_current_user  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


class FakeBody(io.BytesIO):
    pass


class FakeR2:
    def __init__(self):
        self.objects = {"a/one.txt": b"hello one", "a/two.txt": b"hello two", "big/video.mp4": b"x" * 10}
        self.sizes = {"big/video.mp4": 10 * 1024 * 1024 * 1024}  # claims 10 GB
        self.reads = []
        self.uploads = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:  # e.g. the thumbnail cache key: not cached yet
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {"ContentLength": self.sizes.get(Key, len(self.objects[Key]))}

    def get_object(self, Bucket, Key):
        self.reads.append(Key)
        data = self.objects[Key]
        return {"Body": FakeBody(data), "ContentLength": self.sizes.get(Key, len(data)), "ContentType": "text/plain"}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://r2.example.test/{Params['Key']}?sig=1"

    def upload_fileobj(self, fileobj, bucket, key, **kwargs):
        self.uploads.append((key, kwargs.get("ExtraArgs", {})))

    def put_object(self, **kwargs):
        self.uploads.append((kwargs.get("Key"), {"ContentType": kwargs.get("ContentType")}))


fake = FakeR2()
U._is_r2_configured = lambda: True
U._build_r2_client = lambda: fake
original_env = U._env
U._env = lambda name, default=None: "bucket" if name == "R2_BUCKET" else original_env(name, default)

app = FastAPI()
app.include_router(U.router)
anon = TestClient(app)

# ---- anonymous callers are refused -------------------------------------
for url in ("/api/files/open?path=a/one.txt", "/api/files/thumbnail?path=big/video.mp4",
            "/api/files/download?path=a/one.txt", "/api/files/download-folder?path=a/one.txt"):
    r = anon.get(url, follow_redirects=False)
    check(r.status_code == 401, f"anonymous GET {url.split('?')[0]} -> 401 (was: file served)")
r = anon.post("/upload", files={"files": ("x.txt", b"data", "text/plain")})
check(r.status_code == 401 and not fake.uploads, "anonymous POST /upload -> 401, nothing stored")
check(not fake.reads, "no object was read for anonymous callers")

# ---- logged-in user still works ----------------------------------------
app.dependency_overrides[get_current_user] = lambda: object()
user = TestClient(app)
r = user.get("/api/files/open?path=a/one.txt", follow_redirects=False)
check(r.status_code == 307 and "r2.example.test/a/one.txt" in r.headers["location"], "logged-in open -> signed redirect")
r = user.get("/api/files/download?path=a/one.txt&filename=one.txt")
check(r.status_code == 200 and r.content == b"hello one", "logged-in download streams the file")

r = user.get("/api/files/download-folder?name=docs&path=a/one.txt&path=a/two.txt")
names = zipfile.ZipFile(io.BytesIO(r.content)).namelist() if r.status_code == 200 else []
check(r.status_code == 200 and sorted(names) == ["one.txt", "two.txt"], "folder zip contains both files")
zf = zipfile.ZipFile(io.BytesIO(r.content))
check(zf.read("one.txt") == b"hello one", "folder zip content is intact")

# ---- limits ---------------------------------------------------------------
fake.reads.clear()
r = user.get("/api/files/thumbnail?path=big/video.mp4")
check(r.status_code == 413 and "big/video.mp4" not in fake.reads, "thumbnail of a huge object -> 413 before reading it")

U.FOLDER_ZIP_MAX_ITEMS = 1
r = user.get("/api/files/download-folder?path=a/one.txt&path=a/two.txt")
check(r.status_code == 413, "folder over the item limit -> 413")
U.FOLDER_ZIP_MAX_ITEMS = 500
U.FOLDER_ZIP_MAX_BYTES = 12
r = user.get("/api/files/download-folder?path=a/one.txt&path=a/two.txt")
check(r.status_code == 413, "folder over the byte limit -> 413")
U.FOLDER_ZIP_MAX_BYTES = 2 * 1024 * 1024 * 1024

U.UPLOAD_MAX_BYTES = 5
r = user.post("/upload", files={"files": ("big.bin", b"0123456789", "application/octet-stream")})
check(r.status_code == 413, "upload over UPLOAD_MAX_BYTES -> 413")
U.UPLOAD_MAX_BYTES = 200 * 1024 * 1024

check(U._safe_stored_content_type("text/html; charset=utf-8") == "application/octet-stream", "HTML is stored as a download")
check(U._safe_stored_content_type("image/svg+xml") == "application/octet-stream", "SVG is stored as a download")
check(U._safe_stored_content_type("image/png") == "image/png", "normal images keep their type")

print("\nall file access checks passed")
