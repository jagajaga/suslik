# SPDX-License-Identifier: AGPL-3.0-only
"""Who spoke in a call recording whose two sides are on separate channels.

The Mac's call recorder writes the owner's microphone on the left and the call's sound on the right, and says so in
the upload's metadata (`channels` "me,them"). Nothing is ever guessed from a file being stereo: without the key a
recording is an ordinary one.

Scribe hears both sides mixed and tells voices apart by ear. Here each of its words is given to the side it was
spoken on: the left is the owner (speaker id ME), the right keeps Scribe's speakers, so diarization only decides
among the voices of the other side. A word is on the left when the microphone holds more sound at that moment than
the room's noise and the echo of the right side explain (a call played on speakers comes back into the microphone,
quieter and a little later); else it is on the right.

When a side is silent (no permission for the call's sound, a microphone that was off) or the file is not stereo, there
is nothing to tell apart and the meeting is processed as any other.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

LAYOUT = "me,them"     # the only layout there is: left = the owner, right = everyone else on the call
ME_CHANNEL, THEM_CHANNEL = 0, 1
ME = "me"              # the owner's speaker id in scribe.json

RATE = 16000
FRAME = 320            # 20 ms
FRAME_S = FRAME / RATE
SOUND = 10 ** (-55 / 10)  # a frame louder than this (power, full scale = 1) holds sound
MIN_SOUND_S = 1.0      # a channel with less sound than this is silent
NOISE = 4.0            # this much over the quietest tenth of a channel (6 dB) is still its noise
ECHO_LAG_S = 0.4       # the echo of the right side arrives on the left within this long, its tail included
ECHO_MARGIN = 4.0      # and may be this much (6 dB) louder than usual
CLEAR = 4.0            # a word this much (6 dB) louder on one side than on the other is clearly that side's
NEAR_S = 10.0          # an unclear word goes with the nearest clear one of its Scribe speaker, this near
OWN_SHARE, OWN_S = 0.2, 3.0  # Scribe mixed the owner with a voice of the right: that voice said this much of it


def valid(value: str | None) -> str | None:
    """The layout an upload names, or None for one this server does not know (then: an ordinary recording)."""
    layout = ",".join(p.strip().lower() for p in (value or "").split(","))
    return layout if layout == LAYOUT else None


def levels(path: Path) -> np.ndarray | None:
    """[frames, 2]: the power of each channel in frames of 20 ms. None when the file is not stereo."""
    count = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60, check=True)
    if count.stdout.strip().strip(",") != "2":
        return None
    size = FRAME * 2 * 2 * 500  # 10 s of 16-bit stereo at a time: a long call is never in memory whole
    out = []
    with subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ar", str(RATE),
                           "-f", "s16le", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        while block := p.stdout.read(size):
            x = np.frombuffer(block[:len(block) // (FRAME * 4) * (FRAME * 4)], dtype="<i2").astype(np.float32) / 32768
            out.append((x.reshape(-1, FRAME, 2) ** 2).mean(axis=1))
    if p.returncode:
        raise subprocess.CalledProcessError(p.returncode, "ffmpeg")
    return np.concatenate(out) if out else np.zeros((0, 2), np.float32)


def silent(level: np.ndarray) -> list[str]:
    """The sides without sound."""
    return [side for side, i in ((ME, ME_CHANNEL), ("them", THEM_CHANNEL))
            if float((level[:, i] > SOUND).sum()) * FRAME_S < MIN_SOUND_S]


def speech(level: np.ndarray) -> np.ndarray:
    """[frames, 2]: what each side adds itself: its noise taken off, and the right side's echo off the left."""
    left, right = level[:, ME_CHANNEL], level[:, THEM_CHANNEL]
    them = np.maximum(right - NOISE * np.percentile(right, 10), 0)
    lag = int(ECHO_LAG_S / FRAME_S)
    heard = np.lib.stride_tricks.sliding_window_view(np.pad(right, (lag, 0)), lag + 1).max(axis=1)  # loudest just before
    playing = them > np.percentile(them[them > 0], 50) if (them > 0).any() else np.zeros(len(them), bool)
    gain = float(np.median(left[playing] / heard[playing])) if playing.any() else 0.0
    me = np.maximum(left - NOISE * np.percentile(left, 10) - ECHO_MARGIN * gain * heard, 0)
    return np.stack([me, them], axis=1)


