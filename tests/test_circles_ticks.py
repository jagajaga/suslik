# SPDX-License-Identifier: AGPL-3.0-only
"""The circles registry (frontdesk/circle_parts.json, frontdesk/ticks.py): the ready-made circle names, Blocked and
the never list; which policy records make a list a block; the circles answer; and one Save under one signature
(name, ticked facts and people together). Invented names and ids only."""
import json
from pathlib import Path

import pytest

import chains as CH
import core_fold as F
import proto as P
import sender as SND
import ticks as TK
from frontdesk_core_kit import Kit

CIRCLE, OTHER = "tc_AAAAAAAA", "tc_BBBBBBBB"
SET3 = {"parts": [], "facts_off": None, "facts_on": None}


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def _circle(kit, cid):
    s, out = kit.call("GET", "/v1/trust-circles")
    assert s == 200, out
    return out, next(c for c in out["circles"] if c["id"] == cid)


def _save(circle, automatic, name="Close friends", people=()):
    """One Save: the name, the ticked facts (nothing ticked here), the people, and each Answers switch."""
    h, row = CH.content_row(name)
    leaves = [("changes", "circle.name", f"circle:{circle}", {"circle": circle, "name_sha": h, "urgent": False}),
              ("release", "policy.set3", f"policy:{circle}", {"circle": circle, **SET3})]
    if people:
        leaves.append(("release", "circle.members", f"members:{circle}", {"circle": circle, "people": list(people)}))
    leaves += [("release", "auto_switch.set", f"auto:{circle}:{i}", {"circle": circle, "intent": i, "on": automatic})
               for i in F.TEMPLATE_INTENTS]
    return leaves, {h: P.dcbor_decode(row)}


def _policy(kit, op, body, circle=CIRCLE):
    return kit.call("PUT", f"/v1/trust-circles/{circle}/policy", kit.signed([
        ("release", op, f"policy:{circle}", body)]))


def test_the_registry_is_the_vectors_registry_and_holds_no_levels_kinds_or_templates():
    """The apps read frontdesk/vectors/ticks.json; its table is circle_parts.json as ticks.py reads it, and each of its
    block vectors is what ticks.blocks says."""
    vec = json.loads((Path(TK.HERE) / "vectors" / "ticks.json").read_text(encoding="utf-8"))
    assert vec["table"] == TK.table()
    assert set(TK.table()) == {"about", "version", "circles", "blocked", "never", "words"}
    assert all(set(c) == {"id"} for c in TK.table()["circles"]) and set(TK.table()["blocked"]) == {"id"}
    for b in vec["blocks"]:
        assert TK.blocks(b["op"], b["body"]) is b["blocks"], b["why"]
    for lang in ("en", "ru"):
        assert not [k for k in TK.words(lang) if k.startswith(("type.", "level.", "preset.", "proposal.", "cell."))]


def test_registry_words_never_shadow_the_server_s_own():
    import core_routes as R
    for lang in ("en", "ru"):
        assert not set(TK.words(lang)) & set(R.words(lang))


def test_only_the_signed_marker_or_the_oldest_form_sharing_nothing_blocks():
    assert TK.blocks("policy.set3", {"circle": CIRCLE, **SET3, "blocked": True})
    assert not TK.blocks("policy.set3", {"circle": CIRCLE, **SET3})
    assert TK.blocks("policy.set2", {"circle": CIRCLE, "kinds": {}, "parts": {}, "registry": 3, "blocked": True})
    assert not TK.blocks("policy.set2", {"circle": CIRCLE, "kinds": {}, "parts": {}, "registry": 3})
    assert TK.blocks("policy.set", {"circle": CIRCLE, "intents": {"plans": "none"}, "contours": []})
    assert not TK.blocks("policy.set", {"circle": CIRCLE, "intents": {"plans": "segments"}, "contours": []})
    assert TK.blocks("policy.set", {"circle": CIRCLE, "intents": {"plans": "segments"}, "contours": [],
                                    "blocked": True})               # a marker anyway: fail closed
    assert not TK.blocks("circle.members", {"blocked": True})


def test_the_circles_answer_has_the_set3_body_and_no_read_back_of_an_old_form(kit):
    kit.setup_person()
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": c == "ct_health", "quotable_ok": True, "separate_storage": False,
         "deleted": False} for c in ("ct_food", "ct_health")]})]))
    assert s == 200, out
    body = {"circle": CIRCLE, **SET3, "parts": ["ct_food"]}
    s, out = _policy(kit, "policy.set3", body)
    assert s == 200, out
    out, c = _circle(kit, CIRCLE)
    assert c["policy"] == body and c["blocks"] is False
    assert not {"ticks", "form"} & set(c) and "intents" not in out
    assert out["contours"] == [{"id": "ct_food", "never_out": False, "quotable_ok": True, "name_sha": None},
                               {"id": "ct_health", "never_out": True, "quotable_ok": True, "name_sha": None}]
    assert TK.words("en").items() <= out["words"].items()
    # an older form, newest: no policy to show, and it shares nothing
    s, out = _policy(kit, "policy.set2", {"circle": CIRCLE, "kinds": {"availability": 2}, "parts": {"ct_food": 3},
                                          "registry": 3})
    assert s == 200, out
    _, c = _circle(kit, CIRCLE)
    assert c["policy"] is None and c["blocks"] is False
    pol = SND.release_state(kit.desk.state()).policy_for(kit.person)
    assert pol["parts"] == {} and pol["intents"] == {} and not pol["blocked"]


