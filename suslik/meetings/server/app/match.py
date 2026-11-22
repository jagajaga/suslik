# SPDX-License-Identifier: AGPL-3.0-only
"""Who is Speaker N: the summary's per-speaker guesses resolved to people.

The summary already reads the whole transcript and, per speaker, gives a name when the talk supports it ("Дима?" and
then they speak, "как Ваня Петров говорит") with the evidence. Those names are short, Russian or partial; the
calendar invite has the real names ("Jordan Patel"). One more model call maps each guess to an invitee or a
known person, with a confidence, so the People tab can say "Likely Jordan Patel · 90%" and the owner confirms
with one tap. Nothing is named automatically: a wrong name would teach the voice bank a wrong voice for every later
meeting, so a match is only ever a suggestion until the owner confirms it.

Stored per meeting in matches.json next to summary.json, and recomputed when the summary changes.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Callable

MATCH_FILE = "matches.json"
SUGGEST_MIN = 0.5  # below this a match is not shown at all

SYSTEM = """You identify the speakers of a recorded meeting.

You get, per speaker of the meeting that has no name yet: its number, the name a reader of the transcript guessed
(often a short or Russian form like "Дима", "Ваня", "Вова", or "" when nothing in the talk supports a name), the
speaker's role, and the evidence for the guess. You also get the people of the meeting from the owner's Telegram group
for it, when there is one (their name, Telegram name and username, and which calendar invitee each is, with why), the
people invited to the calendar event, and the names of people the owner already knows.

For each speaker with a non-empty guess, return:
- name: the person's full name. When the guess is clearly one of the Telegram group's people, use their name exactly as
  listed there (the part before the brackets): Ваня Петров -> the member who is invitee "Ivan Petrov"; a short form
  (Дима, Ваня, Влад, Вова, Ян) only when exactly one member fits it. Else, when it is clearly an invitee, the invitee's
  name exactly as written; else a known person's name exactly as written; else the best full form of the guess.
- invitee: the invitee string exactly as given, or "" when the person is not an invitee.
- confidence: 0..1, how sure the identification is. High (0.85-0.95) only for a self-introduction, being called by
  full or unambiguous name right before speaking, or an unambiguous reference. Lower it when a short name fits two
  people (two Dmitrys), when the evidence is indirect, or when the reader noted mixed diarization.
- evidence: the evidence, kept short (quote with who said it).
Never give the same person to two speakers unless the evidence says one person was split; then give the clearer one
the higher confidence. Skip the meeting's owner. Return nothing for a speaker whose guess is ""."""

SCHEMA = {
    "type": "object",
    "properties": {"matches": {"type": "array", "items": {
        "type": "object",
        "properties": {"speaker": {"type": "integer"}, "name": {"type": "string"}, "invitee": {"type": "string"},
                       "confidence": {"type": "number"}, "evidence": {"type": "string"}},
        "required": ["speaker", "name", "invitee", "confidence", "evidence"], "additionalProperties": False}}},
    "required": ["matches"], "additionalProperties": False,
}

ModelCall = Callable[[str, str, dict], dict]  # (system, user, schema) -> parsed JSON


def anthropic_call(model: str, claude) -> ModelCall:
    """claude: the llm.Claude that picks the credentials (subscription first)."""
    def call(system: str, user: str, schema: dict) -> dict:
        last = None
        for _ in range(2):  # one retry: an empty or cut answer now and then
            msg = claude.message(what="speaker matching", model=model, max_tokens=16000, system=system,
                                 messages=[{"role": "user", "content": user}],
                                 output_config={"format": {"type": "json_schema", "schema": schema}})
            text = "".join(b.text for b in msg.content if b.type == "text")
            if text.strip():
                return json.loads(text)
            last = msg.stop_reason
        raise RuntimeError(f"speaker matching got no answer (stop reason {last})")
    return call


def request(guesses: list[dict], unnamed: set[int], invitees: list[str], known: list[str], owner: str,
            owner_names: set[str] = frozenset(), members=()) -> str | None:
    """The model's input, or None when there is nothing to match (no unnamed speaker has a guess but the owner's)."""
    skip = {owner.lower(), *owner_names}
    rows = [g for g in guesses if int(g.get("speaker", -1)) in unnamed and (g.get("name") or "").strip()
            and g["name"].strip().lower() not in skip]
    if not rows:
        return None
    lines = [f"Owner of the meeting (skip): {owner}", "", "Speakers without a name:"]
    for g in rows:
        lines.append(f"- Speaker {int(g['speaker'])}: guess \"{g['name'].strip()}\"; role: {g.get('role', '')}; "
                     f"evidence: {g.get('evidence', '')}")
    if members:
        lines += ["", f"People of this meeting (Telegram group: {', '.join(sorted({m.group for m in members}))}):"]
        for m in members:
            tg = m.name + (f", @{m.username}" if m.username else "")
            tie = f"; calendar invitee \"{m.invitee}\": {m.why}" if m.invitee else ""
            lines.append(f"- {m.label} [Telegram: {tg}{tie}]")
    lines += ["", "Invitees:"] + [f"- {i}" for i in invitees] + ["", "Known people:"] + [f"- {k}" for k in known[:400]]
    return "\n".join(lines)


