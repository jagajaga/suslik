# SPDX-License-Identifier: AGPL-3.0-only
"""Proton Pass, read with Proton's official `pass-cli`, ONE vault (`LOGINS_VAULT`, default `Bot`).

The CLI's session and its key live in `<state>/logins/pass-cli/` (mode 700, file key provider),
or a private mount in the packaged selfadmin worker. Two ways to sign the host in (docs/modules/logins.md):
  * a separate Proton account the owner's `Bot` vault is shared with (viewer);
  * a personal access token of the owner's own account, granted on the `Bot` vault only
    (`scripts/logins set-pat`; `<state>/logins/pat`, mode 600). Token sessions last two hours;
    the token signs in again when the session has ended. It travels in the environment of
    that one `pass-cli login` call, never in an argument.

The restriction to one vault is the SERVER's: the host's account (or token) sees only what was
shared with it. `LOGINS_PASS_CLI` names the binary (tests point it at a fake).
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .base import (Availability, Capabilities, Credentials, ItemNotFound, NotAvailable, NotSignedIn, Provider,
                   ProviderError, Status, VaultNotFound, base_env, mask_user, parse_version, private_dir, remove,
                   run, write_private)

TOOL = "pass-cli"
VERSIONS = "https://proton.me/download/pass-cli/versions.json"
MIN_VERSION = (1, 0, 0)
READ_AT_ONCE = 8
ID = re.compile(r"[A-Za-z0-9_=-]{1,200}")


def _find(obj, key: str):
    """The first value under `key` anywhere in a JSON structure (the CLI's item format is not a
    documented interface, so the parser looks for the field names rather than a path)."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, key)
            if r is not None:
                return r
    return None


