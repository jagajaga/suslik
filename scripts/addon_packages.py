# SPDX-License-Identifier: AGPL-3.0-only
"""The Python libraries an add-on uses (docs/modules/connectors.md "Add-ons"): the ones its description lists, each with
its exact version, installed from PyPI into connectors/<id>/lib, which the sandbox sees read-only at /packages.

Nothing of a library runs here: pip unpacks wheels only (never a source package, whose build runs its code), one round
at a time without following dependencies itself, so a library's metadata cannot send it to another address. What the
listed libraries need is worked out from what was unpacked; when the list leaves one out, the add-on is refused with the
complete list, so the owner approves every library by name and version. The sandbox runs the image this runs in: the
wheels picked here fit it."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

INDEX = "https://pypi.org/simple"
SECONDS = 300                        # one pip call
BYTES_MAX = 300 * 1024 * 1024        # unpacked, together
KEEP_FREE = 3 * 1024 * 1024 * 1024   # the server's disk always keeps this much
ROUNDS = 12                          # how deep dependencies are followed
COUNT_MAX = 60


class Refused(Exception):
    def __init__(self, sentence: str):
        super().__init__(sentence)
        self.sentence = sentence


def pip(wanted: list[str], target: str) -> None:
    """Unpack the wheels of `wanted` (name==version, or name with a range) into `target`."""
    with tempfile.TemporaryDirectory(dir=os.path.dirname(target)) as tmp:
        try:
            r = subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "install",
                                "--no-input", "--no-deps", "--only-binary=:all:", "--no-compile", "--no-cache-dir",
                                "--index-url", INDEX, "--target", target, "--", *wanted],
                               cwd=tmp, env={"PATH": os.environ.get("PATH", ""), "HOME": tmp, "TMPDIR": tmp},
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SECONDS)
        except subprocess.TimeoutExpired:
            raise Refused("The libraries took too long to download.") from None
    if r.returncode:
        said = [x for x in r.stderr.splitlines() if x.startswith("ERROR:")]
        raise Refused("The libraries could not be installed from PyPI (only ready-made packages, wheels, can be): "
                      f"{(said[-1][7:] if said else 'no reason given')[:200]}")


def _has(target: str) -> dict[str, tuple[str, list[str]]]:
    """{canonical name: (version, what it requires)} of what is unpacked in `target`."""
    from pip._vendor.packaging.utils import canonicalize_name  # noqa: PLC0415 - pip's own, so both read names alike
    return {canonicalize_name(d.metadata["Name"]): (d.version, list(d.requires or []))
            for d in metadata.distributions(path=[target])}


def _missing(has: dict) -> list[str]:
    """What the unpacked libraries require here and is not among them, as name and range."""
    from pip._vendor.packaging.requirements import InvalidRequirement, Requirement  # noqa: PLC0415
    from pip._vendor.packaging.utils import canonicalize_name  # noqa: PLC0415
    out: dict[str, str] = {}
    for name, (_, requires) in sorted(has.items()):
        for text in requires:
            try:
                r = Requirement(text)
            except InvalidRequirement:
                raise Refused(f"{name} names a library in a way that cannot be read.") from None
            if r.marker and not r.marker.evaluate({"extra": ""}):
                continue
            if r.url:
                raise Refused(f"{name} needs a library from outside PyPI, which is not installed.")
            key = canonicalize_name(r.name)
            if key not in has:
                out.setdefault(key, f"{key}{r.specifier}")
            elif r.specifier and not r.specifier.contains(has[key][0], prereleases=True):
                raise Refused(f"{name} needs {key}{r.specifier}, but the list has {key}=={has[key][0]}.")
    return list(out.values())


def _open_up(target: str) -> int:
    """The unpacked bytes; every file readable by the sandbox's user. A link among them is refused."""
    total = 0
    os.chmod(target, 0o755)
    for d, dirs, files in os.walk(target):
        for x in dirs + files:
            p = os.path.join(d, x)
            if os.path.islink(p):
                raise Refused("A library holds a link, which is not installed.")
            os.chmod(p, 0o755 if x in dirs else 0o644)
        total += sum(os.path.getsize(os.path.join(d, x)) for x in files)
    return total


def ensure(base: str, wanted: list[str], install=pip) -> None:
    """<base>/lib holds exactly `wanted`: left alone when it already does, else made anew. Refused with a sentence."""
    lib, marker = os.path.join(base, "lib"), Path(base, "lib.json")
    want = sorted(wanted)
    if not want and not os.path.exists(lib):
        return
    with contextlib.suppress(OSError, ValueError):
        if json.loads(marker.read_text(encoding="utf-8")) == want and os.path.isdir(lib) == bool(want):
            return
    marker.unlink(missing_ok=True)
    shutil.rmtree(lib, ignore_errors=True)
    if want:
        if shutil.disk_usage(base).free < KEEP_FREE:
            raise Refused("The server's disk is too full to install the libraries.")
        new = os.path.join(base, "lib.new")
        try:
            ask = want
            for _ in range(ROUNDS):
                shutil.rmtree(new, ignore_errors=True)      # each round whole: libraries may share a folder
                os.makedirs(new)
                install(ask, new)
                if _open_up(new) > BYTES_MAX:
                    raise Refused(f"The libraries are over {BYTES_MAX // (1024 * 1024)} MB together.")
                has = _has(new)
                missing = _missing(has)
                if not missing:
                    break
                ask = [f"{n}=={v}" for n, (v, _) in has.items()] + missing
                if len(ask) > COUNT_MAX:
                    raise Refused(f"The libraries need more than {COUNT_MAX} others.")
            else:
                raise Refused("The libraries need others too many levels deep.")
            full = sorted(f"{n}=={v}" for n, (v, _) in has.items())
            if full != want:
                raise Refused("addon.packages must list every library with its version. The complete list is: "
                              + json.dumps(full))
            os.replace(new, lib)
        finally:
            shutil.rmtree(new, ignore_errors=True)
    marker.write_text(json.dumps(want), encoding="utf-8")
