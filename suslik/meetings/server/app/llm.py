# SPDX-License-Identifier: AGPL-3.0-only
"""The Anthropic client every Claude call goes through: the owner's Claude subscription first, the API key second.

How the subscription is read and asked (OpenClaw's token, the oauth beta, the Claude Code identity block) is
claude_subscription.py, shared with the graph feeders.

ANTHROPIC_API_KEY is used only when there is no subscription token, or the subscription answers 429 (its limit)
or 401 (a dead token), and only for calls made for the owner's account (owner: the key is "only for
me"): a Claude built without user_id=OWNER_USER_ID never touches the key and says so. Every call logs which of the
two answered.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import anthropic

from .claude_subscription import (IDENTITY, OAUTH_BETA, PROFILE, STATE_KEY,  # noqa: F401  (llm.IDENTITY & co.)
                                  TokenStore, subscription_request)

log = logging.getLogger("suslik.meetings.llm")

# The owner's account in the Suslik gateway (suslik/src/auth.js OWNER_ID): the only one the API key may serve.
OWNER_USER_ID = 1


@dataclass(frozen=True)
class Auth:
    kind: str  # "subscription" or "api-key"
    secret: str


def _fall_back(exc: Exception) -> bool:
    return isinstance(exc, (anthropic.RateLimitError, anthropic.AuthenticationError))


class Claude:
    """Makes beta Messages calls with the subscription when it can, else — for the owner only — the API key.

    user_id: whose calls these are (the gateway's account id); the API key answers only OWNER_USER_ID."""

    def __init__(self, tokens: TokenStore | None, api_key: str | None,
                 make_client: Callable[..., Any] = anthropic.Anthropic, *, user_id: int | None = None):
        self.tokens = tokens
        self.api_key = api_key or None
        self.make_client = make_client
        self.user_id = user_id

    @classmethod
    def from_env(cls, openclaw_db: Path | None, *, user_id: int | None = None) -> "Claude":
        return cls(TokenStore(openclaw_db), os.environ.get("ANTHROPIC_API_KEY"), user_id=user_id)

    @property
    def key_allowed(self) -> bool:
        return bool(self.api_key) and self.user_id is not None and int(self.user_id) == OWNER_USER_ID

    def auths(self) -> list[Auth]:
        out = []
        token = self.tokens.token() if self.tokens is not None else None
        if token:
            out.append(Auth("subscription", token))
        if self.key_allowed:
            out.append(Auth("api-key", self.api_key))
        return out

    def client(self, auth: Auth):
        if auth.kind == "subscription":
            # auth_token given explicitly: the SDK then ignores ANTHROPIC_API_KEY in the environment.
            # max_retries=0: a limited subscription answers 429 with Retry-After of up to ~6 days, and the SDK would
            # sleep that long before raising, so the API-key fallback below never ran and one meeting blocked the
            # queue (2026-11-26 20:55 UTC: "Retrying request ... in 507851 seconds"). Fail fast and fall back instead.
            return self.make_client(auth_token=auth.secret, default_headers={"anthropic-beta": OAUTH_BETA},
                                    max_retries=0)
        return self.make_client(api_key=auth.secret)

    def message(self, *, stream: bool = False, what: str = "claude", **kw):
        """client.beta.messages.create(**kw), or .stream(**kw) to its final message; the subscription first."""
        if os.getenv("SUSLIK_GLOBAL_AI_MODE"):
            if self.user_id is None or int(self.user_id) != OWNER_USER_ID:
                raise RuntimeError("The selected account is owner-only")
            import json
            import sys
            from types import SimpleNamespace
            if "/opt/suslik-ai" not in sys.path:
                sys.path.insert(0, "/opt/suslik-ai")
            import ai_route
            schema = kw.get("output_config", {}).get("format", {}).get("schema")
            answer = ai_route.complete(ai_route.state_dir(os.environ), str(kw.get("system") or ""),
                                       json.dumps(kw["messages"], ensure_ascii=False), schema)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=answer["text"])],
                                   stop_reason="end_turn", model=answer["model"])
        auths = self.auths()
        owner_only = bool(self.api_key) and not self.key_allowed
        if not auths:
            if owner_only:
                raise RuntimeError(f"no Claude subscription token in OpenClaw's state, and the API key is only for "
                                   f"the owner's account (not user {self.user_id})")
            raise RuntimeError("no Anthropic credentials: no subscription token in OpenClaw's state "
                               "and ANTHROPIC_API_KEY is not set")
        for i, auth in enumerate(auths):
            client = self.client(auth)
            req = subscription_request(kw) if auth.kind == "subscription" else kw
            try:
                if stream:
                    with client.beta.messages.stream(**req) as s:
                        msg = s.get_final_message()
                else:
                    msg = client.beta.messages.create(**req)
            except Exception as exc:
                if auth.kind == "subscription" and i + 1 < len(auths) and _fall_back(exc):
                    log.warning("%s: subscription answered %s, falling back to the API key",
                                what, getattr(exc, "status_code", type(exc).__name__))
                    continue
                if auth.kind == "subscription" and owner_only and _fall_back(exc):
                    status = getattr(exc, "status_code", type(exc).__name__)
                    log.warning("%s: subscription answered %s; no API key fallback for user %s", what, status, self.user_id)
                    raise RuntimeError(f"Claude subscription answered {status}; the API key is only for the "
                                       f"owner's account") from exc
                log.warning("%s via %s failed: %s", what, auth.kind, exc)
                raise
            log.info("%s (%s) answered via %s", what, kw.get("model"), auth.kind)
            return msg
        raise AssertionError("unreachable")
