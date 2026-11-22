# SPDX-License-Identifier: AGPL-3.0-only
"""A password manager for tests only, and the smallest example of a provider.

It reads `<state>/logins/fake-provider.json` (TEST credentials only):

    {"signed_in": true, "account": "tester@example.org",
     "vaults": {"Bot": [{"id", "title", "urls": [...], "username", "password", "totp_secret"}],
                "Other": [...]}}

No command-line tool: the file is the "server". It is never offered by the installer; select
it with LOGINS_PROVIDER=fake in a test's settings.
"""
from __future__ import annotations

import json
import os
import re
import time

from .base import (Availability, Capabilities, Credentials, ItemNotFound, NotSignedIn, Provider, ProviderError,
                   Status, VaultNotFound, mask_user, private_dir)


def _totp(secret: str) -> str:
    from ..approval import totp
    return totp(secret, int(time.time() // 30))


class FakeVault(Provider):
    name = "fake"
    title = "Fake vault (tests only)"
    test_only = True
    capabilities = Capabilities(supports_totp=True, supports_scoped_tokens=False, supports_vault_restriction=True,
                                restriction="a test file; only the named vault's list is read")
    setup_steps = ("Write <state>/logins/fake-provider.json with TEST credentials (selfadmin/vaults/fake.py).",)

    def path(self) -> str:
        return os.path.join(private_dir(), "fake-provider.json")

    def _data(self) -> dict:
        try:
            with open(self.path(), encoding="utf-8") as f:
                return json.load(f)
        except OSError:
            raise NotSignedIn("the fake vault has no data file") from None
        except ValueError:
            raise ProviderError("the fake vault's file is not JSON") from None

    def _vault(self, vault: str) -> list:
        data = self._data()
        if not data.get("signed_in"):
            raise NotSignedIn("the host is not signed in to the fake vault")
        items = data.get("vaults", {}).get(vault)
        if items is None:
            raise VaultNotFound(f"the vault \"{vault}\" cannot be listed")
        return items

    def available(self) -> Availability:
        return Availability(True, "(built in)", "1.0.0")

    def status(self) -> Status:
        try:
            data = self._data()
        except ProviderError as e:
            return Status(False, vault=self.vault(), detail=str(e))
        return Status(bool(data.get("signed_in")), mask_user(str(data.get("account", ""))) if data.get("signed_in") else "",
                      self.vault())

    def login(self, args: list) -> int:
        print("the fake vault has no sign-in; edit its file")
        return 1

    def logout(self) -> None:
        try:
            os.remove(self.path())
        except OSError:
            pass

    def list_sites(self, vault: str) -> list:
        return [{"item_id": str(it["id"]), "title": str(it.get("title", "")), "urls": list(it.get("urls") or []),
                 "username_masked": mask_user(str(it.get("username", ""))), "has_totp": bool(it.get("totp_secret"))}
                for it in self._vault(vault)]

    def _item(self, vault: str, item_id: str) -> dict:
        for it in self._vault(vault):
            if str(it.get("id")) == str(item_id):
                return it
        raise ItemNotFound(f"there is no such login in the \"{vault}\" vault")

    def get_credentials(self, vault: str, item_id: str) -> Credentials:
        it = self._item(vault, item_id)
        return Credentials(it.get("username", ""), it.get("password", ""),
                           _totp(it["totp_secret"]) if it.get("totp_secret") else "")

    def totp_now(self, vault: str, item_id: str) -> str:
        it = self._item(vault, item_id)
        code = _totp(it["totp_secret"]) if it.get("totp_secret") else ""
        return code if re.fullmatch(r"\d{6,8}", code) else ""
