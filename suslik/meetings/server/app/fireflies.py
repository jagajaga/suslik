# SPDX-License-Identifier: AGPL-3.0-only
"""Fireflies.ai importer: meetings the Fireflies bot recorded go through the same pipeline as phone uploads.

Every FIREFLIES_POLL_S the poller lists Fireflies transcripts (GraphQL API, newest first, 50 per page) and
imports the audio of each new, finished meeting as an ordinary job (source "fireflies"): transcription,
voices, calendar/place, summary, vault note, Telegram.

State lives in data/fireflies.json:
  since      where the import window starts when FIREFLIES_SINCE is unset: the moment the importer first ran,
             so by default only meetings after that are imported. FIREFLIES_SINCE (ISO date or datetime, UTC
             unless it has an offset) overrides it. The server reads it only when it starts; restarting to backfill isn't
             a safe step.
  imported   Fireflies id -> job id. An imported id is never imported again, whatever the window.
  skipped    Fireflies id -> {reason, ...}: too short, or a phone recording already covers the meeting.
  settled    {since, before}: everything older than `before` (for that window) is imported or skipped, so
             later polls list only newer meetings.

A meeting is skipped when it is shorter than FIREFLIES_MIN_MINUTES, or when an existing recording (phone or
another Fireflies import) overlaps it by at least half of the shorter of the two. A Live session (the Mac app,
words only) never makes it skip: the import becomes the meeting and the Live notes are merged into it
(merge.py). Meetings skipped for a Live session before that rule are imported again by the next poll. It waits (and is looked at
again next poll) while it has no audio yet, until FIREFLIES_GRACE_MIN after it ended (the phone copy of an
in-person meeting usually arrives by then and wins), while a phone upload near that time has no time at all
(no recorded_at, no date in its name or file), and while a phone upload that overlaps it is not transcribed yet.

A phone upload not transcribed yet still has a time: its recorded_at (or the date in its name or file) and the
length of its audio file give its span, so only an overlapping one holds a meeting back, not every meeting
within a day of it. When transcription is out of credits, an overlapping phone upload does not hold the meeting
back at all: the meeting is imported (it may be the only copy that gets processed soon). A phone recording that
arrives or is transcribed after its meeting was imported from Fireflies is processed as usual: both are kept,
nothing the owner recorded is dropped.

At most FIREFLIES_MAX_PER_POLL meetings are imported per poll, so a backfill trickles into the
transcription quota. The API key and the (presigned, secret) audio URLs are never logged.

CLI (inside the container):  python -m app.fireflies status
                             python -m app.fireflies import <fireflies id> [--force]
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import meetingdate
from .config import Settings
from .jobs import ACTIVE, JobStore, _epoch
from .merge import OVERLAP, is_live, job_span, overlap

log = logging.getLogger("suslik.meetings.fireflies")

API_URL = "https://api.fireflies.ai/graphql"
PAGE = 50                     # the API's maximum per transcripts query
SETTLE_MARGIN_S = 2 * 86400   # meetings this recent are listed again (Fireflies may publish them late)
NEAR_S = 86400                # an undated phone upload this close to a meeting may be that meeting
MAX_FAILURES = 5              # downloads that keep failing are given up (recorded as skipped)
MAX_BYTES = 4 * 1024**3
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".flac", ".webm", ".mp4"}
CONTENT_EXT = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
               "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg", "audio/webm": ".webm"}
FIELDS = "id title date duration organizer_email participants speakers { name } audio_url"
# pipeline.OUT_OF_CREDITS, the reason a job waiting for transcription credits carries (not imported from there:
# the pipeline pulls in the speech models; tests/test_fireflies.py holds the two equal)
OUT_OF_CREDITS = "The transcription service has run out of credits. The recording is kept and tried again every hour."


def probe_audio(audio: Path) -> tuple[float | None, str | None]:
    """(duration in seconds, the recorder's creation_time tag) of an audio file, by ffprobe; None where unknown."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags=creation_time",
                              "-of", "json", str(audio)], capture_output=True, text=True, timeout=60, check=True).stdout
        fmt = json.loads(out).get("format") or {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None
    try:
        duration = float(fmt.get("duration"))
    except (TypeError, ValueError):
        duration = None
    return (duration if duration and duration > 0 else None), (fmt.get("tags") or {}).get("creation_time")


class FirefliesError(RuntimeError):
    """An API or download failure. Messages never contain the key or an audio URL."""


class RateLimited(FirefliesError):
    def __init__(self, retry_after: float):
        super().__init__(f"Fireflies API rate limit (retry after {retry_after:.0f} s)")
        self.retry_after = retry_after


class Client:
    def __init__(self, api_key: str, url: str = API_URL, http: httpx.Client | None = None):
        self.api_key, self.url = api_key, url
        # httpx logs every request URL at INFO, and audio URLs are presigned (secret): never let it.
        for name in ("httpx", "httpcore"):
            if logging.getLogger(name).getEffectiveLevel() < logging.WARNING:
                logging.getLogger(name).setLevel(logging.WARNING)
        self.http = http or httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0), follow_redirects=True)

    def _query(self, query: str, variables: dict) -> dict:
        try:
            r = self.http.post(self.url, json={"query": query, "variables": variables},
                               headers={"Authorization": f"Bearer {self.api_key}"})
        except httpx.HTTPError as exc:
            raise FirefliesError(f"Fireflies API unreachable ({type(exc).__name__})") from None
        if r.status_code == 429:
            try:
                retry = float(r.headers.get("retry-after") or 60)
            except ValueError:
                retry = 60.0
            raise RateLimited(retry)
        try:
            body = r.json()
        except ValueError:
            body = {}
        errors = body.get("errors") or []
        if any((e.get("extensions") or {}).get("code") == "too_many_requests" for e in errors):
            raise RateLimited(60.0)
        if r.status_code >= 400 or errors:
            msg = "; ".join(str(e.get("message", ""))[:200] for e in errors)
            raise FirefliesError(f"Fireflies API HTTP {r.status_code}" + (f": {msg}" if msg else ""))
        return body.get("data") or {}

    def transcripts(self, from_date: datetime | None, skip: int = 0, limit: int = PAGE) -> list[dict]:
        q = ("query Transcripts($fromDate: DateTime, $limit: Int, $skip: Int) {"
             f" transcripts(fromDate: $fromDate, limit: $limit, skip: $skip) {{ {FIELDS} }} }}")
        variables = {"limit": limit, "skip": skip}
        if from_date is not None:
            variables["fromDate"] = from_date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return self._query(q, variables).get("transcripts") or []

    def transcript(self, transcript_id: str) -> dict | None:
        q = f"query Transcript($id: String!) {{ transcript(id: $id) {{ {FIELDS} }} }}"
        return self._query(q, {"id": transcript_id}).get("transcript")

    def download(self, url: str, dest: Path) -> tuple[str, int, str]:
        """Stream the audio to dest. Returns (sha256, size, content type)."""
        digest, size = hashlib.sha256(), 0
        try:
            with self.http.stream("GET", url) as r:
                if r.status_code >= 400:
                    raise FirefliesError(f"audio download failed: HTTP {r.status_code}")
                ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                with dest.open("wb") as fh:
                    for chunk in r.iter_bytes(1 << 20):
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise FirefliesError("audio download failed: file too large")
                        digest.update(chunk)
                        fh.write(chunk)
        except httpx.HTTPError as exc:
            dest.unlink(missing_ok=True)
            raise FirefliesError(f"audio download failed ({type(exc).__name__})") from None
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return digest.hexdigest(), size, ctype


