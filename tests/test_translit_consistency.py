# SPDX-License-Identifier: AGPL-3.0-only
"""F-025/26/27: transliteration used for identity resolution MUST be the same in every pipeline
stage, or the same person transliterates to different identity keys in different stages (a silent
fusion/dedup bug).

The stages are moving off hand-written Cyrillic->Latin tables to the `anyascii` library (no
vocabularies). A stage is consistent when it calls anyascii and carries no table of its own; while
the move is in flight, the stages that still carry a table must carry the same one. The modules live
in different containers, so this reads their source with ast instead of importing them.
"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

STAGES = (
    ("scripts/resolve-entities.py", "_TR"),
    ("graph-ui/app.py", "_TRANSLIT"),
    ("graphiti-feeder/gmail_feeder.py", "_CYR_TO_LAT"),
    ("openclaw/skills/people-registry/people_names.py", "_CYR_TO_LAT"),
)


def _table(tree: ast.AST, var: str):
    for node in ast.walk(tree):
        names, value = [], None
        if isinstance(node, ast.Assign):                       # `_TR = {...}`
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]                           # `_CYR_TO_LAT: dict = {...}`
            value = node.value
        if var in names and value is not None:
            return ast.literal_eval(value)
    return None


def _uses_anyascii(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "anyascii":
            return True
        if isinstance(node, ast.Import) and any(a.name == "anyascii" for a in node.names):
            return True
    return False


def _stages():
    out = {}
    for rel, var in STAGES:
        path = ROOT / rel
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        out[rel] = (_uses_anyascii(tree), _table(tree, var))
    return out


def test_each_stage_uses_the_library_or_a_table_not_both():
    for rel, (lib, table) in _stages().items():
        assert lib or table is not None, f"{rel}: neither anyascii nor a transliteration table"
        assert not (lib and table is not None), f"{rel}: anyascii AND its own table (two schemes)"


def test_remaining_tables_agree():
    tables = {rel: t for rel, (_lib, t) in _stages().items() if t is not None}
    keys = set().union(*tables.values()) if tables else set()
    diffs = {k: {rel: t.get(k) for rel, t in tables.items()} for k in sorted(keys)
             if len({t.get(k) for t in tables.values()}) > 1}
    assert not diffs, ("transliteration tables diverged -> same person yields different identity keys "
                       f"per stage: {diffs}")


def test_gmail_feeder_matches_people_registry_scheme():
    """The Gmail matcher and the people registry resolve the same people: one scheme for both."""
    st = _stages()
    gm = st["graphiti-feeder/gmail_feeder.py"]
    pr = st["openclaw/skills/people-registry/people_names.py"]
    assert gm == (True, None), "gmail_feeder must transliterate with anyascii and carry no table"
    if pr[1] is not None:
        pytest.xfail("people-registry still carries its own table (its no-vocabulary change is pending)")
    assert pr == (True, None), "people_names must transliterate with anyascii, like gmail_feeder"
