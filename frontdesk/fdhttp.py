# SPDX-License-Identifier: AGPL-3.0-only
"""A small JSON-over-HTTP layer for the front desk's internal services (stdlib only).

Each listener binds one address and takes exactly one bearer (a file under DATA_DIR/circles/keys/<client>-<server>/,
PROTOCOL.md §12). Logs carry the method, the route's pattern and the status, never a body, a query or an id
(docs/CIRCLES.md §7.6 "Logs")."""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 1 << 20


class HttpError(Exception):
    def __init__(self, status: int, code: str, error: str = "", **extra):
        super().__init__(error or code)
        self.status, self.code, self.error, self.extra = status, code, error or code, extra

    def body(self) -> dict:
        return {"error": self.error, "code": self.code, **self.extra}


def read_bearer(path: str) -> str:
    with open(path, encoding="ascii") as f:
        tok = f.read().strip()
    if len(tok) < 32:
        raise ValueError(f"the bearer in {path} is too short")
    return tok


class Router:
    """Routes are (method, pattern, handler); a pattern's `:name` parts match one path segment.
    handler(req) -> (status, json); req = {method, path, params, query, body, headers}."""

    def __init__(self):
        self.routes: list[tuple[str, re.Pattern, str, object]] = []

    def add(self, method: str, pattern: str, handler) -> None:
        rx = "^" + re.sub(r":([a-z_]+)", r"(?P<\1>[^/]+)", pattern) + "$"
        self.routes.append((method, re.compile(rx), pattern, handler))

    def match(self, method: str, path: str):
        allowed = False
        for m, rx, pattern, h in self.routes:
            g = rx.match(path)
            if g:
                if m == method:
                    return h, {k: urllib.parse.unquote(v) for k, v in g.groupdict().items()}, pattern
                allowed = True
        raise HttpError(405 if allowed else 404, "not_here" if allowed else "not_found")


def _log(line: str) -> None:
    sys.stderr.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + line + "\n")


def serve(router: Router, host: str, port: int, bearer: str | None, name: str) -> ThreadingHTTPServer:
    """Start a listener in a thread and return the server (tests call .shutdown())."""

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):            # the default log has the path and query: never written
            pass

        def _do(self):
            pattern, status = "?", 500
            try:
                u = urllib.parse.urlsplit(self.path)
                if bearer is not None:
                    got = self.headers.get("Authorization", "")
                    if not hmac.compare_digest(got.encode(), f"Bearer {bearer}".encode()):
                        raise HttpError(401, "bearer")
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    raise HttpError(413, "too_large")
                raw = self.rfile.read(n) if n else b""
                body = None
                if raw:
                    try:
                        body = json.loads(raw)
                    except ValueError as e:
                        raise HttpError(400, "bad_json") from e
                h, params, pattern = router.match(self.command, u.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                status, out = h({"method": self.command, "path": u.path, "params": params, "query": q,
                                 "body": body, "headers": {k.lower(): v for k, v in self.headers.items()}})
            except HttpError as e:
                status, out = e.status, e.body()
            except Exception as e:                                       # never the message: it may hold data
                _log(f"{name}: {type(e).__name__} in {pattern}")
                status, out = 500, {"error": "internal", "code": "internal"}
            data = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            _log(f"{name}: {self.command} {pattern} {status}")

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name=name).start()
    return srv


def call(url: str, method: str = "GET", body=None, bearer: str | None = None, timeout: float = 30.0,
         opener=None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    try:
        with (opener.open if opener else urllib.request.urlopen)(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def listen_addr(spec: str) -> tuple[str, int]:
    host, _, port = spec.rpartition(":")
    return host or "0.0.0.0", int(port)


def env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None:
        raise SystemExit(f"{name} is not set")
    return v
