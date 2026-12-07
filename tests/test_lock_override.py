# SPDX-License-Identifier: AGPL-3.0-only
"""A pin that must win over what a dependency asks for survives a re-lock (2026-12-07: protobuf 5.27.5, which
wa-crypt-tools 0.1.0 caps below 5.28, had two high advisories fixed in 5.29.5 and 5.29.6)."""
import importlib.util
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WA = os.path.join(ROOT, "whatsapp-importer")


def _read(*parts):
    return open(os.path.join(ROOT, *parts), encoding="utf-8").read()


def _override():
    spec = importlib.util.spec_from_file_location("lock_override", os.path.join(ROOT, "scripts", "lock_override.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _version(text: str, name: str) -> tuple[int, ...]:
    m = re.search(rf"^{name}==([0-9.]+) \\\n(    --hash=sha256:[0-9a-f]{{64}}( \\)?\n)+", text, re.M)
    assert m, f"{name} is not pinned with its hashes"
    return tuple(int(x) for x in m.group(1).split("."))


def test_the_importer_runs_protobuf_with_both_advisories_fixed():
    assert _version(_read("whatsapp-importer", "requirements.txt"), "protobuf") >= (5, 29, 6)
    assert re.search(r"^protobuf>=5\.29\.6", _read("whatsapp-importer", "requirements.override.in"), re.M)


def test_the_image_installs_the_complete_lock_without_resolving_it_again():
    docker = _read("whatsapp-importer", "Dockerfile")
    assert re.search(r"pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt", docker)
    assert "import google.protobuf, wa_crypt_tools.proto" in docker        # the build fails if the override breaks it


def test_a_relock_writes_the_override_back():
    dev = _read("scripts", "dev")
    lock = dev[dev.index("cmd_lock() {"):dev.index("\n}\n", dev.index("cmd_lock() {"))]
    assert ".override.in" in lock and "scripts/lock_override.py" in lock
    assert lock.index("-o '$out' '$in'") < lock.index("scripts/lock_override.py")


LOCK = """attrs==25.1.0 \\
    --hash=sha256:aaaa \\
    --hash=sha256:bbbb
protobuf==5.27.5 \\
    --hash=sha256:1111 \\
    --hash=sha256:2222
rich==14.0.0 \\
    --hash=sha256:cccc
"""
OVERRIDE = """protobuf==5.29.6 \\
    --hash=sha256:3333 \\
    --hash=sha256:4444
"""


def test_the_override_replaces_only_its_own_packages_block():
    out = _override().apply(LOCK, OVERRIDE)
    assert out == LOCK.replace("protobuf==5.27.5 \\\n    --hash=sha256:1111 \\\n    --hash=sha256:2222",
                               "protobuf==5.29.6 \\\n    --hash=sha256:3333 \\\n    --hash=sha256:4444")


def test_an_override_of_a_package_the_lock_lacks_stops_the_lock():
    with pytest.raises(SystemExit, match="not in the lock"):
        _override().apply(LOCK, OVERRIDE.replace("protobuf", "grpcio"))
    with pytest.raises(SystemExit, match="pins nothing"):
        _override().apply(LOCK, "# nothing\n")
