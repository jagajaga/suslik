# SPDX-License-Identifier: AGPL-3.0-only
"""The bound object's fields (PROTOCOL.md §12) are defined once, as proto.BIND_FIELDS, which desk-gate, desk-core and
the day signer import. The asker page cannot import Python, so its own BIND_FIELDS in lib.js must equal it; a field
added on either side alone is caught here."""
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "frontdesk"))
import proto as P  # noqa: E402

LIB = os.path.join(ROOT, "stack", "public", "asker", "lib.js")
DECL = re.compile(r"^const BIND_FIELDS = (\[[^\]\n]*\]);$", re.M)


def lib_fields(src: str) -> list[str]:
    found = DECL.findall(src)
    assert len(found) == 1, "lib.js declares BIND_FIELDS once, on one line"
    return json.loads(found[0])


def differ(src: str, fields) -> list[str]:
    """Why lib.js's BIND_FIELDS is not `fields`, or []: the page compares a sorted key list, so it must be sorted."""
    mine = lib_fields(src)
    why = [f"{f} only in lib.js" for f in sorted(set(mine) - set(fields))]
    why += [f"{f} only in proto.py" for f in sorted(set(fields) - set(mine))]
    return why + (["lib.js's list is not sorted, or repeats one"] if mine != sorted(set(mine)) else [])


def test_the_page_binds_the_same_fields_as_proto():
    with open(LIB, encoding="utf-8") as f:
        assert differ(f.read(), P.BIND_FIELDS) == []
    assert isinstance(P.BIND_FIELDS, frozenset) and "body_sha256" in P.BIND_FIELDS


@pytest.mark.parametrize("side", ["lib.js", "proto.py", "unsorted"])
def test_a_field_added_on_one_side_is_caught(side):
    with open(LIB, encoding="utf-8") as f:
        src = f.read()
    fields = P.BIND_FIELDS
    if side == "lib.js":
        src = DECL.sub(lambda m: f"const BIND_FIELDS = {json.dumps(sorted(lib_fields(src) + ['zone']))};", src)
    elif side == "proto.py":
        fields = fields | {"zone"}
    else:
        src = DECL.sub(lambda m: f"const BIND_FIELDS = {json.dumps(sorted(lib_fields(src), reverse=True))};", src)
    assert differ(src, fields) != []
