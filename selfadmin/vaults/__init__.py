# SPDX-License-Identifier: AGPL-3.0-only
"""Password managers the host can read logins from (docs/LOGIN_PROVIDERS.md).

`LOGINS_PROVIDER` in config/instance.env names one (default `protonpass`). Adding a manager is
one file in this package and one line here; it is listed as supported once it passes
tests/test_vault_providers.py with a fake of its command-line tool.
"""
from __future__ import annotations

import importlib

from .base import (Availability, Capabilities, Credentials, ItemNotFound, NotAvailable, NotSignedIn,  # noqa: F401
                   Provider, ProviderError, Status, VaultNotFound, mask_user)

DEFAULT = "protonpass"

# name -> "module:Class" (imported only when used)
REGISTRY = {
    "protonpass": "protonpass:ProtonPass",
    "fake": "fake:FakeVault",
}

# name -> why it is gone: an instance.env that still names one fails with this, not "unknown"
REMOVED = {
    "bitwarden": "Bitwarden was removed from Suslik's core; use an add-on for it, or LOGINS_PROVIDER=protonpass",
}


def names(include_test: bool = False) -> list:
    return [n for n in REGISTRY if include_test or not provider_class(n).test_only]


def provider_class(name: str) -> type:
    if name in REMOVED:
        raise NotAvailable(f"{REMOVED[name]} (LOGINS_PROVIDER={name})")
    if name not in REGISTRY:
        raise NotAvailable(f"unknown password manager {name!r} (LOGINS_PROVIDER); known: {', '.join(REGISTRY)}")
    module, cls = REGISTRY[name].split(":")
    return getattr(importlib.import_module(f"{__name__}.{module}"), cls)


def selected_name(cfg=None) -> str:
    if cfg is None:
        from .. import store
        cfg = store.cfg
    return (cfg("LOGINS_PROVIDER", DEFAULT) or DEFAULT).strip().lower()


def get(name: str | None = None, cfg=None) -> Provider:
    """The provider named, else the one LOGINS_PROVIDER selects."""
    return provider_class(name or selected_name(cfg))(cfg)
