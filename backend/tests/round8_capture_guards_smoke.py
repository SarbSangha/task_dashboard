"""Round 8 - server protection next to the capture code (SEC-026, CHK-005, REL-005).

The capture code itself is not changed; this proves the new guards
(utils/capture_guard.py, services/job_lease.py no_overlap) refuse only what
they should and never get in the way of a real capture.
    cd backend && venv/Scripts/python.exe tests/round8_capture_guards_smoke.py
"""
import asyncio
import math
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT = BACKEND_DIR.parent
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from utils import capture_guard as G  # noqa: E402

MB = 1024 * 1024


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


def chunks(total, size=MB):
    sent = 0
    while sent < total:
        n = min(size, total - sent)
        sent += n
        yield b"x" * n


# ======================= SEC-026: body size limits ===============================================
calls = []


class Batch(BaseModel):
    events: list[dict]


def make_app():
    app = FastAPI()

    @app.post("/api/providers/envato/capture/events")
    def events(payload: Batch):
        calls.append(("events", len(payload.events)))
        return {"success": True, "results": [{"client_event_id": e.get("id"), "status": "created"} for e in payload.events]}

    @app.post("/api/providers/envato/capture/raw")
    async def raw(request: Request):
        body = await request.body()
        calls.append(("raw", len(body)))
        return {"success": True, "size": len(body)}

    @app.post("/api/providers/claude-code/otlp/v1/logs")
    async def otlp(request: Request):
        body = await request.body()
        calls.append(("otlp", len(body)))
        return {"success": True}

    @app.post("/api/tasks/demo")
    async def not_capture(request: Request):
        body = await request.body()
        calls.append(("tasks", len(body)))
        return {"success": True}

    app.add_middleware(G.CaptureRequestGuard)
    return app


client = TestClient(make_app())
batch = {"events": [{"id": f"evt-{i}", "event_type": "generate", "payload": {"prompt": "p" * 2000}} for i in range(200)]}
r = client.post("/api/providers/envato/capture/events", json=batch)
check(r.status_code == 200 and calls[-1] == ("events", 200) and len(r.json()["results"]) == 200,
      "a normal 200-event capture batch goes through untouched")

os.environ["CAPTURE_MAX_BODY_MB"] = "8"
calls.clear()
r = client.post("/api/providers/envato/capture/raw", content=b"x" * (9 * MB))
check(r.status_code == 413 and not calls, "a body over the limit (Content-Length) gets 413 before the handler runs")
r = client.post("/api/providers/envato/capture/raw", content=chunks(9 * MB))
check(r.status_code == 413 and not calls, "a chunked body over the limit is stopped while streaming (413)")
r = client.post("/api/providers/envato/capture/events", content=chunks(9 * MB),
                headers={"content-type": "application/json"})
check(r.status_code == 413 and not calls, "... also for a route with a pydantic body (no 400, no handler run)")
r = client.post("/api/providers/envato/capture/raw", content=chunks(7 * MB))
check(r.status_code == 200 and calls[-1] == ("raw", 7 * MB), "a chunked body under the limit arrives complete")
calls.clear()
r = client.post("/api/providers/claude-code/otlp/v1/logs", content=b"x" * (9 * MB))
check(r.status_code == 200 and calls == [("otlp", 9 * MB)], "Claude Code OTLP is left to its own limit (SEC-010)")
r = client.post("/api/tasks/demo", content=b"x" * (9 * MB))
check(r.status_code == 200, "non-capture routes are not affected")
os.environ["CAPTURE_GUARD_DISABLED"] = "true"
r = client.post("/api/providers/envato/capture/raw", content=b"x" * (9 * MB))
check(r.status_code == 200, "CAPTURE_GUARD_DISABLED=true switches the guard off")
del os.environ["CAPTURE_GUARD_DISABLED"]
del os.environ["CAPTURE_MAX_BODY_MB"]
check(G.body_limit_for("/api/providers/freepik/capture/events") == 64 * MB, "default limit for event batches is 64 MB")

# Every limit stays above what the route itself already accepts (so nothing accepted today is refused).
from providers.chatgpt import attachments as chatgpt_att, media as chatgpt_media  # noqa: E402
from providers.claude import attachments as claude_att  # noqa: E402
from providers.cursor import constants as cursor_c  # noqa: E402
from providers.elevenlabs import router as elevenlabs_r  # noqa: E402
from providers.envato import router as envato_r  # noqa: E402
from providers.epidemicsound import router as epidemic_r  # noqa: E402
from providers.flow import asset_upload as flow_up  # noqa: E402
from providers.splice import router as splice_r  # noqa: E402
from providers.suno import router as suno_r  # noqa: E402
from routers import provider_card_admin_router as card_admin  # noqa: E402


