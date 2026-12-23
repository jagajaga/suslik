# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/circles_api.py: the owner's review of his contours (docs/CIRCLES.md §5.6). Invented data only."""
import json
import sqlite3

import pytest

import circles_api as API
import contours as C

A, B = "ct_aaaaaaaa", "ct_bbbbbbbb"
TEXT = {
    ("edge", "f1"): "Alex likes pottery on Sundays",
    ("edge", "f2"): "Alex and Mira Stone went hiking",
    ("edge", "f3"): "Alex collects stamps",
    ("episode", "e1"): "A chat about pottery " * 60,
    ("episode", "e2"): "Something unclear",
}


class FakeTexts:
    def __init__(self, texts):
        self.texts = texts

    def fetch(self, refs):
        return {r: {"text": self.texts[r], "g": "tg_1"} for r in refs if r in self.texts}


class FakePeople:
    def names_someone(self, text):
        return "Mira" in text


def setup(tmp, overrides=(), marks=()):
    d = tmp / "defs"
    d.mkdir(parents=True)
    (d / "defs.json").write_text(json.dumps({"seq": 3, "contours": [
        {"id": A, "name": "Hobbies", "version": 1, "created_seq": 1, "origin": "proposal", "quotable_ok": True, "rank": 0},
        {"id": B, "name": "Errands", "version": 1, "created_seq": 2, "origin": "proposal", "rank": 1}],
        "floors": {"chats": []}, "overrides": list(overrides), "marks": list(marks)}))
    (tmp / "labels").mkdir()
    con = sqlite3.connect(tmp / "labels" / "labels.db")
    con.executescript(C.SCHEMA)
    v = json.dumps({A: 1, B: 1})

    def put(kind, key, cs, mo=0, eps=(), at=100):
        con.execute("INSERT INTO label VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (kind, key, C.sha256(TEXT[(kind, key)]), json.dumps(cs), "model", None, v, 2, mo, 0, "chats",
                     json.dumps(list(eps)), at, 1))
    put("episode", "e1", [[A, 0.95]], at=50)
    put("episode", "e2", [], at=60)
    put("edge", "f1", [[A, 0.95]], eps=["e1"], at=300)
    put("edge", "f2", [[A, 0.5], [B, 0.9]], mo=1, eps=["e1"], at=200)
    put("edge", "f3", [[A, 0.9]], eps=["e1"], at=100)
    con.commit()
    con.close()
    return API.CirclesApi(str(tmp), FakeTexts(TEXT), FakePeople())


def test_the_queue_holds_unsure_items_and_none_he_answered(tmp_path):
    api = setup(tmp_path)
    got = api.review(A)
    assert [i["ref"] for i in got["items"]] == ["edge:f2"] and got["items"][0]["why"] == "unsure"
    assert got["items"][0]["mentions_others"] and got["items"][0]["quote"]["can"] is False
    api = setup(tmp_path / "x",
                overrides=[{"kind": "edge", "key": "f2", "sha256": C.sha256(TEXT[("edge", "f2")]), "contours": [B]}])
    assert api.review(A)["items"] == []


def test_the_unsorted_queue_and_an_unknown_contour(tmp_path):
    api = setup(tmp_path)
    assert [i["ref"] for i in api.review("unsorted")["items"]] == ["episode:e2"]
    with pytest.raises(API.CirclesError) as e:
        api.review("ct_zzzzzzzz")
    assert e.value.status == 404


def test_an_episode_is_shown_by_its_start(tmp_path):
    api = setup(tmp_path)
    item = api._item(api.rows()[("episode", "e1")][0], 50, TEXT[("episode", "e1")], api.defs(), api.rows(), "sample")
    assert len(item["text"]) == API.TEXT_MAX and item["quote"] is None


def test_search_finds_facts_of_a_contour_newest_first(tmp_path):
    api = setup(tmp_path)
    got = api.search(A, "ALEX")
    assert [i["ref"] for i in got["items"]] == ["edge:f1", "edge:f2", "edge:f3"]
    assert got["items"][0]["quote"] == {"on": False, "can": True, "why": None}
    with pytest.raises(API.CirclesError):
        api.search(A, "a")