def _words(raw: dict) -> list[int]:
    return [i for i, w in enumerate(raw.get("words") or [])
            if isinstance(w.get("text"), str) and w.get("type") not in ("audio_event", "spacing")
            and w.get("speaker_id") is not None]


def _sides(raw: dict, idx: list[int], sound: np.ndarray) -> list[bool]:
    """For each word: is it the left side's?"""
    words = raw["words"]
    total = np.concatenate([np.zeros((1, 2)), np.cumsum(sound, axis=0, dtype=np.float64)])
    start = np.array([float(words[i].get("start") or 0) for i in idx])
    end = np.array([float(words[i].get("end") or words[i].get("start") or 0) for i in idx])
    a = np.clip((start / FRAME_S).astype(int), 0, len(sound))
    b = np.clip(np.maximum(np.ceil(end / FRAME_S).astype(int), a + 1), 0, len(sound))
    me, them = (total[b] - total[a]).T
    left = me > them
    clear = np.maximum(me, them) > CLEAR * np.minimum(me, them)
    sid = np.array([str(words[i]["speaker_id"]) for i in idx])
    out = left.copy()
    for k in np.flatnonzero(~clear):
        same = np.flatnonzero(clear & (sid == sid[k]))
        if len(same):
            near = same[np.argmin(np.abs(start[same] - start[k]))]
            out[k] = left[near] if abs(start[near] - start[k]) <= NEAR_S else left[same].mean() > 0.5
    return out.tolist()


def split(raw: dict, level: np.ndarray) -> dict:
    """Scribe's payload with every word given to its side (see the module). The words themselves do not change."""
    idx = _words(raw)
    if not idx:
        return raw
    words = [dict(w) for w in raw["words"]]
    left = dict(zip(idx, _sides(raw, idx, speech(level))))

    def seconds(of: list[int]) -> float:
        return sum(max(float(words[i].get("end") or 0) - float(words[i].get("start") or 0), 0) for i in of)

    sids = list(dict.fromkeys(words[i]["speaker_id"] for i in idx))
    right = {s: [i for i in idx if words[i]["speaker_id"] == s and not left[i]] for s in sids}
    mostly_me = {s for s in sids if seconds(right[s]) * 2 < seconds([i for i in idx if words[i]["speaker_id"] == s])}
    # The owner's Scribe speaker also has words of the right: a voice Scribe did not tell from his (kept as a speaker
    # of its own), or a few strays (they go to whoever spoke nearest on the right).
    strays = {s for s in mostly_me if right[s] and not (
        seconds(right[s]) >= OWN_S
        and seconds(right[s]) >= OWN_SHARE * seconds([i for i in idx if words[i]["speaker_id"] == s]))}
    anchors = [i for s in sids if s not in strays for i in right[s]]
    for i in idx:
        s = words[i]["speaker_id"]
        if left[i]:
            words[i]["speaker_id"] = ME
        elif s in strays and anchors:
            at = float(words[i].get("start") or 0)
            near = min(anchors, key=lambda j: abs(float(raw["words"][j].get("start") or 0) - at))
            words[i]["speaker_id"] = raw["words"][near]["speaker_id"]
    return {**raw, "words": words}


def apply(raw: dict, path: Path) -> dict:
    """`raw` with its speakers taken from the channels of `path`; raw["channels"] says what was done, so a retry or
    a re-voice does it once: the layout, or "silent: …" / "not stereo" when the channels tell nothing."""
    level = levels(path)
    if level is None:
        return {**raw, "channels": "not stereo"}
    if quiet := silent(level):
        return {**raw, "channels": "silent: " + ", ".join(quiet)}
    return {**split(raw, level), "channels": LAYOUT}


def separated(raw: dict) -> bool:
    return raw.get("channels") == LAYOUT
