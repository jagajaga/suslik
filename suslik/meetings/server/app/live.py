# SPDX-License-Identifier: AGPL-3.0-only
"""Meetings from live transcripts (POST /v1/transcripts): the Suslik Mac app's live meeting assistant.

The Mac transcribes a call on device and keeps the transcript only: no audio exists anywhere, and none is
ever accepted here (JSON only; any field the model does not name, "audio" included, is refused). After the
call the Suslik gateway sends the segments (and usually a summary); this module turns them into an ordinary
job that the pipeline finishes like any recording, minus everything that needs audio:

  scribe.json   the segments as a Scribe-shaped payload (words with speaker_id and interpolated times), so
                build_turns and everything after it work unchanged. The owner's label (owner_speaker) is
                speaker 1, the other labels follow in order of first appearance.
  voices.json   no voiceprints; the owner's speaker is named with the owner's name (what "it's me" does for a
                speaker without a voiceprint), so the voice stage is skipped.
  summary.json  only when the body has a summary: used as is, the summarizer is not called.

meta.json: source "live", audio_ext "", recorded_at = started_at, and "live" {external_id, title,
owner_speaker, speakers {label: n}, participants, event}. data/index/<sha256("transcript:" + external_id)>
makes the request idempotent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .config import Settings
from .jobs import JobStore

MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_SEGMENTS = 20000

Short = Annotated[str, StringConstraints(max_length=300)]
Long = Annotated[str, StringConstraints(max_length=10000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Segment(Strict):
    speaker: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    start: float = Field(ge=0, le=48 * 3600)
    end: float = Field(ge=0, le=48 * 3600)
    text: Annotated[str, StringConstraints(max_length=4000)]

    @model_validator(mode="after")
    def _order(self):
        if self.end < self.start:  # recognisers round; never lose a meeting over it
            self.end = self.start
        return self


class Attendee(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=320)] = ""


class Event(Strict):
    title: Short = ""
    start: AwareDatetime
    end: AwareDatetime
    location: Annotated[str, StringConstraints(max_length=1000)] | None = None
    attendees: list[Attendee] = Field(default_factory=list, max_length=500)


class Participant(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=320)] | None = None


class ActionItem(Strict):
    task: Long
    owner: Short = ""
    due: Short = ""


class SummarySpeaker(Strict):
    speaker: int | Annotated[str, StringConstraints(max_length=40)]  # a number, or a segment label ("them")
    name: Short = ""
    role: Short = ""
    evidence: Long = ""


class Summary(Strict):
    title: Short = ""
    description: Long = ""
    key_points: list[Long] = Field(default_factory=list, max_length=500)
    decisions: list[Long] = Field(default_factory=list, max_length=500)
    action_items: list[ActionItem] = Field(default_factory=list, max_length=500)
    speakers: list[SummarySpeaker] | None = Field(default=None, max_length=200)
    language: Annotated[str, StringConstraints(max_length=16)] | None = None


class LiveTranscript(Strict):
    external_id: Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9:._@-]+$")]
    source: Literal["live"]
    started_at: AwareDatetime
    duration_s: float = Field(ge=0, le=48 * 3600)
    language: Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{2,3}([-_][A-Za-z0-9]{2,8})?$")]
    title: Short | None = None
    owner_speaker: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)] = "me"
    segments: list[Segment] = Field(min_length=1, max_length=MAX_SEGMENTS)
    event: Event | None = None
    participants: list[Participant] | None = Field(default=None, max_length=500)
    summary: Summary | None = None


def index_key(external_id: str) -> str:
    return hashlib.sha256(f"transcript:{external_id}".encode()).hexdigest()


def spoken(t: LiveTranscript) -> list[Segment]:
    """Segments with words, in transcript order."""
    return sorted((s for s in t.segments if s.text.split()), key=lambda s: (s.start, s.end))


def speaker_numbers(t: LiveTranscript) -> dict[str, int]:
    """Segment label -> speaker number: the owner's label is 1 when the owner says anything; the others
    follow in order of first appearance (as build_turns numbers them)."""
    labels = list(dict.fromkeys(s.speaker for s in spoken(t)))
    if t.owner_speaker in labels:
        labels.remove(t.owner_speaker)
        labels.insert(0, t.owner_speaker)
    return {label: n for n, label in enumerate(labels, 1)}


def scribe_payload(t: LiveTranscript, numbers: dict[str, int]) -> dict:
    """The segments as Scribe would have returned them: one word entry per word (times interpolated across
    its segment by length), spacing entries between them. build_turns numbers speakers by first appearance,
    so when someone else speaks first, an empty word of the owner's at 0 s comes first (it makes no turn)."""
    words: list[dict] = []
    segments = spoken(t)
    owner = numbers.get(t.owner_speaker)
    if owner == 1 and segments and segments[0].speaker != t.owner_speaker:
        words.append({"text": "", "start": 0.0, "end": 0.0, "type": "word", "speaker_id": "speaker_0"})
    for seg in segments:
        sid = f"speaker_{numbers[seg.speaker] - 1}"
        tokens = seg.text.split()
        total = sum(len(w) for w in tokens)
        span, at = seg.end - seg.start, 0
        for i, token in enumerate(tokens):
            if words:
                words.append({"text": " ", "start": words[-1]["end"], "end": words[-1]["end"], "type": "spacing",
                              "speaker_id": sid})
            w0 = seg.start + span * at / total
            at += len(token)
            words.append({"text": token, "start": round(w0, 3), "end": round(seg.start + span * at / total, 3),
                          "type": "word", "speaker_id": sid})
    return {"language_code": t.language.lower(), "text": " ".join(s.text.strip() for s in segments),
            "words": words, "source": "live"}


