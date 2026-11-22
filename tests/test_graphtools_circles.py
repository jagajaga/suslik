# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools circles (network view): his circles are the worlds he lives in, not every chat.

The first circles: a birthday chat ("ДР Ники 09.09 🎉🎁") and a chat called "47"
were circles of their own, "year2011@riverside.example" was a heading, and there were no lines: "show lines, make
it more interactive and if I zoom in show more people". Pinned here: one-off and unnamed chats join the
world most of their people are in (or are left out), the same chat twice and the chats named after a
workplace are one world, a workplace never swallows its people's friends, every circle has people at the
first zoom level, whoever appears as he zooms in comes with their lines, and only strong ties are drawn."""
from __future__ import annotations

from datetime import date

import evidence as EV
import graphs_api as GA
import network as NW
from test_graphtools_graphs_api import _cx, _edges_ok, _graphs
from test_graphtools_network import OWNER

TODAY = "2026-11-19"


def _u(title, members, kind="group", first="2024-01-01", last="2026-11-01", uid=None):
    return EV.Unit(kind, title, set(members), first, last, {"kind": kind, "title": title}, {}, None, uid or title)


FRIENDS = [f"f{i}" for i in range(8)]


def test_a_birthday_chat_and_a_chat_without_a_name_join_the_world_their_people_are_in():
    units = [_u("Дом 1(Соседи)", FRIENDS),
             _u("ДР Ники 09.09 🎉🎁", FRIENDS[:6] + ["guest"], last="2026-03-07"),
             _u("47", FRIENDS[2:7], first="2026-06-10", last="2026-09-07"),
             _u("Lab", ["l1", "l2", "l3"])]
    worlds, dropped = EV.worlds_from(units, TODAY)
    assert [w.label for w in worlds] == ["Дом 1 (Соседи)", "Lab"]
    friends = worlds[0]
    assert "guest" in friends.members
    assert {(m["title"], m["reason"]) for m in friends.merged} == {("ДР Ники 09.09 🎉🎁", "event"), ("47", "unnamed")}
    assert dropped == []


def test_a_one_off_chat_of_other_people_is_left_out_and_says_why():
    units = [_u("Lab", ["l1", "l2", "l3"]), _u("Тайное ДР Леры 03.04.2030", ["x1", "x2", "l1"]),
             _u("17/04/2030", ["y1", "y2"])]
    worlds, dropped = EV.worlds_from(units, TODAY)
    assert [w.label for w in worlds] == ["Lab"]
    assert {(d["title"], d["reason"]) for d in dropped} == {("Тайное ДР Леры 03.04.2030", "event"), ("17/04/2030", "unnamed")}


def test_what_makes_a_chat_one_occasion():
    def cls(title, first="2020-01-01", last="2026-11-01"):
        return EV.unit_class(_u(title, ["a", "b"], first=first, last=last), TODAY)
    assert cls("ДР Ники 09.09") == cls("Пикник 24 октября") == cls("SQUASH lundi 03/04") == "event"
    assert cls("Kayak team", first="2021-06-15", last="2021-06-22") == "event"         # lived a week, long ago
    assert cls("Kayak team", first="2026-11-10", last="2026-11-17") == "regular"       # a new chat, still alive
    # words in a title decide nothing: a birthday chat that kept going is a world of its own
    assert cls("Surprise for Robin 🥳", first="2022-01-10", last="2024-03-07") == "regular"
    # a version number is no date
    assert cls("Northwind 2.0") == "regular"
    assert cls("47") == cls("group 10000000047") == cls("🎉🎉") == "unnamed"
    assert EV.unit_class(_u("Kestrel", ["a"], kind="org", first="", last=""), TODAY) == "regular"


def test_the_same_chat_twice_and_chats_named_after_a_workplace_are_one_world():
    units = [_u("Northwind", ["b1", "b2", "b3"], kind="org", uid="org:northwind.io"),
             _u("Product Design | Northwind.io", ["b1", "d1", "d2"]),
             _u("Northwind2.0 Marketing", ["b2", "m1"]),
             _u("Northwind", ["b1", "b2", "b3", "m1"], kind="meetings"),
             _u("Клуб-1 _ Пример", ["r1", "r2", "r3"], uid="tgchat_1"), _u("Клуб-1 | Пример", ["r2", "r3", "r4"], uid="tgchat_2")]
    worlds, _ = EV.worlds_from(units, TODAY)
    assert sorted(w.label for w in worlds) == ["Northwind", "Клуб-1 · Пример"]
    northwind = next(w for w in worlds if w.label == "Northwind")
    assert northwind.kind == "org" and {"d1", "d2", "m1"} <= northwind.members
    assert {m["reason"] for m in northwind.merged} == {"workplace"}
    film = next(w for w in worlds if w.label != "Northwind")
    assert film.members == {"r1", "r2", "r3", "r4"} and GA.world_key(film) == "tgchat_1"


def test_a_workplace_never_swallows_its_peoples_friends_but_a_bigger_world_takes_its_inner_chat():
    staff = [f"s{i}" for i in range(20)]
    units = [_u("Kestrel", staff, kind="org"), _u("Пример", staff[:5]), _u("Пример inner", staff[:4] + ["z"])]
    worlds, _ = EV.worlds_from(units, TODAY)
    assert sorted(w.label for w in worlds) == ["Kestrel", "Пример"]
    bar = next(w for w in worlds if w.label == "Пример")
    assert "z" in bar.members and bar.merged[0]["reason"] == "overlap"


def test_the_same_occasion_again_and_again_is_a_world_of_its_own():
    riders = ["k1", "k2", "k3", "k4"]
    units = [_u(t, riders[:3] + [x], last=d) for t, x, d in (("Пикник 15.08", "q1", "2020-08-14"),
                                                            ("Пикник 24 октября", "q2", "2020-10-23"),
                                                            ("Пикник 09.01", "q3", "2021-01-07"))]
    worlds, dropped = EV.worlds_from(units, TODAY)
    assert [w.label for w in worlds] == ["Пикник"] and len(worlds[0].merged) == 2 and dropped == []


def test_circle_headings_from_chat_titles():
    assert EV.circle_name("year2011@riverside.example") == "Riverside · class of 2011"
    assert EV.circle_name("year2011@school7.example") == "School 7 · class of 2011"
    assert EV.circle_name("team@northwind.io") == "Northwind · team"
    assert EV.circle_name("Дом 1(Соседи)") == "Дом 1 (Соседи)"
    assert EV.circle_name("Клуб-1 _ Пример") == EV.circle_name("Клуб-1 | Пример") == "Клуб-1 · Пример"
    assert EV.circle_name("TEAM _Пример_") == "TEAM (Пример)"
    assert EV.circle_name("Пример застрял_") == "Пример застрял"
    assert EV.circle_name("SUITCASE 💼") == "SUITCASE"


def test_a_world_of_people_he_is_close_to_beats_a_bigger_one_of_acquaintances():
    units = [_u("Acquaintances", [f"a{i}" for i in range(6)]), _u("Close", ["c1", "c2", "c3", "c4"])]
    worlds, _ = EV.worlds_from(units, TODAY, weight={"c1": 1, "c2": 1, "c3": 1, "c4": 1})
    assert [w.label for w in worlds] == ["Close", "Acquaintances"]


def test_closer_and_livelier_worlds_win_the_eight_colours():
    units = [_u(f"Old {i}", [f"o{i}{j}" for j in range(6)], first="2015-01-01", last="2019-01-01") for i in range(8)]
    units.append(_u("Project A", ["v1", "v2", "v3", "v4"], last="2026-11-18"))
    worlds, dropped = EV.worlds_from(units, TODAY, most=8, weight={"v1": 1, "v2": 1, "v3": 1, "v4": 1})
    assert worlds[0].label == "Project A" and len(worlds) == 8
    assert dropped and dropped[0]["reason"] == "fewer people"


# ── who shows first, which lines are drawn ─────────────────────────────────────────────────────────

def test_every_circle_shows_its_leads_first_then_everyone_by_importance():
    imp = {"big1": 0.9, "big2": 0.8, "big3": 0.7, "big4": 0.6, "small1": 0.2, "small2": 0.1, "small3": 0.05}
    order, leads = GA.reveal_order(imp, [{"big1", "big2", "big3", "big4"}, {"small1", "small2", "small3"}])
    assert order == ["big1", "big2", "small1", "small2", "big3", "big4", "small3"]
    assert leads == {"big1", "big2", "small1", "small2"}


def test_importance_is_tie_centrality_and_recency():
    today = date(2026, 11, 19)
    people = {"close", "far", "hub", "old"}
    strength = {"close": 9.0, "far": 0.3, "hub": 0.3, "old": 9.0}
    ties = {("hub", x): 1.0 for x in ("close", "far", "old")}
    last = {"close": "2026-11-18", "far": "2026-11-18", "hub": "2026-11-18", "old": "2016-11-18"}
    imp = GA.person_importance(people, strength, ties, {p: 1 for p in people}, last, today)
    assert imp["close"] > imp["old"] > imp["far"] and imp["hub"] > imp["far"]
    assert all(0.0 <= v <= 1.0 for v in imp.values())


def test_each_person_brings_lines_to_people_shown_before_them_strongest_first():
    pos = {p: i for i, p in enumerate(["a", "b", "c", "d", "e"])}
    ties = {("a", "e"): 1.0, ("b", "e"): 1.0, ("c", "e"): 1.0, ("d", "e"): 1.0, ("a", "b"): 0.5, ("c", "d"): 3.0}
    keep = GA.prune_ties(ties, pos, up=2)
    assert ("a", "e") in keep and ("b", "e") in keep and ("c", "e") not in keep     # e's two to the earliest
    assert ("a", "b") in keep and ("c", "d") in keep
    assert keep[0] == ("c", "d")                                                    # strongest first
    # the first person shown, tied only to later ones, still gets their strongest line
    assert ("x", "z") in GA.prune_ties({("x", "z"): 1.0, ("y", "z"): 2.0}, {"x": 0, "y": 1, "z": 2}, up=1)
    # equal ties go to the pair talked about together more
    pg = NW.PersonGraph()
    pg.add("d", "e", 5, NW.FACT)
    assert ("d", "e") in GA.prune_ties(ties, pos, pg, up=2)


def test_lines_are_strong_ties_only_and_bridges_between_circles_are_marked():
    cx = _cx(groups=[("Climbing", ["a1", "a2", "a3"]), ("Lab", ["b1", "b2", "b3"]), ("Pair", ["a1", "b1"])],
             meetings=[("Talk", ["a2", "b3"], ["a3", "b2"])])
    out = _graphs(NW.PersonGraph(), cx).handle("network", {"limit": "250"})
    _edges_ok(out)
    pairs = {frozenset((e["source"], e["target"])): e for e in out["edges"]}
    assert frozenset(("a3", "b2")) not in pairs                          # only named together in a meeting
    assert all(e["strength"] == "strong" and e["evidence"] and all(x["strength"] == "strong" for x in e["evidence"])
               for e in out["edges"])
    assert all("meetings" not in g for g in out["groups"])           # nobody met with two of one circle
    talk = pairs[frozenset(("a2", "b3"))]
    assert talk["kinds"] == ["attended"] and talk.get("bridge") is True
    inside = pairs[frozenset(("a2", "a3"))] if frozenset(("a2", "a3")) in pairs else pairs[frozenset(("a1", "a2"))]
    assert "bridge" not in inside


def test_all_members_come_ranked_and_the_app_reveals_them_in_that_order():
    staff = [f"s{i:03d}" for i in range(300)]
    cx = _cx(groups=[("Climbing", ["a1", "a2", "a3"])], dms=["a1", "s000", "s001"])
    cx = EV.Contexts(OWNER.id, cx.own, cx.groups, {}, {"big.io": EV.Org("big.io", "Big", set(staff))})
    gr = _graphs(NW.PersonGraph(), cx)
    out = gr.handle("network", {"limit": "1000"})
    assert len(out["nodes"]) == GA.MAX_CIRCLE_NODES and out["truncated"] == {"total": 303, "shown": 250}
    ranks = [n["rank"] for n in out["nodes"]]
    assert ranks == sorted(ranks, reverse=True) and ranks[0] == 1.0
    climbing = next(g for g in out["groups"] if g["label"] == "Climbing")
    assert climbing["key"] == "tgchat_0" and climbing["title"] == "Climbing"
    assert set(climbing["leads"]) <= {n["id"] for n in out["nodes"][:4]}       # every circle at the first level
    assert sorted(climbing["members"]) == ["a1", "a2", "a3"]
    small = gr.handle("network", {"limit": "20"})
    assert [n["id"] for n in small["nodes"]] == [n["id"] for n in out["nodes"][:20]]   # the same order, cut


def test_a_circle_lists_the_newest_meetings_two_of_its_people_took_part_in():
    cx = _cx(groups=[("Climbing", ["a1", "a2", "a3"])],
             meetings=[("Crag day", ["a1", "a2"], []), ("One climber", ["a3"], []), ("Again", ["a2", "a3"], [])])
    climbing = _graphs(NW.PersonGraph(), cx).handle("network", {})["groups"][0]
    assert [(m["title"], m["link"]) for m in climbing["meetings"]] == [("Again", "suslik://meeting/rec2"),
                                                                       ("Crag day", "suslik://meeting/rec0")]
