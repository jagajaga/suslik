# SPDX-License-Identifier: AGPL-3.0-only
"""Who spoke one line: the user's per-line corrections, learning from them, and suggestions.

Scribe sometimes folds several people into one speaker. The user can then say who spoke a single line
(a turn, identified by its first and last Scribe word index, so re-renders and other corrections never
shift it). This module holds the audio side of that:

* every line the user labels (long enough to judge) is embedded on its own (<= LINE_WINDOW_S windows,
  loaded one line at a time, so memory stays bounded) - it becomes a confirmed sample of the person it
  was given to, and a counter-example of the person it was attributed to before;
* the other lines of the same original speaker are compared with what the user labelled; those that
  clearly sound like one labelled person are offered as a suggestion ("14 more lines sound like Прия").
  Nothing is applied without the user.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from pathlib import Path

import numpy as np

from . import voices

log = logging.getLogger("suslik.meetings.lines")

LINE_WINDOW_S = 10.0     # the models see at most this much audio at once
LINE_MAX_S = 30.0        # per line, at most this much is embedded (3 windows)
MIN_LEARN_S = 2.0        # a labelled line shorter than this keeps its label but teaches nothing
MIN_SUGGEST_S = 1.5      # shorter lines are never suggested (too little audio to judge)
MAX_LINE_CLIPS = voices.MAX_CLIPS_PER_SPEAKER  # clips per learned sample (longest lines first)
CACHE = "lines.emb.json"
CACHE_VERSION = 1


def key(w0: int, w1: int) -> str:
    return f"{w0}-{w1}"


def split(samples: np.ndarray, window_s: float = LINE_WINDOW_S) -> list[np.ndarray]:
    """Equal pieces of at most window_s each (no short tail glued on, unlike voices.windows)."""
    size = int(window_s * voices.SR)
    if len(samples) <= size:
        return [samples]
    n = math.ceil(len(samples) / size)
    step = math.ceil(len(samples) / n)
    return [samples[i:i + step] for i in range(0, len(samples), step)]


def embed_span(audio_path: Path, start: float, end: float, embedders: dict, loader=None,
               min_s: float = MIN_SUGGEST_S) -> dict | None:
    """{"clips": [Clip], "seconds"} for one line's audio, or None if it is too short to judge."""
    dur = min(end - start, LINE_MAX_S)
    if dur < min_s or not embedders:
        return None
    loader = loader or voices.load_audio
    samples = loader(audio_path, max(0.0, start), dur)
    clips = []
    for piece in split(samples):
        if len(piece) >= min_s * voices.SR:
            clips.append(voices.pack({m: f(piece) for m, f in embedders.items()}))
    if not clips:
        return None
    return {"clips": clips, "seconds": round(len(samples) / voices.SR, 2)}


def load_cache(job_dir: Path) -> dict:
    p = job_dir / CACHE
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except ValueError:
        return {}
    return data.get("lines", {}) if data.get("version") == CACHE_VERSION else {}


def save_cache(job_dir: Path, lines: dict) -> None:
    tmp = job_dir / f".{CACHE}.tmp"
    tmp.write_text(json.dumps({"version": CACHE_VERSION, "lines": lines}))
    os.replace(tmp, job_dir / CACHE)


def embed_lines(job_dir: Path, audio_path: Path, spans: list[tuple[int, int, float, float]], embedders: dict,
                loader=None) -> dict[str, dict | None]:
    """Embeddings of the given lines (w0, w1, start, end), cached per meeting by word range. Lines too short
    to judge are cached as None. Returns {key: {"clips", "seconds"} | None} for the asked lines."""
    cache = load_cache(job_dir)
    todo = [(w0, w1, s, e) for w0, w1, s, e in spans if key(w0, w1) not in cache]
    for i, (w0, w1, s, e) in enumerate(todo):
        try:
            cache[key(w0, w1)] = embed_span(audio_path, s, e, embedders, loader)
        except Exception:  # noqa: BLE001 - unreadable bit of audio: that line is simply not judged
            log.exception("could not embed line %s-%s of %s", w0, w1, job_dir.name)
            cache[key(w0, w1)] = None
        if (i + 1) % 50 == 0:
            save_cache(job_dir, cache)  # long meetings: keep progress
    if todo:
        save_cache(job_dir, cache)
    return {key(w0, w1): cache.get(key(w0, w1)) for w0, w1, _, _ in spans}


