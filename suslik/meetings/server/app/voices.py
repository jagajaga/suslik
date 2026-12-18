# SPDX-License-Identifier: AGPL-3.0-only
"""Remember every voice and recognise it in later meetings.

Embeddings: score-level fusion of two speaker-verification models, both on CPU
via ONNX Runtime:

* ReDimNet2+ (ReDimNet2-B6 fine-tuned for codec/channel robustness, 2026),
* NVIDIA TitaNet-Large (via sherpa-onnx).

Evaluated on this user's own recordings, fusion beat either model alone
(1.4% EER on 1.5-3 s clips vs 2.5% / 4.3%; 0% on 3-10 s clips).

Every diarized speaker in every meeting becomes a *person* in the voice bank:
known people by name, the owner (enrolled from Telegram voice notes), and
anonymous recurring voices ("voice #7") that get a name the moment the user
types it into any meeting note's `speaker_N` property - after which every
meeting with that voice is relabelled.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

log = logging.getLogger("suslik.meetings.voices")

SR = 16000
# Person score = max(centroid cosine, trimmed nearest-clip score), fused over both models.
# Calibrated on the owner's real data (about a hundred meetings and some voice notes, about fifty speakers each side):
# 0% EER; owner voice notes score >= 0.69 against the rest of the owner, other people <= 0.54.
MATCH_THRESHOLD = 0.55     # call a meeting speaker by an existing person
LEARN_THRESHOLD = 0.62     # ...and add the sample to that person's voiceprint
MATCH_MARGIN = 0.08        # best person must beat the runner-up by this much
MERGE_THRESHOLD = 0.65     # two voices this similar (symmetric) are one person
OWNER_CONSISTENCY = 0.50   # owner voice notes must agree with the majority (drops forwarded notes)
MIN_SEGMENT_S = 2.0
MAX_SEGMENT_S = 15.0
MAX_SPEAKER_AUDIO_S = 120.0
MIN_NOTE_S = 3.0
# Models see at most this much audio per call: memory grows ~45 MB per second of input
# (60 s -> 2.8 GB), and both models were trained/evaluated on short crops anyway.
WINDOW_S = 10.0
OWNER_ID = "owner"
OWNER_CACHE = "owner-notes-c2.json"  # bump when the embedding method changes
# Clip-level matching: a person is the set of all their clip voiceprints (street, quiet room,
# whisper, shouting...), and a voice matches a person through its nearest clips - no averaging
# across conditions.
KNN_K = 3
KNN_KEEP = 0.75  # ignore the worst quarter of query clips (overlap, laughter, mis-diarized bits)
MAX_CLIPS_PER_SPEAKER = 12
MAX_PERSON_CLIPS = 400
# Learning from answers (see tools/voice_eval.md). "Not X" answers are kept on X as negatives: a voice
# whose nearest clips are closer to X's negatives than to X itself (minus NEGATIVE_MARGIN) is never X.
MAX_NEGATIVES = 20          # newest "not X" examples kept per person
NEGATIVE_MARGIN = 0.0
VETOED = 0.0                # the score a vetoed person gets (below every threshold, counts as "clearly not")
CLEAN_MARGIN = 0.05         # cleaning: an auto-learned sample must be this much closer to the negatives
# Trust: what the user confirmed (named, confirmed, voice notes) outweighs what the bank learned on its own.
# For a person with confirmed samples, similarities to their auto-learned clips count this much less.
AUTO_DISCOUNT = 0.10

Embedder = Callable[[np.ndarray], np.ndarray]
Vector = dict[str, list[float]]  # model name -> unit embedding
Clip = dict[str, str]            # model name -> base64 float16 unit embedding (compact storage)


def pack(v: Vector | dict) -> Clip:
    return {m: base64.b64encode(unit(x).astype(np.float16).tobytes()).decode() for m, x in v.items()}


def unpack(c: Clip) -> dict[str, np.ndarray]:
    return {m: unit(np.frombuffer(base64.b64decode(x), dtype=np.float16).astype(np.float32)) for m, x in c.items()}


def trusted(sample: dict) -> bool:
    """Confirmed by the user (named, confirmed, merged by hand) or the owner's own voice note."""
    return bool(sample.get("confirmed")) or str(sample.get("source", "")).startswith("telegram:")


def meeting_of(source: str) -> str:
    """"meeting:<job>:<n>" (or "lines:<job>:<n>") -> the job (samples of one meeting share room and microphone); else the source."""
    parts = source.split(":")
    return parts[1] if len(parts) == 3 and parts[0] in ("meeting", "retranscribed", "lines") else source


def query_matrix(query: dict) -> dict[str, np.ndarray]:
    """Clip matrix of a voice {"vector", "clips"?} (its vector alone when it has no clips)."""
    return clip_matrix(query.get("clips") or []) or clip_matrix([pack(query["vector"])])


def unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).ravel()
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def load_audio(path: Path, start: float | None = None, duration: float | None = None,
               channel: int | None = None) -> np.ndarray:
    """Mono samples at SR: every channel mixed, or only `channel` (0 = left)."""
    cmd = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    if channel is not None:
        cmd += ["-af", f"pan=mono|c0=c{channel}"]
    cmd += ["-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    return np.frombuffer(subprocess.run(cmd, capture_output=True, check=True, timeout=900).stdout, dtype=np.float32)


# --------------------------------------------------------------------------- models


class TitaNet:
    def __init__(self, model_path: str, threads: int = 2):
        self.model_path, self.threads = model_path, threads
        self._ex, self._lock = None, threading.Lock()

    def __call__(self, samples: np.ndarray) -> np.ndarray:
        with self._lock:
            if self._ex is None:
                import sherpa_onnx

                self._ex = sherpa_onnx.SpeakerEmbeddingExtractor(
                    sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=self.model_path, num_threads=self.threads))
            s = self._ex.create_stream()
            s.accept_waveform(SR, samples)
            s.input_finished()
            return unit(self._ex.compute(s))


class OnnxWaveformEmbedder:
    """ONNX graph taking raw 16 kHz waveform [1, samples] -> embedding (ReDimNet2+ export incl. mel frontend)."""

    def __init__(self, model_path: str, threads: int = 2):
        self.model_path, self.threads = model_path, threads
        self._sess, self._lock = None, threading.Lock()

    def __call__(self, samples: np.ndarray) -> np.ndarray:
        with self._lock:
            if self._sess is None:
                import onnxruntime as ort

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self.threads
                self._sess = ort.InferenceSession(self.model_path, opts, providers=["CPUExecutionProvider"])
            return unit(self._sess.run(None, {"waveform": samples[None, :].astype(np.float32)})[0])


def default_embedders(model_dir: Path, threads: int = 2) -> dict[str, Embedder]:
    out: dict[str, Embedder] = {}
    redim = model_dir / "redimnet2plus_b6.onnx"
    tita = model_dir / "nemo_en_titanet_large.onnx"
    if redim.exists():
        out["redimnet2plus"] = OnnxWaveformEmbedder(str(redim), threads)
    if tita.exists():
        out["titanet"] = TitaNet(str(tita), threads)
    if not out:
        log.warning("no speaker models in %s; voice recognition disabled", model_dir)
    return out


def windows(samples: np.ndarray, window_s: float = WINDOW_S) -> list[np.ndarray]:
    """Split into <= window_s pieces; a short tail (< MIN_SEGMENT_S) joins the previous piece."""
    size = int(window_s * SR)
    if len(samples) <= size:
        return [samples]
    pieces = [samples[i:i + size] for i in range(0, len(samples), size)]
    if len(pieces) > 1 and len(pieces[-1]) < MIN_SEGMENT_S * SR:
        tail = pieces.pop()
        pieces[-1] = np.concatenate([pieces[-1], tail])
    return pieces


def embed_all(samples: np.ndarray, embedders: dict[str, Embedder]) -> Vector:
    pieces = windows(samples)
    weights = [len(p) for p in pieces]
    return {name: unit(np.average(np.stack([unit(f(p)) for p in pieces]), axis=0, weights=weights)).round(5).tolist()
            for name, f in embedders.items()}


def score(a: Vector, b: Vector) -> float:
    """Fused cosine: mean over the models both vectors have."""
    common = [m for m in a if m in b]
    if not common:
        return -1.0
    return float(np.mean([unit(a[m]) @ unit(b[m]) for m in common]))


def mean_vector(vectors: list[Vector], weights: list[float]) -> Vector:
    out: Vector = {}
    for m in {m for v in vectors for m in v}:
        rows = [(unit(v[m]), w) for v, w in zip(vectors, weights) if m in v]
        out[m] = unit(np.average(np.stack([r for r, _ in rows]), axis=0, weights=[max(w, 0.1) for _, w in rows])).tolist()
    return out


# --------------------------------------------------------------------------- meeting speakers


def speaker_clips(turns) -> dict[int, list[tuple[float, float]]]:
    """Per speaker, the longest turns (start, duration) up to MAX_SPEAKER_AUDIO_S in total."""
    out: dict[int, list[tuple[float, float]]] = {}
    for t in sorted(turns, key=lambda t: -(t.end - t.start)):
        dur = min(t.end - t.start, MAX_SEGMENT_S)
        if dur < MIN_SEGMENT_S:
            continue
        clips = out.setdefault(t.speaker, [])
        if sum(d for _, d in clips) < MAX_SPEAKER_AUDIO_S:
            clips.append((t.start, dur))
    return out


def clip_set(audio: np.ndarray, ranges, embedders: dict[str, Embedder],
             limit: int = MAX_CLIPS_PER_SPEAKER) -> tuple[list[Vector], list[float]]:
    """Window-level voiceprints (<= WINDOW_S each) for the given (start, duration) ranges."""
    vecs, weights = [], []
    for start, dur in ranges:
        chunk = audio[int(start * SR): int((start + dur) * SR)]
        for w in windows(chunk):
            if len(w) >= MIN_SEGMENT_S * SR and len(vecs) < limit:
                vecs.append({m: unit(f(w)).tolist() for m, f in embedders.items()})
                weights.append(len(w) / SR)
    return vecs, weights


def speaker_vectors(audio: np.ndarray, turns, embedders: dict[str, Embedder]) -> dict[int, dict]:
    """{speaker: {"vector": Vector, "clips": [Clip], "seconds": float}} for speakers with enough clean speech."""
    result = {}
    for speaker, ranges in speaker_clips(turns).items():
        vecs, weights = clip_set(audio, ranges, embedders)
        if vecs:
            result[speaker] = {"vector": mean_vector(vecs, weights), "clips": [pack(v) for v in vecs],
                               "seconds": round(sum(weights), 1)}
    return result


