# SPDX-License-Identifier: AGPL-3.0-only
"""Evaluate Scribe diarization thresholds and our within-meeting speaker merge on real recordings.

Runs inside the server image on the deploy host (models, data and vault mounted read-only; the voice bank
is loaded but never saved). Results are written to OUT (default /out), see diarization_eval.md.

    docker run --rm -m 3g --cpus 4 --env-file "$SUSLIK_MEETINGS_ENV_FILE" \\
      -v "$SUSLIK_MEETINGS_HOME/data:/data:ro" -v "$SUSLIK_MEETINGS_HOME/models:/models:ro" \\
      -v "$SUSLIK_MEETINGS_VAULT_MEETINGS_DIR:/vault/Real Meetings:ro" \\
      -v /tmp/diar:/out -v /tmp/diar/code:/work:ro -w /work --entrypoint python suslik-meetings:latest \\
      tools/diarization_eval.py <command> ...

Commands:
  fetch JOB... --threshold 0.10   transcribe with that Scribe diarization threshold (costs credits;
                                  cached in OUT/<job>/th<T>.json, never fetched twice)
  calibrate                       same-voice vs different-voice similarity from stored clips of every meeting
  eval JOB... [--threshold 0.10]  speakers / seconds / similarities / merges / sample lines per variant
  merges JOB...                   only re-run the merge decision on cached voiceprints (fast)
  mixtures JOB...                 is any speaker two voices? best 2-way split of its clips (cached voiceprints)
  sweep                           the merge on every processed meeting's default speakers (stored clips):
                                  what would be merged, with the summarizer's view of those speakers
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import scribe, voices  # noqa: E402
from app.transcript import build_turns, hms, speaker_ids  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/data"))
OUT = Path(os.environ.get("EVAL_OUT", "/out"))
MODELS = Path(os.environ.get("VOICE_MODEL_DIR", "/models"))


def job_dir(job: str) -> Path:
    return DATA / "jobs" / job


def vault_audio(job: str) -> Path:
    placed = json.loads((job_dir(job) / "vault.json").read_text())
    return Path(placed["audio"])


def variant_path(job: str, threshold: float) -> Path:
    return OUT / job / f"th{threshold:.2f}.json"


def load_variant(job: str, name: str) -> dict | None:
    if name == "default":
        raw = json.loads((job_dir(job) / "scribe.json").read_text())
        raw.pop("speaker_merges", None)
        return raw
    p = variant_path(job, float(name))
    return json.loads(p.read_text()) if p.exists() else None


# --------------------------------------------------------------------------- fetch


def cmd_fetch(args) -> None:
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        sys.exit("ELEVENLABS_API_KEY is not set")
    total = 0.0
    for job in args.jobs:
        dest = variant_path(job, args.threshold)
        if dest.exists():
            print(f"{job}: cached {dest.name}")
            continue
        meta = json.loads((job_dir(job) / "meta.json").read_text())
        minutes = float(meta.get("duration_s") or 0) / 60
        print(f"{job}: transcribing {minutes:.1f} min at threshold {args.threshold}", flush=True)
        raw = scribe.transcribe(vault_audio(job), key, "scribe_v2", diarization_threshold=args.threshold)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(raw, ensure_ascii=False))
        total += minutes
    print(f"new Scribe audio: {total:.1f} min")


# --------------------------------------------------------------------------- calibrate


def cmd_calibrate(args) -> None:
    """Within one meeting: halves of one Scribe speaker (same voice) vs two Scribe speakers (mostly
    different voices; the high tail is where Scribe split one person)."""
    same: dict[int, list] = {}
    diff: dict[int, list] = {}
    for d in sorted((DATA / "jobs").iterdir()):
        p = d / "voices.json"
        if not p.exists():
            continue
        sp = {n: s["clips"] for n, s in json.loads(p.read_text()).get("speakers", {}).items() if s.get("clips")}
        for n, clips in sp.items():
            for h in (3, 4, 6):
                if len(clips) >= 2 * h:
                    same.setdefault(h, []).append(voices.meeting_similarity(clips[0:2 * h:2], clips[1:2 * h:2]))
        for a, b in itertools.combinations(sorted(sp), 2):
            for h in (3, 4, 6):
                if len(sp[a]) >= h and len(sp[b]) >= h:
                    diff.setdefault(h, []).append((voices.meeting_similarity(sp[a][:h], sp[b][:h]), d.name, a, b))
    rows = []
    for h in sorted(same):
        s = np.array(same[h])
        df = np.array([x[0] for x in diff[h]])
        row = {"clips_per_side": h, "same_n": len(s), "diff_n": len(df),
               "same_p5": round(float(np.percentile(s, 5)), 3), "same_median": round(float(np.median(s)), 3),
               "diff_median": round(float(np.median(df)), 3), "diff_p95": round(float(np.percentile(df, 95)), 3),
               "diff_p99": round(float(np.percentile(df, 99)), 3)}
        for t in (0.45, 0.50, 0.55, 0.60, 0.65):
            row[f"at{t:.2f}"] = {"same_recall": round(float((s >= t).mean()), 3), "diff_above": int((df >= t).sum())}
        rows.append(row)
        print(json.dumps(row))
    top = sorted(diff[3], reverse=True)[:20]
    print("highest different-speaker pairs (3 clips a side):")
    for sim, job, a, b in top:
        print(f"  {sim:.3f} {job} {a}-{b}")
    (OUT / "calibration.json").write_text(json.dumps({"rows": rows, "top_pairs": top}, indent=1))


# --------------------------------------------------------------------------- eval


def bank_without(job: str) -> voices.VoiceBank | None:
    path = DATA / "voices" / "bank.json"
    if not path.exists():
        return None
    bank = voices.VoiceBank(path)
    bank.path = Path("/nonexistent/never-saved.json")
    for p in bank.people.values():  # the meeting must not match its own earlier samples
        p["samples"] = [s for s in p["samples"] if not s["source"].startswith(f"meeting:{job}:")]
    return bank


def word_seconds(raw: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for w in raw.get("words") or []:
        if w.get("type") == "word" and w.get("speaker_id") is not None:
            out[w["speaker_id"]] = out.get(w["speaker_id"], 0.0) + float(w["end"]) - float(w["start"])
    return out


def samples_of(turns, n: int, k: int) -> list[str]:
    """A few of the speaker's longer turns, spread over the meeting."""
    own = [t for t in turns if t.speaker == n and len(t.text.split()) >= 4]
    if len(own) > k:
        own = [own[round(i * (len(own) - 1) / (k - 1))] for i in range(k)] if k > 1 else own[:1]
    return [f"[{hms(t.start)}] {t.text[:160]}" for t in own]


