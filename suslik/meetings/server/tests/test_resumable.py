# SPDX-License-Identifier: AGPL-3.0-only
"""Resumable uploads (tus 1.0.0): cut-offs at random offsets, idempotency, concurrency, expiry, limits,
and the old single-POST endpoint next to it."""

import asyncio
import base64
import hashlib
import json
import random
import threading
import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app import resumable
from app.main import create_app

from helpers import TOKEN, settings

AUTH = {"Authorization": f"Bearer {TOKEN}"}
TUS = {**AUTH, "Tus-Resumable": "1.0.0"}
NAME = "Voice 261015_184102.m4a"


def client(tmp_path, **kw):
    s = settings(tmp_path, **kw)
    app = create_app(s, start_worker=False)
    return TestClient(app), s, app


def metadata(sha, name=NAME, recorded_at="2026-10-15T18:41:02-07:00"):
    pairs = {"sha256": sha, "filename": name, "recorded_at": recorded_at}
    return ",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in pairs.items())


def create(c, data, **kw):
    sha = hashlib.sha256(data).hexdigest()
    return c.post("/v1/uploads", headers={**TUS, "Upload-Length": str(len(data)),
                                          "Upload-Metadata": metadata(kw.pop("sha", sha), **kw)})


def patch(c, sha, offset, chunk):
    return c.patch(f"/v1/uploads/{sha}", content=chunk, headers={
        **TUS, "Upload-Offset": str(offset), "Content-Type": "application/offset+octet-stream"})


def head_offset(c, sha):
    r = c.head(f"/v1/uploads/{sha}", headers=TUS)
    assert r.status_code == 200, r.status_code
    return int(r.headers["Upload-Offset"])


def cut_patch(app, sha, offset, pieces):
    """A PATCH whose connection dies after `pieces` arrived (what Caddy forwards when the phone's link
    drops): raw ASGI, so the server sees a real http.disconnect mid-body."""
    msgs = [{"type": "http.request", "body": p, "more_body": True} for p in pieces] + [{"type": "http.disconnect"}]
    sent = []

    async def receive():
        return msgs.pop(0) if msgs else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    headers = [(b"authorization", f"Bearer {TOKEN}".encode()), (b"tus-resumable", b"1.0.0"),
               (b"upload-offset", str(offset).encode()), (b"content-type", b"application/offset+octet-stream"),
               (b"content-length", str(sum(len(p) for p in pieces) + 10_000_000).encode())]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PATCH", "scheme": "https",
             "path": f"/v1/uploads/{sha}", "raw_path": f"/v1/uploads/{sha}".encode(), "query_string": b"",
             "headers": headers, "client": ("1.2.3.4", 5), "server": ("test", 443), "root_path": ""}
    asyncio.run(app(scope, receive, send))
    return sent


def job_files(s):
    return [d for d in (s.data_dir / "jobs").iterdir()]


def test_full_upload_in_chunks_creates_the_job(tmp_path):
    c, s, _ = client(tmp_path)
    data = random.Random(1).randbytes(300_000)
    sha = hashlib.sha256(data).hexdigest()
    opts = c.options("/v1/uploads", headers=AUTH)
    assert opts.status_code == 204 and opts.headers["Tus-Version"] == "1.0.0"
    assert set(opts.headers["Tus-Extension"].split(",")) == {"creation", "expiration", "termination"}
    r = create(c, data)
    assert r.status_code == 201 and r.headers["Location"] == f"/v1/uploads/{sha}"
    assert r.headers["Upload-Offset"] == "0" and r.headers["Tus-Resumable"] == "1.0.0" and "Upload-Expires" in r.headers
    off = 0
    for size in (100_000, 100_000, 100_000):
        r = patch(c, sha, off, data[off:off + size])
        assert r.status_code == 204, r.text
        off = int(r.headers["Upload-Offset"])
    assert off == len(data)
    jid = r.headers["X-Recording-Id"]
    assert r.headers["X-Duplicate"] == "false"
    meta = json.loads((s.data_dir / "jobs" / jid / "meta.json").read_text())
    assert meta["sha256"] == sha and meta["filename"] == NAME and meta["recorded_at"] == "2026-10-15T18:41:02-07:00"
    assert meta["status"] == "queued" and meta["size"] == len(data)
    assert (s.data_dir / "jobs" / jid / "audio.m4a").read_bytes() == data
    assert not list((s.data_dir / "incoming").iterdir())
    # the answer to the last chunk got lost: HEAD and a repeated PATCH both say it is complete
    h = c.head(f"/v1/uploads/{sha}", headers=TUS)
    assert h.headers["Upload-Offset"] == str(len(data)) and h.headers["X-Recording-Id"] == jid
    again = patch(c, sha, 200_000, data[200_000:])
    assert again.status_code == 204 and again.headers["X-Recording-Id"] == jid
    assert c.get(f"/v1/recordings/sha/{sha}", headers=AUTH).json()["sha256"] == sha
    assert len(job_files(s)) == 1


