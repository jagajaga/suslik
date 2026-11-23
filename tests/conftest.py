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
_GRAPH_TOOLS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "graph-tools"))
if os.path.isdir(_GRAPH_TOOLS_DIR) and _GRAPH_TOOLS_DIR not in sys.path:
    sys.path.insert(0, _GRAPH_TOOLS_DIR)


# CI splits the suite into shards (.github/workflows/test.yml): PYTEST_SHARD=i/n keeps the tests
# of the files whose path hashes to i. Whole files, so a module's fixtures and order stay as they
# are; every file lands in exactly one shard (tests/test_ci_changes.py).
def shard_of(path, total):
    import zlib
    return zlib.crc32(path.replace(os.sep, "/").encode()) % total + 1


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("PYTEST_SHARD", "")
    if not spec:
        return
    index, total = (int(x) for x in spec.split("/"))
    assert 1 <= index <= total, f"PYTEST_SHARD={spec}"
    keep, drop = [], []
    for item in items:
        (keep if shard_of(item.nodeid.split("::")[0], total) == index else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep
