# SPDX-License-Identifier: AGPL-3.0-only
"""A voice's sample and a meeting speaker's sample: real audio every player decodes (OGG/Opus by default, AAC in MP4
with ?format=m4a for AVPlayer), Range answered, and two first asks at once (the app's waveform and its player) both
get the file."""
import asyncio
import json
import shutil
import subprocess
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import asking, speakers
from app.main import create_app

from helpers import TOKEN
from test_asking import meetings
from test_voices import fake_pdf

AUTH = {"Authorization": f"Bearer {TOKEN}"}
pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")


def real_builder(clips, dest):
    """Stands in for the clip stitching (the test meetings have no real audio): 3 s of tone, as build_voice encodes it."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=3", "-ac", "1",
                    "-c:a", "libopus", "-b:a", "32k", str(dest)], check=True)
    return Path(dest)


def probe(data: bytes, tmp_path: Path) -> dict:
    """What ffprobe reads in these bytes, after decoding every frame (a broken file fails here)."""
    f = tmp_path / "got.bin"
    f.write_bytes(data)
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(f), "-f", "null", "-"], check=True)
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration:stream=codec_name",
                          "-of", "json", str(f)], capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    return {"codec": j["streams"][0]["codec_name"], "format": j["format"]["format_name"], "duration": float(j["format"]["duration"])}


def app_for(tmp_path, builder=real_builder):
    s, store, bank, jobs = meetings(tmp_path)
    pid = speakers.load_voices(store.dir(jobs[0]))["speakers"][2]["person"]
    d = __import__("helpers").deps()
    d.bank, d.embedders, d.write_pdf, d.build_voice = bank, {"x": None}, fake_pdf, builder
    return create_app(s, d, start_worker=False), s, pid, jobs


@pytest.mark.parametrize("path", ["voice", "speaker"])
def test_sample_decodes_in_both_formats_with_range(tmp_path, path):
    app, s, pid, jobs = app_for(tmp_path)
    c = TestClient(app)
    url = f"/v1/voices/{pid}/sample" if path == "voice" else f"/v1/recordings/{jobs[0]}/speakers/2/sample"

    ogg = c.get(url, headers=AUTH)
    assert ogg.status_code == 200 and ogg.headers["content-type"] == "audio/ogg"
    assert probe(ogg.content, tmp_path)["codec"] == "opus"

    m4a = c.get(url + "?format=m4a", headers=AUTH)
    assert m4a.status_code == 200 and m4a.headers["content-type"] == "audio/mp4", m4a.text
    got = probe(m4a.content, tmp_path)
    assert got["codec"] == "aac" and "mp4" in got["format"] and 2.5 <= got["duration"] <= 3.5
    moov, mdat = m4a.content.find(b"moov"), m4a.content.find(b"mdat")
    assert 0 < moov < mdat, "the index first, so a player can start before the whole file is in"

    # Range, as a streaming player asks: the pieces put together are the file, and it decodes.
    n = len(m4a.content)
    head = c.get(url + "?format=m4a", headers={**AUTH, "Range": "bytes=0-999"})
    tail = c.get(url + "?format=m4a", headers={**AUTH, "Range": f"bytes=1000-{n - 1}"})
    assert head.status_code == tail.status_code == 206
    assert tail.headers["content-range"] == f"bytes 1000-{n - 1}/{n}"
    assert head.content + tail.content == m4a.content

    assert c.get(url + "?format=webm", headers=AUTH).status_code == 400
    assert not list((s.data_dir / "voices" / "samples").glob(".*")), "no temporary file left behind"


def test_two_first_asks_at_once_both_get_the_sample(tmp_path):
    """The app asks twice as the sheet opens (waveform and player) while the sample is still being built: both builds
    overlap (a barrier makes sure), each must finish into a file of its own."""
    both = threading.Barrier(2, timeout=10)

    def overlapping(clips, dest):
        both.wait()
        return real_builder(clips, dest)

    app, s, pid, jobs = app_for(tmp_path, overlapping)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await asyncio.gather(*(c.get(f"/v1/voices/{pid}/sample", headers=AUTH) for _ in range(2)))

    answers = asyncio.run(run())
    assert [a.status_code for a in answers] == [200, 200], [a.text[:200] for a in answers]
    for a in answers:
        assert probe(a.content, tmp_path)["codec"] == "opus"
    assert not list((s.data_dir / "voices" / "samples").glob(".*"))


def test_voice_m4a_is_aac_that_decodes(tmp_path):
    src = real_builder([], tmp_path / "s.ogg")
    out = asking.voice_m4a(src, tmp_path / "s.m4a")
    got = probe(out.read_bytes(), tmp_path)
    assert got["codec"] == "aac" and 2.5 <= got["duration"] <= 3.5


def test_a_failed_build_leaves_no_temporary_file_and_is_tried_again(tmp_path):
    calls = []

    def failing_once(clips, dest):
        calls.append(1)
        Path(dest).write_bytes(b"half")
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, "ffmpeg")
        return real_builder(clips, dest)

    app, s, pid, jobs = app_for(tmp_path, failing_once)
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get(f"/v1/voices/{pid}/sample", headers=AUTH).status_code == 500
    assert not [p for p in (s.data_dir / "voices" / "samples").iterdir()], "neither a half file nor a cached one"
    assert probe(c.get(f"/v1/voices/{pid}/sample", headers=AUTH).content, tmp_path)["codec"] == "opus"
