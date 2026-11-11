"""RMW AI: Claude or Gemini, switched for everyone by an administrator.

Run from backend/:  python tests/assistant_providers_smoke.py

1. services/assistant_gemini.ask_gemini against a fake Gemini API: request
   shape, a lookup round (the model's turn sent back unchanged, with its
   thoughtSignature), the final answer, and error messages.
2. services/assistant_settings + GET/PUT /api/assistant/settings: defaults,
   admin-only, a provider without its key can't be picked, bad model ids.
3. POST /api/assistant/chat answers with whichever provider is selected.
No real API is called.
"""

import json
import os
import sys
from pathlib import Path

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
for name in ("ASSISTANT_PROVIDER", "ASSISTANT_MODEL", "GEMINI_ASSISTANT_MODEL", "GOOGLE_API_KEY"):
    os.environ.pop(name, None)
os.environ["ANTHROPIC_API_KEY"] = "test-anthropic-key"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import utils.ai_report  # noqa: E402,F401  (import order: avoids a cycle)
from models_new import AppSetting, Base, User, UserFeatureAccess  # noqa: E402
from services import assistant_gemini as G  # noqa: E402
from services import assistant_settings as ST  # noqa: E402
from services.assistant_tools import AssistantUser  # noqa: E402


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok -", message)


PERSON = AssistantUser(id=7, name="Person", is_admin=False, can_see_spend=True)
# Loading the app reads backend/.env, which may hold real keys: put the test keys back.
os.environ["ANTHROPIC_API_KEY"] = "test-anthropic-key"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"

# ── 1. Gemini caller ──
requests_seen = []
SIGNED_CALL = {"functionCall": {"name": "get_tool_credits", "args": {"tool": "Kling"}}, "thoughtSignature": "sig-abc"}


def gemini_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    requests_seen.append({"url": str(request.url), "key": request.headers.get("x-goog-api-key"), "body": body})
    if len(requests_seen) == 1:
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [SIGNED_CALL]}, "finishReason": "STOP"}]})
    return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [
        {"text": "thinking...", "thought": True}, {"text": "Kling has **1,200** credits left."}]}, "finishReason": "STOP"}]})


tool_calls = []
G.run_tool = lambda name, args, user: (tool_calls.append((name, args, user.id)) or (json.dumps({"tool": "Kling", "left": 1200}), False))
client = httpx.Client(transport=httpx.MockTransport(gemini_handler))
history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello!"}, {"role": "user", "content": "Kling credits?"}]
answer = G.ask_gemini(history, PERSON, model="gemini-3.6-flash", system_text="SYSTEM", max_rounds=6, client=client)

first, second = requests_seen[0], requests_seen[1]
check(first["url"].endswith("/v1beta/models/gemini-3.6-flash:generateContent") and first["key"] == "test-gemini-key",
      "calls the chosen Gemini model with the key in the x-goog-api-key header (not the URL)")
check(first["body"]["systemInstruction"] == {"parts": [{"text": "SYSTEM"}]}, "same system prompt as Claude")
check([c["role"] for c in first["body"]["contents"]] == ["user", "model", "user"], "history mapped to user/model turns")
decls = first["body"]["tools"][0]["functionDeclarations"]
check(len(decls) == 5 and "additionalProperties" not in json.dumps(decls), "the 5 read-only lookups, in Gemini's schema subset")
check(tool_calls == [("get_tool_credits", {"tool": "Kling"}, 7)], "Gemini's lookup ran as the signed-in person")
model_turn, reply_turn = second["body"]["contents"][3], second["body"]["contents"][4]
check(model_turn["role"] == "model" and model_turn["parts"] == [SIGNED_CALL], "Gemini's turn sent back unchanged, thoughtSignature kept")
check(reply_turn == {"role": "user", "parts": [{"functionResponse": {"name": "get_tool_credits", "response": {"result": {"tool": "Kling", "left": 1200}}}}]},
      "the lookup's result goes back as a functionResponse object")
check(answer == {"reply": "Kling has **1,200** credits left.", "toolsUsed": ["get_tool_credits"]}, "final answer, thinking text left out")


def failing(status, message=""):
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status, json={"error": {"message": message}})))


for status, message, expect_status, expect_text in (
    (404, "models/x is not found", 503, "wasn't found"),
    (400, "API key not valid. Please pass a valid API key.", 503, "key was rejected"),
    (403, "", 503, "key was rejected"),
    (429, "", 429, "busy"),
    (500, "", 502, "temporarily unavailable"),
):
    try:
        G.ask_gemini(history, PERSON, model="gemini-x", system_text="S", max_rounds=2, client=failing(status, message))
        raise AssertionError(f"{status} did not raise")
    except G.AssistantProviderError as exc:
        check(exc.status_code == expect_status and expect_text in exc.detail, f"Gemini {status} -> {expect_status}: {exc.detail[:60]}")

blocked = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})))
check(G.ask_gemini(history, PERSON, model="m", system_text="S", max_rounds=2, client=blocked)["reply"] == "I can't help with that request.",
      "a blocked prompt gets a polite refusal")

# ── 2. settings ──
engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
with SessionLocal() as db:
    db.add_all([User(email="admin@example.com", name="Admin", hashed_password="x", is_admin=True, position="admin"),
                User(email="p@example.com", name="Person", hashed_password="x", is_admin=False, position="user")])
    db.commit()
    s = ST.load_assistant_settings(db)
    check((s["provider"], s["claudeModel"], s["geminiModel"]) == ("claude", "claude-opus-5-5", "gemini-3.6-flash"),
          "nothing saved: Claude (Opus 5.5), Gemini default 3.6 Flash")

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from database_config import get_operational_db  # noqa: E402
from routers import assistant_router as AR  # noqa: E402
from utils.permissions import get_current_user, require_user  # noqa: E402

