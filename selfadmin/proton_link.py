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
                out = json.loads(f.readline(512 * 1024 if action == "picker" else 8192))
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
        self.picker = None
        self.error = ""
        self.count_key = None
        self.count_detail = ""
        self.count_until = 0
        self.counting = False

    @staticmethod
    def _connection_key(provider):
        # Replacement installs a new file. Never carry totals across vaults.
        stat = os.stat(provider.pat_path())
        return stat.st_dev, stat.st_ino, stat.st_ctime_ns

    def _count_items(self, provider, key):
        from . import vaults
        detail = "Connected. Item counts unavailable."
        ttl = 60
        try:
            with store.Lock():
                if self._connection_key(provider) != key:
                    return
                provider.ensure_session()
            active, logins, trash = provider.item_counts()
            detail = (f"Connected · {active:,} active item{'s' if active != 1 else ''}\n"
                      f"{logins:,} login{'s' if logins != 1 else ''} · {active - logins:,} other · {trash:,} in Trash")
            ttl = 900
        except (OSError, ValueError, vaults.ProviderError):
            pass
        finally:
            with self.lock:
                self.counting = False
                if self.count_key == key:
                    self.count_detail = detail
                    self.count_until = time.monotonic() + ttl

    def _connected_detail(self):
        from . import passvault
        provider = passvault.provider()
        try:
            key = self._connection_key(provider)
        except OSError:
            return "Connected to your selected vault."
        if self.count_key != key:
            self.count_key, self.count_detail, self.count_until = key, "", 0
        # The app polls. Keep slow CLI calls off the status socket and coalesce readers.
        if not self.counting and time.monotonic() >= self.count_until:
            self.counting = True
            threading.Thread(target=self._count_items, args=(provider, key), daemon=True).start()
        return self.count_detail or "Connected. Counting items…"

    def status(self):
        from . import logins
        # Allow concurrent readers to finish, but never make a short status
        # poll wait for pass-cli to start or verify a token under this lock.
        if not self.lock.acquire(timeout=0.05):
            return {"state": "connecting", "detail": "Checking Proton Pass access…"}
        try:
            field = logins.proton_field()
            if not field:
                return {}
            primary = store.cfg("PROTON_PASS_PRIMARY") == "on"
            # A change uses a temporary browser session alongside the saved
            # connection. Show its picker until the change finishes or is cancelled.
            if self.current and self.picker:
                if self.picker["selected"]:
                    return {"state": "connecting", "detail": "Checking read-only access…"}
                return {"state": "connecting", "choose": True, "detail": "Signed in. Choose a vault to connect."}
            if self.current:
                return {"state": "connecting", "detail": "Finish signing in at Proton, then return to Suslik."}
            if field["set"]:
                if self.error and primary:
                    return {"state": "connected", "detail": "Vault unchanged. " + self.error}
                return {"state": "connected", "detail": self._connected_detail() if primary else "Connected to the shared vault."}
            if self.error:
                return {"state": "failed", "detail": self.error}
            return {"state": "needs_signin", "detail": "Sign in with your main Proton account." if primary
                    else "Sign in with the account that can read the shared vault."}
        finally:
            self.lock.release()

    def cancel(self):
        with self.lock:
            job, self.current = self.current, None
            if self.picker:
                self.picker["event"].set()
                self.picker = None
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
            if store.cfg("PROTON_PASS_PRIMARY") != "on" and self.status().get("state") == "connected":
                return {"error": "Already linked. Disconnect first to change accounts."}
            if self.current:
                if self.current[0] != device:
                    return {"error": "Finish or cancel the sign-in on your other device first."}
                if self.picker and not self.picker["selected"]:
                    return {"ticket": self.picker["ticket"]}
                if self.current[1].poll() is None:
                    return {"url": self.current[2]}
                return {"error": "Checking vault access. Please wait."}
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
            self.picker = None
            self.current = (device, proc, url)
            self.error = ""
            threading.Thread(target=self.finish, args=(self.current, p, tmp, env), daemon=True).start()
            return {"url": url}

    def pick(self, body):
        """One short-lived capability issued only to the phone that started login."""
        from . import execute
        with self.lock:
            p = self.picker
            if (not p or not isinstance(body, dict) or not isinstance(body.get("ticket"), str)
                    or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", body["ticket"])
                    or not secrets.compare_digest(p["ticket"], body["ticket"])
                    or time.monotonic() >= p["expires"] or execute.locked()):
                return {"state": "expired"}
            if not self.current:
                # The previous vault can still be connected after a failed change.
                # Report the outcome of this ticket to the browser.
                if self.error:
                    return {"state": "failed", "detail": self.error}
                return self.status()
            if p["selected"]:
                return {"state": "checking"}
            choice = body.get("choice")
            if choice == "cancel":
                self.cancel()
                return {"state": "cancelled"}
            if choice is None:
                return {"state": "choose", "vaults": [
                    {"key": k, "name": label} for k, (_, label) in p["options"].items()]}
            if not isinstance(choice, str) or choice not in p["options"]:
                return {"state": "invalid"}
            p["selected"] = p["options"][choice][0]
            p["options"].clear()
            p["event"].set()
            return {"state": "checking"}

    def choose(self, job, rows):
        with self.lock:
            if self.current is not job:
                return None
            p = self.picker = {
                "ticket": secrets.token_urlsafe(32), "expires": time.monotonic() + TIMEOUT,
                "event": threading.Event(), "selected": None,
                "options": {secrets.token_urlsafe(12): row for row in rows},
            }
        if not p["event"].wait(TIMEOUT):
            return None
        with self.lock:
            if self.current is not job or not p["selected"]:
                return None
            p["expires"] = time.monotonic() + TIMEOUT
            return p["selected"]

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
                error = "Proton could not list your vaults. No access was saved."
                try:
                    rows = provider.vault_choices(env, scoped=False)
                    error = "Vault selection expired. Sign in again to choose a vault."
                    share = self.choose(job, rows)
                    if not share:
                        return
                    target = (f"--share-id={share}",)
                except vaults.VaultNotFound as exc:
                    error = str(exc)
                    return
            else:
                error = "Check that the vault is shared with this account. You can also use a token in Secrets."
                provider._list(provider.vault(), extra_env=env)
                target = ("--vault-name", provider.vault())
            with self.lock:
                if self.current is not job or execute.locked():
                    return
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
                        if self.picker:
                            self.picker["options"].clear()
                            self.picker["selected"] = None

    def request(self, action, device):
        from . import logins, ops
        if not logins.proton_addon() or not ops.enabled():
            return {}
        if action == "picker":
            return self.pick(device)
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
