# SPDX-License-Identifier: AGPL-3.0-only
"""The circles registry (frontdesk/circle_parts.json, frontdesk/ticks.py): kinds of his data with levels, his own
parts, ready-made circles and presets; the circles answer's read-back; and one Save under one signature (name, levels,
people and the Answers switches together). Invented names and ids only."""
import copy
import json
from pathlib import Path

import pytest

import chains as CH
import core_routes as CR
import proto as P
import ticks as TK
from frontdesk_core_kit import Kit

CIRCLE, OTHER = "tc_AAAAAAAA", "tc_BBBBBBBB"
TOP = {k: len(TK._kind(k)["levels"]) for k in TK.kinds()}


@pytest.fixture
def kit(tmp_path):
    return Kit(tmp_path)


def _contours(kit, **flags):
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": f == "never", "quotable_ok": True, "separate_storage": False,
         "deleted": f == "gone"} for c, f in flags.items()]})]))
    assert s == 200, out


def _save(circle, choice, automatic, contours, name="Close friends", people=()):
    h, row = CH.content_row(name)
    leaves = [("changes", "circle.name", f"circle:{circle}", {"circle": circle, "name_sha": h, "urgent": False}),
              ("release", "policy.set", f"policy:{circle}", TK.policy_body(circle, choice, contours))]
    if people:
        leaves.append(("release", "circle.members", f"members:{circle}", {"circle": circle, "people": list(people)}))
    leaves += [("release", "auto_switch.set", f"auto:{circle}:{b['intent']}", b)
               for b in TK.auto_bodies(circle, choice, automatic)]
    return leaves, {h: P.dcbor_decode(row)}


def _circle(kit, cid):
    s, out = kit.call("GET", "/v1/trust-circles")
    assert s == 200, out
    return out, next(c for c in out["circles"] if c["id"] == cid)


def test_the_registry_is_the_vectors_registry_and_refuses_what_would_mislead():
    """The apps read frontdesk/vectors/ticks.json; its table is circle_parts.json as ticks.py reads it. A registry is
    refused when it would switch a quote intent on, quote automatically, give an unenforced level grants (or an
    enforced one none), enforce a finer level above a coarser one that is not, or lack a word."""
    root = Path(TK.HERE)
    vec = json.loads((root / "vectors" / "ticks.json").read_text(encoding="utf-8"))
    assert vec["table"] == TK.table() == json.loads(Path(TK.TABLE).read_text(encoding="utf-8"))
    good = TK.table()

    def kind(kid, **lv):
        t = copy.deepcopy(good)
        k = next(x for x in t["kinds"] if x["id"] == kid)
        k["levels"][lv.pop("n") - 1].update(lv)
        return t

    bads = [{**copy.deepcopy(good), "automatic": [*good["automatic"], "status"]},
            {**copy.deepcopy(good), "quotes_auto": True},
            kind("availability", n=3, grants={"availability": "segments"}),         # not enforced, yet grants
            kind("availability", n=3, enforced=True),                               # enforced, grants nothing
            kind("availability", n=1, enforced=False, grants=None),                 # a gap under an enforced level
            kind("whereabouts", n=1, grants={"whereabouts": "minutes"})]
    words = copy.deepcopy(good)
    del words["words"]["ru"]["type.work.3"]
    bads.append(words)
    # a level only his approval holds, worded as a detail the server does not check (the senders let any fact he
    # marked go, at whatever detail he wrote it)
    for kid, n in ((k["id"], lv["n"]) for k in good["kinds"] for lv in k["levels"] if lv.get("check") == "approval"):
        claims = copy.deepcopy(good)
        claims["words"]["en"][f"type.{kid}.{n}"] = "Role and employer"
        bads.append(claims)
    unchecked = kind("availability", n=1, check=None)                       # enforced, but nothing says how
    bads.append(unchecked)
    for bad in bads:
        with pytest.raises(AssertionError):
            TK._check(bad)
    TK._check(copy.deepcopy(good))


def test_the_apps_are_offered_only_enforced_levels():
    """Each level says whether the server enforces it; a ceiling above that is signed at the finest enforced level, and
    a kind with none enforced releases nothing. Today: availability 1-2, whereabouts 1, every part level (each by the
    tier of facts desk-export signs for it, sender.check_part_row). A part of no known kind is capped by the levels
    every part kind has."""
    enforced = {k["id"]: [lv["n"] for lv in k["levels"] if lv["enforced"]] for k in TK.table()["kinds"]}
    assert enforced == {"availability": [1, 2], "whereabouts": [1], "work": [1, 2, 3], "interests": [1, 2],
                        "personal_life": [1, 2, 3], "contact": []}
    eff = TK.effective({"levels": {k: TOP[k] for k in TK.kinds("kind")}, "parts": {"ct_a": 3, "ct_b": "never"}})
    assert eff == {"levels": {"availability": 2, "whereabouts": 1, "contact": "ask"}, "parts": {"ct_a": 2,
                                                                                                "ct_b": "off"}}
    kinds = {"ct_a": {"kind": "work"}, "ct_b": {"kind": "interests"}}
    assert TK.effective({"levels": {}, "parts": {"ct_a": 3, "ct_b": 2}}, kinds)["parts"] == {"ct_a": 3, "ct_b": 2}
    with pytest.raises(TK.TickError):                         # interests has two levels
        TK.effective({"levels": {}, "parts": {"ct_b": 3}}, kinds)
    assert [TK.facts_of("work", n) for n in (1, 2, 3)] == [1, 2, 3] and TK.facts_of("personal_life", 1) == 0
    assert TK.facts_of(None, 3) == 0 and TK.facts_of("work", "ask") == 0          # no kind, nothing on: none
    assert TK.effective({"levels": {"whereabouts": "never"}, "parts": {}})["levels"]["whereabouts"] == "ask"
    assert TK.table()["part_kinds"]["enforced"]              # a part's kind rides on its contours.set entry


