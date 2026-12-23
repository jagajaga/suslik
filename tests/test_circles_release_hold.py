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


def test_questions_about_others_raise_no_hold(kit):
    """A question about someone else is one the circles answer (the owner, 2026-12-21): many in a day hold nothing."""
    for i in range(8):
        ask(kit, about="someone_else")
        assert held(kit) is None, i


def test_no_total_or_daily_count_holds_a_question_after_a_lift(kit):
    """Only a burst raises a hold; after its lift, a person asking all week is read every time: there are no ask
    budgets any more (no first-week total, no daily count)."""
    last = [ask(kit, minutes=1) for _ in range(5)][-1][0]
    lift(kit, last)
    cards = [ask(kit, minutes=300)[1] for _ in range(12)]
    assert all(c["ready_reason"] not in ("over_budget", "hold") for c in cards) and held(kit) is None
    assert len(kit.llm_calls) == 17
