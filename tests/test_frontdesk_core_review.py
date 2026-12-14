# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core against the independent review of feat/circles-core: each finding as the rule it breaks, held by a test
(and, in tests/test_frontdesk_core_mutants.py, a mutant that breaks the rule). Invented names and data only."""
import json

import pytest

import core_decide as D
import core_sched as S
from frontdesk_core_kit import NOW, Kit
from test_frontdesk_core import another_day, answers, ready_ask


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def auto_on(kit, intent="availability"):
    s, out = kit.call("PUT", f"/v1/trust-circles/{kit.circle}/auto", kit.signed([
        ("release", "auto_switch.set", f"auto:{kit.circle}:{intent}",
         {"circle": kit.circle, "intent": intent, "on": True})]))
    assert s == 200, out


def first_then_another(kit):
    first = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(first))
    assert out["results"][0]["state"] == "queued", out
    return first, another_day(kit)


# ------------------------------------------------------------------------------------------------ budgets (§7.6)

def test_the_same_range_again_within_a_week_is_over_budget(kit):
    first = ready_ask(kit)
    (s, out), _ = kit.decide(kit.decision_leaves(first))
    again, s, out = kit.ask(text="Is Alex free on the 20th to 22nd?")
    kit.desk.process_pending()
    card, _ = kit.card(again)
    assert card["parts"][0]["reason"] == "over_budget" and card["ready_reason"] == "over_budget"


def test_released_days_per_ask_and_per_month_are_budgets(kit):
    kit.setup_person()
    kit.days(kit.person, "2027-01-20", 3)
    kit.flag(kit.person, {"from": "2027-01-20", "to": "2027-01-22"})
    kit.budget(kit.person, days_ask=2)
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    assert kit.card(a)[0]["parts"][0]["reason"] == "over_budget"
    kit.budget(kit.person, days_ask=120, days_month=2)
    kit.desk.redraft()
    assert kit.card(a)[0]["parts"][0]["reason"] == "over_budget"
    kit.budget(kit.person, days_ask=120, days_month=180)
    kit.desk.redraft()
    assert kit.card(a)[0]["parts"][0]["status"] == "draft"


def test_quotes_per_week_are_a_budget(kit):
    kit.setup_person(intents={"availability": "free_busy_day", "preference": "quotable"})
    for t in ("I mostly cycle to work.", "Tea in the morning, coffee never.", "Chess on Friday evenings."):
        kit.quote(t)
    kit.days(kit.person, "2027-01-20", 3)
    text = "Does Alex cycle to work?"
    kit.parse = {"asks": [{"intent": "preference", "range": None, "slot": None, "topic": [[10, 23]]}],
                 "about": "owner", "lang": "en"}
    a, s, _ = kit.ask(text=text)
    kit.desk.process_pending()
    part = kit.card(a)[0]["parts"][0]
    assert part["status"] == "draft" and part["quotes"], part
    kit.budget(kit.person, quotes_week=0)
    kit.desk.redraft()
    assert kit.card(a)[0]["parts"][0]["reason"] == "over_budget"


# ------------------------------------------------------------------------------------------------ holds (§7.1 step 5)

def test_a_hold_raised_after_the_draft_stops_the_owners_send(kit):
    first, a = first_then_another(kit)
    assert kit.card(a)[0]["ready"], kit.card(a)[0]["ready_reason"]
    kit.desk._alert(kit.person, "rate")
    (s, out), _ = kit.decide(kit.decision_leaves(a))
    assert out["results"][0]["state"] == "changed"
    assert answers(kit, a) == []
    assert kit.card(a)[0]["parts"][0]["reason"] == "hold"


def test_a_hold_raised_after_the_digest_stops_the_automatic_answer(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    kit.desk._alert(kit.person, "sweep")
    assert S.auto_release(kit.desk, NOW + 3600_000) == []
    day = kit.desk.today(kit.desk.home_tz()).isoformat()
    assert [x["reason"] for x in kit.desk.db.meta(f"auto_summary:{day}")["fell_back"]] == ["hold"]


# ------------------------------------------------------------------------------------------------ the ledger (§7.4)

def test_an_automatic_answer_is_written_to_the_released_ledger(kit):
    first, a = first_then_another(kit)
    auto_on(kit)
    assert [x["ask"] for x in S.auto_release(kit.desk, NOW + 3600_000)] == [a]
    rows = kit.desk.db.q("SELECT row_ids, values_json, sent_at FROM released WHERE ask_id=?", a)
    assert rows and rows[0]["sent_at"] == NOW + 3600_000
    assert json.loads(rows[0]["values_json"])["days"] == {"2027-01-22": "busy"}