def b64(n):
    return math.ceil(n / 3) * 4


ENVELOPE = 1 * MB  # room for the other JSON fields / multipart headers
expected = {
    "/api/providers/envato/capture/download-media": b64(envato_r.MAX_DOWNLOAD_MEDIA_BYTES),
    "/api/providers/epidemicsound/capture/download-media": b64(epidemic_r.MAX_DOWNLOAD_MEDIA_BYTES),
    "/api/providers/epidemicsound/capture/adaptation-media": b64(epidemic_r.MAX_ADAPTATION_MEDIA_BYTES),
    "/api/providers/splice/capture/download-media": b64(splice_r.MAX_DOWNLOAD_MEDIA_BYTES),
    "/api/providers/elevenlabs/capture/audio": b64(elevenlabs_r.MAX_AUDIO_BYTES),
    "/api/providers/suno/capture/audio": b64(suno_r.MAX_AUDIO_BYTES),
    "/api/providers/chatgpt/capture/media": b64(chatgpt_media.MAX_MEDIA_BYTES),
    "/api/providers/chatgpt/capture/attachments": b64(chatgpt_att.MAX_ATTACHMENT_BYTES),
    "/api/providers/claude/capture/attachments": b64(claude_att.MAX_ATTACHMENT_BYTES),
    "/api/providers/flow/capture/assets/abc123": flow_up.MAX_UPLOAD_BYTES,
    "/api/providers/kling/generations/42/media": card_admin.ADMIN_MEDIA_MAX_BYTES,
    "/api/providers/cursor/usage/upload": cursor_c.MAX_CSV_BYTES,
}
for path, accepted in expected.items():
    limit = G.body_limit_for(path)
    check(limit >= accepted + ENVELOPE, f"{path}: limit {limit // MB} MB > largest accepted body {accepted / MB:.1f} MB")

# Every real write route under /api/providers is covered, and none gets less than its accepted size.
import main  # noqa: E402

paths = main.app.openapi()["paths"]
provider_writes = sorted(p for p, ops in paths.items() if p.startswith("/api/providers/")
                         and any(m in ops for m in ("post", "put", "patch")))
check(len(provider_writes) >= 45, f"{len(provider_writes)} capture write routes found in the real app")
for p in provider_writes:
    concrete = re.sub(r"\{[^}]+\}", "x1", p)
    check(G.body_limit_for(concrete) >= 24 * MB or G.EXCLUDED.match(concrete), f"{p} limit {G.body_limit_for(concrete) // MB} MB")
check(sum(1 for p in provider_writes if G.INGEST.match(p)) == 13, "13 provider capture/events batch routes are concurrency-gated")

names = [m.cls.__name__ for m in main.app.user_middleware]
check("CaptureRequestGuard" in names and names.index("CaptureRequestGuard") > names.index("CORSMiddleware"),
      "main.py: the guard sits inside CORS (its 413/503 answers carry CORS headers)")
origin = next(iter(main._allowed_origins()), None)
os.environ["CAPTURE_MAX_BODY_MB"] = "8"
real = TestClient(main.app)
r = real.post("/api/providers/envato/capture/events", content=chunks(9 * MB),
              headers={"content-type": "application/json", **({"origin": origin} if origin else {})})
check(r.status_code == 413, "the real app refuses an oversized capture body with 413")
if origin:
    check(r.headers.get("access-control-allow-origin") == origin, "... with the CORS header the extension needs")
del os.environ["CAPTURE_MAX_BODY_MB"]

# ======================= CHK-005: capture ingest concurrency ======================================
state = {"now": 0, "peak": 0}
lock = threading.Lock()


def gated_app(handler_seconds):
    app = FastAPI()

    @app.post("/api/providers/freepik/capture/events")
    def events(payload: Batch):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(handler_seconds)
        with lock:
            state["now"] -= 1
        return {"success": True, "results": []}

    @app.post("/api/providers/freepik/capture/health")
    def health():
        return {"success": True}

    app.add_middleware(G.CaptureRequestGuard)
    return app


async def burst(app, n, extra=()):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as ac:
        reqs = [ac.post("/api/providers/freepik/capture/events", json={"events": [{"id": i}]}) for i in range(n)]
        reqs += [ac.post(p) for p in extra]
        return await asyncio.gather(*reqs)


os.environ["CAPTURE_INGEST_MAX_CONCURRENT"] = "2"
os.environ["CAPTURE_INGEST_QUEUE_SECONDS"] = "5"
state.update(now=0, peak=0)
results = asyncio.run(burst(gated_app(0.3), 6))
check(all(r.status_code == 200 for r in results), "6 batches at once with 2 slots: all are processed (they queue)")
check(state["peak"] == 2, f"... but never more than 2 at the same time (peak {state['peak']})")