def vectors_for(job: str, name: str, raw: dict, audio_cache: dict) -> dict[int, dict]:
    cache = OUT / job / f"vec_{name}.json"
    if cache.exists():
        return {int(k): v for k, v in json.loads(cache.read_text()).items()}
    if "audio" not in audio_cache:
        audio_cache["audio"] = voices.load_audio(vault_audio(job))
    embedders = audio_cache.setdefault("embedders", voices.default_embedders(MODELS))
    vec = voices.speaker_vectors(audio_cache["audio"], build_turns(raw, apply_merges=False), embedders)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({str(k): v for k, v in vec.items()}))
    return vec


def describe(job: str, name: str, raw: dict, vec: dict[int, dict], bank, lines: int) -> dict:
    turns = build_turns(raw, apply_merges=False)
    ids = speaker_ids(raw, apply_merges=False)
    secs = word_seconds(raw)
    rows = []
    for n, sid in sorted(ids.items()):
        pid, sc = voices.known_voice(bank, vec[n]) if n in vec else (None, None)
        best = bank.ranked(vec[n])[0] if (bank is not None and n in vec and bank.ranked(vec[n])) else (None, None)
        rows.append({"speaker": n, "sid": sid, "seconds": round(secs.get(sid, 0.0), 1),
                     "words": sum(len(t.text.split()) for t in turns if t.speaker == n),
                     "clips": len(vec.get(n, {}).get("clips") or []),
                     "known": (bank.name(pid) or pid) if pid else None, "known_score": sc,
                     "best": (bank.name(best[1]) or best[1]) if best[1] else None,
                     "best_score": round(best[0], 3) if best[0] is not None else None,
                     "lines": samples_of(turns, n, lines)})
    sims = {f"{a}-{b}": round(voices.meeting_similarity(vec[a]["clips"], vec[b]["clips"]), 3)
            for a, b in itertools.combinations(sorted(vec), 2)}
    res = voices.merge_speakers(vec, bank, turns)
    mapping, decisions = res.mapping, res.merged
    final = {}
    for r in rows:
        dst = mapping.get(r["speaker"], r["speaker"])
        final[dst] = round(final.get(dst, 0.0) + r["seconds"], 1)
    return {"variant": name, "speakers": rows, "similarity": sims, "merges": decisions,
            "kept": res.kept, "after_merge": final}


