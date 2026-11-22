#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Cut a tennis video down to the moments around racket hits.

A hit is a sharp "pock": a 5 ms burst at least --jump dB (default 18) louder than the 0.3 s
before it and above --floor dBFS (default -30), at least --min-gap-ms (700) after the previous
hit. Voices and crowd noise rise gradually and are ignored; a quiet phone recording still works.
--db N switches to the original userbot's rule instead (any sample above N dBFS, 1 s apart),
which only suits loud recordings. Each hit keeps --pad-ms (500) of video either
side; clips that overlap merge into one, so a fast rally plays through instead of
repeating frames. The result is re-encoded (H.264/AAC) and shrunk to fit --max-mb so
Telegram accepts it.

    tennis_cut.py VIDEO|LINK [--out OUT.mp4] [--pad-ms 500] [--db -12] [--min-gap-ms 1000]
                             [--max-mb 49] [--dry-run]

VIDEO may also be a shared Google Photos link (photos.app.goo.gl/... or
photos.google.com/share/...): every video in it is downloaded in full and cut, one reel each.
This sidesteps the 20 MB limit on videos a Telegram bot can receive.

Prints one JSON object: hits, clips, input/output seconds, output path and size.
Ported from the standalone Telethon userbot (tc.py); same detection, ffmpeg instead of
moviepy/pydub.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
import sys
import tempfile
from pathlib import Path

import numpy as np

RATE = 44100
OUT_DIR = Path(os.environ.get("TENNIS_CUT_OUT", "/home/node/.openclaw/workspace/tennis-cut"))
MAX_DOWNLOAD = 4 << 30          # per video; the host keeps ~20 GB free
MAX_VIDEOS = 10
WORKERS = 4
VIDEO_WAIT_S = 300
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128 Safari/537.36"
PHOTOS_LINK = re.compile(r"^https://(photos\.app\.goo\.gl/|photos\.google\.com/(u/\d+/)?share/|goo\.gl/photos/)")
MEDIA = re.compile(r"https://lh3\.googleusercontent\.com/pw/[A-Za-z0-9_-]{20,}")


def is_photos_link(url: str) -> bool:
    return bool(PHOTOS_LINK.match(url))


def media_bases(html: str) -> list[str]:
    """The share page's items, first appearance first (avatars and logos are not under /pw/)."""
    seen: dict[str, None] = {}
    for m in MEDIA.finditer(html):
        seen.setdefault(m.group(0))
    return list(seen)


def _open(url: str, method: str = "GET", timeout: float = 60):
    return urllib.request.urlopen(urllib.request.Request(url, method=method, headers={"User-Agent": UA}),
                                  timeout=timeout)


def _open_video(url: str):
    """Google prepares a large original before the first byte (28 s for a 2 GB video): wait for it,
    and try twice, rather than treating the wait as not a video."""
    for attempt in range(2):
        try:
            return _open(url, timeout=VIDEO_WAIT_S)
        except TimeoutError:
            if attempt:
                raise


def photos_videos(link: str, into: Path) -> list[Path]:
    """Download every video in a shared Google Photos link (originals, via the item URL + '=dv')."""
    with _open(link) as r:
        html = r.read().decode("utf-8", "replace")
    into.mkdir(parents=True, exist_ok=True)
    got: list[Path] = []
    for base in media_bases(html):
        if len(got) >= MAX_VIDEOS:
            break
        try:
            r = _open_video(base + "=dv")
        except urllib.error.HTTPError:
            continue                    # a photo, or an item that will not download
        with r:
            if not (r.headers.get("Content-Type") or "").startswith("video/"):
                continue
            ext = {"video/quicktime": ".mov", "video/webm": ".webm"}.get(r.headers.get("Content-Type"), ".mp4")
            path = into / f"photos-{len(got) + 1}{ext}"
            size = 0
            with open(path, "wb") as f:
                while chunk := r.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise ValueError(f"a video in the link is over {MAX_DOWNLOAD >> 30} GB")
                    f.write(chunk)
        got.append(path)
    return got


def detect_hits(samples: np.ndarray, rate: int, db: float, min_gap_ms: float) -> list[float]:
    """Times (ms) of samples louder than `db` dBFS, keeping only the first of any run closer
    than `min_gap_ms` - the original userbot's rule."""
    level = 20 * np.log10(np.abs(samples.astype(np.float64)) / 32768 + 1e-6)
    times = np.flatnonzero(level > db) / rate * 1000
    hits: list[float] = []
    last = -min_gap_ms
    for t in times:
        if t - last >= min_gap_ms:
            hits.append(float(t))
            last = t
    return hits


def detect_onsets(samples: np.ndarray, rate: int, jump_db: float = 18, floor_db: float = -30,
                  min_gap_ms: float = 700) -> list[float]:
    """Times (ms) of sharp bursts: a 5 ms frame whose peak is `jump_db` above the RMS of the
    preceding 300 ms and above `floor_db` dBFS. On a real 11-minute session this found ~170 hits
    about 2 s apart (a rally's rhythm) where the fixed -12 dBFS rule found 15."""
    frame = max(1, int(rate * 0.005))
    n = len(samples) // frame
    if n < 2:
        return []
    fr = samples[: n * frame].astype(np.float64).reshape(n, frame) / 32768
    peak = 20 * np.log10(np.abs(fr).max(axis=1) + 1e-6)
    energy = np.concatenate([[0.0], np.cumsum((fr ** 2).mean(axis=1))])
    k = 60                                      # 60 x 5 ms = 300 ms of background
    i = np.arange(n)
    lo = np.maximum(0, i - k)
    span = np.maximum(1, i - lo)
    bg = np.sqrt((energy[i] - energy[lo]) / span)
    jump = peak - 20 * np.log10(bg + 1e-6)
    jump[0] = 0
    hits: list[float] = []
    last = -min_gap_ms
    for j in np.flatnonzero((jump > jump_db) & (peak > floor_db)):
        t = j * frame / rate * 1000
        if t - last >= min_gap_ms:
            hits.append(float(t))
            last = t
    return hits


