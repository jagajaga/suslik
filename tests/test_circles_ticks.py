# SPDX-License-Identifier: AGPL-3.0-only
"""A circle's ticks (frontdesk/ticks.py, frontdesk/circle_parts.json): the table, the circles answer's read-back, and
one Save under one signature (name, ticks, people and the Answers switches together). Invented names and ids only."""
import copy
import json
from pathlib import Path

import pytest

import chains as CH
import proto as P
import ticks as TK
from frontdesk_core_kit import Kit

CIRCLE, OTHER = "tc_AAAAAAAA", "tc_BBBBBBBB"
KINDS = TK.kinds()


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def _contours(kit, **flags):
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": f == "never", "quotable_ok": True, "separate_storage": False,
         "deleted": f == "gone"} for c, f in flags.items()]})]))
    assert s == 200, out


def _files(kit) -> list:
    return sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor"))


def _save(circle, parts, automatic, contours, name="Close friends", people=()):
    h, row = CH.content_row(name)
    leaves = [("changes", "circle.name", f"circle:{circle}", {"circle": circle, "name_sha": h, "urgent": False}),
              ("release", "policy.set", f"policy:{circle}", TK.policy_body(circle, parts, contours))]
    if people:
        leaves.append(("release", "circle.members", f"members:{circle}", {"circle": circle, "people": list(people)}))
    leaves += [("release", "auto_switch.set", f"auto:{circle}:{b['intent']}", b)
               for b in TK.auto_bodies(circle, parts, automatic)]
    return leaves, {h: P.dcbor_decode(row)}


def _circle(kit, cid):
    s, out = kit.call("GET", "/v1/trust-circles")
    assert s == 200, out
    return out, next(c for c in out["circles"] if c["id"] == cid)


def test_the_table_is_the_vectors_table_and_quote_intents_never_go_by_themselves():
    """The apps read frontdesk/vectors/ticks.json; its table is circle_parts.json as ticks.py reads it, and a table
    that would switch a quote intent on, quote automatically, or name a kind like a contour is refused."""
    root = Path(TK.HERE)
    vec = json.loads((root / "vectors" / "ticks.json").read_text(encoding="utf-8"))
    assert vec["table"] == TK.table() == json.loads(Path(TK.TABLE).read_text(encoding="utf-8"))
    good = TK.table()
    for bad in ({"automatic": [*good["automatic"], "status"]}, {"quotes_auto": True},
                {"kinds": [{"id": "ct_cal", "intents": {"availability": "segments"}}]},
                {"kinds": [{"id": "cal", "intents": {"availability": "minutes"}}]},
                {"circles": [{"word": "x", "parts": ["nowhere"], "named": False, "automatic": False}]}):
        with pytest.raises(AssertionError):
            TK._check({**copy.deepcopy(good), **bad})
    TK._check(copy.deepcopy(good))


def test_ticks_make_the_body_and_read_back_to_themselves():
    contours = {"ct_a": {}, "ct_never": {"never_out": True}, "ct_gone": {"deleted": True}}
    for parts in ([], KINDS, [*KINDS, "ct_a"], ["ct_a"]):
        for automatic in (False, True):
            body = TK.policy_body(CIRCLE, parts, contours)
            auto = {b["intent"]: b["on"] for b in TK.auto_bodies(CIRCLE, parts, automatic)}
            want = automatic and any(p in KINDS for p in parts)          # a named part goes by itself never
            assert TK.ticks_of(body, auto) == {"parts": parts, "automatic": want}
            assert TK.form_of(body, auto, contours) == "ticks"
    for parts in (["ct_never"], ["ct_gone"], ["ct_b"], ["elsewhere"], KINDS[:1] * 2):
        with pytest.raises(TK.TickError):
            TK.policy_body(CIRCLE, parts, contours)
    body = TK.policy_body(CIRCLE, [*KINDS, "ct_a"], contours)
    assert set(body) == {"circle", "contours", "intents", "trip_lead_days", "quotes_auto"}     # the signed shape
    assert body["quotes_auto"] is False and body["trip_lead_days"] == TK.table()["trip_lead_days"]
    # a named part grants only the quote intents, never a day or a place
    named = TK.policy_body(CIRCLE, ["ct_a"], contours)["intents"]
    assert {i for i, p in named.items() if p != "none"} == set(TK.table()["named"]["intents"])
    assert not any(b["on"] for b in TK.auto_bodies(CIRCLE, ["ct_a"], True))


