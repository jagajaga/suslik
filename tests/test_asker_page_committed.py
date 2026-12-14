# SPDX-License-Identifier: AGPL-3.0-only
"""The committed forms' fields (PROTOCOL.md §4) are defined once, by proto.genesis_committed and chains.committed, and
a decision.page leaf's (§3) by proto.PAGE_KEYS. The asker page cannot import Python, so the key lists lib.js requires
of what desk-gate serves must equal theirs: a field added on either side alone (a time let through, say) is caught
here."""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "frontdesk"), os.path.join(ROOT, "tests")]
import chains as CH  # noqa: E402
import proto as P  # noqa: E402
from frontdesk_kit import Owner  # noqa: E402

LIB = os.path.join(ROOT, "stack", "public", "asker", "lib.js")


def lib_text() -> str:
    with open(LIB, encoding="utf-8") as f:
        return f.read()


def lib_list(name: str, text: str | None = None) -> list:
    found = re.findall(rf"^const {name} = (\[[^\]\n]*\]);$", text if text is not None else lib_text(), re.M)
    assert len(found) == 1, f"lib.js declares {name} once, on one line"
    return json.loads(found[0])


def test_the_page_requires_exactly_the_committed_forms(tmp_path):
    o = Owner(str(tmp_path))
    rec = o.commit("approvers", "approver.add", "approver:tablet",
                   {"key": P.key_id(P.pub_of(k := P.new_key())), "pub": P.pub_of(k), "kind": "hardware"})
    with open(CH.record_path(str(tmp_path), "approvers", rec.seq), "rb") as f:
        committed = CH.committed(P.dcbor_decode(f.read()))
    for name, real in (("GENESIS_COMMITTED", P.genesis_committed(o.genesis)), ("RECORD_COMMITTED", committed)):
        mine = lib_list(name)
        assert mine == sorted(set(mine)) and set(mine) == set(real), name
    assert not {"ts", "salt"} & set(lib_list("GENESIS_COMMITTED"))
    assert not {"env", "ts", "ctr"} & set(lib_list("RECORD_COMMITTED"))


def page_keys_wrong(text: str) -> list:
    """How lib.js's PAGE_KEYS (in `text`) differs from proto.PAGE_KEYS, the decision.page leaf's fields (PROTOCOL.md
    §3): [] when it is the same set, sorted, each once."""
    mine = lib_list("PAGE_KEYS", text)
    wrong = [] if mine == sorted(set(mine)) else ["not sorted, or a name twice"]
    if set(mine) != set(P.PAGE_KEYS):
        wrong.append(f"differs from proto.PAGE_KEYS in {sorted(set(mine) ^ set(P.PAGE_KEYS))}")
    return wrong


def test_the_page_takes_exactly_the_protocol_page_leaf():
    assert page_keys_wrong(lib_text()) == []
    assert "ask" in P.PAGE_KEYS


def test_a_page_leaf_list_without_ask_is_caught():
    text = lib_text()
    mutant = text.replace('const PAGE_KEYS = ["ask", ', "const PAGE_KEYS = [", 1)
    assert mutant != text, "the mutant's text is in lib.js"
    assert page_keys_wrong(mutant) == ["differs from proto.PAGE_KEYS in ['ask']"]
