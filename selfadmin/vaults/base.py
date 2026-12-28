# SPDX-License-Identifier: AGPL-3.0-only
"""What a password manager must offer to be used for logins (docs/LOGIN_PROVIDERS.md).

A provider is one file in this package and one line in `REGISTRY` (`__init__.py`). It talks to
the manager's own command-line tool on the HOST only, reads ONE vault (or collection, or
folder) and returns:

  * `list_sites(vault)`: for each login item, its id, its addresses as stored (`urls`), a
    masked user name and whether it has a one-time code. Never a password. The provider does
    NOT decide which site an address belongs to: `selfadmin/domains.py` does that, for every
    provider alike (registrable domain, look-alikes refused).
  * `get_credentials(vault, item_id)`: a `Credentials` object, which cannot be printed,
    formatted, pickled, copied or turned into JSON. Only for an item of that vault.

Errors are the typed ones below. Their messages are fixed sentences written in the provider's
code: never the tool's output, never a value read from the vault. `__cause__` and
`__context__` are cut (`raise ... from None`) so no traceback carries the tool's output.

Rules for the tool's process (`run()` does all of it): a fixed argument list, no shell; an
environment built from nothing (PATH, HOME, the provider's own variables); stdin closed unless
the provider feeds it; stderr discarded unread (tools echo anything there); a timeout. A
session key or token goes into the environment of that one call or a mode-600 file in the
provider's private directory, never into the argument list (other users can read that).
"""
from __future__ import annotations

import abc
import dataclasses
import os
import subprocess
from typing import ClassVar, Optional

try:
    from typing import TypedDict
except ImportError:          # pragma: no cover  (Python < 3.8)
    TypedDict = dict  # type: ignore


# ----------------------------------------------------------------------------- errors

class ProviderError(Exception):
    """The vault cannot be used; the message is safe to show (it holds no value from the vault).

    Providers pass only sentences of their own and names from the settings. The message is
    still cut to one printable line of at most 300 characters."""

    def __init__(self, message: str = "the password manager failed"):
        text = " ".join("".join(c if c.isprintable() else " " for c in str(message)).split())[:300]
        super().__init__(text or "the password manager failed")


class NotAvailable(ProviderError):
    """The manager's tool is not installed, or too old."""


class NotSignedIn(ProviderError):
    """The host has no usable session (never signed in, locked, expired, revoked)."""


class VaultNotFound(ProviderError):
    """The configured vault / collection / folder is not visible to the host's session."""


class ItemNotFound(ProviderError):
    """No such login item in the configured vault (it may exist elsewhere: that is not told)."""


# ----------------------------------------------------------------------------- values

class Credentials:
    """A user name, a password and a current one-time code, in memory only.

    Read them through the attributes; `fill()` hands the three to the browser filler. The
    object refuses everything that would turn it into text or bytes elsewhere: repr/str/format
    show a placeholder, pickling and copying raise, json cannot encode it, it has no __dict__.
    `clear()` drops the values (call it when done)."""

    __slots__ = ("_u", "_p", "_t")
    _SHOWN = "<Credentials: hidden>"

    def __init__(self, username: str, password: str, totp: str = ""):
        object.__setattr__(self, "_u", str(username or ""))
        object.__setattr__(self, "_p", str(password or ""))
        object.__setattr__(self, "_t", str(totp or ""))

    username = property(lambda self: self._u)
    password = property(lambda self: self._p)
    totp = property(lambda self: self._t)

    def fill(self) -> dict:
        """{username, password, totp} for the filler's standard input; nothing else may take it."""
        return {"username": self._u, "password": self._p, "totp": self._t}

    def literals(self, minimum: int = 4) -> set:
        """The values, for the redactor of what is written after a login."""
        return {v for v in (self._u, self._p, self._t) if v and len(v) >= minimum}

    def clear(self) -> None:
        for k in ("_u", "_p", "_t"):
            object.__setattr__(self, k, "")

    def __setattr__(self, key, value):
        raise AttributeError("Credentials are read-only")

    def __repr__(self) -> str:
        return self._SHOWN

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return self._SHOWN

    def __reduce_ex__(self, protocol):
        raise TypeError("Credentials cannot be pickled or copied")

    def __reduce__(self):
        raise TypeError("Credentials cannot be pickled or copied")

    def __getstate__(self):
        raise TypeError("Credentials cannot be pickled or copied")

    def __copy__(self):
        raise TypeError("Credentials cannot be pickled or copied")

    def __deepcopy__(self, memo):
        raise TypeError("Credentials cannot be pickled or copied")

    def __eq__(self, other):
        return self is other

    __hash__ = object.__hash__


class Site(TypedDict):
    """One login item as `list_sites` returns it. No password, no full user name."""
    item_id: str            # opaque to everybody but the provider
    title: str
    urls: list              # the addresses stored with the item, as stored
    username_masked: str
    has_totp: bool


SITE_KEYS = frozenset(("item_id", "title", "urls", "username_masked", "has_totp"))


@dataclasses.dataclass(frozen=True)
class Capabilities:
    supports_totp: bool                 # the manager computes the current one-time code
    supports_scoped_tokens: bool        # a token that sees one vault only (Proton's PAT)
    supports_vault_restriction: bool    # the restriction to one vault is enforced by the SERVER
    restriction: str                    # one sentence: what limits the host to one vault


