# SPDX-License-Identifier: AGPL-3.0-only
"""The assistant must not cite itself.

The bot's own chat is in the corpus like any other: it summarises, infers, and generates task lists,
and the user pastes that output back. Retrieved unlabelled, those become "evidence" with a real ⟦id⟧
citation — the bot laundering its own old guess into a fact. Live example already in the graph: a
generated task table marking an order "✅ РЕШЕНО", falsified by a new order two weeks later.

Labelled, NOT dropped: the user's own messages live in that chat too, and extraction doesn't record
who spoke — dropping the namespace would destroy real evidence to remove derived evidence.
"""

import importlib.util
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


eng = _load("graph-tools/engine.py", "gt_engine_provenance")


class _E(eng.Engine):
    """Engine without a DB — label_ns() only needs the roster maps."""
    def __init__(self):
        self.uid2canon = {"123": "Artyom"}
        self.is_group = {}
        self.name2uid = {}


def test_assistant_namespace_is_flagged_not_primary():
    e = _E()
    label = e.label_ns("tg_100000009")
    assert "NOT primary evidence" in label
    assert "assistant" in label.lower()


def test_assistant_check_precedes_the_generic_tg_branch():
    """It is also a tg_ namespace — the generic branch must not win and call it someone's chat."""
    e = _E()
    assert "'s chat" not in e.label_ns("tg_100000009")


def test_a_real_contact_chat_is_unaffected():
    e = _E()
    assert e.label_ns("tg_123") == "Artyom's chat"


def test_assistant_namespaces_are_configurable():
    assert "tg_100000009" in eng.ASSISTANT_NAMESPACES
