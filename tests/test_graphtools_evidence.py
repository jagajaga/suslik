# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools evidence.py and its use in the Graphs views: what actually ties two people.

Pinned here is what the owner must be able to trust (2026-11-19, "How you know Dana Whitfield" offered
Robin Quill, a novelist only named in one meeting's summary, as a mutual contact): a person merely
named together with someone is never a mutual contact, an introducer, a circle member or a link in a
chain; every tie says what it rests on, strong or weak; the owner is never his own tie."""
from __future__ import annotations

from collections import Counter

import evidence as EV
import graphs_api as GA
import network as NW
from test_graphtools_graphs_api import _AnyLink, _cx, _edges_ok, _graphs
from test_graphtools_network import ANNA, BORIS, OWNER, VERA

DANA, ROBIN, MARCO = "p_dana", "p_robin", "p_marco"


def _dana():
    """The live case, reduced: the owner and Marco talk (a direct chat); Dana is only talked about —
    in Marco's chat, and in a meeting (with Robin named too) that neither Dana nor Robin attended."""
    g = NW.PersonGraph()
    g.add(OWNER.id, DANA, 6, NW.FACT, "meetings", count=6)
    g.add(OWNER.id, MARCO, 50, NW.FACT, f"tg_{MARCO}", count=50)
    g.add(MARCO, DANA, 4, NW.FACT, f"tg_{MARCO}", count=4)
    g.add(MARCO, DANA, 1, NW.MENTION, f"tg_{MARCO}")
    g.add_group([OWNER.id, DANA, ROBIN], NW.MEETING, "meetings")
    cx = _cx(meetings=[("Dinner with founders", [MARCO], [DANA, ROBIN])], dms=[MARCO])
    return g, cx


def _dana_graphs():
    g, cx = _dana()
    gr = _graphs(g, cx)
    gr.eng.people = _AnyLink()
    return gr


def test_named_together_is_not_a_mutual_contact():
    out = _dana_graphs().handle("path", {"to": DANA})
    s = out["summary"]
    assert s["mutual"] == [] and s["mutualTotal"] == 0
    assert ROBIN not in {n["id"] for n in out["nodes"]}
    assert not s["direct"]                                # nothing strong ties him to Dana
    also = {m["id"]: m for m in s["alsoMentioned"]}
    assert ROBIN in also and MARCO in also
    assert [e["kind"] for e in also[ROBIN]["evidence"]] == ["meeting"]
    assert all(e["strength"] == "weak" for m in s["alsoMentioned"] for e in m["evidence"])


def test_the_only_direct_tie_to_someone_only_talked_about_is_weak_and_says_where():
    out = _dana_graphs().handle("path", {"to": DANA})
    edge = next(e for e in out["edges"] if {e["source"], e["target"]} == {OWNER.id, DANA})
    assert edge["strength"] == "weak"
    kinds = [e["kind"] for e in edge["evidence"]]
    assert "meeting" in kinds and "fact" in kinds and "attended" not in kinds
    meeting = next(e for e in edge["evidence"] if e["kind"] == "meeting")
    assert meeting["items"][0] == {"id": "rec0", "title": "Dinner with founders", "date": "2026-11-01",
                                   "link": "suslik://meeting/rec0"}


def test_every_edge_carries_its_evidence_and_strength():
    cx = _cx(groups=[("Climbing", [ANNA.id, BORIS.id]), ("Chess", [VERA.id, BORIS.id])],
             meetings=[("Lunch", [ANNA.id], [VERA.id])], dms=[ANNA.id])
    gr = _graphs(NW.PersonGraph(), cx)
    for view, q in (("path", {"to": VERA.id}), ("path", {"to": VERA.id, "from": ANNA.id}), ("person", {"id": BORIS.id})):
        out = gr.handle(view, q)
        _edges_ok(out)
        assert out["edges"], view
        for e in out["edges"]:
            assert e["strength"] in ("strong", "weak") and e["evidence"], (view, e)
            assert all(x["strength"] in ("strong", "weak") and x["kind"] for x in e["evidence"])


def test_the_ladder():
    cx = _cx(groups=[("Small", [ANNA.id, BORIS.id])], meetings=[("Sync", [ANNA.id, VERA.id], [BORIS.id])], dms=[ANNA.id])
    assert [e["kind"] for e in cx.strong(OWNER.id, ANNA.id)] == ["dm", "group", "attended"]
    assert [e["kind"] for e in cx.strong(ANNA.id, BORIS.id)] == ["group"]
    assert [e["kind"] for e in cx.strong(ANNA.id, VERA.id)] == ["attended"]
    assert cx.strong(VERA.id, BORIS.id) == []                       # Boris was only named in Sync
    assert [e["kind"] for e in cx.weak(VERA.id, BORIS.id)] == ["meeting"]
    assert cx.strong(OWNER.id, OWNER.id) == [] and cx.score(ANNA.id, BORIS.id) > 0 == cx.score(VERA.id, BORIS.id)
    # a group of more than SMALL_GROUP members is an audience, not a circle
    big = _cx(groups=[("Audience", [ANNA.id, BORIS.id])])
    big.groups["tgchat_0"].size = EV.SMALL_GROUP + 1
    big = EV.Contexts(OWNER.id, {}, big.groups, {}, {})
    assert big.strong(ANNA.id, BORIS.id) == [] and BORIS.id not in big.neighbours(ANNA.id)


def test_a_dm_ties_only_the_owner():
    cx = _cx(dms=[ANNA.id, BORIS.id])
    assert cx.neighbours(ANNA.id) == {OWNER.id}
    assert cx.strong(ANNA.id, BORIS.id) == []
    assert cx.neighbours(OWNER.id) == {ANNA.id, BORIS.id}


def test_meeting_people_reads_speakers_and_invitees():
    head = ("Meeting recorded by Alex Example on 2026-11-17 at 19:05: Meeting 1.\n"
            "Calendar event: Alex / Priya: meeting 1; invited: Mail, Ivan Petrov.\n"
            "Speakers: Alex, Speaker 2 (not yet identified), Иван Петров. Alex Example is the owner who recorded it.\n")
    assert EV.meeting_people(head) == ["Alex", "Иван Петров", "Mail", "Ivan Petrov"]
    assert EV.meeting_people("Speakers: Alex. Alex Example is the owner who recorded it.") == ["Alex"]
    assert EV.meeting_people("Speakers: Speaker 1 (not yet identified), Speaker 2 (not yet identified).") == []
    assert EV.meeting_people("Summary: Dana Whitfield was mentioned.") == []


def test_topics_merge_across_languages_and_spellings():
    names = ["project a"] * 3 + ["проект а"] * 2 + ["Бирыгин", "Birigin", "Бирьгин", "Item One", "Item Two"]
    vec = {"project a": [1.0, 0.1, 0.0], "проект а": [0.98, 0.15, 0.0],
           "Item One": [0.0, 1.0, 0.0], "Item Two": [0.0, 0.0, 1.0]}
    m = EV.merge_topics(names, vec)
    assert m["проект а"] == "project a"
    assert m["Birigin"] == m["Бирьгин"] == m["Бирыгин"]
    assert m["Item One"] == "Item One" and m["Item Two"] == "Item Two"
    assert EV.fold("Бирыгин") == EV.fold("Birygin") == "birygin"           # anyascii, no table of ours


def test_topics_merge_across_scripts_only_when_the_names_are_near_identical():
    """voyage-4-nano puts different people with one first name at 0.92-0.97 (measured on the owner's
    graph); translations sit at 0.97 and above."""
    import math
    def at(cos, pad=()):           # a unit vector at this cosine from [*pad, 1, 0]
        return [*pad, cos, math.sqrt(1 - cos * cos)]
    names = ["Денис Иванов", "Denis Petrov", "Париж", "Paris"]
    m = EV.merge_topics(names, {"Денис Иванов": [1.0, 0.0, 0.0, 0.0], "Denis Petrov": at(0.967, ()) + [0.0, 0.0],
                                "Париж": [0.0, 0.0, 1.0, 0.0], "Paris": at(0.982, (0.0, 0.0))})
    assert m["Denis Petrov"] == "Denis Petrov" and m["Денис Иванов"] == "Денис Иванов"
    assert m["Париж"] == m["Paris"]


def _m(i, att=(), topics=()):
    return EV.Meeting(f"m:{i}", f"meeting {i}", f"2026-{10 + i // 28:02d}-{i % 28 + 1:02d}", "10:00", None, set(att), set(), list(topics))


def test_storylines_keep_stories_apart_and_ignore_who_is_at_everything():
    ms = []
    for i in range(6):                                 # project alpha, with Morgan; Taylor at everything
        ms.append(_m(i, ["morgan", "taylor"], ["project alpha", "item one"]))
    for i in range(6, 12):                             # project beta, with Andrey
        ms.append(_m(i, ["andrey", "taylor"], ["project beta", "item two"]))
    for i in range(12, 32):                            # one-offs, with Taylor; Sam (an assistant) at ten of them
        ms.append(_m(i, ["taylor", f"x{i}"] + (["sam"] if i < 22 else []), [f"topic {i}"]))
    ts = EV.threads(ms)
    sets = sorted(sorted(m.id for m in t) for t in ts)
    assert not any(f"m:{i}" in s for s in sets for i in range(12, 32))   # nothing ties the one-offs
    assert sorted(f"m:{i}" for i in range(6)) in sets and sorted(f"m:{i}" for i in range(6, 12)) in sets
    assert all(len(t) <= 6 for t in ts)
    df = Counter()
    for m in ms:
        df.update({("p", p) for p in m.attendees} | {("t", t) for t in m.topics})
    title, topics, people = EV.thread_title(ms[:6], lambda x: x, lambda p: p.title(), df, len(ms))
    assert title.startswith("Project alpha") or title.startswith("Item one")
    assert "Taylor" not in title and people[0][0] in ("morgan", "taylor")


def test_meetings_answer_has_storylines_with_links(monkeypatch):
    cx = EV.Contexts(OWNER.id, {}, {}, {m.id: m for m in [
        EV.Meeting("m:a", "Meeting 1 with Morgan", "2026-11-01", "10:00", "rec-a", {"morgan"}, set(), ["project alpha"]),
        EV.Meeting("m:b", "Meeting 2", "2026-11-05", "11:00", "rec-b", {"morgan"}, set(), ["project alpha"]),
        EV.Meeting("m:c", "Dentist", "2026-11-06", "09:00", None, set(), set(), ["teeth"])]}, {})
    gr = _graphs(NW.PersonGraph(), cx)
    threads, loose = gr._threads(GA.datetime(2026, 10, 1, tzinfo=GA.timezone.utc))
    assert [m["id"] for m in threads[0]["meetings"]] == ["m:a", "m:b"]
    assert threads[0]["meetings"][0]["link"] == "suslik://meeting/rec-a" and threads[0]["people"][0]["id"] == "morgan"
    assert [m["id"] for m in loose] == ["m:c"] and "link" not in loose[0]


def test_org_names():
    assert EV.org_name("northwind.io") == "Northwind"
    assert EV.org_name("lab.ntu.example") == "NTU"
    assert EV.org_name("lumen.ai") == "Lumen"
    assert EV.org_name("team.northwind.co.uk") == "Northwind"


def test_an_organisation_is_a_domain_whose_people_know_each_other():
    tied = {"a": {"b", "c"}, "b": {"a", "c"}, "c": {"a", "b"}, "x": set(), "y": set(), "z": {"x"}}
    assert EV.org_cohesion({"a", "b", "c"}, tied.get) == 1.0                 # a workplace
    assert EV.org_cohesion({"x", "y", "z"}, tied.get) < EV.ORG_COHESION       # a webmail: strangers


def test_an_organisation_is_a_circle_but_working_there_makes_nobody_a_bridge():
    cx = _cx(groups=[("Climbing", ["a1", "a2", "a3"])], dms=["a1", "a2", "a3", "w1", "w2"])
    cx = EV.Contexts(OWNER.id, cx.own, cx.groups, {}, {"lab.io": EV.Org("lab.io", "Lab", {"a1", "w1", "w2"})})
    out = _graphs(NW.PersonGraph(), cx).handle("network", {})
    assert sorted((g["label"], g["kind"]) for g in out["groups"]) == [("Climbing", "group"), ("Lab", "org")]
    a1 = next(n for n in out["nodes"] if n["id"] == "a1")
    climbing = next(g["id"] for g in out["groups"] if g["label"] == "Climbing")
    assert a1["meta"]["circles"][0] == climbing and len(a1["meta"]["circles"]) == 2
    assert "bridge" not in a1.get("flags", []) and out["bridges"] == []


def test_two_episodes_of_one_recording_are_one_meeting():
    ms = {f"m:{i}": EV.Meeting(f"m:{i}", "Meeting 1", "2026-11-16", "23:57", "rec-1", {ANNA.id}, set(), []) for i in range(2)}
    cx = EV.Contexts(OWNER.id, {}, {}, ms, {})
    ev = cx.strong(OWNER.id, ANNA.id)[0]
    assert ev["kind"] == "attended" and ev["count"] == 1 and [i["id"] for i in ev["items"]] == ["rec-1"]


def test_a_recurring_calendar_event_names_its_series():
    ms = [EV.Meeting(f"m:{i}", f"weekly {i}", f"2026-11-0{i + 1}", "18:00", None, {"p_a", "p_b"}, set(), ["instagram"] if i == 0 else ["sales"],
                     "Weekly Team <-> Sales Meeting" if i < 3 else "") for i in range(4)]
    title, _, _ = EV.thread_title(ms, lambda x: x, lambda p: p, Counter(), 40)
    assert title == "Weekly Team <-> Sales Meeting"
    ms[1].event = ms[2].event = ""
    assert EV.thread_title(ms, lambda x: x, lambda p: p, Counter(), 40)[0] != "Weekly Team <-> Sales Meeting"


def test_event_titles_lose_their_tails_and_a_common_subject_names_a_mixed_series():
    assert EV.clean_event("Build a Birdhouse Workshop 🚀 | Partiful") == "Build a Birdhouse Workshop"
    assert EV.clean_event("Alex (Northwind) <> Maya (Kestrel) [GMeet]") == "Alex (Northwind) <> Maya (Kestrel)"
    ms = [EV.Meeting(f"m:{i}", "x", f"2026-11-0{i + 1}", "", None, {"p_a"}, set(), ["Northwind"] + (["Instagram"] if i < 2 else []))
          for i in range(5)]
    df = Counter({("t", "Northwind"): 30, ("t", "Instagram"): 2})
    assert EV.thread_title(ms, lambda x: x, lambda p: p, df, 40)[0].startswith("Northwind")


def test_whatsapp_group_notes_say_who_wrote_and_what_the_group_is_called(tmp_path):
    d = tmp_path / "WhatsApp" / "Meeting_in_Ghent"
    d.mkdir(parents=True)
    (d / "Meeting_in_Ghent.md").write_text(
        '---\ntags: [whatsapp]\naliases: ["Meeting in Ghent"]\nchat_id: 120363000000000001\n---\n\n# Meeting in Ghent\n\n'
        "> WhatsApp · group · 3 messages · oldest first\n\n**2025-06-16 19:52 · Alex Example**  \nhi\n\n"
        "**2025-06-16 19:53 · Anna**  \nhello\n\n**2025-06-16 19:54 · +44 7700 900123**  \nyo\n")
    p = tmp_path / "WhatsApp" / "Anna" 
    p.mkdir()
    (p / "Anna.md").write_text("---\nchat_id: 447700900123\n---\n\n> WhatsApp · private · 1 messages\n\n**2025-06-16 19:52 · Anna**  \nhi\n")
    s = GA.TelegramSenders(str(tmp_path), "WhatsApp")
    assert s.all() == {"120363000000000001": {"Alex Example", "Anna", "+44 7700 900123"}}
    assert s.titles["120363000000000001"] == "Meeting in Ghent"
    assert GA.TelegramSenders(str(tmp_path)).all() == {}       # not Telegram's


def test_a_whatsapp_chat_is_a_direct_chat_too():
    cx = EV.Contexts(OWNER.id, {ANNA.id: [EV.Own("wa_447700900123", "dm", 3, "2025-06-01", "2025-06-16", "https://wa.me/447700900123")]},
                     {}, {}, {}, {ANNA.id: "Anna"})
    e = cx.strong(OWNER.id, ANNA.id)[0]
    assert e["kind"] == "dm" and e["title"] == "Anna (WhatsApp)" and e["link"] == "https://wa.me/447700900123"
