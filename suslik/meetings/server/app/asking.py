# SPDX-License-Identifier: AGPL-3.0-only
"""Ask the owner on Telegram who an unknown recurring voice is.

The question is one voice message stitching together a few different clips of
that person (from different meetings where possible), captioned with where it
was heard and what was said. The owner replies to it in the bot chat; the bot's
`meeting-voices` skill turns the reply into POST /v1/voices/{id}/name (or /skip).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from . import speakers, suggest, vault, voices
from .jobs import JobStore
from .telegram import TelegramError, voice_forbidden

log = logging.getLogger("suslik.meetings.asking")

QUESTIONS_PER_DAY = 3
QUIET_HOURS = (22, 9)            # no questions from 22:00 to 09:00 local time
MIN_SPEECH_S = 20.0              # only ask about voices with enough speech to recognise later
OPEN_WAIT_S = 20 * 3600          # an unanswered question holds back the next one this long
REASK_S = 14 * 24 * 3600         # don't ask about the same voice again for two weeks
SKIP_S = 30 * 24 * 3600          # "skip" silences a voice for a month
CLIPS = 3
CLIP_MIN_S, CLIP_MAX_S = 3.0, 8.0
GAP_S = 0.7                      # silence after each clip in the stitched question
VOICE_REPROBE_S = 30 * 24 * 3600  # after Telegram refused voice messages, send audio files; try voice again monthly
SEND_BACKOFF_S = (3600, 3 * 3600, 6 * 3600, 24 * 3600)  # a question that could not be sent: wait, don't loop


@dataclass
class Clip:
    audio: Path
    start: float
    duration: float
    quote: str
    title: str
    when: datetime


def load_state(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {"asked": {}, "sent": [], "open": None}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def speech_seconds(store: JobStore, pid: str) -> float:
    total = 0.0
    for job, n in speakers.meetings_of(store, pid):
        v = speakers.load_voices(store.dir(job)) or {}
        total += float(v.get("speakers", {}).get(n, {}).get("seconds") or 0)
    return total


def voice_index(store: JobStore) -> dict[str, dict]:
    """One pass over all meetings: person -> {"jobs": set, "seconds": float}."""
    index: dict[str, dict] = {}
    for job, found in speakers.speaker_map(store).items():
        for n, pid, seconds in found:
            if pid:
                e = index.setdefault(pid, {"jobs": set(), "seconds": 0.0, "pairs": []})
                e["jobs"].add(job)
                e["pairs"].append((job, n))
                e["seconds"] += seconds
    return index


BORDER_WIDTH = 0.15  # how far from MATCH_THRESHOLD a voice still counts as undecided


def uncertainty(bank: voices.VoiceBank, pid: str, people: dict[str, dict] | None = None) -> float:
    """0..1: how undecided the bank is about this voice - close to the match threshold of someone the user
    knows (the owner or a named person), or torn between two of them. An answer settles exactly these."""
    people = bank.people if people is None else people
    sims = sorted((bank.similarity(pid, o) for o, p in people.items()
                   if o != pid and (p.get("owner") or p.get("name")) and p.get("samples")
                   and o not in people.get(pid, {}).get("not", [])), reverse=True)
    if not sims:
        return 0.0
    near = max(0.0, 1 - abs(sims[0] - voices.MATCH_THRESHOLD) / BORDER_WIDTH)
    torn = 1.0 if len(sims) > 1 and sims[1] >= voices.CLEARLY_NOT and sims[0] - sims[1] < voices.MATCH_MARGIN else 0.0
    return max(near, torn)


def candidates(store: JobStore, people: dict[str, dict], state: dict, now: float,
               index: dict[str, dict] | None = None, bank: voices.VoiceBank | None = None) -> list[str]:
    """Anonymous voices worth asking about, most informative first: an answer names every meeting of the
    voice, and counts double or triple when the bank is undecided about it (see uncertainty). `people`
    is the voice bank's people dict (or a copy); without `bank` only meetings and speech count."""
    index = voice_index(store) if index is None else index
    scored = []
    for pid, p in list(people.items()):
        if p.get("name") or p.get("owner") or float(p.get("skip_until", 0)) > now:
            continue
        if now - float(state["asked"].get(pid, 0)) < REASK_S:
            continue
        e = index.get(pid)
        if e and e["seconds"] >= MIN_SPEECH_S:
            u = uncertainty(bank, pid, people) if bank is not None else 0.0
            scored.append((len(e["jobs"]) * (1 + 2 * u), e["seconds"], pid))
    return [pid for _, _, pid in sorted(scored, reverse=True)]