def knn_score(q: dict[str, np.ndarray], r: dict[str, np.ndarray], k: int = KNN_K, keep: float = KNN_KEEP,
              penalty: np.ndarray | None = None) -> float:
    """Per query clip, the mean of its k most similar reference clips (fused cosine); averaged over
    the best `keep` share of query clips. `penalty` (one per reference clip) is subtracted first."""
    common = [m for m in q if m in r]
    if not common:
        return -1.0
    sims = np.mean([q[m] @ r[m].T for m in common], axis=0)
    if penalty is not None and penalty.any():
        sims = sims - penalty[None, :]
    kk = min(k, sims.shape[1])
    per_clip = np.sort(np.sort(sims, axis=1)[:, -kk:].mean(axis=1))
    drop = int(len(per_clip) * (1 - keep)) if len(per_clip) >= 4 else 0
    return float(per_clip[drop:].mean())


def clip_matrix(clips: list[Clip]) -> dict[str, np.ndarray] | None:
    if not clips:
        return None
    rows = [unpack(c) for c in clips]
    return {m: np.stack([r[m] for r in rows if m in r]) for m in rows[0]}


# --------------------------------------------------------------------------- one meeting: merge over-segmented speakers
# Scribe runs with a low diarization threshold (it would rather split one person in two than
# miss a third person); fragments of one voice are folded back here. Calibrated on the owner's
# recordings, see tools/diarization_eval.md.
SAME_VOICE = 0.60          # symmetric within-meeting clip kNN: same voice...
SPAN_OVERLAP = 0.20        # ...if they speak in different parts of the meeting (Scribe relabelled one person)
SAME_VOICE_KNOWN = 0.50    # ...or if both confidently match the owner / the same person the user named
MIN_MERGE_CLIPS = 3        # fewer <= 10 s windows than this (a short interjection): never merged
STRONG, CLEARLY_NOT = LEARN_THRESHOLD, 0.45  # one sounds like a known person, the other clearly not: two people
EXCHANGES = 0.50           # A-B-A turn exchanges per turn of the smaller one: they talk to each other
EXCHANGE_GAP_S = 20.0


def meeting_similarity(a: list[Clip], b: list[Clip]) -> float:
    """Symmetric clip-level kNN similarity of two speakers of one meeting."""
    ma, mb = clip_matrix(a), clip_matrix(b)
    if ma is None or mb is None:
        return -1.0
    return (knn_score(ma, mb) + knn_score(mb, ma)) / 2


def known_voice(bank: "VoiceBank | None", info: dict) -> tuple[str | None, float]:
    """(person, score) when a speaker confidently matches one bank person (learn-level score, clear
    margin), else (None, best score). Read-only: unlike VoiceBank.match it never merges people."""
    if bank is None or not info.get("clips"):
        return None, -1.0
    ranked = bank.ranked(info)
    if not ranked:
        return None, -1.0
    best, pid = ranked[0]
    if best >= LEARN_THRESHOLD and (len(ranked) == 1 or best - ranked[1][0] >= MATCH_MARGIN):
        return pid, round(best, 3)
    return None, round(best, 3)


def _turn_runs(turns, group_of: dict[int, int]) -> list[tuple[int, float, float]]:
    """(group, start, end) runs: consecutive turns of one group joined."""
    runs: list[list] = []
    for t in turns:
        g = group_of.get(t.speaker, -t.speaker)
        if runs and runs[-1][0] == g:
            runs[-1][2] = t.end
        else:
            runs.append([g, t.start, t.end])
    return [tuple(r) for r in runs]


def conversation(turns, a: list[int], b: list[int]) -> tuple[float, float]:
    """(exchanges, span overlap) of two groups of speakers: A-B-A turn exchanges (within EXCHANGE_GAP_S)
    per run of the less talkative group, and how much of the shorter group's time span (first to
    last word) lies inside the other's."""
    group_of = {n: 0 for n in a} | {n: 1 for n in b}
    runs = _turn_runs(turns, group_of)
    count = [sum(1 for r in runs if r[0] == g) for g in (0, 1)]
    if not min(count):  # no turns to go by: assume they overlap
        return 0.0, 1.0
    aba = sum(1 for x, y, z in zip(runs, runs[1:], runs[2:])
              if x[0] == z[0] and {x[0], y[0]} == {0, 1} and z[1] - x[2] < EXCHANGE_GAP_S)
    spans = [(min(r[1] for r in runs if r[0] == g), max(r[2] for r in runs if r[0] == g)) for g in (0, 1)]
    inside = max(0.0, min(spans[0][1], spans[1][1]) - max(spans[0][0], spans[1][0]))
    shorter = min(e - s for s, e in spans)
    return aba / min(count), (inside / shorter if shorter > 0 else 1.0)


@dataclass
class MergeResult:
    mapping: dict[int, int]  # merged speaker -> the speaker it joined
    merged: list[dict]       # one entry per merge, in order
    kept: list[dict]         # speakers left on their own with a similar-sounding one, and why


