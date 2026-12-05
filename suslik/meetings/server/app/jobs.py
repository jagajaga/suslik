# SPDX-License-Identifier: AGPL-3.0-only
"""Disk-backed job store: one directory per uploaded recording.

data/jobs/<id>/meta.json      job state (atomic writes)
data/jobs/<id>/audio<ext>     the upload (deleted once it is in the vault)
data/jobs/<id>/*.json         per-stage checkpoints written by the pipeline
data/index/<sha256>           -> job id, for de-duplication
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ACTIVE = ("queued", "processing", "retry")
BACKOFF_S = [60, 300, 900, 3600, 3 * 3600, 6 * 3600]


def _epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def start_with_offset(meta: dict) -> str | None:
    """meeting_start as the owner lived it plus its UTC offset ("2026-11-24T12:05:00-08:00"): one instant everywhere.

    The stored meeting_start is a wall-clock time in the meeting's zone; read bare, an app takes it for its own zone
    and a meeting dated in New York shows three hours late on a phone in California (in the future: "now", on top).
    The wall-clock part is kept (to the second), so readers that slice the date/time see what they did before."""
    start = meta.get("meeting_start")
    if not start:
        return None
    try:
        local = datetime.fromisoformat(start)
        utc = datetime.fromisoformat(str(meta.get("meeting_utc") or "").replace("Z", "+00:00"))
    except ValueError:
        return start
    if local.tzinfo is not None or utc.tzinfo is None:
        return start
    minutes = round((local - utc.astimezone(timezone.utc).replace(tzinfo=None)).total_seconds() / 60)
    if abs(minutes) > 14 * 60:
        return start
    sign = "-" if minutes < 0 else "+"
    return f"{local.replace(microsecond=0).isoformat()}{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def recorded_epoch(meta: dict) -> float:
    """When the recording itself was made, not when it reached the server.

    meeting_utc is set once the pipeline has dated the audio; until then the
    phone's recorded_at (an offset-aware timestamp) stands in, and only a
    recording with neither falls back to its upload time.
    """
    for key in ("meeting_utc", "recorded_at"):
        if (t := _epoch(meta.get(key))) is not None:
            return t
    return float(meta.get("received_at", 0))


class JobStore:
    def __init__(self, data_dir: Path):
        self.jobs = data_dir / "jobs"
        self.index = data_dir / "index"
        self.jobs.mkdir(parents=True, exist_ok=True)
        self.index.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.wake = threading.Event()

    def dir(self, job_id: str) -> Path:
        return self.jobs / job_id

    def read(self, job_id: str) -> dict | None:
        p = self.dir(job_id) / "meta.json"
        if not p.exists():
            return None
        return json.loads(p.read_text())

    def write(self, meta: dict) -> None:
        p = self.dir(meta["id"]) / "meta.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
        os.replace(tmp, p)

    def update(self, job_id: str, **fields) -> dict:
        with self.lock:
            meta = self.read(job_id) or {"id": job_id}
            meta.update(fields)
            self.write(meta)
            return meta

    def by_sha(self, sha256: str) -> str | None:
        p = self.index / sha256
        return p.read_text().strip() if p.exists() else None

    def create(self, *, sha256: str, staged_audio: Path, filename: str, size: int,
               recorded_at: str | None, extra: dict | None = None) -> tuple[dict, bool]:
        """Register an upload. Returns (meta, created); created=False for a duplicate.
        `extra` adds fields to a new job's meta (e.g. source/fireflies for imported meetings)."""
        source = (extra or {}).get("source_sha256")  # a shrunk upload: the original's checksum finds it too
        with self.lock:
            existing = self.by_sha(sha256) or (self.by_sha(source) if source else None)
            if existing and self.read(existing):
                staged_audio.unlink(missing_ok=True)
                return self.read(existing), False
            job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
            d = self.dir(job_id)
            d.mkdir(parents=True)
            ext = Path(filename).suffix.lower() or ".m4a"
            os.replace(staged_audio, d / f"audio{ext}")
            meta = {
                "id": job_id, "sha256": sha256, "filename": filename, "size": size,
                "recorded_at": recorded_at, "audio_ext": ext, "received_at": time.time(),
                "status": "queued", "attempts": 0, "next_attempt_at": 0, "error": None,
                **(extra or {}),
            }
            self.write(meta)
            (self.index / sha256).write_text(job_id)
            if source and not (self.index / source).exists():
                (self.index / source).write_text(job_id)
        self.wake.set()
        return meta, True

    def recover(self) -> None:
        """After a restart, anything caught mid-processing goes back in the queue."""
        for d in self.jobs.iterdir():
            meta = self.read(d.name) if d.is_dir() else None
            if meta and meta.get("status") == "processing":
                self.update(d.name, status="queued")

    def next_due(self, now: float | None = None) -> dict | None:
        now = now or time.time()
        due = []
        for d in self.jobs.iterdir():
            meta = self.read(d.name) if d.is_dir() else None
            if meta and meta.get("status") in ("queued", "retry") and meta.get("next_attempt_at", 0) <= now:
                due.append(meta)
        return min(due, key=lambda m: m["received_at"]) if due else None

    def recent(self, limit: int) -> list[dict]:
        metas = [m for d in self.jobs.iterdir() if d.is_dir() and (m := self.read(d.name))]
        return sorted(metas, key=recorded_epoch, reverse=True)[:limit]

    def fail(self, job_id: str, error: str, max_attempts: int, reason: str | None = None) -> dict:
        """`error` the raw error (the log's), `reason` why in plain words (the apps')."""
        meta = self.read(job_id) or {}
        attempts = int(meta.get("attempts", 0)) + 1
        if attempts >= max_attempts:
            return self.update(job_id, status="failed", attempts=attempts, error=error, reason=reason)
        delay = BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)]
        return self.update(job_id, status="retry", attempts=attempts, error=error, reason=reason,
                           next_attempt_at=time.time() + delay)


# Why a recording failed (or waits to be tried again), in plain words the apps show as they are. The pipeline says it
# when it catches the failure, from what it caught (pipeline.plain_reason), and the job keeps it as `reason`; `error`
# stays the raw error, for the server's log and the owner's Telegram notice. A job that failed before the pipeline
# kept a reason says the stage it stopped at (its `stage`, as the pipeline names them).
STAGE_REASONS = {
    "transcribing": "It stopped while turning the audio into text.",
    "recognising voices": "It stopped while working out who spoke.",
    "summarizing": "It stopped while writing the summary.",
    "writing": "It stopped while saving the meeting notes.",
    "sending": "It stopped while sending the meeting notes.",
}
UNEXPECTED = "It stopped with an error that Suslik did not expect."


def failure_reason(meta: dict) -> str | None:
    """Why this recording failed, or waits to be tried again, in plain words; None for any other status."""
    if meta.get("status") not in ("failed", "retry"):
        return None
    said = meta.get("reason")
    if isinstance(said, str) and said.strip():
        return said
    return STAGE_REASONS.get(str(meta.get("stage") or ""), UNEXPECTED)