def may_ask(state: dict, now: float, tz: str) -> bool:
    if float((state.get("send_failed") or {}).get("until", 0)) > now:
        return False
    hour = datetime.fromtimestamp(now, ZoneInfo(tz)).hour
    start, end = QUIET_HOURS
    if hour >= start or hour < end:
        return False
    if sum(1 for t in state["sent"] if now - t < 24 * 3600) >= QUESTIONS_PER_DAY:
        return False
    opened = state.get("open")
    return not (opened and now - opened["at"] < OPEN_WAIT_S)


def pick_clips(store: JobStore, pid: str, limit: int = CLIPS, only: tuple[str, int] | None = None) -> list[Clip]:
    """Longest turns of this person, spread across different meetings (newest first).
    `only=(job, n)` restricts to one meeting speaker (to hear a single sample)."""
    per_meeting: list[list[Clip]] = []
    for job, n in ([only] if only else reversed(speakers.meetings_of(store, pid))):
        d = store.dir(job)
        meta = store.read(job) or {}
        if not (d / "vault.json").exists() or not (d / "scribe.json").exists():
            continue
        placed = json.loads((d / "vault.json").read_text())
        audio = vault.audio_of(placed)
        if audio is None or not audio.exists():  # no audio: a live transcript has no clips to play
            continue
        turns = [t for t in speakers.meeting_turns(d, speakers.load_voices(d))
                 if t.speaker == n and t.end - t.start >= CLIP_MIN_S]
        turns.sort(key=lambda t: -(t.end - t.start))
        when = datetime.fromisoformat(meta["meeting_start"]) if meta.get("meeting_start") else datetime.now()
        clips = [Clip(audio, t.start, min(t.end - t.start, CLIP_MAX_S), t.text, placed.get("title", ""), when)
                 for t in turns[:limit]]
        if clips:
            per_meeting.append(clips)
    out: list[Clip] = []
    while per_meeting and len(out) < limit:  # round-robin: one clip from each meeting first
        for clips in list(per_meeting):
            if clips and len(out) < limit:
                out.append(clips.pop(0))
            if not clips:
                per_meeting.remove(clips)
    return out


def build_voice(clips: list[Clip], dest: Path) -> Path:
    """Stitch clips into one Telegram voice message (OGG/Opus), with short gaps between them."""
    args, filters = [], []
    for i, c in enumerate(clips):
        args += ["-ss", f"{c.start:.2f}", "-t", f"{c.duration:.2f}", "-i", str(c.audio)]
        filters.append(f"[{i}:a]aformat=sample_rates=48000:channel_layouts=mono,apad=pad_dur=0.7[a{i}]")
    chain = "".join(f"[a{i}]" for i in range(len(clips)))
    graph = ";".join(filters) + f";{chain}concat=n={len(clips)}:v=0:a=1[out]"
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args, "-filter_complex", graph, "-map", "[out]",
                    "-c:a", "libopus", "-b:a", "32k", str(dest)], check=True, timeout=300)
    return dest