def merge_speakers(speakers: dict[int, dict], bank: "VoiceBank | None" = None, turns=()) -> MergeResult:
    """Fold speakers of one meeting that are the same voice into one.

    speakers: speaker_vectors() output for these turns (numbered alike). Two speakers merge when
      * both confidently match the owner / the same person the user named, and their clips agree
        at least SAME_VOICE_KNOWN, or
      * their clips are the same voice (SAME_VOICE) and they speak in different parts of the meeting
        (Scribe tends to relabel a person between chunks of a long recording).
    In one room everyone sounds a bit alike, so similar voices alone are not enough. Never merged:
      * a speaker with fewer than MIN_MERGE_CLIPS clips (too little speech to judge),
      * two speakers that confidently match different people,
      * one that sounds like a known person (STRONG) and one that clearly does not (CLEARLY_NOT),
      * two speakers that talk to each other (A-B-A exchanges).
    Greedy, most similar pair first, deterministic; the speaker with more speech keeps its number.
    """
    clips = {n: list(s.get("clips") or []) for n, s in speakers.items()}
    seconds = {n: float(s.get("seconds") or 0) for n, s in speakers.items()}
    eligible = sorted(n for n in speakers if len(clips[n]) >= MIN_MERGE_CLIPS)
    known = {n: known_voice(bank, speakers[n]) for n in eligible}
    profile = {n: {pid: sc for sc, pid in bank.ranked(speakers[n])} if bank is not None else {} for n in eligible}
    groups = {n: [n] for n in eligible}
    people = {n: {known[n][0]} - {None} for n in eligible}

    def contradicts(ga: list[int], gb: list[int]) -> bool:
        for x in ga:
            for y in gb:
                for pid in set(profile[x]) | set(profile[y]):
                    sx, sy = profile[x].get(pid, -1.0), profile[y].get(pid, -1.0)
                    if max(sx, sy) >= STRONG and min(sx, sy) < CLEARLY_NOT:
                        return True
        return False

    def curated(pid: str) -> bool:  # the owner, or someone the user named (anonymous voices may be two people)
        return bank is not None and (bank.is_owner(pid) or bool(bank.name(pid)))

    def verdict(a: int, b: int) -> dict:
        """{"similarity", "merge": reason} or {"similarity", "keep": reason}."""
        sim = meeting_similarity(clips[a], clips[b])
        out: dict = {"similarity": round(sim, 3)}
        if people[a] and people[b] and people[a] != people[b]:
            return {**out, "keep": "different known people"}
        same_known = bool(people[a]) and people[a] == people[b] and all(curated(p) for p in people[a])
        if sim < SAME_VOICE_KNOWN or (sim < SAME_VOICE and not same_known):
            return {**out, "keep": "different voices"}
        exchanges, overlap = conversation(turns, groups[a], groups[b])
        out.update(exchanges=round(exchanges, 2), overlap=round(overlap, 2))
        if exchanges >= EXCHANGES:
            return {**out, "keep": "they talk to each other"}
        if contradicts(groups[a], groups[b]):
            return {**out, "keep": "the voice bank tells them apart"}
        if same_known:
            return {**out, "merge": "same known voice", "person": next(iter(sorted(people[a])))}
        if overlap <= SPAN_OVERLAP:
            return {**out, "merge": "same voice, different parts of the meeting"}
        return {**out, "keep": "similar voices speaking at the same time"}

    merged: list[dict] = []
    while True:
        best = None
        for i, a in enumerate(sorted(groups)):
            for b in sorted(groups)[i + 1:]:
                v = verdict(a, b)
                if "merge" in v and (best is None or v["similarity"] > best[0]["similarity"]):
                    best = (v, a, b)
        if best is None:
            break
        v, a, b = best
        dst, src = (a, b) if (seconds[a], -a) >= (seconds[b], -b) else (b, a)
        reason = v.pop("merge")
        merged.append({"from": src, "into": dst, **v, "reason": reason})
        groups[dst] += groups.pop(src)
        clips[dst] += clips.pop(src)
        seconds[dst] += seconds.pop(src)
        people[dst] |= people.pop(src)

    kept = []
    for n in sorted(speakers):
        if n in groups:
            near = [(verdict(n, o), o) for o in sorted(groups) if o != n]
            near = [(v, o) for v, o in near if v["similarity"] >= SAME_VOICE_KNOWN]
            for v, o in sorted(near, key=lambda x: -x[0]["similarity"])[:1]:
                reason = v.pop("keep", None) or "merged into it"
                kept.append({"speaker": n, "nearest": o, **v, "reason": reason})
        elif not any(n in g for g in groups.values()):
            kept.append({"speaker": n, "reason": "too little speech to compare", "clips": len(clips[n])})
    mapping = {m: g for g, members in groups.items() for m in members if m != g}
    return MergeResult(mapping, merged, kept)


# --------------------------------------------------------------------------- voice bank


@dataclass
class Match:
    person: str
    score: float
    learn: bool