def summary_json(t: LiveTranscript, numbers: dict[str, int]) -> dict | None:
    """The given summary in the summarizer's schema (summarize.SUMMARY_SCHEMA)."""
    s = t.summary
    if s is None:
        return None
    speakers = []
    for sp in s.speakers or []:
        n = sp.speaker if isinstance(sp.speaker, int) else (
            int(sp.speaker) if sp.speaker.strip().isdigit() else numbers.get(sp.speaker.strip()))
        if n and n in numbers.values():
            speakers.append({"speaker": n, "name": sp.name, "role": sp.role, "evidence": sp.evidence})
    return {
        "title": s.title.strip() or (t.title or "").strip() or (t.event.title.strip() if t.event else "") or "Meeting",
        "description": s.description.strip(),
        "key_points": [p.strip() for p in s.key_points if p.strip()],
        "decisions": [p.strip() for p in s.decisions if p.strip()],
        "action_items": [{"task": a.task.strip(), "owner": a.owner.strip(), "due": a.due.strip()}
                         for a in s.action_items if a.task.strip()],
        "speakers": speakers,
        "language": re.split(r"[-_]", (s.language or "").strip() or t.language)[0].lower(),
    }


def event_json(e: Event | None) -> dict | None:
    if e is None:
        return None
    return {"title": e.title.strip(), "start": e.start.isoformat(), "end": e.end.isoformat(),
            "location": (e.location or "").strip(),
            "attendees": [{"name": a.name, "email": a.email.lower()} for a in e.attendees if a.name or a.email]}


def filename(t: LiveTranscript) -> str:
    """What the note's source_file says: no audio extension, nothing that looks like a recording."""
    return f"Live transcript {t.started_at:%Y-%m-%d %H.%M}"


def create_job(store: JobStore, settings: Settings, t: LiveTranscript) -> tuple[dict, bool]:
    """Register a live transcript. Returns (meta, created); created=False when external_id was seen before."""
    key = index_key(t.external_id)
    numbers = speaker_numbers(t)
    if not numbers:
        raise ValueError("the transcript has no words")
    files = {"scribe.json": scribe_payload(t, numbers)}
    voices = {"speakers": {}, "overrides": {}, "written": {}}
    if t.owner_speaker in numbers:
        voices["overrides"]["1"] = settings.owner_name
    files["voices.json"] = voices
    summary = summary_json(t, numbers)
    if summary is not None:
        files["summary.json"] = summary
    live = {"external_id": t.external_id, "title": (t.title or "").strip() or None, "owner_speaker": t.owner_speaker,
            "speakers": numbers, "event": event_json(t.event),
            "participants": [{"name": p.name, "email": (p.email or "").lower() or None} for p in t.participants or []],
            "summary_given": summary is not None, "segments": len(t.segments)}
    with store.lock:
        existing = store.by_sha(key)
        if existing and (meta := store.read(existing)):
            return meta, False
        job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        d = store.dir(job_id)
        d.mkdir(parents=True)
        for name, data in files.items():  # checkpoints first: the worker only sees the job once meta.json exists
            tmp = d / f".{name}.tmp"
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
            os.replace(tmp, d / name)
        meta = {
            "id": job_id, "sha256": key, "filename": filename(t), "size": 0,
            "recorded_at": t.started_at.isoformat(), "audio_ext": "", "received_at": time.time(),
            "status": "queued", "attempts": 0, "next_attempt_at": 0, "error": None,
            "source": "live", "duration_s": float(t.duration_s) or None, "live": live,
        }
        store.write(meta)
        (store.index / key).write_text(job_id)
    store.wake.set()
    return meta, True