def test_a_choice_makes_the_body_and_reads_back_to_itself():
    contours = {"ct_a": {}, "ct_b": {}, "ct_never": {"never_out": True}, "ct_gone": {"deleted": True}}
    for choice in ({"levels": {}, "parts": {}}, {"levels": {"availability": 1}, "parts": {}},
                   {"levels": {"availability": 2, "whereabouts": 1}, "parts": {"ct_a": 1}},
                   {"levels": {}, "parts": {"ct_a": 1, "ct_b": 1}}):
        for automatic in (False, True):
            body = TK.policy_body(CIRCLE, choice, contours)
            auto = {b["intent"]: b["on"] for b in TK.auto_bodies(CIRCLE, choice, automatic)}
            eff = TK.effective(choice)
            want = automatic and any(v != "ask" for v in eff["levels"].values())     # a part goes by itself never
            # the old form sharing nothing blocks until saved again as policy.set2: "old", and it reads back as a
            # block (the owner rule's migration)
            nothing = choice == {"levels": {}, "parts": {}}
            assert TK.ticks_of(body, auto) == {**eff, "automatic": want, **({"blocked": True} if nothing else {})}
            assert TK.form_of(body, auto, contours) == ("old" if nothing else "ticks")
    for choice in ({"levels": {}, "parts": {"ct_never": 1}}, {"levels": {}, "parts": {"ct_gone": 1}},
                   {"levels": {}, "parts": {"ct_b2": 1}}, {"levels": {}, "parts": {"x": 1}},
                   {"levels": {"nowhere": 1}, "parts": {}}, {"levels": {"availability": 9}, "parts": {}}):
        with pytest.raises(TK.TickError):
            TK.policy_body(CIRCLE, choice, contours)
    body = TK.policy_body(CIRCLE, {"levels": {}, "parts": {"ct_a": 1}}, contours)
    assert set(body) == {"circle", "contours", "intents", "trip_lead_days", "quotes_auto", "registry"}  # signed shape
    assert body["registry"] == TK.table()["version"]
    assert body["quotes_auto"] is False and body["contours"] == ["ct_a"]
    # a part grants only the quote intents, never a day or a place
    assert {i for i, p in body["intents"].items() if p != "none"} == {"recommendation", "preference", "status"}
    assert not any(b["on"] for b in TK.auto_bodies(CIRCLE, {"levels": {}, "parts": {"ct_a": 1}}, True))


def test_a_circle_in_the_old_form_reads_back_as_telling_at_least_what_goes():
    """A policy.set signed before the registry (no `registry`) is "old", whatever it says, and each kind reads back
    rounded up: what goes is never more than the ticks show. A switch on that the cells would not set is "old" too."""
    contours = {"ct_a": {}}
    old = {"circle": CIRCLE, "contours": ["ct_a"], "trip_lead_days": 3, "quotes_auto": False,
           "intents": {"availability": "segments", "whereabouts": "country", "status": "quotable"}}
    tk = TK.ticks_of(old, {})
    assert tk["levels"] == {"availability": 2, "whereabouts": 1, "contact": "ask"} and tk["parts"] == {"ct_a": 1}
    assert TK.form_of(old, {}, contours) == "old"
    assert TK.ticks_of({**old, "intents": {"availability": "free_busy_day"}}, {})["levels"]["availability"] == 1
    assert TK.ticks_of({**old, "intents": {"plans": "free_busy_travel_day"}}, {})["levels"]["availability"] == 2
    assert TK.ticks_of({**old, "intents": {}}, {})["levels"] == {"availability": "ask", "whereabouts": "ask",
                                                                 "contact": "ask"}
    # a part listed with no quote intent still has its trips go wherever whereabouts does: it reads as on, never Off
    trips_only = {**old, "intents": {"whereabouts": "country"}}
    assert TK.ticks_of(trips_only, {})["parts"] == {"ct_a": 1} and TK.form_of(trips_only, {}, contours) == "old"
    assert TK.ticks_of({**old, "intents": {"availability": "segments"}}, {})["parts"] == {"ct_a": "off"}
    choice = {"levels": {"availability": 2}, "parts": {"ct_a": 1}}
    new = TK.policy_body(CIRCLE, choice, contours)
    assert TK.form_of(new, {}, contours) == "ticks"
    assert TK.form_of({k: v for k, v in new.items() if k != "registry"}, {}, contours) == "old"   # saved before it
    assert TK.form_of({**new, "registry": True}, {}, contours) == "old"       # not a version: as the senders read it
    assert TK.form_of(new, {"whereabouts": True}, contours) == "old"           # a switch no cell grants
    assert TK.form_of(new, {"availability": True, "plans": True, "meeting_request": True}, contours) == "ticks"
    assert TK.form_of(new, {"availability": True}, contours) == "old"         # not what Automatic signs


def test_ready_made_circles_presets_and_one_work_circle_per_job():
    """Balanced is the default; Private takes a level off every circle but the inner one, Open adds one to friends and
    family and to work, and neither touches the never cells. A work circle's cells are the coarser of in and outside
    working hours, since that rule is not enforced yet. With part kinds known, each job gets its own work circle with
    only its own part on."""
    jobs = {"work": ["ct_job1", "ct_job2"], "interests": ["ct_row"], "personal_life": ["ct_fam"]}
    (_, inner), = TK.template("inner", "balanced", jobs)
    assert inner == {"levels": {"availability": 2, "whereabouts": 1, "contact": "ask"},
                     "parts": {"ct_job1": 2, "ct_job2": 2, "ct_row": 2, "ct_fam": 3}}
    made = TK.template("work", "balanced", jobs)          # part kinds are known: one work circle per job
    assert [own for own, _ in made] == ["ct_job1", "ct_job2"]
    work = made[0][1]
    assert work["levels"] == {"availability": 1, "whereabouts": "ask", "contact": "ask"}       # outside hours
    assert work["parts"]["ct_job1"] not in ("off", "ask") and work["parts"]["ct_job2"] == "off"
    assert TK.template("work", "balanced", {"interests": ["ct_row"]}) == []                  # no job, no work circle
    with pytest.raises(StopIteration):                    # no "Anyone else": a person in no circle gets nothing
        TK.template("anyone", "private", jobs)
    (_, known), = TK.template("known", "private", jobs)
    assert known["levels"]["availability"] == "ask" and known["parts"]["ct_row"] == "off"
    (_, ff), = TK.template("family_friends", "open", jobs)
    assert ff["levels"]["availability"] == 2 and ff["parts"]["ct_row"] == 2           # interests 1, one up
    (_, blocked), = TK.template("blocked", "open", jobs)
    assert set(blocked["levels"].values()) == {"ask"} and set(blocked["parts"].values()) == {"off"}
    # Blocked alone signs the marker; no other ready-made circle carries the key
    assert blocked["blocked"] is True and TK.set2_body(CIRCLE, blocked, {})["blocked"] is True
    assert not any("blocked" in ch for c in TK.table()["circles"] for _, ch in TK.template(c["id"], "balanced", jobs))


