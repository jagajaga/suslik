# SPDX-License-Identifier: AGPL-3.0-only
"""The copies on the Backups page (docs/modules/backup.md "Copies of your backup"; the records are
scripts/backup_copies.py's): what the apps show for each copy, and what they can do with it. The connector service
(scripts/connector.py) routes the requests; the gateway has checked the owner, and his device's signature for the
signed ones (backup.copy.on, backup.copy.pause, backup.copy.delete).

The rclone and restic work runs in the stack's `backup` container, started from the scheduler's container
(`backup.py copy-signin|copy-check|copy`), as Back up now does. This service is the one writer of copies.json.

What no answer holds: a token, an authorization code, rclone's own text, a remote's name or the full account address
(only a masked one). Stdlib only."""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import urllib.parse
from typing import Callable

import backup_copies as bc
import connectors_registry as registry

Refused = registry.Refused
SIGNIN_WAIT_URL_S = 25          # rclone's own listener answers within a few seconds
SIGNIN_TOKEN_WAIT_S = 60        # after the redirect: rclone exchanges the code
SIGNIN_TIMEOUT_S = 15 * 60
CHECK_TIMEOUT_S = 15 * 60       # account + the mirror guard on the place (listing a large folder)
COPY_NOW_EVERY_S = 3600
NOW_FILE = "copies-now.json"    # when Copy now last started, per copy, beside backup-status.json
# rclone's redirect addresses (its own client's), which the device catches or the owner pastes
CATCH = ("http://localhost:53682/", "http://127.0.0.1:53682/")
QUERY_KEYS = {"state", "code", "scope"}
QUERY_VALUE_RE = re.compile(r"^[A-Za-z0-9._~/:+=-]{1,2048}$")   # Google sends its scope as a URL
STATE_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
MARK = "COPYCHECK "
# The provider's consent page rclone sends the owner to (host, path): nothing else is handed to the app.
PROVIDERS = {"dropbox": ("www.dropbox.com", "/oauth2/authorize"), "drive": ("accounts.google.com", "/o/oauth2/auth")}
# What rclone gets, said before he signs in (design H3)
GRANTS = {"dropbox": "Dropbox will ask you to allow rclone, the copying tool Suslik uses. It gets access to your whole "
                     "Dropbox; Suslik only writes its copy into the folder below.",
          "drive": "Google will ask you to allow rclone, the copying tool Suslik uses. It gets access only to the files "
                   "it makes in your Drive."}
ORDINALS = ("Second", "Third", "Fourth", "Fifth")


