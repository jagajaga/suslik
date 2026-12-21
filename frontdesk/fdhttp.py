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
            chunked = self.headers.get("Transfer-Encoding") is not None
            pattern, status, unread = "?", 500, chunked or self.headers.get("Content-Length") not in (None, "0")
            try:
                u = urllib.parse.urlsplit(self.path)
                if bearer is not None:
                    got = self.headers.get("Authorization", "")
                    if not hmac.compare_digest(got.encode(), f"Bearer {bearer}".encode()):
                        raise HttpError(401, "bearer")
                if chunked:                   # the front desk's own services send a length
                    raise HttpError(411, "length_required")
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    raise HttpError(413, "too_large")
                raw = self.rfile.read(n) if n else b""
                unread = False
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
            if unread:                        # refused before its body was read, which the next request would start with
                self.send_header("Connection", "close")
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


# -- an entry point's settings: one table per entry point (SETTINGS), the only way its code reads the environment
#    and the files beside it, so the stack's compose can be checked against it

WILDCARDS = frozenset({"", "0.0.0.0", "::", "*"})


def setting(table: dict, name: str) -> str | None:
    """`name` from the environment, by `table` (a SETTINGS dict): its default when unset or empty, and a stop when it
    is required. A name the table does not list is a KeyError: the code reads nothing the table does not say."""
    spec = table["env"][name]
    v = os.environ.get(name) or spec.get("default")
    if v is None and spec.get("required"):
        raise SystemExit(f"{name} is not set")
    return v


def setting_file(table: dict, name: str) -> str:
    """The path of one of the files a SETTINGS table lists: `path` under the directory its `under` setting names."""
    spec = table["files"][name]
    return os.path.join(setting(table, spec["under"]), spec["path"])


def own_listen(table: dict, name: str) -> tuple[str, int]:
    """A listener's address, which must be this service's own interface address (the circles design §13: each
    internal API binds to its own interface address only): unset, no host, a wildcard or no port stops it."""
    spec = setting(table, name)
    if spec is None:
        raise SystemExit(f"{name} is not set")
    host, _, port = spec.rpartition(":")
    if host.strip("[]") in WILDCARDS or not port.isdigit():
        raise SystemExit(f"{name}={spec!r}: give this service's own interface address and port (host:port), "
                         "never a wildcard address")
    return host.strip("[]"), int(port)


def check_listener(host: str, port: int, timeout: float = 3.0) -> int:
    """A health check (`--check`): 0 if an HTTP server answers on host:port (any status: the probe has no bearer),
    else 1. It starts nothing and reads nothing else."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(b"GET /v1/health HTTP/1.1\r\nHost: check\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return 0 if s.recv(16).startswith(b"HTTP/1.") else 1
    except OSError:
        return 1