def test_the_circles_answer_has_parts_and_each_circle_s_ticks_and_form(kit):
    _contours(kit, ct_food="", ct_health="never", ct_old="gone")
    leaves, content = _save(CIRCLE, [*KINDS, "ct_food"], False, {"ct_food": {}})
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed(leaves, content=content))
    assert s == 200, out
    out, c = _circle(kit, CIRCLE)
    assert "presets" not in out
    assert out["parts"] == [{"id": k, "kind": k} for k in KINDS] + [
        {"id": "ct_food", "kind": "named", "never_out": False, "quotable_ok": True},
        {"id": "ct_health", "kind": "named", "never_out": True, "quotable_ok": True}]
    assert c["ticks"] == {"parts": [*KINDS, "ct_food"], "automatic": False} and c["form"] == "ticks"
    assert all(k in out["words"] for k in ("yourData", "answers.approve", "answers.auto", "circle.oldForm",
                                           *(f"part.{k}" for k in KINDS)))
    # the old form: a lead or precision no tick makes shows the banner, with the ticks it reads as
    s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
        ("release", "policy.set", f"policy:{CIRCLE}", {**TK.policy_body(CIRCLE, KINDS, {}), "trip_lead_days": 5})]))
    assert s == 200, out
    _, c = _circle(kit, CIRCLE)
    assert c["ticks"] == {"parts": KINDS, "automatic": False} and c["form"] == "old"


def test_one_save_signs_the_name_ticks_people_and_switches_together(kit):
    kit.setup_person()                   # its own circle, CIRCLE, with one person
    _contours(kit, ct_food="")
    leaves, content = _save(CIRCLE, [*KINDS, "ct_food"], True, {"ct_food": {}}, people=["pe_AAAAAAAA"])
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200 and len(out["applied"]["records"]) == len(leaves), out          # one envelope, every record
    _, c = _circle(kit, CIRCLE)
    assert c["ticks"] == {"parts": [*KINDS, "ct_food"], "automatic": True} and c["form"] == "ticks"
    assert {(r["intent"], r["on"]) for r in c["auto"] if r["on"]} == {(i, True) for i in TK.table()["automatic"]}
    # back to I approve each: the switches go off in the same save, and each switch off goes on the direct path too
    leaves, content = _save(CIRCLE, [*KINDS, "ct_food"], False, {"ct_food": {}})
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200, out
    _, c = _circle(kit, CIRCLE)
    assert c["ticks"]["automatic"] is False and not any(r["on"] for r in c["auto"])
    narrows = [json.loads(r["item"]) for r in kit.desk.db.q("SELECT item FROM outbound ORDER BY cursor")]
    last = [x["leaf"] for x in [n for n in narrows if n["type"] == "narrow"][-1]["signed"]["leaves"]]
    assert {(x["op"], x["body"]["circle"], x["body"]["intent"], x["body"]["on"]) for x in last} == {
        ("auto_switch.set", CIRCLE, i, False) for i in TK.table()["automatic"]}      # only the switches, all off


def test_a_save_refuses_a_switch_for_another_circle_or_not_available_and_writes_nothing(kit):
    kit.setup_person()
    leaves, content = _save(CIRCLE, KINDS, True, {})
    other = ("release", "auto_switch.set", f"auto:{OTHER}:availability",
             {"circle": OTHER, "intent": "availability", "on": False})
    files = _files(kit)
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([*leaves, other], content=content))
    assert (s, out["code"]) == (400, "bad_leaf") and _files(kit) == files, out
    new, new_content = _save(OTHER, KINDS, False, {})
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([*new[:2], leaves[-1]], content=new_content))
    assert (s, out["code"]) == (400, "bad_leaf") and _files(kit) == files, out
    quote = ("release", "auto_switch.set", f"auto:{CIRCLE}:status", {"circle": CIRCLE, "intent": "status", "on": True})
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([*leaves, quote], content=content))
    assert (s, out["code"]) == (422, "not_template") and _files(kit) == files, out
    kit.desk.auto_answers = False
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert (s, out["code"]) == (409, "auto_unavailable") and _files(kit) == files, out
    leaves, content = _save(CIRCLE, KINDS, False, {})              # I approve each still saves: every switch off
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200, out
