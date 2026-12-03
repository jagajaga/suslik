# SPDX-License-Identifier: AGPL-3.0-only
"""One call, two sources: a Live session (the Mac app: words only, one mixed transcript, no audio) and a
recording of the same call (a Fireflies import or a phone upload: audio, speakers, voices).

The recording is richer, so it is THE meeting. The Live job is never dropped: it stays a finished job with its
transcript and the owner's own summary/notes, linked both ways:

  recording meta  "merged_live": [live job ids]
  Live meta       "merged_into": <recording job id>

GET /v1/recordings lists the recording only (one meeting, not two); the recording's detail carries the Live
notes and says MERGED_NOTICE. It does not matter which arrives first: every job is linked when the pipeline
dates it (link_new). Two recordings of one call are not merged here: the Fireflies importer skips the second.
"""

from __future__ import annotations

import logging

from .jobs import JobStore, _epoch

log = logging.getLogger("suslik.meetings.merge")

OVERLAP = 0.5  # share of the shorter meeting that makes two recordings the same meeting
MERGED_NOTICE = "Merged with your Live notes"


def overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Shared time as a share of the shorter range."""
    shared = min(a[1], b[1]) - max(a[0], b[0])
    shorter = min(a[1] - a[0], b[1] - b[0])
    return max(shared, 0.0) / shorter if shorter > 0 else 0.0


def is_live(meta: dict) -> bool:
    return meta.get("source") == "live"


def job_span(meta: dict) -> tuple[float, float] | None:
    """(start, end) epoch seconds of an existing recording, when known."""
    ff = meta.get("fireflies") or {}
    duration = float(meta.get("duration_s") or ff.get("duration_s") or 0)
    start = _epoch(meta.get("meeting_utc"))
    if start is None and (ff or is_live(meta)):
        start = _epoch(meta.get("recorded_at"))  # an import's / a Live session's recorded_at is the start
    if start is None or duration <= 0:
        return None
    return start, start + duration


def link_new(store: JobStore, job_id: str) -> list[str]:
    """Link a job to the jobs of the other kind (Live vs recording) that cover the same call. Idempotent.
    Returns the ids newly linked."""
    meta = store.read(job_id)
    span = job_span(meta or {})
    if not meta or span is None or meta.get("merged_into"):
        return []
    live = is_live(meta)
    found: list[tuple[float, dict]] = []
    for d in store.jobs.iterdir():
        other = store.read(d.name) if d.is_dir() and d.name != job_id else None
        if not other or is_live(other) == live or other.get("status") == "failed":
            continue
        if other.get("merged_into"):  # a Live job already part of another recording
            continue
        o_span = job_span(other)
        if o_span and (share := overlap(span, o_span)) >= OVERLAP:
            found.append((share, other))
    if not found:
        return []
    found.sort(key=lambda x: -x[0])
    pairs = [(found[0][1]["id"], job_id)] if live else [(job_id, o["id"]) for _, o in found]
    for rich, lv in pairs:
        with store.lock:
            r = store.read(rich) or {}
            r["merged_live"] = sorted(set(r.get("merged_live") or []) | {lv})
            store.write(r)
            m = store.read(lv) or {}
            m["merged_into"] = rich
            store.write(m)
        log.info("merged Live session %s into %s (%s)", lv, rich, MERGED_NOTICE)
    return [lv if not live else rich for rich, lv in pairs]


def hidden(store: JobStore, meta: dict) -> bool:
    """A Live job shown as part of its recording: left out of the meetings list."""
    target = meta.get("merged_into")
    return bool(target) and (t := store.read(target)) is not None and t.get("status") != "failed"
