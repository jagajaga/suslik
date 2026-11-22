# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's saved logins, from ONE vault of the password manager `LOGINS_PROVIDER` selects.

Only the host runs this. Which manager, and how it is read, is the provider's business
(`selfadmin/vaults/`, docs/LOGIN_PROVIDERS.md). What is decided here, the same for every
provider:

  * which site a stored address belongs to (`selfadmin/domains.py`: registrable domain; http,
    IPs, look-alikes and internationalised names are no site at all);
  * exactly one login per site, or none is used;
  * the index kept on disk (`<state>/logins/index.json`) holds item ids, sites, a masked user
    name and whether there is a one-time code, nothing else; it lives ten minutes and is
    rebuilt at once on a miss;
  * values are read only for an entry of that index, straight into a `Credentials` object.
"""
from __future__ import annotations

import os
import time

from . import domains, store, vaults
from .vaults import Credentials, ProviderError, mask_user  # noqa: F401  (mask_user: kept for callers)

INDEX_TTL = 600

# The one error type callers catch; its message is safe to show (no values).
VaultError = ProviderError


def logins_dir() -> str:
    return store.spath("..", "logins")


def provider(name: str | None = None) -> vaults.Provider:
    return vaults.get(name)


def vault_name() -> str:
    return provider().vault()


def _index_path() -> str:
    return os.path.join(vaults.base.private_dir(), "index.json")


def build_index() -> list[dict]:
    """[{item, sites, user_masked, totp}] for the login items of the vault."""
    p = provider()
    vault = p.vault()
    psl = domains.suffixes()
    index = []
    for it in p.list_sites(vault):
        index.append({"item": str(it["item_id"]), "sites": sorted(domains.vault_sites(it.get("urls") or [], psl)),
                      "user_masked": str(it.get("username_masked") or "(no user name)"),
                      "totp": bool(it.get("has_totp"))})
    store.save_json(_index_path(), {"at": int(time.time()), "provider": p.name, "vault": vault, "items": index})
    return index


def index(fresh: bool = False) -> list[dict]:
    cached = store.load_json(_index_path(), {})
    if (not fresh and cached.get("vault") == vault_name() and cached.get("provider", vaults.DEFAULT) == provider().name
            and time.time() - cached.get("at", 0) < INDEX_TTL):
        return cached.get("items", [])
    return build_index()


def item_for(site: str) -> dict:
    """The one login item of the vault for exactly this site; VaultError when none or several."""
    hits = [i for i in index() if site in i.get("sites", [])]
    if not hits:
        hits = [i for i in index(fresh=True) if site in i.get("sites", [])]
    if not hits:
        raise vaults.ItemNotFound(f"there is no login for {site} in the \"{vault_name()}\" vault")
    if len(hits) > 1:
        raise VaultError(f"the \"{vault_name()}\" vault has {len(hits)} logins for {site}; the owner must keep one")
    return hits[0]


def secrets_for(entry: dict) -> Credentials:
    """The values of one indexed item, straight from the provider into memory."""
    p = provider()
    cred = p.get_credentials(p.vault(), entry["item"])
    if not cred.password:
        raise VaultError("the vault item has no password")
    if not entry.get("totp") and cred.totp:          # a code only where the index says there is one
        plain = Credentials(cred.username, cred.password, "")
        cred.clear()
        return plain
    return cred