def test_the_circles_answer_has_each_circle_s_choice_form_and_the_registry_words(kit):
    _contours(kit, ct_food="", ct_health="never", ct_old="gone")
    choice = {"levels": {"availability": 2, "whereabouts": 1}, "parts": {"ct_food": 1}}
    leaves, content = _save(CIRCLE, choice, False, {"ct_food": {}})
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed(leaves, content=content))
    assert s == 200, out
    out, c = _circle(kit, CIRCLE)
    assert "presets" not in out and "parts" not in out
    assert out["contours"] == [{"id": "ct_food", "never_out": False, "quotable_ok": True, "kind": None},
                               {"id": "ct_health", "never_out": True, "quotable_ok": True, "kind": None}]
    assert c["ticks"] == {**TK.effective(choice), "automatic": False} and c["form"] == "ticks"
    assert TK.words("en").items() <= out["words"].items()
    assert all(k in out["words"] for k in ("yourData", "answers.approve", "answers.auto", "circle.oldForm"))
    # the old form: a lead or precision no level makes shows the banner, with the choice it reads as
    s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
        ("release", "policy.set", f"policy:{CIRCLE}", {**TK.policy_body(CIRCLE, choice, {"ct_food": {}}),
                                                       "trip_lead_days": 5})]))
    assert s == 200, out
    _, c = _circle(kit, CIRCLE)
    assert c["ticks"]["levels"] == TK.effective(choice)["levels"] and c["form"] == "old"


def test_registry_words_never_shadow_the_server_s_own():
    import core_routes as R
    for lang in ("en", "ru"):
        assert not set(TK.words(lang)) & set(R.words(lang))


def test_one_save_signs_the_name_levels_people_and_switches_together(kit):
    kit.setup_person()                   # its own circle, CIRCLE, with one person
    _contours(kit, ct_food="")
    choice = {"levels": {"availability": 2, "whereabouts": 1}, "parts": {"ct_food": 1}}
    leaves, content = _save(CIRCLE, choice, True, {"ct_food": {}}, people=["pe_AAAAAAAA"])
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200 and len(out["applied"]["records"]) == len(leaves), out          # one envelope, every record
    _, c = _circle(kit, CIRCLE)
    assert c["ticks"] == {**TK.effective(choice), "automatic": True} and c["form"] == "ticks"
    assert {r["intent"] for r in c["auto"] if r["on"]} == set(TK.table()["automatic"])
    # back to I approve each: the switches go off in the same save, and each switch off goes on the direct path too
    leaves, content = _save(CIRCLE, choice, False, {"ct_food": {}})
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
    choice = {"levels": {"availability": 2, "whereabouts": 1}, "parts": {}}
    leaves, content = _save(CIRCLE, choice, True, {})
    other = ("release", "auto_switch.set", f"auto:{OTHER}:availability",
             {"circle": OTHER, "intent": "availability", "on": False})

    def files():
        return sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor"))
    before = files()
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([*leaves, other], content=content))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    new, new_content = _save(OTHER, choice, False, {})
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
    leaves, content = _save(CIRCLE, choice, False, {})               # I approve each still saves: every switch off
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed(leaves, content=content))
    assert s == 200, out


def test_policy_set2_signs_the_levels_and_reads_back_to_the_same_choice(kit):
    """A save in the levels' own form (policy.set2): each part at its own level, by its kind (on its contours.set
    entry); what the senders derive from it reads back to the choice, and a body that is not one releases nothing.
    The circles answer gives the parts' kinds, and the ticks of a circle saved so."""
    contours = {"ct_job": {"kind": "work"}, "ct_row": {"kind": "interests"}, "ct_fam": {"kind": "personal_life"}}
    choice = {"levels": {"availability": 2, "whereabouts": 1}, "parts": {"ct_job": 3, "ct_row": 2, "ct_fam": "off"}}
    body = TK.set2_body(CIRCLE, choice, contours)
    assert body == {"circle": CIRCLE, "kinds": {"availability": 2, "whereabouts": 1, "contact": "ask"},
                    "parts": {"ct_job": 3, "ct_row": 2}, "registry": TK.table()["version"]}
    pol = TK.derive(body, contours)
    assert pol["contours"] == ["ct_job", "ct_row"] and pol["registry"] == TK.table()["version"]
    assert TK.ticks_of(pol, {}) == {"levels": body["kinds"], "parts": body["parts"], "automatic": False}
    assert TK.form_of(pol, {}, contours) == "ticks"
    for bad in ({**body, "registry": True}, {**body, "extra": 1}, {**body, "parts": {"x": 1}}, None):
        assert TK.derive(bad, contours)["intents"] == {} and TK.derive(bad, contours)["parts"] == {}, bad
    with pytest.raises(TK.TickError):
        TK.set2_body(CIRCLE, {"levels": {}, "parts": {"ct_never": 1}}, {"ct_never": {"never_out": True}})
    # the apps' vectors (ticks.json `set2`): a kind changed since caps the part, a body that is not one gives nothing
    vec = {v["why"]: v for v in json.loads((Path(TK.HERE) / "vectors" / "ticks.json").read_text("utf-8"))["set2"]}
    assert vec["a part's kind changed since: its finest level, no more"]["derived"]["parts"]["ct_job1"] == 2
    assert "ct_rowing" not in vec["a part never shared since"]["derived"]["parts"]
    assert all(v["derived"]["contours"] == [] for w, v in vec.items() if w.endswith("nothing goes"))
    # through the routes: the kinds ride on contours.set, the save signs policy.set2
    kit.setup_person()
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False, "deleted": False,
         **d} for c, d in contours.items()]})]))
    assert s == 200, out
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([
        ("release", "policy.set2", f"policy:{CIRCLE}", body)]))
    assert s == 200, out
    out, c = _circle(kit, CIRCLE)
    assert {x["id"]: x["kind"] for x in out["contours"]} == {"ct_job": "work", "ct_row": "interests",
                                                             "ct_fam": "personal_life"}
    assert c["ticks"]["parts"] == body["parts"] and c["ticks"]["levels"] == body["kinds"] and c["form"] == "ticks"