who = {"email": "admin@example.com"}


def override_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


_open_sessions = []


def override_user():
    db = SessionLocal()                 # kept open: role checks lazy-load the user's roles
    _open_sessions.append(db)
    return db.query(User).filter(User.email == who["email"]).one()


main.app.dependency_overrides[get_operational_db] = override_db
main.app.dependency_overrides[require_user] = override_user
main.app.dependency_overrides[get_current_user] = override_user
api = TestClient(main.app)

# ── RMW AI is a Section Access grant: admins always, others once granted ──
who["email"] = "p@example.com"
r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "hi"}]})
check(r.status_code == 403 and "RMW AI" in r.json()["detail"], "someone without the RMW AI grant can't ask")
check(api.get("/api/assistant/settings").status_code == 403, "...nor read its settings")
with SessionLocal() as db:
    person = db.query(User).filter(User.email == "p@example.com").one()
    db.add(UserFeatureAccess(user_id=person.id, feature="rmw_ai"))
    db.commit()
check(api.get("/api/assistant/settings").status_code == 200, "once an admin grants RMW AI, the person can use it")
who["email"] = "admin@example.com"

body = api.get("/api/assistant/settings").json()
check(body["canManage"] and [p["id"] for p in body["providers"]] == ["claude", "gemini"] and all(p["configured"] for p in body["providers"]),
      "admin sees both providers, each with its key on the server")
who["email"] = "p@example.com"
body = api.get("/api/assistant/settings").json()
check(body == {"success": True, "provider": "claude", "providerLabel": "Claude", "model": "claude-opus-5-5", "canManage": False},
      "a non-admin only sees which AI answers")
check(api.put("/api/assistant/settings", json={"provider": "gemini"}).status_code == 403, "a non-admin can't switch it")

who["email"] = "admin@example.com"
r = api.put("/api/assistant/settings", json={"provider": "gemini", "geminiModel": "gemini-3.8-flash"})
check(r.status_code == 200 and r.json()["provider"] == "gemini" and r.json()["model"] == "gemini-3.8-flash", "admin switches everyone to Gemini 3.8 Flash")
check(api.put("/api/assistant/settings", json={"provider": "gemini", "geminiModel": "gemini 3; drop"}).status_code == 400, "a malformed model id is refused")
check(api.put("/api/assistant/settings", json={"provider": "claude", "claudeModel": "gemini-3.6-flash"}).status_code == 400,
      "a Gemini id can't be saved as the Claude model")
os.environ["GEMINI_API_KEY"] = ""
r = api.put("/api/assistant/settings", json={"provider": "gemini"})
check(r.status_code == 400 and "GEMINI_API_KEY" in r.json()["detail"], "a provider without its key can't be picked")
os.environ["GEMINI_API_KEY"] = "test-gemini-key"

# ── 3. chat follows the switch ──
calls = []
AR.ask_gemini = lambda messages, user, **kw: (calls.append(("gemini", kw["model"])) or {"reply": "from gemini", "toolsUsed": []})
AR._get_client = lambda: object()
AR._ask_claude = lambda client, messages, user, model: (calls.append(("claude", model)) or {"reply": "from claude", "toolsUsed": []})
who["email"] = "p@example.com"
r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "Kling credits?"}]})
check(r.status_code == 200 and r.json()["reply"] == "from gemini" and r.json()["providerLabel"] == "Gemini" and calls[-1] == ("gemini", "gemini-3.8-flash"),
      "everyone's next question goes to Gemini 3.8 Flash")
who["email"] = "admin@example.com"
api.put("/api/assistant/settings", json={"provider": "claude", "claudeModel": "claude-sonnet-5-5"})
who["email"] = "p@example.com"
r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "Kling credits?"}]})
check(r.json()["reply"] == "from claude" and calls[-1] == ("claude", "claude-sonnet-5-5"), "switched back: Claude Sonnet 5.5 answers")

# An earlier answer longer than a question may be (40 output links, ~9,000
# characters - seen 2026-11-11) is part of every later request's history.
seen_history = []
AR._ask_claude = lambda client, messages, user, model: (seen_history.append(messages) or {"reply": "ok", "toolsUsed": []})
long_answer = "\n".join(f"* **11 Nov 2026, 11:{i:02d}** | Client: Sika | [Open](rmw-output://Flow/{i}) | Flow Scene" for i in range(120))
r = api.post("/api/assistant/chat", json={"messages": [
    {"role": "user", "content": "links of flow generations"}, {"role": "assistant", "content": long_answer},
    {"role": "user", "content": "convert this into excel"}]})
check(r.status_code == 200 and len(long_answer) > 4000, f"a long earlier answer in the history is accepted ({r.status_code})")
check(len(seen_history[-1][1]["content"]) <= AR.ANSWER_HISTORY_CHARS + 60 and "left out" in seen_history[-1][1]["content"],
      "...and only its start goes back to the model")
r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "x" * 4001}]})
check(r.status_code == 400 and "4,000" in r.json()["detail"], "a question itself is still capped at 4,000 characters, with a clear message")


def raise_provider_error(*a, **k):
    raise G.AssistantProviderError(503, "RMW AI isn't available: the Gemini model 'x' wasn't found.")


AR.ask_gemini = raise_provider_error
who["email"] = "admin@example.com"
api.put("/api/assistant/settings", json={"provider": "gemini"})
r = api.post("/api/assistant/chat", json={"messages": [{"role": "user", "content": "hi"}]})
check(r.status_code == 503 and "wasn't found" in r.json()["detail"], "a Gemini failure reaches the user as a clear message")

main.app.dependency_overrides.clear()
print("\nAll RMW AI provider checks passed.")