# --------------------------------------------------------------------------- which line is meant


def locate(turns, spans: list[dict]) -> list:
    """The displayed lines (turns) the app means: by word range {"w0", "w1"} when given, else by the
    {"start", "end"} it was shown with (rounded to 0.01 s, 0.05 s tolerance). KeyError if one is gone."""
    out = []
    for span in spans:
        hit = None
        if span.get("w0") is not None and span.get("w1") is not None:
            hit = next((t for t in turns if t.w0 == int(span["w0"]) and t.w1 == int(span["w1"])), None)
        if hit is None and span.get("start") is not None and span.get("end") is not None:
            s, e = float(span["start"]), float(span["end"])
            near = [t for t in turns if t.w0 >= 0 and abs(t.start - s) <= 0.05 and abs(t.end - e) <= 0.05]
            hit = min(near, key=lambda t: abs(t.start - s) + abs(t.end - e), default=None)
        if hit is None:
            raise KeyError(f"line {span}")
        if hit not in out:
            out.append(hit)
    return out


def base_speakers(raw: dict) -> dict[int, int]:
    """Word index -> the speaker number Scribe (after merges) gave it, before any correction."""
    from .transcript import _sid, speaker_merges

    merges = speaker_merges(raw)
    numbers: dict[str, int] = {}
    out = {}
    for i, w in enumerate(raw.get("words") or []):
        if isinstance(w.get("text"), str) and (sid := _sid(w, merges)) is not None:
            out[i] = numbers.setdefault(sid, len(numbers) + 1)
    return out


def overlaps(o: dict, w0: int, w1: int) -> bool:
    return int(o["w0"]) <= w1 and w0 <= int(o["w1"])


def remap_by_time(overrides: list[dict], raw: dict) -> list[dict]:
    """After a new transcription: carry each correction over to the words now spoken in its time range
    (word midpoints inside it). Corrections that cover no word any more are dropped."""
    words = raw.get("words") or []
    real = [(i, (float(w.get("start") or 0) + float(w.get("end") or w.get("start") or 0)) / 2)
            for i, w in enumerate(words) if isinstance(w.get("text"), str) and w.get("type") not in ("audio_event", "spacing")]
    out = []
    for o in overrides:
        inside = [i for i, mid in real if float(o["start"]) - 0.01 <= mid <= float(o["end"]) + 0.01]
        if inside:
            out.append({**o, "w0": min(inside), "w1": max(inside)})
    return out


# --------------------------------------------------------------------------- learning from labelled lines


def source(job_id: str, n: int) -> str:
    """Bank sample / counter-example built from the lines the user gave speaker n of a meeting."""
    return f"lines:{job_id}:{n}"


def learning_plan(job_id: str, v: dict, emb: dict[str, dict | None]) -> tuple[dict, dict]:
    """What the user's labelled lines teach, as a pure function of the meeting's corrections:
    (samples {source: (person, clips, seconds)}, negatives {(person, source): clips}).

    Only lines the user labelled themselves (not applied suggestions) and long enough to judge count.
    A line is a confirmed sample of the person it was given to and a counter-example of the person
    its original speaker is linked to (when that is someone else)."""
    spk = v.get("speakers", {})
    rejected = v.get("lines_rejected") or {}
    by_target: dict[int, list[tuple[dict, dict]]] = {}
    for o in v.get("line_overrides") or []:
        e = emb.get(key(int(o["w0"]), int(o["w1"])))
        if o.get("by", "user") != "user" or not e or float(e.get("seconds") or 0) < MIN_LEARN_S:
            continue
        by_target.setdefault(int(o["speaker"]), []).append((o, e))
    samples: dict[str, tuple] = {}
    negatives: dict[tuple, list] = {}
    for n, items in sorted(by_target.items()):
        items.sort(key=lambda x: -float(x[1]["seconds"]))
        src = source(job_id, n)
        pid = (spk.get(n) or {}).get("person")
        if pid and pid not in rejected.get(str(n), []):
            clips = [c for _, e in items for c in e["clips"]][:MAX_LINE_CLIPS]
            samples[src] = (pid, clips, round(sum(float(e["seconds"]) for _, e in items), 1))
        for o, e in items:
            prev = (spk.get(int(o.get("from") or 0)) or {}).get("person")
            if prev and prev != pid:
                negatives.setdefault((prev, src), []).extend(e["clips"])
    negatives = {k: c[:MAX_LINE_CLIPS] for k, c in negatives.items()}
    return samples, negatives


