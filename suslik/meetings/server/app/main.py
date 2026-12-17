# SPDX-License-Identifier: AGPL-3.0-only
"""HTTP API for the Android uploader.

POST /v1/uploads               resumable upload (tus 1.0.0: creation, expiration, termination), see resumable.py:
                               Upload-Length + Upload-Metadata (sha256, filename, recorded_at, source_sha256?, title?,
                               channels? "me,them" for a call recording; base64; see docs/API.md) -> 201,
                               Location /v1/uploads/<sha256>, Upload-Offset (= Upload-Length when the server
                               already has the file: X-Recording-Id, X-Duplicate)
HEAD /v1/uploads/{sha}         Upload-Offset to continue from (X-Recording-Id once complete)
PATCH /v1/uploads/{sha}        Content-Type application/offset+octet-stream, Upload-Offset; one chunk (<= 64 MB),
                               written to disk as it streams in (a cut-off chunk still advances the offset).
                               204 + new Upload-Offset; the last chunk verifies the SHA-256 and creates the job
                               (X-Recording-Id); 409 = wrong offset (ask again), 460 = checksum mismatch (restart)
DELETE /v1/uploads/{sha}       drop a partial upload;  OPTIONS /v1/uploads  what this server supports
POST /v1/recordings            the whole file in one request (app versions before resumable uploads);
                               headers X-Filename (percent-encoded), X-Recorded-At (ISO-8601 with offset),
                               X-Content-SHA256
GET  /v1/recordings/sha/{sha}  has this exact file (or the original of a shrunk upload) been received already?
POST /v1/speedtest/link        a day-long link to an upload speed test page for the phone's browser (speedtest.py)
GET  /v1/recordings            recent jobs, newest first (the app's history screen); "source": "phone" | "fireflies"
                               | "live"; meeting_start is the wall-clock start with its UTC offset
                               ("2026-11-24T12:05:00-08:00"), null until the job is dated (received_at: epoch seconds)
POST /v1/transcripts           a meeting from a live transcript (the Suslik Mac app; no audio exists, none is accepted):
                               application/json only (415), <= 5 MB (413), unknown fields refused (422), see live.py.
                               {external_id, source "live", started_at, duration_s, language, title?, owner_speaker,
                               segments [{speaker, start, end, text}], event?, participants?, summary?}
                               -> 201 {id, status, duplicate false}; the same external_id again -> 200 (duplicate true)
GET  /v1/calendar/current?at=  {event: {title, start, end, location, attendees [{name, email}]} | null, upcoming: [...]}:
                               the event in progress at `at` (ISO-8601 with offset; default now) or starting within
                               10 min, and those starting within 2 h (calendar-upcoming.jsonl, the bot's hourly export)
                               A Live session merged into a recording of the same call (merge.py) is left out; the
                               recording has "merged_live" [ids] and "notice" "Merged with your Live notes"
GET  /v1/fireflies/skipped     Fireflies meetings not imported, newest first: {id, title, reason short|overlap|
                               download failed, job (the recording that covers it), minutes, at}
GET  /v1/recordings/{id}       job status. A recording that failed (status "failed") or waits to be tried again
                               ("retry") has "reason": why, in plain words to show as it is (pipeline.plain_reason;
                               "error" stays the raw error, for the log), else null; the list rows carry it too
GET  /v1/recordings/{id}/detail  summary, speakers and full transcript of a processed meeting; "live_notes"
                               [{id, status, title, summary}]: the Live sessions merged into it. The summary's
                               attributions are under the speakers' names now (attribution.py)
GET  /v1/recordings/{id}/audio   the meeting audio (supports HTTP Range, for in-app playback); 404 for a live
                               transcript (the detail's "audio" is null then)
GET  /v1/voices                every voice the bank knows (named, owner, anonymous); "last_seen" is the start of its
                               newest meeting, with its UTC offset as meeting_start (null: in no dated meeting)
GET  /v1/voices/unknown        anonymous voices worth naming, best candidates first
GET  /v1/voices/{id}/sample    a few stitched clips of that voice: OGG/Opus, or AAC in MP4 with ?format=m4a (AVPlayer);
                               a file answer, so Range works
POST /v1/voices/{id}/name      {"name": "..."} ("me" = the owner): names it everywhere
POST /v1/voices/{id}/unname    forget a wrong name everywhere (anonymous again, registry link removed)
POST /v1/voices/{id}/skip      stop asking about this voice for a month
GET  /v1/voices/{id}           a voice in detail: samples it is built from, suggestions, similar voices
POST /v1/voices/{id}/merge     {"into": id}: these two voices are one person
POST /v1/voices/split          {"source": "meeting:<job>:<n>"}: this sample is not that person
POST /v1/voices/{id}/samples/{source}/not   this sample is not this person (remembered as a counter-example)
POST /v1/voices/{id}/not       {"person": id|name|"me"}: this voice is not that person
POST /v1/recordings/{id}/speakers/{n}/not   {"person": id|name|"me"}: this speaker is not that person
GET  /v1/recordings/{id}/speakers/{n}/sample  clips of one speaker in one meeting (?format=m4a as above)
POST /v1/recordings/{id}/speakers/{n}/name  {"name"} (+ "person_id"; "me" is the owner): name/correct/clear one
                               speaker in one meeting; never adds a name to anyone as an alias
POST /v1/recordings/{id}/lines  {"lines": [{"start", "end"} | {"w0", "w1"}], one of "speaker": n | "person": id|"me"
                               | "name" (+ "person_id") | "new": true}: who spoke these lines (several at once)
POST /v1/recordings/{id}/lines/undo   {"lines": [...]}: back to Scribe's attribution
GET  /v1/recordings/{id}/lines/suggestions  other lines that sound like someone the user labelled (never applied
                               by the server); POST .../lines/suggestions/{n}/dismiss  "not now"
POST /v1/recordings/{id}/retranscribe  transcribe a processed meeting again with the current Scribe settings
                               (speakers, summary, note and PDF are redone in place; Telegram is not re-sent)
POST /v1/recordings/{id}/revoice  the same from the existing transcript (no ElevenLabs cost): merges
                               fragments of one voice, recognises voices again
GET  /v1/people?q=&limit=      search the people registry (names in any script, emails, phones)
GET  /v1/people/questions?n=   pending "same person?" groups;  POST /v1/people/questions/answer
GET  /v1/people/{id}           a person (registry id or meeting voice id): names, identifiers, voices,
                               recordings they spoke in, calendar events with them
POST /v1/people/{id}/rename|alias|same|different|split
POST /v1/people/{id}/not-person  {"what": "bot"|"channel"|"group"|"junk"}: not a person; it leaves every list of people,
                               the graphs and their links for good (re-imports keep it marked)
DELETE /v1/people/{id}/not-person  a person again;  GET /v1/people/not-people  everything marked, newest first
Voice changes (name, unname, not, merge, split, people rename) relabel every affected meeting before they
answer; the answer's "relabelled" says how many notes and PDFs were rewritten (the app's confirmation).
With ?async=true, name / speaker name / not / merge / split answer 202 at once with a task instead (voice_tasks.py):
GET  /v1/voices/tasks/{id}     {id, kind, voice, name, status running|done|failed, steps [{key saving|learning|
                               searching|relabelling, state pending|running|done|skipped|failed, done, total}],
                               matches [{id, label, named, owner, score, state suggested|merged, meetings,
                               recordings [{id, title, date}]}], result (the synchronous answer), error}
GET  /v1/voices/tasks          recent tasks, newest first (the app finds one it stopped watching)
Retranscribe/revoice answer 202 at once: the meeting is then queued/processing again, its "stage" moving
through transcribing (retranscribe only), recognising voices, summarizing, writing; GET /v1/recordings/{id}
reports it until "done".
GET  /v1/app-config            {"telegram_bot": "<username>" | null}: the bot "Discuss in Telegram" opens
POST /v1/discussions           {"recording_ids": [...], "send"?: bool, "dry_run"?: bool}: a short-lived handle for a
                               selection -> {id, start_payload "d_<id>", bot_url, expires_at, recordings}; "send"
                               also posts the bot chat a "📎 Discussing: … ref: discuss-<id>" message (fallback for
                               when a t.me link cannot be opened; "dry_run" returns that message without sending)
POST /v1/discussions/open      {"recording_ids": [...]} or {"payload": "rec_…"|"d_…"}: the app's "Discuss in Telegram".
                               Opens the Telegram topic first (as below; the same set within 10 minutes reuses it)
                               -> {thread_id, name, created, reused?, bot, bot_url "https://t.me/<bot>"}; the app then
                               opens the bot chat with no start payload. 502 when Telegram refuses: nothing is kept
POST /v1/discussions/{payload}/thread  {"dry_run"?: bool, "thread_id"?: int}: open a Telegram topic named after
                               the recordings in the bot chat, post their context there (ending "ref: discuss-<id>")
                               and remember topic -> recordings; with thread_id only remember it (the /start came in
                               a topic). A repeat within 10 minutes returns the same topic.
GET  /v1/discussions/threads/{thread_id}  what a message in a discussion topic is about (same shape as below)
GET  /v1/discussions/{payload} what a bot's "/start <payload>" means: "rec_<job id without hyphens>", "d_<id>" or
                               "discuss-<id>" -> the recordings (title, time, place, event, participants, summary,
                               decisions, action items; the transcript is at /v1/recordings/{id}/detail); 410 expired
GET  /v1/transcription         {outOfCredits, waiting, reason}: recordings held up because transcription is out
                               of credits (Memory ▸ Data health shows it on the meetings row)
GET  /app/version.json         latest APK published by CI
GET  /app/latest.apk
GET  /healthz                  unauthenticated liveness
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager, contextmanager, nullcontext as contextlib_null
from pathlib import Path
from urllib.parse import unquote

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from . import (asking, attribution, channels, discuss, fireflies, groups, live, match, merge, resumable, speakers, speedtest, suggest, vault,
               voice_tasks, voices)
from .people import KINDS, NOT_PERSON_KINDS, VERDICTS, Unavailable

from .config import Settings, load_settings
from .jobs import JobStore, recorded_epoch, start_with_offset
from . import pipeline
from .pipeline import Deps, default_deps, questions_path, worker_loop
from .jobs import failure_reason

log = logging.getLogger("suslik.meetings")
MAX_UPLOAD_BYTES = 4 * 1024**3
# A voice sample's formats: OGG/Opus (Telegram's voice notes, Android) and AAC in MP4 (AVPlayer has no OGG).
SAMPLE_TYPES = {"ogg": "audio/ogg", "m4a": "audio/mp4"}
AUDIO_EXT = {".m4a", ".mp3", ".wav", ".ogg", ".oga", ".opus", ".aac", ".amr", ".3gp", ".flac", ".webm", ".mp4", ".wma",
             ".caf"}  # CAF becomes .m4a before anything reads it (pipeline.as_m4a)
MAX_TITLE = 120
_SHA = re.compile(r"^[0-9a-f]{64}$")


def clean_title(value: str | None) -> str | None:
    """The title an upload names its recording by: one line of at most MAX_TITLE characters, without control or
    invisible formatting characters. None when nothing readable is left. Never an error: a recording is not refused
    over its title."""
    kept = "".join(" " if c.isspace() else c for c in value or "" if c.isspace() or c.isprintable())
    return " ".join(kept.split())[:MAX_TITLE].strip() or None


def public_job(meta: dict) -> dict:
    keys = ("id", "status", "stage", "filename", "attempts", "error", "duration_s", "received_at",
            "sha256", "source_sha256")
    out = {k: meta.get(k) for k in keys}
    out["meeting_start"] = start_with_offset(meta)
    out["reason"] = failure_reason(meta)
    if meta.get("result"):
        out["title"] = meta["result"].get("title")
    elif meta.get("given_title"):  # until the summary names the meeting
        out["title"] = meta["given_title"]
    place = meta.get("place") or {}
    out["place"] = ({"label": place.get("label"), "lat": place.get("lat"), "lng": place.get("lng")}
                    if place.get("label") else None)
    out["event"] = (meta.get("calendar") or {}).get("title")
    out["source"] = meta.get("source") or "phone"
    if meta.get("emoji"):
        out["emoji"] = meta["emoji"]  # what the meeting was about (looks.py); the apps show 🎙 without it
    if meta.get("merged_live"):  # the same call's Live session(s) are part of this meeting (merge.py)
        out["merged_live"] = list(meta["merged_live"])
        out["notice"] = merge.MERGED_NOTICE
    if meta.get("merged_into"):
        out["merged_into"] = meta["merged_into"]
    return out


class LineWorker:
    """Learning from line corrections (audio + models: seconds to minutes) off the request path, one
    meeting at a time. Requests add their meeting; meetings left pending (restart, re-run) are found by
    a scan every SCAN_S."""

    SCAN_S = 60

    def __init__(self, run, scan):
        self.run, self.scan = run, scan
        self.pending: list[str] = []
        self.cv = threading.Condition()

    def add(self, job_id: str) -> None:
        with self.cv:
            if job_id not in self.pending:
                self.pending.append(job_id)
            self.cv.notify()

    def drain(self) -> None:
        """Run everything queued now, in this thread (tests; also the loop's body)."""
        while True:
            with self.cv:
                if not self.pending:
                    return
                job_id = self.pending.pop(0)
            self.run(job_id)

    def loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            with self.cv:
                if not self.pending:
                    self.cv.wait(timeout=self.SCAN_S)
                if not self.pending:
                    self.pending.extend(self.scan())
            self.drain()


UNKNOWN_WARM_S = 15  # how soon the People tab's list catches up with a change made outside a request


def create_app(settings: Settings | None = None, deps: Deps | None = None, *, start_worker: bool = True) -> FastAPI:
    settings = settings or load_settings()
    store = JobStore(settings.data_dir)
    incoming = settings.data_dir / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    partials = resumable.Resumable(incoming, cap=settings.incoming_max_bytes, max_size=MAX_UPLOAD_BYTES)
    stop = threading.Event()
    deps = deps or default_deps(settings)
    if deps.people is not None and deps.bank is not None:
        deps.people.attach(deps.bank)

    def link_named_voices():
        """Once at startup: tell the people registry about every voice named before it existed."""
        with speakers.VOICE_LOCK:
            n = deps.people.backfill(deps.bank)
            if n:
                deps.bank.save()
        log.info("people registry: linked %d named voices", n)

    def learn_lines(job_id: str) -> None:
        try:
            speakers.learn_lines(store, settings, deps.bank, deps.embedders, job_id, deps.load_audio, deps.write_pdf)
        except Exception as exc:  # noqa: BLE001 - one meeting must not stop the rest; not retried in a loop
            log.exception("learning from line corrections failed for %s", job_id)
            with speakers.VOICE_LOCK:
                v = speakers.load_voices(store.dir(job_id))
                if v is not None:
                    v["lines_pending"] = False
                    v["line_suggestions"] = {"status": "failed", "error": str(exc)[:200], "items": []}
                    speakers.save_voices(store.dir(job_id), v)

    def pending_lines() -> list[str]:
        out = []
        for d in sorted(store.jobs.iterdir()):
            p = d / "voices.json"
            if p.exists() and '"lines_pending": true' in p.read_text():
                out.append(d.name)
        return out

    line_worker = LineWorker(learn_lines, pending_lines)

    @asynccontextmanager
    async def lifespan(_app):
        partials.cleanup()
        if start_worker:
            t = threading.Thread(target=worker_loop, args=(store, settings, deps, stop),
                                 daemon=True, name="pipeline")
            t.start()
            threading.Thread(target=line_worker.loop, args=(stop,), daemon=True, name="lines").start()
            if deps.people is not None and deps.bank is not None:
                threading.Thread(target=link_named_voices, daemon=True, name="people-backfill").start()
            if deps.bank is not None:
                threading.Thread(target=warm_unknown, daemon=True, name="unknown-voices").start()
            if settings.fireflies_api_key:
                threading.Thread(target=fireflies.poller, args=(store, settings, stop), daemon=True,
                                 name="fireflies").start()
        yield
        stop.set()
        store.wake.set()

    app = FastAPI(title="Suslik meetings", lifespan=lifespan)
    app.state.store = store
    app.state.settings = settings
    app.state.line_worker = line_worker
    app.state.partials = partials

    def auth(authorization: str = Header(default="")) -> None:
        presented = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if not presented or not hmac.compare_digest(presented.encode(), settings.upload_token.encode()):
            raise HTTPException(status_code=401, detail="bad or missing bearer token")

    speedtest.install(app, settings.upload_token, auth)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.post("/v1/recordings", dependencies=[Depends(auth)])
    async def upload(
        request: Request,
        x_filename: str = Header(...),
        x_recorded_at: str | None = Header(default=None),
        x_content_sha256: str | None = Header(default=None),
    ):
        filename = Path(unquote(x_filename)).name.strip()
        if not filename:
            raise HTTPException(400, "empty X-Filename")
        if Path(filename).suffix.lower() not in AUDIO_EXT:
            raise HTTPException(415, f"not an audio file: {filename}")
        claimed = (x_content_sha256 or "").lower() or None
        if claimed and not _SHA.match(claimed):
            raise HTTPException(400, "X-Content-SHA256 must be 64 hex chars")
        if claimed and (job_id := store.by_sha(claimed)) and (meta := store.read(job_id)):
            return JSONResponse({"duplicate": True, **public_job(meta)}, status_code=200)

        staged = incoming / f"{uuid.uuid4().hex}.part"
        digest, size = hashlib.sha256(), 0
        try:
            with staged.open("wb") as fh:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "upload too large")
                    digest.update(chunk)
                    fh.write(chunk)
        except ClientDisconnect:
            staged.unlink(missing_ok=True)
            log.info("upload of %s cut off by the client after %d bytes; it will retry", filename, size)
            return JSONResponse({"detail": "client disconnected"}, status_code=400)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        if size < 1024:
            staged.unlink(missing_ok=True)
            raise HTTPException(400, "upload is empty or too small to be a recording")
        sha = digest.hexdigest()
        if claimed and claimed != sha:
            staged.unlink(missing_ok=True)
            raise HTTPException(400, "checksum mismatch; upload was corrupted in transit")
        meta, created = store.create(sha256=sha, staged_audio=staged, filename=filename, size=size,
                                     recorded_at=x_recorded_at)
        log.info("upload %s %s (%d bytes) -> %s", "accepted" if created else "duplicate", filename, size, meta["id"])
        return JSONResponse({"duplicate": not created, **public_job(meta)}, status_code=202 if created else 200)

    # ---- live transcripts (the Suslik Mac app): no audio, ever ---------------------------------------
    @app.post("/v1/transcripts", dependencies=[Depends(auth)])
    async def create_transcript(request: Request):
        ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HTTPException(415, "application/json only: a meeting is created from its transcript, never audio")
        declared = request.headers.get("content-length") or ""
        if declared.isdigit() and int(declared) > live.MAX_BODY_BYTES:
            raise HTTPException(413, "transcript too large (5 MB at most)")
        body = bytearray()
        try:
            async for chunk in request.stream():
                body += chunk
                if len(body) > live.MAX_BODY_BYTES:
                    raise HTTPException(413, "transcript too large (5 MB at most)")
        except ClientDisconnect:
            return JSONResponse({"detail": "client disconnected"}, status_code=400)
        try:
            t = live.LiveTranscript.model_validate_json(bytes(body))
        except ValidationError as exc:  # the transcript itself is never echoed back
            return JSONResponse({"detail": exc.errors(include_url=False, include_context=False, include_input=False)},
                                status_code=422)
        try:
            meta, created = await run_in_threadpool(live.create_job, store, settings, t)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        log.info("live transcript %s %s (%d segments) -> %s", "accepted" if created else "duplicate",
                 hashlib.sha256(t.external_id.encode()).hexdigest()[:12], len(t.segments), meta["id"])
        return JSONResponse({"id": meta["id"], "status": meta["status"], "duplicate": not created},
                            status_code=201 if created else 200)

    @app.get("/v1/calendar/current", dependencies=[Depends(auth)])
    def calendar_current(at: str | None = None):
        when = datetime.now(ZoneInfo("UTC"))
        if at:
            try:
                # an unencoded "+01:00" in a query string arrives as " 01:00"
                when = datetime.fromisoformat(re.sub(r" (\d\d:?\d\d)$", r"+\1", at.strip()).replace("Z", "+00:00"))
            except ValueError:
                raise HTTPException(400, "at must be ISO-8601 with an offset") from None
            if when.tzinfo is None:
                raise HTTPException(400, "at must be ISO-8601 with an offset")
        if deps.upcoming is None:
            return {"event": None, "upcoming": []}
        return deps.upcoming.current(when)

    # ---- resumable uploads (tus 1.0.0) -------------------------------------------------------------
    def tus_headers(**extra) -> dict:
        h = {"Tus-Resumable": resumable.TUS_VERSION, "Cache-Control": "no-store"}
        h.update({k.replace("_", "-"): str(v) for k, v in extra.items() if v is not None})
        return h

    def tus_version(tus_resumable: str | None) -> None:
        if tus_resumable is not None and tus_resumable != resumable.TUS_VERSION:
            raise HTTPException(412, "unsupported Tus-Resumable version",
                                headers={"Tus-Version": resumable.TUS_VERSION})

    def upload_sha(sha: str) -> str:
        sha = sha.lower()
        if not _SHA.match(sha):
            raise HTTPException(404, "unknown upload", headers=tus_headers())
        return sha

    def completed(sha: str) -> dict | None:
        job_id = store.by_sha(sha)
        return store.read(job_id) if job_id else None

    @app.options("/v1/uploads", dependencies=[Depends(auth)])
    def tus_options():
        return Response(status_code=204, headers=tus_headers(
            Tus_Version=resumable.TUS_VERSION, Tus_Extension=resumable.EXTENSIONS, Tus_Max_Size=MAX_UPLOAD_BYTES))

    @app.post("/v1/uploads", dependencies=[Depends(auth)])
    async def tus_create(
        upload_length: int | None = Header(default=None),
        upload_metadata: str | None = Header(default=None),
        tus_resumable: str | None = Header(default=None),
    ):
        tus_version(tus_resumable)
        if upload_length is None or upload_length < 0:
            raise HTTPException(400, "Upload-Length is required (deferred length is not supported)",
                                headers=tus_headers())
        try:
            md = resumable.parse_metadata(upload_metadata)
        except ValueError as exc:
            raise HTTPException(400, str(exc), headers=tus_headers()) from exc
        sha = (md.get("sha256") or "").lower()
        if not _SHA.match(sha):
            raise HTTPException(400, "Upload-Metadata needs sha256 (64 hex chars)", headers=tus_headers())
        filename = Path(md.get("filename") or "").name.strip()
        if not filename:
            raise HTTPException(400, "Upload-Metadata needs filename", headers=tus_headers())
        if Path(filename).suffix.lower() not in AUDIO_EXT:
            raise HTTPException(415, f"not an audio file: {filename}", headers=tus_headers())
        # A recording the app shrank before sending (opt-in AAC 48 kbps) names the original's checksum too:
        # the server dedupes on either, so an original already here is never sent again in another form.
        source = (md.get("source_sha256") or "").lower() or None
        if source is not None and not _SHA.match(source):
            raise HTTPException(400, "source_sha256 must be 64 hex chars", headers=tus_headers())
        layout = channels.valid(md.get("channels"))
        if md.get("channels") and layout is None:
            log.warning("unknown channels layout in Upload-Metadata; taken as an ordinary recording")
        location = f"/v1/uploads/{sha}"
        if (meta := completed(sha) or (completed(source) if source else None)) is not None:  # nothing to send
            return JSONResponse({"duplicate": True, **public_job(meta)}, status_code=201, headers=tus_headers(
                Location=location, Upload_Offset=upload_length, X_Recording_Id=meta["id"], X_Duplicate="true"))
        if upload_length < resumable.MIN_SIZE:
            raise HTTPException(400, "upload is empty or too small to be a recording", headers=tus_headers())
        try:
            info = await run_in_threadpool(partials.create, sha, upload_length, filename, md.get("recorded_at") or None,
                                           source_sha256=source, title=clean_title(md.get("title")), channels=layout)
        except resumable.TooBig as exc:
            raise HTTPException(413, str(exc), headers=tus_headers()) from exc
        except resumable.Full as exc:
            raise HTTPException(507, str(exc), headers=tus_headers()) from exc
        return Response(status_code=201, headers=tus_headers(
            Location=location, Upload_Offset=info["offset"], Upload_Expires=resumable.http_date(info["expires"])))

    @app.head("/v1/uploads/{sha}", dependencies=[Depends(auth)])
    def tus_head(sha: str, tus_resumable: str | None = Header(default=None)):
        tus_version(tus_resumable)
        sha = upload_sha(sha)
        if (meta := completed(sha)) is not None:
            return Response(status_code=200, headers=tus_headers(
                Upload_Offset=meta.get("size", 0), Upload_Length=meta.get("size", 0), X_Recording_Id=meta["id"]))
        info = partials.info(sha)
        if info is None:
            return Response(status_code=404, headers=tus_headers())
        return Response(status_code=200, headers=tus_headers(
            Upload_Offset=info["offset"], Upload_Length=info["length"],
            Upload_Expires=resumable.http_date(info["expires"])))

    def register(sha: str):
        def move(path: Path, info: dict):
            extra = {key: info[k] for k, key in (("source_sha256", "source_sha256"), ("title", "given_title"),
                                                 ("channels", "channels")) if info.get(k)}
            return store.create(sha256=sha, staged_audio=path, filename=info["filename"], size=int(info["length"]),
                                recorded_at=info.get("recorded_at"), extra=extra)
        return move

    @app.patch("/v1/uploads/{sha}", dependencies=[Depends(auth)])
    async def tus_patch(
        sha: str,
        request: Request,
        upload_offset: int | None = Header(default=None),
        content_type: str | None = Header(default=None),
        tus_resumable: str | None = Header(default=None),
    ):
        tus_version(tus_resumable)
        sha = upload_sha(sha)
        if (content_type or "").split(";")[0].strip().lower() != "application/offset+octet-stream":
            raise HTTPException(415, "Content-Type must be application/offset+octet-stream", headers=tus_headers())
        if upload_offset is None or upload_offset < 0:
            raise HTTPException(400, "Upload-Offset is required", headers=tus_headers())
        if (meta := completed(sha)) is not None:  # a retry of the last chunk whose answer was lost
            return Response(status_code=204, headers=tus_headers(
                Upload_Offset=meta.get("size", 0), X_Recording_Id=meta["id"], X_Duplicate="true"))
        # The body goes to disk as it arrives (see resumable.Writer): when the link drops mid-chunk, every
        # byte that got here still counts, and the next HEAD says so.
        try:
            writer = await run_in_threadpool(partials.begin, sha, upload_offset)
        except resumable.Conflict as exc:
            raise HTTPException(409, f"upload is at offset {exc.offset}", headers=tus_headers(
                Upload_Offset=exc.offset)) from exc
        except resumable.Gone as exc:
            raise HTTPException(404, "unknown or expired upload; create it again", headers=tus_headers()) from exc
        cut, refused = False, None
        try:
            async for piece in request.stream():
                if writer.received + len(piece) > resumable.MAX_CHUNK:
                    refused = HTTPException(413, f"chunk over {resumable.MAX_CHUNK} bytes", headers=tus_headers())
                    break
                await run_in_threadpool(writer.write, piece)
        except ClientDisconnect:
            cut = True  # what arrived is a correct prefix of the chunk, and already written
        except resumable.Superseded as exc:  # a newer PATCH of this upload took over; this one is stale
            refused = HTTPException(409, f"upload is at offset {exc.offset}", headers=tus_headers(
                Upload_Offset=exc.offset))
        except resumable.TooBig as exc:
            refused = HTTPException(400, str(exc), headers=tus_headers())
        finally:
            info = await run_in_threadpool(writer.finish)
        if info is None:
            raise HTTPException(404, "unknown or expired upload; create it again", headers=tus_headers())
        if cut:
            log.info("upload of %s cut off by the client after %d bytes of this chunk, at %d of %d bytes; kept, "
                     "it will resume", info["filename"], writer.received, info["offset"], info["length"])
        if refused is not None and not cut:
            raise refused
        try:  # all bytes here (even if the answer can't reach the client): verify and create the job now
            done = await run_in_threadpool(partials.take_complete, sha, register(sha))
        except resumable.Mismatch as exc:
            raise HTTPException(460, "checksum mismatch; the upload was discarded, start again",
                                headers=tus_headers()) from exc
        if cut:
            return Response(status_code=400)  # nobody is listening
        if done is None:
            return Response(status_code=204, headers=tus_headers(
                Upload_Offset=info["offset"], Upload_Expires=resumable.http_date(info["expires"])))
        meta, created = done
        log.info("upload %s %s (%d bytes, resumable) -> %s", "accepted" if created else "duplicate",
                 info["filename"], info["length"], meta["id"])
        return Response(status_code=204, headers=tus_headers(
            Upload_Offset=info["length"], X_Recording_Id=meta["id"], X_Duplicate="false" if created else "true"))

    @app.delete("/v1/uploads/{sha}", dependencies=[Depends(auth)])
    def tus_delete(sha: str, tus_resumable: str | None = Header(default=None)):
        tus_version(tus_resumable)
        if not partials.delete(upload_sha(sha)):
            raise HTTPException(404, "unknown upload", headers=tus_headers())
        return Response(status_code=204, headers=tus_headers())

    @app.get("/v1/recordings", dependencies=[Depends(auth)])
    def recent(limit: int = 50, person: str | None = None):
        rows = [recording_row(m) for m in store.recent(max(1, min(limit, 5000))) if not merge.hidden(store, m)]
        if person:
            pid = deps.bank.resolve_id(person) if deps.bank else person
            rows = [r for r in rows if any(p["person"] == pid for p in r.get("participants", []))]
        return {"recordings": rows}

    @app.get("/v1/transcription", dependencies=[Depends(auth)])
    def transcription():
        """Whether transcription is held up for want of credits, and how many recordings wait for it (Memory ▸
        Data health says so on the meetings row)."""
        waiting = sum(1 for d in store.jobs.iterdir()
                      if d.is_dir() and (m := store.read(d.name)) and m.get("status") in ("queued", "retry")
                      and m.get("reason") == pipeline.OUT_OF_CREDITS)
        return {"outOfCredits": waiting > 0, "waiting": waiting, "reason": pipeline.OUT_OF_CREDITS if waiting else None}

    @app.get("/v1/fireflies/skipped", dependencies=[Depends(auth)])
    def fireflies_skipped(limit: int = 50):
        """Fireflies meetings the importer did not import, and why (never silent)."""
        p = settings.data_dir / "fireflies.json"
        skipped = (json.loads(p.read_text()) if p.exists() else {}).get("skipped") or {}
        rows = [{"id": fid, "title": i.get("title"), "reason": i.get("reason"), "job": i.get("job"),
                 "minutes": i.get("minutes"), "at": i.get("at")} for fid, i in skipped.items()]
        rows.sort(key=lambda r: -(r["at"] or 0))
        return {"skipped": rows[:max(1, min(limit, 1000))]}

    def live_notes(meta: dict) -> list[dict]:
        """The Live sessions merged into this meeting: their id (its own detail still opens), title and the
        summary the owner's Mac made (his notes)."""
        out = []
        for lid in meta.get("merged_live") or []:
            lm = store.read(lid)
            if not lm:
                continue
            p = store.dir(lid) / "summary.json"
            vp = store.dir(lid) / "vault.json"
            out.append({"id": lid, "status": lm.get("status"),
                        "title": (json.loads(vp.read_text()).get("title") if vp.exists() else None)
                        or (lm.get("live") or {}).get("title"),
                        "summary": json.loads(p.read_text()) if p.exists() else None})
        return out

    @app.get("/v1/recordings/sha/{sha}", dependencies=[Depends(auth)])
    def by_sha(sha: str):
        job_id = store.by_sha(sha.lower()) if _SHA.match(sha.lower()) else None
        meta = store.read(job_id) if job_id else None
        if not meta:
            raise HTTPException(404, "unknown")
        return public_job(meta)

    @app.get("/v1/recordings/{job_id}", dependencies=[Depends(auth)])
    def status(job_id: str):
        if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", job_id):
            raise HTTPException(404, "unknown")
        meta = store.read(job_id)
        if not meta:
            raise HTTPException(404, "unknown")
        return public_job(meta)

    _people_cache: dict[str, tuple[float, list]] = {}

    def participants(job_id: str) -> list[dict]:
        """[{speaker, label, person, named, owner}] for a meeting; cached by voices.json mtime."""
        p = store.dir(job_id) / "voices.json"
        if not p.exists():
            return []
        m = p.stat().st_mtime
        hit = _people_cache.get(job_id)
        if not hit or hit[0] != m:
            v = speakers.load_voices(store.dir(job_id)) or {}
            gone = set(v.get("silent") or [])  # every line given to someone else
            rows = [{"speaker": n, "person": s.get("person")} for n, s in sorted(v.get("speakers", {}).items())
                    if n not in gone]
            rows += [{"speaker": n, "person": None, "override": name} for n, name in v.get("overrides", {}).items()
                     if name and n not in gone]
            hit = (m, rows)
            _people_cache[job_id] = hit
        out = []
        for row in hit[1]:
            pid = row.get("person")
            name = row.get("override") or (deps.bank.name(pid) if deps.bank and pid else None)
            out.append({"speaker": row["speaker"], "person": pid, "named": bool(name),
                        "owner": bool(deps.bank and deps.bank.is_owner(pid)) or is_owner_name(row.get("override")),
                        "label": name or (deps.bank.anon_label(pid) if deps.bank and pid else f"Speaker {row['speaker']}")})
        return out

    def is_owner_name(name: str | None) -> bool:
        """A speaker without a voiceprint named as the owner (a live transcript's speaker 1, or "it's me")."""
        return bool(name) and name.casefold() in {n.casefold() for n in owner_names()}

    def recording_row(meta: dict) -> dict:
        row = public_job(meta)
        if meta.get("status") == "done":
            row["participants"] = participants(meta["id"])
        return row

    def done_job(job_id: str) -> tuple[dict, Path, dict]:
        if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", job_id):
            raise HTTPException(404, "unknown")
        meta = store.read(job_id)
        d = store.dir(job_id)
        if not meta or meta.get("status") != "done" or not (d / "vault.json").exists():
            raise HTTPException(404, "not processed yet")
        return meta, d, json.loads((d / "vault.json").read_text())

    def voice_bank():
        if deps.bank is None:
            raise HTTPException(503, "voice recognition is not enabled")
        return deps.bank

    def person_view(pid: str, p: dict, bank, index: dict, with_suggestions: bool = False) -> dict:
        e = index.get(pid, {"jobs": set(), "seconds": 0.0, "pairs": []})
        # the newest meeting by its instant (not by its wall-clock text: two zones), said with its offset
        dated = [m for j in e["jobs"] if (m := store.read(j) or {}).get("meeting_start")]
        last = start_with_offset(max(dated, key=recorded_epoch)) if dated else None
        out = {"id": pid, "name": p.get("name"), "owner": bool(p.get("owner")), "label": p.get("name") or bank.anon_label(pid),
               "meetings": len(e["jobs"]), "seconds": round(e["seconds"], 1), "aliases": p.get("aliases", []),
               "last_seen": last, "recognition": recognition(p)}
        if with_suggestions and not p.get("name"):
            out["suggestions"] = [x.as_dict() for x in suggest.suggest(store, bank, pid, pairs=e["pairs"], roster=deps.roster)]
        return out

    def recognition(p: dict) -> dict:
        """What the voiceprint learned from the user: confirmed samples and "not them" answers."""
        samples = p.get("samples", [])
        return {"samples": len(samples), "confirmed": sum(1 for s in samples if voices.trusted(s)),
                "negatives": len(p.get("negatives", []))}

    def with_registry(views: list[dict]) -> list[dict]:
        """Suggestions that name exactly one registry person by full name offer that person (one batch lookup)."""
        if deps.people is None:
            return views
        sugs = [s for v in views for s in v.get("suggestions", []) if not s.get("person")]
        hits = deps.people.full_name_matches(s["name"] for s in sugs)
        for s in sugs:
            if (hit := hits.get(s["name"])):
                s["person_id"], s["person_name"] = hit["id"], hit["name"]
        return views

    def bank_snapshot(bank) -> dict:
        # read endpoints never wait for the worker: copy under the lock only if it is free right now
        if speakers.VOICE_LOCK.acquire(timeout=0.5):
            try:
                return {pid: dict(p) for pid, p in bank.people.items()}
            finally:
                speakers.VOICE_LOCK.release()
        return {pid: dict(p) for pid, p in list(bank.people.items())}

    def stamp(path: Path | None):
        try:
            return path.stat().st_mtime_ns if path else None
        except OSError:
            return None

    def unknown_state(people: dict, now: float) -> tuple:
        """Everything the unknown-voices list is computed from, cheap to read and compare (milliseconds):
        each voice's name, aliases, "not them" answers, snooze and samples (the vectors are held, so a
        replaced vector differs by identity), every meeting's files, the Telegram pacing state, the contacts
        and the people registry (its WAL too: SQLite writes land there first)."""
        bank_part = tuple(sorted(
            (pid, p.get("name"), bool(p.get("owner")), tuple(p.get("aliases", [])), tuple(p.get("not", [])),
             len(p.get("negatives", [])), float(p.get("skip_until", 0)) > now,
             tuple((s.get("source"), s.get("weight"), len(s.get("clips") or ()), voices.trusted(s), s.get("vector"))
                   for s in p.get("samples", [])))
            for pid, p in people.items()))
        jobs = tuple(sorted((d.name, *(stamp(d / f) for f in ("meta.json", "voices.json", "summary.json", "vault.json")))
                            for d in store.jobs.iterdir() if d.is_dir()))
        db = getattr(deps.people, "db_path", None)
        files = (stamp(questions_path(settings)), stamp(getattr(deps.roster, "path", None)),
                 stamp(db), stamp(db.with_name(db.name + "-wal")) if db else None)
        return bank_part, jobs, files

    unknown_cache: dict = {"state": None, "body": None}
    unknown_lock = threading.Lock()

    def unknown_body() -> bytes:
        """The unknown-voices list as JSON. Computing it scores every anonymous voice against everyone
        (seconds); it is recomputed only when something it reads changed, and kept warm in the background."""
        bank = voice_bank()
        with unknown_lock:
            people, now = bank_snapshot(bank), time.time()
            state = unknown_state(people, now)
            if unknown_cache["state"] == state:
                return unknown_cache["body"]
            index = asking.voice_index(store)
            asked = asking.load_state(questions_path(settings))
            asked["asked"] = {}  # the app shows everything, regardless of Telegram pacing
            ids = asking.candidates(store, people, asked, now, index, bank=bank)
            views = with_registry([person_view(pid, people[pid], bank, index, with_suggestions=True) for pid in ids])
            body = json.dumps({"voices": views}, ensure_ascii=False, separators=(",", ":")).encode()
            unknown_cache.update(state=state, body=body)
            return body

    def warm_unknown() -> None:
        """Keep the People tab instant: recompute the unknown-voices list soon after anything changes."""
        while True:
            try:
                unknown_body()
            except Exception:  # noqa: BLE001 - a request recomputes it anyway
                log.exception("warming the unknown voices failed")
            if stop.wait(UNKNOWN_WARM_S):
                return

    VOICE_ERRORS = {KeyError: "unknown voice", ValueError: ""}

    def accepted(kind: str, subject: str | None, name: str | None, work) -> JSONResponse:
        """A voice change run as a task (?async=true): 202 with the task; the app polls /v1/voices/tasks/{id}."""
        task = voice_tasks.create(kind, subject, name)
        # The task as it was accepted: read after the thread starts, it was whatever the work had got to by
        # then (a speaker's voice found or not), so the 202 differed from run to run.
        view = task.view()
        voice_tasks.run(task, work, VOICE_ERRORS)
        return JSONResponse(view, status_code=202)

    @app.get("/v1/voices/tasks", dependencies=[Depends(auth)])
    def voice_task_list():
        return {"tasks": [t.view() for t in voice_tasks.recent()]}

    @app.get("/v1/voices/tasks/{tid}", dependencies=[Depends(auth)])
    def voice_task(tid: str):
        t = voice_tasks.get(tid)
        if t is None:
            raise HTTPException(404, "unknown task (the server may have restarted)")
        return t.view()

    @app.get("/v1/recordings/{job_id}/detail", dependencies=[Depends(auth)])
    def detail(job_id: str):
        meta, d, placed = done_job(job_id)
        summary = json.loads((d / "summary.json").read_text())
        v = speakers.load_voices(d)  # files are replaced atomically: safe to read while the worker runs
        turns = speakers.meeting_turns(d, v)
        names, info, _ = speakers.resolve(deps.bank, v, speakers.meeting_counts(store) if deps.bank else {},
                                          {t.speaker for t in turns})
        people = speaker_rows(v, turns, names, info)
        matching = add_guesses(job_id, meta, d, summary, people)
        nearby = []
        if deps.calendar is not None and meta.get("meeting_utc"):
            try:
                start = datetime.fromisoformat(meta["meeting_utc"])
                nearby = deps.calendar.events_near(start, start + timedelta(seconds=float(meta.get("duration_s") or 60)))
            except Exception:  # noqa: BLE001 - context is a bonus
                log.exception("nearby events failed for %s", job_id)
        zone = None
        try:
            zone = ZoneInfo(meta["tz"]) if meta.get("tz") and "/" in meta["tz"] else None
        except Exception:  # noqa: BLE001 - unknown zone: leave times as they are
            zone = None

        def local(ev: dict | None) -> dict | None:
            """Event times in the meeting's own time zone, as the owner lived them."""
            if not ev or zone is None:
                return ev
            out = dict(ev)
            for k in ("start", "end"):
                if out.get(k):
                    try:
                        out[k] = datetime.fromisoformat(out[k]).astimezone(zone).replace(tzinfo=None).isoformat()
                    except ValueError:
                        pass
            return out

        return {
            **public_job(meta), "title": placed.get("title"),
            "summary": attribution.relabel(summary, names, {t.speaker for t in turns}), "speakers": people,
            "place_detail": meta.get("place"), "calendar": local(meta.get("calendar")),
            "nearby_events": [local(e) for e in nearby],
            "turns": turn_rows(turns),
            "line_suggestions": suggestion_view(v, names), "matching": matching,
            "audio": f"/v1/recordings/{job_id}/audio" if vault.audio_of(placed) else None,
            "note": Path(placed["note"]).name,
            "live_notes": live_notes(meta),
        }

    def match_inputs(meta: dict, summary: dict, people: list[dict]):
        unnamed = {r["speaker"] for r in people if not r["named"] and not r["owner"]}
        cal = meta.get("calendar") if isinstance(meta.get("calendar"), dict) else {}
        attendees = [a for a in cal.get("attendees") or [] if (a.get("name") or a.get("email"))
                     and not any(suggest.same_name(a.get("name") or a.get("email"), o) for o in owner_names())]
        invitees = [a.get("name") or a.get("email") for a in attendees]
        known = sorted({n for _, n in suggest.known_names(deps.bank)}) if deps.bank else []
        return unnamed, invitees, known, meeting_members(cal.get("title") or "", attendees)

    def meeting_members(title: str, attendees: list[dict]) -> list:
        """The meeting's people from the owner's Telegram groups (groups.py), with their registry person and name."""
        path = os.environ.get("TELEGRAM_GROUPS", "/bot-data/telegram-groups.json")
        d = groups.directory(groups.load(Path(path)), title, attendees, {n.casefold() for n in owner_names()})
        if not d.members or deps.people is None:
            return d.members
        try:
            with deps.people.session() as sess:
                reg = sess.reg
                owner = set()

                def lookup(tg_id: int):
                    pid = reg.by_identifier("tg", str(tg_id))
                    row = reg.person(reg.resolve(pid)) if pid else None
                    if row is None:
                        return None
                    if row["is_owner"]:
                        owner.add(tg_id)
                    pid = reg.resolve(pid)
                    aliases = [r[0] for r in reg.db.execute("SELECT text FROM alias WHERE person_id = ?", (pid,))]
                    emails = [r[0] for r in reg.db.execute("SELECT value FROM identifier WHERE person_id = ? AND kind = 'email'", (pid,))]
                    return pid, row["display_name"], aliases, emails
                groups.with_registry(d, lookup, attendees)
                return [m for m in d.members if m.id not in owner]
        except Exception:  # noqa: BLE001 - without the registry the Telegram names still help
            log.exception("people registry lookup for the meeting's group failed")
            return d.members

    def owner_names() -> list[str]:
        return [settings.owner_name, *settings.owner_aliases]

    def run_match(d: Path, meta: dict, summary: dict, people: list[dict]) -> dict:
        unnamed, invitees, known, members = match_inputs(meta, summary, people)
        return match.compute(d, summary, (d / "summary.json").stat().st_mtime, unnamed, invitees, known,
                             settings.owner_name, {n.lower() for n in owner_names()}, deps.match_call, members)

    def add_guesses(job_id: str, meta: dict, d: Path, summary: dict, people: list[dict]) -> bool:
        """Puts each unnamed speaker's likely person on its row ("guess"); starts the matching in the background the
        first time a meeting is opened with unnamed speakers the summary has names for. True while it runs."""
        found = match.load(d, (d / "summary.json").stat().st_mtime)
        unnamed = {r["speaker"] for r in people if not r["named"] and not r["owner"]}
        if found is None:
            if deps.match_call and unnamed and any((g.get("name") or "").strip() for g in summary.get("speakers") or []):
                match.start(job_id, lambda: run_match(d, meta, summary, people), log)
            return match.running(job_id)
        for r in people:
            g = found.get(r["speaker"])
            if g and r["speaker"] in unnamed:
                r["guess"] = g
        return match.running(job_id)

    @app.post("/v1/recordings/{job_id}/speakers/match", dependencies=[Depends(auth)])
    def match_speakers(job_id: str):
        """Matches the meeting's unnamed speakers to people again now (the People tab's "Match from transcript")."""
        if deps.match_call is None:
            raise HTTPException(503, "speaker matching is not configured")
        meta, d, _ = done_job(job_id)
        summary = json.loads((d / "summary.json").read_text())
        v = speakers.load_voices(d)
        turns = speakers.meeting_turns(d, v)
        names, info, _ = speakers.resolve(deps.bank, v, speakers.meeting_counts(store) if deps.bank else {},
                                          {t.speaker for t in turns})
        found = run_match(d, meta, summary, speaker_rows(v, turns, names, info))
        return {"matches": {str(k): g for k, g in found.items()}}

    def speaker_rows(v: dict | None, turns, names: dict, info: dict) -> list[dict]:
        out = []
        for n in sorted({t.speaker for t in turns}):
            s_info = (v or {}).get("speakers", {}).get(n, {})
            pid = s_info.get("person")
            out.append({"speaker": n, "label": names.get(n) or (deps.bank.anon_label(pid) if deps.bank and pid and
                                                                   s_info.get("lines") else f"Speaker {n}"),
                        "person": pid, "named": bool(names.get(n)), "voice": info.get(n), "score": s_info.get("score"),
                        "seconds": s_info.get("seconds"),
                        "owner": bool(deps.bank and deps.bank.is_owner(pid))
                        or (not pid and is_owner_name((v or {}).get("overrides", {}).get(n))),
                        "lines": sum(1 for t in turns if t.speaker == n)})
        return out

    def turn_rows(turns) -> list[dict]:
        return [{"speaker": t.speaker, "start": round(t.start, 2), "end": round(t.end, 2), "text": t.text,
                 "w0": t.w0, "w1": t.w1, **({"by": t.by} if t.by else {})} for t in turns]

    def suggestion_view(v: dict | None, names: dict) -> dict:
        """{"pending": bool, "failed"?, "items": [{"speaker", "label", "person", "count", "lines"}]} - lines still
        attributed as when the suggestion was made (a line corrected since then drops out)."""
        v = v or {}
        sug = v.get("line_suggestions") or {}
        ovs = v.get("line_overrides") or []
        items = []
        for it in sug.get("items") or []:
            rows = [x for x in it["lines"] if not any(speakers.lines.overlaps(o, x["w0"], x["w1"]) for o in ovs)]
            if rows:
                n, pid = int(it["speaker"]), it.get("person")
                label = names.get(n) or (deps.bank.anon_label(pid) if deps.bank and pid else f"Speaker {n}")
                items.append({"speaker": n, "label": label, "person": pid, "count": len(rows), "lines": rows})
        out = {"pending": bool(v.get("lines_pending")), "items": items}
        if sug.get("status") == "failed":
            out["failed"] = True
        return out

    def line_body(body: dict) -> list[dict]:
        spans = body.get("lines")
        if not isinstance(spans, list) or not spans or len(spans) > 500:
            raise HTTPException(400, "lines must be a list of 1-500 {start, end} or {w0, w1}")
        out = []
        for x in spans:
            if not isinstance(x, dict):
                raise HTTPException(400, "each line is {start, end} or {w0, w1}")
            try:
                row = {k: (int(x[k]) if k in ("w0", "w1") else float(x[k])) for k in ("w0", "w1", "start", "end")
                       if x.get(k) is not None}
            except (TypeError, ValueError):
                raise HTTPException(400, "line positions must be numbers")
            if not ({"w0", "w1"} <= set(row) or {"start", "end"} <= set(row)):
                raise HTTPException(400, "each line is {start, end} or {w0, w1}")
            out.append(row)
        return out

    def meeting_view(job_id: str) -> dict:
        """The parts of /detail a line correction changes."""
        d = store.dir(job_id)
        v = speakers.load_voices(d)
        turns = speakers.meeting_turns(d, v)
        names, info, _ = speakers.resolve(deps.bank, v, speakers.meeting_counts(store) if deps.bank else {},
                                          {t.speaker for t in turns})
        return {"turns": turn_rows(turns), "speakers": speaker_rows(v, turns, names, info),
                "line_suggestions": suggestion_view(v, names)}

    @app.post("/v1/recordings/{job_id}/lines", dependencies=[Depends(auth)])
    async def assign_lines(job_id: str, body: dict = Body(...)):
        """Who spoke these lines: an existing speaker of the meeting, a person (voice id or "me"), a name
        (a known person, or someone new by that name; "person_id" links a registry person), or "new"."""
        done_job(job_id)
        spans = line_body(body)
        keys = [k for k in ("speaker", "person", "name", "new") if body.get(k) not in (None, "", False)]
        if len(keys) != 1:
            raise HTTPException(400, "give exactly one of speaker, person, name, new")
        target = {keys[0]: body[keys[0]]}
        if "name" in target:
            target["name"] = " ".join(str(target["name"]).split())
            if len(target["name"]) > 80:
                raise HTTPException(400, "name must be at most 80 characters")
        by = "suggestion" if body.get("suggested") else "user"
        picked = person_pick(body)

        def work():
            with speakers.VOICE_LOCK, (picked(target["name"]) if "name" in target else contextlib_null()):
                result = speakers.assign_lines(store, settings, deps.bank, job_id, spans, target, by, deps.write_pdf)
            line_worker.add(job_id)
            return {**result, **meeting_view(job_id)}
        try:
            return await run_in_threadpool(work)
        except KeyError as exc:
            raise HTTPException(404, f"unknown {exc.args[0] if exc.args else 'line'}")

    @app.post("/v1/recordings/{job_id}/lines/undo", dependencies=[Depends(auth)])
    async def undo_lines(job_id: str, body: dict = Body(...)):
        done_job(job_id)
        spans = line_body(body)

        def work():
            with speakers.VOICE_LOCK:
                result = speakers.unassign_lines(store, settings, deps.bank, job_id, spans, deps.write_pdf)
            line_worker.add(job_id)
            return {**result, **meeting_view(job_id)}
        try:
            return await run_in_threadpool(work)
        except KeyError as exc:
            raise HTTPException(404, f"unknown {exc.args[0] if exc.args else 'line'}")

    @app.get("/v1/recordings/{job_id}/lines/suggestions", dependencies=[Depends(auth)])
    def line_suggestions(job_id: str):
        _, d, _ = done_job(job_id)
        v = speakers.load_voices(d)
        turns = speakers.meeting_turns(d, v)
        names, _, _ = speakers.resolve(deps.bank, v, None, {t.speaker for t in turns})
        return suggestion_view(v, names)

    @app.post("/v1/recordings/{job_id}/lines/suggestions/{n}/dismiss", dependencies=[Depends(auth)])
    def dismiss_line_suggestion(job_id: str, n: int):
        done_job(job_id)
        with speakers.VOICE_LOCK:
            try:
                speakers.dismiss_suggestion(store, job_id, n)
            except KeyError:
                raise HTTPException(404, "no such suggestion")
        return line_suggestions(job_id)

    @app.get("/v1/recordings/{job_id}/audio", dependencies=[Depends(auth)])
    def audio(job_id: str):
        _, _, placed = done_job(job_id)
        p = vault.audio_of(placed)
        if p is None:
            raise HTTPException(404, "this meeting has no audio (a live transcript)")
        if not p.exists():
            raise HTTPException(404, "audio is gone from the vault")
        return FileResponse(p, media_type="audio/mp4" if p.suffix.lower() in (".m4a", ".mp4") else "application/octet-stream")

    @app.get("/v1/voices", dependencies=[Depends(auth)])
    def list_voices():
        bank = voice_bank()
        people, index = bank_snapshot(bank), asking.voice_index(store)
        return {"voices": [person_view(pid, p, bank, index) for pid, p in people.items()]}

    @app.get("/v1/voices/unknown", dependencies=[Depends(auth)])
    def unknown_voices():
        return Response(unknown_body(), media_type="application/json")

    @app.get("/v1/voices/{pid}", dependencies=[Depends(auth)])
    def voice_detail(pid: str):
        bank = voice_bank()
        pid = bank.resolve_id(pid)
        people = bank_snapshot(bank)
        if pid not in people:
            raise HTTPException(404, "unknown voice")
        index = asking.voice_index(store)
        out = with_registry([person_view(pid, people[pid], bank, index, with_suggestions=True)])[0]
        out["samples"] = speakers.person_samples(store, bank, pid)
        similar = sorted(((bank.similarity(pid, o), o) for o, p in people.items() if o != pid and p["samples"]), reverse=True)
        out["similar"] = [{"id": o, "label": people[o].get("name") or bank.anon_label(o), "score": round(sc, 3),
                           "named": bool(people[o].get("name"))} for sc, o in similar[:6] if sc > 0.3]
        return out

    @app.post("/v1/voices/split", dependencies=[Depends(auth)])
    async def split_voice(body: dict = Body(...), run_async: bool = Query(False, alias="async")):
        bank = voice_bank()
        source = str(body.get("source", ""))

        def work():
            with speakers.VOICE_LOCK:
                return speakers.split_sample(store, settings, bank, source, deps.write_pdf)
        if run_async:
            return accepted("split", None, None, work)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown sample")

    @app.post("/v1/voices/{pid}/samples/{source}/not", dependencies=[Depends(auth)])
    async def not_voice_sample(pid: str, source: str, run_async: bool = Query(False, alias="async")):
        """This sample (a meeting speaker or a voice note) is not this person."""
        bank = voice_bank()

        def work():
            with speakers.VOICE_LOCK:
                return speakers.not_sample(store, settings, bank, pid, source, deps.write_pdf)
        if run_async:
            return accepted("not", None, None, work)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown voice or sample")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/v1/voices/{pid}/not", dependencies=[Depends(auth)])
    async def not_voice(pid: str, body: dict = Body(...), run_async: bool = Query(False, alias="async")):
        """{"person": id | name | "me"}: this voice is not that person (never merged or suggested again)."""
        bank = voice_bank()
        person = str(body.get("person", "")).strip()
        if not person:
            raise HTTPException(400, "person is required")

        def work():
            with speakers.VOICE_LOCK:
                result = speakers.not_voice(store, settings, bank, pid, person, deps.write_pdf)
                asking.answered(questions_path(settings), pid)
                return result
        if run_async:
            return accepted("not", bank.resolve_id(pid), None, work)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown voice or person")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/v1/voices/{pid}/merge", dependencies=[Depends(auth)])
    async def merge_voice(pid: str, body: dict = Body(...), run_async: bool = Query(False, alias="async")):
        bank = voice_bank()
        into = str(body.get("into", ""))

        def work():
            with speakers.VOICE_LOCK:
                result = speakers.merge_people(store, settings, bank, pid, into, deps.write_pdf)
                asking.answered(questions_path(settings), pid)
                return result
        if run_async:
            return accepted("merge", bank.resolve_id(into), None, work)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown voice")

    async def sample_file(stem: str, fmt: str, pick, missing: str) -> FileResponse:
        """The cached sample `stem` in `fmt` (ogg | m4a), built on first ask. Every build writes a temporary file of its
        own and renames it into place, so two first asks at once (the waveform and the player) never share one."""
        if fmt not in SAMPLE_TYPES:
            raise HTTPException(400, "format must be ogg or m4a")
        cache = settings.data_dir / "voices" / "samples"
        cache.mkdir(parents=True, exist_ok=True)
        ogg, dest = cache / f"{stem}.ogg", cache / f"{stem}.{fmt}"

        async def build(out: Path, make) -> None:
            tmp = cache / f".{out.name}.{uuid.uuid4().hex}.tmp{out.suffix}"
            try:
                await run_in_threadpool(make, tmp)
                os.replace(tmp, out)
            finally:
                tmp.unlink(missing_ok=True)

        if not dest.exists():
            if not ogg.exists():
                clips = await run_in_threadpool(pick)
                if not clips:
                    raise HTTPException(404, missing)
                await build(ogg, lambda tmp: deps.build_voice(clips, tmp))
            if fmt == "m4a":
                await build(dest, lambda tmp: deps.voice_m4a(ogg, tmp))
        return FileResponse(dest, media_type=SAMPLE_TYPES[fmt])

    @app.get("/v1/recordings/{job_id}/speakers/{n}/sample", dependencies=[Depends(auth)])
    async def speaker_sample(job_id: str, n: int, fmt: str = Query("ogg", alias="format")):
        done_job(job_id)
        return await sample_file(f"{job_id}-{n}", fmt, lambda: asking.pick_clips(store, "", asking.CLIPS, (job_id, n)),
                                 "no clips for this speaker")

    @app.get("/v1/voices/{pid}/sample", dependencies=[Depends(auth)])
    async def voice_sample(pid: str, fmt: str = Query("ogg", alias="format")):
        bank = voice_bank()
        pid = bank.resolve_id(pid)
        if pid not in bank.people:
            raise HTTPException(404, "unknown voice")
        return await sample_file(f"{pid}-{len(bank.people[pid]['samples'])}", fmt, lambda: asking.pick_clips(store, pid),
                                 "no clips for this voice")

    @app.post("/v1/voices/{pid}/name", dependencies=[Depends(auth)])
    async def name_voice(pid: str, body: dict = Body(...), run_async: bool = Query(False, alias="async")):
        bank = voice_bank()
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 80:
            raise HTTPException(400, "name must be 1-80 characters")
        picked = person_pick(body)

        def work():
            with speakers.VOICE_LOCK, picked(name):
                result = speakers.name_person(store, settings, bank, bank.resolve_id(pid), name, deps.write_pdf)
                asking.answered(questions_path(settings), pid)
                return result
        if run_async:
            if bank.resolve_id(pid) not in bank.people:
                raise HTTPException(404, "unknown voice")
            return accepted("name", bank.resolve_id(pid), name, work)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown voice")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/v1/voices/{pid}/unname", dependencies=[Depends(auth)])
    async def unname_voice(pid: str):
        """Forget this voice's name everywhere (it was named wrongly); it becomes anonymous again."""
        bank = voice_bank()

        def work():
            with speakers.VOICE_LOCK:
                return speakers.unname_person(store, settings, bank, bank.resolve_id(pid), deps.write_pdf)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown voice")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/v1/recordings/{job_id}/speakers/{n}/name", dependencies=[Depends(auth)])
    async def name_meeting_speaker(job_id: str, n: int, body: dict = Body(...),
                                   run_async: bool = Query(False, alias="async")):
        bank = voice_bank()
        done_job(job_id)
        name = str(body.get("name", "")).strip()
        if len(name) > 80:
            raise HTTPException(400, "name must be at most 80 characters")
        picked = person_pick(body)

        def work():
            with speakers.VOICE_LOCK, picked(name):
                return speakers.name_speaker(store, settings, bank, job_id, n, name, deps.write_pdf)
        if run_async:
            return accepted("name", None, name, work)
        return await run_in_threadpool(work)

    @app.post("/v1/recordings/{job_id}/speakers/{n}/not", dependencies=[Depends(auth)])
    async def not_meeting_speaker(job_id: str, n: int, body: dict = Body(...),
                                  run_async: bool = Query(False, alias="async")):
        """{"person": id | name | "me"}: this speaker is not that person - remembered as a counter-example."""
        bank = voice_bank()
        done_job(job_id)
        person = str(body.get("person", "")).strip()
        if not person:
            raise HTTPException(400, "person is required")

        def work():
            with speakers.VOICE_LOCK:
                return speakers.not_speaker(store, settings, bank, job_id, n, person, deps.write_pdf)
        if run_async:
            return accepted("not", None, None, work)
        try:
            return await run_in_threadpool(work)
        except KeyError:
            raise HTTPException(404, "unknown speaker or person")

    @app.post("/v1/recordings/{job_id}/retranscribe", dependencies=[Depends(auth)], status_code=202)
    async def retranscribe(job_id: str):
        done_job(job_id)

        def work():
            try:
                return speakers.retranscribe(store, deps.bank, job_id)
            except ValueError as exc:
                raise HTTPException(409, str(exc))
        meta = await run_in_threadpool(work)
        return {**public_job(meta), "diarization_threshold": settings.scribe_diarization_threshold}

    @app.post("/v1/recordings/{job_id}/revoice", dependencies=[Depends(auth)], status_code=202)
    async def revoice(job_id: str):
        """Redo speakers (incl. merging fragments of one voice), summary, note and PDF from the existing
        transcript - no new transcription, so no ElevenLabs cost."""
        done_job(job_id)

        def work():
            try:
                return speakers.retranscribe(store, deps.bank, job_id, keep_transcript=True)
            except ValueError as exc:
                raise HTTPException(409, str(exc))
        return public_job(await run_in_threadpool(work))

    @app.post("/v1/recordings/{job_id}/summary/retry", dependencies=[Depends(auth)])
    async def retry_summary(job_id: str):
        """Summarize a meeting whose summary failed again now, and redo its note, PDF, title and Telegram PDF
        (as the automatic retries do, but at once and whatever their count). 409 when the summary did not fail."""
        done_job(job_id)

        def work():
            try:
                return pipeline.retry_summary(job_id, store, settings, deps, by_hand=True)
            except ValueError as exc:
                raise HTTPException(409, str(exc))
        r = await run_in_threadpool(work)
        summary = json.loads((store.dir(job_id) / "summary.json").read_text())
        return {"id": job_id, "summary_retry": r, "title": summary.get("title"), "error": summary.get("_error")}

    @app.post("/v1/voices/{pid}/skip", dependencies=[Depends(auth)])
    def skip_voice(pid: str):
        bank = voice_bank()
        with speakers.VOICE_LOCK:
            try:
                asking.skip(bank, questions_path(settings), bank.resolve_id(pid))
            except KeyError:
                raise HTTPException(404, "unknown voice")
        return {"skipped": pid}

    # ------------------------------------------------------------------ people registry

    def person_pick(body: dict):
        """{"person_id": "p_..."}: the user picked a registry person for this name - link exactly them."""
        pid = str(body.get("person_id") or "").strip()
        if pid and not re.fullmatch(r"p_[0-9a-f]{6,32}", pid):
            raise HTTPException(400, "bad person_id")
        return lambda name: (deps.people.prefer(name, pid) if deps.people is not None and pid
                             else contextlib_null())

    @contextmanager
    def registry():
        if deps.people is None:
            raise HTTPException(503, "people registry is not configured")
        try:
            with deps.people.session() as s:
                yield s
        except Unavailable as exc:
            raise HTTPException(503, f"people registry is not available: {exc}")

    def text_field(body: dict, key: str) -> str:
        value = " ".join(str(body.get(key) or "").split())
        if not value or len(value) > 80:
            raise HTTPException(400, f"{key} must be 1-80 characters")
        return value

    def person_id(s, pid: str, marked: bool = False) -> str:
        """A registry person by id (merged ids follow to the survivor) or by one of their meeting voice ids.
        marked: a record the owner marked as not a person counts too (to show it or to unmark it)."""
        if pid.startswith("p_"):
            got = s.record(pid) if marked else s.active(pid)
        else:
            got = s.by_voice(deps.bank.resolve_id(pid) if deps.bank else pid) if re.fullmatch(r"[\w-]{1,40}", pid) else None
        if not got:
            raise HTTPException(404, "unknown person")
        return got

    def live_voices(ids: list[str]) -> list[str]:
        """Registry voice ids -> current voice-bank ids (merged voices followed; vanished ones dropped)."""
        bank, out = deps.bank, []
        for v in ids:
            v = bank.resolve_id(v) if bank else v
            if (bank is None or v in bank.people) and v not in out:
                out.append(v)
        return out

    def jobs_of(voice_ids: list[str], index: dict) -> set[str]:
        return set().union(*(index.get(v, {}).get("jobs", set()) for v in voice_ids)) if voice_ids else set()

    def person_row(s, pid: str, index: dict) -> dict:
        row = s.summary(pid)
        row["voices"] = live_voices(row["voices"])
        row["recordings"] = len(jobs_of(row["voices"], index))
        return row

    @app.get("/v1/people", dependencies=[Depends(auth)])
    def people_search(q: str = "", limit: int = 30):
        limit = max(1, min(limit, 100))
        index = asking.voice_index(store)
        with registry() as s:
            found = s.search(q[:100])
            voices_of = s.voice_map()
            recs = {pid: len(jobs_of(live_voices(voices_of.get(pid, [])), index)) for pid in found}
            names = s.names(found)
            # people you have recordings with first (as the People tab always showed them), then best match
            order = sorted(found, key=lambda p: (recs[p] == 0, found[p], -recs[p], names.get(p, "").casefold()))
            return {"people": [person_row(s, pid, index) for pid in order[:limit]], "total": len(found)}

    @app.get("/v1/people/questions", dependencies=[Depends(auth)])
    def people_questions(n: int = 5):
        index = asking.voice_index(store)
        with registry() as s:
            groups, remaining = s.questions(max(0, min(n, 50)))
            return {"remaining": remaining, "groups": [
                {"members": [person_row(s, m, index) for m in g["members"]], "rule": g["rule"],
                 "score": g["score"], "why": g.get("why", "")} for g in groups]}

    @app.post("/v1/people/questions/answer", dependencies=[Depends(auth)])
    def people_answer(body: dict = Body(...)):
        members, verdict, picks = body.get("members"), body.get("verdict"), body.get("picks") or []
        if (not isinstance(members, list) or not 2 <= len(members) <= 12 or not all(isinstance(m, str) for m in members)
                or len(set(members)) != len(members)):
            raise HTTPException(400, "members must be 2-12 distinct person ids")
        if verdict not in VERDICTS:
            raise HTTPException(400, f"verdict must be one of {', '.join(VERDICTS)}")
        if (not isinstance(picks, list) or not all(isinstance(i, int) and 0 <= i < len(members) for i in picks)
                or len(set(picks)) != len(picks) or (verdict == "same" and len(picks) == 1)):
            raise HTTPException(400, "picks must be distinct member indexes (at least two for 'same')")
        with registry() as s:
            if not all(m.startswith("p_") and s.active(m) for m in members):
                raise HTTPException(404, "unknown person")
            result = s.M.answer_members(s.reg, members, verdict, picks or None, reason="Suslik meetings app")
            return {"person": result or None, "remaining": s.questions(0)[1]}

    @app.get("/v1/people/not-people", dependencies=[Depends(auth)])
    def people_not_people():
        with registry() as s:
            return {"records": s.not_people()}

    @app.get("/v1/people/{pid}", dependencies=[Depends(auth)])
    def person_detail(pid: str):
        index = asking.voice_index(store)
        with registry() as s:
            got = person_id(s, pid, marked=True)
            out = s.card(got)
        out["voices"] = [{"id": v, "label": (deps.bank.name(v) or deps.bank.anon_label(v)) if deps.bank else v,
                          "named": bool(deps.bank and (deps.bank.name(v) or deps.bank.is_owner(v))),
                          "owner": bool(deps.bank and deps.bank.is_owner(v)),
                          "meetings": len(index.get(v, {}).get("jobs", ()))} for v in live_voices(out["voices"])]
        metas = [m for j in jobs_of([v["id"] for v in out["voices"]], index) if (m := store.read(j))]
        metas.sort(key=recorded_epoch, reverse=True)
        out["recordings"] = [recording_row(m) for m in metas]
        emails = [i["value"] for i in out["identifiers"] if i["kind"] == "email"]
        events = []
        if deps.calendar is not None and emails and not out["owner"]:
            try:
                events = deps.calendar.events_with(emails, limit=30)
            except Exception:  # noqa: BLE001 - context is a bonus
                log.exception("calendar lookup for %s failed", got)
        recorded = {(m.get("calendar") or {}).get("id"): m["id"] for m in metas if (m.get("calendar") or {}).get("id")}
        for ev in events:
            ev["recording"] = recorded.get(ev.pop("id", None))
        out["events"] = events
        return out

    def changed(pid: str) -> dict:
        return person_detail(pid)

    @app.post("/v1/people/{pid}/rename", dependencies=[Depends(auth)])
    async def person_rename(pid: str, body: dict = Body(...)):
        name = text_field(body, "name")

        def work():
            with registry() as s:
                got = person_id(s, pid)
                s.reg.rename(got, name)
                voice_ids = live_voices(s.summary(got)["voices"])
            bank, relabelled = deps.bank, 0
            if bank is not None:  # their meeting voices take the new name too (meetings relabel)
                with speakers.VOICE_LOCK, deps.people.prefer(name, got):
                    for v in voice_ids:
                        v = bank.resolve_id(v)
                        if v in bank.people and not bank.is_owner(v) and bank.name(v) != name:
                            try:
                                relabelled += speakers.name_person(store, settings, bank, v, name, deps.write_pdf)["relabelled"]
                            except (KeyError, ValueError) as exc:
                                log.warning("could not rename voice %s: %s", v, exc)
            return {**changed(got), "relabelled": relabelled}
        return await run_in_threadpool(work)

    @app.post("/v1/people/{pid}/alias", dependencies=[Depends(auth)])
    def person_alias(pid: str, body: dict = Body(...)):
        text = text_field(body, "text")
        with registry() as s:
            got = person_id(s, pid)
            if body.get("remove"):
                s.reg.remove_alias(got, text)
            else:
                s.reg.add_alias(got, text, "user")
        return changed(got)

    @app.post("/v1/people/{pid}/same", dependencies=[Depends(auth)])
    def person_same(pid: str, body: dict = Body(...)):
        with registry() as s:
            got, other = person_id(s, pid), person_id(s, str(body.get("other", "")))
            result = s.reg.merge(other, got, reason="Suslik meetings app")  # the user's word beats an earlier "different"
        return changed(result)

    @app.post("/v1/people/{pid}/different", dependencies=[Depends(auth)])
    def person_different(pid: str, body: dict = Body(...)):
        with registry() as s:
            got, other = person_id(s, pid), person_id(s, str(body.get("other", "")))
            if got == other:
                raise HTTPException(400, "that is the same record")
            s.reg.mark_not_same(got, other)
        return changed(got)

    @app.post("/v1/people/{pid}/not-person", dependencies=[Depends(auth)])
    def person_not_person(pid: str, body: dict = Body(default={})):
        what = (body or {}).get("what") or "junk"
        if what not in NOT_PERSON_KINDS:
            raise HTTPException(400, f"what must be one of {', '.join(NOT_PERSON_KINDS)}")
        with registry() as s:
            got = person_id(s, pid, marked=True)
            if s.reg.card(got)["owner"]:
                raise HTTPException(400, "you are a person")
            s.reg.mark_not_person(got, what)
        return changed(got)

    @app.delete("/v1/people/{pid}/not-person", dependencies=[Depends(auth)])
    def person_is_person(pid: str):
        with registry() as s:
            got = person_id(s, pid, marked=True)
            s.reg.unmark_not_person(got)
        return changed(got)

    @app.post("/v1/people/{pid}/split", dependencies=[Depends(auth)])
    def person_split(pid: str, body: dict = Body(...)):
        kind, value = str(body.get("kind", "")), str(body.get("value", "")).strip()
        if kind not in KINDS or not value or (kind == "voice" and value == "owner"):
            raise HTTPException(400, "kind must be tg|email|phone|voice|wa|gcontact with a value")
        with registry() as s:
            got = person_id(s, pid)
            if s.reg.by_identifier(kind, value) != got:
                raise HTTPException(404, f"{kind} {value} is not this person's")
            name = None
            if kind == "voice" and deps.bank is not None:
                v = deps.bank.resolve_id(value)
                name = deps.bank.name(v) or (deps.bank.anon_label(v) if v in deps.bank.people else None)
            new = s.reg.split_identifier(kind, value, name)
        return {"person": new, "from": got}

    discussions = discuss.Discussions(settings.data_dir / "discussions", ttl_s=settings.discussion_ttl_days * 86400)
    bot_name = discuss.BotName(settings.telegram_bot_username, getattr(deps.telegram, "get_me", None))
    app.state.bot_name = bot_name

    @app.get("/v1/app-config", dependencies=[Depends(auth)])
    async def app_config():
        return {"telegram_bot": await run_in_threadpool(bot_name.get)}

    def discussion_row(job_id: str) -> dict:
        """One recording as the bot needs it to talk about it (the transcript stays behind /detail)."""
        meta = store.read(job_id) if re.fullmatch(r"[0-9A-Za-z-]{8,64}", job_id) else None
        d = store.dir(job_id)
        if not meta or meta.get("status") != "done" or not (d / "summary.json").exists():
            return {"id": job_id, "missing": True, "status": (meta or {}).get("status") or "unknown"}
        summary = json.loads((d / "summary.json").read_text())
        v = speakers.load_voices(d)
        present = {t.speaker for t in speakers.meeting_turns(d, v)}
        summary = attribution.relabel(summary, speakers.resolve(deps.bank, v, None, present)[0], present)
        row = public_job(meta)
        return {
            "id": job_id, "title": summary.get("title") or row.get("title"), "meeting_start": row["meeting_start"],
            "duration_s": row["duration_s"], "place": (row.get("place") or {}).get("label"), "event": row["event"],
            "participants": [p["label"] for p in participants(job_id)],
            "invited": [a.get("name") or a.get("email") for a in (meta.get("calendar") or {}).get("attendees") or []
                        if isinstance(a, dict)],
            **{k: summary.get(k) for k in ("description", "key_points", "decisions", "action_items", "language")},
            "transcript": f"/v1/recordings/{job_id}/detail",
        }

    @app.post("/v1/discussions", dependencies=[Depends(auth)])
    async def mint_discussion(body: dict = Body(...)):
        try:
            ids = discuss.normalize_ids(body.get("recording_ids"))
            rows = [discussion_row(j) for j in ids]
            if missing := [r["id"] for r in rows if r.get("missing")]:
                raise discuss.DiscussError(404, f"not processed yet: {', '.join(missing)}")
            rec = discussions.mint(ids)
        except discuss.DiscussError as e:
            raise HTTPException(e.status, e.detail)
        payload = discuss.handle_payload(rec["id"])
        bot = await run_in_threadpool(bot_name.get)
        out = {"id": rec["id"], "start_payload": payload, "expires_at": rec["expires_at"],
               "bot_url": discuss.bot_url(bot, payload) if bot else None,
               "recordings": [{"id": r["id"], "title": r["title"]} for r in rows]}
        if body.get("send") or body.get("dry_run"):
            text = discuss.fallback_message(rec["id"], rows)
            out["message"] = text
            if not body.get("dry_run"):
                if deps.telegram is None:
                    raise HTTPException(503, "Telegram is not configured")
                try:
                    await run_in_threadpool(deps.telegram.send_message, text)
                except Exception as exc:  # noqa: BLE001 - the app shows the reason and can retry
                    log.warning("discussion message not sent: %s", exc)
                    raise HTTPException(502, "Telegram did not take the message; try again")
                out["sent"] = True
        return out

    @app.post("/v1/discussions/open", dependencies=[Depends(auth)])
    async def open_discussion(body: dict = Body(...)):
        """The app's "Discuss in Telegram": open (or reuse) the topic first, then the app opens the bot chat."""
        try:
            if body.get("payload") is not None:  # an old app's /start, passed on by the bot
                kind, ref = discuss.parse_payload(str(body["payload"]))
                ids, hid = ([ref], None) if kind == "rec" else (discussions.get(ref)["recording_ids"], ref)
            else:
                ids, hid = discuss.normalize_ids(body.get("recording_ids")), None
            rows = [discussion_row(j) for j in ids]
            if hid is not None:
                rows = [r for r in rows if not r.get("missing")]
                if not rows:
                    raise discuss.DiscussError(404, "none of these recordings is available (deleted or still processing)")
            elif missing := [r["id"] for r in rows if r.get("missing")]:
                raise discuss.DiscussError(404, f"not processed yet: {', '.join(missing)}")
        except discuss.DiscussError as e:
            raise HTTPException(e.status, e.detail)
        ids = [r["id"] for r in rows]
        async with thread_lock:  # a double tap must not open two topics
            got = await create_thread(discuss.handle_payload(hid) if hid else "open", ids, hid,
                                      discuss.topic_name(rows), rows)
        bot = await run_in_threadpool(bot_name.get)
        return {**got, "bot": bot, "bot_url": discuss.chat_url(bot) if bot else None}

    @app.get("/v1/discussions/{payload}", dependencies=[Depends(auth)])
    def resolve_discussion(payload: str):
        try:
            kind, ref = discuss.parse_payload(payload)
            if kind == "rec":
                ids, extra = [ref], {}
            else:
                rec = discussions.get(ref)
                ids, extra = rec["recording_ids"], {"id": rec["id"], "expires_at": rec["expires_at"]}
        except discuss.DiscussError as e:
            raise HTTPException(e.status, e.detail)
        rows = [discussion_row(j) for j in ids]
        if kind == "rec" and rows[0].get("missing"):
            raise HTTPException(404, "unknown or unprocessed recording")
        return {"kind": kind, **extra, "recordings": [r for r in rows if not r.get("missing")],
                "missing": [r["id"] for r in rows if r.get("missing")]}

    threads = discuss.Threads(settings.data_dir / "discussion_threads")
    thread_lock = asyncio.Lock()

    @app.post("/v1/discussions/{payload}/thread", dependencies=[Depends(auth)])
    async def open_discussion_thread(payload: str, body: dict | None = Body(None)):
        body = body or {}
        try:
            kind, ref = discuss.parse_payload(payload)
            if kind == "rec":
                ids, hid = [ref], None
            else:
                ids, hid = discussions.get(ref)["recording_ids"], ref
            rows = [r for r in (discussion_row(j) for j in ids) if not r.get("missing")]
            if not rows:
                raise discuss.DiscussError(404, "none of these recordings is available (deleted or still processing)")
            ids = [r["id"] for r in rows]
            name = discuss.topic_name(rows)
            if body.get("thread_id") is not None:  # the /start came inside a topic: discuss it right there
                rec = threads.bind(body["thread_id"], ids, payload=payload, name=None, handle=hid)
                return {"thread_id": rec["thread_id"], "name": name, "created": False}
            if body.get("dry_run"):
                return {"dry_run": True, "name": name, "message": discuss.thread_message(hid or "(new)", rows)}
        except discuss.DiscussError as e:
            raise HTTPException(e.status, e.detail)
        async with thread_lock:  # a double tap must not open two topics
            return await create_thread(payload, ids, hid, name, rows)

    async def create_thread(payload: str, ids: list[str], hid: str | None, name: str, rows: list[dict]) -> dict:
        if (prev := threads.recent(ids)) is not None:
            return {"thread_id": prev["thread_id"], "name": prev["name"], "created": False, "reused": True}
        if deps.telegram is None or not hasattr(deps.telegram, "create_forum_topic"):
            raise HTTPException(503, "Telegram is not configured")
        minted = None if hid else discussions.mint(ids)["id"]
        hid = hid or minted
        text = discuss.thread_message(hid, rows)
        try:
            topic = await run_in_threadpool(deps.telegram.create_forum_topic, name)
            tid = int(topic["message_thread_id"])
        except Exception as exc:  # noqa: BLE001 - the bot falls back to discussing in place
            log.warning("discussion thread not created: %s", exc)
            discussions.drop(minted)
            raise HTTPException(502, f"Telegram did not open a thread: {exc}")
        try:
            sent = await run_in_threadpool(lambda: deps.telegram.send_message(text, thread_id=tid))
        except Exception as exc:  # noqa: BLE001
            log.warning("discussion thread message not sent: %s", exc)
            try:
                await run_in_threadpool(deps.telegram.delete_forum_topic, tid)
            except Exception:  # noqa: BLE001 - an empty topic is harmless; the owner can delete it
                pass
            discussions.drop(minted)
            raise HTTPException(502, f"Telegram did not take the message: {exc}")
        threads.bind(tid, ids, payload=payload, name=name, handle=hid)
        return {"thread_id": tid, "name": name, "created": True, "handle": hid,
                "message_id": (sent or {}).get("message_id")}

    @app.get("/v1/discussions/threads/{thread_id}", dependencies=[Depends(auth)])
    def resolve_discussion_thread(thread_id: str):
        try:
            rec = threads.get(thread_id)
        except discuss.DiscussError as e:
            raise HTTPException(e.status, e.detail)
        rows = [discussion_row(j) for j in rec["recording_ids"]]
        return {"kind": "thread", "thread_id": rec["thread_id"], "name": rec.get("name"),
                "id": rec.get("handle"), "recordings": [r for r in rows if not r.get("missing")],
                "missing": [r["id"] for r in rows if r.get("missing")]}

    @app.get("/app/version.json", dependencies=[Depends(auth)])
    def app_version():
        p = settings.app_dir / "version.json"
        if not p.exists():
            raise HTTPException(404, "no build published yet")
        return FileResponse(p, media_type="application/json")

    @app.get("/app/latest.apk", dependencies=[Depends(auth)])
    def app_apk():
        # Compatibility: the Android uploader's builds are published into data/app under the file name of old.
        p = settings.app_dir / "meeting-sync.apk"
        if not p.exists():
            raise HTTPException(404, "no build published yet")
        return FileResponse(p, media_type="application/vnd.android.package-archive", filename="suslik-meetings.apk")

    return app


def build() -> FastAPI:  # uvicorn --factory entry point
    configure_logging()
    return create_app()


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every request URL at INFO, and Telegram Bot API URLs contain the bot token.
    # WeasyPrint/fontTools log every layout step.
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "weasyprint", "fontTools"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
