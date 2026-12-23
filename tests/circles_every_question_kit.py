# SPDX-License-Identifier: AGPL-3.0-only
"""Every kind of question a question can be read as (render.INTENTS), through the real desk-core, day signer,
desk-export, desk-gate with the senders' check, and the asker page's own check, up to an answer on the
page: the drafted answer where desk-core drafts one, the owner's own words, and the polite no. A kind it cannot draft
says why on its card. On the desks of tests/test_circles_e2e.py; invented names, places and days only."""
from __future__ import annotations

import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core_decide as D  # noqa: E402
import proto as P  # noqa: E402
import render as R  # noqa: E402
from frontdesk_core_kit import _write_key  # noqa: E402
from test_circles_e2e import CALENDAR, CIRCLE, PERSON, Front, NoGraph, _registered, page_verdict  # noqa: E402

DAYS = {"from": "2027-01-20", "to": "2027-01-22"}
SLOT = {"start": "2027-01-21T10:00", "minutes": 60}
STATEMENT = "I mostly read sailing novels."
# the match weighs a word by how few of his statements hold it: with one or two marked, a single word never counts
OTHERS = ("My coffee is always black.", "I cycle to the harbour.", "I learn the cello.", "Mondays are for pottery.")
MAY = {"availability": "free_busy_day", "whereabouts": "city", "plans": "free_busy_travel_day",
       "meeting_request": "free_busy_day", "recommendation": "quotable", "preference": "quotable", "status": "quotable"}


# three whole days around the 21st that an event no label has sorted yet fills: a run of hidden busy days, which the
# day signer flags (a change he has not looked at flags nothing any more)
NEW = {"account": "personal", "calendar_id": CALENDAR, "id": "ev-new", "uid": "ev-new",
       "start": "2027-01-20", "end": "2027-01-23", "all_day": True, "status": "confirmed",
       "organizer_self": True, "event_type": "default", "transparency": "opaque", "self_response": "accepted",
       "updated": "1", "assistant": False, "others": 0, "summary": "Invented event", "location": "", "time_zone": "UTC"}


@pytest.fixture
def desks(tmp_path):
    f = Front(tmp_path)
    _registered(f)
    k = f.kit
    k.owner.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": [], "intents": MAY, "trip_lead_days": 3, "quotes_auto": False})
    k.circle = CIRCLE
    for text in (STATEMENT, *OTHERS):
        k.quote(text)
    f.vault = str(tmp_path / "vault")
    os.makedirs(f.vault)
    f.desk.llm = k.llm                                     # the parse as each test sets it
    f.release_store()
    yield f
    f.close()


def part(intent: str, **kw) -> dict:
    """One part of a question as the parser returns it: a quote kind names its topic, not days."""
    days = None if intent in (*R.QUOTE_INTENTS, "other") else DAYS
    return {"intent": intent, "range": days, "slot": SLOT if intent == "meeting_request" else None,
            "topic": [[4, 18]] if intent in R.QUOTE_INTENTS else None, **kw}


def asked(f: Front, text: str, *parts) -> tuple[str, dict]:
    """(ask id, the question) once its card is final: drafted, the flag asked for and answered, drafted again."""
    f.at(f.now_ms + 2 * 3_600_000)                         # no repeat of the question before, and fresh rows
    f.release_store()
    f.kit.parse = {"asks": list(parts), "about": "owner", "lang": "en"}
    ask_id, ask = f.ask(text)
    f.gate_round()
    f.gate_round()
    return ask_id, ask


def arrives(f: Front, tmp, ask_id: str, ask: dict, leaves: list) -> dict:
    """The owner signs; desk-gate takes it at the first fetch, and at its slot the asker's page shows and checks it."""
    queued(f, leaves)
    f.gate.push_inbound()
    f.gate.poll_outbound(wait_s=0)
    delivered, at = f.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    assert delivered == 1, "the senders' check refused it"
    f.at(int(at * 1000) + 1000)
    f.gate.tick()
    item = f.page_asks()[ask_id]
    assert item["state"] == "answered"
    assert page_verdict(f, item, ask, tmp) in ("", None)
    return item["answer"]["body"]


def queued(f: Front, leaves: list) -> None:
    (s, out), _ = f.kit.decide(leaves, ts=f.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out


def own_words(f: Front, ask_id: str, text: str) -> list:
    """His own text, as the leaves he signs alone: no draft check before them."""
    return f.kit.decision_leaves(ask_id, kind="owner", body_text=text, preview_text=text, extra={
        "body": {"text": text}})
