# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/render.py, the template bodies the senders re-render byte for byte (docs/CIRCLES.md §6.3, §7.7), and the
shared vectors frontdesk/vectors/render.json and sender-checks.json. Invented names and places only."""
import copy
import json
import os
import re

import pytest

import canonical as CN
import chains as CH
import proto as P
import render as R
import sender as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RV = json.load(open(os.path.join(ROOT, "frontdesk", "vectors", "render.json"), encoding="utf-8"))
SV = json.load(open(os.path.join(ROOT, "frontdesk", "vectors", "sender-checks.json"), encoding="utf-8"))


@pytest.mark.parametrize("case", RV["cases"], ids=[c["name"] for c in RV["cases"]])
def test_render_vectors_byte_for_byte(case):
    body, preview = R.render(case["parts"], RV["rows"], case["lang"], case["wording"], RV["owner_name"],
                             RV["asker_tz"], case["owner_lang"], RV["person"])
    assert (body, preview) == (case["body"], case["preview"])
    assert CN.body_sha256(body) == case["body_sha256"]
    # every template body is already in canonical form, as the senders require
    assert CN.canonical(body, [case["lang"], case["owner_lang"]]) == body
    assert CN.canonical(preview, [case["owner_lang"]]) == preview


def test_refusal_and_holding_vectors():
    r = RV["refusal"]
    assert R.render_refusal(r["lang"], {}, RV["owner_name"], r["owner_lang"]) == (r["body"], r["preview"])
    for lang, text in RV["holding"].items():
        assert R.render_holding(lang, {}, RV["owner_name"]) == text


def test_never_free_alone_and_never_the_topic():
    """Templates say "mostly free", never "free", and hold nothing of the question."""
    for case in RV["cases"]:
        if case["lang"] == "en":
            assert not re.search(r"(?<!mostly )\bfree\b", case["body"]), case["name"]
    rows = RV["rows"]
    part = {"n": 0, "intent": "availability", "range": {"from": "2027-01-11", "to": "2027-01-12"}, "slot": None,
            "precision": "free_busy_day", "where": "none", "meeting": None, "quotes": [], "topic": [[0, 6]]}
    body, _ = R.render([part], rows, "en", {}, "Alex", "UTC", "en", RV["person"])
    assert "topic" not in body


def test_missing_or_coarser_rows_make_no_body():
    rows = copy.deepcopy(RV["rows"])
    part = {"n": 0, "intent": "availability", "range": {"from": "2027-01-11", "to": "2027-01-30"}, "slot": None,
            "precision": "free_busy_day", "where": "none", "meeting": None, "quotes": []}
    with pytest.raises(R.RenderError):
        R.render([part], rows, "en", {}, "Alex", "UTC", "en", RV["person"])        # past the rows
    part["range"] = {"from": "2027-01-11", "to": "2027-01-12"}
    rows["d:pe_dana:2027-01-11"]["precision"] = "free_busy_day"
    part["precision"] = "segments"
    with pytest.raises(R.RenderError):
        R.render([part], rows, "en", {}, "Alex", "UTC", "en", RV["person"])
    with pytest.raises(R.RenderError):
        R.render([part], RV["rows"], "en", {}, "Alex", "UTC", "en", "pe_eve")     # another person's rows


def test_hours_only_with_the_city_and_travel_only_where_allowed():
    rows = RV["rows"]
    seg = {"n": 0, "intent": "availability", "range": {"from": "2027-01-13", "to": "2027-01-13"}, "slot": None,
           "precision": "segments", "where": "none", "meeting": None, "quotes": []}
    for where, hours in (("none", False), ("country", False), ("city", True)):
        for text in R.render([{**seg, "where": where}], rows, "en", {}, "Alex", "America/New_York", "en", "pe_dana"):
            assert (":00" in text) == hours, (where, text)                # the owner's preview, too
    day = {**seg, "range": {"from": "2027-01-14", "to": "2027-01-14"}, "precision": "free_busy_day"}
    assert "away" not in R.render([day], rows, "en", {}, "Alex", "UTC", "en", "pe_dana")[0]


def test_an_override_with_an_unknown_placeholder_is_ignored():
    part = {"n": 0, "intent": "availability", "range": {"from": "2027-01-12", "to": "2027-01-12"}, "slot": None,
            "precision": "free_busy_day", "where": "none", "meeting": None, "quotes": []}
    body, _ = R.render([part], RV["rows"], "en", {"en": {"avail.busy": "{owner} {secret}"}}, "Alex", "UTC", "en",
                       "pe_dana")
    assert body == "Alex is busy on Tue 12 Jan."


def test_property_coarser_precision_tells_no_more():
    """§16.1 Monotonic: at a coarser precision the body names no state, segment or time the finer one hides."""
    rows = RV["rows"]
    rng = {"from": "2027-01-11", "to": "2027-01-17"}
    bodies = {}
    for p in R.AVAIL[1:]:
        part = {"n": 0, "intent": "availability", "range": rng, "slot": None, "precision": p, "where": "none",
                "meeting": None, "quotes": []}
        bodies[p] = R.render([part], rows, "en", {}, "Alex", "UTC", "en", "pe_dana")[0]
    assert "away" not in bodies["free_busy_day"] and "away" in bodies["free_busy_travel_day"]
    assert "morning" not in bodies["free_busy_day"] + bodies["free_busy_travel_day"]


def test_sender_check_vectors(tmp_path):
    """frontdesk/vectors/sender-checks.json replays from its genesis and gives every case's code."""
    d = str(tmp_path)
    CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), bytes.fromhex(SV["genesis_hex"]))
    for c in P.CHAINS:                                  # as scripts/stack-init.py makes them
        os.makedirs(os.path.join(d, "log", c))
    for h in SV["records_hex"]:
        rec = P.dcbor_decode(bytes.fromhex(h))
        CH.write_atomic(CH.record_path(d, rec["chain"], rec["seq"]), bytes.fromhex(h))
    st = CH.verify(d, published=lambda c: st_components.get(c, ""))
    for case in SV["cases"]:
        state = S.SenderState(rel=S.release_state(st), heads=case.get("heads", SV["heads"]), channel=SV["channel"],
                              asks=SV["asks"])
        got = S.check_outbound(case["item"], state, S.Ledger(**case["ledger"]), case["now"])
        assert (got.ok, got.code, got.released_days) == (case["ok"], case["code"], case["released_days"]), \
            case["name"]


