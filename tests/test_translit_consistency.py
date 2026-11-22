# SPDX-License-Identifier: AGPL-3.0-only
"""F-025/26/27: the Cyrillic->Latin transliteration maps used for identity resolution MUST be
identical across every pipeline stage, or the same person transliterates to different identity
keys in different stages (a silent fusion/dedup bug). This test extracts the map literals from
source with ast (no import — the modules live in different containers) and asserts they agree.
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _extract_dict(rel_path: str, var: str) -> dict:
    src = (ROOT / rel_path).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        names, value = [], None
        if isinstance(node, ast.Assign):                       # `_TR = {...}`
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]                           # `_CYR_TO_LAT: dict = {...}`
            value = node.value
        if var in names and value is not None:
            return ast.literal_eval(value)
    raise AssertionError(f"{var} not found in {rel_path}")


def test_cyrillic_translit_maps_identical_across_stages():
    tr = _extract_dict("scripts/resolve-entities.py", "_TR")
    translit = _extract_dict("graph-ui/app.py", "_TRANSLIT")
    cyr2lat = _extract_dict("graphiti-feeder/gmail_feeder.py", "_CYR_TO_LAT")
    people = _extract_dict("openclaw/skills/people-registry/people_names.py", "_CYR_TO_LAT")
    keys = set(tr) | set(translit) | set(cyr2lat) | set(people)
    diffs = {k: (tr.get(k), translit.get(k), cyr2lat.get(k), people.get(k))
             for k in sorted(keys)
             if not (tr.get(k) == translit.get(k) == cyr2lat.get(k) == people.get(k))}
    assert not diffs, ("transliteration maps diverged -> same person yields different identity keys "
                       f"per stage. (resolve-entities, graph-ui, gmail_feeder, people-registry) per char: {diffs}")


def test_forward_scheme_matches_reverse_digraphs():
    # The forward maps now use the standard scheme (yo/kh/ts/y) that the reverse maps assume.
    cyr2lat = _extract_dict("graphiti-feeder/gmail_feeder.py", "_CYR_TO_LAT")
    assert (cyr2lat["ё"], cyr2lat["х"], cyr2lat["ц"], cyr2lat["й"]) == ("yo", "kh", "ts", "y")