def _member_for(name: str, invitee: str, members) -> object | None:
    """The Telegram group member the model named (by their listed name, Telegram name or calendar invitee)."""
    n, i = name.strip().casefold(), invitee.strip().casefold()
    for m in members:
        if n and n in (m.label.casefold(), m.name.casefold()):
            return m
    for m in members:
        if m.invitee and (n == m.invitee.casefold() or (i and i == m.invitee.casefold())):
            return m
    return None


def clean(raw: dict, unnamed: set[int], invitees: list[str], owner_names: set[str], members=()) -> dict[int, dict]:
    """The model's answer, checked: only unnamed speakers, a name and evidence required, invitees exact, confidence
    clamped, the owner never, one person per speaker (a second speaker given the same person keeps half its score).
    A match that is one of the meeting's Telegram group members takes their registry name, person and contact."""
    inv = {i.strip().lower(): i for i in invitees}
    out: dict[int, dict] = {}
    for m in sorted((raw or {}).get("matches") or [], key=lambda m: -float(m.get("confidence") or 0)):
        try:
            n = int(m.get("speaker"))
        except (TypeError, ValueError):
            continue
        name = (m.get("name") or "").strip()
        evidence = (m.get("evidence") or "").strip()
        if n not in unnamed or n in out or not name or not evidence or name.lower() in owner_names:
            continue
        conf = max(0.0, min(1.0, float(m.get("confidence") or 0)))
        invitee = inv.get((m.get("invitee") or "").strip().lower(), "")
        member = _member_for(name, m.get("invitee") or "", members)
        if member is not None:
            name = member.label
        else:
            name = invitee or name
        key = (member.person_id or f"tg:{member.id}") if member is not None else name.lower()
        if any(o.get("_key") == key for o in out.values()):
            conf = round(conf / 2, 2)
        if conf < SUGGEST_MIN:
            continue
        row = {"name": name, "invitee": bool(invitee or (member is not None and member.invitee)), "confidence": round(conf, 2),
               "evidence": evidence[:300], "_key": key}
        if member is not None:
            row["telegram"] = {"id": member.id, "name": member.name, "username": member.username}
            if member.person_id:
                row["person_id"] = member.person_id
            if member.invitee:
                row["calendar"] = {"invitee": member.invitee, "why": member.why}
        out[n] = row
    for row in out.values():
        row.pop("_key", None)
    return out


def load(job_dir: Path, summary_mtime: float) -> dict[int, dict] | None:
    """Stored matches when they were made from this summary, else None."""
    try:
        d = json.loads((job_dir / MATCH_FILE).read_text())
    except (OSError, ValueError):
        return None
    if abs(float(d.get("summary_mtime", -1)) - summary_mtime) > 1e-6:
        return None
    return {int(k): v for k, v in (d.get("matches") or {}).items()}


def compute(job_dir: Path, summary: dict, summary_mtime: float, unnamed: set[int], invitees: list[str],
            known: list[str], owner: str, owner_names: set[str], call: ModelCall, members=()) -> dict[int, dict]:
    user = request(summary.get("speakers") or [], unnamed, invitees, known, owner, owner_names, members)
    matches = clean(call(SYSTEM, user, SCHEMA), unnamed, invitees, owner_names, members) if user else {}
    tmp = job_dir / (MATCH_FILE + ".tmp")
    tmp.write_text(json.dumps({"summary_mtime": summary_mtime, "matches": {str(k): v for k, v in matches.items()}},
                              ensure_ascii=False))
    tmp.replace(job_dir / MATCH_FILE)
    return matches


_running: set[str] = set()
_lock = threading.Lock()


def start(job_id: str, work: Callable[[], object], log) -> bool:
    """Runs [work] once at a time per meeting in the background; False when it is already running."""
    with _lock:
        if job_id in _running:
            return False
        _running.add(job_id)

    def run():
        try:
            work()
        except Exception:  # noqa: BLE001 - a suggestion is a bonus; the meeting stays as it is
            log.exception("speaker matching failed for %s", job_id)
        finally:
            with _lock:
                _running.discard(job_id)
    threading.Thread(target=run, name=f"match-{job_id}", daemon=True).start()
    return True


def running(job_id: str) -> bool:
    with _lock:
        return job_id in _running