@pytest.mark.parametrize("seed", range(6))
def test_cut_off_at_random_offsets_resumes_to_the_exact_file(tmp_path, seed):
    rnd = random.Random(seed)
    c, s, app = client(tmp_path)
    data = rnd.randbytes(rnd.randint(200_000, 900_000))
    sha = hashlib.sha256(data).hexdigest()
    assert create(c, data).status_code == 201
    cuts, off = 0, 0
    while off < len(data):
        chunk = data[off:off + rnd.choice((16_384, 65_536, 131_072, 262_144))]
        if rnd.random() < 0.5:  # the link drops somewhere inside this chunk (maybe before any byte)
            k = rnd.randint(0, len(chunk) - 1)
            pieces = [chunk[i:min(i + 7_000, k)] for i in range(0, k, 7_000)]
            cut_patch(app, sha, off, pieces)
            cuts += 1
            if rnd.random() < 0.3:  # the phone also lost track and re-creates the upload: same place
                r = create(c, data)
                assert r.status_code == 201 and int(r.headers["Upload-Offset"]) == off + k
            off = head_offset(c, sha)  # reconnect: ask where to continue
            continue
        r = patch(c, sha, off, chunk)
        assert r.status_code == 204, r.text
        off = int(r.headers["Upload-Offset"])
    assert cuts >= 2
    jid = r.headers["X-Recording-Id"]
    assert (s.data_dir / "jobs" / jid / "audio.m4a").read_bytes() == data
    assert not list((s.data_dir / "incoming").iterdir())