class VoiceBank:
    """people: {id: {"name", "owner", "samples": [{"source", "vector", "clips", "weight", "confirmed"}],
                     "not": [ids this person must never be merged with], "aliases": [...],
                     "negatives": [{"source", "vector", "clips", "added"}]  # voices the user said are not them
                     }}"""

    def __init__(self, path: Path, owner_name: str = "Me", owner_aliases: tuple[str, ...] = ()):
        self.path = path
        self.owner_name = owner_name
        self.people: dict[str, dict] = {}
        self.next_id = 1
        self.version = 2  # a new bank starts with clip voiceprints; older files load as 1 and get migrated
        self._matrix: dict[str, tuple] = {}
        self._similar: dict[tuple, tuple] = {}  # (a, b) -> ((matrix, centroid of a, of b), similarity)
        self._centroid: dict[str, tuple] = {}  # pid -> (weights, vectors, centroid): the People lists ask thousands of times
        self._negmatrix: dict[str, tuple] = {}
        self.cleaned: list[dict] = []  # auto-learned samples removed after corrections, for the caller to relabel
        if path.exists():
            data = json.loads(path.read_text())
            self.people, self.next_id = data.get("people", {}), data.get("next_id", 1)
            self.version = data.get("version", 1)
        self.merged: list[tuple[str, str]] = []  # merges done during matching, for the caller to remap
        # called as f(bank, affected_people, remap) after voices were named/merged (the people registry)
        self.listeners: list = []
        self.redirects: dict[str, str] = {}
        if path.exists():
            self.redirects = json.loads(path.read_text()).get("redirects", {})
        owner = self.people.setdefault(OWNER_ID, {"name": owner_name, "owner": True, "samples": []})
        owner["name"], owner["owner"] = owner_name, True
        owner["aliases"] = sorted(set(owner.get("aliases", [])) | set(owner_aliases))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"people": self.people, "next_id": self.next_id, "version": self.version,
                                   "redirects": self.redirects}, ensure_ascii=False))
        os.replace(tmp, self.path)

    # ---- queries
    def name(self, pid: str | None) -> str | None:
        return self.people.get(pid, {}).get("name") if pid else None

    def is_owner(self, pid: str | None) -> bool:
        return bool(pid) and bool(self.people.get(pid, {}).get("owner"))

    def anon_label(self, pid: str) -> str:
        return f"voice #{pid.split('-')[-1].lstrip('0') or '0'}"

    def find_by_name(self, name: str) -> str | None:
        key = name.strip().casefold()
        for pid, p in self.people.items():
            if any(n and n.strip().casefold() == key for n in [p.get("name")] + list(p.get("aliases", []))):
                return pid
        return None

    def resolve_id(self, pid: str) -> str:
        """Follow merges/rebuilds: an old voice id (e.g. in a Telegram question) to the person it became."""
        seen = set()
        while pid not in self.people and pid in self.redirects and pid not in seen:
            seen.add(pid)
            pid = self.redirects[pid]
        return pid

    def centroid(self, pid: str) -> Vector | None:
        samples = self.people.get(pid, {}).get("samples", [])
        if not samples:
            return None
        weights = tuple(float(s.get("weight", 1.0)) for s in samples)
        vecs = tuple(s["vector"] for s in samples)  # held, so `is` cannot be fooled by a reused id
        hit = self._centroid.get(pid)
        if hit and hit[0] == weights and len(hit[1]) == len(vecs) and all(x is y for x, y in zip(hit[1], vecs)):
            return hit[2]
        c = mean_vector(list(vecs), list(weights))
        self._centroid[pid] = (weights, vecs, c)
        return c

    def matrix(self, pid: str) -> dict[str, np.ndarray] | None:
        """All clip voiceprints of a person (cached; confirmed samples first, then the heaviest, capped)."""
        return self._clips(pid)[0]

    def _clips(self, pid: str) -> tuple[dict[str, np.ndarray] | None, np.ndarray | None]:
        """(clip matrix, per-clip penalty: AUTO_DISCOUNT for auto-learned clips)."""
        samples = self.people.get(pid, {}).get("samples", [])
        sig = tuple((s["source"], len(s.get("clips") or ()), trusted(s)) for s in samples)
        hit = self._matrix.get(pid)
        if hit and hit[0] == sig:
            return hit[1], hit[2]
        clips: list[Clip] = []
        auto: list[bool] = []
        for s in sorted(samples, key=lambda s: (not trusted(s), -float(s.get("weight", 1.0)))):
            got = s.get("clips") or ([pack(s["vector"])] if s.get("vector") else [])
            clips += got
            auto += [not trusted(s)] * len(got)
        m = clip_matrix(clips[:MAX_PERSON_CLIPS])
        auto = auto[:MAX_PERSON_CLIPS]
        # only relative to what the user confirmed: a voice nobody confirmed keeps its plain scores
        pen = np.where(np.asarray(auto, dtype=bool), AUTO_DISCOUNT, 0.0).astype(np.float32) \
            if m is not None and not all(auto) else None
        self._matrix[pid] = (sig, m, pen)
        return m, pen

    def negative_matrix(self, pid: str) -> dict[str, np.ndarray] | None:
        negs = self.people.get(pid, {}).get("negatives") or []
        sig = tuple((n["source"], len(n.get("clips") or ())) for n in negs)
        hit = self._negmatrix.get(pid)
        if hit and hit[0] == sig:
            return hit[1]
        clips: list[Clip] = []
        for n in negs:
            clips += n.get("clips") or ([pack(n["vector"])] if n.get("vector") else [])
        m = clip_matrix(clips)
        self._negmatrix[pid] = (sig, m)
        return m

    def ranked(self, query: dict) -> list[tuple[float, str]]:
        """[(score, person)] best first, over everyone with a voiceprint. No side effects."""
        q = query_matrix(query)
        return sorted(((self.person_score(q, pid, query), pid) for pid in self.people if self.people[pid]["samples"]),
                      reverse=True)

    def person_score(self, query: dict | dict[str, np.ndarray], pid: str, raw: dict | None = None) -> float:
        """query: {"vector", "clips"?} (or its query_matrix, with the dict as `raw`) -> similarity to a
        person through their nearest clips; VETOED if it is closer to what the user said they are not."""
        ref, pen = self._clips(pid)
        if ref is None:
            return -1.0
        if raw is None:
            raw, q = query, query_matrix(query)
        else:
            q = query
        cen = self.centroid(pid)
        pos = max(knn_score(q, ref, penalty=pen), score(raw["vector"], cen) if cen else -1.0)
        if self.rejected(q, pid, pos):
            return min(pos, VETOED)
        return pos

    def rejected(self, q: dict[str, np.ndarray], pid: str, pos: float) -> bool:
        """Is a voice (clip matrix) at least as close to this person's negatives as to the person?"""
        neg = self.negative_matrix(pid)
        return neg is not None and knn_score(q, neg) > pos - NEGATIVE_MARGIN

    def similarity(self, a: str, b: str) -> float:
        """Symmetric person-to-person similarity (cached per pair while both voices' clips stay the same)."""
        ma, mb = self.matrix(a), self.matrix(b)
        if ma is None or mb is None:
            return -1.0
        ca, cb = self.centroid(a), self.centroid(b)
        key = (a, b) if a <= b else (b, a)
        parts = (ma, ca, mb, cb) if a <= b else (mb, cb, ma, ca)
        hit = self._similar.get(key)
        # the cached matrices/centroids are replaced (never mutated) when samples change; holding them keeps
        # their identity unique, so `is` tells an unchanged pair from a changed one
        if hit and all(x is y for x, y in zip(hit[0], parts)):
            return hit[1]
        sim = max((knn_score(ma, mb) + knn_score(mb, ma)) / 2, score(ca, cb) if ca and cb else -1.0)
        self._similar[key] = (parts, sim)
        return sim

    def mergeable(self, src: str, dst: str) -> bool:
        if src == dst or src == OWNER_ID or src not in self.people or dst not in self.people:
            return False
        a, b = self.people[src], self.people[dst]
        if dst in a.get("not", []) or src in b.get("not", []):
            return False
        names = {x.get("name").casefold() for x in (a, b) if x.get("name")}
        if len(names) > 1:  # never fold two differently-named people together automatically
            return False
        for x, y in ((src, dst), (dst, src)):  # one sounds like what the user said the other is not
            mx = self.matrix(x)
            if mx is not None and self.people[y].get("negatives") and self.rejected(mx, y, self.similarity(x, y)):
                return False
        return True

    def decide(self, scored: list[tuple[float, str]]) -> Match | None:
        """The match rule on ranked() scores, read-only: best person above MATCH_THRESHOLD, with a clear
        margin over a runner-up that is itself above it."""
        if not scored or scored[0][0] < MATCH_THRESHOLD:
            return None
        best, pid = scored[0]
        if len(scored) > 1 and scored[1][0] >= MATCH_THRESHOLD and best - scored[1][0] < MATCH_MARGIN:
            return None
        return Match(pid, round(best, 3), best >= LEARN_THRESHOLD)

    def match(self, query: dict | Vector) -> Match | None:
        """Best person for a voice; near-identical candidates are merged instead of blocking each other."""
        if "vector" not in query:  # a bare Vector
            query = {"vector": query}
        while True:
            scored = self.ranked(query)
            if len(scored) > 1 and scored[0][0] >= MATCH_THRESHOLD and scored[1][0] >= MATCH_THRESHOLD:
                pid, other = scored[0][1], scored[1][1]
                # Two strong candidates that are really one person (a duplicate made earlier): unite them.
                dst, src = (pid, other) if (self.name(pid) or not self.name(other)) else (other, pid)
                if self.mergeable(src, dst) and self.similarity(src, dst) >= MERGE_THRESHOLD:
                    self.merge(src, dst)
                    self.merged.append((src, dst))
                    continue
            return self.decide(scored)

    # ---- mutations
    def new_person(self, name: str | None = None) -> str:
        pid = f"voice-{self.next_id:04d}"
        self.next_id += 1
        self.people[pid] = {"name": name, "owner": False, "samples": []}
        return pid

    def add_sample(self, pid: str, source: str, vector: Vector, weight: float, clips: list[Clip] | None = None,
                   confirmed: bool = False) -> None:
        self.remove_sample(source)
        sample = {"source": source, "vector": vector, "weight": float(weight), "confirmed": confirmed}
        if clips:
            sample["clips"] = clips
        self.people[pid]["samples"].append(sample)
        if confirmed:  # the user changed their mind: "this is X" overrides an earlier "not X"
            self.drop_negative(pid, source)

    def remove_sample(self, source: str) -> None:
        for p in self.people.values():
            p["samples"] = [s for s in p["samples"] if s["source"] != source]

    def add_negative(self, pid: str, source: str, vector: Vector | None, clips: list[Clip] | None) -> None:
        """The user said this voice (a meeting speaker or voice note) is not `pid`. Newest MAX_NEGATIVES kept."""
        if pid not in self.people or not (clips or vector):
            return
        entry = {"source": source, "vector": vector, "clips": list(clips or []), "added": round(time.time())}
        negs = [n for n in self.people[pid].get("negatives", []) if n["source"] != source] + [entry]
        self.people[pid]["negatives"] = negs[-MAX_NEGATIVES:]
        self._negmatrix.pop(pid, None)

    def drop_negative(self, pid: str, source: str) -> None:
        p = self.people.get(pid, {})
        if any(n["source"] == source for n in p.get("negatives", [])):
            p["negatives"] = [n for n in p["negatives"] if n["source"] != source]
            self._negmatrix.pop(pid, None)

    def clean(self, pid: str) -> list[dict]:
        """After a correction: drop auto-learned samples of `pid` that sound more like its negatives than
        like it. A sample is removed when it is closer to the negatives than to (a) what the user confirmed
        and (b) the rest of the voiceprint that is not itself suspect (other meetings only). (b) keeps one
        mistaken "not me" from stripping the owner: meeting samples resemble each other more than the
        phone voice notes. Returns the removed samples (also appended to self.cleaned and logged)."""
        p = self.people.get(pid)
        neg = self.negative_matrix(pid)
        if p is None or neg is None:
            return []

        def clips_of(samples) -> dict[str, np.ndarray] | None:
            return clip_matrix([c for x in samples for c in (x.get("clips") or [pack(x["vector"])])][:MAX_PERSON_CLIPS])

        confirmed = clips_of([x for x in p["samples"] if trusted(x)])
        auto = [x for x in p["samples"] if not trusted(x)]

        def others(x: dict, pool: list[dict]) -> dict[str, np.ndarray] | None:
            return clips_of([o for o in pool if meeting_of(o["source"]) != meeting_of(x["source"])])

        near_neg = {x["source"]: knn_score(query_matrix(x), neg) for x in auto}
        suspects = []
        for x in auto:  # (a) closer to the negatives than to what the user confirmed (or, if nothing is, the rest)
            ref = confirmed if confirmed is not None else others(x, p["samples"])
            if ref is not None and near_neg[x["source"]] > knn_score(query_matrix(x), ref) + CLEAN_MARGIN:
                suspects.append(x)
        sus = {x["source"] for x in suspects}
        removed = []
        for x in suspects:  # (b) ...and than to the unsuspected rest; nothing unsuspected left: can't tell, keep
            rest = others(x, [o for o in auto if o["source"] not in sus])
            if rest is not None and near_neg[x["source"]] > knn_score(query_matrix(x), rest) + CLEAN_MARGIN:
                removed.append(x)
        if removed:
            gone = {x["source"] for x in removed}
            p["samples"] = [x for x in p["samples"] if x["source"] not in gone]
            self._matrix.pop(pid, None)
            for x in removed:
                log.info("voice %s: removed auto-learned sample %s (closer to the voices the user said are not them)",
                         pid, x["source"])
            self.cleaned += [{"person": pid, "source": x["source"]} for x in removed]
        return removed

    def merge(self, src: str, dst: str) -> None:
        """Fold person src into dst (samples, constraints, aliases); src disappears."""
        if src == dst or src == OWNER_ID or src not in self.people:
            return
        a, b = self.people[src], self.people[dst]
        b["samples"].extend(a["samples"])
        own = {s["source"] for s in b["samples"]}
        negs = [n for n in b.get("negatives", []) + a.get("negatives", []) if n["source"] not in own]
        if negs:
            b["negatives"] = negs[-MAX_NEGATIVES:]
        else:
            b.pop("negatives", None)
        self._negmatrix.pop(dst, None)
        self._negmatrix.pop(src, None)
        b["not"] = sorted((set(b.get("not", [])) | set(a.get("not", []))) - {dst, src})
        b["aliases"] = sorted(set(b.get("aliases", [])) | set(a.get("aliases", [])) | ({a["name"]} if a.get("name") else set()))
        for p in self.people.values():  # constraints that pointed at src now point at dst
            if src in p.get("not", []):
                p["not"] = sorted((set(p["not"]) - {src}) | {dst})
        del self.people[src]
        self.redirects[src] = dst
        self._matrix.pop(src, None)
        self._matrix.pop(dst, None)

    def split(self, source: str) -> str:
        """Move one sample out into a new anonymous person that must never be merged back."""
        old = next(pid for pid, p in self.people.items() if any(s["source"] == source for s in p["samples"]))
        sample = next(s for s in self.people[old]["samples"] if s["source"] == source)
        self.remove_sample(source)
        new = self.new_person()
        self.people[new]["samples"].append({**sample, "confirmed": True})
        self.people[new]["not"] = [old]
        self.people[old]["not"] = sorted(set(self.people[old].get("not", [])) | {new})
        self.add_negative(old, source, sample.get("vector"), sample.get("clips"))
        self.clean(old)
        return new

    def prune(self, referenced: set[str]) -> None:
        """Drop anonymous people with no samples that no meeting refers to."""
        for pid in [p for p, d in self.people.items()
                    if p != OWNER_ID and not d.get("name") and not d["samples"] and p not in referenced]:
            del self.people[pid]


