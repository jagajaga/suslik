# SPDX-License-Identifier: AGPL-3.0-only
"""Discuss recordings with the owner's Telegram bot.

"Discuss in Telegram" in the app asks ``POST /v1/discussions/open`` first: the server opens a topic named after
the recordings in the bot chat (private chats with the bot's threaded mode), posts their context there (ending
``ref: discuss-<id>``) and remembers topic -> recordings; only then does the app open the bot chat
(``https://t.me/<bot>``, no start payload, so no ``/start`` message). ``GET /v1/discussions/threads/{thread_id}``
tells the bot what a message in that topic is about.

Older apps opened ``https://t.me/<bot>?start=<payload>`` instead; Telegram sends ``/start <payload>`` and the bot's
``meeting-discuss`` skill passes it to the same endpoint (``{"payload": …}``) or resolves it here
(``GET /v1/discussions/{payload}``, ``POST /v1/discussions/{payload}/thread``).

- One recording: ``rec_<compact job id>`` (the job id without its hyphens).
- A selection: a short-lived handle stored on the server, ``d_<id>``.
- Fallback (no deep link): the server sends the bot chat a message ending ``ref: discuss-<id>``, and the
  skill resolves replies to it the same way.

Telegram allows at most 64 characters from ``[A-Za-z0-9_-]`` in a start parameter.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import string
import time
from pathlib import Path

PAYLOAD_MAX = 64
PAYLOAD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TTL_S = 7 * 24 * 3600
MAX_RECORDINGS = 25
ID_LEN = 10
_ALPHABET = string.ascii_letters + string.digits
_ID_RE = re.compile(r"^[A-Za-z0-9]{%d}$" % ID_LEN)
_JOB_RE = re.compile(r"^(\d{8})-(\d{6})-([0-9a-f]{8})$")
_COMPACT_RE = re.compile(r"^(\d{8})(\d{6})([0-9a-f]{8})$")
_ANY_JOB_RE = re.compile(r"^[0-9A-Za-z-]{8,64}$")


class DiscussError(ValueError):
    """A payload or handle request that cannot be served; ``status`` is the HTTP status to answer with."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def valid_payload(payload: str) -> bool:
    return bool(PAYLOAD_RE.fullmatch(payload or ""))


def compact_job_id(job_id: str) -> str:
    """``20261005-152926-0d04c7ba`` -> ``202610051529260d04c7ba``; any other id stays as it is."""
    m = _JOB_RE.fullmatch(job_id)
    return "".join(m.groups()) if m else job_id


def expand_job_id(compact: str) -> str:
    m = _COMPACT_RE.fullmatch(compact)
    return "-".join(m.groups()) if m else compact


def recording_payload(job_id: str) -> str:
    payload = "rec_" + compact_job_id(job_id)
    if not valid_payload(payload):
        raise DiscussError(400, f"recording id cannot be used in a Telegram link: {job_id!r}")
    return payload


def handle_payload(handle_id: str) -> str:
    return "d_" + handle_id


def bot_url(bot: str, payload: str) -> str:
    if not valid_payload(payload):
        raise DiscussError(400, "invalid start payload")
    return f"https://t.me/{bot}?start={payload}"


def chat_url(bot: str) -> str:
    """The bot chat itself, no start payload: opening it sends nothing (the topic is already there)."""
    return f"https://t.me/{bot}"


def parse_payload(payload: str) -> tuple[str, str]:
    """("rec", job id) or ("d", handle id). Accepts what the bot may pass on: ``rec_…``, ``d_…``,
    ``discuss-…`` (the fallback message's ref) and a leading ``/start``."""
    p = (payload or "").strip()
    if p.lower().startswith("/start"):
        p = p[len("/start"):].strip()
    if p.lower().startswith("ref:"):
        p = p[4:].strip()
    if p.startswith("discuss-"):
        p = "d_" + p[len("discuss-"):]
    if not valid_payload(p):
        raise DiscussError(400, "not a discussion payload")
    if p.startswith("rec_"):
        job = expand_job_id(p[4:])
        if not _ANY_JOB_RE.fullmatch(job):
            raise DiscussError(400, "not a recording id")
        return "rec", job
    if p.startswith("d_"):
        hid = p[2:]
        if not _ID_RE.fullmatch(hid):
            raise DiscussError(400, "not a discussion id")
        return "d", hid
    raise DiscussError(400, "payload must start with rec_ or d_")


