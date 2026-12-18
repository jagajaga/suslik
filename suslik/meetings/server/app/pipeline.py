# SPDX-License-Identifier: AGPL-3.0-only
"""Recording -> transcript -> summary -> vault + PDF -> Telegram.

Every stage checkpoints into the job directory, so a retry resumes where the
last attempt stopped: Scribe and Claude are never paid twice and Telegram never
gets duplicates.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import subprocess
import tempfile
import threading
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from . import asking, channels, context, llm, looks, match, meetingdate, people, render, scribe, speakers, summarize, vault, voices
from .config import Settings
from .jobs import STAGE_REASONS, UNEXPECTED, JobStore
from .merge import link_new as link_live
from .telegram import Telegram, shrink_audio
from .transcript import build_turns, duration_label, render_plain, speaker_ids

log = logging.getLogger("suslik.meetings.pipeline")


@dataclass
class Deps:
    transcribe: Callable[[Path], dict]
    summarize: Callable[..., dict]
    telegram: Telegram | None
    write_pdf: Callable = render.write_pdf
    shrink: Callable = shrink_audio
    sleep: Callable[[float], None] = time.sleep
    embedders: dict = field(default_factory=dict)        # speaker-embedding models; empty = no voice recognition
    bank: voices.VoiceBank | None = None
    load_audio: Callable = voices.load_audio
    timeline: context.Timeline | None = None
    geocoder: context.Geocoder | None = None
    calendar: context.Calendar | None = None
    roster: context.Roster | None = None
    build_voice: Callable = asking.build_voice
    voice_m4a: Callable = asking.voice_m4a          # a built sample as AAC/MP4 (?format=m4a)
    people: people.People | None = None                   # the owner's people registry (the bot)
    match_call: Callable | None = None                    # speaker -> person matching (match.py); None = off
    look_call: Callable | None = None                     # emoji + title people of older meetings (looks.py)
    upcoming: context.Upcoming | None = None              # calendar-upcoming.jsonl: what is on now (live meetings)


class RecordingProblem(RuntimeError):
    """A failure the pipeline understands: `reason` says it in plain words (the message stays for the log)."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


NO_KEY = "Transcription is not set up: add the ElevenLabs API key in Settings ▸ Secrets."
NO_AUDIO = "The audio file is missing on the server, so there was nothing to turn into text."
NO_SPEECH = "No speech was heard in this recording."
OUT_OF_CREDITS = "The transcription service has run out of credits. The recording is kept and tried again every hour."


def plain_reason(exc: BaseException, stage: str | None) -> str:
    """Why a recording failed, in plain words, from what was caught: its type and its structured fields (an HTTP
    status, an errno), never its text. Anything else says the stage it stopped at."""
    if isinstance(exc, RecordingProblem):
        return exc.reason
    if is_quota_error(exc):
        return OUT_OF_CREDITS
    if isinstance(exc, scribe.ScribeError):
        if exc.status in (401, 403):
            return "The transcription service did not accept the ElevenLabs API key. Check it in Settings ▸ Secrets."
        if exc.status == 413:
            return "The recording is too large for the transcription service."
        if exc.status == 429:
            return "The transcription service was busy and turned the recording away."
        return "The transcription service had a problem on its side."
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError, ConnectionError)):
        return "The server could not reach the transcription service."
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "The server ran out of disk space."
    if isinstance(exc, subprocess.CalledProcessError):
        return "The audio file could not be read. It may be damaged or in a format Suslik can't open."
    return STAGE_REASONS.get(str(stage or ""), UNEXPECTED)


def default_deps(settings: Settings) -> Deps:
    tg = None
    if settings.telegram_bot_token and settings.telegram_chat_id:
        tg = Telegram(settings.telegram_bot_token, settings.telegram_chat_id,
                      api_base=settings.telegram_api_base)

    def _transcribe(path: Path) -> dict:
        if not settings.elevenlabs_api_key:
            raise RecordingProblem("ELEVENLABS_API_KEY is not set", NO_KEY)
        return scribe.transcribe(path, settings.elevenlabs_api_key, settings.scribe_model,
                                 diarization_threshold=settings.scribe_diarization_threshold)

    # Every meeting here is the owner's: the gateway lets no other account into the meetings service
    # (suslik/src/meetings-proxy.js and the live assistant answer 403), so its calls may use the owner's API key.
    claude = llm.Claude.from_env(settings.openclaw_db, user_id=llm.OWNER_USER_ID)

    def _summarize(text: str, **kw) -> dict:
        return summarize.summarize(text, claude=claude, model=settings.anthropic_model,
                                   effort=settings.summary_effort, **kw)

    embedders = voices.default_embedders(settings.voice_model_dir)
    bank = (voices.VoiceBank(settings.data_dir / "voices" / "bank.json", settings.owner_name, settings.owner_aliases)
            if embedders else None)
    timeline = context.Timeline(settings.timeline_dir) if settings.timeline_dir and settings.timeline_dir.is_dir() else None
    geocoder = context.Geocoder(settings.data_dir / "places.json")
    bot = settings.bot_data_dir if settings.bot_data_dir and settings.bot_data_dir.is_dir() else None
    contacts = context.Contacts(bot / "contacts.json") if bot else None
    calendar = context.Calendar(bot / "calendar-events.jsonl", contacts, settings.owner_emails) if bot else None
    upcoming = context.Upcoming(bot / "calendar-upcoming.jsonl", contacts, settings.owner_emails) if bot else None
    roster = context.Roster(settings.roster_path) if settings.roster_path else None
    registry = people.People(settings.people_code_dir, settings.people_db) if settings.people_code_dir else None
    return Deps(transcribe=_transcribe, summarize=_summarize, telegram=tg, embedders=embedders, bank=bank,
                match_call=match.anthropic_call(os.environ.get("MATCH_MODEL", "claude-sonnet-5"), claude),
                look_call=looks.anthropic_call(os.environ.get("LOOK_MODEL", "claude-sonnet-5"), claude),
                timeline=timeline, geocoder=geocoder, calendar=calendar, roster=roster, people=registry,
                upcoming=upcoming)