st_components: dict = {}


def _p(intent, precision, rng=None, where="none", slot=None, meeting=None, quotes=()):
    return {"n": 0, "intent": intent, "range": rng, "slot": slot, "precision": precision, "where": where,
            "meeting": meeting, "quotes": list(quotes)}


def test_quotes_are_one_to_three_of_this_persons_own():
    rows = copy.deepcopy(RV["rows"])
    for i in range(4):
        rows[f"q:pe_dana:x{i}"] = {**rows["q:pe_dana:st_1"], "id": f"q:pe_dana:x{i}", "text": f"Fact number {i}."}
    ok = _p("status", "quotable", quotes=[f"q:pe_dana:x{i}" for i in range(3)])
    assert R.render([ok], rows, "en", {}, "Alex", "UTC", "en", "pe_dana")[0].count("«") == 3
    with pytest.raises(R.RenderError):
        R.render([_p("status", "quotable", quotes=[f"q:pe_dana:x{i}" for i in range(4)])], rows, "en", {}, "Alex",
                 "UTC", "en", "pe_dana")
    rows["q:pe_dana:eve"] = {**rows["q:pe_dana:st_1"], "id": "q:pe_dana:eve", "person": "pe_eve"}
    with pytest.raises(R.RenderError):
        R.render([_p("status", "quotable", quotes=["q:pe_dana:eve"])], rows, "en", {}, "Alex", "UTC", "en",
                 "pe_dana")


def test_a_trip_row_coarser_than_the_part_makes_no_body():
    rows = copy.deepcopy(RV["rows"])
    rows["t:pe_dana:tr_1"]["precision"] = "country"
    with pytest.raises(R.RenderError):
        R.render([_p("whereabouts", "city", WEEK_RV)], rows, "en", {}, "Alex", "UTC", "en", "pe_dana")


WEEK_RV = {"from": "2027-01-11", "to": "2027-01-17"}


def test_a_suggestion_looks_only_in_the_slots_week_and_shows_times_only_with_whereabouts():
    slot = {"start": "2027-01-13T10:00", "minutes": 60}
    sug = _p("meeting_request", "segments", {"from": "2027-01-12", "to": "2027-01-17"}, slot=slot, meeting="suggest")
    with_times = R.render([{**sug, "where": "city"}], RV["rows"], "en", {}, "Alex", "UTC", "en", "pe_dana")[0]
    no_times = R.render([sug], RV["rows"], "en", {}, "Alex", "UTC", "en", "pe_dana")[0]
    assert R.render([{**sug, "where": "country"}], RV["rows"], "en", {}, "Alex", "UTC", "en", "pe_dana")[0] == no_times
    assert re.search(r"\d\d:\d\d–\d\d:\d\d", with_times)
    assert not re.search(r"\d\d:\d\d–\d\d:\d\d", no_times)          # whole free days, at the asked time only
    wider = {**sug, "range": {"from": "2027-01-12", "to": "2027-01-24"}}
    with pytest.raises(R.RenderError):
        R.render([wider], RV["rows"], "en", {}, "Alex", "UTC", "en", "pe_dana")


def test_every_digest_question_kind_has_its_words_in_both_languages():
    """Each kind desk_digest.KINDS can ask (read from the code, not listed here) has its question word
    `digest.<kind>` in every language pack, with the same placeholders, and a counted digest word carries exactly
    its language's plural forms (frontdesk/plural.py), so no app invents a question's words."""
    import desk_digest as DG
    import plural as PL
    packs = {lang: R.pack(lang)["t"] for lang in PL.FORMS}
    assert {"calendar", "trip", "event", "seen", "lapsed"} <= set(DG.KINDS)
    for kind in DG.KINDS:
        for lang, t in packs.items():
            assert f"digest.{kind}" in t, f"{lang}: no words for the {kind} question"
    for lang, t in packs.items():
        bases = {k.split("#")[0] for k in t if k.startswith("digest.")}
        assert bases == {k.split("#")[0] for k in packs["en"] if k.startswith("digest.")}, lang
        for base in bases:
            forms = {k.split("#")[1] for k in t if k.startswith(base + "#")}
            assert not forms or forms == set(PL.FORMS[lang]), f"{lang} {base}: forms {sorted(forms)}"
            assert set().union(*(re.findall(r"{\w+}", v) for k, v in t.items() if k.split("#")[0] == base)) == \
                set().union(*(re.findall(r"{\w+}", v) for k, v in packs["en"].items() if k.split("#")[0] == base)), \
                f"{lang} {base}: other placeholders than en"


def test_an_english_asker_gets_english_and_a_russian_owner_reads_russian():
    """§8.5: one render call makes the asker's body and the owner's preview, each in its own language."""
    cases = [c for c in RV["cases"] if (c["lang"], c["owner_lang"]) == ("en", "ru")]
    assert {c["parts"][0]["intent"] for c in cases} >= {"availability", "plans"}
    for c in cases:
        assert re.search(r"[A-Za-z]{4}", c["body"]) and not re.search(r"[а-яё]", c["body"])
        assert re.search(r"[а-яё]{4}", c["preview"])
