# SPDX-License-Identifier: AGPL-3.0-only
"""What the summarizer reads beyond the summary, for meetings summarized before it was asked for it.

A summary now carries `emoji` (one emoji for what the meeting was about; the apps show it, 🎙 when absent) and
`title_people` (the people the calendar event's title names, as names; suggest.py offers them for unknown
voices). Older summaries lack both: fill() asks the same model for them in small batches, off the request
path, and keeps the answer in the job's look.json (the summary itself stays as written, so nothing made from
its mtime is redone). The emoji also goes into the job's meta, so the recordings list reads it for free.
A failed call leaves the fields absent; the meeting is asked again after RETRY_S.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path

from .jobs import JobStore

log = logging.getLogger("suslik.meetings.looks")

LOOK_FILE = "look.json"
BATCH = 20
EVERY_S = 600
RETRY_S = 6 * 3600
MAX_EMOJI = 16  # characters: one emoji with its modifiers and joiners
_JOINER, _KEYCAP = "\u200d", "\u20e3"

SYSTEM = """You label recorded meetings for the person who recorded them. For each meeting you get its summary
and, when there was one, the title of the calendar event it happened during.

- emoji: one emoji for what the meeting was about (its topic or kind), as a person would pick it for a list
  of their meetings. Exactly one emoji, no text.
- title_people: the people the calendar event title names (as names, in the title's script, in the form a
  person is called by, not inflected), never the owner; [] when there is no title or it names no person.
  Companies, projects, places and event names are not people."""

SCHEMA = {
    "type": "object",
    "properties": {"meetings": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "emoji": {"type": "string"},
                       "title_people": {"type": "array", "items": {"type": "string"}}},
        "required": ["id", "emoji", "title_people"], "additionalProperties": False}}},
    "required": ["meetings"], "additionalProperties": False,
}

ModelCall = Callable[[str, str, dict], dict]  # (system, user, schema) -> parsed JSON


def _modifier(ch: str) -> bool:
    o = ord(ch)
    return 0xFE00 <= o <= 0xFE0F or 0x1F3FB <= o <= 0x1F3FF or 0xE0020 <= o <= 0xE007F or ch == _KEYCAP


def clean_emoji(value) -> str | None:
    """One emoji as the model gave it, or None: no letters, digits or spaces, one picture (a joined sequence
    such as 👩‍💻 or a flag counts as one), short."""
    s = str(value or "").strip()
    if not s or len(s) > MAX_EMOJI or s.isascii() or any(ch.isalnum() or ch.isspace() for ch in s):
        return None
    for part in s.split(_JOINER):
        bases = [ch for ch in part if not _modifier(ch)]
        flag = len(bases) == 2 and all(0x1F1E6 <= ord(ch) <= 0x1F1FF for ch in bases)
        if len(bases) != 1 and not flag:
            return None
    return s


def clean_people(value) -> list[str]:
    out = []
    for n in value if isinstance(value, list) else []:
        n = " ".join(str(n or "").split())
        if n and len(n) <= 80 and n not in out:
            out.append(n)
    return out[:8]


def load(d: Path) -> dict:
    try:
        return json.loads((d / LOOK_FILE).read_text()) or {}
    except (OSError, ValueError):
        return {}


def _summary(d: Path) -> dict:
    try:
        return json.loads((d / "summary.json").read_text()) or {}
    except (OSError, ValueError):
        return {}


def title_people(d: Path, meta: dict) -> list[str] | None:
    """The people the meeting's calendar title names, as the summarizer read them; None when it was not asked
    (an older summary, or a calendar event set after it)."""
    title = ((meta.get("calendar") or {}).get("title") or "").strip()
    s = _summary(d)
    if "title_people" in s and (s.get("_calendar_title", title) == title):
        return clean_people(s.get("title_people"))
    look = load(d)
    if "title_people" in look and look.get("calendar_title", "") == title:
        return clean_people(look.get("title_people"))
    return None


def needs(d: Path, meta: dict, now: float | None = None) -> bool:
    if meta.get("status") != "done":
        return False
    s = _summary(d)
    if not s or "_error" in s:
        return False
    look = load(d)
    failed_at = float(look.get("failed_at") or 0)
    if failed_at and failed_at > (now or time.time()) - RETRY_S:
        return False
    no_emoji = not clean_emoji(meta.get("emoji") or s.get("emoji") or look.get("emoji"))
    return no_emoji or title_people(d, meta) is None


def request(rows: list[tuple[str, dict, dict]], owner_names: list[str]) -> str:
    lines = [f"The owner (never one of title_people): {', '.join(owner_names) or 'unknown'}", ""]
    for job_id, meta, s in rows:
        title = ((meta.get("calendar") or {}).get("title") or "").strip()
        lines += [f"## {job_id}", f"summary title: {s.get('title') or ''}",
                  f"summary: {(s.get('description') or '')[:600]}",
                  f"calendar event title: {title}" if title else "calendar event title: (none)", ""]
    return "\n".join(lines)


def fill(store: JobStore, call: ModelCall | None, owner_names: list[str], state: dict, now: float | None = None,
         batch: int = BATCH) -> list[str]:
    """One batch of meetings without an emoji or a read of their calendar title (newest first). Returns the ids
    filled. Never raises: a failed call marks the batch failed_at and returns []."""
    now = now or time.time()
    if call is None or now - state.get("looks", 0) < EVERY_S:
        return []
    state["looks"] = now
    todo = []
    for meta in store.recent(100_000):
        d = store.dir(meta["id"])
        if needs(d, meta, now):
            todo.append((meta["id"], meta, _summary(d)))
            if len(todo) >= batch:
                break
    if not todo:
        return []
    try:
        raw = call(SYSTEM, request(todo, owner_names), SCHEMA)
    except Exception as exc:  # noqa: BLE001 - absent fields; asked again later
        log.warning("meeting looks: %d meetings failed: %s", len(todo), exc)
        for job_id, _meta, _s in todo:
            _write(store.dir(job_id), {**load(store.dir(job_id)), "failed_at": now})
        return []
    got = {str(m.get("id")): m for m in (raw or {}).get("meetings") or [] if isinstance(m, dict)}
    done = []
    for job_id, meta, _s in todo:
        d = store.dir(job_id)
        m = got.get(job_id)
        if m is None:
            _write(d, {**load(d), "failed_at": now})
            continue
        look = {"emoji": clean_emoji(m.get("emoji")), "title_people": clean_people(m.get("title_people")),
                "calendar_title": ((meta.get("calendar") or {}).get("title") or "").strip(), "at": now}
        _write(d, {k: v for k, v in look.items() if v is not None})
        if look["emoji"] and not meta.get("emoji"):
            store.update(job_id, emoji=look["emoji"])
        done.append(job_id)
    log.info("meeting looks: %d of %d meetings filled", len(done), len(todo))
    return done


def _write(d: Path, data: dict) -> None:
    tmp = d / (LOOK_FILE + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(d / LOOK_FILE)


def anthropic_call(model: str, claude) -> ModelCall:
    """claude: the llm.Claude the service already uses (subscription first, then the API key)."""
    def call(system: str, user: str, schema: dict) -> dict:
        msg = claude.message(what="meeting looks", model=model, max_tokens=8000, system=system,
                             messages=[{"role": "user", "content": user}],
                             output_config={"format": {"type": "json_schema", "schema": schema}})
        text = "".join(b.text for b in msg.content if b.type == "text")
        if not text.strip():
            raise RuntimeError(f"no answer (stop reason {msg.stop_reason})")
        return json.loads(text)
    return call
