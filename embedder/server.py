# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's embedder: voyage-4-nano (MongoDB/voyage-4-nano, Apache-2.0) on the CPU, behind
OpenAI's embeddings API. Every vector in the graph, and every query vector, comes from here.

    POST /v1/embeddings   {"model", "input": str | [str], "dimensions"?, "input_type"?, "encoding_format"?}
                          -> {"object": "list", "data": [{"object": "embedding", "index", "embedding"}], ...}
    GET  /health          200 once the model is loaded, 503 before

input_type "query" embeds with the model's query prompt, "document" (the default) with its
document prompt. Vectors are cut to `dimensions` (Matryoshka: 2048, 1024, 512 or 256; default
EMBEDDING_DIMENSIONS, else 1024) and then scaled to unit length, for cosine search. The weights
are in the image (MODEL_DIR); nothing is downloaded at run time. Request bodies are never logged.
"""
from __future__ import annotations

import base64
import json
import math
import os
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVED = "voyage-4-nano"
NAMES = {SERVED, "MongoDB/voyage-4-nano", "voyageai/voyage-4-nano"}   # the repository's old name redirects
DIMENSIONS = (2048, 1024, 512, 256)
DEFAULT_DIMENSIONS = 1024
INPUT_TYPES = ("query", "document")                # prompt names in the model's sentence-transformers config
MODEL_DIR = os.environ.get("EMBEDDER_MODEL_DIR", "/models/voyage-4-nano")
MAX_INPUTS = 256                                   # texts per request (Graphiti batches entity names)
MAX_BODY = 4 * 1024 * 1024                         # bytes per request
MAX_TOKENS = int(os.environ.get("EMBEDDER_MAX_TOKENS") or "512")    # longer texts are cut (facts are short)
ENCODE_BATCH = 16


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def default_dimensions(env=None) -> int:
    value = ((os.environ if env is None else env).get("EMBEDDING_DIMENSIONS") or "").strip()
    if not value:
        return DEFAULT_DIMENSIONS
    if not value.isdigit() or int(value) not in DIMENSIONS:
        raise ValueError(f"EMBEDDING_DIMENSIONS={value!r}: voyage-4-nano makes {', '.join(map(str, DIMENSIONS))}")
    return int(value)


def threads(env=None, cpus: int | None = -1) -> int:
    """torch's threads: EMBEDDER_THREADS, else one core fewer than the machine has, at most 8. On
    every core of a busy host torch spins against the other services (measured on 16 cores under
    load: 4.5 texts/s with 16 threads, 92 with 8)."""
    value = ((os.environ if env is None else env).get("EMBEDDER_THREADS") or "").strip()
    if value:
        if not value.isdigit() or int(value) < 1:
            raise ValueError(f"EMBEDDER_THREADS={value!r}: a whole number, 1 or more")
        return int(value)
    if cpus == -1:
        cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    return max(1, min(8, (cpus or 1) - 1))


def pick_dtype(env=None, cpuinfo: str = "/proc/cpuinfo") -> str:
    """EMBEDDER_DTYPE, else bfloat16 (the weights' own type: half the memory) where the CPU has
    bf16 instructions, float32 elsewhere (bfloat16 is emulated there, and slow)."""
    value = ((os.environ if env is None else env).get("EMBEDDER_DTYPE") or "auto").strip()
    if value in ("bfloat16", "float32"):
        return value
    if value != "auto":
        raise ValueError(f"EMBEDDER_DTYPE={value!r}: auto, bfloat16 or float32")
    try:
        with open(cpuinfo, encoding="utf-8", errors="replace") as f:
            flags = {w for line in f if line.startswith("flags") for w in line.split(":", 1)[1].split()}
    except OSError:
        flags = set()
    return "bfloat16" if flags & {"avx512_bf16", "amx_bf16"} else "float32"


def load_model(path: str = MODEL_DIR, dtype: str = "float32"):
    """The model from the image, offline. Its own code (modeling_qwen3_bidirectional.py) is part
    of the pinned revision the image was built from."""
    import torch
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(path, device="cpu", trust_remote_code=True, local_files_only=True,
                                model_kwargs={"dtype": getattr(torch, dtype)})
    model.max_seq_length = MAX_TOKENS
    return model


def parse(payload, default_dims: int) -> tuple[list[str], str, int, str]:
    """A request body -> (texts, input_type, dimensions, encoding_format), or BadRequest."""
    if not isinstance(payload, dict):
        raise BadRequest("the body must be a JSON object")
    model = payload.get("model")
    if model is not None and model not in NAMES:
        raise BadRequest(f"this server serves {SERVED}, not {str(model)[:80]!r}")
    texts = payload.get("input")
    if isinstance(texts, str):
        texts = [texts]
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        raise BadRequest("input must be a string or a non-empty list of strings (token ids are not accepted)")
    if len(texts) > MAX_INPUTS:
        raise BadRequest(f"at most {MAX_INPUTS} inputs per request", 413)
    dims = payload.get("dimensions", default_dims)
    if dims is None:
        dims = default_dims
    if isinstance(dims, bool) or not isinstance(dims, int) or dims not in DIMENSIONS:
        raise BadRequest(f"dimensions must be one of {', '.join(map(str, DIMENSIONS))}")
    input_type = payload.get("input_type") or "document"
    if input_type not in INPUT_TYPES:
        raise BadRequest("input_type must be query or document")
    fmt = payload.get("encoding_format") or "float"
    if fmt not in ("float", "base64"):
        raise BadRequest("encoding_format must be float or base64")
    return texts, input_type, dims, fmt


def unit(vector, dims: int) -> list[float]:
    """The first `dims` components, scaled to length 1 (truncate first, then normalise)."""
    cut = [float(x) for x in vector[:dims]]
    norm = math.sqrt(sum(x * x for x in cut))
    return [x / norm for x in cut] if norm else cut


def count_tokens(model, texts: list[str]) -> int:
    try:
        return sum(min(len(ids), MAX_TOKENS) for ids in model.tokenizer(texts)["input_ids"])
    except Exception:                       # usage is informational; never fail a request over it
        return 0


class Turns:
    """One encode at a time (torch already uses every core), a chunk of ENCODE_BATCH texts per turn,
    and a waiting query goes before a waiting document chunk: a question someone is waiting for
    (graph-tools' ask, a search) waits at most one chunk of a feeder's 256-text batch, not all of it.
    Measured on the live host under a feeder backfill (2026-11-25): one query took 7-8 s behind
    document batches."""

    def __init__(self):
        self._cond = threading.Condition()
        self._busy = False
        self._queries = 0

    def acquire(self, query: bool) -> None:
        with self._cond:
            if query:
                self._queries += 1
            try:
                while self._busy or (not query and self._queries):
                    self._cond.wait()
            finally:
                if query:
                    self._queries -= 1
            self._busy = True

    def release(self) -> None:
        with self._cond:
            self._busy = False
            self._cond.notify_all()


def embed(model, turns, texts: list[str], input_type: str, dims: int) -> tuple[list[list[float]], int]:
    rows: list = []
    tokens = 0
    for i in range(0, len(texts), ENCODE_BATCH):
        chunk = texts[i:i + ENCODE_BATCH]
        turns.acquire(input_type == "query")
        try:
            raw = model.encode(chunk, prompt_name=input_type, batch_size=ENCODE_BATCH)
            tokens += count_tokens(model, chunk)
        finally:
            turns.release()
        rows += raw.tolist() if hasattr(raw, "tolist") else list(raw)
    return [unit(row, dims) for row in rows], tokens


def encode_vector(vector: list[float], fmt: str):
    if fmt == "base64":                     # what OpenAI's clients ask for: little-endian float32
        return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode("ascii")
    return vector


class Handler(BaseHTTPRequestHandler):
    server_version = "embedder"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):      # the request line only (method, path, status); never a body
        sys.stderr.write(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}\n")

    def _send(self, status: int, obj) -> None:
        data = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if status == 413:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, message: str) -> None:
        kind = "invalid_request_error" if status in (400, 404, 405, 411, 413) else "server_error"
        self._send(status, {"error": {"message": message, "type": kind}})

    def do_GET(self):
        if self.path.split("?")[0] != "/health":
            return self._error(404, "not found")
        if self.server.model is None:
            return self._send(503, {"status": "loading"})
        return self._send(200, {"status": "ok"})

    def do_POST(self):
        if self.path.split("?")[0] not in ("/v1/embeddings", "/embeddings"):
            return self._error(404, "not found")
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._error(411, "Content-Length is required")
        if length > MAX_BODY:
            if length <= 16 * MAX_BODY:     # read it away unparsed, so the client sees the answer
                while length > 0:
                    chunk = self.rfile.read(min(length, 65536))
                    if not chunk:
                        break
                    length -= len(chunk)
            return self._error(413, f"the body is larger than {MAX_BODY} bytes")
        body = self.rfile.read(length)
        if self.server.model is None:
            return self._send(503, {"error": {"message": "the model is still loading", "type": "server_error"}})
        try:
            payload = json.loads(body)
        except ValueError:
            return self._error(400, "the body is not JSON")
        try:
            texts, input_type, dims, fmt = parse(payload, self.server.default_dimensions)
        except BadRequest as e:
            return self._error(e.status, str(e))
        try:
            vectors, tokens = embed(self.server.model, self.server.lock, texts, input_type, dims)
        except Exception as e:              # the message only: it never contains the texts
            sys.stderr.write(f"embedder: encode failed: {type(e).__name__}\n")
            return self._send(500, {"error": {"message": "embedding failed", "type": "server_error"}})
        self._send(200, {
            "object": "list",
            "data": [{"object": "embedding", "index": i, "embedding": encode_vector(v, fmt)}
                     for i, v in enumerate(vectors)],
            "model": SERVED,
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        })


def make_server(address, model=None, default_dimensions: int = DEFAULT_DIMENSIONS) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(address, Handler)
    srv.daemon_threads = True
    srv.model = model
    srv.lock = Turns()
    srv.default_dimensions = default_dimensions
    return srv


def main() -> int:
    try:
        dims, n_threads, dtype = default_dimensions(), threads(), pick_dtype()
    except ValueError as e:
        print(f"embedder: {e}", file=sys.stderr)
        return 2
    srv = make_server(("0.0.0.0", int(os.environ.get("PORT") or "8000")), default_dimensions=dims)

    def load():
        try:
            import torch
            torch.set_num_threads(n_threads)
            srv.model = load_model(MODEL_DIR, dtype)
            print(f"embedder: {SERVED} loaded ({dtype}, {n_threads} threads), {dims} dimensions by default",
                  file=sys.stderr, flush=True)
        except Exception as e:
            print(f"embedder: cannot load the model from {MODEL_DIR}: {type(e).__name__}: {e}", file=sys.stderr,
                  flush=True)
            os._exit(1)

    threading.Thread(target=load, daemon=True).start()
    print(f"embedder: listening on :{srv.server_address[1]}", file=sys.stderr, flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