def clips(hits: list[float], pad_ms: float, duration_ms: float) -> list[tuple[float, float]]:
    """±pad_ms around each hit, clamped to the video, overlapping clips merged."""
    out: list[list[float]] = []
    for t in hits:
        a, b = max(0.0, t - pad_ms), min(duration_ms, t + pad_ms)
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def probe_duration(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def has_audio(path: str) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                          "stream=index", "-of", "csv=p=0", path], capture_output=True, text=True)
    return bool(out.stdout.strip())


def read_audio(path: str) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(RATE),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.int16)


def encode(src: str, segs: list[tuple[float, float]], out: str, crf: int, height: int | None) -> None:
    """Encode each clip on its own (seek straight to it, a few at a time), then join the pieces
    without re-encoding. One filter graph with a trim per clip pushed the whole video through
    every branch: 170 clips of an 11-minute 1080p video took over 10 minutes."""
    from concurrent.futures import ThreadPoolExecutor

    scale = ["-vf", f"scale=-2:'min({height},ih)'"] if height else []
    with tempfile.TemporaryDirectory(dir=Path(out).parent) as tmp:
        def one(item: tuple[int, tuple[float, float]]) -> str:
            i, (a, b) = item
            part = os.path.join(tmp, f"{i:05d}.ts")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{a / 1000:.3f}", "-i", src,
                            "-t", f"{(b - a) / 1000:.3f}", *scale, "-c:v", "libx264", "-preset", "veryfast",
                            "-crf", str(crf), "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "128k",
                            "-ar", "48000", "-ac", "2", "-f", "mpegts", part], check=True)
            return part
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            parts = list(pool.map(one, enumerate(segs)))
        listing = os.path.join(tmp, "parts.txt")
        with open(listing, "w") as f:
            f.writelines(f"file '{x}'\n" for x in parts)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", listing,
                        "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out], check=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("video")
    p.add_argument("--out")
    p.add_argument("--pad-ms", type=int, default=500, help="video kept either side of a hit (100-5000)")
    p.add_argument("--jump", type=float, default=18, help="how much louder than the moment before a hit must be, dB (lower = more sensitive)")
    p.add_argument("--floor", type=float, default=-30, help="quietest a hit may be, dBFS (lower = catches distant hits)")
    p.add_argument("--db", type=float, help="use the original rule instead: any sample above this dBFS (e.g. -12)")
    p.add_argument("--min-gap-ms", type=int, help="shortest time between two hits (default 700; 1000 with --db)")
    p.add_argument("--max-mb", type=float, default=49, help="shrink the result to fit (Telegram bot upload limit)")
    p.add_argument("--dry-run", action="store_true", help="only count hits")
    a = p.parse_args(argv)
    if not 100 <= a.pad_ms <= 5000:
        p.error("--pad-ms must be between 100 and 5000")
    if is_photos_link(a.video):
        with tempfile.TemporaryDirectory(dir=OUT_DIR.parent if OUT_DIR.parent.is_dir() else None) as tmp:
            try:
                videos = photos_videos(a.video, Path(tmp))
            except (OSError, ValueError) as e:
                print(json.dumps({"hits": 0, "error": f"could not download from the link: {e}"}))
                return 3
            if not videos:
                print(json.dumps({"hits": 0, "error": "no video found in the link - is it shared "
                                                      "(link sharing on) and does it contain a video?"}))
                return 3
            rc = 0
            for i, v in enumerate(videos, 1):
                out = a.out if a.out and len(videos) == 1 else None
                rc = max(rc, cut_one(str(v), a, out, name=f"photos-{i}"))
            return rc
    if not Path(a.video).is_file():
        p.error(f"no such file: {a.video}")
    return cut_one(a.video, a, a.out)


def cut_one(video: str, a, out: str | None, name: str | None = None) -> int:
    duration = probe_duration(video)
    if not has_audio(video):
        print(json.dumps({"hits": 0, "error": "the video has no sound track, so hits cannot be heard"}))
        return 2
    audio = read_audio(video)
    if a.db is not None:
        hits = detect_hits(audio, RATE, a.db, a.min_gap_ms or 1000)
        settings = {"db": a.db}
    else:
        hits = detect_onsets(audio, RATE, a.jump, a.floor, a.min_gap_ms or 700)
        settings = {"jump": a.jump, "floor": a.floor}
    segs = clips(hits, a.pad_ms, duration * 1000)
    report = {"hits": len(hits), "clips": len(segs), "input_s": round(duration, 1),
              "output_s": round(sum(b - a_ for a_, b in segs) / 1000, 1), "pad_ms": a.pad_ms, **settings}
    if a.dry_run or not segs:
        print(json.dumps(report))
        return 0 if segs or a.dry_run else 1

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = out or str(OUT_DIR / f"{name or Path(video).stem}-highlights.mp4")
    for crf, height in ((23, None), (28, 1080), (30, 720), (32, 480)):
        encode(video, segs, out, crf, height)
        size_mb = os.path.getsize(out) / 1e6
        if size_mb <= a.max_mb:
            break
    report.update(out=out, size_mb=round(size_mb, 1), fits=size_mb <= a.max_mb)
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
