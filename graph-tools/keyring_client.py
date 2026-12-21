# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring's client (keyring/krserver.py; docs/CIRCLES.md §11): HTTP over the caller's own Unix socket, with the
token the keyring left beside it. KEYRING_SOCKET_DIR is the directory this caller mounts (`<sockets>/<name>`); unset,
there is no keyring and every call raises Unavailable."""
from __future__ import annotations

import base64
import http.client
import json
import os
import socket


class Unavailable(Exception):
    pass


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("keyring", timeout=timeout)
        self.unix_path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.unix_path)
        self.sock = s


class Client:
    def __init__(self, socket_dir: str | None = None, timeout: float = 30.0):
        self.dir = socket_dir if socket_dir is not None else os.environ.get("KEYRING_SOCKET_DIR", "")
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return bool(self.dir) and os.path.exists(os.path.join(self.dir, "kr.sock"))

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self.available:
            raise Unavailable("no keyring")
        try:
            with open(os.path.join(self.dir, "token"), encoding="utf-8") as f:
                token = f.read().strip()
            conn = _UnixConnection(os.path.join(self.dir, "kr.sock"), self.timeout)
            raw = json.dumps(body or {}).encode()
            conn.request(method, path, body=raw if method == "POST" else None,
                         headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
            r = conn.getresponse()
            data = json.loads(r.read() or b"{}")
            conn.close()
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise Unavailable(f"the keyring did not answer ({type(e).__name__})") from e
        if r.status != 200:
            raise Unavailable(f"the keyring refused ({r.status}: {data.get('error', '')})")
        return data

    def status(self) -> dict:
        return self._call("GET", "/v1/status")

    def seal(self, ref: str, contours, data: bytes) -> bytes:
        r = self._call("POST", "/v1/seal", {"ref": ref, "contours": sorted(contours), "data": base64.b64encode(data).decode()})
        return base64.b64decode(r["envelope"])

    def open(self, items, profile: str | None = None) -> dict:
        """{ref: plaintext bytes} for the items this caller (or the profile it acts for) may read; the rest are left out."""
        body = {"items": [{"ref": ref, "envelope": base64.b64encode(env).decode()} for ref, env in items]}
        if profile is not None:
            body["profile"] = profile
        out = {}
        for it in self._call("POST", "/v1/open", body).get("items") or []:
            if "data" in it:
                out[it["ref"]] = base64.b64decode(it["data"])
        return out

    def check(self, items) -> dict:
        """{ref: True when the envelope holds exactly the text of that sha256}."""
        body = {"items": [{"ref": ref, "envelope": base64.b64encode(env).decode(), "sha256": sha} for ref, env, sha in items]}
        return {it["ref"]: bool(it.get("ok")) for it in self._call("POST", "/v1/check", body).get("items") or []}

    def rewrap(self, items) -> dict:
        body = {"items": [{"ref": ref, "envelope": base64.b64encode(env).decode()} for ref, env in items]}
        return {it["ref"]: base64.b64decode(it["envelope"]) for it in self._call("POST", "/v1/rewrap", body).get("items") or []
                if "envelope" in it}
