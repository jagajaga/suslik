# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's Claude subscription, as every Claude caller in the stack uses it: the meetings server (llm.py) and
the graph feeders (graphiti-feeder/subscription_llm.py, which mount this file read-only).

The token is the one the bot's OpenClaw keeps (its SQLite state, table config_machine_state, state_key
'authProfiles.store', profiles['anthropic:manual']['token']), read read-only and re-read whenever the database
changes, so a token OpenClaw refreshes is picked up without a restart. A subscription request is authorised with
`Authorization: Bearer`, needs the oauth beta, and its system prompt must open with the Claude Code identity; the
real instructions follow as a second system block.

Standard library only: the feeders import it outside the meetings package.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("suslik.claude_subscription")

IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
OAUTH_BETA = "oauth-2025-04-20"
PROFILE = "anthropic:manual"
STATE_KEY = "authProfiles.store"


class TokenStore:
    """The subscription token from OpenClaw's SQLite state; None when the file, the profile or the token is missing
    or expired. Read again only when the database (or its WAL) changed."""

    def __init__(self, db: Path | None, profile: str = PROFILE):
        self.db = Path(db) if db else None
        self.profile = profile
        self._sig: tuple | None = None
        self._token: str | None = None
        self._expires: float | None = None
        self._lock = threading.Lock()

    def _signature(self) -> tuple | None:
        sig = []
        for p in (self.db, Path(f"{self.db}-wal")):
            try:
                st = p.stat()
            except OSError:
                if p == self.db:
                    return None
                continue
            sig.append((st.st_mtime_ns, st.st_size))
        return tuple(sig)

    def _read(self) -> tuple[str | None, float | None]:
        uri = f"file:{self.db}?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True, timeout=5)
        except sqlite3.Error as exc:
            log.warning("subscription token: cannot open %s: %s", self.db, exc)
            return None, None
        try:
            row = con.execute("SELECT value_json FROM config_machine_state WHERE state_key = ?",
                              (STATE_KEY,)).fetchone()
        except sqlite3.Error as exc:
            log.warning("subscription token: cannot read %s: %s", self.db, exc)
            return None, None
        finally:
            con.close()
        try:
            profile = json.loads(row[0])["profiles"][self.profile] if row else None
        except (ValueError, KeyError, TypeError):
            profile = None
        token = (profile or {}).get("token") if isinstance(profile, dict) else None
        if not isinstance(token, str) or not token.strip():
            return None, None
        expires = profile.get("expires")
        return token.strip(), (float(expires) / 1000 if isinstance(expires, (int, float)) and expires else None)

    def token(self, now: float | None = None) -> str | None:
        if self.db is None:
            return None
        with self._lock:
            sig = self._signature()
            if sig is None:
                self._sig, self._token, self._expires = None, None, None
                return None
            if sig != self._sig:
                self._token, self._expires = self._read()
                self._sig = sig
            if self._token and self._expires is not None and self._expires <= (now or time.time()):
                return None  # expired: OpenClaw has not refreshed it (yet)
            return self._token



def subscription_request(kw: dict) -> dict:
    """A request made fit for the subscription: the Claude Code identity as the first system block, the oauth
    beta added to any betas the request names (a per-request `betas` replaces the client's anthropic-beta header)."""
    out = dict(kw)
    system = kw.get("system")
    blocks: list[Any] = [{"type": "text", "text": IDENTITY}]
    if isinstance(system, str) and system:
        blocks.append({"type": "text", "text": system})
    elif isinstance(system, list):
        blocks.extend(system)
    out["system"] = blocks
    if kw.get("betas"):
        out["betas"] = [*kw["betas"], *([] if OAUTH_BETA in kw["betas"] else [OAUTH_BETA])]
    return out