class Discussions:
    """Handles for a selection of recordings: ``<data>/discussions/<id>.json``, expiring after ``ttl_s``."""

    def __init__(self, root: Path, ttl_s: float = TTL_S):
        self.root = root
        self.ttl_s = ttl_s

    def _path(self, hid: str) -> Path:
        return self.root / f"{hid}.json"

    def mint(self, recording_ids: list[str], now: float | None = None) -> dict:
        now = time.time() if now is None else now
        ids = normalize_ids(recording_ids)
        self.root.mkdir(parents=True, exist_ok=True)
        self.purge(now)
        while True:
            hid = "".join(secrets.choice(_ALPHABET) for _ in range(ID_LEN))
            if not self._path(hid).exists():
                break
        rec = {"id": hid, "recording_ids": ids, "created_at": now, "expires_at": now + self.ttl_s}
        tmp = self._path(hid).with_suffix(".tmp")
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, self._path(hid))
        return rec

    def get(self, hid: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        if not _ID_RE.fullmatch(hid or ""):
            raise DiscussError(404, "unknown discussion")
        try:
            rec = json.loads(self._path(hid).read_text())
        except (OSError, ValueError):
            raise DiscussError(404, "unknown discussion")
        if rec.get("expires_at", 0) <= now:
            raise DiscussError(410, "this discussion link has expired; open it again from the app")
        return rec

    def drop(self, hid: str | None) -> None:
        """Forget a handle minted for a topic that Telegram then refused (no orphan left behind)."""
        if hid and _ID_RE.fullmatch(hid):
            self._path(hid).unlink(missing_ok=True)

    def purge(self, now: float) -> int:
        n = 0
        for p in self.root.glob("*.json"):
            try:
                if json.loads(p.read_text()).get("expires_at", 0) <= now:
                    p.unlink()
                    n += 1
            except (OSError, ValueError):
                continue
        return n


def normalize_ids(recording_ids) -> list[str]:
    """1..MAX_RECORDINGS distinct recording ids, order kept."""
    if not isinstance(recording_ids, list) or not recording_ids:
        raise DiscussError(400, "recording_ids must be a non-empty list")
    out: list[str] = []
    for r in recording_ids:
        if not isinstance(r, str) or not _ANY_JOB_RE.fullmatch(r):
            raise DiscussError(400, f"not a recording id: {r!r}")
        if r not in out:
            out.append(r)
    if len(out) > MAX_RECORDINGS:
        raise DiscussError(400, f"at most {MAX_RECORDINGS} recordings can be discussed at once")
    return out


def brief_line(rec: dict) -> str:
    """``2026-10-05 15:29 · Budget Q4 (Sasha, Petr)`` for the fallback message."""
    when = (rec.get("meeting_start") or "")[:16].replace("T", " ")
    who = ", ".join(p for p in rec.get("participants") or [] if p)
    out = rec.get("title") or "Untitled recording"
    if when:
        out = f"{when} · {out}"
    return f"{out} ({who})" if who else out


def fallback_message(hid: str, recs: list[dict]) -> str:
    lines = ["📎 Discussing:"] + [f"• {brief_line(r)}" for r in recs]
    lines += ["", "Reply to this message with what you'd like to know.", f"ref: discuss-{hid}"]
    return "\n".join(lines)


TOPIC_NAME_MAX = 128  # Telegram's limit for a forum topic name
REUSE_S = 600  # a repeated /start (double tap, retried tool call) within this window reuses the same topic
_SUMMARY_MAX = 600


def _clip(text: str, limit: int) -> str:
    chars = list(text)
    return text if len(chars) <= limit else "".join(chars[: limit - 1]).rstrip() + "…"


def topic_name(recs: list[dict]) -> str:
    """``📎 Budget Q4`` for one recording, ``📎 3 recordings: Budget Q4, Hiring, …`` for several."""
    titles = [(r.get("title") or "Untitled recording").strip() for r in recs]
    if len(titles) == 1:
        return _clip("📎 " + titles[0], TOPIC_NAME_MAX)
    return _clip(f"📎 {len(titles)} recordings: " + ", ".join(titles), TOPIC_NAME_MAX)


def thread_message(hid: str, recs: list[dict]) -> str:
    """The first message in a discussion topic: what is being discussed, and the ref the bot resolves."""
    if len(recs) == 1:
        r = recs[0]
        lines = ["📎 " + brief_line(r)]
        if r.get("description"):
            lines.append(_clip(r["description"], _SUMMARY_MAX))
    else:
        lines = [f"📎 Discussing {len(recs)} recordings:"] + [f"• {brief_line(r)}" for r in recs]
    lines += ["", "Ask me anything about it in this thread.", f"ref: discuss-{hid}"]
    return _clip("\n".join(lines[:-1]), 4000) + "\n" + lines[-1]


class Threads:
    """Which recordings a discussion topic is about: ``<data>/discussion_threads/<thread id>.json``.
    Kept without expiry (a few hundred bytes each), so a topic stays answerable after its link expires."""

    def __init__(self, root: Path):
        self.root = root

    @staticmethod
    def check_id(thread_id) -> int:
        if isinstance(thread_id, bool) or not isinstance(thread_id, (int, str)) or not str(thread_id).isdigit():
            raise DiscussError(400, "thread_id must be a positive integer")
        tid = int(thread_id)
        if not 1 < tid < 2**31:  # topic 1 is the General topic of a group, never a discussion
            raise DiscussError(400, "thread_id must be a positive integer")
        return tid

    def _path(self, tid: int) -> Path:
        return self.root / f"{tid}.json"

    def bind(self, thread_id, recording_ids: list[str], *, payload: str, name: str | None,
             handle: str | None = None, now: float | None = None) -> dict:
        tid = self.check_id(thread_id)
        rec = {"thread_id": tid, "recording_ids": normalize_ids(recording_ids), "payload": payload, "name": name,
               "handle": handle, "created_at": time.time() if now is None else now}
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self._path(tid).with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False))
        os.replace(tmp, self._path(tid))
        return rec

    def get(self, thread_id) -> dict:
        tid = self.check_id(thread_id)
        try:
            return json.loads(self._path(tid).read_text())
        except (OSError, ValueError):
            raise DiscussError(404, "not a discussion thread")

    def recent(self, recording_ids: list[str], now: float | None = None, within_s: float = REUSE_S) -> dict | None:
        """The topic opened for exactly these recordings in the last ``within_s`` seconds, if any."""
        now = time.time() if now is None else now
        best = None
        for p in self.root.glob("*.json"):
            try:
                rec = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if (rec.get("recording_ids") == recording_ids and rec.get("name")
                    and now - rec.get("created_at", 0) < within_s
                    and (best is None or rec["created_at"] > best["created_at"])):
                best = rec
        return best


class BotName:
    """The bot's @username for t.me links: TELEGRAM_BOT_USERNAME, else asked once from Telegram (getMe).
    A failed lookup is retried at most every ``retry_s`` seconds."""

    def __init__(self, configured: str | None, get_me=None, retry_s: float = 600):
        self.value = (configured or "").lstrip("@").strip() or None
        self.get_me = get_me
        self.retry_s = retry_s
        self._next_try = 0.0

    def get(self, now: float | None = None) -> str | None:
        if self.value or self.get_me is None:
            return self.value
        now = time.time() if now is None else now
        if now < self._next_try:
            return None
        self._next_try = now + self.retry_s
        try:
            name = (self.get_me() or {}).get("username")
        except Exception:  # noqa: BLE001 - no bot name only disables the feature
            return None
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_]{5,32}", name):
            self.value = name
        return self.value
