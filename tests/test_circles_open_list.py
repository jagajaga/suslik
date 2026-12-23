# SPDX-License-Identifier: AGPL-3.0-only
"""GET /v1/asks?state=open as the owner's apps read it, over the real routes and the real desk-gate: an answer he has
sent stays in it, with its card and its time, until it has gone, so "Will send at" and Undo are within reach; an ask
that came back is as open as a new one (`decided` null). On the desks of tests/test_circles_e2e.py; invented names only."""
from __future__ import annotations

import pytest

import core_decide as D
from test_circles_e2e import Front, _registered
from test_circles_undo import answered, fetched, pass_the_slot, sign_undo, to_core


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    yield f
    f.close()


def listed(front: Front, state: str = "open") -> dict:
    """{ask: its entry in that list}."""
    s, page = front.kit.call("GET", "/v1/asks", query={"state": state})
    assert s == 200, page
    return {c.get("ask") or c["card"]["obj"]["ask"]: c for c in page["cards"]}


def asked(front: Front, text: str = "Is Alex free on the 21st?") -> str:
    ask_id, _ = front.ask(text)
    front.gate_round()
    return ask_id


def approve(front: Front, ask_id: str) -> int:
    """He signs the card, and desk-gate stores the answer: the ms it will leave at."""
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id), ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    return fetched(front, ask_id)
