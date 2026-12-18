# SPDX-License-Identifier: AGPL-3.0-only
"""A2 on the sending side: how an answer names where one of his days lies (render), and what the senders check of the
day signer's his-days statement. The country goes in brackets after his date, by CLDR's name (territories.json)."""
import datetime as dt
import os
import subprocess
import sys
import zoneinfo

import pytest

import canonical as CN
import render as R

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_svalbard_and_jan_mayen_are_named_as_norway_in_every_language():
    sys.path.insert(0, os.path.join(ROOT, "frontdesk"))
    import make_territories as MT
    assert MT.REPORTED_UNDER == {"SJ": "NO"}
    for lang in R.languages():
        assert R.place_name(lang, {"country": "SJ"}) == R.place_name(lang, {"country": "NO"}), lang


def test_the_names_are_what_babel_makes():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "frontdesk", "make_territories.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("code, en, ru", [
    ("DE", "Germany", "Германия"),               # his own country first
    ("NL", "Netherlands", "Нидерланды"),
    ("US", "United States", "Соединенные Штаты"),
    ("CY", "Cyprus", "Кипр"),
    ("FR", "France", "Франция")])
def test_a_country_goes_by_its_cldr_name(code, en, ru):
    assert (R.place_name("en", {"country": code}), R.place_name("ru", {"country": code})) == (en, ru)


def _zone_tab() -> set:
    for d in zoneinfo.TZPATH:
        p = os.path.join(d, "zone.tab")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return {line.split("\t")[0] for line in f if line.strip() and not line.startswith("#")}
    pytest.skip("no zone.tab here")


def test_every_country_a_zone_can_name_has_a_name_in_every_language_and_it_is_a_body_text():
    codes = _zone_tab()
    assert len(codes) > 200
    for lang in R.languages():
        for code in sorted(codes):
            name = R.place_name(lang, {"country": code})
            assert CN.canonical(name, (lang,)) == name, (lang, code)


@pytest.mark.parametrize("place", [None, {}, {"country": "de"}, {"country": "DEU"}, {"country": "QQ"},
                                   {"country": "DE", "city": "Berlin"}])
def test_a_place_without_a_name_makes_no_body(place):
    with pytest.raises(R.RenderError):
        R.place_name("en", place)


def test_a_language_without_names_makes_no_body(monkeypatch):
    monkeypatch.setattr(R, "_territories", lambda: {"en": {"DE": "Germany"}, "ru": {"DE": " "}})
    assert R.place_name("en", {"country": "DE"}) == "Germany"
    with pytest.raises(R.RenderError):
        R.place_name("ru", {"country": "DE"})


def test_the_place_goes_in_brackets_after_his_dates_once_per_run():
    d = [dt.date(2026, 12, 18), dt.date(2026, 12, 19), dt.date(2026, 12, 21)]
    de = {"country": "DE"}
    assert R._T("en", None).runs(d, False, {x: de for x in d}) == "Fri 18 Dec–Sat 19 Dec (Germany), Mon 21 Dec (Germany)"
    assert R._T("ru", None).date(d[0], place=de) == "пт, 18 дек (Германия)"
    assert R._T("en", None).runs(d[:2], False, {d[1]: de}) == "Fri 18 Dec, Sat 19 Dec (Germany)"
    assert R._T("en", None).runs(d, False) == "Fri 18 Dec–Sat 19 Dec, Mon 21 Dec"


def _row(date, segs, state):
    return {"k": "day", "id": f"d:pe_kim:{date}", "person": "pe_kim", "date": date, "precision": "segments",
            "state": state, "segs": segs, "times": None, "local": None, "place": {"country": "DE"}}


def _part(precision, cut=None, name_place=False):
    return {"n": 0, "intent": "availability", "range": {"from": "2027-01-14", "to": "2027-01-15"}, "slot": None,
            "precision": precision, "where": "country", "meeting": None, "quotes": [], "cut": cut or {},
            "name_place": name_place}


ROWS = {r["id"]: r for r in (_row("2027-01-14", {"morning": "busy", "afternoon": "free", "evening": "free"}, "busy"),
                             _row("2027-01-15", {s: "free" for s in R.SEGMENTS}, "free"))}


def test_by_segment_a_date_is_told_from_the_first_to_the_last_part_the_statement_names():
    body = R.render_one([_part("segments", {"2027-01-14": ["afternoon", "evening"]}, True)], ROWS, "en", {}, "Alex", "pe_kim",
                        "Asia/Tokyo")
    assert body == ("Thu 14 Jan (Germany): Alex's afternoon mostly free; Alex's evening mostly free.\n"
                    "Fri 15 Jan (Germany): mostly free all day.")
    assert R.told_segments(_part("segments", {"2027-01-14": ["evening", "evening"]}), dt.date(2027, 1, 14)) \
        == ("evening",)
    with pytest.raises(R.RenderError):
        R.render_one([_part("segments", {"2027-01-14": ["night", "evening"]})], ROWS, "en", {}, "Alex", "pe_kim", None)


def test_a_coarse_answer_says_the_days_own_state_even_on_a_day_half_over():
    whole = R.render_one([_part("free_busy_day")], ROWS, "ru", {}, "Alex", "pe_kim", None)
    assert R.render_one([_part("free_busy_day", {"2027-01-14": ["evening", "evening"]})], ROWS, "ru", {}, "Alex", "pe_kim",
                        None) == whole == "Alex: в основном свободно — пт, 15 янв.\nAlex: занято — чт, 14 янв."