def test_a_policy_set2_of_maps_or_lists_is_refused_and_one_appended_anyway_releases_nothing(kit, monkeypatch):
    """A level is a number or a cell (`ask`, `off`, `never`): a map, a list or anything else makes a body no reader
    reads. desk-core refuses it before it is appended (422 `bad_policy`); one appended anyway folds to a policy that
    releases nothing, and the views still answer (derive never raises)."""
    contours = {"ct_job": {"kind": "work"}}
    body = TK.set2_body(CIRCLE, {"levels": {"availability": 2}, "parts": {"ct_job": 1}}, contours)
    assert TK.readable(body, contours)
    bads = [{**body, "parts": {"ct_job": {"n": 1}}}, {**body, "parts": {"ct_job": [1]}},
            {**body, "kinds": {"availability": {"n": 2}}}, {**body, "kinds": {"availability": [2]}},
            {**body, "parts": {"ct_job": 0}}, {**body, "parts": {"ct_job": 1.5}}, {**body, "kinds": {"whereabouts": 99}}]
    for bad in bads:
        assert not TK.readable(bad, contours), bad
        assert TK.derive(bad, contours)["intents"] == {} and TK.derive(bad, contours)["contours"] == [], bad
    kit.setup_person()
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": "ct_job", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False, "kind": "work"}]})]))
    assert s == 200, out
    for bad in bads[:3]:
        s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
            ("release", "policy.set2", f"policy:{CIRCLE}", bad)]))
        assert (s, out["code"]) == (422, "bad_policy"), out
    s, out = kit.call("PATCH", f"/v1/trust-circles/{CIRCLE}", kit.signed([
        ("release", "policy.set2", f"policy:{CIRCLE}", body)]))
    assert s == 200, out
    monkeypatch.setattr(TK, "readable", lambda b, c: True)        # an older desk-core let one by
    s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
        ("release", "policy.set2", f"policy:{CIRCLE}", bads[0])]))
    assert s == 200, out
    out, c = _circle(kit, CIRCLE)
    assert c["policy"]["contours"] == [] and c["policy"]["intents"] == {} and c["ticks"]["parts"] == {}


def test_the_blocked_marker_is_signed_alone_and_refused_beside_anything_ticked(kit):
    """policy.set2's marker `blocked: true` (the owner's Blocked) carries nothing else: a choice with the marker and a
    kind or part on signs no body, and desk-core refuses such a body, or the marker false, with 422 `bad_policy` and
    appends nothing. The marker alone is taken and read back (`ticks.blocked`); a circle with nothing ticked and no
    marker has no `blocked` key, and its body is exactly what it was before the marker."""
    contours = {"ct_job": {"kind": "work"}}
    marked = TK.set2_body(CIRCLE, {"levels": {}, "parts": {}, "blocked": True}, contours)
    empty = TK.set2_body(CIRCLE, {"levels": {}, "parts": {}}, contours)
    assert set(empty) == {"circle", "kinds", "parts", "registry"} and marked == {**empty, "blocked": True}
    assert TK.readable(marked, contours) and TK.readable(empty, contours)
    assert TK.blocks("policy.set2", marked) and not TK.blocks("policy.set2", empty)
    assert TK.set2_body(CIRCLE, {"levels": {"availability": "never"}, "parts": {"ct_job": "off"}, "blocked": True},
                        contours)["blocked"] is True
    for choice in ({"levels": {"availability": 1}, "parts": {}, "blocked": True},
                   {"levels": {}, "parts": {"ct_job": 1}, "blocked": True},
                   {"levels": {}, "parts": {}, "blocked": False}, {"levels": {}, "parts": {}, "blocked": 1}):
        with pytest.raises(TK.TickError):
            TK.set2_body(CIRCLE, choice, contours)
    bads = [{**marked, "kinds": {**marked["kinds"], "availability": 1}}, {**marked, "parts": {"ct_job": 1}},
            {**marked, "blocked": False}, {**marked, "blocked": 1}, {**marked, "blocked": None}]
    for bad in bads:
        assert not TK.readable(bad, contours), bad
        assert TK.derive(bad, contours)["intents"] == {} and TK.blocks("policy.set2", bad), bad
    kit.setup_person()
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": "ct_job", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False, "kind": "work"}]})]))
    assert s == 200, out
    before, _ = _circle(kit, CIRCLE)
    for bad in bads:
        s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
            ("release", "policy.set2", f"policy:{CIRCLE}", bad)]))
        assert (s, out["code"]) == (422, "bad_policy"), out
    assert _circle(kit, CIRCLE)[0]["versions"] == before["versions"]          # nothing appended
    for body, blocked in ((marked, True), (empty, False)):
        s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
            ("release", "policy.set2", f"policy:{CIRCLE}", body)]))
        assert s == 200, out
        _, c = _circle(kit, CIRCLE)
        assert c["ticks"].get("blocked") is (True if blocked else None) and c["form"] == "ticks", c["ticks"]