def test_cut_keeps_received_bytes_and_a_stale_patch_is_refused(tmp_path):
    c, s, app = client(tmp_path)
    data = random.Random(7).randbytes(50_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    cut_patch(app, sha, 0, [data[:12_345]])
    assert head_offset(c, sha) == 12_345
    stale = patch(c, sha, 0, data[:20_000])  # an old attempt still sending from the start
    assert stale.status_code == 409 and stale.headers["Upload-Offset"] == "12345"
    ahead = patch(c, sha, 20_000, data[20_000:30_000])  # never leaves a hole either
    assert ahead.status_code == 409
    assert patch(c, sha, 12_345, data[12_345:]).status_code == 204
    assert (s.data_dir / "jobs" / job_files(s)[0].name / "audio.m4a").read_bytes() == data


def test_upload_of_a_file_the_server_has_completes_at_once(tmp_path):
    c, s, _ = client(tmp_path)
    data = b"\x07" * 5000
    sha = hashlib.sha256(data).hexdigest()
    old = c.post("/v1/recordings", content=data, headers={**AUTH, "X-Filename": quote(NAME)})  # old app version
    assert old.status_code == 202
    r = create(c, data)
    assert r.status_code == 201 and r.headers["Upload-Offset"] == "5000" and r.headers["X-Duplicate"] == "true"
    assert r.headers["X-Recording-Id"] == old.json()["id"] and r.json()["duplicate"] is True
    assert not list((s.data_dir / "incoming").iterdir())
    # and the other way round: resumable first, then the old endpoint dedupes against it
    data2 = b"\x08" * 6000
    sha2 = hashlib.sha256(data2).hexdigest()
    create(c, data2)
    jid = patch(c, sha2, 0, data2).headers["X-Recording-Id"]
    legacy = c.post("/v1/recordings", content=b"", headers={**AUTH, "X-Filename": quote(NAME), "X-Content-SHA256": sha2})
    assert legacy.status_code == 200 and legacy.json()["id"] == jid
    assert len(job_files(s)) == 2


def test_create_is_idempotent_and_keeps_the_offset(tmp_path):
    c, s, _ = client(tmp_path)
    data = random.Random(3).randbytes(40_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    patch(c, sha, 0, data[:15_000])
    r = create(c, data)
    assert r.status_code == 201 and r.headers["Upload-Offset"] == "15000"
    # a different length under the same checksum cannot be that file: start over
    r = c.post("/v1/uploads", headers={**TUS, "Upload-Length": "39000", "Upload-Metadata": metadata(sha)})
    assert r.status_code == 201 and r.headers["Upload-Offset"] == "0"


def test_wrong_checksum_is_discarded_and_restarts(tmp_path):
    c, s, _ = client(tmp_path)
    data = random.Random(4).randbytes(30_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    corrupt = bytearray(data)
    corrupt[29_999] ^= 1
    patch(c, sha, 0, bytes(corrupt[:10_000]))
    r = patch(c, sha, 10_000, bytes(corrupt[10_000:]))
    assert r.status_code == 460
    assert c.head(f"/v1/uploads/{sha}", headers=TUS).status_code == 404
    assert not list((s.data_dir / "incoming").iterdir()) and not job_files(s)
    assert patch(c, sha, 0, data).status_code == 404  # must be created again
    create(c, data)
    assert patch(c, sha, 0, data).status_code == 204 and len(job_files(s)) == 1


def test_concurrent_attempts_for_one_file_never_corrupt_it(tmp_path):
    """Two (or four) uploaders of the same file race chunk by chunk; each appends only at the real offset."""
    inc = tmp_path / "incoming"
    store = resumable.Resumable(inc, cap=10**9)
    data = random.Random(5).randbytes(2_000_000)
    sha = hashlib.sha256(data).hexdigest()
    store.create(sha, len(data), NAME, None)
    registered, conflicts = [], []

    def register(path, info):
        registered.append(path.read_bytes())
        return ({"id": "job"}, True)

    def uploader(seed):
        rnd = random.Random(seed)
        while True:
            info = store.info(sha)
            if info is None:
                return
            off = info["offset"]
            chunk = data[off:off + rnd.choice((1_000, 33_333, 100_000))]
            time.sleep(rnd.random() / 1000)
            try:
                store.append(sha, off, chunk)
            except resumable.Conflict:
                conflicts.append(seed)
                continue
            except resumable.Gone:
                return
            store.take_complete(sha, register)

    threads = [threading.Thread(target=uploader, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert registered == [data]  # exactly once, byte-identical
    assert conflicts  # they really did collide
    assert not list(inc.glob("*.bin")) and not list(inc.glob("*.json"))


def test_concurrent_creates_share_one_partial(tmp_path):
    store = resumable.Resumable(tmp_path / "incoming", cap=10**9)
    sha = "a" * 64
    out = []
    threads = [threading.Thread(target=lambda: out.append(store.create(sha, 5000, NAME, None))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(out) == 8 and {o["offset"] for o in out} == {0} and len(list((tmp_path / "incoming").glob("*.bin"))) == 1


def test_stale_partials_expire(tmp_path):
    c, s, app = client(tmp_path)
    data = random.Random(6).randbytes(20_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    patch(c, sha, 0, data[:5_000])
    inc = s.data_dir / "incoming"
    legacy = inc / "7549b5b735a540da82bbb16d7c8cd2ae.part"  # left behind by the old endpoint
    legacy.write_bytes(b"x")
    fresh = inc / "fresh.part"
    fresh.write_bytes(b"x")
    old = time.time() - 49 * 3600
    import os
    os.utime(legacy, (old, old))
    partials = app.state.partials
    assert partials.cleanup() == [legacy.name]  # the old endpoint's leftover from two days ago
    assert partials.cleanup(time.time() + 47 * 3600) == []  # still within 48 h of the last chunk
    assert head_offset(c, sha) == 5_000 and fresh.exists()
    os.utime(fresh, (time.time(), time.time()))
    gone = partials.cleanup(time.time() + 49 * 3600)
    assert sha in gone and "fresh.part" in gone
    assert c.head(f"/v1/uploads/{sha}", headers=TUS).status_code == 404
    assert patch(c, sha, 5_000, data[5_000:]).status_code == 404
    expires = create(c, data).headers["Upload-Expires"]
    assert expires.endswith("GMT")


def test_space_for_partials_is_capped(tmp_path):
    c, s, _ = client(tmp_path, incoming_max_bytes=100_000)
    a = random.Random(8).randbytes(60_000)
    b = random.Random(9).randbytes(60_000)
    assert create(c, a).status_code == 201
    assert create(c, b).status_code == 507  # would not fit next to the first
    assert create(c, a).status_code == 201  # re-creating an existing one does not count twice
    sha = hashlib.sha256(a).hexdigest()
    assert patch(c, sha, 0, a).status_code == 204
    assert create(c, b).status_code == 201  # room again once the first finished
    big = c.post("/v1/uploads", headers={**TUS, "Upload-Length": str(5 * 1024**3), "Upload-Metadata": metadata("c" * 64)})
    assert big.status_code == 413


def test_bad_requests(tmp_path):
    c, s, _ = client(tmp_path)
    data = b"\x01" * 4000
    sha = hashlib.sha256(data).hexdigest()
    assert c.post("/v1/uploads", headers={"Upload-Length": "4000", "Upload-Metadata": metadata(sha)}).status_code == 401
    assert c.head(f"/v1/uploads/{sha}").status_code == 401
    assert c.post("/v1/uploads", headers={**TUS, "Upload-Metadata": metadata(sha)}).status_code == 400
    assert create(c, data, sha="xyz").status_code == 400
    assert create(c, data, name="notes.txt").status_code == 415
    assert create(c, b"\x01" * 100).status_code == 400
    assert c.post("/v1/uploads", headers={**TUS, "Upload-Length": "4000", "Upload-Metadata": "sha256 !!!"}).status_code == 400
    assert c.post("/v1/uploads", headers={**AUTH, "Tus-Resumable": "0.2.2", "Upload-Length": "4000",
                                          "Upload-Metadata": metadata(sha)}).status_code == 412
    create(c, data)
    wrong_type = c.patch(f"/v1/uploads/{sha}", content=data, headers={**TUS, "Upload-Offset": "0",
                                                                      "Content-Type": "application/octet-stream"})
    assert wrong_type.status_code == 415
    assert patch(c, sha, 0, data + b"extra").status_code == 400  # past Upload-Length
    assert c.head("/v1/uploads/not-a-sha", headers=TUS).status_code == 404
    assert c.delete(f"/v1/uploads/{sha}", headers=TUS).status_code == 204
    assert c.head(f"/v1/uploads/{sha}", headers=TUS).status_code == 404
    assert c.delete(f"/v1/uploads/{sha}", headers=TUS).status_code == 404


def test_metadata_parsing():
    md = resumable.parse_metadata("filename " + base64.b64encode("Встреча 1.m4a".encode()).decode() + ",flag,sha256 YWJj")
    assert md == {"filename": "Встреча 1.m4a", "flag": "", "sha256": "abc"}
    assert resumable.parse_metadata(None) == {}
    with pytest.raises(ValueError):
        resumable.parse_metadata("a b c")


def test_one_byte_short_is_not_complete(tmp_path):
    c, s, _ = client(tmp_path)
    data = random.Random(10).randbytes(10_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    r = patch(c, sha, 0, data[:-1])
    assert r.status_code == 204 and r.headers["Upload-Offset"] == "9999" and "X-Recording-Id" not in r.headers
    assert head_offset(c, sha) == 9999 and not job_files(s)
    r = patch(c, sha, 9999, data[-1:])
    assert r.status_code == 204 and r.headers["X-Recording-Id"]


def test_racing_chunks_at_one_offset_exactly_one_wins(tmp_path):
    """Deterministic interleaving: both attempts read the offset before either writes."""
    store = resumable.Resumable(tmp_path / "incoming", cap=10**9)
    data = random.Random(11).randbytes(100_000)
    sha = hashlib.sha256(data).hexdigest()
    store.create(sha, len(data), NAME, None)
    real_info = store.info

    def slow_info(s):
        out = real_info(s)
        time.sleep(0.05)
        return out

    store.info = slow_info
    barrier, results = threading.Barrier(2), []

    def attempt(n):
        barrier.wait()
        try:
            store.append(sha, 0, data[:n])
            results.append("ok")
        except resumable.Conflict as exc:
            results.append(exc.offset)

    threads = [threading.Thread(target=attempt, args=(n,)) for n in (30_000, 60_000)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(map(str, results)) in (["30000", "ok"], ["60000", "ok"])


def test_completion_registers_once_when_two_attempts_finish_together(tmp_path):
    store = resumable.Resumable(tmp_path / "incoming", cap=10**9)
    data = random.Random(12).randbytes(50_000)
    sha = hashlib.sha256(data).hexdigest()
    store.create(sha, len(data), NAME, None)
    store.append(sha, 0, data)
    barrier, registered, results = threading.Barrier(2), [], []

    def register(path, info):
        time.sleep(0.05)
        registered.append(path.read_bytes())
        return ({"id": "job"}, True)

    def finish():
        barrier.wait()
        try:
            results.append(store.take_complete(sha, register))
        except Exception as exc:  # noqa: BLE001
            results.append(exc)

    threads = [threading.Thread(target=finish) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert registered == [data] and sorted(map(str, results)) == sorted(["None", str(({"id": "job"}, True))])


# ---- streaming PATCH bodies: bytes count as they arrive -------------------------------------------------------

def asgi_request(app, method, sha, headers=(), receive=None):
    """One raw ASGI request (to run several at once in one event loop). Returns the sent messages."""
    sent = []

    async def no_body():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        sent.append(m)

    hdrs = [(b"authorization", f"Bearer {TOKEN}".encode()), (b"tus-resumable", b"1.0.0")] + list(headers)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "https",
             "path": f"/v1/uploads/{sha}", "raw_path": f"/v1/uploads/{sha}".encode(), "query_string": b"",
             "headers": hdrs, "client": ("1.2.3.4", 5), "server": ("test", 443), "root_path": ""}
    return app(scope, receive or no_body, send), sent


def status_and_headers(sent):
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}


class Feed:
    """The body of a PATCH that arrives piece by piece, whenever the test says so (a slow, stalling link)."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()

    def give(self, piece: bytes, more=True):
        self.q.put_nowait({"type": "http.request", "body": piece, "more_body": more})

    def drop(self):
        self.q.put_nowait({"type": "http.disconnect"})

    async def receive(self):
        return await self.q.get()


def patch_headers(offset, length):
    return [(b"upload-offset", str(offset).encode()), (b"content-type", b"application/offset+octet-stream"),
            (b"content-length", str(length).encode())]


async def head_async(app, sha):
    coro, sent = asgi_request(app, "HEAD", sha)
    await coro
    status, h = status_and_headers(sent)
    assert status == 200, status
    return int(h["upload-offset"])


async def until_offset(app, sha, want, timeout=3.0):
    """HEAD until the server says `want` (it must, while the PATCH that delivered those bytes is still open)."""
    t0, got = time.monotonic(), None
    while time.monotonic() - t0 < timeout:
        if (got := await head_async(app, sha)) == want:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"HEAD says {got}, the server has received {want}")


def test_bytes_count_while_the_patch_is_still_streaming_and_a_new_patch_takes_over(tmp_path):
    """The phone's link dies silently: its old PATCH hangs half-open on the server (no disconnect for minutes)
    while the phone reconnects, asks HEAD and sends again. Every byte the old request delivered must count at
    once, the new PATCH continues from there, and the old one can't write anything after that."""
    c, s, app = client(tmp_path)
    data = random.Random(21).randbytes(700_000)
    sha = hashlib.sha256(data).hexdigest()
    assert create(c, data).status_code == 201

    async def scenario():
        old = Feed()
        coro, old_sent = asgi_request(app, "PATCH", sha, patch_headers(0, 400_000), old.receive)
        old_task = asyncio.create_task(coro)
        old.give(data[:100_000])
        old.give(data[100_000:150_001])
        # the link is dead, the request still open: HEAD already says 150001
        await until_offset(app, sha, 150_001)
        # the phone, on a new connection, sends the rest from there
        new = Feed()
        coro2, new_sent = asgi_request(app, "PATCH", sha, patch_headers(150_001, len(data) - 150_001), new.receive)
        new_task = asyncio.create_task(coro2)
        new.give(data[150_001:400_000])
        await until_offset(app, sha, 400_000)
        # the old connection wakes up with stale bytes: refused, nothing written
        old.give(b"\0" * 50_000)
        await asyncio.wait_for(old_task, 5)
        assert status_and_headers(old_sent)[0] == 409
        new.give(data[400_000:], more=False)
        await asyncio.wait_for(new_task, 5)
        status, h = status_and_headers(new_sent)
        assert status == 204 and h["upload-offset"] == str(len(data)) and h["x-recording-id"]
        return h["x-recording-id"]

    jid = asyncio.run(scenario())
    assert (s.data_dir / "jobs" / jid / "audio.m4a").read_bytes() == data


def test_a_cut_off_patch_advances_the_offset_by_exactly_the_bytes_received(tmp_path):
    c, s, app = client(tmp_path)
    data = random.Random(22).randbytes(1_500_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    # big and tiny pieces, crossing the sync interval several times, then the link drops
    pieces, off = [], 0
    for n in (1, 200_000, 7, 300_000, 65_536, 3):
        pieces.append(data[off:off + n])
        off += n
    cut_patch(app, sha, 0, pieces)
    assert head_offset(c, sha) == off
    # durable: a restarted server (a fresh Resumable on the same directory) sees the same offset
    again = resumable.Resumable(s.data_dir / "incoming", cap=10**9)
    assert again.info(sha)["offset"] == off
    meta = json.loads((s.data_dir / "incoming" / f"{sha}.json").read_text())
    assert meta["offset"] == off
    # resume from there: the file completes byte-identical
    r = patch(c, sha, off, data[off:])
    assert r.status_code == 204 and r.headers["X-Recording-Id"]
    assert (s.data_dir / "jobs" / r.headers["X-Recording-Id"] / "audio.m4a").read_bytes() == data


def test_a_mismatched_offset_is_refused_with_409_and_writes_nothing(tmp_path):
    c, s, app = client(tmp_path)
    data = random.Random(23).randbytes(100_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    assert patch(c, sha, 0, data[:30_000]).status_code == 204
    for wrong in (0, 29_999, 30_001, 99_999):
        r = patch(c, sha, wrong, data[wrong:wrong + 5_000])
        assert r.status_code == 409 and r.headers["Upload-Offset"] == "30000"
    assert head_offset(c, sha) == 30_000
    assert (s.data_dir / "incoming" / f"{sha}.bin").read_bytes() == data[:30_000]


def test_the_last_chunk_cut_off_after_its_last_byte_still_creates_the_job(tmp_path):
    """Every byte arrived, but the connection died before the answer: the job exists anyway, and HEAD says so."""
    c, s, app = client(tmp_path)
    data = random.Random(24).randbytes(80_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    cut_patch(app, sha, 0, [data[:50_000], data[50_000:]])
    h = c.head(f"/v1/uploads/{sha}", headers=TUS)
    assert h.status_code == 200 and h.headers["Upload-Offset"] == str(len(data)) and h.headers["X-Recording-Id"]
    assert (s.data_dir / "jobs" / h.headers["X-Recording-Id"] / "audio.m4a").read_bytes() == data


def test_partials_from_before_the_offset_field_resume_where_their_bytes_end(tmp_path):
    """Uploads that were half-way when this version was deployed (their .json has no `offset`) keep every byte."""
    c, s, app = client(tmp_path)
    data = random.Random(25).randbytes(300_000)
    sha = hashlib.sha256(data).hexdigest()
    inc = s.data_dir / "incoming"
    (inc / f"{sha}.bin").write_bytes(data[:123_456])
    (inc / f"{sha}.json").write_text(json.dumps({"length": len(data), "filename": NAME, "recorded_at": None,
                                                 "created": time.time(), "updated": time.time()}))
    assert head_offset(c, sha) == 123_456
    assert create(c, data).headers["Upload-Offset"] == "123456"
    r = patch(c, sha, 123_456, data[123_456:])
    assert r.status_code == 204 and r.headers["X-Recording-Id"]
    assert (s.data_dir / "jobs" / r.headers["X-Recording-Id"] / "audio.m4a").read_bytes() == data


def test_bytes_written_but_never_synced_do_not_count(tmp_path):
    """After a crash the .bin may be longer than the synced offset: that tail is not trusted, and overwritten."""
    c, s, app = client(tmp_path)
    data = random.Random(26).randbytes(200_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)
    patch(c, sha, 0, data[:50_000])
    with (s.data_dir / "incoming" / f"{sha}.bin").open("ab") as fh:
        fh.write(b"\xff" * 10_000)  # garbage past the synced offset
    assert head_offset(c, sha) == 50_000
    r = patch(c, sha, 50_000, data[50_000:])
    assert r.status_code == 204 and r.headers["X-Recording-Id"]
    assert (s.data_dir / "jobs" / r.headers["X-Recording-Id"] / "audio.m4a").read_bytes() == data


def test_delete_during_a_streaming_patch_stops_it(tmp_path):
    c, s, app = client(tmp_path)
    data = random.Random(27).randbytes(100_000)
    sha = hashlib.sha256(data).hexdigest()
    create(c, data)

    async def scenario():
        feed = Feed()
        coro, sent = asgi_request(app, "PATCH", sha, patch_headers(0, len(data)), feed.receive)
        task = asyncio.create_task(coro)
        feed.give(data[:40_000])
        await until_offset(app, sha, 40_000)
        assert await asyncio.to_thread(app.state.partials.delete, sha)
        feed.give(data[40_000:], more=False)
        await asyncio.wait_for(task, 5)
        return status_and_headers(sent)[0]

    assert asyncio.run(scenario()) in (404, 409)
    assert not list((s.data_dir / "incoming").iterdir())
    assert c.head(f"/v1/uploads/{sha}", headers=TUS).status_code == 404


# ---- shrunk uploads (opt-in AAC 48 kbps in the app) dedupe against the original -----------------------------

def shrunk_metadata(sha, source, name=NAME):
    pairs = {"sha256": sha, "filename": name, "recorded_at": "2026-10-15T18:41:02-07:00", "source_sha256": source}
    return ",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in pairs.items())


def test_a_shrunk_upload_is_found_by_the_originals_checksum_and_vice_versa(tmp_path):
    c, s, _ = client(tmp_path)
    original = random.Random(30).randbytes(50_000)
    shrunk = random.Random(31).randbytes(10_000)
    osha, ssha = hashlib.sha256(original).hexdigest(), hashlib.sha256(shrunk).hexdigest()
    r = c.post("/v1/uploads", headers={**TUS, "Upload-Length": str(len(shrunk)), "Upload-Metadata": shrunk_metadata(ssha, osha)})
    assert r.status_code == 201 and r.headers["Upload-Offset"] == "0"
    r = patch(c, ssha, 0, shrunk)
    jid = r.headers["X-Recording-Id"]
    meta = json.loads((s.data_dir / "jobs" / jid / "meta.json").read_text())
    assert meta["sha256"] == ssha and meta["source_sha256"] == osha and meta["size"] == len(shrunk)
    # the app asks about the original (its own file): the server has it
    assert c.get(f"/v1/recordings/sha/{osha}", headers=AUTH).json()["id"] == jid
    assert c.get(f"/v1/recordings/sha/{ssha}", headers=AUTH).json()["source_sha256"] == osha
    # an app with shrinking off sends the original: nothing to send, same job
    r = create(c, original)
    assert r.status_code == 201 and r.headers["X-Duplicate"] == "true" and r.headers["X-Recording-Id"] == jid
    # shrinking again (other encoder output, same original): same job too
    other = random.Random(32).randbytes(11_000)
    r = c.post("/v1/uploads", headers={**TUS, "Upload-Length": str(len(other)),
                                       "Upload-Metadata": shrunk_metadata(hashlib.sha256(other).hexdigest(), osha)})
    assert r.headers["X-Recording-Id"] == jid
    assert len(job_files(s)) == 1


def test_a_shrunk_upload_of_an_original_already_received_is_not_sent(tmp_path):
    c, s, _ = client(tmp_path)
    original = random.Random(33).randbytes(40_000)
    osha = hashlib.sha256(original).hexdigest()
    create(c, original)
    jid = patch(c, osha, 0, original).headers["X-Recording-Id"]
    shrunk = random.Random(34).randbytes(9_000)
    r = c.post("/v1/uploads", headers={**TUS, "Upload-Length": str(len(shrunk)),
                                       "Upload-Metadata": shrunk_metadata(hashlib.sha256(shrunk).hexdigest(), osha)})
    assert r.status_code == 201 and r.headers["X-Recording-Id"] == jid and r.headers["Upload-Offset"] == str(len(shrunk))
    bad = c.post("/v1/uploads", headers={**TUS, "Upload-Length": "9000",
                                         "Upload-Metadata": shrunk_metadata(hashlib.sha256(shrunk).hexdigest(), "xyz")})
    assert bad.status_code == 400
