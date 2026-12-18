# SPDX-License-Identifier: AGPL-3.0-only
"""The keyring service (docs/CIRCLES.md §11): `network_mode: none`, one Unix socket per caller.

Each caller named in KEYRING_CALLERS gets its own directory under KEYRING_SOCKETS (`<name>/kr.sock` and `<name>/token`),
and only that caller mounts that directory. A request is the caller's whose socket it came in on, and must carry the
token beside that socket: identity by mount and by token, with no network at all (O1 needs no subnet).

    POST /v1/seal    {ref, contours: [ids], data: b64}                    -> {envelope: b64}
    POST /v1/open    {items: [{ref, envelope}], profile?: token}          -> {items: [{ref, data: b64} | {ref, error}]}
    POST /v1/check   {items: [{ref, envelope, sha256}]}                   -> {items: [{ref, ok}]}
    POST /v1/rewrap  {items: [{ref, envelope}]}                           -> {items: [{ref, envelope} | {ref, error}]}
    GET  /v1/status                                                       -> {keys, grants (this caller's)}

`profile` (open only): a task-profile token the gateway signed (§12b). It is honoured only from a caller named in
KEYRING_RELAYS (graph-tools), and then the grants checked are the profile's, never the caller's own.
Nothing here logs a body, a reference or a text.
"""
from __future__ import annotations

import json
import os
import secrets
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

import krchain
import krprofile
from krstore import Keyring, KeyringError, b64d, b64e, fingerprint

MAX_BODY = 16 * 1024 * 1024
MAX_BATCH = 500


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Service:
    def __init__(self, kr: Keyring, relays=(), profile_pub: str = "", clock=time.time):
        self.kr, self.relays, self.profile_pub, self.clock = kr, set(relays), profile_pub, clock

    def principal_for(self, caller: str, body: dict) -> str:
        tok = body.get("profile")
        if tok is None:
            return f"component:{caller}"
        if caller not in self.relays:
            raise KeyringError(403, "this caller cannot act for a profile")
        p = krprofile.verify(str(tok), self.profile_pub, now_ms=int(self.clock() * 1000))
        if p is None:
            raise KeyringError(403, "the profile token is not valid")
        return f"profile:{p['profile']}"

    def handle(self, caller: str, method: str, path: str, body: dict) -> dict:
        if method == "GET" and path == "/v1/status":
            p = f"component:{caller}"
            return {"keys": self.kr.keys(), "grants": self.kr.grants(p).get(p, {}), "genesis": self.kr.genesis}
        if method != "POST":
            raise KeyringError(404, "not found")
        if path == "/v1/seal":
            env = self.kr.seal(f"component:{caller}", body.get("ref"), body.get("contours") or [], b64d(body.get("data", "")))
            return {"envelope": b64e(env)}
        items = body.get("items")
        if not isinstance(items, list) or len(items) > MAX_BATCH:
            raise KeyringError(400, f"items must be a list of at most {MAX_BATCH}")
        out = []
        if path in ("/v1/open", "/v1/unwrap"):     # /v1/unwrap: the name the front desk calls it by
            principal = self.principal_for(caller, body)
            for it in items:
                ref = str((it or {}).get("ref") or "")
                try:
                    out.append({"ref": ref, "data": b64e(self.kr.open(principal, ref, b64d((it or {}).get("envelope", ""))))})
                except KeyringError as e:
                    out.append({"ref": ref, "error": e.status})
            return {"items": out}
        if path == "/v1/check":
            for it in items:
                ref = str((it or {}).get("ref") or "")
                try:
                    out.append({"ref": ref, "ok": self.kr.check(f"component:{caller}", ref, b64d(it.get("envelope", "")), it.get("sha256"))})
                except KeyringError as e:
                    out.append({"ref": ref, "ok": False, "error": e.status})
            return {"items": out}
        if path == "/v1/rewrap":
            for it in items:
                ref = str((it or {}).get("ref") or "")
                try:
                    out.append({"ref": ref, "envelope": b64e(self.kr.rewrap(f"component:{caller}", ref, b64d(it.get("envelope", ""))))})
                except KeyringError as e:
                    out.append({"ref": ref, "error": e.status})
            return {"items": out}
        raise KeyringError(404, "not found")


