# SPDX-License-Identifier: AGPL-3.0-only
"""Bitwarden (bitwarden.com, bitwarden.eu or a self-hosted Vaultwarden), read with the official
`bw` CLI, ONE collection (default) or ONE folder (`LOGINS_VAULT`, default `Bot`).

What Bitwarden can restrict (docs/modules/logins.md, "Bitwarden and Vaultwarden"):

  * collection (LOGINS_BW_RESTRICT=collection, the default and the recommended setup): a
    SEPARATE Bitwarden account for the server, a member of an organization (the free
    two-person organization is enough; Vaultwarden has no limit) with access to the one
    collection `Bot` only. The SERVER then never sends that account any other item: the
    restriction holds even if this host is compromised. The owner keeps their personal vault
    in their own account.
  * folder (LOGINS_BW_RESTRICT=folder): the owner's own account, items in a folder `Bot`.
    Bitwarden has no folder-scoped credential, so the host's session can decrypt the WHOLE
    vault; only this code limits itself to the folder. Weaker; `status` says so.

Bitwarden has no read-only token scoped to a collection for the password vault (its API keys
sign the whole account in; Secrets Manager is another product), hence the separate account.

Session handling. `scripts/logins login` (the owner, in a terminal) signs in and unlocks; the
master password goes to `bw` in a mode-600 file in `<state>/logins/bitwarden/` that is
deleted right after, never in an argument or an environment variable. The session key `bw`
returns is kept in `<state>/logins/bitwarden/session` (mode 600) and is put into the
environment of each `bw` call (BW_SESSION) and of nothing else; `bw`'s own data
(BITWARDENCLI_APPDATA_DIR) is beside it. No container mounts that directory. The session lasts
until `scripts/logins logout` (or a lock / password change on the account).

Never combine two `bw list` filters: the CLI ORs them. Each item is checked again here.
"""
from __future__ import annotations

import getpass
import hashlib
import io
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import urllib.request
import zipfile

from .base import (Availability, Capabilities, Credentials, ItemNotFound, NotSignedIn, Provider, ProviderError,
                   Status, VaultNotFound, base_env, mask_user, parse_version, private_dir, remove, run,
                   write_private)

TOOL = "bw"
MIN_VERSION = (2023, 1, 0)
ID = re.compile(r"[A-Za-z0-9-]{1,64}")
SESSION = re.compile(r"[A-Za-z0-9+/=]{20,512}")
RELEASES = "https://api.github.com/repos/bitwarden/clients/releases?per_page=40"
DOWNLOADS = "https://github.com/bitwarden/clients/releases/download/"


