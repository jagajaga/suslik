# SPDX-License-Identifier: AGPL-3.0-only
"""An automatic circle sends Suslik's answer if the owner does not (frontdesk/core_sched.py `auto_release`,
`auto_item`; frontdesk/sender.py `auto_draft`; PROTOCOL.md §10 "Suslik's written answer"): what goes at the
release moment is the drafter's text, exactly, after the checks an answer the owner sends passes (the senders' row
check of every fact it was given, the circle's policy then); with no ready
answer, or any check failing, nothing goes and the question waits for him, never a template in its place. Invented
names, ids and keys only."""
import datetime as dt
import json
import os

import pytest

import assertion as AS
import chains as CH
import compkey
import core_decide as D
import core_sched as S
import daysign as DS
import proto as P
import sender as SND
from frontdesk_core_kit import NOW, Kit
from test_frontdesk_core import another_day, answers, opened_summary, ready_ask, sender_state
from test_frontdesk_core_review import _suspend, auto_on, first_then_another

RELEASE = NOW + 3600_000                    # a release moment: the digest's (NOW + 15 min) plus 45 minutes
MOMENT = RELEASE - S.RELEASE_DELAY_MS


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def autos(kit):
    s, ob = kit.call("GET", "/v1/outbound", query={"after": "0", "wait": "0"}, router=kit.gate)
    return [i["item"] for i in ob["items"] if i["item"]["type"] == "auto"]


def fell(kit):
    return [x["reason"] for x in (opened_summary(kit) or {"fell_back": []})["fell_back"]]


def is_open(kit, a):
    return kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "open"


def card_item(kit, a):
    s, out = kit.call("GET", "/v1/asks", query={"state": "open"})
    assert s == 200, out
    (it,) = [c for c in out["cards"] if c["card"] and c["card"]["obj"]["ask"] == a]
    return it, out["words"]


def checker(kit, a):
    """The senders' state for the ask, as desk-gate holds it: the device credential that sent it."""
    state = sender_state(kit, a)
    state.asks[a]["cred"] = AS.cred_sha256(kit.cred_pub)
    return state


# ------------------------------------------------------------------------------------------------ what goes

OTHER = "tc_BBBBBBBB"          # sorts after the kit's circle, so the kit's circle is the one that answers by itself


def test_a_first_answer_to_a_new_person_waits_for_him(kit):
    a = ready_ask(kit)
    auto_on(kit)
    assert S.auto_release(kit.desk, RELEASE) == []
    assert is_open(kit, a) and fell(kit) == ["first_ask"]


# ------------------------------------------------------------------------------------------------ the app

def _hhmm(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M")       # the kit's home zone: UTC


def _decided(kit, a) -> bool:
    return kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "decided"


def _goes_only_at_the_time_shown(kit, a, said_at: int, release: int) -> None:
    """From `said_at` the card says it goes at `release`, at least the whole delay later; a tick every five minutes up
    to a minute before it sends nothing, and the tick at that very time sends it. The day signer and desk-export run
    first, as their timers do, so the rows hold to the end."""
    assert S.RELEASE_DELAY_MS <= release - said_at < 2 * 3600_000, (said_at, release)
    kit.release_run()
    t = kit.clock()
    while t < release - 60_000:
        t = min(t + 5 * 60_000, release - 60_000)
        kit.clock.t = t
        S.tick(kit.desk)
        assert is_open(kit, a), f"it went at {_hhmm(t)}, the card said {_hhmm(release)}"
        assert card_item(kit, a)[0]["auto"] == {"goes": True, "release_at": release, "why": None}
    kit.clock.t = release
    S.tick(kit.desk)
    assert _decided(kit, a)


# ------------------------------------------------------------------------------------------------ the checkers

def _cosign_entry(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, RELEASE)] == [a]
    with open(os.path.join(kit.dir, "check-in", "auto", f"{a}.json"), encoding="utf-8") as f:
        return a, json.load(f)


def _grant(kit, level):
    """The circle grants availability at `level`. It still tells his country, so it shares something: a circle that
    shares nothing at all is a block (sender.ReleaseState.blocked_by), and its people get no word of it either."""
    pol = SND.release_state(kit.owner.state()).policies[kit.circle]
    kit.owner.commit("release", "policy.set", f"policy:{kit.circle}", {
        "circle": kit.circle, "contours": pol["contours"],
        "intents": {**pol["intents"], "whereabouts": "country", "availability": level},
        "trip_lead_days": 3, "quotes_auto": False})


def test_a_switch_is_never_turned_on_for_what_the_circle_grants_nothing_of(kit):
    """core_routes' _auto_leaves: on only for an intent the circle grants above `none` once the save is applied (its
    own policy leaf, else the policy now); the switch screen does not offer it."""
    kit.setup_person()
    path = f"/v1/trust-circles/{kit.circle}"

    def switch(intent, on=True):
        return ("release", "auto_switch.set", f"auto:{kit.circle}:{intent}",
                {"circle": kit.circle, "intent": intent, "on": on})

    def policy(intents):
        return ("release", "policy.set", f"policy:{kit.circle}", {"circle": kit.circle, "contours": [],
                                                                  "intents": intents, "trip_lead_days": 3,
                                                                  "quotes_auto": False})
    seq = len(kit.owner.state().records["release"])
    s, out = kit.call("PUT", path + "/auto", kit.signed([switch("plans")]))
    assert (s, out.get("code")) == (422, "auto_ungranted"), out
    s, out = kit.call("PATCH", path, kit.signed([policy({"availability": "none"}), switch("availability")]))
    assert (s, out.get("code")) == (422, "auto_ungranted"), out
    assert len(kit.owner.state().records["release"]) == seq and not kit.desk.view().auto
    _s, got = kit.call("GET", path + "/auto")
    rows = {x["intent"]: x["allowed"] for x in got["rows"]}
    assert rows["availability"] is True and rows["plans"] is False
    s, out = kit.call("PATCH", path, kit.signed([policy({"availability": "free_busy_day", "plans": "free_busy_day"}),
                                                 switch("plans")]))
    assert s == 200, out
    assert kit.desk.view().auto.get((kit.circle, "plans"))


# ------------------------------------------------------------------------------------------------ the review of #270

SWIM = "I swim at the Northside pool every Sunday at seven."


def _kinds(rows):
    return sorted({r["obj"]["k"] for r in rows})
