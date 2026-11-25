# SPDX-License-Identifier: AGPL-3.0-only
"""Meeting summary via Claude, as schema-constrained JSON."""

from __future__ import annotations

import json

from . import llm

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "owner": {"type": "string"},
                    "due": {"type": "string"},
                },
                "required": ["task", "owner", "due"],
                "additionalProperties": False,
            },
        },
        "speakers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "speaker": {"type": "integer"},
                    "name": {"type": "string"},
                    "role": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["speaker", "name", "role", "evidence"],
                "additionalProperties": False,
            },
        },
        "language": {"type": "string"},
        "emoji": {"type": "string"},
        "title_people": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "description", "key_points", "decisions", "action_items", "speakers", "language", "emoji",
                 "title_people"],
    "additionalProperties": False,
}

SYSTEM = """You summarize recorded real-life meetings for the person who recorded them.
The transcript comes from automatic speech recognition with automatic speaker
separation, so expect recognition errors and occasionally a speaker split in two.
Speakers recognised by their voice appear under their real name; the others
are labelled "Speaker N".

Write every field in the main language of the conversation (Russian stays
Russian, English stays English; for mixed conversations use the dominant one).

- title: 3-8 words naming what the meeting was about. No date, no quotes.
- description: 2-4 sentences: who met (as far as the transcript shows), what was
  discussed, and the outcome.
- key_points: the substantive points, most important first. Empty if trivial.
- decisions: what was actually agreed. Empty if nothing was decided.
- action_items: concrete follow-ups. owner and due are "" when not stated.
- speakers: one entry per speaker in the transcript; speaker is the number N
  (for a speaker shown by name, use the number of the "Speaker N" it replaced -
  see the header line). For named speakers repeat the name. For "Speaker N",
  name is the person's name only when the transcript supports it (they are addressed by
  name, introduce themselves, or are referred to unambiguously); otherwise "".
  role is a short description of how they take part. evidence quotes or
  paraphrases what the name is based on, "" when name is "".
- language: ISO 639-1 code of the main language.
- emoji: one emoji for what the meeting was about (its topic or kind), as a person
  would pick it for a list of their meetings. Exactly one emoji, no text.
- title_people: the people the calendar event title names (as names, in the
  title's script, in the form a person is called by, not inflected), never the
  owner; [] when there is no calendar event or its title names no person.
  Companies, projects, places and event names are not people."""


class SummaryError(RuntimeError):
    pass


def summarize(transcript: str, *, meeting_start: str, duration: str, claude: llm.Claude | None = None,
              speaker_key: str = "",
              model: str = "claude-opus-5-5", effort: str = "high", client=None) -> dict:
    """client: a ready Anthropic client to use as is (tests); otherwise `claude` picks the credentials."""
    user = (
        f"Meeting recorded {meeting_start}, duration {duration}.\n"
        f"{speaker_key}\n\n"
        f"<transcript>\n{transcript}\n</transcript>"
    )
    request = dict(
        model=model,
        max_tokens=32000,
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_config={
            "effort": effort,
            "format": {"type": "json_schema", "schema": SUMMARY_SCHEMA},
        },
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if client is not None:
        with client.beta.messages.stream(**request) as stream:
            message = stream.get_final_message()
    elif claude is not None:
        message = claude.message(stream=True, what="summary", **request)
    else:
        raise SummaryError("no Claude client")
    if message.stop_reason == "refusal":
        raise SummaryError(f"summary refused: {message.stop_details}")
    if message.stop_reason == "max_tokens":
        raise SummaryError("summary hit max_tokens")
    text = "".join(b.text for b in message.content if b.type == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise SummaryError(f"summary was not valid JSON: {exc}") from exc


def fallback_summary(turns_count: int, language: str) -> dict:
    """Used when Claude is unavailable after all retries, so the meeting still lands. Untitled: the pipeline
    titles it from what else is known of the meeting (pipeline.with_title)."""
    return {
        "title": "",
        "description": "Automatic summary unavailable; full transcript below.",
        "key_points": [], "decisions": [], "action_items": [], "speakers": [],
        "language": language or "",
    }