def totp_from_secret(value: str) -> str:
    """The current code of a plain base32 secret or an otpauth:// URI with the default
    parameters (SHA1, 6 digits, 30 s); '' for anything else (Steam, other algorithms)."""
    import time
    import urllib.parse
    value = (value or "").strip()
    if value.lower().startswith("otpauth://"):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
        if q.get("algorithm", ["SHA1"])[0].upper() != "SHA1" or q.get("digits", ["6"])[0] != "6" \
                or q.get("period", ["30"])[0] != "30":
            return ""
        value = q.get("secret", [""])[0]
    value = value.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z2-7]{16,128}=*", value):
        return ""
    from ..approval import totp
    try:
        return totp(value.rstrip("="), int(time.time() // 30))
    except (ValueError, TypeError):
        return ""


def _json(out: str, kind=(dict, list)):
    """The JSON value in the CLI's output (it may print notices before it)."""
    text = (out or "").strip()
    for start in (0, *[m.start() for m in re.finditer(r"^[\[{]", text, re.M)]):
        try:
            v = json.loads(text[start:])
        except ValueError:
            continue
        if isinstance(v, kind):
            return v
    raise ProviderError("bw returned something that is not JSON")


class Bitwarden(Provider):
    name = "bitwarden"
    title = "Bitwarden / Vaultwarden"
    capabilities = Capabilities(
        supports_totp=True, supports_scoped_tokens=False, supports_vault_restriction=True,
        restriction="the server's with LOGINS_BW_RESTRICT=collection: a separate account that is a member of one "
                    "organization collection only; with =folder only this host's code limits itself (weaker)")
    questions = (
        ("LOGINS_BW_SERVER", "Bitwarden server: empty for bitwarden.com, https://vault.bitwarden.eu, or your "
                             "Vaultwarden's address", ""),
        ("LOGINS_BW_RESTRICT", "Restrict the host to one 'collection' (recommended: a separate account) or one "
                               "'folder' of your own account", "collection"),
        ("LOGINS_VAULT", "Name (or id) of that collection or folder", "Bot"),
    )
    setup_steps = (
        "Recommended: an organization (Bitwarden's free 2-person organization, or any Vaultwarden one) with a "
        "collection named Bot holding only the logins the assistant may use (with the site's address; add the "
        "TOTP secret where the site uses one). No cards.",
        "A separate Bitwarden account for the server, invited to the organization with access to the Bot "
        "collection only (role User, 'Can view'). Turn on its two-step login with an authenticator app.",
        "Self-hosted Vaultwarden or bitwarden.eu: set LOGINS_BW_SERVER to its address.",
        "scripts/logins install-cli     (Bitwarden's open-source bw build to ~/.local/bin, SHA-256 checked)",
        "scripts/logins login           (the server account: e-mail, master password, 2FA code; or --apikey)",
        "scripts/logins check           (sites and masked user names; no secret is shown)",
        "scripts/logins enable",
    )

    # -- configuration
    def restrict(self) -> str:
        r = (self.cfg("LOGINS_BW_RESTRICT", "collection") or "collection").strip().lower()
        if r not in ("collection", "folder"):
            raise ProviderError("LOGINS_BW_RESTRICT must be collection or folder")
        return r

    def server(self) -> str:
        return (self.cfg("LOGINS_BW_SERVER", "") or "").strip().rstrip("/")

    def binary(self) -> str:
        explicit = self.cfg("LOGINS_BW_CLI")
        if explicit:
            return explicit
        return shutil.which(TOOL) or os.path.expanduser("~/.local/bin/bw")

    def home(self) -> str:
        return private_dir("bitwarden")

    def session_path(self) -> str:
        return os.path.join(self.home(), "session")

    def env(self, session: str | None = None, **extra: str) -> dict:
        return base_env(BITWARDENCLI_APPDATA_DIR=private_dir("bitwarden", "appdata"), BW_NOINTERACTION="true",
                        BW_SESSION=session, **extra)

    def cli(self, *args: str, session: str | None = None, extra_env: dict | None = None, timeout: int = 60) -> tuple:
        return run([self.binary(), *args], self.env(session, **(extra_env or {})), TOOL, timeout=timeout)

    # -- the tool
    def available(self) -> Availability:
        b = self.binary()
        try:
            rc, out = self.cli("--version", timeout=30)
        except ProviderError as e:
            return Availability(False, b, detail=str(e))
        v = parse_version(out)
        if rc != 0 or not v:
            return Availability(False, b, detail="bw does not report a version")
        shown = ".".join(map(str, v))
        if v < MIN_VERSION:
            return Availability(False, b, shown, f"bw {'.'.join(map(str, MIN_VERSION))} or newer is needed")
        return Availability(True, b, shown)

    # -- the session
    def _session(self) -> str:
        try:
            with open(self.session_path(), encoding="utf-8") as f:
                key = f.read().strip()
        except OSError:
            return ""
        return key if SESSION.fullmatch(key) else ""

    def _status(self, session: str = "") -> dict:
        rc, out = self.cli("status", session=session or None)
        if rc != 0:
            raise ProviderError("bw status failed")
        st = _json(out, dict)
        return {"status": str(st.get("status", "")), "server": str(st.get("serverUrl") or ""),
                "email": str(st.get("userEmail") or "")}

    def ensure_session(self) -> str:
        key = self._session()
        st = self._status(key)
        if st["status"] == "unauthenticated":
            raise NotSignedIn("the host is not signed in to Bitwarden (scripts/logins login; docs/modules/logins.md)")
        if st["status"] != "unlocked" or not key:
            raise NotSignedIn("the host's Bitwarden vault is locked (the session ended): scripts/logins login")
        if self.server() and st["server"].rstrip("/") != self.server():
            raise ProviderError("the host is signed in to another Bitwarden server than LOGINS_BW_SERVER")
        return key

    def status(self) -> Status:
        try:
            st = self._status(self._session())
        except ProviderError as e:
            return Status(False, vault=self.vault(), detail=str(e))
        where = st["server"] or "bitwarden.com"
        weak = "; folder mode: the session can read the whole vault, only this host's code keeps to the folder" \
            if self.cfg("LOGINS_BW_RESTRICT", "collection") == "folder" else ""
        account = mask_user(st["email"]) if st["email"] else ""
        if st["status"] == "unlocked":
            return Status(True, account, self.vault(), f"server {where}; {self.restrict_label()}{weak}")
        if st["status"] == "locked":
            return Status(False, account, self.vault(), f"locked: scripts/logins login (server {where})")
        return Status(False, "", self.vault(), f"server {where}")

    def restrict_label(self) -> str:
        try:
            return f"one {self.restrict()}"
        except ProviderError as e:
            return str(e)

    def _write_password_file(self, password: str) -> str:
        fd, path = tempfile.mkstemp(prefix=".pw-", dir=self.home())
        os.close(fd)
        os.chmod(path, 0o600)
        write_private(path, password + "\n")
        return path

    def login(self, args: list) -> int:
        a = self.available()
        if not a.ok:
            print(f"bw: {a.detail} (scripts/logins install-cli)", file=sys.stderr)
            return 1
        st = self._status()
        server = self.server()
        if st["status"] == "unauthenticated" and server and st["server"].rstrip("/") != server:
            self.cli("config", "server", server)
            print(f"bw now talks to {server}")
        elif st["status"] != "unauthenticated" and server and st["server"].rstrip("/") != server:
            print("the host is signed in to another server; scripts/logins logout first", file=sys.stderr)
            return 1
        print("Signing the HOST in to Bitwarden. Use the separate account that sees only the Bot collection\n"
              f"(docs/modules/logins.md). Its data stays in {self.home()} (mode 700). Nothing typed here is shown.")
        pwfile = ""
        try:
            if st["status"] == "unauthenticated":
                if "--apikey" in args:
                    cid = getpass.getpass("client_id of the account's API key (input hidden): ").strip()
                    secret = getpass.getpass("client_secret (input hidden): ").strip()
                    rc, _ = self.cli("login", "--apikey", extra_env={"BW_CLIENTID": cid, "BW_CLIENTSECRET": secret},
                                     timeout=120)
                    del secret
                else:
                    email = input("E-mail of the server's Bitwarden account: ").strip()
                    pwfile = self._write_password_file(getpass.getpass("Master password (input hidden): "))
                    code = input("Code from its authenticator app (empty if it has no two-step login): ").strip()
                    two = ["--method", "0", "--code", code] if re.fullmatch(r"\d{6,8}", code) else []
                    rc, _ = self.cli("login", email, "--passwordfile", pwfile, *two, timeout=120)
                if rc != 0:
                    print("signing in failed: wrong e-mail, password or code, or the account needs another "
                          "two-step method (try: scripts/logins login --apikey)", file=sys.stderr)
                    return 1
            if not pwfile:
                pwfile = self._write_password_file(getpass.getpass("Master password, to unlock (input hidden): "))
            rc, out = self.cli("unlock", "--raw", "--passwordfile", pwfile, timeout=120)
            key = (out or "").strip()
            del out
            if rc != 0 or not SESSION.fullmatch(key):
                print("unlocking failed (wrong master password?)", file=sys.stderr)
                return 1
            write_private(self.session_path(), key + "\n")
            del key
        finally:
            if pwfile:
                remove(pwfile)
        st = self.status()
        print(f"signed in as {st.account or '(account)'}: {st.detail}. Next: scripts/logins check")
        return 0 if st.signed_in else 1

    def logout(self) -> None:
        key = self._session()
        for args in (("lock",), ("logout",)):
            try:
                self.cli(*args, session=key or None)
            except ProviderError:
                pass
        remove(self.session_path())
        shutil.rmtree(os.path.join(self.home(), "appdata"), ignore_errors=True)

    # -- the vault
    def _scope(self, vault: str, key: str) -> tuple:
        """(kind, id) of the configured collection or folder."""
        kind = self.restrict()
        rc, out = self.cli("list", "collections" if kind == "collection" else "folders", session=key)
        if rc != 0:
            raise ProviderError(f"bw cannot list the {kind}s")
        rows = _json(out, list)
        org = (self.cfg("LOGINS_BW_ORGANIZATION", "") or "").strip()
        if kind == "collection" and org:
            rc, out = self.cli("list", "organizations", session=key)
            orgs = _json(out, list) if rc == 0 else []
            ids = {str(o.get("id")) for o in orgs if isinstance(o, dict) and org in (o.get("id"), o.get("name"))}
            rows = [r for r in rows if isinstance(r, dict) and str(r.get("organizationId")) in ids]
        hits = [str(r.get("id")) for r in rows if isinstance(r, dict) and vault in (r.get("id"), r.get("name"))]
        if not hits:
            raise VaultNotFound(f"the {kind} \"{vault}\" is not visible to the host's Bitwarden account "
                                "(not shared with it, or renamed?)")
        if len(hits) > 1:
            raise VaultNotFound(f"several {kind}s are named \"{vault}\": set LOGINS_VAULT to its id"
                                + (" or LOGINS_BW_ORGANIZATION" if kind == "collection" else ""))
        if not ID.fullmatch(hits[0]):
            raise ProviderError(f"bw returned an unexpected {kind} id")
        return kind, hits[0]

    @staticmethod
    def _inside(item, scope: tuple) -> bool:
        """A live login item of exactly that collection or folder (checked here, whatever bw filtered)."""
        if not isinstance(item, dict) or item.get("type") != 1 or item.get("deletedDate") or item.get("reprompt"):
            return False
        kind, sid = scope
        if kind == "collection":
            return sid in [str(c) for c in (item.get("collectionIds") or [])]
        return str(item.get("folderId") or "") == sid

    def list_sites(self, vault: str) -> list:
        key = self.ensure_session()
        self.cli("sync", session=key, timeout=120)            # a failed sync leaves the last copy; fine
        scope = self._scope(vault, key)
        rc, out = self.cli("list", "items", f"--{scope[0]}id", scope[1], session=key, timeout=120)
        if rc != 0:
            raise VaultNotFound(f"the {scope[0]} \"{vault}\" cannot be listed")
        items = _json(out, list)
        del out
        sites = []
        for it in items:
            if not self._inside(it, scope) or not ID.fullmatch(str(it.get("id", ""))):
                continue
            login = it.get("login") or {}
            urls = [u.get("uri") for u in (login.get("uris") or []) if isinstance(u, dict) and isinstance(u.get("uri"), str)]
            sites.append({"item_id": str(it["id"]), "title": str(it.get("name", ""))[:200], "urls": urls,
                          "username_masked": mask_user(str(login.get("username") or "")),
                          "has_totp": bool(login.get("totp"))})
        items.clear()
        return sites

    def _item(self, vault: str, item_id: str) -> tuple:
        if not ID.fullmatch(str(item_id)):
            raise ItemNotFound("there is no such login in the vault")
        key = self.ensure_session()
        scope = self._scope(vault, key)
        rc, out = self.cli("get", "item", str(item_id), session=key)
        if rc != 0:
            raise ItemNotFound(f"there is no such login in the {scope[0]} \"{vault}\"")
        item = _json(out, dict)
        del out
        if not self._inside(item, scope):
            item.clear()
            raise ItemNotFound(f"there is no such login in the {scope[0]} \"{vault}\"")
        return key, item

    def _code(self, key: str, item_id: str, login: dict) -> str:
        if not login.get("totp"):
            return ""
        rc, out = self.cli("get", "totp", str(item_id), session=key)
        code = (out or "").strip()
        if rc == 0 and re.fullmatch(r"\d{6,8}", code):
            return code
        return totp_from_secret(str(login.get("totp")))    # bw gives codes on paid plans only; compute plain TOTP

    def get_credentials(self, vault: str, item_id: str) -> Credentials:
        key, item = self._item(vault, item_id)
        login = item.get("login") or {}
        try:
            return Credentials(str(login.get("username") or ""), str(login.get("password") or ""),
                               self._code(key, item_id, login))
        finally:
            login.clear()
            item.clear()

    def totp_now(self, vault: str, item_id: str) -> str:
        key, item = self._item(vault, item_id)
        try:
            return self._code(key, item_id, item.get("login") or {})
        finally:
            item.clear()

    # -- the owner's side
    def install(self) -> int:
        """The newest `bw` open-source build (bw-oss-*, GPL-3.0 only) from Bitwarden's GitHub
        releases, checked against the SHA-256 GitHub publishes for the asset."""
        arch = {"x86_64": "", "amd64": "", "aarch64": "-arm64", "arm64": "-arm64"}.get(platform.machine().lower())
        if sys.platform != "linux" or arch is None:
            print("only Linux x86_64/aarch64 is handled here; see https://bitwarden.com/help/cli/", file=sys.stderr)
            return 1
        with urllib.request.urlopen(RELEASES, timeout=30) as r:
            releases = json.load(r)
        rel = next((x for x in releases if str(x.get("tag_name", "")).startswith("cli-v") and not x.get("prerelease")), None)
        if not rel:
            print("no bw release found", file=sys.stderr)
            return 1
        version = rel["tag_name"][5:]
        asset = next((a for a in rel.get("assets", []) if a.get("name") == f"bw-oss-linux{arch}-{version}.zip"), None)
        if not asset or not str(asset.get("digest", "")).startswith("sha256:") \
                or not asset["browser_download_url"].startswith(DOWNLOADS):
            print("the release has no open-source build with a published SHA-256; nothing installed", file=sys.stderr)
            return 1
        with urllib.request.urlopen(asset["browser_download_url"], timeout=300) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != asset["digest"][7:]:
            print("the download does not match the published SHA-256; nothing installed", file=sys.stderr)
            return 1
        binary = zipfile.ZipFile(io.BytesIO(data)).read("bw")
        dest = os.path.expanduser(os.environ.get("LOGINS_BW_INSTALL_TO", "~/.local/bin/bw"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest))
        with os.fdopen(fd, "wb") as f:
            f.write(binary)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
        print(f"installed {dest} (bw {version}, open-source build), SHA-256 verified")
        return 0
