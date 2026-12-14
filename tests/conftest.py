# SPDX-License-Identifier: AGPL-3.0-only
"""Make the custom skill modules importable from tests.

Test code lives at the project root (NOT under the bind-mounted ``openclaw/``
config dir) so it is never shipped into the runtime gateway container. Each
skill's script lives in its own skill dir under ``openclaw/skills/<name>/``; we
add every such dir to ``sys.path`` so tests can ``import query``/``import
capture`` etc.
"""

import os
import sys

# Hermetic settings: tests never read the host's config/instance.env or its rule files. They
# run against the fixture identity and rules below, set before any module under test is imported.
_HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["MYBOT_INSTANCE_ENV"] = os.path.join(_HERE, "fixtures", "instance.env")
os.environ["MYBOT_RULES_DIR"] = os.path.join(_HERE, "fixtures", "rules")
# The web panel answers only its proxy (Caddy); in tests the client is on 127.0.0.1.
os.environ["PANEL_TRUSTED_PROXY"] = "127.0.0.1"
# refresh-secrets-status.py copies the panel's API token to the gateway's key dir: never the real one.
os.environ["SUSLIK_GATEWAY_KEYS"] = os.path.join(_HERE, "fixtures", "no-suslik-gateway-keys")
os.environ.pop("MYBOT_CONFIG_DIR", None)
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..", "config")))

_SKILLS_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "openclaw", "skills")
)
if os.path.isdir(_SKILLS_ROOT):
    for _name in sorted(os.listdir(_SKILLS_ROOT)):
        _dir = os.path.join(_SKILLS_ROOT, _name)
        if os.path.isdir(_dir) and _dir not in sys.path:
            sys.path.insert(0, _dir)

# Phase 4b: the graphiti-feeder lives outside openclaw/skills (it's a batch tool,
# not an agent skill). Add it so tests can `import feeder`.
_FEEDER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "graphiti-feeder"))
if os.path.isdir(_FEEDER_DIR) and _FEEDER_DIR not in sys.path:
    sys.path.insert(0, _FEEDER_DIR)

# graph-tools is an MCP server outside openclaw/skills; add it so tests can
# `import vault_search` (stdlib-only; server.py/engine.py need neo4j+mcp, not imported here).
# The keyring (keyring/; docs/CIRCLES.md §11): its modules are krstore, krserver, krchain, krcli, krprofile.
_KEYRING_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "keyring"))
if os.path.isdir(_KEYRING_DIR) and _KEYRING_DIR not in sys.path:
    sys.path.insert(0, _KEYRING_DIR)

_GRAPH_TOOLS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "graph-tools"))
if os.path.isdir(_GRAPH_TOOLS_DIR) and _GRAPH_TOOLS_DIR not in sys.path:
    sys.path.insert(0, _GRAPH_TOOLS_DIR)

# The front desk (docs/CIRCLES.md §4): its modules import each other by name, as in its image.
_FRONTDESK_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontdesk"))
if os.path.isdir(_FRONTDESK_DIR) and _FRONTDESK_DIR not in sys.path:
    sys.path.insert(0, _FRONTDESK_DIR)


# CI splits the suite into shards (.github/workflows/test.yml): PYTEST_SHARD=i/n keeps the tests of
# the files dealt to shard i. Whole files, so a module's fixtures and order stay as they are; every
# file lands in exactly one shard (tests/test_ci_changes.py). The files are dealt by their running
# time (tests/shard-weights.json, seconds, measured; a file not listed counts 1 s), longest first,
# each to the shard with the least so far: the shards end together. Dealt by a hash of the path,
# one shard of three held 354 s of tests and another 264.
_WEIGHTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shard-weights.json")


def shards_of(paths, total):
    import json
    try:
        with open(_WEIGHTS, encoding="utf-8") as f:
            weights = json.load(f)
    except FileNotFoundError:
        weights = {}
    load = [0.0] * total
    out = {}
    for p in sorted({p.replace(os.sep, "/") for p in paths}, key=lambda p: (-weights.get(p, 1.0), p)):
        i = min(range(total), key=lambda k: (load[k], k))
        load[i] += weights.get(p, 1.0)
        out[p] = i + 1
    return out


def shard_of(path, total):
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)) for f in glob.glob(os.path.join(here, "test_*.py"))]
    return shards_of(files + [path], total)[path.replace(os.sep, "/")]


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("PYTEST_SHARD", "")
    if not spec:
        return
    index, total = (int(x) for x in spec.split("/"))
    assert 1 <= index <= total, f"PYTEST_SHARD={spec}"
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)) for f in glob.glob(os.path.join(here, "test_*.py"))]
    dealt = shards_of(files + [item.nodeid.split("::")[0] for item in items], total)
    keep, drop = [], []
    for item in items:
        (keep if dealt[item.nodeid.split("::")[0].replace(os.sep, "/")] == index else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


import pytest  # noqa: E402


@pytest.fixture
def socket_dir():
    """A short directory for Unix sockets: a socket path is limited to 108 bytes, and a runner's tmp_path is
    longer than that once a caller's directory and the socket's name are added."""
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="sk-", dir="/tmp")
    yield d
    shutil.rmtree(d, ignore_errors=True)
