# SPDX-License-Identifier: AGPL-3.0-only
"""Live progress of a voice change (naming, merge, split, "not this person"), for the app's progress sheet.

A change asked with ``?async=true`` answers 202 at once with a task; the work runs on its own thread (still under
VOICE_LOCK, so changes stay one at a time, in order) and reports its steps here. ``GET /v1/voices/tasks/{id}``
returns the task as it is now. Steps, in order:

  saving       the answer is stored in the voice bank
  learning     the voiceprint is rebuilt from its N samples (samples a correction removed are matched again)
  searching    every other voice is compared with it (k of N); close ones are listed in "matches" with their
               similarity, voices merged into it on their own (the same person beyond doubt) as "merged"
  relabelling  notes and PDFs of the affected meetings are rewritten (k of K)

A step the change does not need ends "skipped". Tasks live in memory: a restart forgets them (the app then says it
lost track and reloads what it shows). The newest ``KEEP`` are kept for ``KEEP_S`` seconds.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import secrets
import threading
import time

STEPS = ("saving", "learning", "searching", "relabelling")
MATCH_MIN = 0.40     # list a voice as a match from this similarity (suggest.SOUNDS_LIKE_MIN)
MAX_MATCHES = 8
KEEP = 50
KEEP_S = 3600

_lock = threading.Lock()
_tasks: dict[str, "Task"] = {}
_local = threading.local()
_seq = itertools.count(1)


class Task:
    def __init__(self, kind: str, subject: str | None, name: str | None):
        self.id = "vt-" + secrets.token_hex(6)
        self.kind = kind
        self.subject = subject          # the voice the change is about; follows merges
        self.name = name
        self.status = "running"         # running | done | failed
        self.steps = {k: {"key": k, "state": "pending", "done": 0, "total": 0} for k in STEPS}
        self.matches: list[dict] = []
        self.result: dict | None = None
        self.error: str | None = None
        self.started = self.updated = time.time()
        self.seq = next(_seq)
        self.version = 0
        self.begin("saving")

    def _touch(self) -> None:
        self.updated = time.time()
        self.version += 1

    def begin(self, key: str, total: int = 0) -> None:
        """Start a step: the ones before it that ran are done, the ones before it that never ran are skipped."""
        with _lock:
            for k in STEPS[:STEPS.index(key)]:
                s = self.steps[k]
                if s["state"] == "running":
                    s["state"] = "done"
                    s["done"] = max(s["done"], s["total"])
                elif s["state"] == "pending":
                    s["state"] = "skipped"
            self.steps[key].update(state="running", done=0, total=max(0, int(total)))
            self._touch()

    def advance(self, key: str, done: int) -> None:
        with _lock:
            s = self.steps[key]
            s["done"] = min(int(done), s["total"]) if s["total"] else int(done)
            self._touch()

    def add_match(self, m: dict) -> None:
        with _lock:
            if not any(x["id"] == m["id"] for x in self.matches):
                self.matches.append(m)
                self._touch()

    def finish(self, result: dict) -> None:
        with _lock:
            for s in self.steps.values():
                if s["state"] == "running":
                    s["state"] = "done"
                    s["done"] = max(s["done"], s["total"])
                elif s["state"] == "pending":
                    s["state"] = "skipped"
            self.result = result
            self.status = "done"
            self._touch()

    def fail(self, error: str) -> None:
        with _lock:
            for s in self.steps.values():
                if s["state"] == "running":
                    s["state"] = "failed"
            self.error = error[:300]
            self.status = "failed"
            self._touch()

    def view(self) -> dict:
        with _lock:
            return {"id": self.id, "kind": self.kind, "voice": self.subject, "name": self.name, "status": self.status,
                    "steps": [dict(self.steps[k]) for k in STEPS], "matches": [dict(m) for m in self.matches],
                    "result": self.result, "error": self.error, "started_at": round(self.started, 3),
                    "updated_at": round(self.updated, 3), "version": self.version}


def create(kind: str, subject: str | None, name: str | None = None) -> Task:
    t = Task(kind, subject, name)
    with _lock:
        now = time.time()
        for tid in [tid for tid, x in _tasks.items() if x.status != "running" and now - x.updated > KEEP_S]:
            del _tasks[tid]
        _tasks[t.id] = t
        finished = sorted((x for x in _tasks.values() if x.status != "running"), key=lambda x: x.seq)
        for old in finished[:max(0, len(_tasks) - KEEP)]:  # oldest finished first; running ones always stay
            del _tasks[old.id]
    return t


def get(tid: str) -> Task | None:
    with _lock:
        return _tasks.get(tid)


def recent() -> list[Task]:
    """Newest first."""
    with _lock:
        return sorted(_tasks.values(), key=lambda x: -x.seq)


def current() -> Task | None:
    """The task the work on this thread reports to (None outside a task: synchronous calls, the pipeline)."""
    return getattr(_local, "task", None)


@contextlib.contextmanager
def reporting(task: Task):
    _local.task = task
    try:
        yield task
    finally:
        _local.task = None


def set_subject(pid: str | None) -> None:
    """The change turned out to be about this voice (a meeting speaker's voice, a voice split off)."""
    t = current()
    if t is not None and pid:
        with _lock:
            t.subject = pid
            t._touch()


def run(task: Task, work, errors: dict[type, str] | None = None) -> threading.Thread:
    """Run ``work()`` on its own thread, reporting to ``task``; its answer is the task's result. ``errors`` maps
    expected exceptions to the reason shown ("" = the exception's own message); others are logged."""
    def body():
        with reporting(task):
            try:
                task.finish(work())
            except Exception as exc:  # noqa: BLE001 - every failure ends the task, with a reason the app shows
                known = next((m for t, m in (errors or {}).items() if isinstance(exc, t)), None)
                if known is None:
                    logging.getLogger("suslik.meetings").exception("voice task %s (%s) failed", task.id, task.kind)
                task.fail(known or str(exc) or exc.__class__.__name__)
    th = threading.Thread(target=body, daemon=True, name=f"voice-task-{task.id}")
    th.start()
    return th