def assign_speakers(bank: VoiceBank, job_id: str, speakers: dict[int, dict], owner: int | None = None) -> dict[int, dict]:
    """Link each meeting speaker to a person (existing or a new anonymous voice).

    owner: the speaker known to be the owner (his own microphone's channel); nobody else of this meeting is him
    then. His voiceprint learns from it only when the voice matches, as anyone's does: someone may sit next to him.

    Returns {speaker: {"person", "score", "vector", "seconds"}}.
    """
    out = {}
    for n, info in sorted(speakers.items()):
        source = f"meeting:{job_id}:{n}"
        m = bank.match(info)
        if owner is not None and n != owner and m is not None and m.person == OWNER_ID:
            m = bank.decide([x for x in bank.ranked(info) if x[1] != OWNER_ID])
        if n == owner:
            pid, sc = OWNER_ID, (m.score if m is not None and m.person == OWNER_ID else None)
            if sc is not None and m.learn:
                bank.add_sample(pid, source, info["vector"], info["seconds"], info.get("clips"))
        elif m is None:
            pid, sc = bank.new_person(), None
            bank.add_sample(pid, source, info["vector"], info["seconds"], info.get("clips"))
        else:
            pid, sc = m.person, m.score
            if m.learn:
                bank.add_sample(pid, source, info["vector"], info["seconds"], info.get("clips"))
        out[n] = {"person": pid, "score": sc, "vector": info["vector"], "clips": info.get("clips", []),
                  "seconds": info["seconds"]}
    bank.save()
    return out


