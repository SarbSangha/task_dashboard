"""Load check: 100 users hitting the realtime socket, /auth/me and /ws/ticket at once.
Read-only against the local backend (local Supabase TEST database). Never prints tokens.
Run from backend/:  venv_old_office_pc/Scripts/python.exe <this> [users] [tabs]"""
import asyncio, os, sys, time, statistics
sys.path.insert(0, os.getcwd())
from dotenv import load_dotenv
load_dotenv(".env")
import httpx, websockets
from auth import create_session_token, create_session_fingerprint
from database_config import OperationalSessionLocal
from models_new import User

BASE = "http://127.0.0.1:8000"
WS = "ws://127.0.0.1:8000/api/tasks/ws/notifications"
UA = "rmw-load-check/1.0"
USERS = int(sys.argv[1]) if len(sys.argv) > 1 else 100
TABS = int(sys.argv[2]) if len(sys.argv) > 2 else 2

db = OperationalSessionLocal()
ids = [r[0] for r in db.query(User.id).filter(User.is_active == True, User.is_deleted == False).order_by(User.id).limit(USERS).all()]
db.close()
real = len(ids)
ids = [ids[i % real] for i in range(USERS)]  # fewer real users than USERS -> reuse (still <= 20 tabs each)
fp = create_session_fingerprint(UA)
tokens = [create_session_token(uid, fp) for uid in ids]
print(f"{real} real active users, simulating {USERS} users x {TABS} tabs")

def pct(xs, p):
    xs = sorted(xs); return round(xs[min(len(xs) - 1, int(len(xs) * p))] * 1000) if xs else None

def summary(name, results):
    codes = {}
    for code, _ in results: codes[code] = codes.get(code, 0) + 1
    lat = [t for _, t in results]
    print(f"{name}: {codes}  p50={pct(lat, .5)}ms p95={pct(lat, .95)}ms max={pct(lat, 1.0)}ms")

async def open_socket(protocols):
    t0 = time.perf_counter()
    try:
        ws = await websockets.connect(WS, subprotocols=protocols, user_agent_header=UA, open_timeout=30)
        # the server accepts and THEN may close (1013 busy / 4401 refused): wait briefly for that
        try:
            await asyncio.wait_for(ws.recv(), timeout=1.5)
        except asyncio.TimeoutError:
            pass
        except websockets.ConnectionClosed as exc:
            return (f"closed {exc.rcvd.code if exc.rcvd else '?'}", time.perf_counter() - t0), None
        return ("open", time.perf_counter() - t0), ws
    except Exception as exc:  # noqa: BLE001
        return (f"error {type(exc).__name__}", time.perf_counter() - t0), None

async def get(client, path, token):
    t0 = time.perf_counter()
    try:
        r = await client.get(BASE + path, headers={"X-Session-Id": token, "User-Agent": UA})
        return (r.status_code, time.perf_counter() - t0), (r.json().get("ticket") if path.endswith("ticket") and r.status_code == 200 else None)
    except Exception as exc:  # noqa: BLE001
        return (f"error {type(exc).__name__}", time.perf_counter() - t0), None

async def main():
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=0)
    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        # baseline
        base, _ = await get(client, "/api/auth/me", tokens[0])
        print(f"baseline /auth/me: {base[0]} {round(base[1]*1000)}ms")

        # A: every tab of every user reconnects at the same instant (server restart)
        t0 = time.perf_counter()
        res = await asyncio.gather(*[open_socket(["rmw-session", f"rmw-token.{tok}"]) for tok in tokens for _ in range(TABS)])
        summary(f"A  {len(res)} sockets connecting at once", [r for r, _ in res])
        print(f"   all answered in {round((time.perf_counter()-t0)*1000)}ms")
        sockets = [ws for _, ws in res if ws]

        # B: while those are open, every user fires /auth/me + /ws/ticket at the same instant
        probe_task = asyncio.create_task(asyncio.sleep(0))
        t0 = time.perf_counter()
        me_and_ticket = await asyncio.gather(*[get(client, "/api/auth/me", tok) for tok in tokens],
                                             *[get(client, "/api/tasks/ws/ticket", tok) for tok in tokens])
        summary(f"B1 {USERS} x /auth/me at once", [r for r, _ in me_and_ticket[:USERS]])
        summary(f"B2 {USERS} x /ws/ticket at once", [r for r, _ in me_and_ticket[USERS:]])
        print(f"   all answered in {round((time.perf_counter()-t0)*1000)}ms")
        tickets = [t for _, t in me_and_ticket[USERS:] if t]

        # C: every user's cookie-only tab connects with its ticket at once
        res_c = await asyncio.gather(*[open_socket(["rmw-session", f"rmw-ticket.{t}"]) for t in tickets])
        summary(f"C  {len(res_c)} ticket sockets at once", [r for r, _ in res_c])
        sockets += [ws for _, ws in res_c if ws]

        # D: is the server still responsive with everything open?
        after, _ = await get(client, "/api/auth/me", tokens[0])
        print(f"D  /auth/me with {len(sockets)} sockets open: {after[0]} {round(after[1]*1000)}ms")

        # E: hold 30 s - sockets must stay open (server pongs every 25 s)
        await asyncio.sleep(30)
        alive = sum(1 for ws in sockets if ws.state.name == "OPEN")
        print(f"E  after 30 s: {alive}/{len(sockets)} sockets still open")
        await asyncio.gather(*[ws.close() for ws in sockets], return_exceptions=True)

        # F: realistic - the same 100 users each do /auth/me + ticket, spread over 10 s
        async def later(i, coro_fn):
            await asyncio.sleep(i * 10 / USERS)
            return await coro_fn()
        spread = await asyncio.gather(
            *[later(i, lambda tok=tok: get(client, "/api/auth/me", tok)) for i, tok in enumerate(tokens)],
            *[later(i, lambda tok=tok: get(client, "/api/tasks/ws/ticket", tok)) for i, tok in enumerate(tokens)])
        summary(f"F1 {USERS} x /auth/me over 10 s", [r for r, _ in spread[:USERS]])
        summary(f"F2 {USERS} x /ws/ticket over 10 s", [r for r, _ in spread[USERS:]])

asyncio.run(main())