def test_an_old_blocked_record_keeps_blocking_until_he_saves_the_circle_again(kit):
    kit.setup_person()
    for op, body in (("policy.set", {"circle": CIRCLE, "intents": {"plans": "none"}, "contours": [],
                                     "trip_lead_days": 3, "quotes_auto": False}),
                     ("policy.set2", {"circle": CIRCLE, "kinds": {"availability": "ask"}, "parts": {}, "registry": 3,
                                      "blocked": True})):
        s, out = _policy(kit, op, body)
        assert s == 200, out
        _, c = _circle(kit, CIRCLE)
        assert c["blocks"] is True and c["policy"] is None
        assert SND.release_state(kit.desk.state()).blocked_by(kit.person) == [CIRCLE]
    s, out = _policy(kit, "policy.set3", {"circle": CIRCLE, **SET3})            # saved again, nothing ticked
    assert s == 200, out
    assert SND.release_state(kit.desk.state()).blocked_by(kit.person) == []
    s, out = _policy(kit, "policy.set3", {"circle": CIRCLE, **SET3, "blocked": True})
    assert s == 200, out
    _, c = _circle(kit, CIRCLE)
    assert c["blocks"] is True and SND.release_state(kit.desk.state()).blocked_by(kit.person) == [CIRCLE]


def test_an_old_form_policy_with_the_marker_is_refused_and_one_appended_anyway_blocks(kit):
    kit.setup_person()
    body = {"circle": OTHER, "intents": {"plans": "free_busy_day"}, "contours": [], "trip_lead_days": 3,
            "quotes_auto": False, "blocked": True}
    h, row = CH.content_row("Blocked")
    before = kit.desk.state().versions
    leaves = [("changes", "circle.name", f"circle:{OTHER}", {"circle": OTHER, "name_sha": h, "urgent": False}),
              ("release", "policy.set", f"policy:{OTHER}", body),
              ("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [kit.person]})]
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed(leaves, content={h: P.dcbor_decode(row)}))
    assert (s, out["code"]) == (422, "bad_policy"), out
    assert kit.desk.state().versions == before
    kit.owner.commit("release", "policy.set", f"policy:{OTHER}", body)
    kit.owner.commit("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [kit.person]})
    rel = SND.release_state(kit.desk.state())
    assert rel.blocked_by(kit.person) == [OTHER] and rel.policy_for(kit.person)["intents"] == {}


def test_one_save_signs_the_name_ticked_facts_and_people_together(kit):
    kit.setup_person()                   # its own circle, CIRCLE, with one person
    h, row = CH.content_row("Close friends")
    leaves = [("changes", "circle.name", f"circle:{CIRCLE}", {"circle": CIRCLE, "name_sha": h, "urgent": False}),
              ("release", "policy.set3", f"policy:{CIRCLE}", {"circle": CIRCLE, **SET3}),
              ("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [kit.person]})]
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content={h: P.dcbor_decode(row)}))
    assert s == 200 and len(out["applied"]["records"]) == len(leaves), out          # one envelope, every record
    other = ("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [kit.person]})
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([*leaves[1:], other]))
    assert (s, out["code"]) == (400, "bad_leaf"), out


def test_one_save_signs_the_switches_together_and_each_switch_off_goes_on_the_direct_path(kit):
    kit.setup_person()
    leaves, content = _save(CIRCLE, True, people=[kit.person])
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200 and len(out["applied"]["records"]) == len(leaves), out
    _, c = _circle(kit, CIRCLE)
    assert {r["intent"] for r in c["auto"] if r["on"]} == set(F.TEMPLATE_INTENTS)
    # back to I approve each: the switches go off in the same save, and each switch off goes on the direct path too
    leaves, content = _save(CIRCLE, False)
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200, out
    _, c = _circle(kit, CIRCLE)
    assert not any(r["on"] for r in c["auto"])
    narrows = [json.loads(r["item"]) for r in kit.desk.db.q("SELECT item FROM outbound ORDER BY cursor")]
    last = [x["leaf"] for x in [n for n in narrows if n["type"] == "narrow"][-1]["signed"]["leaves"]]
    assert {(x["op"], x["body"]["circle"], x["body"]["intent"], x["body"]["on"]) for x in last} == {
        ("auto_switch.set", CIRCLE, i, False) for i in F.TEMPLATE_INTENTS}           # only the switches, all off


def test_a_save_refuses_a_switch_for_another_circle_or_not_available_and_writes_nothing(kit):
    kit.setup_person()
    leaves, content = _save(CIRCLE, True)
    other = ("release", "auto_switch.set", f"auto:{OTHER}:availability",
             {"circle": OTHER, "intent": "availability", "on": False})

    def files():
        return sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor"))
    before = files()
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([*leaves, other], content=content))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    new, new_content = _save(OTHER, False)
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([*new[:2], leaves[-1]], content=new_content))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    # a new circle's save that also re-signs another circle's policy still switches only the new circle
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([*new[:2], leaves[1], leaves[-1]], content=new_content))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    # ... and names exactly one circle: none, or another's name beside it, is refused
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed(new[1:2], content=new_content))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed([*new[:2], leaves[0], leaves[-1]],
                                                                content={**new_content, **content}))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    quote = ("release", "auto_switch.set", f"auto:{CIRCLE}:status", {"circle": CIRCLE, "intent": "status", "on": True})
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([*leaves, quote], content=content))
    assert (s, out["code"]) == (422, "not_template") and files() == before, out
    kit.desk.auto_answers = False
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert (s, out["code"]) == (409, "auto_unavailable") and files() == before, out
    leaves, content = _save(CIRCLE, False)                           # I approve each still saves: every switch off
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200, out


def test_there_are_no_proposed_circles(kit):
    s, _ = kit.call("GET", "/v1/trust-circles/proposals")
    assert s == 404
