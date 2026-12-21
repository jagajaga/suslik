# SPDX-License-Identifier: AGPL-3.0-only
"""Owner-only Proton browser sign-in. Only selfadmin runs pass-cli or sees its session.

Connect requests a one-use URL over a local socket. The public status never includes
that URL. After login, exchange the temporary session for a viewer token on one vault.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import select
import socket
import socketserver
import subprocess
import tempfile
import threading
import time

from . import store

LOGIN_URL = re.compile(rb"https://account\.proton\.me/desktop/login\?app=[a-zA-Z0-9_-]+#[^\s\x00-\x1f<>\x7f]{12,2048}")
TIMEOUT = 300


def _address(fd):
    # A Linux sockaddr_un path is limited to 107 bytes, including the owner's data root.
    return f"/proc/self/fd/{fd}/proton.sock"


def call(action="status", device=""):
    """Local client. Only the response to an explicit start carries a URL."""
    fd = os.open(store.state_dir(), os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(0.6 if action == "status" else 14)
            sock.connect(_address(fd))
            sock.sendall(json.dumps({"action": action, "device": device}).encode() + b"\n")
            with sock.makefile("rb") as f:
                out = json.loads(f.readline(8192))
            if out.get("url") and (action != "start" or not LOGIN_URL.fullmatch(out["url"].encode())):
                raise ValueError("Unexpected login address")
            return out
    finally:
        os.close(fd)


def _read_url(proc):
    raw = b""
    until = time.monotonic() + 10
    while len(raw) < 16384 and select.select([proc.stdout], [], [], max(0, until - time.monotonic()))[0]:
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            break
        raw += chunk
        # Wait for the complete line, even when the fragment spans two reads.
        for line in raw.split(b"\n")[:-1]:
            match = LOGIN_URL.search(line)
            if match:
                return match.group().decode("ascii")
    raise ValueError("No sign-in link")


class Login:
    def __init__(self):
        self.lock = threading.RLock()
        self.current = None
        self.error = ""

    def status(self):
        from . import logins
        field = logins.proton_field()
        if not field:
            return {}
        primary = store.cfg("PROTON_PASS_PRIMARY") == "on"
        with self.lock:
            if field["set"]:
                return {"state": "connected", "detail": "Connected to your primary vault." if primary else "Connected to the shared vault."}
            if self.current:
                return {"state": "connecting", "detail": "Finish signing in at Proton, then return to Suslik."}
            if self.error:
                return {"state": "failed", "detail": self.error}
            return {"state": "needs_signin", "detail": "Sign in with your main Proton account." if primary
                    else "Sign in with the account that can read the shared vault."}

    def cancel(self):
        with self.lock:
            job, self.current = self.current, None
            self.error = ""
            if job and job[1].poll() is None:
                job[1].kill()

    def start(self, device):
        from . import execute, logins, passvault
        if not isinstance(device, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", device):
            return {"error": "Open Proton Pass from your signed-in device."}
        with self.lock:
            if not logins.proton_addon() or execute.locked():
                return {"error": "Login changes are disabled."}
            if self.status().get("state") == "connected":
                return {"error": "Already linked. Disconnect first to change accounts."}
            if self.current:
                if self.current[0] != device:
                    return {"error": "Finish or cancel the sign-in on your other device first."}
                if self.current[1].poll() is None:
                    return {"url": self.current[2]}
                return {"error": "Checking access to the shared vault. Please wait."}
            p = passvault.provider()
            tmp = tempfile.TemporaryDirectory(dir="/dev/shm")
            env = {"HOME": tmp.name, "PROTON_PASS_SESSION_DIR": tmp.name, "NO_COLOR": "1"}
            proc = None
            try:
                proc = subprocess.Popen([p.binary(), "login"], env={**p.env(), **env}, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                url = _read_url(proc)
            except (OSError, ValueError):
                if proc:
                    proc.kill()
                    proc.communicate()
                tmp.cleanup()
                self.error = "Proton did not return a sign-in link. Try again."
                return {"error": self.error}
            self.current = (device, proc, url)
            self.error = ""
            threading.Thread(target=self.finish, args=(self.current, p, tmp, env), daemon=True).start()
            return {"url": url}

    def finish(self, job, provider, tmp, env):
        from . import execute, logins, ops, vaults
        proc = job[1]
        error = "Proton sign-in did not finish. Try again or use a vault token in Secrets."
        try:
            proc.communicate(timeout=TIMEOUT)
            if proc.returncode:
                return
            with self.lock:
                if self.current is not job:
                    return
            if provider.primary_mode():
                error = "Proton could not identify your primary vault. No access was saved."
                try:
                    target = ("--share-id", provider.primary_share(env, scoped=False))
                except vaults.VaultNotFound as exc:
                    error = str(exc)
                    return
            else:
                error = "Check that the vault is shared with this account. You can also use a token in Secrets."
                provider._list(provider.vault(), extra_env=env)
                target = ("--vault-name", provider.vault())
            name = "suslik-" + secrets.token_hex(6)
            error = "Proton could not create the access token. Check your Pass subscription and token limit."
            rc, output = provider.cli("pat", "create", "--name", name, "--expiration", "3m", extra_env=env)
            token = re.search(r"pst_[a-zA-Z0-9_+/=-]+::[a-zA-Z0-9_+/=-]+", output)
            if rc or not token:
                return
            with self.lock:
                if self.current is not job:
                    return
            error = "Proton could not grant Viewer access to this vault."
            rc, _ = provider.cli("pat", "access", "grant", "--personal-access-token-name", name,
                                 *target, "--role", "viewer", extra_env=env)
            if rc:
                return
            # The signed Secrets path takes the same lock. Never let a late browser
            # callback undo an explicit disconnect or replace another credential.
            with store.Lock(), self.lock:
                if self.current is not job or execute.locked() or self.status().get("state") != "connecting":
                    return
                host = ops.Ops()
                error = "Suslik could not verify the new token against the selected vault."
                logins.change_proton(host, token.group(), from_link=True)
                host.audit("-", "owner:app", "app_proton_pass", "", "connected by link")
                error = ""
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            error = "This link expired. Tap Sign in with Proton for a new one."
        except (OSError, ValueError, vaults.ProviderError):
            pass
        finally:
            try:
                if proc.returncode == 0:
                    provider.cli("logout", extra_env=env, timeout=10)
            except (OSError, vaults.ProviderError):
                pass
            finally:
                tmp.cleanup()
                with self.lock:
                    if self.current is job:
                        self.current, self.error = None, error

    def request(self, action, device):
        from . import logins, ops
        if not logins.proton_addon() or not ops.enabled():
            return {}
        if action == "start":
            return self.start(device)
        if action == "cancel":
            self.cancel()
        elif action == "disconnect":
            with store.Lock():
                self.cancel()
                host = ops.Ops()
                logins.change_proton(host, None)
                host.audit("-", "owner:app", "app_proton_pass", "", "disconnected")
        return self.status()


login = Login()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            data = json.loads(self.rfile.readline(512))
            out = login.request(data["action"], data.get("device"))
            self.wfile.write(json.dumps(out).encode() + b"\n")
        except Exception:
            # Never include CLI output, the login link, or any request in logs.
            return


def serve():
    from . import logins
    if not logins.proton_addon():
        return
    store.ensure_dirs()
    fd = os.open(store.state_dir(), os.O_DIRECTORY)
    try:
        path = _address(fd)
        if os.path.lexists(path):
            os.unlink(path)
        server = socketserver.ThreadingUnixStreamServer(path, Handler)
        os.chmod(path, 0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server
    finally:
        os.close(fd)
