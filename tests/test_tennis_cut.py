# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")   # the tennis-cut skill's own dependency, not a dev requirement

spec = importlib.util.spec_from_file_location(
    "tennis_cut", Path(__file__).resolve().parents[1] / "openclaw" / "skills" / "tennis-cut" / "tennis_cut.py")
tc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tc)
RATE = 1000  # 1 sample per ms keeps the arithmetic readable


def audio(ms: int, pocks: dict[int, int]) -> np.ndarray:
    s = np.full(ms, 50, dtype=np.int16)          # quiet court noise, about -56 dBFS
    for at, amp in pocks.items():
        s[at] = amp
    return s


def test_a_loud_pock_is_a_hit_and_a_quiet_one_is_not():
    s = audio(10_000, {2_000: 20_000, 5_000: 3_000})   # -4 dBFS and -21 dBFS
    assert tc.detect_hits(s, RATE, -12, 1000) == [2000.0]
    assert tc.detect_hits(s, RATE, -25, 1000) == [2000.0, 5000.0]


def test_the_echo_of_one_hit_is_not_a_second_hit():
    s = audio(10_000, {2_000: 20_000, 2_400: 20_000, 3_100: 20_000})
    assert tc.detect_hits(s, RATE, -12, 1000) == [2000.0, 3100.0]


def test_clips_are_padded_clamped_and_overlaps_merge():
    assert tc.clips([300.0, 1_200.0, 5_000.0, 9_800.0], 500, 10_000) == [
        (0.0, 1_700.0), (4_500.0, 5_500.0), (9_300.0, 10_000.0)]




def test_google_photos_share_links_are_recognised():
    for url in ("https://photos.app.goo.gl/AbCdEf123", "https://photos.google.com/share/AF1Qip?key=x",
                "https://photos.google.com/u/1/share/AF1Qip/photo/AF1Qx?key=y"):
        assert tc.is_photos_link(url), url
    for url in ("https://photos.google.com/photo/AF1Qx", "https://example.com/v.mp4", "/tmp/v.mp4"):
        assert not tc.is_photos_link(url), url


def test_share_page_items_are_found_once_in_order_without_avatars():
    a = "https://lh3.googleusercontent.com/pw/" + "A" * 40
    b = "https://lh3.googleusercontent.com/pw/" + "B_-" * 15
    html = (f'<img src="https://lh3.googleusercontent.com/a/ACg8ocK{"x" * 30}=s64">'
            f'["{a}",1920,1080],["{b}=w400-h300"],["{a}=dv"]')
    assert tc.media_bases(html) == [a, b]


def test_a_sharp_pock_in_a_quiet_recording_is_a_hit():
    rate = 44100
    s = (np.random.default_rng(1).normal(0, 60, rate * 4)).astype(np.int16)   # about -55 dBFS hiss
    s[rate * 2] = 2_000                                                        # -24 dBFS click
    hits = tc.detect_onsets(s, rate)
    assert len(hits) == 1 and abs(hits[0] - 2000) < 10      # 5 ms frames
    assert tc.detect_hits(s, rate, -12, 1000) == []      # the old fixed rule misses it


def test_a_voice_getting_louder_is_not_a_hit():
    rate = 44100
    t = np.arange(rate * 3) / rate
    voice = (np.minimum(t, 1.5) / 1.5 * 6_000 * np.sin(2 * np.pi * 220 * t)).astype(np.int16)
    assert tc.detect_onsets(voice, rate) == []
