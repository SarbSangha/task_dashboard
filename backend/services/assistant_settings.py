"""Which AI answers RMW AI (the in-app assistant): Claude or Gemini, and which
model of each. An administrator switches it for everyone from the chat window;
it is stored in app_settings under SETTING_KEY.

API keys never live here: they stay in backend/.env (ANTHROPIC_API_KEY for
Claude, GEMINI_API_KEY for Gemini). A provider without its key can't be
selected. Defaults when nothing is saved: ASSISTANT_PROVIDER (claude),
ASSISTANT_MODEL (Claude model) and GEMINI_ASSISTANT_MODEL (Gemini model).
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from models_new import AppSetting

SETTING_KEY = "assistant_ai"
PROVIDERS = ("claude", "gemini")
PROVIDER_LABELS = {"claude": "Claude", "gemini": "Gemini"}

# Offered in the admin switch. Gemini list per Google's model page
# (2026-11): 3.6 Flash is the stable one; 2.5 models are deprecated.
CLAUDE_MODELS = [
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5 (most capable)"},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5 (faster, cheaper)"},
    {"id": "claude-haiku-5-5", "label": "Claude Haiku 5.5 (fastest, cheapest)"},
]
GEMINI_MODELS = [
    {"id": "gemini-3.6-flash", "label": "Gemini 3.6 Flash (stable)"},
    {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash (newest)"},
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (cheapest)"},
    {"id": "gemini-3.1-pro-preview", "label": "Gemini 3.1 Pro (preview)"},
]
DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"
_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{2,63}$")


def provider_key(provider: str) -> str:
    if provider == "gemini":
        return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    return (os.getenv("ANTHROPIC_API_KEY") or "").strip()


def provider_configured(provider: str) -> bool:
    return bool(provider_key(provider))


def _defaults() -> dict:
    provider = (os.getenv("ASSISTANT_PROVIDER") or "claude").strip().lower()
    return {
        "provider": provider if provider in PROVIDERS else "claude",
        "claudeModel": (os.getenv("ASSISTANT_MODEL") or DEFAULT_CLAUDE_MODEL).strip(),
        "geminiModel": (os.getenv("GEMINI_ASSISTANT_MODEL") or DEFAULT_GEMINI_MODEL).strip(),
        "updatedAt": None,
        "updatedBy": None,
    }


def _valid_model(value) -> Optional[str]:
    text = f"{value or ''}".strip().lower()
    return text if _MODEL_ID_RE.match(text) else None


def load_assistant_settings(db: Session) -> dict:
    """The saved choice over the .env defaults. Never raises: a missing or
    unreadable row means the defaults."""
    settings = _defaults()
    try:
        row = db.query(AppSetting).filter(AppSetting.key == SETTING_KEY).first()
    except Exception:  # noqa: BLE001 - the chat must keep working on the defaults
        return settings
    if row is None:
        return settings
    value = row.value_json or {}
    if value.get("provider") in PROVIDERS:
        settings["provider"] = value["provider"]
    settings["claudeModel"] = _valid_model(value.get("claudeModel")) or settings["claudeModel"]
    settings["geminiModel"] = _valid_model(value.get("geminiModel")) or settings["geminiModel"]
    settings["updatedAt"] = row.updated_at.isoformat() if row.updated_at else None
    settings["updatedBy"] = row.updated_by_user_id
    return settings


def active_model(settings: dict) -> str:
    return settings["geminiModel"] if settings["provider"] == "gemini" else settings["claudeModel"]


def save_assistant_settings(db: Session, *, provider: str, claude_model: Optional[str], gemini_model: Optional[str],
                            user_id: int) -> dict:
    """Validates and stores the admin's choice. Raises ValueError with a
    message for the admin. Commits."""
    provider = f"{provider or ''}".strip().lower()
    if provider not in PROVIDERS:
        raise ValueError("Choose Claude or Gemini.")
    if not provider_configured(provider):
        key_name = "GEMINI_API_KEY" if provider == "gemini" else "ANTHROPIC_API_KEY"
        raise ValueError(f"{PROVIDER_LABELS[provider]} isn't set up: add {key_name} to the server's .env first.")
    current = load_assistant_settings(db)
    value = {
        "provider": provider,
        "claudeModel": current["claudeModel"],
        "geminiModel": current["geminiModel"],
    }
    for key, raw in (("claudeModel", claude_model), ("geminiModel", gemini_model)):
        if raw is None or f"{raw}".strip() == "":
            continue
        model = _valid_model(raw)
        if model is None:
            raise ValueError(f"'{raw}' is not a valid model id.")
        value[key] = model
    if not value["claudeModel"].startswith("claude-"):
        raise ValueError("The Claude model id must start with 'claude-'.")
    if not value["geminiModel"].startswith("gemini-"):
        raise ValueError("The Gemini model id must start with 'gemini-'.")

    row = db.query(AppSetting).filter(AppSetting.key == SETTING_KEY).first()
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value_json=value, updated_by_user_id=user_id))
    else:
        row.value_json = value
        row.updated_by_user_id = user_id
        row.updated_at = datetime.utcnow()
    db.commit()
    return load_assistant_settings(db)


def describe_settings(settings: dict, *, is_admin: bool) -> dict:
    """What the chat window shows: everyone sees which AI answers; admins
    also get the choices and which providers have a key."""
    out = {
        "provider": settings["provider"],
        "providerLabel": PROVIDER_LABELS[settings["provider"]],
        "model": active_model(settings),
        "canManage": is_admin,
    }
    if is_admin:
        out.update({
            "claudeModel": settings["claudeModel"],
            "geminiModel": settings["geminiModel"],
            "updatedAt": settings["updatedAt"],
            "providers": [
                {"id": p, "label": PROVIDER_LABELS[p], "configured": provider_configured(p),
                 "keyName": "GEMINI_API_KEY" if p == "gemini" else "ANTHROPIC_API_KEY",
                 "models": GEMINI_MODELS if p == "gemini" else CLAUDE_MODELS}
                for p in PROVIDERS
            ],
        })
    return out