def consistent_majority(vectors: list[Vector], threshold: float = OWNER_CONSISTENCY) -> list[int]:
    if len(vectors) < 3:
        return list(range(len(vectors)))
    keep = []
    for i, v in enumerate(vectors):
        others = [score(v, w) for j, w in enumerate(vectors) if j != i]
        if float(np.median(others)) >= threshold:
            keep.append(i)
    return keep


def refresh_owner(bank: VoiceBank, notes_dir: Path, cache_path: Path, embedders: dict[str, Embedder],
                  loader: Callable[[Path], np.ndarray] | None = None) -> int:
    """(Re)build the owner's voiceprint from Telegram voice notes; returns how many notes it uses."""
    if not notes_dir.is_dir() or not embedders:
        return 0
    loader = loader or (lambda p: load_audio(p, 0, 120))
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    models = sorted(embedders)
    changed = False
    for p in sorted(notes_dir.iterdir()):
        if p.suffix.lower() not in (".ogg", ".oga", ".opus"):
            continue
        entry = cache.get(p.name, "missing")
        if entry is None or (isinstance(entry, dict) and sorted(entry["vector"]) == models):
            continue
        try:
            audio = loader(p)
        except Exception as exc:  # noqa: BLE001 - not cached: retried on the next refresh
            log.warning("cannot read voice note %s: %s", p.name, exc)
            continue
        secs = len(audio) / SR
        if secs < MIN_NOTE_S:
            cache[p.name] = None
        else:
            vecs, weights = clip_set(audio, [(0.0, secs)], embedders, limit=MAX_CLIPS_PER_SPEAKER)
            cache[p.name] = {"vector": mean_vector(vecs, weights), "clips": [pack(v) for v in vecs], "seconds": round(secs, 1)}
        changed = True
    if changed:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache))
    usable = [(k, v) for k, v in sorted(cache.items()) if v]
    if not usable:  # nothing readable right now: keep whatever voiceprint we have
        return len([x for x in bank.people[OWNER_ID]["samples"] if x["source"].startswith("telegram:")])
    keep = consistent_majority([v["vector"] for _, v in usable])
    owner = bank.people[OWNER_ID]
    rejected = {n["source"] for n in owner.get("negatives", [])}  # notes the user said are not them
    wanted = {f"telegram:{usable[i][0]}": usable[i][1] for i in keep if f"telegram:{usable[i][0]}" not in rejected}
    current = {s["source"] for s in owner["samples"] if s["source"].startswith("telegram:")}
    if changed or set(wanted) != current:  # re-embedded notes replace their old vectors too
        owner["samples"] = [s for s in owner["samples"] if not s["source"].startswith("telegram:")]
        owner["samples"] += [{"source": k, "vector": v["vector"], "clips": v.get("clips", []), "weight": v["seconds"],
                              "confirmed": True} for k, v in wanted.items()]
        bank.save()
    return len(wanted)


def consolidate(bank: VoiceBank) -> list[tuple[str, str]]:
    """Merge anonymous voices that are the same person (as each other, or as someone known).

    Respects "not" constraints (people the user split apart, or who spoke in the same meeting)
    and never merges two named people. Returns (src, dst) pairs.
    """
    merges = []
    changed = True
    while changed:
        changed = False
        anon = sorted((p for p, d in bank.people.items() if not d.get("name") and d["samples"]),
                      key=lambda p: -len(bank.people[p]["samples"]))
        for pid in anon:
            best = max(((bank.similarity(pid, o), o) for o in bank.people
                        if o != pid and bank.people[o]["samples"] and bank.mergeable(pid, o)), default=(-1.0, None))
            if best[1] and best[0] >= MERGE_THRESHOLD:
                bank.merge(pid, best[1])
                merges.append((pid, best[1]))
                changed = True
                break
    if merges:
        bank.save()
    return merges