def test_an_old_form_circle_that_shares_nothing_blocks_until_he_saves_it_again(kit):
    """An old-form policy.set that shares nothing still blocks (no marker to read: fail closed), and reads back
    `form: "old"` with `blocked: true` (the review of #295, the read-back medium), so the app asks him once whether it
    blocks or simply shares nothing, and a choice signed back as it reads keeps the block. Only unticking Blocked
    (a policy.set2 with no marker) ends it; the old form that shares something reads as before."""
    import sender as SND
    nothing = {"circle": CIRCLE, "contours": [], "trip_lead_days": 3, "quotes_auto": False,
               "intents": {i: "none" for i in TK.POLICY_INTENTS}, "registry": TK.table()["version"]}
    assert TK.blocks("policy.set", nothing) and TK.form_of(nothing, {}, {}) == "old"
    assert TK.ticks_of(nothing, {}) == {"levels": {k: "ask" for k in TK.kinds("kind")}, "parts": {},
                                        "automatic": False, "blocked": True}
    some = TK.policy_body(CIRCLE, {"levels": {"availability": 1}, "parts": {}}, {})
    assert TK.form_of(some, {}, {}) == "ticks" and "blocked" not in TK.ticks_of(some, {})
    kit.setup_person()

    def save(op, body):
        s, out = kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/policy", kit.signed([
            ("release", op, f"policy:{CIRCLE}", body)]))
        assert s == 200, out
        _, c = _circle(kit, CIRCLE)
        return c, SND.release_state(kit.desk.state()).blocked_by(kit.person)
    c, by = save("policy.set", nothing)
    assert (c["form"], c["ticks"].get("blocked"), by) == ("old", True, [CIRCLE])
    # the app signs back the choice it reads: still a block, now with the marker
    c, by = save("policy.set2", TK.set2_body(CIRCLE, c["ticks"], {}))
    assert (c["form"], c["ticks"].get("blocked"), by) == ("ticks", True, [CIRCLE])
    c, by = save("policy.set2", TK.set2_body(CIRCLE, {"levels": {}, "parts": {}}, {}))       # Blocked unticked
    assert (c["form"], "blocked" in c["ticks"], by) == ("ticks", False, [])


def test_an_old_form_policy_never_carries_the_marker_and_one_signed_with_it_blocks(kit):
    """The review of #295, the old-form low: the old form has no marker. desk-core refuses a policy.set carrying
    `blocked` (422 `bad_policy`, nothing appended), alone or with a level and an Answers switch on, as it refuses a
    policy.set2 marker beside a tick. One appended anyway (an older desk-core) blocks, whatever it turns on (fail
    closed), and reads back as a block."""
    import sender as SND
    kit.setup_person()
    body = {"circle": OTHER, "intents": {"plans": "free_busy_day"}, "contours": [], "trip_lead_days": 3,
            "quotes_auto": False, "blocked": True}
    h, row = CH.content_row("Blocked")
    before = kit.desk.state().versions
    for b, switch in ((body, True), ({**body, "intents": {}}, False), ({**body, "blocked": False}, False)):
        leaves = [("changes", "circle.name", f"circle:{OTHER}", {"circle": OTHER, "name_sha": h, "urgent": False}),
                  ("release", "policy.set", f"policy:{OTHER}", b),
                  ("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [kit.person]})]
        if switch:
            leaves.append(("release", "auto_switch.set", f"auto:{OTHER}:plans",
                           {"circle": OTHER, "intent": "plans", "on": True}))
        s, out = kit.call("POST", "/v1/trust-circles", kit.signed(leaves, content={h: P.dcbor_decode(row)}))
        assert (s, out["code"]) == (422, "bad_policy"), out
    assert kit.desk.state().versions == before
    kit.owner.commit("release", "policy.set", f"policy:{OTHER}", body)
    kit.owner.commit("release", "circle.members", f"members:{OTHER}", {"circle": OTHER, "people": [kit.person]})
    rel = SND.release_state(kit.desk.state())
    assert rel.blocked_by(kit.person) == [OTHER] and rel.policy_for(kit.person)["intents"] == {}
    _, c = _circle(kit, OTHER)
    assert (c["form"], c["ticks"]["blocked"], c["ticks"]["levels"]["availability"]) == ("old", True, "ask")


def test_a_part_never_shared_or_deleted_since_is_off_and_a_level_not_enforced_reads_no_facts(monkeypatch):
    """derive drops a part the newest contours.set marks never shared or deleted, whatever its policy.set2 signed; and
    a level the server does not enforce lets the drafter read none of his facts, whatever `facts` the table gives it
    (facts_of)."""
    contours = {"ct_job": {"kind": "work"}, "ct_row": {"kind": "interests"}}
    body = TK.set2_body(CIRCLE, {"levels": {}, "parts": {"ct_job": 1, "ct_row": 1}}, contours)
    assert TK.derive(body, contours)["parts"] == {"ct_job": 1, "ct_row": 1}
    for flag in ("never_out", "deleted"):
        pol = TK.derive(body, {**contours, "ct_job": {"kind": "work", flag: True}})
        assert pol["parts"] == {"ct_row": 1} and pol["contours"] == ["ct_row"], flag
    t = copy.deepcopy(TK.table())
    work = next(k for k in t["kinds"] if k["id"] == "work")
    top = work["levels"][-1]
    assert top["enforced"] and top["facts"] and TK.facts_of("work", top["n"]) == top["facts"]
    top["enforced"] = False
    monkeypatch.setattr(TK, "table", lambda: t)
    assert TK.facts_of("work", top["n"]) == 0 and TK.facts_of("work", 1) == work["levels"][0]["facts"]


# -- proposed circles: one per job, per hobby, per family group, from his own parts

def _kinds(kit, **parts):
    """His parts with their kinds as his app signs them (`kind` on contours.set); "never" and "gone" as flags."""
    s, out = kit.call("POST", "/v1/circles/changes", kit.signed([("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": f == "never", "quotable_ok": True, "separate_storage": False,
         "deleted": f == "gone", **({"kind": k} if k else {})}
        for c, (k, f) in parts.items()]})]))
    assert s == 200, out