def _load(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def _save(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(path)


def probe_creation_time(audio: Path) -> str | None:
    """The recorder's creation_time tag (UTC, written at the end of the recording)."""
    try:
        return subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time", "-of", "default=nw=1:nk=1", str(audio)],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


OWNER_ZONE_WINDOW = timedelta(hours=24)


def owner_offset_near(store: JobStore | None, utc: datetime) -> timezone | None:
    """The UTC offset of the owner's own clock nearest to `utc` (within a day): a phone upload's recorded_at or a
    live transcript's start carries the offset of the device he had with him. None when no such recording is near."""
    if store is None:
        return None
    best: tuple[timedelta, timezone] | None = None
    for d in store.jobs.iterdir():
        meta = store.read(d.name) if d.is_dir() else None
        if not meta or meta.get("source") == "fireflies" or not meta.get("recorded_at"):
            continue
        try:
            t = datetime.fromisoformat(str(meta["recorded_at"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if t.tzinfo is None or t.utcoffset() is None:
            continue
        gap = abs(t - utc)
        if gap <= OWNER_ZONE_WINDOW and (best is None or gap < best[0]):
            best = (gap, timezone(t.utcoffset()))
    return best[1] if best else None


def fireflies_zone(utc: datetime, timeline_zone: str | None, store: JobStore | None, default_tz: str):
    """Where the owner was for an imported meeting (Fireflies knows only UTC): Timeline's zone, else the offset of
    his own recordings that day (named as MEETING_TZ when that zone had the same offset then), else MEETING_TZ.
    Returns (tzinfo, its name for meta.tz)."""
    if timeline_zone:
        return ZoneInfo(timeline_zone), timeline_zone
    offset = owner_offset_near(store, utc)
    if offset is not None:
        with contextlib.suppress(Exception):
            if utc.astimezone(ZoneInfo(default_tz)).utcoffset() == offset.utcoffset(None):
                return ZoneInfo(default_tz), default_tz
        return offset, str(offset)
    return ZoneInfo(default_tz), default_tz


def when_and_where(meta: dict, settings: Settings, deps: Deps, audio: Path | None, duration: float,
                   store: JobStore | None = None):
    """(meetingdate.When, context.Place | None) for a recording. `store` lets an imported meeting take the owner's
    zone from his own recordings around it."""
    embedded = meetingdate.parse_embedded(meta.get("embedded_end") or (probe_creation_time(audio) if audio and audio.exists() else None))
    timeline = deps.timeline

    def tz_at(utc):
        if timeline is None:
            return None
        return context.tz_of(timeline.place_at(utc) or timeline.day_place(utc.date()))

    ff_start = meetingdate.parse_embedded(meta.get("recorded_at")) if meta.get("source") == "fireflies" else None
    live_start = live_started_at(meta)
    if live_start is not None:
        # A live transcript: the owner's Mac said when it started, with its own UTC offset. The offset is
        # where the owner was; the zone name comes from the timeline / MEETING_TZ when it agrees with it.
        embedded = None
        utc = live_start.astimezone(timezone.utc)
        zone = tz_at(utc) or settings.meeting_tz
        try:
            same = utc.astimezone(ZoneInfo(zone)).utcoffset() == live_start.utcoffset()
        except Exception:  # noqa: BLE001 - an unknown zone name: the Mac's offset is all there is
            same = False
        if not same:
            zone = live_start.strftime("%z")
            zone = f"{zone[:3]}:{zone[3:]}"
        when = meetingdate.When(live_start.replace(tzinfo=None, microsecond=0), utc, "live", zone)
    elif ff_start is not None:
        # Fireflies knows when the meeting started (UTC); only the owner's local zone has to be worked out.
        embedded = None
        zone, name = fireflies_zone(ff_start, tz_at(ff_start), store, settings.meeting_tz)
        when = meetingdate.When(ff_start.astimezone(zone).replace(tzinfo=None, microsecond=0), ff_start,
                                "fireflies", name)
    else:
        when = meetingdate.resolve(meta["filename"], meta.get("recorded_at"), settings.meeting_tz,
                                   embedded_end=embedded, duration_s=duration, tz_at=tz_at,
                                   starts=bool(meta.get("channels")))
    place = None
    if timeline is not None and when.utc is not None:
        place = timeline.place_at(when.utc + timedelta(seconds=min(duration, 3600) / 2))  # mid-meeting
        if place is not None and deps.geocoder is not None:
            place = deps.geocoder.name(place)
    return when, place, embedded


def live_started_at(meta: dict) -> datetime | None:
    """A live transcript's start, offset-aware as the Mac sent it (None for any other meeting)."""
    if meta.get("source") != "live" or not meta.get("recorded_at"):
        return None
    try:
        t = datetime.fromisoformat(str(meta["recorded_at"]).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def probe_duration(audio: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(audio)],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.strip()
        return float(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def as_m4a(store: JobStore, meta: dict, audio: Path) -> tuple[dict, Path]:
    """A CAF upload (Apple's container) as .m4a: no browser, player but Apple's, or Telegram opens a CAF, and the vault
    keeps what everything opens. Always encoded: ffmpeg copies an Apple CAF's AAC into an .m4a without any sound in it,
    and reports no error. Returns the job and its new audio."""
    dest = audio.with_suffix(".m4a")
    if audio.exists():  # not there: an earlier attempt got as far as removing it
        tmp = audio.with_name("audio.part.m4a")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(audio), "-map", "0:a:0", "-map_metadata", "0",
                        "-c:a", "aac", "-b:a", "128k", str(tmp)], capture_output=True, timeout=3600, check=True)
        tmp.replace(dest)
        audio.unlink()
    return store.update(meta["id"], audio_ext=".m4a"), dest


def process(job_id: str, store: JobStore, settings: Settings, deps: Deps) -> dict:
    d = store.dir(job_id)
    meta = store.read(job_id)
    ext = meta.get("audio_ext") or ""
    # A live transcript (source "live") never has audio: its scribe.json, voices.json (and summary.json when
    # the Mac sent one) were written when it was created, so the stages that need audio are skipped.
    audio = d / f"audio{ext}" if ext else None
    if ext == ".caf":
        meta, audio = as_m4a(store, meta, audio)
        ext = audio.suffix
    placed_before = _load(d / "vault.json")
    rerun = bool(meta.get("retranscribe")) and placed_before is not None
    # A finished meeting being re-run: the upload is gone, the vault holds the audio.
    if audio is not None and (audio.exists() or placed_before is None):
        source = audio
    else:
        source = vault.audio_of(placed_before)
    has_audio = source is not None and source.exists()

    # 1. Transcript (Scribe v2, diarized)
    raw = _load(d / "scribe.json")
    if raw is None:
        if source is None:
            raise RecordingProblem("no transcript and no audio to transcribe", NO_AUDIO)
        store.update(job_id, stage="transcribing")
        raw = deps.transcribe(source)
        _save(d / "scribe.json", raw)
    if meta.get("channels") and has_audio and "channels" not in raw:  # a call recording: the sides say who spoke
        try:
            raw = channels.apply(raw, source)
            _save(d / "scribe.json", raw)
        except Exception:  # noqa: BLE001 - then the speakers are told apart by ear, as in any recording
            log.exception("could not read the two sides of %s", job_id)
    turns = build_turns(raw)
    if not turns:
        raise RecordingProblem("transcript is empty (no speech detected)", NO_SPEECH)
    language = raw.get("language_code") or ""

    duration = (probe_duration(source) if has_audio else None) or meta.get("duration_s") \
        or max((t.end for t in turns), default=0.0)
    when, place, embedded = when_and_where(meta, settings, deps, source, duration, store)
    start = when.local
    event = given_event(meta, settings, deps) or calendar_event(deps, when.utc, duration)
    store.update(job_id, duration_s=duration, meeting_start=start.isoformat(), date_source=when.source, tz=when.tz,
                 meeting_utc=when.utc.isoformat() if when.utc else None,
                 embedded_end=embedded.isoformat() if embedded else None,
                 place=place_dict(place) or event_place(event), calendar=event, calendar_checked=time.time(),
                 calendar_version=CALENDAR_MATCH_VERSION)
    try:  # a Live session and a recording of the same call: one meeting (merge.py)
        link_live(store, job_id)
    except Exception:  # noqa: BLE001 - linking is a bonus; the meeting itself must go on
        log.exception("linking %s with a Live session failed", job_id)
    meta = store.read(job_id)

    # 1b. Voices: merge Scribe speakers that are one voice, then link every speaker to a known person
    # or a new anonymous voice.
    if deps.bank is not None and deps.embedders and has_audio and speakers.load_voices(d) is None:
        store.update(job_id, stage="recognising voices")
        try:
            voices.refresh_owner(deps.bank, settings.owner_voice_dir, settings.data_dir / "voices" / voices.OWNER_CACHE,
                                 deps.embedders)
            own, side = {}, {}
            if (me := owner_speaker(raw)) is not None:  # each side's voices from its own channel, without the other's
                own = voices.speaker_vectors(deps.load_audio(source, channel=channels.ME_CHANNEL),
                                             [t for t in turns if t.speaker == me], deps.embedders)
                side = {"channel": channels.THEM_CHANNEL}
            raw, vectors, merge = merge_voices(raw, deps.load_audio(source, **side), deps.embedders, deps.bank,
                                               speakers.VOICE_LOCK, apart=channels.ME if side else None)
            _save(d / "scribe.json", raw)
            turns = build_turns(raw)
            me = owner_speaker(raw)  # merging may have renumbered
            vectors |= {me: vec for vec in own.values()}
            with speakers.VOICE_LOCK:
                assigned = voices.assign_speakers(deps.bank, job_id, vectors, owner=me)
                v = {"speakers": assigned, "overrides": owner_name(settings, me, assigned), "written": {}, **merge}
                if placed_before is not None:  # re-run: what the existing note says is not the user naming anyone
                    v.update(speakers.note_state(placed_before))
                speakers.restore_lines(d, v, raw, deps.bank)  # the user's per-line corrections survive a re-run
                speakers.save_voices(d, v)
                speakers.apply_bank_merges(store, settings, deps.bank, deps.write_pdf)
        except Exception as exc:  # noqa: BLE001 - recognition is a bonus; never block the meeting
            log.exception("voice recognition failed for %s", job_id)
            v = {"speakers": {}, "overrides": owner_name(settings, owner_speaker(raw)), "written": {}, "error": str(exc)}
            if placed_before is not None:
                v.update(speakers.note_state(placed_before))
            speakers.restore_lines(d, v, raw, deps.bank)
            speakers.save_voices(d, v)
    elif (me := owner_speaker(raw)) is not None and speakers.load_voices(d) is None:  # no voice models: still him
        speakers.save_voices(d, {"speakers": {}, "overrides": owner_name(settings, me), "written": {}})
    v = speakers.load_voices(d)
    turns = speakers.meeting_turns(d, v, raw)  # with the user's per-line corrections, if any
    counts = speakers.meeting_counts(store) if deps.bank else {}
    names, voice_info, others = speakers.resolve(deps.bank, v, counts, {t.speaker for t in turns})

    # 2. Summary (Claude). Transient failures retry here; if Claude stays down the meeting still lands with a
    # placeholder summary (titled from Fireflies / the live session / the calendar), and retry_summaries() tries
    # again later.
    summary = _load(d / "summary.json")
    if summary is None:
        store.update(job_id, stage="summarizing")
        last_exc = None
        for wait in (0, 30, 120):
            if wait:
                deps.sleep(wait)
            try:
                summary = request_summary(deps, turns, names, v, meta, start, duration)
                break
            except Exception as exc:  # noqa: BLE001 - any API failure falls through to the placeholder
                last_exc = exc
                log.warning("summary attempt failed for %s: %s", job_id, exc)
        if summary is None:
            summary = summarize.fallback_summary(len(turns), language)
            summary["_error"] = str(last_exc)
        with_title(summary, meta)
        _save(d / "summary.json", with_look(summary, meta))
        store.update(job_id, summary_retry=None, emoji=looks.clean_emoji(summary.get("emoji")))  # a new summary (a re-run): its retries start afresh

    # 3. Vault: Real Meetings/<date>/<HH-MM title>.{m4a,md,pdf}
    placed = _load(d / "vault.json")
    if placed is None:
        store.update(job_id, stage="writing")
        folder, base = vault.meeting_base(settings.meetings_dir, start, summary.get("title") or "Meeting", ext, others)
        meeting = render.Meeting(start=start, duration_s=duration, source_file=meta["filename"],
                                 audio_name=f"{base}{ext}" if audio is not None else "", pdf_name=f"{base}.pdf",
                                 summary=summary, turns=turns, language=language, meeting_id=job_id,
                                 names=names, voice_info=voice_info,
                                 place=((meta.get("place") or {}).get("label") or ""), event=meta.get("calendar"),
                                 source=meta.get("source") or "")
        pdf_tmp = d / "meeting.pdf"
        deps.write_pdf(meeting, pdf_tmp)
        placed = vault.place(folder, base, audio_src=audio, audio_ext=ext,
                             note=render.note_markdown(meeting), pdf_src=pdf_tmp)
        placed["caption"] = render.telegram_caption(meeting)
        placed["title"] = summary.get("title") or "Meeting"
        _save(d / "vault.json", placed)
        pdf_tmp.unlink(missing_ok=True)
        if v is not None:  # remember what the note says, so later edits by the user stand out
            v["written"] = {n: names.get(n, "") for n in meeting.speakers}
            v["note_mtime"] = Path(placed["note"]).stat().st_mtime
            speakers.save_voices(d, v)

    if rerun:
        # Re-transcribed on request: the note, PDF and file names follow the new transcript. Telegram
        # already has this meeting; it is not sent again.
        if audio is not None:
            audio.unlink(missing_ok=True)
        store.update(job_id, status="done", stage="done", error=None, reason=None, finished_at=time.time())
        speakers.mark_render(store, job_id, True)
        try:
            speakers.rerender(store, job_id, settings, deps.bank, deps.write_pdf,
                              speakers.meeting_counts(store) if deps.bank else None, force_pdf=True, full=True)
            speakers.mark_render(store, job_id, False)
        except Exception:  # noqa: BLE001 - retried by the next notes sync (needs_render)
            log.exception("could not re-render %s after re-transcription", job_id)
        placed = _load(d / "vault.json")
        placed["title"] = summary.get("title") or "Meeting"
        _save(d / "vault.json", placed)
        log.info("job %s re-transcribed: %d speakers", job_id, len({t.speaker for t in turns}))
        return store.update(job_id, retranscribe=None, retranscribed_at=time.time(), result=placed)

    # 4. Telegram: audio (when the meeting has any), then the PDF with the summary as caption.
    sent = _load(d / "telegram.json") or {}
    if is_backlog(settings, start) and not sent:
        log.info("job %s: meeting started %s, too old for Telegram: vault only", job_id, start)
        sent = {"skipped": "backlog"}
        _save(d / "telegram.json", sent)
    if deps.telegram and not sent.get("skipped"):
        store.update(job_id, stage="sending")
        vault_audio = vault.audio_of(placed)
        if vault_audio is not None and not sent.get("audio"):
            to_send = vault_audio
            tmp_dir = None
            if vault_audio.stat().st_size > settings.telegram_max_bytes:
                tmp_dir = tempfile.TemporaryDirectory()
                to_send = deps.shrink(vault_audio, Path(tmp_dir.name) / (vault_audio.stem + ".m4a"),
                                      duration, settings.telegram_max_bytes)
            try:
                deps.telegram.send_audio(to_send, caption=placed["title"], title=placed["title"],
                                         duration_s=duration)
            finally:
                if tmp_dir:
                    tmp_dir.cleanup()
            sent["audio"] = True
            _save(d / "telegram.json", sent)
        if not sent.get("pdf"):
            deps.telegram.send_document(Path(placed["pdf"]), caption=placed["caption"])
            sent["pdf"] = True
            _save(d / "telegram.json", sent)

    # 5. The vault holds the audio now; drop the working copy.
    if audio is not None:
        audio.unlink(missing_ok=True)
    return store.update(job_id, status="done", stage="done", error=None, reason=None, result=placed, finished_at=time.time())


def owner_speaker(raw: dict) -> int | None:
    """The number of the speaker the channels say is the owner (None: they don't, or he said nothing)."""
    if not channels.separated(raw):
        return None
    return next((n for n, sid in speaker_ids(raw).items() if sid == channels.ME), None)


def owner_name(settings: Settings, me: int | None, assigned: dict | None = None) -> dict[int, str]:
    """voices.json overrides naming the owner's speaker when no voiceprint links it to him (too little speech)."""
    return {me: settings.owner_name} if me is not None and me not in (assigned or {}) else {}


def request_summary(deps: Deps, turns, names: dict, v: dict | None, meta: dict, start: datetime,
                    duration: float) -> dict:
    """One summary request for a meeting's transcript (a fresh run and a retry ask the same). The summary keeps
    the names it was given by voice (_by_voice): a name it repeats from them was not read from the talk."""
    summary = deps.summarize(render_plain(turns, names), meeting_start=f"{start:%Y-%m-%d %H:%M}",
                             duration=duration_label(duration),
                             speaker_key="\n".join(x for x in (speaker_key(deps.bank, v, names), context_lines(meta)) if x))
    if isinstance(summary, dict):  # a copy: the summarizer's own answer is left as it gave it
        summary = {**summary, "_by_voice": {str(n): name for n, name in sorted(names.items())}}  # what it was told by voice
    return summary


def with_look(summary: dict, meta: dict) -> dict:
    """The summary with the calendar title its title_people were read from (a later event is read again)."""
    if "title_people" in summary:
        return {**summary, "_calendar_title": ((meta.get("calendar") or {}).get("title") or "").strip()}
    return summary


def fallback_title(meta: dict) -> str:
    """A title for a meeting whose summary has none: the Fireflies call's, the live session's, the one it
    was uploaded with, the calendar event's, in that order; "" when none of them has one."""
    for title in ((meta.get("fireflies") or {}).get("title"), (meta.get("live") or {}).get("title"),
                  meta.get("given_title"), (meta.get("calendar") or {}).get("title")):
        if isinstance(title, str) and title.strip():
            return title.strip()
    return ""


def with_title(summary: dict, meta: dict) -> dict:
    """The summary, given fallback_title() when it has no title of its own ("Meeting" only when nothing has one)."""
    if not (summary.get("title") or "").strip():
        summary["title"] = fallback_title(meta) or "Meeting"
    return summary


def is_backlog(settings: Settings, start: datetime) -> bool:
    """A meeting too old to announce in Telegram (TELEGRAM_MAX_AGE_DAYS; 0 = never too old)."""
    age_days = (datetime.now(ZoneInfo(settings.meeting_tz)).replace(tzinfo=None) - start).total_seconds() / 86400
    return settings.telegram_max_age_days > 0 and age_days > settings.telegram_max_age_days


# A meeting that landed with the placeholder summary (summary.json has "_error") is summarized again later: the
# waits before each further attempt, counted from the failure. After the last one it stays as it is until
# retried by hand (POST /v1/recordings/{id}/summary/retry).
SUMMARY_RETRY_S = [15 * 60, 3600, 3 * 3600, 6 * 3600, 12 * 3600]
SUMMARY_RETRY_EVERY_S = 300
_RESUMMARY_LOCK = threading.Lock()


def summary_retry_due(store: JobStore, job_id: str, now: float) -> bool:
    """Whether retry_summary() has work for this meeting now: a failed summary whose next attempt is due, or a new
    summary whose note/PDF/Telegram steps are still to finish."""
    meta = store.read(job_id) or {}
    if meta.get("status") != "done":
        return False
    r = meta.get("summary_retry") or {}
    if r.get("stage") in ("render", "send"):
        return float(r.get("next_at") or 0) <= now
    path = store.dir(job_id) / "summary.json"
    if int(r.get("attempts") or 0) >= len(SUMMARY_RETRY_S) or not path.exists():
        return False
    if "_error" not in (_load(path) or {}):
        return False
    next_at = r.get("next_at")
    if next_at is None:  # never retried: the first wait counts from the failed summary
        next_at = path.stat().st_mtime + SUMMARY_RETRY_S[0]
    return float(next_at) <= now


def retry_summary(job_id: str, store: JobStore, settings: Settings, deps: Deps, now: float | None = None,
                  by_hand: bool = False) -> dict:
    """Summarize a meeting again whose summary failed, then redo everything a fresh run builds from the summary:
    the note (rewritten from the new summary), the PDF and the file names (the new title), the job's title, and the
    Telegram PDF with the new caption (the audio is not sent again; a meeting too old for Telegram, or one Telegram
    never got, gets none). Each step is recorded in meta["summary_retry"], so a step that fails is resumed, not
    redone. by_hand: try now, whatever the attempt count and the wait. Returns meta["summary_retry"].
    Raises ValueError when there is nothing to retry."""
    now = now or time.time()
    with _RESUMMARY_LOCK:
        d = store.dir(job_id)
        meta = store.read(job_id)
        if not meta or meta.get("status") != "done" or not (d / "vault.json").exists():
            raise ValueError("not a finished meeting")
        r = dict(meta.get("summary_retry") or {})
        summary = _load(d / "summary.json") or {}
        if r.get("stage") not in ("render", "send"):
            if "_error" not in summary:
                raise ValueError("the summary did not fail")
            if not by_hand and not summary_retry_due(store, job_id, now):
                return r
            r = _summarize_again(job_id, d, store, meta, deps, summary, r, now)
            if r.get("stage") != "render":
                return r
            summary = _load(d / "summary.json")
        start = datetime.fromisoformat(meta["meeting_start"])

        def failed(step: str, exc: Exception) -> dict:
            log.exception("summary retry for %s: %s failed", job_id, step)
            r.update(error=f"{step}: {type(exc).__name__}: {exc}"[:500], next_at=now + SUMMARY_RETRY_S[0])
            store.update(job_id, summary_retry=r)
            return r

        if r.get("stage") == "render":
            try:
                with speakers.VOICE_LOCK:
                    speakers.mark_render(store, job_id, True)
                    speakers.rerender(store, job_id, settings, deps.bank, deps.write_pdf,
                                      speakers.meeting_counts(store) if deps.bank else None, force_pdf=True, full=True)
                    speakers.mark_render(store, job_id, False)
                placed = _load(d / "vault.json")
                placed["title"] = summary.get("title") or "Meeting"
                _save(d / "vault.json", placed)
            except Exception as exc:  # noqa: BLE001 - resumed at this step next time
                return failed("re-render", exc)
            r.update(stage="send", error=None, next_at=0)
            store.update(job_id, summary_retry=r, result=placed)

        if r.get("stage") == "send":
            placed = _load(d / "vault.json")
            sent = _load(d / "telegram.json") or {}
            if deps.telegram and sent.get("pdf") and not sent.get("skipped") and not is_backlog(settings, start):
                try:
                    deps.telegram.send_document(Path(placed["pdf"]), caption=placed["caption"])
                except Exception as exc:  # noqa: BLE001 - resumed at this step next time
                    return failed("Telegram", exc)
                sent["summary_retry_pdf"] = True
                _save(d / "telegram.json", sent)
            r.update(stage="done", error=None, next_at=None, done_at=now)
            store.update(job_id, summary_retry=r)
            log.info("job %s: summary redone (%s)", job_id, placed.get("title"))
        return r


def _summarize_again(job_id: str, d: Path, store: JobStore, meta: dict, deps: Deps, summary: dict, r: dict,
                     now: float) -> dict:
    raw = json.loads((d / "scribe.json").read_text())
    v = speakers.load_voices(d)
    turns = speakers.meeting_turns(d, v, raw)
    counts = speakers.meeting_counts(store) if deps.bank else {}
    names, _info, _others = speakers.resolve(deps.bank, v, counts, {t.speaker for t in turns})
    attempts = int(r.get("attempts") or 0) + 1
    r.update(attempts=attempts, last_attempt_at=now)
    store.update(job_id, summary_retry=r)
    try:
        fresh = request_summary(deps, turns, names, v, meta, datetime.fromisoformat(meta["meeting_start"]),
                                float(meta.get("duration_s") or 0))
    except Exception as exc:  # noqa: BLE001 - the placeholder stays; tried again after the next wait
        log.warning("summary retry %d for %s failed: %s", attempts, job_id, exc)
        summary["_error"] = str(exc)
        summary["_retries"] = attempts
        _save(d / "summary.json", summary)
        more = attempts < len(SUMMARY_RETRY_S)
        r.update(error=str(exc)[:500], next_at=now + SUMMARY_RETRY_S[attempts] if more else None, gave_up=not more)
        store.update(job_id, summary_retry=r)
        return r
    with_title(fresh, meta)
    _save(d / "summary.json", with_look(fresh, meta))  # a new mtime: the speaker matches (match.py) are made again from it
    r.update(stage="render", error=None, next_at=0, gave_up=False, previous_error=summary.get("_error"))
    store.update(job_id, summary_retry=r, emoji=looks.clean_emoji(fresh.get("emoji")) or meta.get("emoji"))
    return r


def retry_summaries(store: JobStore, settings: Settings, deps: Deps, state: dict, now: float) -> list[str]:
    """Idle-time: retry_summary() for every meeting that is due (checked every SUMMARY_RETRY_EVERY_S)."""
    if now - state.get("summaries", 0) < SUMMARY_RETRY_EVERY_S:
        return []
    state["summaries"] = now
    done = []
    for d in sorted(store.jobs.iterdir()):
        if not d.is_dir() or not summary_retry_due(store, d.name, now):
            continue
        try:
            if retry_summary(d.name, store, settings, deps, now).get("stage") == "done":
                done.append(d.name)
        except Exception:  # noqa: BLE001 - one meeting must not stop the rest
            log.exception("summary retry failed for %s", d.name)
    return done


def merge_voices(raw: dict, samples, embedders: dict, bank, lock=None, apart: str | None = None) -> tuple[dict, dict[int, dict], dict]:
    """Voiceprints of Scribe's speakers, and Scribe speakers that are one voice folded together.

    Returns (scribe payload with `speaker_merges`, voiceprints numbered like build_turns(payload),
    voices.json log: {"merged_speakers": [...], "kept_separate": [...]}). Speaker ids in the log are
    Scribe's (stable); "speaker" is the number in the final transcript. `lock` guards the voice bank
    while it is read (embedding happens outside it). `apart`: a speaker id that is nobody else (a call recording's
    owner, on his own channel): never merged, and no voiceprint of it is made here.
    """
    raw = {k: val for k, val in raw.items() if k != "speaker_merges"}  # decided afresh from Scribe's own speakers
    split_turns = build_turns(raw)
    alone = next((n for n, sid in speaker_ids(raw).items() if sid == apart), None)
    vectors = voices.speaker_vectors(samples, [t for t in split_turns if t.speaker != alone], embedders)
    with lock or contextlib.nullcontext():
        result = voices.merge_speakers(vectors, bank, split_turns)
    ids = speaker_ids(raw)
    if result.mapping:
        raw["speaker_merges"] = {ids[src]: ids[dst] for src, dst in sorted(result.mapping.items())}
    final = {sid: n for n, sid in speaker_ids(raw).items()}
    number = {old: final[ids[result.mapping.get(old, old)]] for old in ids}
    merged_into = {number[dst] for dst in result.mapping.values()}
    out = {number[old]: vec for old, vec in vectors.items() if number[old] not in merged_into}
    if merged_into:  # a merged speaker's voiceprint comes from all of its turns
        turns = build_turns(raw)
        out.update(voices.speaker_vectors(samples, [t for t in turns if t.speaker in merged_into], embedders))
    for m in result.merged:
        log.info("merged Scribe %s into %s (%s, similarity %.2f)", ids[m["from"]], ids[m["into"]], m["reason"], m["similarity"])

    def scribe_ids(entry: dict) -> dict:
        e = dict(entry)
        for key in ("from", "into", "nearest"):
            if e.get(key) is not None:
                e[key] = ids[e[key]]
        if "speaker" in e:
            e["scribe_speaker"], e["speaker"] = ids[e["speaker"]], number[e["speaker"]]
        return e

    log_ = {"merged_speakers": [scribe_ids(m) for m in result.merged],
            "kept_separate": [scribe_ids(k) for k in result.kept],
            "diarization_threshold": raw.get("diarization_threshold")}
    return raw, dict(sorted(out.items())), log_


def speaker_key(bank, v: dict | None, names: dict[int, str]) -> str:
    if not names:
        return ""
    parts = []
    for n, name in sorted(names.items()):
        pid = (v or {}).get("speakers", {}).get(n, {}).get("person")
        owner = " - the person who recorded this meeting" if bank is not None and bank.is_owner(pid) else ""
        parts.append(f"Speaker {n} = {name}{owner}")
    return "Recognised by voice: " + "; ".join(parts) + "."


def calendar_event(deps: Deps, start_utc, duration: float) -> dict | None:
    if deps.calendar is None or start_utc is None:
        return None
    try:
        return deps.calendar.event_for(start_utc, start_utc + timedelta(seconds=max(duration, 60)))
    except Exception:  # noqa: BLE001 - context is a bonus
        log.exception("calendar lookup failed")
        return None


def given_event(meta: dict, settings: Settings, deps: Deps) -> dict | None:
    """The calendar event a live transcript came with, in the shape Calendar.event_for returns (the owner left
    out of the attendees)."""
    ev = (meta.get("live") or {}).get("event")
    if not ev:
        return None
    mine = {e.lower() for e in settings.owner_emails}
    if deps.calendar is not None:
        mine |= deps.calendar.owner_emails
    me = {n.casefold() for n in (settings.owner_name, *settings.owner_aliases)}
    attendees = []
    for a in ev.get("attendees") or []:
        email, name = (a.get("email") or "").strip().lower(), (a.get("name") or "").strip()
        if (email and email in mine) or (not email and name.casefold() in me):
            continue
        attendees.append({"name": name or (context._pretty_email(email) if email else ""), "email": email,
                          "source": "live"})
    return {"title": ev.get("title") or "", "start": ev.get("start"), "end": ev.get("end"),
            "location": ev.get("location") or "", "account": "", "id": None,
            "attendees": [a for a in attendees if a["name"] or a["email"]]}


def event_place(event: dict | None) -> dict | None:
    if event and event.get("location"):
        return {"label": event["location"], "name": None, "address": event["location"], "lat": None, "lng": None,
                "kind": "calendar"}
    return None


def context_lines(meta: dict) -> str:
    """What the summarizer should know about the circumstances (helps it name people correctly)."""
    lines = []
    ev = meta.get("calendar")
    if ev:
        invited = ", ".join(a["name"] for a in ev.get("attendees", []))
        lines.append(f"Calendar event at this time: «{ev['title']}»" + (f" at {ev['location']}" if ev.get("location") else "")
                     + (f"; also invited: {invited}" if invited else "") + ". Invitees may or may not have spoken.")
    place = (meta.get("place") or {}).get("label")
    if place:
        lines.append(f"Recorded at: {place}.")
    ff = meta.get("fireflies")
    if ff:
        lines.append(f"Recorded by the Fireflies.ai meeting bot in a video call titled «{ff.get('title') or ''}»"
                     " (the title may be just a room code).")
        if ff.get("speakers"):
            lines.append("Fireflies' own transcript named these speakers (may be incomplete or imprecise): "
                         + ", ".join(ff["speakers"]) + ".")
        if ff.get("participants"):
            lines.append("Call participants (emails): " + ", ".join(ff["participants"]) + ".")
    if meta.get("given_title"):
        lines.append(f"The app that recorded it calls it «{meta['given_title']}» (may be just the call app's name).")
    live = meta.get("live")
    if live:
        lines.append("Transcribed live on the owner's Mac by on-device speech recognition (the owner's microphone "
                     "and the call's sound as separate channels); speaker 1 is the owner, the other speakers "
                     "are the call's side.")
        who = [p["name"] + (f" <{p['email']}>" if p.get("email") else "") for p in live.get("participants") or []]
        if who:
            lines.append("Participants the owner's app knew of: " + ", ".join(who) + ".")
    return "\n".join(lines)


CALENDAR_RECHECK_DAYS = 7
CALENDAR_MATCH_VERSION = 3  # bump when matching rules change: every meeting is re-checked once


def enrich_calendar(store: JobStore, settings: Settings, deps: Deps, state: dict) -> list[str]:
    """After each calendar export: attach events to meetings that lack one (recent ones keep being
    re-checked, since the export only lists events that have ended) and relabel their notes."""
    if deps.calendar is None or deps.calendar.mtime is None or state.get("calendar_mtime") == deps.calendar.mtime:
        return []
    state["calendar_mtime"] = deps.calendar.mtime
    changed = []
    now = time.time()
    for d in sorted(store.jobs.iterdir()):
        meta = store.read(d.name) if d.is_dir() else None
        if not meta or meta.get("status") != "done" or not meta.get("meeting_utc"):
            continue
        if (meta.get("live") or {}).get("event"):
            continue  # the owner's Mac said which event this was
        first_time = meta.get("calendar_version") != CALENDAR_MATCH_VERSION
        recent = now - float(meta.get("received_at") or 0) < CALENDAR_RECHECK_DAYS * 86400
        if not first_time and (meta.get("calendar") or not recent):
            continue
        start = datetime.fromisoformat(meta["meeting_utc"])
        event = calendar_event(deps, start, float(meta.get("duration_s") or 0))
        update = {"calendar_checked": now, "calendar_version": CALENDAR_MATCH_VERSION}
        if event != meta.get("calendar"):
            update["calendar"] = event
            old_place = meta.get("place") or {}
            if (not old_place or old_place.get("kind") == "calendar") and (event_place(event) or old_place):
                update["place"] = event_place(event)  # a place that came from a wrong event goes with it
        store.update(d.name, **update)
        if "calendar" in update:
            speakers.mark_render(store, d.name, True)
            try:
                speakers.rerender(store, d.name, settings, deps.bank, deps.write_pdf, force_pdf=True)
                speakers.mark_render(store, d.name, False)
            except Exception:  # noqa: BLE001 - retried by the next sync (needs_render)
                log.exception("could not re-render %s after calendar match", d.name)
            changed.append(d.name)
    if changed:
        log.info("calendar events attached to %d meetings", len(changed))
    return changed


def place_dict(place) -> dict | None:
    if place is None:
        return None
    return {"label": place.label, "name": place.name, "address": place.address, "lat": place.lat, "lng": place.lng,
            "kind": place.kind}


REDATE_MARK = "redate-v2.done"
# Imported meetings were dated in MEETING_TZ whenever Timeline had no place yet, wherever the owner was: re-dated once
# in the zone of his own recordings around them (fireflies_zone).
FIREFLIES_REDATE_MARK = "redate-fireflies-v1.done"


def is_fireflies(meta: dict) -> bool:
    return meta.get("source") == "fireflies"


def redate_meetings(store: JobStore, settings: Settings, deps: Deps,
                    only: Callable[[dict], bool] | None = None) -> list[tuple[str, str, str]]:
    """One-time: re-derive dates/places of finished meetings (those `only` picks) with the current dating logic and
    move the ones that change. Returns (job, old start, new start) for meetings that moved."""
    moved = []
    for d in sorted(store.jobs.iterdir()):
        meta = store.read(d.name) if d.is_dir() else None
        if not meta or meta.get("status") != "done" or not (d / "vault.json").exists():
            continue
        if only is not None and not only(meta):
            continue
        placed = json.loads((d / "vault.json").read_text())
        audio = vault.audio_of(placed)
        duration = float(meta.get("duration_s") or 0)
        when, place, embedded = when_and_where({**meta, "embedded_end": None}, settings, deps, audio, duration, store)
        old = meta.get("meeting_start") or ""
        new_place = place_dict(place) or event_place(meta.get("calendar"))  # as process() places it
        changed = abs((datetime.fromisoformat(old) - when.local).total_seconds()) >= 60 if old else True
        store.update(d.name, meeting_start=when.local.isoformat(), date_source=when.source, tz=when.tz,
                     meeting_utc=when.utc.isoformat() if when.utc else None,
                     embedded_end=embedded.isoformat() if embedded else None, place=new_place)
        if changed or (new_place or {}).get("label") != (meta.get("place") or {}).get("label"):
            speakers.mark_render(store, d.name, True)
            try:
                speakers.rerender(store, d.name, settings, deps.bank, deps.write_pdf, force_pdf=True)
                speakers.mark_render(store, d.name, False)
            except Exception:  # noqa: BLE001 - retried by the next sync (needs_render)
                log.exception("could not re-render %s after re-dating", d.name)
            if changed:
                moved.append((d.name, old, when.local.isoformat()))
    return moved


def notify_failure(deps: Deps, meta: dict) -> None:
    if not deps.telegram:
        return
    try:
        deps.telegram.send_message(
            f"⚠️ Meeting recording failed after {meta.get('attempts')} attempts: "
            f"{meta.get('filename')}\n{meta.get('error')}\nJob: {meta.get('id')}"
        )
    except Exception:  # noqa: BLE001
        log.exception("could not send failure notice")


QUOTA_RETRY_S = 3600
QUOTA_MARK = "quota-notified"


def is_quota_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "quota_exceeded" in text or "insufficient_quota" in text or "credit balance is too low" in text


def run_once(store: JobStore, settings: Settings, deps: Deps) -> bool:
    """Process the next due job. Returns False when nothing was due."""
    meta = store.next_due()
    if not meta:
        return False
    store.update(meta["id"], status="processing")
    try:
        process(meta["id"], store, settings, deps)
    except Exception as exc:  # noqa: BLE001
        if is_quota_error(exc):
            # Out of paid credits: not the recording's fault. Wait without burning attempts; tell the owner once.
            store.update(meta["id"], status="retry", error=f"{type(exc).__name__}: {exc}"[:500], reason=OUT_OF_CREDITS,
                         next_attempt_at=time.time() + QUOTA_RETRY_S)
            mark = settings.data_dir / QUOTA_MARK
            if not mark.exists():
                mark.write_text(str(time.time()))
                if deps.telegram:
                    try:
                        deps.telegram.send_message(
                            "⚠️ Suslik meetings: the transcription service is out of credits "
                            f"({str(exc)[:200]}). Recordings are kept and retried every hour; "
                            "they will be processed as soon as credits are topped up.")
                    except Exception:  # noqa: BLE001
                        log.exception("could not send quota notice")
            log.warning("job %s waiting for transcription credits", meta["id"])
            return True
        log.exception("job %s failed", meta["id"])
        stage = (store.read(meta["id"]) or {}).get("stage")
        failed = store.fail(meta["id"], f"{type(exc).__name__}: {exc}", settings.max_attempts,
                            reason=plain_reason(exc, stage))
        if failed["status"] == "failed":
            notify_failure(deps, failed)
        return True
    (settings.data_dir / QUOTA_MARK).unlink(missing_ok=True)  # credits are back: a future outage notifies again
    return True


NOTES_EVERY_S = 120
ASK_EVERY_S = 15 * 60
OWNER_EVERY_S = 6 * 3600


def housekeeping(store: JobStore, settings: Settings, deps: Deps, state: dict, now: float) -> None:
    """Idle-time voice work: backfill old meetings once, learn names from notes, refresh the owner's voice."""
    mark = settings.data_dir / REDATE_MARK
    if not mark.exists():
        with speakers.VOICE_LOCK:
            moved = redate_meetings(store, settings, deps)
        mark.write_text(json.dumps(moved))
        log.info("re-dated %d meetings: %s", len(moved), moved[:20])
    mark = settings.data_dir / FIREFLIES_REDATE_MARK
    if not mark.exists():
        with speakers.VOICE_LOCK:
            moved = redate_meetings(store, settings, deps, only=is_fireflies)
        mark.write_text(json.dumps(moved))
        log.info("re-dated %d imported meetings: %s", len(moved), moved[:20])
    try:
        with speakers.VOICE_LOCK:
            enrich_calendar(store, settings, deps, state)
    except Exception:  # noqa: BLE001
        log.exception("calendar enrichment failed")
    try:
        retry_summaries(store, settings, deps, state, now)
    except Exception:  # noqa: BLE001
        log.exception("summary retries failed")
    try:
        looks.fill(store, deps.look_call, [settings.owner_name, *settings.owner_aliases], state, now)
    except Exception:  # noqa: BLE001
        log.exception("meeting looks failed")
    if deps.bank is None or not deps.embedders:
        return
    if migrate_clips(store, settings, deps):
        return  # migration first; questions/consolidation wait for the rebuilt bank
    with speakers.VOICE_LOCK:
        _housekeeping(store, settings, deps, state, now)


CONSOLIDATE_EVERY_S = 30 * 60
CLIP_BACKFILL_PER_TICK = 2


def migrate_clips(store: JobStore, settings: Settings, deps: Deps) -> bool:
    """Give older meetings clip voiceprints a few at a time (outside the lock), then rebuild once.
    Returns True while there is still migration work."""
    if deps.bank is None or not deps.embedders or deps.bank.version >= 2:
        return False
    missing = speakers.jobs_missing_clips(store)
    for job in missing[:CLIP_BACKFILL_PER_TICK]:
        try:
            vectors = speakers.compute_clips(store, job, deps.embedders, deps.load_audio)
        except Exception:  # noqa: BLE001 - unreadable audio: store empty clips so it is not retried forever
            log.exception("clip backfill failed for %s", job)
            vectors = {}
        with speakers.VOICE_LOCK:
            speakers.store_clips(store, job, vectors or {})
    if len(missing) > CLIP_BACKFILL_PER_TICK:
        log.info("clip voiceprints: %d meetings left", len(missing) - CLIP_BACKFILL_PER_TICK)
        return True
    with speakers.VOICE_LOCK:
        stats = speakers.rebuild(store, settings, deps.bank, deps.write_pdf)
    log.info("voice bank rebuilt with clip voiceprints: %s", stats)
    return False


def _housekeeping(store: JobStore, settings: Settings, deps: Deps, state: dict, now: float) -> None:
    try:
        if now - state.get("owner", 0) >= OWNER_EVERY_S:
            state["owner"] = now
            n = voices.refresh_owner(deps.bank, settings.owner_voice_dir,
                                     settings.data_dir / "voices" / voices.OWNER_CACHE, deps.embedders)
            log.info("owner voiceprint uses %d voice notes", n)
        if not state.get("backfilled"):
            state["backfilled"] = True
            done = speakers.backfill(store, settings, deps.bank, deps.embedders, deps.write_pdf, deps.load_audio)
            if done:
                log.info("voice backfill: %s", done)
        if now - state.get("notes", 0) >= NOTES_EVERY_S:
            state["notes"] = now
            with speakers.VOICE_LOCK:
                changed = speakers.sync_notes(store, settings, deps.bank, deps.write_pdf)
            if changed:
                log.info("relabelled meetings after name changes: %s", changed)
        if now - state.get("consolidate", 0) >= CONSOLIDATE_EVERY_S and deps.bank.version >= 2:
            state["consolidate"] = now
            for src, dst in voices.consolidate(deps.bank):
                deps.bank.merged.append((src, dst))
            speakers.apply_bank_merges(store, settings, deps.bank, deps.write_pdf)
        if state.get("ask_soon") or now - state.get("ask", 0) >= ASK_EVERY_S:
            state["ask"], state["ask_soon"] = now, False
            with speakers.VOICE_LOCK:
                asking.ask(store, settings, deps.bank, deps.telegram, questions_path(settings), now,
                           deps.build_voice, deps.roster)
    except Exception:  # noqa: BLE001
        log.exception("voice housekeeping failed")


def questions_path(settings: Settings) -> Path:
    return settings.data_dir / "voices" / "questions.json"


def worker_loop(store: JobStore, settings: Settings, deps: Deps, stop) -> None:
    store.recover()
    state: dict = {}
    while not stop.is_set():
        if run_once(store, settings, deps):
            state["ask_soon"] = True  # a new meeting may have brought a new voice worth asking about
            continue
        housekeeping(store, settings, deps, state, time.time())
        store.wake.wait(timeout=30)
        store.wake.clear()