def parse_since(value: str) -> datetime:
    """FIREFLIES_SINCE: "2026-01-01" or "2026-01-01T09:00[+02:00]" (UTC unless an offset is given)."""
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise RuntimeError(f"FIREFLIES_SINCE must be an ISO date or datetime (got {value!r})") from None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def slug(title: str) -> str:
    text = unicodedata.normalize("NFKC", title or "").lower()
    text = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE).strip("-_")
    return text[:60].strip("-_") or "meeting"


def audio_ext(url: str, content_type: str = "") -> str:
    ext = Path(urlparse(url).path).suffix.lower()
    if ext in AUDIO_EXT:
        return ext
    return CONTENT_EXT.get(content_type, ".mp3")


def meeting_start(t: dict) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(t["date"]) / 1000, tz=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None


class Importer:
    def __init__(self, store: JobStore, settings: Settings, client: Client, now=time.time, probe=probe_audio):
        self.store, self.settings, self.client, self.now, self.probe = store, settings, client, now, probe
        self._probed: dict[tuple[str, int], tuple[float | None, str | None]] = {}
        self.path = settings.data_dir / "fireflies.json"
        self.staging = settings.data_dir / "fireflies-incoming"

    # ---- state ------------------------------------------------------------------------------------
    @contextlib.contextmanager
    def locked(self):
        """One importer at a time (the server's poller and the CLI share the state file)."""
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        with open(self.settings.data_dir / "fireflies.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def load(self) -> dict:
        state = json.loads(self.path.read_text()) if self.path.exists() else {}
        for key in ("imported", "skipped", "failures"):
            state.setdefault(key, {})
        return state

    def save(self, state: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)

    def since(self, state: dict) -> datetime:
        if self.settings.fireflies_since:
            return parse_since(self.settings.fireflies_since)
        if not state.get("since"):
            state["since"] = datetime.fromtimestamp(self.now(), tz=timezone.utc).isoformat()
            log.info("fireflies: first run, importing meetings from now on (set FIREFLIES_SINCE to backfill)")
        return datetime.fromisoformat(state["since"])

    # ---- deciding ---------------------------------------------------------------------------------
    def pending_span(self, meta: dict) -> tuple[float, float] | None:
        """The span of a phone upload not transcribed yet, from its audio file's length and its time (recorded_at
        is when the recording ended; the date in its name or its file's creation tag win, as the pipeline dates
        it). None when it has no audio file or no time of its own."""
        ext = meta.get("audio_ext")
        audio = self.store.dir(meta["id"]) / f"audio{ext}" if ext else None
        if audio is None or not audio.is_file():
            return None
        key = (meta["id"], audio.stat().st_size)
        if key not in self._probed:
            self._probed[key] = self.probe(audio)
        duration, created = self._probed[key]
        if not duration:
            return None
        when = meetingdate.resolve(meta.get("filename") or "", meta.get("recorded_at"), self.settings.meeting_tz,
                                   embedded_end=meetingdate.parse_embedded(meta.get("embedded_end") or created),
                                   duration_s=duration, starts=bool(meta.get("channels")))
        if when.utc is None or when.source == "received":
            return None
        start = when.utc.timestamp()
        return start, start + duration

    def spans(self) -> tuple[list[tuple[tuple[float, float], str]], list[float], list[tuple[tuple[float, float], str, bool]]]:
        """Known recordings' time ranges; rough times of phone uploads with no time of their own; and the spans of
        phone uploads not transcribed yet, each with whether it waits for transcription credits."""
        spans, undated, pending = [], [], []
        for d in self.store.jobs.iterdir():
            meta = self.store.read(d.name) if d.is_dir() else None
            if not meta:
                continue
            span = job_span(meta)
            if span is not None and not is_live(meta):
                spans.append((span, meta["id"]))
            elif meta.get("status") in ACTIVE and not meta.get("fireflies") and not is_live(meta):
                if (span := self.pending_span(meta)) is not None:
                    pending.append((span, meta["id"], meta.get("reason") == OUT_OF_CREDITS))
                else:
                    undated.append(_epoch(meta.get("recorded_at")) or float(meta.get("received_at") or 0))
        return spans, undated, pending

    def verdict(self, t: dict, spans, undated, pending=(), *, grace: bool = True) -> tuple[str, dict]:
        """("import" | "wait" | "skip", details) for one Fireflies meeting."""
        start = meeting_start(t)
        minutes = float(t.get("duration") or 0)
        if start is None or minutes <= 0 or not t.get("audio_url"):
            return "wait", {"reason": "not ready"}
        if minutes < self.settings.fireflies_min_minutes:
            return "skip", {"reason": "short", "minutes": minutes}
        s = start.timestamp()
        e = s + minutes * 60
        if grace and self.now() < e + self.settings.fireflies_grace_min * 60:
            return "wait", {"reason": "just ended"}
        for span, job_id in spans:
            if overlap((s, e), span) >= OVERLAP:
                return "skip", {"reason": "overlap", "job": job_id}
        for span, job_id, no_credits in pending:
            # out of credits: the phone copy may wait for days; import this one (both are kept, see above)
            if not no_credits and overlap((s, e), span) >= OVERLAP:
                return "wait", {"reason": "phone upload not transcribed yet", "job": job_id}
        if any(s - NEAR_S <= u <= e + NEAR_S for u in undated):
            return "wait", {"reason": "phone upload not dated yet"}
        return "import", {}

    # ---- importing --------------------------------------------------------------------------------
    def create_job(self, t: dict) -> tuple[dict, bool]:
        start = meeting_start(t)
        self.staging.mkdir(parents=True, exist_ok=True)
        staged = self.staging / f"{uuid.uuid4().hex}.part"
        sha, size, ctype = self.client.download(t["audio_url"], staged)
        if size < 1024:
            staged.unlink(missing_ok=True)
            raise FirefliesError(f"audio of {t['id']} is empty ({size} bytes)")
        title = (t.get("title") or "").strip()
        extra = {"source": "fireflies", "fireflies": {
            "id": t["id"], "title": title, "organizer_email": t.get("organizer_email"),
            "participants": list(t.get("participants") or []),
            "speakers": [s["name"] for s in t.get("speakers") or [] if s and s.get("name")],
            "start": start.isoformat(), "duration_s": float(t.get("duration") or 0) * 60}}
        return self.store.create(sha256=sha, staged_audio=staged, size=size,
                                 filename=f"fireflies-{slug(title)}{audio_ext(t['audio_url'], ctype)}",
                                 recorded_at=start.isoformat(), extra=extra)

    def _import(self, state: dict, t: dict) -> str:
        meta, created = self.create_job(t)
        state["imported"][t["id"]] = meta["id"]
        state["failures"].pop(t["id"], None)
        self.save(state)
        log.info("fireflies: %s %s «%s» (%.0f min) -> job %s", "imported" if created else "already had",
                 t["id"], t.get("title"), float(t.get("duration") or 0), meta["id"])
        return meta["id"]

    def poll(self) -> dict:
        """One pass over new Fireflies meetings. Returns counts and the job ids created."""
        with self.locked():
            return self._poll()

    def heal(self, state: dict) -> list[str]:
        """Meetings once skipped because a Live session covered them: forget the skip so they are imported
        (and merged with the Live notes). The settled window is reset so they are listed again."""
        healed = []
        for fid, info in list(state["skipped"].items()):
            job = self.store.read(info.get("job") or "") if info.get("reason") == "overlap" else None
            if job and is_live(job):
                del state["skipped"][fid]
                healed.append(fid)
                log.info("fireflies: %s was skipped for Live session %s; importing it to merge the two", fid,
                         job["id"])
        if healed:
            state.pop("settled", None)
        return healed

    def _poll(self) -> dict:
        state = self.load()
        since = self.since(state)
        self.heal(state)
        settled = state.get("settled") or {}
        start_from = since
        if settled.get("since") == since.isoformat() and settled.get("before"):
            start_from = max(since, datetime.fromisoformat(settled["before"]))
        spans, undated, pending = self.spans()
        budget = self.settings.fireflies_max_per_poll
        out = {"imported": [], "skipped": 0, "waiting": 0, "failed": 0}
        oldest_open: float | None = None
        complete, skip = True, 0
        while True:
            page = self.client.transcripts(start_from, skip=skip)
            for t in page:
                fid = t.get("id")
                if not fid or fid in state["imported"] or fid in state["skipped"]:
                    continue
                start = meeting_start(t)
                if start is not None and start < since:
                    continue
                verdict, info = self.verdict(t, spans, undated, pending)
                if verdict == "skip":
                    state["skipped"][fid] = {**info, "title": t.get("title"), "at": self.now()}
                    out["skipped"] += 1
                    log.info("fireflies: skipped %s «%s»: %s", fid, t.get("title"), info)
                    continue
                if verdict == "import" and budget <= 0:
                    complete = False
                if verdict == "import" and budget > 0:
                    try:
                        job_id = self._import(state, t)
                    except RateLimited:
                        raise
                    except Exception as exc:  # noqa: BLE001 - one meeting must not stop the rest
                        n = state["failures"].get(fid, 0) + 1
                        state["failures"][fid] = n
                        log.warning("fireflies: import of %s failed (%d/%d): %s", fid, n, MAX_FAILURES,
                                    str(exc)[:200])
                        out["failed"] += 1
                        if n >= MAX_FAILURES:
                            state["skipped"][fid] = {"reason": "download failed", "title": t.get("title"),
                                                     "at": self.now()}
                            continue
                    else:
                        budget -= 1
                        out["imported"].append(job_id)
                        span = job_span(self.store.read(job_id) or {})
                        if span:
                            spans.append((span, job_id))
                        continue
                out["waiting"] += verdict != "skip"
                if start is not None:
                    oldest_open = min(oldest_open or start.timestamp(), start.timestamp())
            if len(page) < PAGE or not complete:
                break
            skip += PAGE
        if complete:
            before = self.now() - SETTLE_MARGIN_S
            if oldest_open is not None:
                before = min(before, oldest_open - 1)
            before = max(since.timestamp(), before)
            state["settled"] = {"since": since.isoformat(),
                                "before": datetime.fromtimestamp(before, tz=timezone.utc).isoformat()}
        state["last_poll"] = self.now()
        self.save(state)
        if out["imported"] or out["skipped"] or out["failed"]:
            log.info("fireflies poll: %d imported, %d skipped, %d waiting, %d failed", len(out["imported"]),
                     out["skipped"], out["waiting"], out["failed"])
        if out["imported"]:
            self.store.wake.set()
        return out

    def import_one(self, fid: str, *, force: bool = False) -> dict:
        """Import one meeting by id now (CLI). Ignores the window and the grace period; `force` also
        ignores the length and overlap checks."""
        with self.locked():
            state = self.load()
            if fid in state["imported"] and (meta := self.store.read(state["imported"][fid])):
                return {"job": meta["id"], "created": False}
            self.heal(state)
            t = self.client.transcript(fid)
            if not t:
                raise FirefliesError(f"no Fireflies transcript {fid}")
            if not force:
                spans, undated, pending = self.spans()
                verdict, info = self.verdict(t, spans, undated, pending, grace=False)
                if verdict != "import":
                    return {"job": None, "verdict": verdict, **info}
            elif not t.get("audio_url"):
                return {"job": None, "verdict": "wait", "reason": "not ready"}
            state["skipped"].pop(fid, None)
            job_id = self._import(state, t)
            return {"job": job_id, "created": True}


def poller(store: JobStore, settings: Settings, stop: threading.Event, client: Client | None = None) -> None:
    """Server thread: poll every FIREFLIES_POLL_S until stopped."""
    importer = Importer(store, settings, client or Client(settings.fireflies_api_key, settings.fireflies_api_url))
    log.info("fireflies: importer on, polling every %.0f s", settings.fireflies_poll_s)
    while not stop.is_set():
        wait = settings.fireflies_poll_s
        try:
            importer.poll()
        except RateLimited as exc:
            wait = max(wait, exc.retry_after)
            log.warning("fireflies: %s", exc)
        except Exception as exc:  # noqa: BLE001 - try again next time
            log.warning("fireflies poll failed: %s: %s", type(exc).__name__, str(exc)[:200])
        stop.wait(wait)


def main(argv: list[str]) -> int:
    from .config import load_settings
    from .main import configure_logging

    configure_logging()
    usage = "usage: python -m app.fireflies status | import <fireflies id> [--force]"
    if not argv or argv[0] not in ("status", "import") or (argv[0] == "import" and len(argv) < 2):
        print(usage, file=sys.stderr)
        return 2
    settings = load_settings()
    if not settings.fireflies_api_key:
        print("FIREFLIES_API_KEY is not set", file=sys.stderr)
        return 1
    importer = Importer(JobStore(settings.data_dir), settings,
                        Client(settings.fireflies_api_key, settings.fireflies_api_url))
    if argv[0] == "status":
        state = importer.load()
        print(json.dumps({"since": settings.fireflies_since or state.get("since"),
                          "imported": len(state["imported"]), "skipped": len(state["skipped"]),
                          "failures": state["failures"], "settled": state.get("settled"),
                          "last_poll": state.get("last_poll")}, indent=1))
        return 0
    print(json.dumps(importer.import_one(argv[1], force="--force" in argv[2:]), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