def make_handler(service: Service, caller: str, token: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):          # never a path, a body or a reference in a log
            pass

        def _send(self, status: int, obj: dict):
            raw = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _go(self, method: str):
            got = self.headers.get("authorization", "")
            if not secrets.compare_digest(got.encode(), f"Bearer {token}".encode()):
                return self._send(401, {"error": "bad token"})
            body = {}
            if method == "POST":
                try:
                    n = int(self.headers.get("content-length") or "0")
                except ValueError:
                    n = -1
                if n < 0 or n > MAX_BODY:
                    return self._send(413, {"error": "too large"})
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    return self._send(400, {"error": "not JSON"})
                if not isinstance(body, dict):
                    return self._send(400, {"error": "not an object"})
            try:
                return self._send(200, service.handle(caller, method, self.path.split("?")[0], body))
            except KeyringError as e:
                return self._send(e.status, {"error": e.message})
            except Exception as e:  # noqa: BLE001 - one line, no content
                log(f"keyring: {caller} {method} failed: {type(e).__name__}")
                return self._send(500, {"error": "internal error"})

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

    return Handler


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve_caller(service: Service, sockets_dir: str, caller: str) -> _Server:
    d = os.path.join(sockets_dir, caller)
    os.makedirs(d, mode=0o750, exist_ok=True)
    tok_path = os.path.join(d, "token")
    try:
        with open(tok_path, encoding="utf-8") as f:
            token = f.read().strip()
    except FileNotFoundError:
        token = ""
    if not token:
        token = secrets.token_hex(32)
        fd = os.open(tok_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w") as f:
            f.write(token)
        os.replace(tok_path + ".tmp", tok_path)
    sock = os.path.join(d, "kr.sock")
    if os.path.exists(sock):
        os.unlink(sock)
    srv = _Server(sock, make_handler(service, caller, token))
    os.chmod(sock, 0o660)
    threading.Thread(target=srv.serve_forever, name=f"kr-{caller}", daemon=True).start()
    return srv


def ensure_escrow(kr: Keyring, state=None) -> None:
    """The master key escrowed to the newest recovery public key (§8.2): written when there is none yet, when the
    recovery key changed, or when it holds another master key (a backup from before anything was sealed, restored
    without `krcli restore`: this keyring then made a new one). A changed recovery key first re-locks every stored key
    (krcli.keep_escrow, Keyring.relock), and the generations that leaves behind are retired once contour-seal's status
    no longer lists them (Keyring.retire_relocked). Never while keyring.db holds a key that this master key does not
    open (krcli.write_escrow): the escrow there may be what opens it. Without a recovery key (no genesis yet) nothing
    is written, and the backup holds sealed keys that only this machine's master key opens. What stops it is logged,
    once, and never stops the keyring."""
    import krcli
    if not kr.has_master():
        return
    why = ""
    try:
        # also when the escrow is this key's (it may not be the one needed), and before the recovery key is known: after
        # a restore that is when the owner accepts the heads, and a wrong master key must be heard of sooner
        kr.check_master()
        pub = krcli.recovery_public(kr, state)
        if pub is None:
            kr.escrow_problem = ""
            return
        did = krcli.keep_escrow(kr, pub, state)
        if did == "relocked":
            log("keyring: the recovery code changed: re-locked every stored key and escrowed the new master key")
        elif did:
            log("keyring: escrowed the master key to the recovery key")
        retired = kr.retire_relocked(*krcli.sealed_status())
        if retired:
            log(f"keyring: retired {len(retired)} key generations the re-lock replaced")
    except KeyringError as e:
        why = e.message
    except OSError as e:
        why = f"{type(e).__name__}: {e}"
    if why and why != getattr(kr, "escrow_problem", ""):
        log(f"keyring: the escrow is left as it is: {why}")
    kr.escrow_problem = why


def publish_key(cdir: str) -> None:
    """The keyring's component key (§8.2): P-256, made once in keys/keyring/ (600), its public half published in
    pub/keyring/key.pub for the owner's app to enrol with component.add. Neither directory may be missing silently."""
    import proto as P
    from cryptography.hazmat.primitives import serialization
    kd, pd = os.path.join(cdir, "keys", "keyring"), os.path.join(cdir, "pub", "keyring")
    if not (os.path.isdir(kd) and os.path.isdir(pd)):
        log("keyring: no keys/keyring or pub/keyring directory: not enrolled as a component")
        return
    kp = os.path.join(kd, "key.pem")
    if os.path.exists(kp):
        with open(kp, "rb") as f:
            priv = serialization.load_pem_private_key(f.read(), None)
    else:
        priv = P.new_key()
        fd = os.open(kp + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
        os.replace(kp + ".tmp", kp)
    pub = P.pub_of(priv)
    pp = os.path.join(pd, "key.pub")
    try:
        with open(pp, encoding="utf-8") as f:
            if f.read().strip() == pub:
                return
    except OSError:
        pass
    with open(pp + ".tmp", "w", encoding="utf-8") as f:
        f.write(pub)
    os.replace(pp + ".tmp", pp)


def callers_from(env: str) -> list:
    out = []
    for c in (env or "").split(","):
        c = c.strip()
        if c and all(ch.isalnum() or ch in "-_" for ch in c):
            out.append(c)
    return out


def main() -> int:
    kdir = os.environ.get("KEYRING_DIR", "/keyring")
    kr = Keyring(kdir, defs_path=os.environ.get("CIRCLES_DEFS", "/circles/defs/defs.json"))
    if not kr.has_master():
        # The first start makes the master key, unless sealed keys exist (a restored keyring.db waits for its escrow).
        try:
            kr.init_master()
            log("keyring: made a new master key")
        except KeyringError as e:
            log(f"keyring: {e.message}")
    cdir = os.environ.get("CIRCLES_DIR", "/circles")
    publish_key(cdir)
    ensure_escrow(kr, krchain.sync(kr, cdir, log))
    service = Service(kr, relays=callers_from(os.environ.get("KEYRING_RELAYS", "graph-tools")),
                      profile_pub=os.environ.get("KEYRING_PROFILE_PUB", "/circles/defs/profile.pub"))
    sockets = os.environ.get("KEYRING_SOCKETS", "/sockets")
    for caller in callers_from(os.environ.get("KEYRING_CALLERS", "")):
        serve_caller(service, sockets, caller)
        log(f"keyring: serving {caller}")
    every = int(os.environ.get("KEYRING_SYNC_S") or "60")
    while True:
        time.sleep(every)
        try:
            ensure_escrow(kr, krchain.sync(kr, cdir, log))
        except Exception as e:  # noqa: BLE001
            log(f"keyring: chain sync failed: {type(e).__name__}")


def health() -> int:
    """For the healthcheck: every caller's socket is there."""
    sockets = os.environ.get("KEYRING_SOCKETS", "/sockets")
    ok = all(os.path.exists(os.path.join(sockets, c, "kr.sock")) for c in callers_from(os.environ.get("KEYRING_CALLERS", "")))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(health() if sys.argv[1:] == ["--health"] else main())
