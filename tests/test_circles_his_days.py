# SPDX-License-Identifier: AGPL-3.0-only
"""Which of HIS days a question is about (frontdesk/hisdays.py) and the day signer's his-days statement
(frontdesk/daysign.py): the asker's dates are a stretch of real time in her zone, and only the day signer, which knows
his home zone, turns them into his dates. The cases in frontdesk/hisdays_cases.json are the decided ones; the rest
are the statement entry's own rules; tests/test_frontdesk_daysign.py has the statement the day signer signs.
Invented questions."""
import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import hisdays as HD

CASES = json.loads(Path(HD.__file__).with_name("hisdays_cases.json").read_text(encoding="utf-8"))


def _outcome(c: dict, place: bool) -> dict:
    got = HD.part(c["kind"], c["asked"], ZoneInfo(c["zone"]), ZoneInfo(c["home"]), CASES["hours"], c["drafted_at"],
                  place, set(c["away"]))
    return {"reason": got["reason"], "name_place": got["name_place"], "dates": got["dates"],
            "parts": [list(p) for p in got["parts"]]}


@pytest.mark.parametrize("side", ["place", "no_place"])
@pytest.mark.parametrize("case", CASES["cases"], ids=lambda c: c["id"])
def test_his_days_of_a_question(case, side):
    """Every decided case, both ways: when the answer may say whose days they are, and when it may not."""
    assert _outcome(case, side == "place") == case[side], case["why"]


def _case(cid: str) -> dict:
    return next(c for c in CASES["cases"] if c["id"] == cid)


def _entry(cid: str, place: bool = True, n: int = 0) -> dict:
    c = _case(cid)
    return HD.entry(n, c["kind"], c["asked"], ZoneInfo(c["zone"]), ZoneInfo(c["home"]), CASES["hours"],
                    c["drafted_at"], place, set(c["away"]))


def test_a_statement_entry_names_his_date_and_leaves_the_edge_out():
    """Friday in Tokyo begins on his Thursday afternoon in Berlin: the entry is his Friday, said as his ("in
    Germany"), and his Thursday is the edge it leaves out. Without a place to name, there is none."""
    assert _entry("tomorrow-tokyo-berlin") == {"n": 0, "dates": ["2026-12-18"], "cut": {},
                                               "dropped": ["2026-12-17"], "name_place": True, "whole": False,
                                               "reason": None}
    assert _entry("tomorrow-tokyo-berlin", place=False) == {
        "n": 0, "dates": [], "cut": {}, "dropped": [], "name_place": False, "whole": False, "reason": "two_days"}
    assert _entry("plain", n=2) == {"n": 2, "dates": ["2026-12-18"], "cut": {}, "dropped": [], "name_place": False,
                                    "whole": False, "reason": None}


def test_a_statement_entry_cuts_a_date_not_told_whole_to_its_parts():
    """The first and last of his parts told on a date: what is left of one already begun, or the end of the asked
    stretch (Friday asked from Tokyo ends at 16:00 his time). A meeting is told by its slot: no cut."""
    assert _entry("half-the-day-gone")["cut"] == {"2026-12-17": ["evening", "evening"]}
    week = _entry("held-week-half-gone")
    assert week["dates"] == ["2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"]
    assert week["cut"] == {"2026-12-17": ["afternoon", "evening"]} and week["dropped"] == []
    assert _entry("held-and-two-zones")["cut"] == {"2026-12-18": ["morning", "afternoon"]}
    meeting = _entry("meeting-tokyo-morning-his-thursday")
    assert meeting["dates"] == ["2026-12-17"] and meeting["cut"] == {}


def test_a_statement_entry_is_whole_when_one_asked_slot_lies_on_two_of_his_dates():
    """Hours asked from Tokyo that run over his midnight in Berlin: both of his dates, all of them or none."""
    asked = {"start": "2026-12-18T07:00", "minutes": 120}           # 23:00 to 01:00 his time
    hours = {"morning": [8, 12], "afternoon": [12, 18], "evening": [18, 24]}
    at = int(dt.datetime(2026, 12, 17, 9, tzinfo=dt.timezone.utc).timestamp() * 1000)
    e = HD.entry(0, "part", asked, ZoneInfo("Asia/Tokyo"), ZoneInfo("Europe/Berlin"), hours, at, True, set())
    assert e["dates"] == ["2026-12-17"] and e["whole"] is False      # his night after midnight: not a date of his
    hours = {"morning": [0, 12], "afternoon": [12, 18], "evening": [18, 24]}
    e = HD.entry(0, "part", asked, ZoneInfo("Asia/Tokyo"), ZoneInfo("Europe/Berlin"), hours, at, True, set())
    assert e["dates"] == ["2026-12-17", "2026-12-18"] and e["whole"] is True and e["name_place"] is False


@pytest.mark.parametrize("country, one", [("DE", True), ("JP", True), ("ES", False), ("US", False), ("PT", False),
                                          ("AU", False)])
def test_a_country_has_one_clock_only_when_every_zone_of_it_shows_the_same_time(country, one):
    """Spain has the Canaries an hour behind, Portugal the Azores: naming either beside his days could be wrong."""
    assert HD.one_clock(country, dt.date(2027, 1, 13)) is one


def test_a_moment_the_clock_jumps_over_lands_after_the_jump():
    berlin = ZoneInfo("Europe/Berlin")
    at = HD.local_ms(dt.date(2027, 3, 28), 2.5, berlin)
    assert dt.datetime.fromtimestamp(at / 1000, berlin).strftime("%H:%M") == "03:30"
    twice = HD.local_ms(dt.date(2026, 10, 25), 2.5, berlin)            # the first of the two
    assert dt.datetime.fromtimestamp(twice / 1000, dt.timezone.utc).strftime("%H:%M") == "00:30"