@dataclasses.dataclass(frozen=True)
class Availability:
    ok: bool
    binary: str
    version: str = ""
    detail: str = ""


@dataclasses.dataclass(frozen=True)
class Status:
    signed_in: bool
    account: str = ""        # masked
    vault: str = ""
    detail: str = ""


# ----------------------------------------------------------------------------- helpers

def mask_user(user: str) -> str:
    """`jane.doe@example.com` -> `j***@e***.com`; `janedoe` -> `j***e`."""
    user = (user or "").strip()
    if not user:
        return "(no user name)"
    if "@" in user:
        local, _, dom = user.partition("@")
        parts = dom.split(".")
        return f"{local[:1]}***@{parts[0][:1]}***.{parts[-1]}" if len(parts) > 1 else f"{local[:1]}***@***"
    return f"{user[:1]}***{user[-1:]}" if len(user) > 2 else "***"


def logins_dir() -> str:
    from .. import store
    return os.environ.get("SUSLIK_PROTON_HOME") or os.path.normpath(store.spath("..", "logins"))


def private_dir(*parts: str) -> str:
    """Private login storage, mode 700. Compose mounts it only for selfadmin."""
    base = logins_dir()
    os.makedirs(base, mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    d = os.path.join(base, *parts)
    if parts:
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
    return d


def write_private(path: str, text: str) -> None:
    """A mode-600 file, created that way (never readable by others, not even for a moment)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def base_env(**own: str) -> dict:
    """The environment of the tool's process: PATH, HOME and the provider's own variables only."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": os.path.expanduser("~"),
           "NO_COLOR": "1", "LANG": "C.UTF-8"}
    env.update({k: v for k, v in own.items() if v is not None})
    return env


def run(argv: list, env: dict, tool: str, timeout: int = 40, stdin_text: Optional[str] = None) -> tuple:
    """(returncode, stdout). stderr is dropped unread; no shell; a typed error on a missing
    binary or a timeout whose message names only the tool."""
    try:
        p = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout, env=env,
                           input=stdin_text, stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except FileNotFoundError:
        raise NotAvailable(f"{tool} is not installed on the host") from None
    except PermissionError:
        raise NotAvailable(f"{tool} on the host cannot be run (permissions)") from None
    except subprocess.TimeoutExpired:
        raise ProviderError(f"{tool} did not answer in time") from None
    return p.returncode, p.stdout


def parse_version(text: str) -> tuple:
    import re
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x or 0) for x in m.groups()) if m else ()


# ----------------------------------------------------------------------------- the interface

class Provider(abc.ABC):
    """One password manager. Subclasses set the class attributes and implement the methods."""

    name: ClassVar[str]                  # the value of LOGINS_PROVIDER
    title: ClassVar[str]                 # shown to the owner
    capabilities: ClassVar[Capabilities]
    test_only: ClassVar[bool] = False    # not offered by the installer
    # list_sites also takes `known` ({item id: when it last changed}) and answers such an entry with only `same`
    remembers: ClassVar[bool] = False
    vault_key: ClassVar[str] = "LOGINS_VAULT"
    default_vault: ClassVar[str] = "Bot"
    # settings the installer asks for when this provider is chosen: (key, question, default)
    questions: ClassVar[tuple] = ()
    # what the owner does, in order; shown by the installer and `scripts/logins providers`
    setup_steps: ClassVar[tuple] = ()
    docs: ClassVar[str] = "docs/modules/logins.md"

    def __init__(self, cfg=None):
        if cfg is None:
            from .. import store
            cfg = store.cfg
        self.cfg = cfg

    # -- configuration
    def vault(self) -> str:
        return self.cfg(self.vault_key, self.default_vault) or self.default_vault

    # -- the tool
    @abc.abstractmethod
    def available(self) -> Availability:
        """Is the tool installed and recent enough? Never contacts the vault."""

    @abc.abstractmethod
    def status(self) -> Status:
        """Is the host signed in, as whom (masked), to which vault. Changes nothing."""

    @abc.abstractmethod
    def login(self, args: list) -> int:
        """Sign the HOST in, interactively, run by the owner in a terminal. Prints no secret."""

    @abc.abstractmethod
    def logout(self) -> None:
        """End the host's session and delete what the provider stored."""

    def install(self) -> int:
        """Download and check the tool, if the provider knows how; 1 otherwise."""
        print(f"install the {self.title} tool yourself: {self.docs}")
        return 1

    # -- the vault
    @abc.abstractmethod
    def list_sites(self, vault: str) -> list:
        """[Site] of the login items of `vault` only. NotSignedIn / VaultNotFound / ProviderError."""

    @abc.abstractmethod
    def get_credentials(self, vault: str, item_id: str) -> Credentials:
        """The item's values, only when the item is in `vault` (else ItemNotFound)."""

    def totp_now(self, vault: str, item_id: str) -> str:
        """The current one-time code of the item ('' if none). Providers without
        `supports_totp` return ''."""
        return ""

    # -- the owner's extra commands (`scripts/logins <name>`), e.g. Proton's set-pat
    def owner_commands(self) -> dict:
        return {}