def print_variant(job: str, res: dict) -> None:
    rows = res["speakers"]
    print(f"\n--- {job} [{res['variant']}] {len(rows)} speakers -> {len(res['after_merge'])} after merge")
    for r in rows:
        print(f"  S{r['speaker']} {r['sid']}: {r['seconds']:6.1f}s {r['words']:4d}w clips={r['clips']:2d} "
              f"known={r['known']}({r['known_score']}) best={r['best']}({r['best_score']})")
        for line in r["lines"]:
            print(f"      {line}")
    print("  similarity:", res["similarity"])
    for m in res["merges"]:
        print(f"  MERGE S{m['from']} -> S{m['into']} sim={m['similarity']} ({m['reason']}, {m.get('person')}, "
              f"exchanges={m['exchanges']}, overlap={m['overlap']})")
    for k in res["kept"]:
        print(f"  kept S{k['speaker']}: {k['reason']} (nearest S{k.get('nearest')}, sim={k.get('similarity')})")
    print("  after merge seconds:", res["after_merge"])


def cmd_eval(args) -> None:
    for job in args.jobs:
        bank = bank_without(job)
        audio_cache: dict = {}
        out = {}
        for name in ["default"] + [f"{t:.2f}" for t in args.threshold]:
            raw = load_variant(job, name)
            if raw is None:
                print(f"{job}: no {name} transcript (run fetch)")
                continue
            vec = vectors_for(job, name, raw, audio_cache)
            out[name] = describe(job, name, raw, vec, bank, args.lines)
            print_variant(job, out[name])
        (OUT / job / "eval.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_merges(args) -> None:
    """Merge decisions only, from cached voiceprints (to try thresholds without re-embedding)."""
    for job in args.jobs:
        bank = bank_without(job)
        for p in sorted((OUT / job).glob("vec_*.json")):
            vec = {int(k): v for k, v in json.loads(p.read_text()).items()}
            name = p.stem[4:]
            turns = build_turns(load_variant(job, name), apply_merges=False)
            res = voices.merge_speakers(vec, bank, turns)
            mapping, decisions = res.mapping, res.merged
            print(job, p.stem, f"{len(vec)} -> {len(vec) - len(mapping)}",
                  [(d["from"], d["into"], d["similarity"], d["reason"]) for d in decisions])


def best_split(clips: list) -> tuple[float, list[int]]:
    """Best 2-way partition of a speaker's clips (exhaustive, <= 12 clips, each side >= 2 clips):
    (mean within-side similarity - between-side similarity, clips on the smaller side)."""
    m = voices.clip_matrix(clips)
    sims = np.mean([m[k] @ m[k].T for k in m], axis=0)
    n = len(clips)
    best = (-1.0, [])
    for mask in range(1, 2 ** (n - 1)):
        a = [i for i in range(n) if mask >> i & 1]
        b = [i for i in range(n) if not mask >> i & 1]
        if len(a) < 2 or len(b) < 2:
            continue
        within = (sims[np.ix_(a, a)].sum() - len(a) + sims[np.ix_(b, b)].sum() - len(b)) / (len(a) * (len(a) - 1) + len(b) * (len(b) - 1))
        gap = float(within - sims[np.ix_(a, b)].mean())
        if gap > best[0]:
            best = (gap, a if len(a) <= len(b) else b)
    return best


def cmd_mixtures(args) -> None:
    for job in args.jobs:
        for p in sorted((OUT / job).glob("vec_*.json")):
            vec = {int(k): v for k, v in json.loads(p.read_text()).items()}
            for n, s in sorted(vec.items()):
                if len(s["clips"]) >= 6:
                    gap, side = best_split(s["clips"])
                    print(f"{job} {p.stem[4:]:8} S{n} clips={len(s['clips'])} split_gap={gap:.3f} smaller_side={len(side)}")


def cmd_sweep(args) -> None:
    base = voices.VoiceBank(DATA / "voices" / "bank.json")
    full = json.loads((DATA / "voices" / "bank.json").read_text())["people"]
    found = []
    jobs = sorted(d for d in (DATA / "jobs").iterdir() if (d / "voices.json").exists())
    for d in jobs:
        sp = {int(n): s for n, s in json.loads((d / "voices.json").read_text()).get("speakers", {}).items()
              if s.get("clips")}
        if len(sp) < 2:
            continue
        # the bank without this meeting's own samples (cheap: rebuild sample lists from the file)
        for pid, p in base.people.items():
            p["samples"] = [x for x in full.get(pid, {}).get("samples", []) if not x["source"].startswith(f"meeting:{d.name}:")]
        base._matrix.clear()
        turns = build_turns(json.loads((d / "scribe.json").read_text()), apply_merges=False)
        decisions = voices.merge_speakers(sp, base, turns).merged
        if not decisions:
            continue
        summary = json.loads((d / "summary.json").read_text()) if (d / "summary.json").exists() else {}
        roles = {x.get("speaker"): f"{x.get('name') or ''}: {x.get('role', '')[:110]}" for x in summary.get("speakers", [])}
        print(f"== {d.name} {summary.get('title', '')[:60]} ({len(sp)} speakers with clips)")
        for m in decisions:
            print(f"  MERGE S{m['from']} -> S{m['into']} sim={m['similarity']} {m['reason']} {m.get('person')} "
                  f"exchanges={m['exchanges']} overlap={m['overlap']}")
            for n in (m["from"], m["into"]):
                print(f"     S{n} ({sp[n]['seconds']}s) {roles.get(n, '')}")
                for line in samples_of(turns, n, 2):
                    print(f"        {line}")
        found.append({"job": d.name, "decisions": decisions})
    print(f"{len(found)} of {len(jobs)} meetings would get merges")
    (OUT / "sweep.json").write_text(json.dumps(found, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("jobs", nargs="+")
    f.add_argument("--threshold", type=float, required=True)
    sub.add_parser("calibrate")
    e = sub.add_parser("eval")
    e.add_argument("jobs", nargs="+")
    e.add_argument("--threshold", type=float, action="append", default=[])
    e.add_argument("--lines", type=int, default=4)
    sub.add_parser("sweep")
    x = sub.add_parser("mixtures")
    x.add_argument("jobs", nargs="+")
    m = sub.add_parser("merges")
    m.add_argument("jobs", nargs="+")
    args = ap.parse_args()
    {"fetch": cmd_fetch, "calibrate": cmd_calibrate, "eval": cmd_eval, "merges": cmd_merges,
     "sweep": cmd_sweep, "mixtures": cmd_mixtures}[args.cmd](args)


if __name__ == "__main__":
    main()