def mean_of(clips: list) -> dict:
    rows = [voices.unpack(c) for c in clips]
    return {m: voices.unit(np.mean([r[m] for r in rows if m in r], axis=0)).round(5).tolist() for m in rows[0]}


def apply_learning(bank: voices.VoiceBank, job_id: str, samples: dict, negatives: dict) -> set[str]:
    """Bring the bank in line with a meeting's learning plan: add/refresh what is wanted, drop
    `lines:<job>:*` samples and counter-examples no longer backed by a correction (undo).
    Returns the people whose voiceprint or counter-examples changed (cleaned after new counter-examples)."""
    prefix = f"lines:{job_id}:"
    changed: set[str] = set()
    newly_negative: set[str] = set()
    for pid, p in bank.people.items():
        for s in list(p["samples"]):
            if s["source"].startswith(prefix):
                want = samples.get(s["source"])
                if want is None or want[0] != pid:
                    p["samples"].remove(s)
                    bank._matrix.pop(pid, None)
                    changed.add(pid)
        for neg in list(p.get("negatives") or []):
            if neg["source"].startswith(prefix) and (pid, neg["source"]) not in negatives:
                bank.drop_negative(pid, neg["source"])
                changed.add(pid)
    for src, (pid, clips, secs) in samples.items():
        if pid not in bank.people:
            continue
        cur = next((s for s in bank.people[pid]["samples"] if s["source"] == src), None)
        if cur is None or cur.get("clips") != clips or not cur.get("confirmed"):
            bank.add_sample(pid, src, mean_of(clips), secs, clips, confirmed=True)
            bank._matrix.pop(pid, None)
            changed.add(pid)
    for (pid, src), clips in negatives.items():
        if pid not in bank.people:
            continue
        cur = next((n for n in bank.people[pid].get("negatives") or [] if n["source"] == src), None)
        if cur is None or cur.get("clips") != clips:
            bank.add_negative(pid, src, mean_of(clips), clips)
            newly_negative.add(pid)
            changed.add(pid)
    for pid in sorted(newly_negative):
        bank.clean(pid)
    return changed


# --------------------------------------------------------------------------- suggestions within the meeting
# Evaluated on real meetings (tools/lines_eval.md): with these thresholds suggested lines were right
# (by content) in >= 95% of cases; lower thresholds find more lines but are wrong more often.
SUGGEST_SCORE = 0.50     # a line must sound at least this much like the labelled person...
SUGGEST_MARGIN = 0.10    # ...and this much more than like anyone else in the running


def outside_matrix(bank: voices.VoiceBank, pid: str, job_id: str) -> dict | None:
    """What the user confirmed about a person (and the owner's voice notes), from other meetings only:
    this meeting's own samples may be the very mix being untangled."""
    p = bank.people.get(pid) or {}
    clips = [c for s in p.get("samples", []) if voices.trusted(s) and voices.meeting_of(s["source"]) != job_id
             for c in (s.get("clips") or ([voices.pack(s["vector"])] if s.get("vector") else []))]
    return voices.clip_matrix(clips[:voices.MAX_PERSON_CLIPS])


