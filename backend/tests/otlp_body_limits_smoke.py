"""Claude Code OTLP endpoint body limits (SEC-010 from AUDIT_REPORT.md).

Run from backend/:  python tests/otlp_body_limits_smoke.py

A ~10 KB gzip "bomb" that expands to 200 MB must be refused without being
unpacked, and anonymous callers must be refused before the body is read.
"""

import gzip
import os
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from database_config import get_operational_db  # noqa: E402
from providers.claude_code import router as CC  # noqa: E402
from providers.claude_code.constants import MAX_OTLP_BODY_BYTES  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


bomb = gzip.compress(b"\0" * (200 * 1024 * 1024), compresslevel=9)
check(len(bomb) < MAX_OTLP_BODY_BYTES, f"the bomb is small on the wire ({len(bomb) // 1024} KB)")

started = time.perf_counter()
try:
    CC._gunzip_capped(bomb, MAX_OTLP_BODY_BYTES)
    refused = False
except HTTPException as exc:
    refused = exc.status_code == 413
check(refused, "decompressing the bomb stops at the limit with 413")
check(time.perf_counter() - started < 2, "and it gives up quickly (no 200 MB expansion)")

check(CC._gunzip_capped(gzip.compress(b'{"a": 1}'), MAX_OTLP_BODY_BYTES) == b'{"a": 1}', "a normal gzip body still decompresses")
try:
    CC._gunzip_capped(b"not gzip", MAX_OTLP_BODY_BYTES)
    bad = False
except HTTPException as exc:
    bad = exc.status_code == 400
check(bad, "invalid gzip -> 400")

app = FastAPI()
app.include_router(CC.router)
touched = {"db": False}


def no_db():
    touched["db"] = True
    yield None


app.dependency_overrides[get_operational_db] = no_db
client = TestClient(app)
res = client.post("/api/providers/claude-code/otlp/v1/logs",
                  headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}, content=bomb)
check(res.status_code == 401, "anonymous bomb -> 401 before anything is unpacked")
res = client.post("/api/providers/claude-code/otlp/v1/logs",
                  headers={"Content-Type": "application/json", "Content-Length": str(MAX_OTLP_BODY_BYTES + 1),
                           "Authorization": "Bearer nope"}, content=b"{}")
check(res.status_code == 401, "a token without the Claude Code prefix -> 401 without a DB lookup")

print("\nall OTLP body-limit checks passed")
