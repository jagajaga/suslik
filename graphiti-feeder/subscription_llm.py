# SPDX-License-Identifier: AGPL-3.0-only
"""Graph extraction on the owner's Claude subscription (FEEDER_LLM_PROVIDER=claude-subscription), capped.

graphiti's AnthropicClient is given SubscriptionAnthropic in place of its AsyncAnthropic: every messages.create
goes out with the subscription token (OpenClaw's, read and re-read by claude_subscription.TokenStore), the oauth
beta header and the Claude Code identity as the first system block (claude_subscription.subscription_request:
the same module the meetings server uses, mounted read-only at /feeder-lib), and each answer's rate-limit headers
go to the shared cap (subscription_cap.Cap).

Before each call: no call while the cap holds a 429 back-off, a hard stop or a rejected status (`allowed_warning`
is not one) (raised as graphiti's RateLimitError, which graphiti does not retry); the feeders' share is checked
before each episode instead (GraphitiCoreSink.add), so an episode never stops half-way for it. At most
SUBSCRIPTION_MAX_INFLIGHT calls of one process are in flight. The SDK does not retry (max_retries=0): a 429 is
recorded and the feeder stops until the reset it names, never a retry storm.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import subscription_cap

DEFAULT_DB = "/oc-state/openclaw.sqlite"


def shared():
    """claude_subscription, from /feeder-lib in a feeder container or the meetings server's tree in a checkout."""
    if "claude_subscription" in sys.modules:
        return sys.modules["claude_subscription"]
    import importlib.util
    here = Path(__file__).resolve().parent
    for d in (os.environ.get("SUBSCRIPTION_LIB_DIR") or "/feeder-lib",
              str(here.parent / "suslik" / "meetings" / "server" / "app")):
        path = os.path.join(d, "claude_subscription.py")
        if os.path.isfile(path):
            # loaded by its path: the meetings server's directory is not put on sys.path, where its other modules
            # (people.py, ...) would shadow the host's
            spec = importlib.util.spec_from_file_location("claude_subscription", path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["claude_subscription"] = mod
            spec.loader.exec_module(mod)
            return mod
    import claude_subscription
    return claude_subscription


def _graphiti_rate_limit():
    try:
        from graphiti_core.llm_client.errors import RateLimitError
    except ImportError:          # tests without graphiti-core
        class RateLimitError(Exception):
            pass
    return RateLimitError


class CapPausedCall(_graphiti_rate_limit()):
    """A call refused by the cap; graphiti does not retry RateLimitError."""


def refuses_forced_tool(exc, req: dict) -> bool:
    """The model takes no forced tool: Opus 5.5 and later answer 400 to the tool_choice graphiti always sends."""
    return ((req.get("tool_choice") or {}).get("type") in ("tool", "any")
            and getattr(exc, "status_code", None) == 400 and "tool_choice" in str(exc))


def unforced(req: dict) -> dict:
    """The same request with the tool asked for in the system prompt instead of forced."""
    choice = req.get("tool_choice") or {}
    if choice.get("type") not in ("tool", "any"):
        return req
    named = f"the `{choice['name']}` tool" if choice.get("name") else "one of the tools"
    ask = f"Answer only by calling {named}, once, with the complete answer as its input. Write no other text."
    return {**req, "tool_choice": {**{k: v for k, v in choice.items() if k != "name"}, "type": "auto"},
            "system": [*req["system"], {"type": "text", "text": ask}]}


class _Messages:
    def __init__(self, outer):
        self._outer = outer

    async def create(self, **kw):
        return await self._outer.create(**kw)


class SubscriptionAnthropic:
    """Stands in for AsyncAnthropic inside graphiti's AnthropicClient (which uses only messages.create)."""

    def __init__(self, tokens, cap: subscription_cap.Cap, make_client=None, max_inflight: int = 2,
                 timeout: float = 60.0, extra_system: str = ""):
        self.tokens, self.cap = tokens, cap
        self.extra_system = extra_system
        self.make_client = make_client or self._default_client
        self.max_inflight = max(1, int(max_inflight))
        self.timeout = timeout
        self.messages = _Messages(self)
        self._client = None
        self._token = None
        self._sem = None
        self._sem_loop = None
        self._unforced = set()         # the models that refused a forced tool, learned from their answer

    def _default_client(self, token):
        import anthropic
        return without_api_key(anthropic.AsyncAnthropic(auth_token=token, max_retries=0, timeout=self.timeout,
                                                         default_headers={"anthropic-beta": shared().OAUTH_BETA}))

    def _semaphore(self):
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:   # the sink rebuilds its loop after a hard timeout
            self._sem, self._sem_loop = asyncio.Semaphore(self.max_inflight), loop
        return self._sem

    def _client_for_token(self):
        token = self.tokens.token()
        if not token:
            raise RuntimeError("no Claude subscription token in OpenClaw's state (profile anthropic:manual)")
        if token != self._token:
            self._client, self._token = self.make_client(token), token
        return self._client

    async def create(self, **kw):
        req = shared().subscription_request(kw)
        if self.extra_system:          # feeder.KEEP_LANGUAGE: in the system prompt AND last in the user turn
            req["system"] = [*req["system"], {"type": "text", "text": self.extra_system}]
            msgs = list(req.get("messages") or [])
            if msgs and msgs[-1].get("role") == "user" and isinstance(msgs[-1].get("content"), str):
                msgs[-1] = {**msgs[-1], "content": f"{msgs[-1]['content']}\n\n{self.extra_system}"}
                req["messages"] = msgs
        async with self._semaphore():
            try:
                self.cap.check(share=False)
            except subscription_cap.CapPaused as exc:
                raise CapPausedCall(str(exc)) from exc
            client = self._client_for_token()
            if req.get("model") in self._unforced:
                req = unforced(req)
            try:
                raw = await self._send(client, req)
            except Exception as exc:
                if not refuses_forced_tool(exc, req):
                    raise
                self._unforced.add(req.get("model"))
                raw = await self._send(client, unforced(req))
            self.cap.record(raw.headers)
            return raw.parse()

    async def _send(self, client, req):
        try:
            return await client.messages.with_raw_response.create(**req)
        except Exception as exc:
            note_error(self.cap, exc)
            raise


def without_api_key(client):
    """The client with the subscription token only. The SDK (0.84, the feeder image's) also reads
    ANTHROPIC_API_KEY from the environment whatever auth_token says and sends it as X-Api-Key, which the API
    prefers: the feeders' secrets carry that key (capped, not for this), so it is dropped here."""
    client.api_key = None
    return client


def note_error(cap, exc) -> None:
    """A failed call: a 429 stops every feeder until the reset it names; any other answer that carries the
    subscription's rate-limit headers is accounted like a success."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    if getattr(exc, "status_code", None) == 429:
        cap.record_429(headers)
    elif headers.get(subscription_cap.H_STATUS):
        cap.record(headers)


def token_store(env):
    return shared().TokenStore(Path(env.get("OPENCLAW_DB") or DEFAULT_DB))


def graphiti_llm(env, model: str, extra_system: str = ""):
    """graphiti's AnthropicClient on the subscription, with the shared cap."""
    from graphiti_core.llm_client.anthropic_client import AnthropicClient
    from graphiti_core.llm_client.config import LLMConfig
    cap = subscription_cap.Cap(subscription_cap.Config(env))
    client = SubscriptionAnthropic(token_store(env), cap,
                                   max_inflight=int(env.get("SUBSCRIPTION_MAX_INFLIGHT") or "2"),
                                   timeout=float(env.get("FEEDER_HTTP_TIMEOUT") or "60"), extra_system=extra_system)
    return AnthropicClient(config=LLMConfig(api_key="unused", model=model), client=client), cap


def complete_sync(prompt: str, env, model: str, max_tokens: int = 2000) -> str:
    """One plain completion on the subscription (gmail_feeder's sender tiers), under the same cap."""
    import anthropic
    cap = subscription_cap.Cap(subscription_cap.Config(env))
    cap.check()
    token = token_store(env).token()
    if not token:
        raise RuntimeError("no Claude subscription token in OpenClaw's state (profile anthropic:manual)")
    sub = shared()
    client = without_api_key(anthropic.Anthropic(auth_token=token, max_retries=0,
                                                 default_headers={"anthropic-beta": sub.OAUTH_BETA}))
    req = sub.subscription_request({"model": model, "max_tokens": max_tokens,
                                    "messages": [{"role": "user", "content": prompt}]})
    try:
        raw = client.messages.with_raw_response.create(**req)
    except Exception as exc:
        note_error(cap, exc)
        raise
    cap.record(raw.headers)
    msg = raw.parse()
    return next((b.text for b in msg.content if b.type == "text"), "")


# ------------------------- host scripts (standard library only) -------------------------
# scripts/salience.py and openclaw/skills/people-registry/people_spelling.py run on the host with python3 alone
# (no anthropic SDK). With GRAPH_LLM_PROVIDER=claude-subscription they ask here, on the same token, the same request
# shape and the same cap as the feeders: their calls count toward the feeders' share, and they stop with them.

MESSAGES_URL = "https://api.anthropic.com/v1/messages"
SUBSCRIPTION_PROVIDER = "claude-subscription"


def host_env(root, env=None, openclaw_dir: str | None = None) -> dict:
    """The environment for a host script in the checkout at `root`: the cap's state where the feeders' mount
    (./data/graph-subcap) puts it, and OpenClaw's database under OPENCLAW_CONFIG_DIR (default ./openclaw), unless
    the environment names them."""
    env = dict(os.environ if env is None else env)
    root = Path(root)
    env.setdefault("SUBSCRIPTION_CAP_STATE", str(root / "data" / "graph-subcap" / "state.json"))
    oc = Path(openclaw_dir or env.get("OPENCLAW_CONFIG_DIR") or root / "openclaw")
    env.setdefault("OPENCLAW_DB", str((oc if oc.is_absolute() else root / oc) / "state" / "openclaw.sqlite"))
    return env


def messages_sync(body: dict, env, *, timeout: float = 300.0, urlopen=None, tokens=None, cap=None) -> dict:
    """One Messages call on the subscription for a host script; the answer's JSON. Under the feeders' cap: refused
    (subscription_cap.CapPaused, nothing sent) while the feeders are paused, their share included; the answer's
    rate-limit headers are charged like a feeder's; a 429 pauses every feeder until the reset it names."""
    import json
    import urllib.error
    import urllib.request
    urlopen = urlopen or urllib.request.urlopen
    cap = cap or subscription_cap.Cap(subscription_cap.Config(env))
    cap.check()
    token = (tokens or token_store(env)).token()
    if not token:
        raise RuntimeError("no Claude subscription token in OpenClaw's state (profile anthropic:manual)")
    sub = shared()
    req = urllib.request.Request(MESSAGES_URL, json.dumps(sub.subscription_request(body)).encode(), {
        "Authorization": "Bearer " + token, "anthropic-version": "2023-06-01",
        "anthropic-beta": sub.OAUTH_BETA, "content-type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=timeout) as r:
            cap.record(r.headers)
            return json.load(r)
    except urllib.error.HTTPError as exc:
        headers = exc.headers or {}
        if exc.code == 429:
            cap.record_429(headers)
        elif headers.get(subscription_cap.H_STATUS):
            cap.record(headers)
        raise


def text_of(answer: dict) -> str:
    """The text blocks of a Messages answer, joined."""
    return "".join(b.get("text", "") for b in answer.get("content") or [] if b.get("type") == "text")