def suggest(bank: voices.VoiceBank | None, job_id: str, v: dict, turns, emb: dict) -> dict:
    """Lines of the speakers the user corrected that clearly sound like someone the user labelled.

    Contenders: everyone the user gave lines to (their labelled lines, plus what the user confirmed about
    them elsewhere) and the original speaker's own person when the user confirmed them elsewhere (e.g. the
    owner's voice notes). A line is suggested for the best contender when it is not already theirs, scores
    at least SUGGEST_SCORE and beats every other contender by SUGGEST_MARGIN. Returns
    {"status": "ready", "items": [{"speaker", "person", "lines": [{"w0", "w1", "start", "end", "score"}]}]}."""
    ovs = [o for o in v.get("line_overrides") or [] if o.get("by", "user") == "user"]
    spk = v.get("speakers", {})
    dismissed = set(v.get("line_dismissed") or [])
    ex: dict[int, list] = {}
    for o in ovs:
        e = emb.get(key(int(o["w0"]), int(o["w1"])))
        if e:
            ex.setdefault(int(o["speaker"]), []).extend(e["clips"])
    sources = {int(o.get("from") or 0) for o in ovs}
    contenders: dict[int, list] = {}
    for n in set(ex) | sources:
        refs = [m for m in [voices.clip_matrix(ex.get(n) or [])] if m is not None]
        pid = (spk.get(n) or {}).get("person")
        if bank is not None and pid:
            out = outside_matrix(bank, pid, job_id)
            if out is not None:
                refs.append(out)
        if refs:
            contenders[n] = refs
    items: dict[int, list] = {}
    for t in turns:
        e = emb.get(key(t.w0, t.w1))
        if t.by is not None or t.speaker not in sources or not e or t.end - t.start < MIN_SUGGEST_S:
            continue
        q = voices.clip_matrix(e["clips"])
        scores = {n: max(voices.knn_score(q, r) for r in refs) for n, refs in contenders.items()}
        best = max(scores, key=lambda n: (scores[n], -n))
        rest = max((s for n, s in scores.items() if n != best), default=0.0)
        if best == t.speaker or best not in ex or f"{t.w0}-{t.w1}:{best}" in dismissed:
            continue
        if scores[best] >= SUGGEST_SCORE and scores[best] - rest >= SUGGEST_MARGIN:
            items.setdefault(best, []).append({"w0": t.w0, "w1": t.w1, "start": round(t.start, 2),
                                               "end": round(t.end, 2), "score": round(scores[best], 3)})
    return {"status": "ready", "at": round(time.time()),
            "items": [{"speaker": n, "person": (spk.get(n) or {}).get("person"), "lines": rows}
                      for n, rows in sorted(items.items(), key=lambda x: -len(x[1]))]}


def speaker_print(audio_path: Path, turns, n: int, embedders: dict, loader=None) -> dict | None:
    """A speaker's voiceprint from their turns as corrected (lines given to someone else left out), like
    voices.speaker_vectors but loading one turn at a time. None when too little speech is left."""
    loader = loader or voices.load_audio
    ranges = voices.speaker_clips([t for t in turns if t.speaker == n]).get(n, [])
    vecs, weights = [], []
    for start, dur in ranges:
        for piece in split(loader(audio_path, start, dur)):
            if len(piece) >= voices.MIN_SEGMENT_S * voices.SR and len(vecs) < voices.MAX_CLIPS_PER_SPEAKER:
                vecs.append({m: voices.unit(f(piece)).tolist() for m, f in embedders.items()})
                weights.append(len(piece) / voices.SR)
    if not vecs:
        return None
    return {"vector": voices.mean_vector(vecs, weights), "clips": [voices.pack(x) for x in vecs],
            "seconds": round(sum(weights), 1)}


def moved_away(v: dict, n: int) -> list[str]:
    """Lines the user took away from Scribe's speaker n (what its voiceprint must no longer contain)."""
    return sorted(key(int(o["w0"]), int(o["w1"])) for o in v.get("line_overrides") or []
                  if int(o.get("from") or 0) == n and int(o["speaker"]) != n)
