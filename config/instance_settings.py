# SPDX-License-Identifier: AGPL-3.0-only
"""Instance settings: the one place an installation's own values live.

Everything owner- or host-specific (identity, domain, paths, account labels,
model choices) is read from ``config/instance.env``; locale/person-specific
word lists are read from ``config/rules/<name>.json``. Code carries only
neutral defaults. See docs/PACKAGING.md.

File format (``instance.env``) — the subset every consumer agrees on
(Python here, bash via ``instance_settings.sh``, docker compose ``env_file``
and systemd ``EnvironmentFile``):

    # comment
    KEY=value
    KEY="value with spaces"

No interpolation, no escapes, no trailing comments. Values may not contain
``"``, ``$``, a backslash or a backtick. Lists are comma-separated.

Lookup order for ``get``: process environment, then the file, then the
caller's default. ``MYBOT_INSTANCE_ENV`` points at another file (tests use a
fixture); ``MYBOT_CONFIG_DIR`` points at another config dir (containers mount
it at /opt/mybot/config).

CLI (used by bash and for debugging):
    python3 config/instance_settings.py get KEY [DEFAULT]
    python3 config/instance_settings.py path
    python3 config/instance_settings.py check
    python3 config/instance_settings.py roster ROOT   the people roster's path (roster_file)
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_FORBIDDEN = set('"$\\`')

_cache: dict[str, dict[str, str]] = {}


def config_dir() -> Path:
    d = os.environ.get("MYBOT_CONFIG_DIR")
    return Path(d) if d else Path(__file__).resolve().parent


def env_path() -> Path:
    p = os.environ.get("MYBOT_INSTANCE_ENV")
    return Path(p) if p else config_dir() / "instance.env"


def parse(text: str, source: str = "<string>") -> dict[str, str]:
    """Parse instance.env text. Raises ValueError on any line it can't read exactly."""
    out: dict[str, str] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.match(key):
            raise ValueError(f"{source}:{n}: expected KEY=value, got {raw!r}")
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        bad = _FORBIDDEN.intersection(value)
        if bad:
            raise ValueError(f"{source}:{n}: {key} contains forbidden character(s) {sorted(bad)}")
        out[key] = value
    return out


def load(path: Path | str | None = None) -> dict[str, str]:
    """The file's values (not the environment). A missing file is an empty instance."""
    p = Path(path) if path is not None else env_path()
    k = str(p)
    if k not in _cache:
        _cache[k] = parse(p.read_text(encoding="utf-8"), k) if p.is_file() else {}
    return _cache[k]


def reload() -> None:
    _cache.clear()


def get(key: str, default: str = "") -> str:
    v = os.environ.get(key)
    if v is not None:
        return v
    return load().get(key, default)


def openclaw_home(root: str | os.PathLike) -> str:
    """The assistant's home, where its own data lives (openclaw.json, agents, workspace, media, state,
    people-registry, proactive, selfadmin): OPENCLAW_CONFIG_DIR, else the older name OPENCLAW_DIR, else
    ``<root>/openclaw``. The code-owned parts (skills, hooks, bin, the template) stay in the checkout's openclaw/."""
    return get("OPENCLAW_CONFIG_DIR") or get("OPENCLAW_DIR") or os.path.join(str(root), "openclaw")


def roster_file(root: str | os.PathLike) -> str:
    """The people roster (roster.json: the people panel curates it, the feeders, graph-tools and the meetings server
    read it): under the state directory, DATA_DIR/home/.local/state/suslik/roster/, on an installation made by
    ./install; ``<root>/graphiti-feeder/roster.json`` on the older layout. stack-init moves a roster left in the
    checkout there once."""
    data = get("DATA_DIR")
    if get("STACK_LAYOUT", "legacy") != "legacy" and data:
        return os.path.join(data, "home", ".local", "state", "suslik", "roster", "roster.json")
    return os.path.join(str(root), "graphiti-feeder", "roster.json")


def get_list(key: str, default: list[str] | tuple[str, ...] = ()) -> list[str]:
    """A comma-separated value as a list (items stripped, empties dropped)."""
    v = os.environ.get(key)
    if v is None:
        v = load().get(key)
    if v is None:
        return list(default)
    return [x.strip() for x in v.split(",") if x.strip()]


def get_map(key: str) -> dict[str, str]:
    """``a=b,c=d`` as an ordered dict (used for label=value pairs)."""
    out: dict[str, str] = {}
    for item in get_list(key):
        k, sep, v = item.partition("=")
        if not sep:
            raise ValueError(f"{key}: expected label=value items, got {item!r}")
        out[k.strip()] = v.strip()
    return out


def rules_dir() -> Path:
    """Where the instance's rule files are: MYBOT_RULES_DIR, else config/rules."""
    return Path(os.environ.get("MYBOT_RULES_DIR") or config_dir() / "rules")


def rules(name: str) -> dict:
    """``config/rules/<name>.json`` (the instance's), else ``<name>.example.json`` (neutral)."""
    d = rules_dir()
    for p in (d / f"{name}.json", d / f"{name}.example.json"):
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"no rules file {name}.json or {name}.example.json in {d}")


def _main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "get":
        print(get(argv[1], argv[2] if len(argv) > 2 else ""))
        return 0
    if argv == ["path"]:
        print(env_path())
        return 0
    if len(argv) == 2 and argv[0] == "roster":
        print(roster_file(argv[1]))
        return 0
    if argv == ["check"]:
        load()
        print(f"ok: {env_path()}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))


PUSH_HOST_RE = re.compile(r"(?=.{1,255}\Z)(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?", re.I)


def push_hosts_problem(raw: str) -> str:
    """Why DESK_PUSH_HOSTS may not be used, or "". A wrong entry stops desk-egress, and the assistant's path to its
    model with it, so it is refused before anything is started (stack-init.py, experimental.py front-desk). The
    entries desk-gate takes (frontdesk/gate.py push_hosts_of), and never a wildcard over less than two names. Whether
    two names are a public suffix only desk-egress knows."""
    if "," in raw:
        return "DESK_PUSH_HOSTS separates its hosts with spaces, not commas"
    bad = [h for h in raw.split() if not PUSH_HOST_RE.fullmatch(h)]
    return f"DESK_PUSH_HOSTS: {bad[0]!r} is not a host name, or *. over one of two names or more" if bad else ""