def test_resolve_says_whether_the_text_is_still_the_one_he_saw(tmp_path):
    api = setup(tmp_path)
    sha = C.sha256(TEXT[("edge", "f1")])
    got = api.resolve([{"ref": "edge:f1", "sha256": sha}, {"ref": "edge:f1x", "sha256": sha},
                       {"ref": "edge:f3", "sha256": "old"}])["items"]
    assert got["edge:f1"]["current"] and got["edge:f1"]["quote"] == {"ok": True, "why": None}
    assert got["edge:f1x"] == {"current": False} and not got["edge:f3"]["current"]


def test_resolve_refuses_a_quote_of_a_fact_about_someone_else(tmp_path):
    api = setup(tmp_path)
    TEXT[("edge", "f3")] = "Alex and Mira collect stamps"
    try:
        api2 = setup(tmp_path / "y")
        got = api2.resolve([{"ref": "edge:f3", "sha256": C.sha256(TEXT[("edge", "f3")])}])["items"]["edge:f3"]
        assert got["quote"] == {"ok": False, "why": "names_someone"}
    finally:
        TEXT[("edge", "f3")] = "Alex collects stamps"


def test_summary_counts(tmp_path):
    s = setup(tmp_path).summary()
    assert s["contours"][A]["items"] == 4 and s["contours"][A]["queue"] == 1
    assert s["contours"][B]["items"] == 1 and s["unsorted"] == {"items": 2, "queue": 1}


def test_the_bearer():
    assert API.authorised("Bearer abc", "abc")
    assert not API.authorised("Bearer abc", "") and not API.authorised("Bearer abd", "abc")
    assert not API.authorised("", "abc")


def test_the_person_check_uses_the_registry_folding():
    class Link:
        pass
    p = API.People(link=Link())
    p._names, p._key, p._at = {"mira stone", "mira"}, lambda s: " ".join(s.casefold().split()), 1e18
    assert p.names_someone("Went hiking with Mira Stone.")
    assert not p.names_someone("Went hiking alone.")


class FakeEnds(FakeTexts):
    def __init__(self, texts, ends):
        super().__init__(texts)
        self.ends_of, self.asked = ends, []

    def ends(self, keys):
        self.asked.append(sorted(keys))
        return {k: set(self.ends_of[k]) for k in keys if k in self.ends_of}


class FakeLinked(FakePeople):
    """The registry: p_old merged into p_alex, p_me the owner, p_bot marked not a person."""
    def linked(self, pids):
        now = {"p_alex": "p_alex", "p_old": "p_alex", "p_mira": "p_mira"}
        return {p: now[p] for p in pids if p in now}


def test_part_people_are_the_registry_people_on_the_facts_surely_sorted_into_each_part(tmp_path):
    """For the circles Suslik proposes: who the facts of a part name, by the registry ids the linker put on their ends
    (merges followed), most facts first; never the owner or a record that is not a person, never from a fact only
    unsure of the part, never a name read from a text, nothing for a part that is not his."""
    api = setup(tmp_path)
    api.texts = FakeEnds(TEXT, {"f1": ["p_old"], "f2": ["p_mira", "p_alex"], "f3": ["p_alex", "p_me", "p_bot"]})
    api.people = FakeLinked()
    got = api.part_people([A, B, "ct_nothere", 7])
    assert got == {"people": {A: [{"person_id": "p_alex", "facts": 2}], B: []}}     # f2 is unsure of both parts
    assert api.texts.asked == [["f1", "f3"]]
    assert api.part_people([]) == {"people": {}}