def voice_m4a(src: Path, dest: Path) -> Path:
    """A built sample (OGG/Opus) as AAC in MP4, its index first so a player can start before the end arrives."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-c:a", "aac", "-b:a", "48k", "-ac", "1",
                    "-movflags", "+faststart", "-f", "mp4", str(dest)], check=True, timeout=300)
    return dest


def caption(bank: voices.VoiceBank, pid: str, clips: list[Clip], meetings: int, suggestions=()) -> str:
    lines = [f"🗣 Who is this? — {bank.anon_label(pid)}, heard in {meetings} meeting{'s' if meetings != 1 else ''}", ""]
    for i, c in enumerate(clips, 1):
        quote = c.quote if len(c.quote) <= 80 else c.quote[:77].rstrip() + "…"
        lines.append(f"{i}) {c.when:%b %d} «{c.title}»: “{quote}”")
    top = next(iter(suggestions), None)
    if top is not None:
        lines += ["", "💡 " + suggest.describe(top, bank.owner_name)]
        lines.append("Reply “yes” to accept, or with their name, “me”, or “skip”.")
    else:
        lines += ["", "Reply to this message with their name, “me”, or “skip”."]
    tail = f"ref: {pid}" + (f"\nsuggest: {top.name}" if top is not None else "")
    text = "\n".join(lines)
    room = 1024 - len(tail) - 2
    return (text if len(text) <= room else text[:room - 1] + "…") + "\n" + tail


def send_question(telegram, state: dict, voice: Path, text: str, title: str, duration_s: float, now: float) -> str:
    """Send the stitched clips as a voice message; if the owner's privacy settings forbid voice messages from
    the bot (remembered, re-probed monthly), as an audio file, else as a document. Same caption either way, so
    the bot's reply handling (`ref: voice-NNNN`) works unchanged. Returns how it was sent."""
    forbidden_at = state.get("voice_forbidden_at")
    if forbidden_at is None or now - float(forbidden_at) >= VOICE_REPROBE_S:
        try:
            telegram.send_voice(voice, caption=text)
            state.pop("voice_forbidden_at", None)
            return "voice"
        except TelegramError as exc:
            if not voice_forbidden(exc):
                raise
            log.warning("Telegram refuses voice messages from the bot; sending questions as audio files")
            state["voice_forbidden_at"] = now
    try:
        telegram.send_audio(voice, caption=text, title=title, duration_s=duration_s, performer="Suslik meetings",
                            mime="audio/ogg")
        return "audio"
    except TelegramError as exc:
        log.warning("sendAudio failed (%s); sending the question as a document", exc)
        telegram.send_document(voice, caption=text, mime="audio/ogg")
        return "document"


def ask(store: JobStore, settings, bank: voices.VoiceBank, telegram, state_path: Path, now: float | None = None,
        builder: Callable[[list[Clip], Path], Path] = build_voice, roster=None) -> str | None:
    """Send at most one question if the rules allow it. Returns the voice asked about."""
    now = now or time.time()
    state = load_state(state_path)
    if telegram is None or not may_ask(state, now, settings.meeting_tz):
        return None
    for pid in candidates(store, bank.people, state, now, bank=bank):
        clips = pick_clips(store, pid)
        if not clips:
            state["asked"][pid] = now  # nothing usable to play; look again in two weeks
            continue
        meetings = len({j for j, _ in speakers.meetings_of(store, pid)})
        hints = suggest.suggest(store, bank, pid, limit=1, roster=roster)
        title = f"Who is this? — {bank.anon_label(pid)}"
        length = sum(c.duration + GAP_S for c in clips)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                voice = builder(clips, Path(tmp) / f"{pid}.ogg")
                how = send_question(telegram, state, voice, caption(bank, pid, clips, meetings, hints), title,
                                    length, now)
        except Exception as exc:  # noqa: BLE001 - Telegram/ffmpeg down: back off instead of retrying every tick
            failed = state.get("send_failed") or {}
            n = int(failed.get("count", 0)) + 1
            wait = SEND_BACKOFF_S[min(n - 1, len(SEND_BACKOFF_S) - 1)]
            state["send_failed"] = {"count": n, "at": now, "until": now + wait, "error": str(exc)[:300]}
            save_state(state_path, state)
            log.warning("could not ask who %s is (%s); next try in %d min", pid, exc, wait // 60)
            return None
        state.pop("send_failed", None)
        state["asked"][pid] = now
        state["sent"] = [t for t in state["sent"] if now - t < 24 * 3600] + [now]
        state["open"] = {"pid": pid, "at": now}
        save_state(state_path, state)
        log.info("asked who %s is (%d clips, as %s)", pid, len(clips), how)
        return pid
    save_state(state_path, state)
    return None


def answered(state_path: Path, pid: str) -> None:
    state = load_state(state_path)
    if state.get("open") and state["open"]["pid"] == pid:
        state["open"] = None
        save_state(state_path, state)


def skip(bank: voices.VoiceBank, state_path: Path, pid: str, now: float | None = None) -> None:
    if pid not in bank.people:
        raise KeyError(pid)
    bank.people[pid]["skip_until"] = (now or time.time()) + SKIP_S
    bank.save()
    answered(state_path, pid)
