# SPDX-License-Identifier: AGPL-3.0-only
"""Turn an ElevenLabs Scribe diarized response into speaker turns."""

from __future__ import annotations

from dataclasses import dataclass, field

# A pause this long inside one speaker's turn starts a new paragraph, so a long
# monologue doesn't become one unreadable block.
PARAGRAPH_GAP_S = 3.0


@dataclass
class Turn:
    speaker: int  # 1-based, numbered by first appearance
    start: float
    end: float
    text: str
    # Scribe word indices of the turn's first and last real word: a line's stable identity (re-renders,
    # merges and other lines' corrections never shift them; only a new transcription does).
    w0: int = -1
    w1: int = -1
    by: str | None = field(default=None, compare=False)  # "user"/"suggestion": a line whose speaker was set by hand


def speaker_merges(payload: dict) -> dict[str, str]:
    """Scribe speaker ids folded into another one (decided by our voice models, see voices.merge_speakers)."""
    merges = payload.get("speaker_merges")
    return dict(merges) if isinstance(merges, dict) else {}


def _sid(w: dict, merges: dict[str, str]) -> str | None:
    if not isinstance(w.get("text"), str) or w.get("type") in ("audio_event", "spacing"):
        return None
    sid = w.get("speaker_id")
    seen = set()
    while sid in merges and sid not in seen:
        seen.add(sid)
        sid = merges[sid]
    return sid


def speaker_ids(payload: dict, apply_merges: bool = True) -> dict[int, str]:
    """Speaker number (as in build_turns) -> Scribe speaker id."""
    merges = speaker_merges(payload) if apply_merges else {}
    out: dict[str, int] = {}
    for w in payload.get("words") or []:
        sid = _sid(w, merges)
        if sid is not None:
            out.setdefault(sid, len(out) + 1)
    return {n: sid for sid, n in out.items()}


def override_index(overrides) -> dict[int, int]:
    """Word index -> position in `overrides` (line_overrides of voices.json; later entries win)."""
    out: dict[int, int] = {}
    for k, o in enumerate(overrides or ()):
        for i in range(int(o["w0"]), int(o["w1"]) + 1):
            out[i] = k
    return out


def build_turns(payload: dict, apply_merges: bool = True, overrides: list[dict] | None = None) -> list[Turn]:
    """Speaker turns, numbered by first appearance. Scribe speakers listed in the payload's
    `speaker_merges` count as the speaker they were merged into.

    overrides: lines whose speaker the user set ({"w0", "w1", "speaker", "by"?}, word indices inclusive).
    Numbering stays that of Scribe's speakers; an overridden line is always a turn of its own, so it
    keeps its identity (w0, w1) whatever happens around it."""
    words = payload.get("words") or []
    merges = speaker_merges(payload) if apply_merges else {}
    speakers: dict[str, int] = {}
    for w in words:  # numbering never depends on corrections
        if isinstance(w.get("text"), str) and (sid := _sid(w, merges)) is not None:
            speakers.setdefault(sid, len(speakers) + 1)
    forced = override_index(overrides)
    turns: list[Turn] = []
    pending = ""
    last_word_end: float | None = None
    last_override: int | None = None
    for i, w in enumerate(words):
        text = w.get("text")
        if not isinstance(text, str):
            continue
        # Audio events ("[laughter]") and spacing carry their own speaker_id;
        # only real words decide who is speaking.
        sid = _sid(w, merges)
        start = float(w.get("start") or 0.0)
        end = float(w.get("end") or start)
        if sid is None:
            if turns:
                turns[-1].text += text
            else:
                pending += text
            continue
        k = forced.get(i)
        n = int(overrides[k]["speaker"]) if k is not None else speakers[sid]
        same = bool(turns) and turns[-1].speaker == n and k == last_override
        long_pause = last_word_end is not None and start - last_word_end >= PARAGRAPH_GAP_S
        if same and not long_pause:
            turns[-1].text += text
            turns[-1].end = end
            turns[-1].w1 = i
        else:
            turns.append(Turn(n, start, end, pending + text, i, i,
                              (overrides[k].get("by") or "user") if k is not None else None))
            pending = ""
        last_word_end = end
        last_override = k
    for t in turns:
        t.text = " ".join(t.text.split())
    turns = [t for t in turns if t.text]
    if not turns:
        flat = " ".join(str(payload.get("text") or "").split())
        if flat:
            turns = [Turn(1, 0.0, 0.0, flat)]
    return turns


def speaker_count(turns: list[Turn]) -> int:
    return len({t.speaker for t in turns})


def hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def duration_label(seconds: float) -> str:
    s = int(round(seconds))
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def speaker_label(n: int, names: dict[int, str] | None = None, guesses: dict[int, str] | None = None) -> str:
    """Confirmed voice -> the name; otherwise "Speaker N", with the summarizer's unconfirmed guess if any."""
    if names and names.get(n):
        return names[n]
    if guesses and guesses.get(n):
        return f"Speaker {n} ({guesses[n]}?)"
    return f"Speaker {n}"


def render_plain(turns: list[Turn], names: dict[int, str] | None = None) -> str:
    """Transcript as given to the summarizer."""
    return "\n".join(f"[{hms(t.start)}] {speaker_label(t.speaker, names)}: {t.text}" for t in turns)


def render_markdown(turns: list[Turn], names: dict[int, str] | None = None,
                    guesses: dict[int, str] | None = None) -> str:
    return "\n\n".join(f"**[{hms(t.start)}] {speaker_label(t.speaker, names, guesses)}:** {t.text}" for t in turns)