class ProtonPass(Provider):
    name = "protonpass"
    remembers = True
    title = "Proton Pass"
    capabilities = Capabilities(
        supports_totp=True, supports_scoped_tokens=True, supports_vault_restriction=True,
        restriction="the server's: a separate account the vault is shared with as viewer, or a personal "
                    "access token granted on that one vault; the host cannot see any other vault")
    questions = (("LOGINS_VAULT", "Name of the Proton Pass vault that holds the logins the assistant may use", "Bot"),)
    setup_steps = (
        "Proton Pass Plus, Family, Professional or a Proton bundle (the CLI needs one).",
        "In your Proton Pass create a vault named Bot with only the logins the assistant may use (each with "
        "the site's address; add the 2FA secret if the site uses one). No cards.",
        "Give the server that vault only: share it as Viewer with a separate Proton account for the server "
        "(recommended), or create a personal access token granted on that vault only.",
        "scripts/logins install-cli     (Proton's binary to ~/.local/bin, SHA-256 checked)",
        "scripts/logins login           (separate account)   or   scripts/logins set-pat   (token)",
        "scripts/logins check           (sites and masked user names; no secret is shown)",
        "scripts/logins enable",
    )

    def primary_mode(self) -> bool:
        return self.cfg("PROTON_PASS_PRIMARY", "off") == "on"

    def vault(self) -> str:
        # Keep the actual vault name and share ID out of the public app view.
        return "selected" if self.primary_mode() else super().vault()

    def vault_choices(self, env: dict | None, *, scoped: bool) -> list[tuple[str, str]]:
        """Read only vault metadata. A saved token must see exactly one vault."""
        rc, raw = self.cli("vault", "list", "--output", "json", extra_env=env)
        if rc:
            raise ProviderError("Proton could not list vaults.")
        try:
            data = json.loads(raw)
            rows = data.get("vaults") if isinstance(data, dict) else data
            if not isinstance(rows, list) or not all(isinstance(v, dict) for v in rows):
                raise ValueError
        except ValueError:
            raise ProviderError("Unexpected Proton vault list.") from None
        if not rows:
            raise VaultNotFound("Proton returned no vaults.")
        if scoped and len(rows) != 1:
            raise VaultNotFound("The token must be restricted to one vault.")
        choices = []
        for row in rows:
            if not scoped and (row.get("is_owner") is False or row.get("owner") is False):
                continue
            share = row.get("share_id")
            if not isinstance(share, str) or not ID.fullmatch(share):
                raise ProviderError("Proton returned an invalid vault ID.")
            label = row.get("name")
            if not isinstance(label, str) or not label.strip():
                raise ProviderError("Proton did not return vault names.")
            choices.append((share, label.strip()))
        if not choices:
            raise VaultNotFound("No owned vaults are available for this account.")
        return choices

    # -- the tool
    def binary(self) -> str:
        """LOGINS_PASS_CLI, else pass-cli on PATH, else where `install-cli` puts it (the
        service's PATH does not include ~/.local/bin)."""
        explicit = self.cfg("LOGINS_PASS_CLI")
        if explicit:
            return explicit
        return shutil.which(TOOL) or os.path.expanduser("~/.local/bin/pass-cli")

    def session_dir(self) -> str:
        return private_dir("pass-cli")

    def pat_path(self) -> str:
        return os.path.join(private_dir(), "pat")

    def env(self) -> dict:
        return base_env(PROTON_PASS_SESSION_DIR=self.session_dir(), PROTON_PASS_KEY_PROVIDER="fs",
                        PROTON_PASS_DISABLE_TELEMETRY="1", PASS_LOG_LEVEL="off")

    def cli(self, *args: str, extra_env: dict | None = None, timeout: int = 40) -> tuple:
        return run([self.binary(), *args], {**self.env(), **(extra_env or {})}, TOOL, timeout=timeout)

    def available(self) -> Availability:
        b = self.binary()
        try:
            rc, out = run([b, "--version"], self.env(), TOOL, timeout=20)
        except ProviderError as e:
            return Availability(False, b, detail=str(e))
        v = parse_version(out)
        if rc != 0 or not v:
            return Availability(False, b, detail="pass-cli does not report a version")
        if v < MIN_VERSION:
            return Availability(False, b, ".".join(map(str, v)), f"pass-cli {'.'.join(map(str, MIN_VERSION))} or newer is needed")
        return Availability(True, b, ".".join(map(str, v)))

    # -- the session
    def replace_token(self, token: str | None) -> None:
        """Check a replacement in an isolated session before touching the working one.
        Called under the host's request lock. Never return the CLI's output to the phone.
        """
        with tempfile.TemporaryDirectory(dir=private_dir()) as tmp:
            candidate = os.path.join(tmp, "pat")
            if token is not None:
                if not re.fullmatch(r"pst_[^\s:]+::[^\s:]+", token):
                    raise ValueError("Paste the full Proton Pass token, including both parts separated by ::.")
                session = {"PROTON_PASS_SESSION_DIR": tmp}
                rc, _ = self.cli("login", extra_env={**session, "PROTON_PASS_PERSONAL_ACCESS_TOKEN": token})
                if rc:
                    raise ValueError("Proton Pass sign-in failed. Check the token and its expiry.")
                try:
                    self._list(self.vault(), extra_env=session)
                finally:
                    self.cli("logout", extra_env=session)
                write_private(candidate, token)
            # Detach the prior session before enabling a new credential. No old item
            # IDs or cached CLI session may survive a change of account.
            for path in (self.session_dir(), os.path.join(private_dir(), "index.json")):
                if os.path.exists(path):
                    os.rename(path, os.path.join(tmp, "old-" + os.path.basename(path)))
            if token is None:
                if os.path.exists(self.pat_path()):
                    os.unlink(self.pat_path())
            else:
                os.replace(candidate, self.pat_path())

    def _login_with_pat(self) -> None:
        try:
            with open(self.pat_path(), encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            raise NotSignedIn("the host is not logged in to Proton Pass (see docs/modules/logins.md)") from None
        rc, _ = self.cli("login", extra_env={"PROTON_PASS_PERSONAL_ACCESS_TOKEN": token})
        del token
        if rc != 0:
            raise NotSignedIn("logging in to Proton Pass with the access token failed (expired or revoked?)")

    def ensure_session(self) -> None:
        rc, _ = self.cli("info")
        if rc != 0:
            self._login_with_pat()

    def status(self) -> Status:
        try:
            rc, _ = self.cli("info")
        except ProviderError as e:
            return Status(False, vault=self.vault(), detail=str(e))
        if rc == 0:
            return Status(True, vault=self.vault())
        has_pat = os.path.exists(self.pat_path())
        return Status(False, vault=self.vault(),
                      detail="an access token is stored; used on demand" if has_pat else "")

    def login(self, args: list) -> int:
        env = {**os.environ, **self.env()}
        print("Signing the HOST in to Proton Pass. Use the separate account the Bot vault is shared with\n"
              "(docs/modules/logins.md). Session: " + env["PROTON_PASS_SESSION_DIR"])
        try:
            return subprocess.run([self.binary(), "login", *(args or ["--interactive"])], env=env).returncode
        except FileNotFoundError:
            print("pass-cli is not installed: scripts/logins install-cli", file=sys.stderr)
            return 1

    def logout(self) -> None:
        try:
            self.cli("logout")
        except ProviderError:
            pass
        remove(self.pat_path())
        shutil.rmtree(self.session_dir(), ignore_errors=True)

    # -- the vault
    def _item_rows(self, vault, extra_env, *filters):
        share = self.vault_choices(extra_env, scoped=True)[0][0] if self.primary_mode() else None
        target = (f"--share-id={share}",) if share is not None else (vault,)
        rc, out = self.cli("item", "list", *target, *filters, "--output", "json", extra_env=extra_env)
        if rc != 0:
            raise VaultNotFound(f"the vault \"{vault}\" cannot be listed (not shared with this account, or renamed?)")
        try:
            data = json.loads(out)
            items = data.get("items") if isinstance(data, dict) else data
            if not isinstance(items, list):
                raise ValueError
        except (ValueError, AttributeError):
            raise ProviderError("pass-cli returned something that is not JSON") from None
        finally:
            del out
        for item in items:
            if not isinstance(item, dict):
                raise ProviderError("Invalid Proton Pass item metadata.")
            if share is not None and share != item.get("share_id"):
                raise ProviderError("An item does not belong to the selected vault.")
        return items

    def item_counts(self) -> tuple[int, int, int]:
        """Aggregate the scoped CLI listing without opening any items."""
        active = logins = trash = 0
        for item in self._item_rows(self.vault(), None):
            state = str(item.get("state")).lower()
            if state == "trashed":
                trash += 1
            elif state in ("active", "1") and item.get("item_type"):
                active += 1
                logins += item["item_type"] == "login"
            else:
                raise ProviderError("Unknown Proton Pass item metadata.")
        return active, logins, trash

    def _list(self, vault: str, *, extra_env: dict | None = None) -> list:
        items = self._item_rows(vault, extra_env, "--filter-type", "login", "--filter-state", "active")
        keep = []
        for it in items:
            if it.get("item_type", "login") != "login" or str(it.get("state", "active")).lower() not in ("active", "1"):
                continue
            share, iid = str(it.get("share_id", "")), str(it.get("id", ""))
            if ID.fullmatch(share) and ID.fullmatch(iid):
                keep.append((share, iid, str(it.get("title", ""))[:200], str(it.get("modify_time") or "")[:40]))
        return keep

    def _view(self, share: str, item: str) -> dict:
        # Proton IDs can begin with a dash. Bind each value to its option so the
        # CLI cannot interpret it as another flag and abort the entire site index.
        rc, out = self.cli("item", "view", f"--share-id={share}", f"--item-id={item}", "--output", "json")
        if rc != 0:
            raise ProviderError("Proton Pass listed the vault but could not read one login. The login list is incomplete.")
        try:
            return json.loads(out)
        except ValueError:
            raise ProviderError("pass-cli returned something that is not JSON") from None

    def list_sites(self, vault: str, known: dict | None = None) -> list:
        """`known` ({item id: when it last changed}): those entries are named with `same` and not opened again. Opening
        one takes a third of a second, so a vault of a thousand would keep every request waiting for minutes."""
        self.ensure_session()
        rows, dated = self._list(vault), known is not None
        known = known or {}

        def one(row):
            share, iid, title, changed = row
            if changed and known.get(f"{share}:{iid}") == changed:
                return {"item_id": f"{share}:{iid}", "changed": changed, "same": True}
            return {**self._site(share, iid, title), **({"changed": changed} if dated else {})}

        with ThreadPoolExecutor(READ_AT_ONCE) as pool:
            return list(pool.map(one, rows))

    def _site(self, share: str, iid: str, title: str) -> dict:
        data = self._view(share, iid)
        urls = _find(data, "urls") or []
        user = _find(data, "username") or _find(data, "email") or ""
        return {"item_id": f"{share}:{iid}", "title": title,
                "urls": [u for u in urls if isinstance(u, str)] if isinstance(urls, list) else [],
                "username_masked": mask_user(str(user)), "has_totp": bool(_find(data, "totp_uri"))}

    def _member(self, vault: str, item_id: str) -> tuple:
        share, _, iid = str(item_id).partition(":")
        if not (ID.fullmatch(share) and ID.fullmatch(iid)):
            raise ItemNotFound("there is no such login in the vault")
        self.ensure_session()
        if not any(row[:2] == (share, iid) for row in self._list(vault)):
            raise ItemNotFound(f"there is no such login in the \"{vault}\" vault")
        return share, iid

    def _field(self, share: str, iid: str, field: str) -> str:
        rc, out = self.cli("item", "view", f"pass://{share}/{iid}/{field}")
        return out.rstrip("\n") if rc == 0 else ""

    def get_credentials(self, vault: str, item_id: str) -> Credentials:
        share, iid = self._member(vault, item_id)
        user = self._field(share, iid, "username") or self._field(share, iid, "email")
        password = self._field(share, iid, "password")
        if not password:
            raise ProviderError("the vault item has no password")
        code = self._field(share, iid, "totp")
        return Credentials(user, password, code if re.fullmatch(r"\d{6,8}", code) else "")

    def totp_now(self, vault: str, item_id: str) -> str:
        share, iid = self._member(vault, item_id)
        code = self._field(share, iid, "totp")
        return code if re.fullmatch(r"\d{6,8}", code) else ""

    # -- the owner's side
    def install(self) -> int:
        arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(platform.machine().lower())
        if sys.platform != "linux" or not arch:
            print("only Linux x86_64/aarch64 is handled here; see https://protonpass.github.io/pass-cli/", file=sys.stderr)
            return 1
        with urllib.request.urlopen(VERSIONS, timeout=30) as r:
            info = json.load(r)["passCliVersions"]
        entry = info["urls"]["linux"][arch]
        if not entry["url"].startswith("https://proton.me/download/pass-cli/"):
            print("unexpected download address; stopping", file=sys.stderr)
            return 1
        with urllib.request.urlopen(entry["url"], timeout=120) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != entry["hash"]:
            print("the download does not match Proton's published SHA-256; nothing installed", file=sys.stderr)
            return 1
        dest = os.path.expanduser("~/.local/bin/pass-cli")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest))
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)
        out = subprocess.run([dest, "--version"], capture_output=True, text=True).stdout.strip()
        print(f"installed {dest} ({out or info['version']}), SHA-256 verified")
        return 0

    def set_pat(self) -> int:
        token = getpass.getpass("Personal access token (input hidden): ").strip()
        if not token.startswith("pst_"):
            print("that does not look like a Proton Pass access token (pst_...)", file=sys.stderr)
            return 1
        write_private(self.pat_path(), token + "\n")
        print(f"stored in {self.pat_path()} (mode 600). `scripts/logins check` logs in with it.")
        return 0

    def owner_commands(self) -> dict:
        return {"set-pat": self.set_pat}


__all__ = ["ProtonPass", "NotAvailable"]
