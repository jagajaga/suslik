# SPDX-License-Identifier: AGPL-3.0-only
"""Resumable uploads: the tus 1.0.0 core protocol with the creation, expiration and termination extensions.

A recording uploads in chunks; the app asks where to continue (HEAD -> Upload-Offset) after any failure
instead of starting again from byte 0. A PATCH body is written to disk as it streams in (fsynced every
SYNC_BYTES / SYNC_S, and when the request ends or is cut off), so a connection that drops in the middle of a
chunk still moves the offset forward by every byte that arrived: on a link that never stays up long enough
for a whole chunk, the upload still advances.

The upload's id is the file's SHA-256 (required in Upload-Metadata), which makes everything idempotent:
creating an upload for a file the server already has answers "complete" at once, a second attempt for
a file that is half there continues the same partial, and two concurrent attempts append under one
lock, each only at the offset the partial really has (the loser gets 409 and asks again).

data/incoming/<sha>.bin    the bytes received so far, each written at its own position
data/incoming/<sha>.json   Upload-Length, filename, recorded_at, title, channels, created/updated times, and `offset`: how
                           many bytes of the .bin are fsynced. Only those count; a tail past it (written
                           before a crash, never synced) is cut off when the next PATCH starts. Partials
                           from before this field existed count the whole .bin.

One PATCH writes at a time (a Writer, under the upload's lock). A new PATCH for the same upload first
syncs what the running one received, then takes over only if its Upload-Offset is exactly that offset
(otherwise 409, as tus requires); the older request is stopped at its next piece. That is what a phone on a
dying link needs: its old connection may hang half-open on the server for minutes while it already sends
again on a new one.
Partials untouched for EXPIRE_S are deleted; all partials together may reserve at most `cap` bytes.
When the last byte arrives the whole file's SHA-256 is checked before the job is created; a mismatch
discards the partial (460) and the client starts over.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from email.utils import formatdate
from pathlib import Path

log = logging.getLogger("suslik.meetings.uploads")

TUS_VERSION = "1.0.0"
EXTENSIONS = "creation,expiration,termination"
EXPIRE_S = 48 * 3600
MAX_CHUNK = 64 * 1024 * 1024   # one PATCH body (streamed to disk, not held); the app sends 32 KB - 32 MB
MIN_SIZE = 1024
SYNC_BYTES = 128 * 1024        # fsync (and count) received bytes at least this often...
SYNC_S = 2.0                   # ...or this many seconds after the last sync, whichever comes first
META_KEYS = ("length", "filename", "recorded_at", "created", "updated", "offset", "source_sha256",
             "title", "channels")


class Conflict(Exception):
    """PATCH at an offset the partial does not have (a stale or concurrent attempt)."""

    def __init__(self, offset: int):
        super().__init__(f"upload is at offset {offset}")
        self.offset = offset


class Superseded(Conflict):
    """A newer PATCH took this upload over while this one was still streaming."""


class Gone(Exception):
    """No such partial (never created, expired, or deleted)."""


class Mismatch(Exception):
    """All bytes arrived but their SHA-256 is not the one announced."""


class TooBig(Exception):
    pass


class Full(Exception):
    """Accepting this upload would exceed the space reserved for partial uploads."""


def parse_metadata(header: str | None) -> dict[str, str]:
    """Upload-Metadata: comma-separated `key base64(value)` pairs (a key may have no value)."""
    import base64
    import binascii

    out: dict[str, str] = {}
    for part in (header or "").split(","):
        bits = part.strip().split(" ")
        if not bits[0]:
            continue
        if len(bits) > 2:
            raise ValueError(f"bad Upload-Metadata pair: {part.strip()[:40]}")
        try:
            out[bits[0]] = base64.b64decode(bits[1], validate=True).decode() if len(bits) == 2 else ""
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ValueError(f"bad base64 in Upload-Metadata for {bits[0]}") from exc
    return out


def http_date(t: float) -> str:
    return formatdate(t, usegmt=True)


class Resumable:
    def __init__(self, incoming: Path, *, cap: int, expire_s: float = EXPIRE_S, max_size: int = 4 * 1024**3):
        self.dir = incoming
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cap, self.expire_s, self.max_size = cap, expire_s, max_size
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()  # one server process: per-upload thread locks are enough
        self._writers: dict[str, Writer] = {}  # the PATCH currently streaming into each upload

    def lock(self, sha: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(sha, threading.RLock())

    def _bin(self, sha: str) -> Path:
        return self.dir / f"{sha}.bin"

    def _meta(self, sha: str) -> Path:
        return self.dir / f"{sha}.json"

    def _write_meta(self, sha: str, meta: dict, *, durable: bool = False) -> None:
        tmp = self.dir / f"{sha}.json.tmp"
        with tmp.open("w") as fh:
            fh.write(json.dumps({k: meta[k] for k in META_KEYS if k in meta}))
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, self._meta(sha))

    def _read(self, sha: str) -> dict | None:
        try:
            meta = json.loads(self._meta(sha).read_text())
        except (FileNotFoundError, ValueError):
            return None
        b = self._bin(sha)
        size = b.stat().st_size if b.exists() else 0
        meta["offset"] = min(int(meta.get("offset", size)), size)
        meta["expires"] = float(meta["updated"]) + self.expire_s
        return meta

    def info(self, sha: str) -> dict | None:
        """{length, offset, filename, recorded_at, created, updated, expires} of a partial, or None. `offset`
        counts the bytes on disk, including those a still-running PATCH has received so far (synced first)."""
        with self.lock(sha):
            if (w := self._writers.get(sha)) is not None:
                w.sync()
            return self._read(sha)

    def _detach(self, sha: str) -> None:
        """Stop the running PATCH of this upload (if any), keeping what it wrote."""
        if (w := self._writers.pop(sha, None)) is not None:
            w.sync()
            w.fh.close()

    def _drop(self, sha: str) -> None:
        if (w := self._writers.pop(sha, None)) is not None:
            w.fh.close()
        self._bin(sha).unlink(missing_ok=True)
        self._meta(sha).unlink(missing_ok=True)

    def reserved(self, *, besides: str | None = None) -> int:
        total = 0
        for p in self.dir.glob("*.json"):
            if p.stem != besides and (m := self._read(p.stem)):  # no locks: create() holds one already
                total += int(m["length"])
        return total

    def cleanup(self, now: float | None = None) -> list[str]:
        """Delete partials (and the old endpoint's .part files) nobody touched for expire_s."""
        now = now or time.time()
        gone = []
        for p in list(self.dir.glob("*.json")):
            sha = p.stem
            with self.lock(sha):
                m = self.info(sha)
                if m is not None and m["expires"] <= now:
                    self._drop(sha)
                    gone.append(sha)
        for p in list(self.dir.glob("*.bin")):  # bytes whose metadata was lost
            if not self._meta(p.stem).exists() and now - p.stat().st_mtime > self.expire_s:
                with self.lock(p.stem):
                    if not self._meta(p.stem).exists():
                        p.unlink(missing_ok=True)
                        gone.append(p.stem)
        for p in list(self.dir.glob("*.part")) + list(self.dir.glob("*.tmp")):
            try:
                if now - p.stat().st_mtime > self.expire_s:
                    p.unlink(missing_ok=True)
                    gone.append(p.name)
            except FileNotFoundError:
                pass
        if gone:
            log.info("removed %d stale partial uploads", len(gone))
        return gone

    def create(self, sha: str, length: int, filename: str, recorded_at: str | None, now: float | None = None,
               source_sha256: str | None = None, title: str | None = None, channels: str | None = None) -> dict:
        """Start (or find again) the upload of this file. Idempotent: an existing partial of the same
        length keeps its bytes and offset."""
        now = now or time.time()
        said = {k: v for k, v in (("source_sha256", source_sha256), ("title", title), ("channels", channels)) if v}
        if length > self.max_size:
            raise TooBig(f"Upload-Length over {self.max_size}")
        self.cleanup(now)
        with self.lock(sha):
            m = self.info(sha)
            if m is not None and int(m["length"]) == length:
                m["updated"] = now
                m.update({k: v for k, v in said.items() if k != "source_sha256"})  # an app updated mid-upload
                self._write_meta(sha, m)
                if m["offset"]:
                    log.info("resuming upload of %s at %d of %d bytes", m["filename"], m["offset"], length)
                return self.info(sha)
            if m is not None:  # same checksum, other length: the old partial can't be this file
                self._drop(sha)
            if self.reserved(besides=sha) + length > self.cap:
                raise Full("no room for partial uploads right now")
            self._bin(sha).touch()
            self._write_meta(sha, {"length": length, "filename": filename, "recorded_at": recorded_at,
                                   "created": now, "updated": now, "offset": 0, **said})
            log.info("upload of %s (%d bytes) started", filename, length)
            return self.info(sha)

    def begin(self, sha: str, offset: int, now: float | None = None) -> Writer:
        """Start a PATCH at `offset`, which must be exactly where the partial ends (Conflict otherwise). A PATCH
        still running for this upload is stopped first; what it received counts."""
        with self.lock(sha):
            self._detach(sha)
            m = self.info(sha)
            if m is None:
                raise Gone(sha)
            if offset != m["offset"]:
                raise Conflict(m["offset"])
            fh = self._bin(sha).open("r+b")
            fh.truncate(offset)  # a tail past the synced offset (from before a crash) does not count
            fh.seek(offset)
            w = Writer(self, sha, m, fh, now)
            self._writers[sha] = w
            return w

    def append(self, sha: str, offset: int, data: bytes, now: float | None = None) -> dict:
        """Write `data` at `offset` in one go (begin + write + finish). Returns the new info."""
        with self.lock(sha):
            w = self.begin(sha, offset, now)
            try:
                w.write(data)
            finally:
                info = w.finish()
            return info

    def take_complete(self, sha: str, register) -> tuple[dict, bool] | None:
        """If every byte is there: verify the SHA-256 and hand the file to `register(path, meta)` (which moves
        it into a job) under the upload's lock, so it happens once. None while bytes are missing."""
        with self.lock(sha):
            m = self.info(sha)
            if m is None or m["offset"] < int(m["length"]):
                return None
            digest = hashlib.sha256()
            with self._bin(sha).open("rb") as fh:
                while block := fh.read(1 << 20):
                    digest.update(block)
            if digest.hexdigest() != sha:
                log.warning("upload of %s: all %d bytes arrived but the checksum differs; discarded",
                            m["filename"], m["length"])
                self._drop(sha)
                raise Mismatch(sha)
            result = register(self._bin(sha), m)
            self._drop(sha)
            return result

    def delete(self, sha: str) -> bool:
        with self.lock(sha):
            existed = self._meta(sha).exists()
            self._drop(sha)
            return existed


class Writer:
    """One PATCH streaming into a partial: `write` each piece as it arrives, `finish` when the request ends
    (normally or cut off). Every call takes the upload's lock, and is refused once a newer PATCH took over."""

    def __init__(self, store: Resumable, sha: str, meta: dict, fh, now: float | None):
        self.store, self.sha, self.fh, self.now = store, sha, fh, now
        self.meta = {k: meta[k] for k in META_KEYS if k in meta}
        self.length = int(meta["length"])
        self.started = self.pos = self.synced = int(meta["offset"])
        self.last_sync = time.monotonic()

    @property
    def active(self) -> bool:
        return self.store._writers.get(self.sha) is self

    @property
    def received(self) -> int:
        return self.pos - self.started

    def write(self, data: bytes) -> None:
        with self.store.lock(self.sha):
            if not self.active:
                m = self.store._read(self.sha)
                raise Superseded(m["offset"] if m else 0)
            if self.pos + len(data) > self.length:
                raise TooBig("chunk goes past Upload-Length")
            if not data:
                return
            self.fh.write(data)
            self.pos += len(data)
            if self.pos - self.synced >= SYNC_BYTES or time.monotonic() - self.last_sync >= SYNC_S:
                self.sync()

    def sync(self, *, touch: bool = False) -> None:
        """Make the bytes written so far durable, then count them (the caller holds the lock)."""
        if self.pos == self.synced and not touch:
            return
        self.fh.flush()
        os.fsync(self.fh.fileno())
        self.synced = self.pos
        self.meta["offset"] = self.pos
        self.meta["updated"] = self.now if self.now is not None else time.time()
        self.store._write_meta(self.sha, self.meta, durable=True)
        self.last_sync = time.monotonic()

    def finish(self) -> dict | None:
        """The request ended (completely or cut off): sync, let go of the upload, return its info (None if the
        upload is gone). A superseded writer changes nothing."""
        with self.store.lock(self.sha):
            if self.active:
                self.sync(touch=True)  # a PATCH, even an empty one, keeps the partial from expiring
                self.store._detach(self.sha)
            return self.store._read(self.sha)