PARTS = {"ct_job1": ("work", ""), "ct_job2": ("work", ""), "ct_rowing": ("interests", ""),
         "ct_family": ("personal_life", ""), "ct_nokind": (None, ""), "ct_health": ("personal_life", "never"),
         "ct_gone": ("work", "gone")}


def test_suslik_proposes_one_circle_per_job_hobby_and_family_group_and_never_invents_one():
    """One proposal per part of a kind the registry proposes, that part alone on at the kind's `own` level, every
    other part off, Answers I approve each; never for a part of no kind, never shared or deleted, or already a circle
    of its own or deleted as a proposal. Its name and reason are the registry's words with the part put in."""
    cs = {c: {**({"kind": k} if k else {}), "never_out": f == "never", "deleted": f == "gone"}
          for c, (k, f) in PARTS.items()}
    got = TK.proposals(cs)
    assert [(p["id"], p["kind"]) for p in got] == [("pp_ct_job1", "work"), ("pp_ct_job2", "work"),
                                                   ("pp_ct_rowing", "interests"), ("pp_ct_family", "personal_life")]
    pr = TK.table()["proposals"]
    for p in got:
        assert p["ticks"] == {**TK.effective({"levels": pr[p["kind"]]["levels"], "parts": {p["part"]: pr[p["kind"]]["own"]}},
                                             cs), "automatic": False}
        assert {k for k, v in p["ticks"]["parts"].items() if v not in ("off", "ask")} == {p["part"]}
        body = TK.set2_body("tc_x", p["ticks"], cs)
        assert body["parts"] == {p["part"]: pr[p["kind"]]["own"]} and TK.derive(body, cs)["contours"] == [p["part"]]
        assert p["name"] == {"key": f"proposal.{p['kind']}", "part": p["part"]}
        assert p["why"] == {"key": f"proposal.{p['kind']}.why", "part": p["part"]}
        assert all("{part}" in TK.words(lang)[p["why"]["key"]] for lang in ("en", "ru"))
    assert [p["id"] for p in TK.proposals(cs, ["ct_job2"], ["pp_ct_rowing"])] == ["pp_ct_job1", "pp_ct_family"]
    assert TK.proposals({"ct_nokind": {}}) == []
    vec = json.loads((Path(TK.HERE) / "vectors" / "ticks.json").read_text(encoding="utf-8"))["proposals"]
    for x in vec:
        assert x["proposals"] == [{**p, "set2": TK.set2_body("tc_x", p["ticks"], x["contours"])}
                                  for p in TK.proposals(x["contours"], x["taken"], x["dismissed"])]


def test_a_part_he_signed_no_kind_for_is_proposed_by_its_suggested_kind_and_his_kind_always_wins():
    """Nobody labels parts by hand: the labelling job suggests a kind from each part's name alone. A part of no signed
    kind takes it (`suggested: true`); a signed kind wins; a kind that is not the registry's, a part never shared or
    one not in his contours is not proposed. A suggestion widens nothing: the part is capped as one of no known kind,
    and the drafter reads none of its unmarked facts until his app signs the kind."""
    cs = {"ct_acme": {}, "ct_rowing": {}, "ct_family": {}, "ct_mine": {"kind": "interests"},
          "ct_never": {"never_out": True}, "ct_odd": {}}
    sug = {"ct_acme": "work", "ct_rowing": "interests", "ct_family": "personal_life", "ct_mine": "work",
           "ct_never": "work", "ct_odd": "boss", "ct_elsewhere": "work"}
    assert [p["id"] for p in TK.proposals(cs)] == ["pp_ct_mine"]
    got = TK.proposals(cs, suggested=sug)
    assert [(p["id"], p["kind"], p.get("suggested")) for p in got] == [
        ("pp_ct_acme", "work", True), ("pp_ct_mine", "interests", None), ("pp_ct_rowing", "interests", True),
        ("pp_ct_family", "personal_life", True)]
    pr = TK.table()["proposals"]
    for p in got:
        assert p["ticks"] == {**TK.effective({"levels": pr[p["kind"]]["levels"], "parts": {p["part"]: pr[p["kind"]]["own"]}},
                                             cs), "automatic": False}
        body = TK.set2_body("tc_x", p["ticks"], cs)
        assert TK.derive(body, cs)["contours"] == [p["part"]]
        if p.get("suggested"):
            assert TK.part_kind(p["part"], cs) is None and TK.facts_of(TK.part_kind(p["part"], cs), body["parts"][p["part"]]) == 0


def _accept(kit, pid, circle, ticks, contours, name="Rowing", people=()):
    h, row = CH.content_row(name)
    leaves = [("changes", "circle.name", f"circle:{circle}", {"circle": circle, "name_sha": h, "urgent": False}),
              ("release", "policy.set2", f"policy:{circle}", TK.set2_body(circle, ticks, contours))]
    if people:
        leaves.append(("release", "circle.members", f"members:{circle}", {"circle": circle, "people": list(people)}))
    return kit.call("POST", f"/v1/trust-circles/proposals/{pid}/accept", kit.signed(leaves, content={h: P.dcbor_decode(row)}))


def _proposals(kit):
    s, out = kit.call("GET", "/v1/trust-circles/proposals")
    assert s == 200, out
    return out


