# SPDX-License-Identifier: AGPL-3.0-only
""""Release hold" (docs/CIRCLES.md §7.6): the questions that raised a hold raise no other once the owner has lifted it,
on the real desk-core with the real release store. Invented people, places and days only."""
import datetime as dt

import pytest

from core_desk import Desk
from frontdesk_core_kit import HOST, Kit

MIN, DAY = 60_000, 86400_000


@pytest.fixture
def kit(tmp_path):
    k = Kit(tmp_path)
    k.setup_person()
    k.days(k.person, "2027-01-20", 14)
    return k


def day(n):
    return (dt.date(2027, 1, 20) + dt.timedelta(days=n)).isoformat()


def ask(kit, n=0, minutes=20, about="owner"):
    """A question about the n-th day, some minutes after the one before: (its id, its card)."""
    kit.clock.t += minutes * MIN
    if minutes >= 20:                                         # the calendar job's and the signers' hourly runs
        kit.days(kit.person, "2027-01-20", 14)
    kit.parse = dict(kit.parse, about=about, asks=[dict(kit.parse["asks"][0], range={"from": day(n), "to": day(n)})])
    a = kit.ask(text=f"Is Alex free on {day(n)}?")[0]
    kit.desk.process_pending()
    return a, kit.card(a)[0]


def drafted(card):
    return card["body"] is not None and [p["status"] for p in card["parts"]] == ["draft"]


def signed_lift(kit):
    return kit.signed([("changes", "hold.lift", f"hold:{kit.person}", {"person": kit.person})])


def lift(kit, a, signed=None):
    return kit.call("POST", f"/v1/asks/{a}/release-hold", signed or signed_lift(kit))


def held(kit):
    row = kit.desk.db.one("SELECT reason FROM holds WHERE person=?", kit.person)
    return row and row["reason"]


def test_four_days_raise_a_hold_and_once_lifted_only_four_more_do(kit):
    asks = [ask(kit, n) for n in range(4)]
    assert [drafted(c) for _, c in asks] == [True, True, True, False] and held(kit) == "sweep"
    fourth = asks[3][0]
    assert asks[3][1]["ready_reason"] == "hold"               # the one that raised it says so itself
    s, out = lift(kit, fourth)
    assert s == 200 and sorted(out["released"]) == sorted(a for a, _ in asks)
    assert held(kit) is None and all(drafted(kit.card(a)[0]) for a, _ in asks)     # the redraw raised none again
    kit.flag(kit.person, {"from": day(3), "to": day(3)})
    kit.desk.refresh_flags()
    (s, out), _ = kit.decide(kit.decision_leaves(fourth))
    assert out["results"][0]["state"] == "queued", out
    for n in range(4, 7):
        assert drafted(ask(kit, n)[1]) and held(kit) is None, n
    assert ask(kit, 7)[1]["ready_reason"] == "hold" and held(kit) == "sweep"


def test_five_in_an_hour_raise_a_hold_and_once_lifted_only_five_more_do(kit):
    asks = [ask(kit, minutes=1) for _ in range(5)]
    assert held(kit) == "rate" and asks[4][1]["ready_reason"] == "hold"
    assert lift(kit, asks[4][0])[0] == 200
    for i in range(4):                                        # the 6th in a day: the questions a day start anew too
        assert drafted(ask(kit, minutes=1)[1]) and held(kit) is None, i
    assert ask(kit, minutes=1)[1]["ready_reason"] == "hold" and held(kit) == "rate"


def test_five_about_others_raise_a_hold_and_once_lifted_only_five_more_do(kit):
    asks = [ask(kit, about="someone_else") for _ in range(5)]
    assert held(kit) == "other"
    assert lift(kit, asks[0][0])[0] == 200 and held(kit) is None
    for i in range(4):
        ask(kit, about="someone_else")
        assert held(kit) is None, i
    ask(kit, about="someone_else")
    assert held(kit) == "other"


def test_a_restart_and_a_redraw_keep_the_moment_of_the_lift(kit):
    asks = [ask(kit, n)[0] for n in range(4)]
    lift(kit, asks[0])
    kit.desk = Desk(kit.dir, host=HOST, llm=kit.llm, clock=kit.clock, auto_answers=True)
    assert kit.desk.redraft(kit.person) == 4 and held(kit) is None
    assert all(drafted(kit.card(a)[0]) for a in asks)


def test_the_totals_go_on_after_a_lift(kit):
    """Ten in the first week, whatever he lifts: that limits how much a person may ask at all."""
    last = [ask(kit, minutes=1) for _ in range(5)][-1][0]
    lift(kit, last)
    for _ in range(5):
        ask(kit, minutes=300)
    assert ask(kit, minutes=300)[1]["ready_reason"] == "over_budget"
    assert len(kit.desk.db.q("SELECT 1 FROM asks WHERE person=?", kit.person)) == 11


def test_a_person_only_over_budget_gets_what_waits_read_and_no_count_starts_anew(kit):
    asks = [ask(kit, minutes=40)[0] for _ in range(7)]
    assert [kit.card(a)[0]["ready_reason"] for a in asks[5:]] == ["over_budget"] * 2 and held(kit) is None
    assert len(kit.llm_calls) == 5
    s, out = lift(kit, asks[6])
    assert s == 200 and sorted(out["released"]) == sorted(asks)
    assert len(kit.llm_calls) == 7 and all(drafted(kit.card(a)[0]) for a in asks)
    assert ask(kit, minutes=40)[1]["ready_reason"] == "over_budget"           # the next one is as before


def test_a_signature_lifts_one_hold_once(kit):
    """Posted again under a later hold it is refused, and the hold and the counts stay as they are."""
    asks = [ask(kit, n)[0] for n in range(4)]
    signed = signed_lift(kit)
    assert lift(kit, asks[0], signed)[0] == 200
    for n in range(4, 8):
        a = ask(kit, n)[0]
    was = kit.desk.db.one("SELECT at FROM lifts WHERE person=?", kit.person)["at"]
    assert held(kit) == "sweep" and lift(kit, a, signed)[0] == 409
    assert held(kit) == "sweep" and kit.card(a)[0]["ready_reason"] == "hold"
    assert kit.desk.db.one("SELECT at FROM lifts WHERE person=?", kit.person)["at"] == was
