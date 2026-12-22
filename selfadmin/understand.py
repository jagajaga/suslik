# SPDX-License-Identifier: AGPL-3.0-only
"""Reading the owner's own words, for the few decisions that need understanding (approving a
payment, changing a payment limit, asking for a self-update). No word lists: a language model
the host calls itself, with only the owner's message and host-made facts in the prompt (never
anything the assistant or a web page wrote), and a JSON-schema answer.

It fails closed. No key, an over-limit or refusing provider, a timeout, an answer outside the
schema: `Unavailable`, and every caller turns that into "not approved" / "not asked".

Provider: `AI_PROVIDER` (anthropic or openai) when set, else whichever key there is, Anthropic
first; when the first provider refuses and the other has a key, the other is asked. Keys come
from the environment (the container's own secret file) or the checkout's secrets.env (the host
unit). Decisions are cached by the exact input, so a message is read once.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request

from . import store

TIMEOUT = 60
CACHE_MAX = 400
DEFAULT_MODEL = {"anthropic": "claude-sonnet-5", "openai": "gpt-5.2"}


class Unavailable(RuntimeError):
    """No answer that can be trusted; the caller refuses."""


def secret(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name].strip()
    try:
        with open(os.path.join(store.ROOT, "secrets.env"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.strip())
                if m and m.group(1) == name:
                    return m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def providers() -> list[tuple[str, str]]:
    """[(provider, key)] in the order they are asked."""
    if store.cfg("GLOBAL_AI_MODE"):
        return [("gateway", "")]
    have = {"anthropic": secret("ANTHROPIC_API_KEY"), "openai": secret("OPENAI_API_KEY")}
    first = (store.cfg("AI_PROVIDER") or "").strip().lower()
    order = [first] if first in have else []
    order += [p for p in ("anthropic", "openai") if p not in order]
    return [(p, have[p]) for p in order if have[p]]


def _post(url: str, body: dict, headers: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise Unavailable(f"HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise Unavailable(type(e).__name__) from None


def _anthropic(key: str, system: str, user: str, schema: dict, max_tokens: int) -> str:
    model = store.cfg("SELFADMIN_ANTHROPIC_MODEL") or DEFAULT_MODEL["anthropic"]
    base = (store.cfg("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").rstrip("/")
    body = {"model": model, "max_tokens": max_tokens, "system": system, "messages": [{"role": "user", "content": user}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}}, "thinking": {"type": "disabled"}}
    r = _post(base + "/v1/messages", body, {"x-api-key": key, "anthropic-version": "2023-06-01"})
    if r.get("stop_reason") not in ("end_turn", "stop_sequence"):
        raise Unavailable(f"stop_reason {r.get('stop_reason')}")
    return "".join(b.get("text", "") for b in r.get("content") or [] if b.get("type") == "text")


def _openai(key: str, system: str, user: str, schema: dict, max_tokens: int) -> str:
    model = store.cfg("SELFADMIN_OPENAI_MODEL") or DEFAULT_MODEL["openai"]
    base = (store.cfg("OPENAI_BASE_URL") or "https://api.openai.com").rstrip("/")
    body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema, "strict": True}},
            "max_completion_tokens": max_tokens + 2000, "reasoning_effort": "low"}
    r = _post(base + "/v1/chat/completions", body, {"authorization": f"Bearer {key}"})
    ch = (r.get("choices") or [{}])[0]
    if ch.get("finish_reason") != "stop" or (ch.get("message") or {}).get("refusal"):
        raise Unavailable(f"finish_reason {ch.get('finish_reason')}")
    return (ch.get("message") or {}).get("content") or ""


def _selected(key: str, system: str, user: str, schema: dict, max_tokens: int) -> str:
    import sys
    sys.path.insert(0, os.path.join(store.ROOT, "graphiti-feeder"))
    try:
        import ai_route
        state = os.path.join(store.settings.openclaw_home(store.ROOT), "state")
        return ai_route.complete(state, system, user, schema)["text"]
    except (ImportError, OSError, KeyError, RuntimeError) as exc:
        raise Unavailable("Selected model unavailable") from exc


CALL = {"anthropic": _anthropic, "openai": _openai, "gateway": _selected}


def _valid(v, schema: dict) -> bool:
    """The answer has exactly the schema's shape (types, enums, required keys); nothing else is used."""
    t = schema.get("type")
    if "enum" in schema and v not in schema["enum"]:
        return False
    if t == "object":
        props = schema.get("properties", {})
        return isinstance(v, dict) and set(v) <= set(props) and set(schema.get("required", [])) <= set(v) \
            and all(_valid(v[k], props[k]) for k in v)
    if t == "array":
        return isinstance(v, list) and all(_valid(x, schema.get("items", {})) for x in v)
    return {"string": isinstance(v, str), "boolean": isinstance(v, bool), "number": isinstance(v, (int, float))
            and not isinstance(v, bool), "integer": isinstance(v, int) and not isinstance(v, bool)}.get(t, False)


def _cache_path() -> str:
    return store.spath("understood.json")


def ask(purpose: str, system: str, user: str, schema: dict, max_tokens: int = 300) -> dict:
    """The model's JSON answer, checked against `schema`; Unavailable when there is none to trust."""
    digest = hashlib.sha256(json.dumps([purpose, system, user, schema], sort_keys=True).encode()).hexdigest()
    cache = store.load_json(_cache_path(), {})
    cache = cache if isinstance(cache, dict) else {}
    if isinstance(cache.get(digest), dict) and _valid(cache[digest], schema):
        return cache[digest]
    why = "no AI provider key"
    for name, key in providers():
        try:
            out = json.loads(CALL[name](key, system, user, schema, max_tokens))
        except (Unavailable, ValueError) as e:
            why = f"{name}: {e}"
            continue
        if not _valid(out, schema):
            why = f"{name}: answer outside the schema"
            continue
        cache[digest] = out
        try:
            store.save_json(_cache_path(), dict(list(cache.items())[-CACHE_MAX:]))
        except OSError:
            pass
        return out
    raise Unavailable(why)
