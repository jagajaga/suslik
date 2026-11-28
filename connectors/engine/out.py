# SPDX-License-Identifier: AGPL-3.0-only
"""Atomic writers for what a run leaves behind (state/ and out/).

Every file is written to a temporary name in the same directory, flushed to disk and renamed over
the old one, so a reader (the feeder, the orchestrator, the next run) sees either the previous
file or the whole new one, never a half-written file, even when the run is killed mid-write."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from pathlib import Path


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sync_dir(directory: Path) -> None:
    """Flush the directory entry, so the rename itself survives a power cut."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fchmod(f.fileno(), 0o644)    # the sandbox runs as another user than its readers: they must be able to read
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write_json(path: Path, obj) -> None:
    write_text(path, json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")


def write_lines(path: Path, records: list[dict]) -> None:
    """JSON lines; the temporary name starts with a dot so a reader globbing *.jsonl skips it."""
    write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))


def read_json(path: Path, default):
    """A state file, or `default` when it is missing or unreadable: a damaged cursor file costs a
    re-fetch, never a run that cannot start."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default