os.environ["CAPTURE_INGEST_QUEUE_SECONDS"] = "1"
state.update(now=0, peak=0)
results = asyncio.run(burst(gated_app(2.5), 4, extra=["/api/providers/freepik/capture/health"]))
codes = [r.status_code for r in results[:4]]
busy = [r for r in results[:4] if r.status_code == 503]
check(codes.count(200) == 2 and len(busy) == 2, f"batches that wait too long get 503 (codes {codes})")
check(all(r.headers.get("retry-after") == "5" and r.json()["success"] is False for r in busy),
      "... with Retry-After and a JSON body")
check(results[4].status_code == 200, "other capture calls (health) are not gated")
del os.environ["CAPTURE_INGEST_MAX_CONCURRENT"], os.environ["CAPTURE_INGEST_QUEUE_SECONDS"]

# A 503 must never lose events: every extension capture queue keeps a failed batch and retries it.
for folder in ("tool-hub-autologin", "tool-hub-autologin-updater-test"):
    ext = ROOT / "browser-extension" / folder
    if not ext.exists():
        continue
    senders = [f for f in sorted(ext.glob("background-*-capture.js"))
               if "/capture/events" in f.read_text(encoding="utf-8", errors="replace")]
    for f in senders:
        src = f.read_text(encoding="utf-8", errors="replace")
        check(re.search(r"nextAttemptAt:\s*now \+", src) and "!response.ok" in src,
              f"{folder}/{f.name}: a failed batch (any status, incl. 503) stays queued and is retried")

# ======================= REL-005: mirror sweeps never overlap =====================================
from models_new import BackgroundJobLease  # noqa: E402
from services import job_lease  # noqa: E402

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
BackgroundJobLease.__table__.create(bind=engine)
job_lease.OperationalSessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
release = threading.Event()
started = threading.Event()
runs = []


@job_lease.singleton_job("mirror-demo", ttl_seconds=60, skipped={}, no_overlap=True)
def mirror_cycle():
    runs.append(1)
    started.set()
    release.wait(10)
    return {"scanned": 1}


first = threading.Thread(target=mirror_cycle)
first.start()
started.wait(5)
with job_lease.OperationalSessionLocal() as s:
    before = s.get(BackgroundJobLease, "mirror-demo").lease_until
time.sleep(0.05)
check(mirror_cycle() == {} and len(runs) == 1, "a new cycle while the timed-out one still runs is skipped (no second copy)")
with job_lease.OperationalSessionLocal() as s:
    row = s.get(BackgroundJobLease, "mirror-demo")
    check(row.owner == job_lease.OWNER and row.lease_until > before,
          "... and this worker keeps the lease, so another worker does not start one either")
release.set()
first.join(5)
check(mirror_cycle() == {"scanned": 1} and len(runs) == 2, "once the old run ends, the next cycle runs normally")

job_lease._RUNNING["mirror-demo"] = time.monotonic() - 61  # pretend a run has been stuck for > ttl
with job_lease.OperationalSessionLocal() as s:
    s.get(BackgroundJobLease, "mirror-demo").lease_until = datetime.utcnow() - timedelta(seconds=1)
    s.commit()
check(mirror_cycle() == {} and len(runs) == 2, "a stuck run (> ttl) still blocks a second copy here")
with job_lease.OperationalSessionLocal() as s:
    check(s.get(BackgroundJobLease, "mirror-demo").lease_until < datetime.utcnow(),
          "... but the lease is no longer renewed, so another worker can take the job over")
job_lease._RUNNING.clear()


@job_lease.singleton_job("plain-demo", ttl_seconds=60, skipped=0)
def plain():
    return 1


check(plain() == 1 and plain.no_overlap is False, "jobs without no_overlap behave exactly as before")
for fn in ("_run_freepik_asset_mirror_cycle", "_run_flow_asset_mirror_cycle", "_run_heygen_asset_mirror_cycle",
           "_run_elevenlabs_asset_mirror_cycle", "_run_elevenlabs_content_mirror_cycle"):
    check(getattr(main, fn).no_overlap is True, f"main.{fn} never overlaps")
# Round 9 (REL-B4-10 / REL-B2-04): these background cycles now never overlap either.
for fn in ("_run_report_schedule_cycle", "_run_notification_outbox_cycle", "_run_sheets_poll_cycle",
           "_run_telegram_alerts_cycle"):
    check(getattr(main, fn).no_overlap is True, f"main.{fn} never overlaps (round 9)")

print("\nall round 8 checks passed")
