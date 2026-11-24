# SPDX-License-Identifier: AGPL-3.0-only
"""embedder/server.py, the local CPU embedder (voyage-4-nano): its HTTP layer, with a fake model
in place of sentence-transformers (no torch here). EMBEDDER_REAL_MODEL=1 also loads the real
model (needs the image's dependencies and the weights in EMBEDDER_MODEL_DIR)."""
from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import math
import os
import struct
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    spec = importlib.util.spec_from_file_location("embedder_server", os.path.join(ROOT, "embedder", "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = _load()


class FakeTokenizer:
    def __call__(self, texts, **_):
        return {"input_ids": [t.split() for t in texts]}


class FakeModel:
    """SentenceTransformer's surface the server uses: encode(prompt_name=...) and a tokenizer.
    Vectors are 2048 long and NOT unit length, so truncation and normalisation show."""

    def __init__(self):
        self.calls = []
        self.tokenizer = FakeTokenizer()

    def encode(self, texts, prompt_name=None, **kw):
        self.calls.append((list(texts), prompt_name))
        base = 1.0 if prompt_name == "query" else 2.0
        return [[base + (i % 7) + len(t) for i in range(2048)] for t in texts]


@pytest.fixture
def server():
    model = FakeModel()
    srv = S.make_server(("127.0.0.1", 0), model=model, default_dimensions=1024)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    yield srv, model
    srv.shutdown()
    srv.server_close()


def _post(srv, body, path="/v1/embeddings", headers=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    conn.request("POST", path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
    r = conn.getresponse()
    out = r.status, json.loads(r.read() or b"{}")
    conn.close()
    return out


def _get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
    conn.request("GET", path)
    r = conn.getresponse()
    out = r.status, json.loads(r.read() or b"{}")
    conn.close()
    return out


def _norm(v):
    return math.sqrt(sum(x * x for x in v))


def test_openai_response_shape(server):
    srv, _ = server
    status, out = _post(srv, {"model": "voyage-4-nano", "input": ["one two", "three"]})
    assert status == 200
    assert out["object"] == "list" and out["model"] == "voyage-4-nano"
    assert [d["index"] for d in out["data"]] == [0, 1] and all(d["object"] == "embedding" for d in out["data"])
    assert out["usage"] == {"prompt_tokens": 3, "total_tokens": 3}


def test_default_is_1024_dims_normalised_after_truncation(server):
    srv, model = server
    status, out = _post(srv, {"model": "voyage-4-nano", "input": "hello"})
    assert status == 200 and len(out["data"]) == 1
    vec = out["data"][0]["embedding"]
    assert len(vec) == 1024 and abs(_norm(vec) - 1.0) < 1e-6
    # truncation THEN normalisation: the direction of the first 1024 components, not of all 2048
    raw = model.encode(["hello"], prompt_name="document")[0][:1024]
    assert all(abs(a - b / _norm(raw)) < 1e-9 for a, b in zip(vec, raw))


@pytest.mark.parametrize("dims", [2048, 1024, 512, 256])
def test_every_matryoshka_size(server, dims):
    srv, _ = server
    status, out = _post(srv, {"model": "voyage-4-nano", "input": ["x"], "dimensions": dims})
    assert status == 200 and len(out["data"][0]["embedding"]) == dims
    assert abs(_norm(out["data"][0]["embedding"]) - 1.0) < 1e-6


def test_query_and_document_prompts_are_routed(server):
    srv, model = server
    _post(srv, {"model": "voyage-4-nano", "input": "who is ann", "input_type": "query"})
    _post(srv, {"model": "voyage-4-nano", "input": "ann is a friend", "input_type": "document"})
    _post(srv, {"model": "voyage-4-nano", "input": "no type given"})
    assert [c[1] for c in model.calls] == ["query", "document", "document"]


def test_query_and_document_vectors_differ(server):
    srv, _ = server
    q = _post(srv, {"model": "voyage-4-nano", "input": "same", "input_type": "query"})[1]["data"][0]["embedding"]
    d = _post(srv, {"model": "voyage-4-nano", "input": "same"})[1]["data"][0]["embedding"]
    assert q != d


def test_base64_encoding_as_the_openai_client_asks(server):
    """openai-python asks for base64 unless told otherwise and decodes little-endian float32."""
    srv, _ = server
    status, out = _post(srv, {"model": "voyage-4-nano", "input": ["a"], "encoding_format": "base64"})
    floats = _post(srv, {"model": "voyage-4-nano", "input": ["a"], "encoding_format": "float"})[1]
    raw = base64.b64decode(out["data"][0]["embedding"])
    vec = struct.unpack(f"<{len(raw) // 4}f", raw)
    assert status == 200 and len(vec) == 1024
    assert all(abs(a - b) < 1e-6 for a, b in zip(vec, floats["data"][0]["embedding"]))


@pytest.mark.parametrize("name", ["voyage-4-nano", "MongoDB/voyage-4-nano", "voyageai/voyage-4-nano"])
def test_the_model_names_it_answers_to(server, name):
    assert _post(server[0], {"model": name, "input": "x"})[0] == 200


def test_the_server_default_dimensions_come_from_the_setting():
    srv = S.make_server(("127.0.0.1", 0), model=FakeModel(), default_dimensions=512)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        assert len(_post(srv, {"model": "voyage-4-nano", "input": "x"})[1]["data"][0]["embedding"]) == 512
    finally:
        srv.shutdown()
        srv.server_close()
    assert S.default_dimensions({}) == 1024 and S.default_dimensions({"EMBEDDING_DIMENSIONS": ""}) == 1024
    assert S.default_dimensions({"EMBEDDING_DIMENSIONS": "256"}) == 256
    with pytest.raises(ValueError):
        S.default_dimensions({"EMBEDDING_DIMENSIONS": "1536"})


@pytest.mark.parametrize("body", [
    {"model": "text-embedding-3-small", "input": "x"},
    {"model": "voyage-4-nano", "input": "x", "dimensions": 1536},
    {"model": "voyage-4-nano", "input": "x", "dimensions": "1024"},
    {"model": "voyage-4-nano", "input": "x", "dimensions": True},
    {"model": "voyage-4-nano", "input": "x", "input_type": "passage"},
    {"model": "voyage-4-nano", "input": "x", "encoding_format": "hex"},
    {"model": "voyage-4-nano", "input": []},
    {"model": "voyage-4-nano", "input": [1, 2, 3]},
    {"model": "voyage-4-nano", "input": [[1, 2]]},
    {"model": "voyage-4-nano"},
    ["not", "an", "object"],
])
def test_bad_requests_are_400(server, body):
    srv, model = server
    status, out = _post(srv, body)
    assert status == 400 and out["error"]["type"] == "invalid_request_error" and model.calls == []


def test_not_json_is_400(server):
    assert _post(server[0], b"{nope")[0] == 400


def test_too_many_inputs_is_413(server):
    srv, model = server
    status, _ = _post(srv, {"model": "voyage-4-nano", "input": ["x"] * (S.MAX_INPUTS + 1)})
    assert status == 413 and model.calls == []
    assert _post(srv, {"model": "voyage-4-nano", "input": ["x"] * S.MAX_INPUTS})[0] == 200


def test_too_big_a_body_is_413(server):
    srv, model = server
    big = json.dumps({"model": "voyage-4-nano", "input": "y" * (S.MAX_BODY + 1)}).encode()
    assert _post(srv, big)[0] == 413 and model.calls == []


def test_unknown_paths_are_404(server):
    srv, _ = server
    assert _post(srv, {"input": "x"}, path="/v1/chat/completions")[0] == 404
    assert _get(srv, "/v1/embeddings")[0] in (404, 405)


def test_health_waits_for_the_model():
    srv = S.make_server(("127.0.0.1", 0), model=None, default_dimensions=1024)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        assert _get(srv, "/health")[0] == 503
        assert _post(srv, {"model": "voyage-4-nano", "input": "x"})[0] == 503
        srv.model = FakeModel()
        assert _get(srv, "/health") == (200, {"status": "ok"})
    finally:
        srv.shutdown()
        srv.server_close()


def test_request_bodies_are_never_logged(server, capsys):
    srv, _ = server
    _post(srv, {"model": "voyage-4-nano", "input": "a very private sentence"})
    _post(srv, {"model": "voyage-4-nano", "input": "another private one", "dimensions": 7})
    captured = capsys.readouterr()
    assert "private" not in captured.out + captured.err


@pytest.mark.skipif(os.environ.get("EMBEDDER_REAL_MODEL") != "1", reason="set EMBEDDER_REAL_MODEL=1 to load the real model")
def test_the_real_model():
    model = S.load_model(os.environ.get("EMBEDDER_MODEL_DIR", S.MODEL_DIR), S.pick_dtype())
    assert set(model.prompts) >= {"query", "document"}
    srv = S.make_server(("127.0.0.1", 0), model=model, default_dimensions=1024)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        q = _post(srv, {"model": "voyage-4-nano", "input": "Where does Ann work?", "input_type": "query"})[1]
        d = _post(srv, {"model": "voyage-4-nano", "input": ["Ann works at the bakery.", "Аня работает в пекарне."]})[1]
        qv, dv = q["data"][0]["embedding"], [x["embedding"] for x in d["data"]]
        assert len(qv) == 1024 and abs(_norm(qv) - 1.0) < 1e-4
        assert sum(a * b for a, b in zip(qv, dv[0])) > 0.3 and sum(a * b for a, b in zip(dv[0], dv[1])) > 0.5
    finally:
        srv.shutdown()
        srv.server_close()


def test_threads_leave_the_machine_room():
    """torch on every core of a busy host spins against the other services (measured: 4.5 facts/s on
    16 threads, 92 on 8): one core is left free, at most 8 are used, EMBEDDER_THREADS decides."""
    assert S.threads({}, cpus=1) == 1 and S.threads({}, cpus=2) == 1 and S.threads({}, cpus=4) == 3
    assert S.threads({}, cpus=16) == 8 and S.threads({}, cpus=None) == 1
    assert S.threads({"EMBEDDER_THREADS": "12"}, cpus=16) == 12 and S.threads({"EMBEDDER_THREADS": ""}, cpus=4) == 3
    with pytest.raises(ValueError):
        S.threads({"EMBEDDER_THREADS": "0"}, cpus=4)


def test_bfloat16_only_where_the_cpu_does_it(tmp_path):
    """The weights are bfloat16: half the memory, and faster where the CPU has bf16 instructions;
    elsewhere float32 is the fast one."""
    info = tmp_path / "cpuinfo"
    info.write_text("flags\t\t: fpu sse avx2 avx512f avx512_bf16\n")
    assert S.pick_dtype({}, str(info)) == "bfloat16"
    info.write_text("flags\t\t: fpu sse amx_bf16 amx_tile\n")
    assert S.pick_dtype({}, str(info)) == "bfloat16"
    info.write_text("flags\t\t: fpu sse avx2\n")
    assert S.pick_dtype({}, str(info)) == "float32"
    assert S.pick_dtype({}, str(tmp_path / "none")) == "float32"
    assert S.pick_dtype({"EMBEDDER_DTYPE": "float32"}, str(info)) == "float32"
    assert S.pick_dtype({"EMBEDDER_DTYPE": "bfloat16"}, str(info)) == "bfloat16"
    with pytest.raises(ValueError):
        S.pick_dtype({"EMBEDDER_DTYPE": "int4"}, str(info))
