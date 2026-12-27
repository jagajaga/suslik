# SPDX-License-Identifier: AGPL-3.0-only
"""An add-on that reads a storage service of the owner's (Dropbox) through rclone (docs/modules/dropbox-files.md).

He signs in with rclone's own client, as for a copy of his backup (scripts/copies_page.py): the server holds no OAuth
client and he makes none. The provider sends his browser to rclone's address on his own device
(http://localhost:53682/), where the app takes it and sends it here. Then the add-on is on; nothing else is asked.

When the server has a sign-in to that service already (his backups go there), turning the add-on on uses it.

    MYBOT_STATE_DIR/cloud/<place>/rclone.conf   the sign-in, mode 600: one remote named `files`; only the add-on's
                                                service mounts it, with `key`, which connectors-proxy sends it
    MYBOT_STATE_DIR/mcp-custom/cloud-<place>.*  the proxy's route to the service, and that key
    DATA_DIR/backups/config/signin/<place>/     the mailbox of a sign-in under way (stack/backup/copy-signin.sh)

Nothing here answers or logs a token, a code or rclone's text. Stdlib only."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
import time

import backup_copies as bc
import connectors_registry as registry
import copies_page as cp

Refused = registry.Refused
REMOTE = "files"                # the remote's name in the file the service reads
NOT_STARTED = "The sign-in couldn't start on the server. Try again in a minute."
WAITING = ("Allow it in your browser, then come back to Suslik. If the page says it can't connect after you allowed "
           "it, update the Suslik app and try again.")


class CloudSignin:
    """`conn` is the connector (scripts/connector.py): its host, `exec_backup`, `switch_module`, `up` and `more`."""

    def __init__(self, conn, sleep=time.sleep, background=None):
        self.conn, self.sleep = conn, sleep
        self.background = background or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.lock = threading.RLock()
        self.now: dict[str, dict] = {}          # place -> {state, url, oauthState, message} of what is under way

    # ── where ───────────────────────────────────────────────────────────────────────────────────
    @property
    def data_dir(self) -> str:
        return self.conn.host.settings().get("DATA_DIR") or ""

    def folder(self, place: str) -> str:
        return os.path.join(self.conn.more.base, "cloud", place)

    def conf(self, place: str) -> str:
        return os.path.join(self.folder(place), "rclone.conf")

    def mailbox(self, place: str) -> str:
        return os.path.join(bc.config_dir(self.data_dir), bc.CLOUD_DIR, place)

    @staticmethod
    def handles(d: dict) -> bool:
        return bool(d.get("rclone"))

    # ── what is there ───────────────────────────────────────────────────────────────────────────
    def signed_in(self, place: str) -> bool:
        return os.path.isfile(self.conf(place))

    def is_on(self, place: str) -> bool:
        return place in self._modules() and self.signed_in(place)

    def _modules(self) -> list[str]:
        return [m.strip() for m in self.conn.host.settings().get("MODULES", "").split(",")]

    def existing(self, backend: str) -> str | None:
        """The rclone section of a sign-in the server uses for its backups, renamed for the add-on; None: there is none."""
        if not self.data_dir:
            return None
        try:
            for rec in bc.load(self.data_dir)["copies"]:
                if rec.get("backend") == backend and rec.get("state") != "new":
                    for text in bc.sections(bc.read_conf(self.data_dir, rec["id"]) or "").values():
                        if bc.section_type(text) == backend and "token" in text:
                            return bc.renamed(text, REMOTE)
        except (OSError, ValueError, KeyError):
            pass
        settings = self.conn.host.settings()
        have = bc.sections(bc._read(os.path.join(bc.config_dir(self.data_dir), "rclone.conf")) or "")
        for key in ("BACKUP_REMOTE", "BACKUP_MIRROR"):
            text = have.get((settings.get(key) or "").partition(":")[0], "")
            if bc.section_type(text) == backend and "token" in text:
                return bc.renamed(text, REMOTE)
        return None

    def view(self, d: dict) -> dict:
        """{on, state, detail, login, accounts, actions}: what the add-on's row and sheet show."""
        place, title = d["id"], d["title"]
        with self.lock:
            s = dict(self.now.get(place) or {})
        on, signed = self.is_on(place), self.signed_in(place)
        out = {"on": on, "login": None, "accounts": [{"label": "account", "name": title}] if signed else []}
        step = s.get("state")
        if step == "open_url":
            login = {"kind": "oauth2", "state": step, "detail": s["message"], "fields": [], "url": s["url"],
                     "catch": list(cp.CATCH), "input": {"name": "redirect", "secret": True,
                                                         "label": "The address your browser shows after you allow it"}}
            return {**out, "state": "connecting", "detail": s["message"], "login": login, "actions": []}
        if step in ("starting", "finishing"):
            return {**out, "state": "connecting", "detail": s["message"], "actions": []}
        if on:
            return {**out, "state": "connected", "detail": "The assistant can find and read your files.", "actions": ["off"]}
        ready = signed or self.existing(d["rclone"]["backend"]) is not None
        detail = s.get("message") if step == "failed" else \
            f"Your server is signed in to {title} already. Turn it on and the assistant can read it." if ready else ""
        return {**out, "state": "failed" if step == "failed" else "off", "detail": detail,
                "actions": (["on"] if ready else []) + ([] if signed else ["signin"])}

    # ── signing in ──────────────────────────────────────────────────────────────────────────────
    def _say(self, place: str, state: str, message: str, **more) -> None:
        with self.lock:
            self.now[place] = {"state": state, "message": message, **more}

    def _fail(self, place: str, message: str) -> None:
        self._say(place, "failed", message)
        self._stop(place)

    def _stop(self, place: str) -> None:
        box = self.mailbox(place)
        if os.path.isdir(box):
            try:
                bc._write_private(os.path.join(box, "cancel"), "")
            except OSError:
                pass

    def start(self, d: dict) -> None:
        place = d["id"]
        if not self.data_dir or self.conn.host.settings().get("STACK_LAYOUT") != "hardened":
            raise Refused(501, "not_enabled", "This add-on needs the standard layout on this server.")
        with self.lock:
            if (self.now.get(place) or {}).get("state") in ("starting", "finishing"):
                raise Refused(409, "busy", "It is connecting already.")
        self._stop(place)
        box = self.mailbox(place)
        shutil.rmtree(box, ignore_errors=True)
        os.makedirs(box, mode=0o700)
        self._say(place, "starting", "Asking for the sign-in page.")
        try:
            self.conn.host.fetch_images(["backup"])
            rc, _ = self.conn.exec_backup(["cloud-signin", place, d["rclone"]["backend"]], 120)
        except Exception as e:  # noqa: BLE001 - no image, no Docker: the same answer for him, the reason in the log
            self.conn.log(f"cloud: {place} sign-in: {e.__class__.__name__}: {str(e)[:200]}")
            rc = 1
        found = self._page(d["rclone"]["backend"], box) if rc == 0 else None
        if found is None:
            self._fail(place, NOT_STARTED)
            raise Refused(502, "signin_failed", NOT_STARTED)
        self._say(place, "open_url", WAITING, url=found[0], oauthState=found[1])
        self.background(lambda: self._expire(place, found[1]))

    def _page(self, backend: str, box: str) -> tuple[str, str] | None:
        for _ in range(cp.SIGNIN_WAIT_URL_S * 2):
            got = cp.Copies._read(os.path.join(box, "url"))
            if got is not None:
                return cp.provider_url(got, backend)
            if os.path.exists(os.path.join(box, "failed")):
                return None
            self.sleep(0.5)
        return None

    def _expire(self, place: str, oauth_state: str) -> None:
        self.sleep(cp.SIGNIN_TIMEOUT_S)
        with self.lock:
            s = self.now.get(place) or {}
            waiting = s.get("state") == "open_url" and s.get("oauthState") == oauth_state
        if waiting:
            self._fail(place, "The sign-in waited 15 minutes and stopped. Start it again when you're ready.")

    def waiting(self, place: str) -> bool:
        with self.lock:
            return (self.now.get(place) or {}).get("state") == "open_url"

    def input(self, d: dict, values: dict) -> None:
        place = d["id"]
        with self.lock:
            s = dict(self.now.get(place) or {})
        query = cp.check_redirect(values.get("redirect"), s.get("oauthState", ""))
        self._say(place, "finishing", f"Connecting {d['title']}.")
        bc._write_private(os.path.join(self.mailbox(place), "redirect"), query)
        self.background(lambda: self._finish(d))

    def _finish(self, d: dict) -> None:
        place, box, token = d["id"], self.mailbox(d["id"]), None
        for _ in range(cp.SIGNIN_TOKEN_WAIT_S * 2):
            token = cp.Copies._read(os.path.join(box, "token"))
            if token is not None or os.path.exists(os.path.join(box, "failed")):
                break
            self.sleep(0.5)
        shutil.rmtree(box, ignore_errors=True)
        try:
            got = json.loads(token or "null")
        except ValueError:
            got = None
        if not isinstance(got, dict) or not got.get("access_token"):
            self._fail(place, f"The sign-in didn't finish: {d['title']} didn't give Suslik access. Try again.")
            return
        self._keep(place, f"[{REMOTE}]\ntype = {d['rclone']['backend']}\n"
                          f"token = {json.dumps(got, separators=(',', ':'))}\n")
        self.conn.log(f"cloud: {place} signed in")
        self._connect(d)

    def _keep(self, place: str, section: str) -> None:
        os.makedirs(self.folder(place), mode=0o700, exist_ok=True)
        bc._write_private(self.conf(place), section)
        bc._write_private(os.path.join(self.folder(place), "key"), secrets.token_urlsafe(32))

    def _route(self, place: str, there: bool) -> None:
        """connectors-proxy's way to the service (stack/connectors/proxy.Caddyfile custom_server), with its key."""
        more, name = self.conn.more, f"cloud-{place}"
        route, value = (os.path.join(more.custom_dir(), f"{name}.{ext}") for ext in ("caddy", "value"))
        if there:
            os.makedirs(more.custom_dir(), mode=0o700, exist_ok=True)
            with open(os.path.join(self.folder(place), "key"), encoding="utf-8") as f:
                bc._write_private(value, "Bearer " + f.read().strip())
            bc._write_private(route, f"import custom_server {name} http://{place}.modules:8000 /mcp {place}:8000 Authorization\n")
        else:
            for path in (route, value):
                if os.path.exists(path):
                    os.unlink(path)
        more._restart_proxy()

    def cancel(self, place: str) -> None:
        self._stop(place)
        with self.lock:
            if (self.now.get(place) or {}).get("state") == "open_url":
                self.now.pop(place)

    # ── on and off ──────────────────────────────────────────────────────────────────────────────
    def switch(self, d: dict, on: bool) -> None:
        place = d["id"]
        if not on:
            return self._off(d)
        if not self.signed_in(place):
            section = self.existing(d["rclone"]["backend"])
            if section is None:
                raise Refused(409, "needs_signin", f"Sign in to {d['title']} first.")
            self._keep(place, section)
            self.conn.log(f"cloud: {place} uses the sign-in of the backup")
        self._say(place, "finishing", f"Connecting {d['title']}.")
        self._connect(d)

    def _connect(self, d: dict) -> None:
        """Its service up with the sign-in kept, then the assistant's entry for it, checked from the assistant's side."""
        place = d["id"]
        was_on = place in self._modules()

        def done(ok: bool) -> None:
            self.background(lambda: self._connected(d, ok, was_on))
        try:
            self.conn.switch_module(place, True, done)
        except Exception as e:  # noqa: BLE001 - another switch is running, or this one can't: he reads it and tries again
            self._say(place, "failed", str(e)[:300])

    def _connected(self, d: dict, ok: bool, was_on: bool) -> None:
        place, service = d["id"], d["tools"]["service"]
        why = "" if ok else "Its service didn't start on the server. The server's log says why."
        try:
            if ok and was_on:
                why = self.conn.up([service], recreate=True)            # it reads the sign-in when it starts
            if not why:
                self._route(place, True)
                for _ in range(5):                                      # the service needs a moment to listen
                    why = self.conn.more._gateway_server(service, {"url": f"http://connectors-proxy:8000/x/cloud-{place}/mcp",
                                                                   "transport": "streamable-http", "requestTimeoutMs": 150000})
                    if not why:
                        break
                    self.sleep(3)
            if not why:
                self.conn.more.registry.set_ext_on(place, True)
        except Exception as e:  # noqa: BLE001 - said on the row, never lost in a thread
            self.conn.log(f"cloud: {place}: {e.__class__.__name__}: {str(e)[:200]}")
            why = "It could not be connected. The server's log says why."
        if why:
            self._say(place, "failed", why)
            return
        with self.lock:
            self.now.pop(place, None)
        self.conn.log(f"cloud: {place} connected")

    def _off(self, d: dict) -> None:
        self.cancel(d["id"])
        with self.lock:
            self.now.pop(d["id"], None)
        self.conn.more._gateway_server(d["tools"]["service"], None)
        self._route(d["id"], False)
        self.conn.more.registry.set_ext_on(d["id"], False)
        self.conn.switch_module(d["id"], False)

    def remove(self, d: dict) -> None:
        """Sign out: the add-on off and its sign-in deleted here (the backup's own stays)."""
        self._off(d)
        shutil.rmtree(self.folder(d["id"]), ignore_errors=True)
        self.conn.log(f"cloud: {d['id']} signed out")
