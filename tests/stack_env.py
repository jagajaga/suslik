# SPDX-License-Identifier: AGPL-3.0-only
"""What a service of the stack is really given: scripts/stack runs with an installation's settings and a stand-in for
docker that writes down the environment it was handed, and a service's values in stack/compose.yml (with the fragments
scripts/stack adds) are filled from exactly that. Nothing is filled in for the stack: a setting nobody passes on is
missing here too."""
from __future__ import annotations

import os
import re
import subprocess

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_DOCKER = """#!/bin/sh
[ "$1 $2" = "compose version" ] && { echo 2.40.0; exit 0; }
printf '%s\\n' "$@" > "$STACK_ENV_OUT.args"
env -0 > "$STACK_ENV_OUT"
"""


def env_file(path, settings: dict) -> str:
    path.write_text("".join(f"{k}={v}\n" for k, v in settings.items()), encoding="utf-8")
    return str(path)


def handed_over(tmp_path, settings: dict) -> tuple[dict, list[str]]:
    """(the environment, the arguments) scripts/stack gives docker compose for these settings (config/instance.env)."""
    fake, out = tmp_path / "fake-docker", tmp_path / "handed-over"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
    (fake / "docker").chmod(0o755)
    subprocess.run([os.path.join(ROOT, "scripts", "stack"), "config"], check=True, capture_output=True, text=True,
                   env={"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp_path), "STACK_ENV_OUT": str(out),
                        "MYBOT_INSTANCE_ENV": env_file(tmp_path / "instance.env", settings)})
    env = dict(x.split("=", 1) for x in out.read_text(encoding="utf-8").split("\0") if "=" in x)
    return {**settings, **env}, (tmp_path / "handed-over.args").read_text(encoding="utf-8").splitlines()


def filled(text, env: dict) -> str:
    """Compose's own filling, the innermost first: ${NAME}, ${NAME:-default}, ${NAME-default}, ${NAME:?why}, $$."""
    def one(m):
        name, op, rest = m.group(1), m.group(2), m.group(3) or ""
        if env.get(name) or (op == "-" and name in env):
            return env[name]
        if op == ":?":
            raise LookupError(f"{name}: {rest}")
        return rest if op else ""
    text = str(text).replace("$$", "\0")
    while (new := re.sub(r"\$\{(\w+)(?:(:-|:\?|-)([^${}]*))?\}", one, text)) != text:
        text = new
    return text.replace("\0", "$")


class _Loader(yaml.SafeLoader):
    """compose's own tags (!override) read as the plain value."""


_Loader.add_multi_constructor("!", lambda loader, _suffix, node: loader.construct_sequence(node)
                              if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node))


def service(name: str, args: list[str]) -> dict:
    """A service as compose merges it from the files `args` names (-f): mappings by key, the rest by the last file."""
    out: dict = {}
    for flag, path in zip(args, args[1:]):
        if flag != "-f":
            continue
        with open(path, encoding="utf-8") as f:
            for k, v in (yaml.load(f, Loader=_Loader)["services"].get(name) or {}).items():   # noqa: S506 a SafeLoader
                out[k] = {**out[k], **v} if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out