def check_redirect(value, want_state: str) -> str:
    """The query rclone's listener gets, rebuilt from the address the device caught (or he pasted): only rclone's own
    redirect address, only state, code (and Google's scope), the state the sign-in handed out. Anything else is
    refused: this never forwards a request anywhere else."""
    if not isinstance(value, str) or len(value) > 4096:
        raise Refused(400, "bad_redirect", "That isn't the address your browser showed after you allowed it.")
    v = value.strip()
    base = next((c for c in CATCH if v.startswith(c + "?")), None)
    if base is None:
        raise Refused(400, "bad_redirect", "That isn't the address your browser showed after you allowed it.")
    try:
        pairs = urllib.parse.parse_qsl(v[len(base) + 1:], keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise Refused(400, "bad_redirect", "That isn't the address your browser showed after you allowed it.") from None
    got = dict(pairs)
    if "error" in got:
        raise Refused(400, "denied", "The sign-in was not allowed. Start it again if you meant to allow it.")
    if len(got) != len(pairs) or not {"state", "code"} <= set(got) <= QUERY_KEYS:
        raise Refused(400, "bad_redirect", "That isn't the address your browser showed after you allowed it.")
    if not all(QUERY_VALUE_RE.match(x) for x in got.values()):
        raise Refused(400, "bad_redirect", "That isn't the address your browser showed after you allowed it.")
    if got["state"] != want_state:
        raise Refused(400, "stale", "That address belongs to another sign-in. Start the sign-in again.")
    return urllib.parse.urlencode([(k, got[k]) for k in ("state", "code", "scope") if k in got])


def provider_url(url: str, kind: str) -> tuple[str, str] | None:
    """(url, state) when rclone's answer is the provider's consent page for this kind, https only."""
    where = PROVIDERS.get(kind)
    try:
        u = urllib.parse.urlsplit(url.strip())
        port = u.port
    except ValueError:
        return None
    state = dict(urllib.parse.parse_qsl(u.query)).get("state", "")
    if (not where or u.scheme != "https" or (u.hostname, u.path) != where or port is not None or u.username
            or not STATE_RE.match(state)):
        return None
    return url.strip(), state


class Copies:
    """The copies' side of the connector service. `exec_backup(argv, timeout) -> (rc, output)` runs
    `python3 scripts/backup.py <argv>` in the scheduler's container; `background(fn)` runs fn in a thread."""

    def __init__(self, state_dir: str | None, settings: Callable[[], dict],
                 exec_backup: Callable[[list[str], int], tuple[int, str]], log: Callable[[str], None],
                 now: Callable[[], float] = time.time, background: Callable[[Callable[[], None]], None] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.state_dir, self.settings = state_dir, settings
        self.exec_backup, self.log, self.now, self.sleep = exec_backup, log, now, sleep
        self.background = background or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.lock = threading.RLock()
        self.signins: dict[str, dict] = {}     # id -> {state, url, oauthState, since, message}
        self.checking: dict[str, float] = {}
        self.running: dict[str, float] = {}    # Copy now this service started and has not seen end

    # ── where ───────────────────────────────────────────────────────────────────────────────────
    @property
    def data_dir(self) -> str:
        return self.settings().get("DATA_DIR") or ""

    def enabled(self) -> bool:
        s = self.settings()
        return s.get("STACK_LAYOUT") == "hardened" and bool(self.data_dir)

    def _need(self) -> None:
        if not self.enabled():
            raise Refused(501, "not_enabled", "Copies of your backup need the standard layout on this server.")
        if not self.settings().get("BACKUP_REMOTE"):
            raise Refused(409, "not_set_up", "Set up backups first: a copy copies your backup.")

    def mailbox(self, cid: str) -> str:
        return os.path.join(bc.config_dir(self.data_dir), bc.CONF_DIR, f"{cid}.signin")

    def _status(self) -> dict:
        try:
            with open(os.path.join(self.state_dir or "", "backup-status.json"), encoding="utf-8") as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _records(self) -> dict:
        try:
            return bc.load(self.data_dir)
        except (OSError, ValueError):
            raise Refused(500, "unreadable", "The list of copies can't be read on the server just now.") from None

    def _get(self, cid: str) -> tuple[dict, dict]:
        v = self._records()
        rec = bc.find(v, cid) if isinstance(cid, str) else None
        if rec is None:
            raise Refused(404, "unknown", "No such copy.")
        return v, rec

    # ── the view ────────────────────────────────────────────────────────────────────────────────
    def summary(self) -> dict:
        """What BackupSummary gains: {copies, canAddCopy, copyKinds}; {} where copies are not offered."""
        if not self.enabled():
            return {}
        st = self._status()
        try:
            recs = bc.load(self.data_dir)["copies"]
        except (OSError, ValueError):
            recs = []
        copies = [self.view(r, st, i) for i, r in enumerate(recs)]
        return {"copies": copies,
                "canAddCopy": bool(self.settings().get("BACKUP_REMOTE")) and len(recs) < bc.MAX_COPIES,
                "copyKinds": [{"kind": k, "title": bc.KINDS[k]["title"]} for k in bc.OFFERED]}

    def view(self, rec: dict, st: dict | None = None, index: int = 0) -> dict:
        st = self._status() if st is None else st
        cid, kind = rec["id"], rec["kind"]
        run = (st.get("copies") or {}).get(cid) if isinstance(st.get("copies"), dict) else None
        run = run if isinstance(run, dict) else {}
        with self.lock:
            signin = dict(self.signins.get(cid) or {})
            checking = cid in self.checking
            running_since = self.running.get(cid)
        if running_since is None and isinstance(run.get("runningSince"), int):
            running_since = run["runningSince"]
        last = run.get("lastRun") if isinstance(run.get("lastRun"), dict) else None
        check = rec.get("check") if isinstance(rec.get("check"), dict) else {}
        needs_signin = bc.KINDS.get(kind, {}).get("signin") is not None
        signed_in = not needs_signin or bc.read_conf(self.data_dir, cid) is not None
        title = rec.get("title") or kind
        login = None
        if rec["state"] == "on":
            state = "failed" if last and not last.get("ok") else "on"
            detail = (run.get("why") if state == "failed" and isinstance(run.get("why"), str) else
                      "Copied every night after the backup." if last else "On: the first copy starts now.")
            actions = ["now", "pause", "remove"]
        elif rec["state"] == "paused":
            state, detail, actions = "paused", "Paused: no copy is made until you resume it.", ["resume", "remove"]
        elif signin.get("state") in ("starting", "open_url", "waiting"):
            state = "signing_in"
            detail = signin.get("message") or "Allow it in your browser, then come back to Suslik."
            if signin.get("state") == "open_url":
                login = {"kind": "oauth2", "state": "open_url", "detail": detail, "fields": [], "url": signin["url"],
                         "catch": list(CATCH),
                         "input": {"name": "redirect", "label": "The address your browser shows after you allow it",
                                   "secret": True}}
            actions = ["signin", "remove"]
        elif checking or signin.get("state") == "exchanging":
            state, detail, actions = "checking", f"Checking {title}: the account and the folder.", ["remove"]
        elif not signed_in:
            failed = signin.get("message") if signin.get("state") == "failed" else None
            state = "needs_signin"
            detail = failed or f"Not on yet: sign in to {title}, then turn it on."
            actions = ["signin", "remove"]
        elif check.get("verdict") in ("new", "ok") and check.get("head") == bc.head(rec, self.data_dir):
            state = "ready"
            detail = ("This folder already holds this backup: only what changed is copied." if check["verdict"] == "ok"
                      else "The folder is empty: the first copy uploads the whole backup.")
            actions = ["on", "signin", "remove"] if needs_signin else ["on", "remove"]
        elif check.get("verdict"):
            state, detail = "refused", check.get("why") or "This place can't take the copy."
            actions = ["signin", "remove"] if needs_signin else ["remove"]
        else:
            state, detail, actions = "checking", f"Checking {title}: the account and the folder.", ["remove"]
        place = (f"{title} ▸ {rec['folder']}" if kind in ("dropbox", "drive") else
                 "This server's disk" if kind == "folder" or rec.get("backend") == "local" else title)
        return {"id": cid, "kind": kind, "title": title,
                "label": f"{ORDINALS[min(index, len(ORDINALS) - 1)]} copy: {title}",
                "place": place, "account": rec.get("account"), "madeBy": rec.get("madeBy", "app"),
                "state": state, "detail": detail,
                "lastRun": {"at": last.get("at"), "ok": bool(last.get("ok"))} if last and isinstance(last.get("at"), int) else None,
                "lastOk": run.get("lastOk") if isinstance(run.get("lastOk"), int) else None,
                "running": {"since": int(running_since)} if running_since is not None else None,
                "copyNowAfter": self._now_after(cid),
                "signin": {"login": login} if needs_signin else None,
                "head": bc.head(rec, self.data_dir) if state == "ready" else None,
                "grant": GRANTS.get(kind),
                "actions": actions,
                # the actions that need his device's signature (remove is the add-on's own signed connector.delete)
                "signed": [a for a in actions if a in ("on", "pause")]}

    # ── changing one before it is on, and resuming one ──────────────────────────────────────────
    def set_folder(self, cid: str, body) -> dict:
        self._need()
        v, rec = self._get(cid)
        b = body if isinstance(body, dict) else {}
        if "on" in b:
            if b.get("on") is not True or len(b) != 1 or rec["state"] != "paused":
                raise Refused(400, "signed_required", "Turning a copy on, or pausing it, is a signed change.")
            rec["state"] = "on"
            bc.save(self.data_dir, v)
            self._addon_on(cid)
            self.log(f"copies: {cid} resumed")
            return self.view(rec)
        if set(b) != {"folder"}:
            raise Refused(400, "bad_request", "Send folder, or on: true to resume a paused copy.")
        if rec["state"] != "new" or rec.get("adoptedFrom"):
            raise Refused(409, "wrong_state", "The folder of a copy that is on can't change. Add another copy instead.")
        try:
            rec["folder"] = bc.check_folder(rec["kind"], b["folder"])
        except bc.Refused as e:
            raise Refused(400, e.code, str(e)) from None
        rec.pop("check", None)
        bc.save(self.data_dir, v)
        if bc.KINDS[rec["kind"]]["signin"] is None or bc.read_conf(self.data_dir, cid) is not None:
            self._start_check(cid)
        return self.view(rec)

    # ── signing in (C4) ─────────────────────────────────────────────────────────────────────────
    def start_signin(self, cid: str) -> dict:
        self._need()
        _, rec = self._get(cid)
        kind = bc.KINDS.get(rec["kind"])
        if not kind or kind["signin"] != "rclone":
            raise Refused(400, "no_signin", "This copy has nothing to sign in to.")
        if rec["state"] != "new" or rec.get("adoptedFrom"):
            raise Refused(409, "wrong_state", "Pause and remove this copy, then add it again to use another account.")
        self.cancel_signin(cid, quiet=True)
        box = self.mailbox(cid)
        shutil.rmtree(box, ignore_errors=True)
        os.makedirs(box, mode=0o700)
        with self.lock:
            self.signins[cid] = {"state": "starting", "since": self.now()}
        rc, _ = self.exec_backup(["copy-signin", cid], 120)
        if rc != 0:
            self._signin_failed(cid, "The sign-in couldn't start on the server. Try again in a minute.")
            raise Refused(502, "signin_failed", "The sign-in couldn't start on the server. Try again in a minute.")
        deadline = self.now() + SIGNIN_WAIT_URL_S
        while self.now() < deadline:
            got = self._read(os.path.join(box, "url"))
            if got is not None:
                found = provider_url(got, rec["kind"])
                if found is None:
                    break
                with self.lock:
                    self.signins[cid] = {"state": "open_url", "url": found[0], "oauthState": found[1],
                                         "since": self.now(), "message": "Allow it in your browser, then come back to Suslik."}
                self.background(lambda: self._expire(cid, found[1]))
                return self.view(rec)
            if os.path.exists(os.path.join(box, "failed")):
                break
            self.sleep(0.5)
        self._signin_failed(cid, "The sign-in couldn't start on the server. Try again in a minute.")
        raise Refused(502, "signin_failed", "The sign-in couldn't start on the server. Try again in a minute.")

    def signin_input(self, cid: str, body) -> dict:
        self._need()
        _, rec = self._get(cid)
        b = body if isinstance(body, dict) else {}
        values = b.get("values") if isinstance(b.get("values"), dict) else {}
        with self.lock:
            s = dict(self.signins.get(cid) or {})
        if s.get("state") != "open_url":
            raise Refused(409, "wrong_state", "No sign-in is waiting. Start it again.")
        query = check_redirect(values.get("redirect"), s["oauthState"])
        box = self.mailbox(cid)
        with self.lock:
            self.signins[cid] = {"state": "exchanging", "since": self.now()}
        bc._write_private(os.path.join(box, "redirect"), query)
        self.background(lambda: self._finish_signin(cid))
        return self.view(rec)

    def _finish_signin(self, cid: str) -> None:
        box = self.mailbox(cid)
        deadline = self.now() + SIGNIN_TOKEN_WAIT_S
        token = None
        while self.now() < deadline:
            token = self._read(os.path.join(box, "token"))
            if token is not None or os.path.exists(os.path.join(box, "failed")):
                break
            self.sleep(0.5)
        shutil.rmtree(box, ignore_errors=True)
        try:
            parsed = json.loads(token) if token else None
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict) or not parsed.get("access_token"):
            self._signin_failed(cid, "The sign-in didn't finish: the place didn't give Suslik access. Try again.")
            return
        try:
            v, rec = self._get(cid)
        except Refused:
            return                                  # removed meanwhile
        kind = bc.KINDS[rec["kind"]]
        lines = [f"[{cid}]", f"type = {kind['backend']}", f"token = {json.dumps(parsed, separators=(',', ':'))}"]
        if rec["kind"] == "drive":
            lines.append("scope = drive.file")
        bc.write_conf(self.data_dir, cid, "\n".join(lines) + "\n")
        rec.pop("check", None)
        rec["account"] = None
        bc.save(self.data_dir, v)
        with self.lock:
            self.signins.pop(cid, None)
        self.log(f"copies: {cid} signed in")
        self._start_check(cid)

    def _expire(self, cid: str, oauth_state: str) -> None:
        self.sleep(SIGNIN_TIMEOUT_S)
        with self.lock:
            s = self.signins.get(cid) or {}
            if s.get("oauthState") == oauth_state and s.get("state") == "open_url":
                self.signins[cid] = {"state": "failed", "message": "The sign-in waited 15 minutes and stopped. "
                                                                    "Start it again when you're ready."}
        self._cancel_box(cid)

    def cancel_signin(self, cid: str, quiet: bool = False) -> dict | None:
        with self.lock:
            had = self.signins.pop(cid, None)
        self._cancel_box(cid)
        if quiet:
            return None
        _, rec = self._get(cid)
        if had:
            self.log(f"copies: {cid} sign-in stopped")
        return self.view(rec)

    def _cancel_box(self, cid: str) -> None:
        box = self.mailbox(cid)
        if os.path.isdir(box):
            try:
                bc._write_private(os.path.join(box, "cancel"), "")
            except OSError:
                pass

    def _signin_failed(self, cid: str, message: str) -> None:
        with self.lock:
            self.signins[cid] = {"state": "failed", "message": message}
        self._cancel_box(cid)

    @staticmethod
    def _read(path: str) -> str | None:
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read(1 << 16)
            return text if text.strip() else None
        except (FileNotFoundError, IsADirectoryError):
            return None

    # ── checking the place (C5) ─────────────────────────────────────────────────────────────────
    def _start_check(self, cid: str) -> None:
        with self.lock:
            if cid in self.checking:
                return
            self.checking[cid] = self.now()
        self.background(lambda: self._check(cid))

    def _check(self, cid: str) -> None:
        try:
            rc, out = self.exec_backup(["copy-check", cid], CHECK_TIMEOUT_S)
            got = None
            for line in reversed(out.splitlines()):
                if line.startswith(MARK):
                    try:
                        got = json.loads(line[len(MARK):])
                    except ValueError:
                        got = None
                    break
            v, rec = self._get(cid)
            if rec["state"] != "new":
                return
            if not isinstance(got, dict) or got.get("verdict") not in ("new", "ok", "refused", "unchecked"):
                got = {"verdict": "unchecked", "why": "The place couldn't be checked just now. Sign in again or try later."}
            account = got.get("account")
            rec["account"] = account if isinstance(account, str) and "@" in account and len(account) < 255 else None
            why = got.get("why") if isinstance(got.get("why"), str) else ""
            rec["check"] = {"verdict": got["verdict"], "why": why[:400], "at": int(self.now()),
                            "head": bc.head(rec, self.data_dir)}
            bc.save(self.data_dir, v)
            self.log(f"copies: {cid} checked: {got['verdict']}")
        except Refused:
            pass
        finally:
            with self.lock:
                self.checking.pop(cid, None)

    # ── signed (C6) ─────────────────────────────────────────────────────────────────────────────
    def signed_on(self, cid: str, head: str) -> str:
        self._need()
        v, rec = self._get(cid)
        if rec["state"] != "new":
            raise Refused(409, "wrong_state", "This copy is on already.")
        check = rec.get("check") if isinstance(rec.get("check"), dict) else {}
        now_head = bc.head(rec, self.data_dir)
        if check.get("verdict") not in ("new", "ok") or check.get("head") != now_head:
            raise Refused(409, "not_ready", "This copy isn't ready to be turned on: sign in and let Suslik check it.")
        if not isinstance(head, str) or head != now_head:
            raise Refused(409, "stale", "The copy changed since you looked at it. Look again, then turn it on.")
        rec["state"], rec["everOn"] = "on", True
        bc.save(self.data_dir, v)
        self._addon_on(cid)
        self.log(f"copies: {cid} turned on")
        try:
            self.copy_now(cid, first=True)
        except Refused:
            pass                                    # a backup runs now: the night copies it
        return f"{rec.get('title', 'The copy')} is on. The first copy starts now; then every night after the backup."


    def signed_pause(self, cid: str) -> str:
        """The signed backup.copy.pause: no copy is made until Resume. Pausing lowers protection, so for a copy it is
        signed, unlike other add-ons' pause (the design's one exception for this recipe)."""
        self._need()
        _, rec = self._get(cid)
        if rec["state"] != "on":
            raise Refused(409, "wrong_state", "This copy isn't on.")
        bc.pause(cid, data_dir=self.data_dir)
        try:
            os.unlink(os.path.join(self.state_dir or "", "connectors", cid, "on"))
        except FileNotFoundError:
            pass
        self.log(f"copies: {cid} paused")
        return "Paused. No copy is made until you resume it."

    def _addon_on(self, cid: str) -> None:
        """The add-on's own on mark (connectors/<id>/on), which its pause took away: on again with the copy."""
        base = os.path.join(self.state_dir or "", "connectors", cid)
        if self.state_dir and os.path.isfile(os.path.join(base, "definition.json")):
            fd = os.open(os.path.join(base, "on"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.close(fd)

    # ── Copy now ────────────────────────────────────────────────────────────────────────────────
    def _now_state(self) -> dict:
        try:
            with open(os.path.join(self.state_dir or "", NOW_FILE), encoding="utf-8") as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _now_after(self, cid: str) -> int | None:
        last = self._now_state().get(cid)
        if isinstance(last, (int, float)) and self.now() < last + COPY_NOW_EVERY_S:
            return int(last + COPY_NOW_EVERY_S)
        return None

    def copy_now(self, cid: str, first: bool = False) -> dict:
        self._need()
        _, rec = self._get(cid)
        if rec["state"] != "on":
            raise Refused(409, "off", "Turn this copy on first.")
        st = self._status()
        with self.lock:
            if cid in self.running or any(self.running.values()) or st.get("running_since"):
                raise Refused(409, "running", "A backup or a copy is running now. The result shows here when it's done.")
            after = None if first else self._now_after(cid)
            if after is not None:
                raise Refused(429, "too_soon", "This copy was started less than an hour ago. Try again later.",
                              retryAfterSec=max(1, int(after - self.now())))
            since = self.now()
            self.running[cid] = since
            marks = self._now_state()
            marks[cid] = int(since)
            if self.state_dir:
                tmp = os.path.join(self.state_dir, NOW_FILE + ".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(marks, f)
                os.replace(tmp, os.path.join(self.state_dir, NOW_FILE))

        def run() -> None:
            rc = None
            try:
                rc, _ = self.exec_backup(["copy", cid], 9 * 3600)
            finally:
                self.log(f"copies: copy now {cid}: exit {rc}")
                with self.lock:
                    self.running.pop(cid, None)
        self.background(run)
        self.log(f"copies: copy now {cid} started from the app")
        return {"started": True, "since": int(since)}

    # ── the assistant's list (no account, no folder) ────────────────────────────────────────────
    def brief(self) -> list[dict]:
        if not self.enabled():
            return []
        st = self._status()
        out = []
        for i, rec in enumerate(self._records()["copies"]):
            v = self.view(rec, st, i)
            out.append({"id": v["id"], "title": v["title"], "state": v["state"], "detail": v["detail"],
                        "lastRun": v["lastRun"]})
        return out

    # ── the connector service's routes: /v1/backup/copies[/<id>[/...]] ──────────────────────────
    def route(self, method: str, rest: list[str], body: dict) -> tuple[int, dict]:
        """(status, answer). `signed/<verb>` is only ever called by the gateway after it checked his device's
        signature (suslik/src/connect.js connectorOp); the gateway's own routes never reach it."""
        if not rest:
            if method == "GET":
                return 200, {"copies": self.summary().get("copies", [])}
        cid = rest[0]
        if not isinstance(cid, str) or not bc.ID_RE.match(cid):
            raise Refused(404, "unknown", "No such copy.")
        tail = rest[1:]
        if tail == [] and method == "GET":
            _, rec = self._get(cid)
            return 200, self.view(rec, None, self._index(cid))
        if tail == [] and method == "PUT":
            return 200, self.set_folder(cid, body)
        if tail == ["signin"] and method == "POST":
            return 200, self.start_signin(cid)
        if tail == ["signin"] and method == "DELETE":
            return 200, self.cancel_signin(cid) or {}
        if tail == ["signin", "input"] and method == "POST":
            return 200, self.signin_input(cid, body)
        if tail == ["now"] and method == "POST":
            return 202, self.copy_now(cid)
        if tail[:1] == ["signed"] and method == "POST" and len(tail) == 2:
            verb = tail[1]
            if verb == "on":
                return 200, {"message": self.signed_on(cid, body.get("head"))}
            if verb == "pause":
                return 200, {"message": self.signed_pause(cid)}
        raise Refused(404, "not_found", "not found")

    def _index(self, cid: str) -> int:
        try:
            return [c["id"] for c in self._records()["copies"]].index(cid)
        except ValueError:
            return 0