def test_he_accepts_a_proposal_under_his_signature_with_the_people_he_keeps(kit):
    kit.setup_person()
    _kinds(kit, **PARTS)
    out = _proposals(kit)
    assert [p["id"] for p in out["proposals"]] == ["pp_ct_job1", "pp_ct_job2", "pp_ct_rowing", "pp_ct_family"]
    assert out["title"] == TK.words("en")["proposal.title"] and TK.words("en").items() <= out["words"].items()
    rowing = next(p for p in out["proposals"] if p["id"] == "pp_ct_rowing")
    assert rowing["name"]["text"] is None
    cs = kit.desk.view().contours
    s, got = _accept(kit, "pp_ct_rowing", OTHER, rowing["ticks"], cs, people=["pe_AAAAAAAA"])
    assert s == 200 and got["circle"] == OTHER, got
    _, c = _circle(kit, OTHER)
    assert c["members"] == ["pe_AAAAAAAA"] and c["policy"]["contours"] == ["ct_rowing"]
    assert c["ticks"] == rowing["ticks"] and c["form"] == "ticks"
    # accepted: never offered again, even if he later deletes that circle
    assert "pp_ct_rowing" not in [p["id"] for p in _proposals(kit)["proposals"]]
    s, out = kit.call("DELETE", f"/v1/trust-circles/{OTHER}", kit.signed([
        ("release", "circle.delete", f"circle:{OTHER}", {"circle": OTHER})]))
    assert s == 200, out
    assert "pp_ct_rowing" not in [p["id"] for p in _proposals(kit)["proposals"]]
    s, out = _accept(kit, "pp_ct_rowing", "tc_CCCCCCCC", rowing["ticks"], cs)
    assert (s, out["code"]) == (404, "no_proposal"), out


def test_an_accept_signs_exactly_the_proposal_as_offered_or_nothing_is_appended(kit):
    """Not the proposal's ticks (another part on, a level finer), a circle that already exists, or another circle's
    leaf beside it: refused, nothing written. A part that is a circle of its own already is not proposed; a circle of
    several parts does not stop one."""
    kit.setup_person()
    _kinds(kit, **PARTS)
    cs = kit.desk.view().contours
    job = next(p for p in _proposals(kit)["proposals"] if p["id"] == "pp_ct_job1")

    def files():
        return sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor"))
    before = files()
    wider = {**job["ticks"], "parts": {**job["ticks"]["parts"], "ct_rowing": 1}}
    s, out = _accept(kit, "pp_ct_job1", OTHER, wider, cs)
    assert (s, out["code"]) == (409, "proposal_changed") and files() == before, out
    finer = {**job["ticks"], "levels": {**job["ticks"]["levels"], "whereabouts": 1}}
    s, out = _accept(kit, "pp_ct_job1", OTHER, finer, cs)
    assert (s, out["code"]) == (409, "proposal_changed") and files() == before, out
    s, out = _accept(kit, "pp_ct_job1", CIRCLE, job["ticks"], cs)           # kit.setup_person's circle exists
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    h, row = CH.content_row("Job")
    s, out = kit.call("POST", "/v1/trust-circles/proposals/pp_ct_job1/accept", kit.signed([
        ("changes", "circle.name", f"circle:{OTHER}", {"circle": OTHER, "name_sha": h, "urgent": False}),
        ("release", "policy.set2", f"policy:{OTHER}", TK.set2_body(OTHER, job["ticks"], cs)),
        ("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": []})],
        content={h: P.dcbor_decode(row)}))
    assert (s, out["code"]) == (400, "bad_leaf") and files() == before, out
    # exactly one policy set: the proposal's beside a wider one, in either order, or chained by base version so both
    # would append (the review's Q2), is refused and nothing is written; the wider one is what readers would read
    o, st = kit.owner, kit.owner.state()
    for order, bases, code in (((job["ticks"], finer), (0, 1), "proposal_changed"),
                               ((finer, job["ticks"]), (0, 1), "proposal_changed"),
                               ((job["ticks"], finer), (None, None), "stale")):       # both on base 0: one is stale
        leaves = [o.change("changes", "circle.name", f"circle:{OTHER}", {"circle": OTHER, "name_sha": h,
                                                                           "urgent": False}, st=st)]
        leaves += [o.change("release", "policy.set2", f"policy:{OTHER}", TK.set2_body(OTHER, t, cs),
                            **({} if b is None else {"base_version": b}), st=st) for t, b in zip(order, bases)]
        signed = o.sign("circle.name", leaves)
        signed["content"] = {h: P.dcbor_decode(row)}
        s, out = kit.call("POST", "/v1/trust-circles/proposals/pp_ct_job1/accept", signed)
        assert (s, out["code"]) == (409, code) and files() == before, (bases, out)
    # a circle of both jobs (a Work circle) leaves each job its own proposal; a circle of job 1 alone takes it
    both = {**job["ticks"], "parts": {**job["ticks"]["parts"], "ct_job2": 1}}
    leaves, content = _save(OTHER, both, False, cs, name="Work")
    leaves[1] = ("release", "policy.set2", f"policy:{OTHER}", TK.set2_body(OTHER, both, cs))
    s, out = kit.call("POST", "/v1/trust-circles", kit.signed(leaves, content=content))
    assert s == 200, out
    assert {"pp_ct_job1", "pp_ct_job2"} <= {p["id"] for p in _proposals(kit)["proposals"]}
    leaves[1] = ("release", "policy.set2", f"policy:{OTHER}", TK.set2_body(OTHER, job["ticks"], cs))
    s, out = kit.call("PATCH", f"/v1/trust-circles/{OTHER}", kit.signed(leaves[1:2]))
    assert s == 200, out
    ids = [p["id"] for p in _proposals(kit)["proposals"]]
    assert "pp_ct_job1" not in ids and "pp_ct_job2" in ids


