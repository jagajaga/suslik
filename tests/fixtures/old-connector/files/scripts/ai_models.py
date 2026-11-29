# SPDX-License-Identifier: AGPL-3.0-only
"""Which models an AI API key can use: the assistant's model, its fallback and the small title model.

Setup asks the provider which models the key sees (GET /v1/models), then tries the candidates of
config/models.json in order with a one-token request: a project can list a model it is not allowed
to call (OpenAI answers 403 "does not have access to model" only when it is called). The first model
that answers is the assistant's, the next one its fallback; the title model is chosen the same way.

Stdlib only. The HTTP call is injected (`http(method, url, headers, body) -> (status, json or None)`),
so the tests send nothing. The key goes in a header only; nothing here logs or returns it.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PREFERENCES = os.path.join(ROOT, "config", "models.json")
LOCAL_PREFERENCES = os.path.join(ROOT, "config", "models.local.json")
ROLES = ("chat", "title")
# AI_PROVIDER -> the provider id in config/models.json and in OpenClaw's model refs, and its shown name.
PROVIDERS = {"openai-key": ("openai", "OpenAI"), "anthropic-key": ("anthropic", "Anthropic")}
ANTHROPIC_VERSION = "2023-06-01"


class NoModel(Exception):
    """The key works but can use none of the candidates. The message is shown; it names no secret."""


class _NoAnswer(Exception):
    pass


def load_preferences(path: str = PREFERENCES, local: str = LOCAL_PREFERENCES) -> dict[str, dict[str, list[str]]]:
    """config/models.json, with config/models.local.json's lists in place of the same provider's and role's."""
    with open(path, encoding="utf-8") as f:
        prefs = json.load(f)
    try:
        with open(local, encoding="utf-8") as f:
            over = json.load(f)
    except FileNotFoundError:
        over = {}
    out = {}
    for provider in {k for k in (*prefs, *over) if k != "about"}:
        mine = {**prefs.get(provider, {}), **over.get(provider, {})}
        for role in ROLES:
            ids = mine.get(role, [])
            if not (isinstance(ids, list) and ids and all(isinstance(i, str) and i.strip() for i in ids)):
                raise ValueError(f"config/models.json: {provider}.{role} must be a non-empty list of model ids")
        out[provider] = {role: [i.strip() for i in mine[role]] for role in ROLES}
    return out


def real_http(method: str, url: str, headers: dict[str, str], body: dict | None = None) -> tuple[int, object]:
    """(HTTP status, parsed JSON or None); status 0 when there was no answer. Never raises, never logs."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, **({"content-type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, b""
    except (OSError, ValueError):
        return 0, None
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def _headers(provider: str, key: str) -> dict[str, str]:
    if provider == "anthropic":
        return {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": "Bearer " + key}


def listed(provider: str, key: str, http) -> tuple[int, set[str]]:
    """(status, the model ids GET /v1/models lists for the key)."""
    url = "https://api.anthropic.com/v1/models?limit=1000" if provider == "anthropic" else "https://api.openai.com/v1/models"
    status, data = http("GET", url, _headers(provider, key), None)
    rows = data.get("data", []) if isinstance(data, dict) else []
    return status, {r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}


def usable(provider: str, key: str, model: str, http) -> int:
    """The status of the smallest request to `model`. 403/404: the key may not use it."""
    if provider == "anthropic":
        return http("POST", "https://api.anthropic.com/v1/messages", _headers(provider, key),
                    {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]})[0]
    return http("POST", "https://api.openai.com/v1/chat/completions", _headers(provider, key),
                {"model": model, "max_completion_tokens": 16, "messages": [{"role": "user", "content": "hi"}]})[0]


def choose(ai_provider: str, key: str, prefs: dict, http=real_http, log=lambda line: None) -> dict[str, str] | None:
    """The settings for the models `key` can use: BOT_MODEL, BOT_FALLBACK_MODELS, BOT_UTILITY_MODEL and the
    Suslik server's naming model. None when the provider did not say (no answer, refused key: the
    assistant step's key check says that). Raises NoModel when the key can use no candidate."""
    provider, shown = PROVIDERS[ai_provider]
    status, ids = listed(provider, key, http)
    log(f"listing the {shown} models: HTTP {status}" if status else f"listing the {shown} models: no answer")
    if not 200 <= status < 300:
        return None
    tried: dict[str, bool] = {}

    def ok(model: str) -> bool:
        if model not in tried:
            if model not in ids:
                tried[model] = False
                log(f"{shown} model {model}: not listed for this key")
            else:
                answer = usable(provider, key, model, http)
                log(f"{shown} model {model}: HTTP {answer}" if answer else f"{shown} model {model}: no answer")
                if answer == 0:
                    raise _NoAnswer
                tried[model] = answer not in (401, 403, 404)
        return tried[model]

    chat, fallback = None, None
    try:
        for model in prefs[provider]["chat"]:
            if ok(model):
                if chat is None:
                    chat = model
                else:
                    fallback = model
                    break
        title = next((m for m in prefs[provider]["title"] if ok(m)), chat) if chat else None
    except _NoAnswer:
        return None                       # a provider that stops answering is not the key's fault
    if chat is None:
        raise NoModel(f"the {shown} API key cannot use any model the assistant runs on "
                      f"({', '.join(prefs[provider]['chat'])}): allow one of them for the key's project, "
                      "or enter another key")
    out = {"BOT_MODEL": f"{provider}/{chat}", "BOT_FALLBACK_MODELS": f"{provider}/{fallback}" if fallback else "",
           "BOT_UTILITY_MODEL": f"{provider}/{title}"}
    out["SUSLIK_NAMING_MODEL" if provider == "anthropic" else "SUSLIK_NAMING_FALLBACK_MODEL"] = title
    log(f"{shown} models: assistant {chat}, fallback {fallback or 'none'}, titles {title}")
    return out
