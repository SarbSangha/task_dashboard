"""RMW AI on Gemini: the same assistant as the Claude path in
routers/assistant_router.py - same system prompt, same read-only lookups
(services/assistant_tools.py), same reply shape - over the Gemini API's REST
generateContent call (no extra SDK: httpx is already a dependency).

Needs GEMINI_API_KEY (or GOOGLE_API_KEY) in backend/.env. Chosen by an
administrator in the chat window (services/assistant_settings.py).

Gemini's own turns are appended to the history unchanged: thinking models
attach a thoughtSignature to their functionCall parts, and Gemini 3+ rejects
the next request (400) if it is missing.
"""

from __future__ import annotations

import json
import logging
from typing import Optional

import httpx

from services.assistant_settings import provider_key
from services.assistant_tools import TOOL_DEFINITIONS, AssistantUser, run_tool

logger = logging.getLogger(__name__)

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_OUTPUT_TOKENS = 8192
REQUEST_TIMEOUT_SECONDS = 90.0
_UNSUPPORTED_SCHEMA_KEYS = {"additionalProperties", "$schema"}


class AssistantProviderError(Exception):
    """A failure to show the user as-is, with the HTTP status to answer."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _clean_schema(schema):
    """Gemini's function `parameters` takes an OpenAPI subset: drop the JSON
    Schema keys it does not accept."""
    if isinstance(schema, dict):
        return {k: _clean_schema(v) for k, v in schema.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
    if isinstance(schema, list):
        return [_clean_schema(v) for v in schema]
    return schema


GEMINI_TOOLS = [{
    "functionDeclarations": [
        {"name": t["name"], "description": t["description"], "parameters": _clean_schema(t["input_schema"])}
        for t in TOOL_DEFINITIONS
    ],
}]


def _contents(history: list) -> list:
    """Plain text turns ({role: user|assistant, content}) as Gemini contents."""
    return [{"role": "user" if t["role"] == "user" else "model", "parts": [{"text": t["content"]}]} for t in history]


def _tool_response(output: str, is_error: bool) -> dict:
    """functionResponse.response must be an object."""
    if is_error:
        return {"error": output}
    try:
        return {"result": json.loads(output)}
    except (TypeError, ValueError):
        return {"result": output}


def _error_message(response: httpx.Response) -> str:
    try:
        return f"{(response.json().get('error') or {}).get('message') or ''}"[:300]
    except ValueError:
        return ""


def _raise_for_status(response: httpx.Response, model: str) -> None:
    if response.status_code < 400:
        return
    message = _error_message(response)
    logger.error("assistant(gemini): API error %s for model %s: %s", response.status_code, model, message)
    lowered = message.lower()
    if response.status_code in (401, 403) or "api key" in lowered or "api_key" in lowered:
        raise AssistantProviderError(503, "RMW AI isn't available: the server's Gemini key was rejected.")
    if response.status_code == 404:
        raise AssistantProviderError(503, f"RMW AI isn't available: the Gemini model '{model}' wasn't found. An administrator can pick another model.")
    if response.status_code == 429:
        raise AssistantProviderError(429, "RMW AI is busy right now. Please try again in a minute.")
    if response.status_code == 400:
        raise AssistantProviderError(502, "RMW AI couldn't process that. Try rephrasing your question.")
    raise AssistantProviderError(502, "RMW AI is temporarily unavailable. Please try again shortly.")


def _text_of(parts: list) -> str:
    return "\n\n".join(
        p["text"].strip() for p in parts
        if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip() and not p.get("thought")
    ).strip()


def ask_gemini(history: list, user: AssistantUser, *, model: str, system_text: str, max_rounds: int,
               client: Optional[httpx.Client] = None) -> dict:
    """{reply, toolsUsed} for the conversation, answering lookups with the
    dashboard's read-only tools as `user`. Raises AssistantProviderError."""
    key = provider_key("gemini")
    if not key:
        raise AssistantProviderError(503, "RMW AI isn't set up for Gemini yet: an administrator needs to add GEMINI_API_KEY to the server's settings.")
    contents = _contents(history)
    tools_used: list = []
    own_client = client is None
    client = client or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        for _round in range(max_rounds):
            try:
                response = client.post(
                    GEMINI_ENDPOINT.format(model=model),
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    json={
                        "systemInstruction": {"parts": [{"text": system_text}]},
                        "contents": contents,
                        "tools": GEMINI_TOOLS,
                        "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS},
                    },
                )
            except httpx.HTTPError as exc:
                logger.error("assistant(gemini): could not reach the API: %s", exc.__class__.__name__)
                raise AssistantProviderError(502, "RMW AI couldn't reach the AI service. Please try again shortly.") from exc
            _raise_for_status(response, model)
            data = response.json()
            usage = data.get("usageMetadata") or {}
            logger.info("assistant(gemini) user=%s round=%s in=%s out=%s", user.id, _round,
                        usage.get("promptTokenCount"), usage.get("candidatesTokenCount"))

            if (data.get("promptFeedback") or {}).get("blockReason"):
                return {"reply": "I can't help with that request.", "toolsUsed": tools_used}
            candidates = data.get("candidates") or []
            if not candidates:
                return {"reply": "I don't have an answer for that.", "toolsUsed": tools_used}
            candidate = candidates[0]
            content = candidate.get("content") or {}
            parts = content.get("parts") or []
            calls = [p["functionCall"] for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)]
            finish = candidate.get("finishReason")

            if not calls:
                if finish in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
                    return {"reply": "I can't help with that request.", "toolsUsed": tools_used}
                text = _text_of(parts)
                if finish == "MAX_TOKENS":
                    text = (text + "\n\n_(The answer was cut off. Ask for less at once.)_").strip()
                return {"reply": text or "I don't have an answer for that.", "toolsUsed": tools_used}

            # The model's turn exactly as received (keeps thoughtSignature parts).
            contents.append({**content, "role": "model"})
            replies = []
            for call in calls:
                name = f"{call.get('name') or ''}"
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                output, is_error = run_tool(name, args, user)
                tools_used.append(name)
                function_response = {"name": name, "response": _tool_response(output, is_error)}
                if call.get("id"):
                    function_response["id"] = call["id"]
                replies.append({"functionResponse": function_response})
            contents.append({"role": "user", "parts": replies})      # every result in one turn
        return {
            "reply": "That needed more lookups than I can do in one answer. Try a narrower question.",
            "toolsUsed": tools_used,
        }
    finally:
        if own_client:
            client.close()
