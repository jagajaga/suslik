# SPDX-License-Identifier: AGPL-3.0-only
"""The Anthropic client every Claude call goes through: the owner's Claude subscription first, the API key second.

How the subscription is read and asked (OpenClaw's token, the oauth beta, the Claude Code identity block) is
claude_subscription.py, shared with the graph feeders.

ANTHROPIC_API_KEY is used only when there is no subscription token, or the subscription answers 429 (its limit)
or 401 (a dead token). Every call logs which of the two answered.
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


@dataclass(frozen=True)
class Auth:
    kind: str  # "subscription" or "api-key"
    secret: str


def _fall_back(exc: Exception) -> bool:
    return isinstance(exc, (anthropic.RateLimitError, anthropic.AuthenticationError))


class Claude:
    """Makes beta Messages calls with the subscription when it can, else the API key."""

    def __init__(self, tokens: TokenStore | None, api_key: str | None,
                 make_client: Callable[..., Any] = anthropic.Anthropic):
        self.tokens = tokens
        self.api_key = api_key or None
        self.make_client = make_client

    @classmethod
    def from_env(cls, openclaw_db: Path | None) -> "Claude":
        return cls(TokenStore(openclaw_db), os.environ.get("ANTHROPIC_API_KEY"))

    def auths(self) -> list[Auth]:
        out = []
        token = self.tokens.token() if self.tokens is not None else None
        if token:
            out.append(Auth("subscription", token))
        if self.api_key:
            out.append(Auth("api-key", self.api_key))
        return out

    def client(self, auth: Auth):
        if auth.kind == "subscription":
            # auth_token given explicitly: the SDK then ignores ANTHROPIC_API_KEY in the environment.
            return self.make_client(auth_token=auth.secret, default_headers={"anthropic-beta": OAUTH_BETA})
        return self.make_client(api_key=auth.secret)

    def message(self, *, stream: bool = False, what: str = "claude", **kw):
        """client.beta.messages.create(**kw), or .stream(**kw) to its final message; the subscription first."""
        auths = self.auths()
        if not auths:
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
                log.warning("%s via %s failed: %s", what, auth.kind, exc)
                raise
            log.info("%s (%s) answered via %s", what, kw.get("model"), auth.kind)
            return msg
        raise AssertionError("unreachable")