def test_linked_follows_merges_and_leaves_out_the_owner_and_what_is_not_a_person():
    from types import SimpleNamespace as NS
    people = {"p_alex": NS(id="p_alex", owner=False), "p_old": NS(id="p_alex", owner=False),
              "p_me": NS(id="p_me", owner=True), "p_me2": NS(id="p_me", owner=False)}

    class Link:
        def owner(self):
            return people["p_me"]

        def person(self, pid):
            return people.get(pid)                          # p_bot (not a person) and p_gone: None
    got = API.People(link=Link()).linked({"p_alex", "p_old", "p_me", "p_me2", "p_bot", "p_gone"})
    assert got == {"p_alex": "p_alex", "p_old": "p_alex"}


# ------------------------------------------------------------------------------------------------ a part's facts

PART_TEXT = {"g1": "Alex throws bowls at the Saturday pottery class", "g2": "Alex glazes in blue and white",
             "g3": "Alex paid 300 euros for the pottery course", "g4": "Alex fires the kiln on Fridays",
             "g5": "Alex is unsure about raku", "g6": "Alex labelled before the tier job", "g7": "Alex buys stamps"}


def part_setup(tmp):
    """Hobbies (A) with four facts a circle can tick (one private: money), one the model is unsure of (unsorted),
    one labelled before the tier job; Errands (B) with one."""
    d = tmp / "defs"
    d.mkdir(parents=True)
    (d / "defs.json").write_text(json.dumps({"seq": 3, "contours": [
        {"id": A, "name": "Hobbies", "version": 1, "created_seq": 1, "origin": "proposal", "rank": 0},
        {"id": B, "name": "Errands", "version": 1, "created_seq": 2, "origin": "proposal", "rank": 1}],
        "floors": {"chats": []}}))
    (tmp / "labels").mkdir()
    con = sqlite3.connect(tmp / "labels" / "labels.db")
    con.executescript(C.SCHEMA)
    C.add_tier_columns(con)
    v = json.dumps({A: 1, B: 1})
    for key, cs, at, tier, never in (("g1", [[A, 0.9]], 500, 1, []), ("g2", [[A, 0.9]], 400, 2, []),
                                     ("g3", [[A, 0.9]], 300, 1, ["money"]), ("g4", [[A, 0.9]], 400, 1, []),
                                     ("g5", [[A, 0.5]], 600, 1, []), ("g6", [[A, 0.9]], 700, None, None),
                                     ("g7", [[B, 0.9]], 100, 1, [])):
        con.execute("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                    "states_detail, source, episodes, at, labelled_at, tier, never) "
                    "VALUES ('edge', ?, ?, ?, 'model', 0.9, ?, 2, 0, 0, 'chats', '[]', ?, 1, ?, ?)",
                    (key, C.sha256(PART_TEXT[key]), json.dumps(cs), v, at, tier,
                     None if never is None else json.dumps(never)))
    con.commit()
    con.close()
    return API.CirclesApi(str(tmp), FakeTexts({("edge", k): t for k, t in PART_TEXT.items()}), FakePeople())


def test_a_parts_facts_come_newest_first_a_page_at_a_time_with_their_private_flag(tmp_path):
    api = part_setup(tmp_path)
    first = api.part_facts(A, "", 2)
    assert [i["ref"] for i in first["items"]] == ["edge:g1", "edge:g2"] and first["total"] == 4 and first["more"]
    assert first["items"][0] == {"ref": "edge:g1", "text": PART_TEXT["g1"], "at": 500, "private": False}
    second = api.part_facts(A, first["cursor"], 2)
    assert [(i["ref"], i["private"]) for i in second["items"]] == [("edge:g4", False), ("edge:g3", True)]
    assert second["more"] is False and second["cursor"] is None
    # what a circle that ticks the part has: never the unsure fact, nor one labelled before the tier job
    assert api.part_facts(B)["items"] == [{"ref": "edge:g7", "text": PART_TEXT["g7"], "at": 100, "private": False}]
    assert api.part_counts() == {"parts_count": {A: 4, B: 1}}
    for bad in ("x", "12", "abc:g1"):
        with pytest.raises(API.CirclesError) as e:
            api.part_facts(A, bad)
        assert e.value.status == 400
    with pytest.raises(API.CirclesError) as e:
        api.part_facts("ct_zzzzzzzz")
    assert e.value.status == 404