@pytest.mark.parametrize("form", ["old", "marker"])
def test_an_accept_never_puts_someone_blocked_in_the_new_circle(kit, form):
    """The review of #265, round 3 (what could confuse the owner, 4): someone on a list that blocks (an old-form list
    that shares nothing, or one signed with the Blocked marker) would get nothing in the new circle, while its reason
    says what it shares. Accept refuses them (409 `blocked_member`, who and by which list, with
    circle.member.blocked.accept) and appends nothing; without them it goes."""
    kit.setup_person()
    _kinds(kit, **PARTS)
    cs = kit.desk.view().contours
    rowing = next(p for p in _proposals(kit)["proposals"] if p["id"] == "pp_ct_rowing")
    blocked = "tc_CCCCCCCC"
    if form == "old":
        kit.owner.commit("release", "policy.set", f"policy:{blocked}", {"circle": blocked, "intents": {},
                                                                        "contours": [], "trip_lead_days": 3})
    else:
        kit.owner.commit("release", "policy.set2", f"policy:{blocked}", TK.set2_body(
            blocked, {"levels": {}, "parts": {}, "blocked": True}, {}))
    kit.owner.commit("release", "circle.members", f"members:{blocked}", {"circle": blocked, "people": ["pe_BBBBBBBB"]})
    before = sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor"))
    s, out = _accept(kit, "pp_ct_rowing", OTHER, rowing["ticks"], cs, people=["pe_AAAAAAAA", "pe_BBBBBBBB"])
    assert (s, out["code"]) == (409, "blocked_member"), out
    assert out["blocked"] == [{"person": "pe_BBBBBBBB", "by": [blocked]}]
    assert out["error"] == CR.words("en")["circle.member.blocked.accept"]
    assert sorted(str(p) for p in Path(kit.dir, "log").rglob("*.cbor")) == before
    s, out = _accept(kit, "pp_ct_rowing", OTHER, rowing["ticks"], cs, people=["pe_AAAAAAAA"])
    assert s == 200, out


def test_he_renames_or_deletes_a_proposal_and_nothing_is_signed_or_shared(kit):
    kit.setup_person()
    _kinds(kit, **PARTS)
    heads = kit.desk.state().versions
    s, out = kit.call("POST", "/v1/trust-circles/proposals/pp_ct_family/rename", {"name": "Family"})
    assert s == 200, out
    fam = next(p for p in _proposals(kit)["proposals"] if p["id"] == "pp_ct_family")
    assert fam["name"] == {"key": "proposal.personal_life", "part": "ct_family", "text": "Family"}
    for bad in ("", "   ", "x" * 81, "Fam\u202eily", "Fam\nily", 7, None, "Fa\u0301mily"):
        s, out = kit.call("POST", "/v1/trust-circles/proposals/pp_ct_family/rename", {"name": bad})
        assert (s, out["code"]) == (422, "bad_name"), bad
    s, out = kit.call("POST", "/v1/trust-circles/proposals/pp_ct_job2/delete", {})
    assert s == 200, out
    ids = [p["id"] for p in _proposals(kit)["proposals"]]
    assert "pp_ct_job2" not in ids and "pp_ct_family" in ids
    for verb in ("rename", "delete"):
        s, out = kit.call("POST", f"/v1/trust-circles/proposals/pp_ct_job2/{verb}", {"name": "Job"})
        assert (s, out["code"]) == (404, "no_proposal"), verb
        s, out = kit.call("POST", f"/v1/trust-circles/proposals/pp_ct_nokind/{verb}", {"name": "Job"})
        assert (s, out["code"]) == (404, "no_proposal"), verb
    assert kit.desk.state().versions == heads                       # nothing signed, nothing appended


def test_the_gateway_hands_on_suggested_kinds_and_jobs_hobbies_and_family_are_proposed(kit):
    """Before he opens the proposals the gateway hands desk-core the labelling job's kinds (unsigned: nothing is
    appended). Each part of no signed kind is proposed by its suggested kind; accepting one is his signed act. A kind
    he signs in the app wins, and so does Not set once he had set one: neither is overwritten by a suggestion."""
    kit.setup_person()
    _kinds(kit, ct_acme=(None, ""), ct_rowing=(None, ""), ct_family=(None, ""), ct_mine=("interests", ""),
           ct_odd=(None, ""))
    assert [p["id"] for p in _proposals(kit)["proposals"]] == ["pp_ct_mine"]
    heads = kit.desk.state().versions
    s, out = kit.call("PUT", "/v1/circles/part-kinds", {"kinds": {
        "ct_acme": "work", "ct_rowing": "interests", "ct_family": "personal_life", "ct_mine": "work", "ct_odd": "boss",
        "elsewhere": "work", "ct_x": None}})
    assert s == 200 and out == {"kept": 4}, out
    for bad in ([], "work", None, {f"ct_{i}": "work" for i in range(CR.KINDS_MAX + 1)}):
        s, out = kit.call("PUT", "/v1/circles/part-kinds", {"kinds": bad})
        assert (s, out["code"]) == (422, "bad_kinds")
    assert kit.desk.state().versions == heads                       # nothing signed, nothing appended
    got = _proposals(kit)["proposals"]
    assert [(p["id"], p["kind"], p.get("suggested")) for p in got] == [
        ("pp_ct_acme", "work", True), ("pp_ct_mine", "interests", None), ("pp_ct_rowing", "interests", True),
        ("pp_ct_family", "personal_life", True)]
    acme = got[0]
    cs = kit.desk.view().contours
    s, out = _accept(kit, "pp_ct_acme", OTHER, acme["ticks"], cs, name="Acme")
    assert s == 200, out
    assert _circle(kit, OTHER)[1]["policy"]["contours"] == ["ct_acme"]
    # he sets Rowing to work and Mine back to Not set in the app: his word stands over the suggestions
    _kinds(kit, ct_acme=(None, ""), ct_rowing=("work", ""), ct_family=(None, ""), ct_mine=(None, ""), ct_odd=(None, ""))
    got = _proposals(kit)["proposals"]
    assert [(p["id"], p["kind"], p.get("suggested")) for p in got] == [
        ("pp_ct_rowing", "work", None), ("pp_ct_family", "personal_life", True)]
