# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools graphs_api: the JSON the Suslik apps' Graphs section draws (gateway /api/v1/graphs/*).

Pinned here is what the owner must see, not the maths: never himself or the assistant as somebody's
contact, at most MAX_NODES dots whatever the app asks, every edge between dots that are there, a
person link the app can open, a source that stopped importing reported as stale (and not turned into
"everyone in it faded"), and junk people named for what they are. The queries ran on the production
graph (the measured latencies are in suslik/src/graphs.js)."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import pytest

import evidence as EV
import graphs_api as GA
import network as NW
from test_graphtools_network import ANNA, BORIS, BOT, OWNER, PEOPLE, VERA, _P, _Link, _engine, _two_cliques


class _AnyLink(_Link):
    """Every id is a person (the big generated graphs have no registry)."""

    def resolve(self, q):
        from people_link import Resolution
        return Resolution(person=PEOPLE.get(q) or _P(q, q))

    def person(self, pid):
        return PEOPLE.get(pid) or _P(pid, pid)


def _with_owner(g):
    for n in list(g.nodes):
        g.add(n, OWNER.id, 1, NW.MENTION, "tg_x")
        g.add(n, BOT.id, 1, NW.FACT, "tg_bot")
    return g


def _graphs(g, cx=None, **kw):
    """Graphs over person graph g; `cx` is who actually shares a chat, a small group or a meeting
    (evidence.Contexts; none: nobody does)."""
    cx = cx if cx is not None else EV.Contexts(OWNER.id)
    return GA.Graphs(_engine(g, {}, **kw), vault_dir=None, contexts=lambda: cx)


def _cx(groups=(), meetings=(), dms=(), owner=OWNER.id):
    """Contexts from small tuples: groups (title, [members]), meetings (title, [attendees], [named]), dms [pid]."""
    gs = {f"tgchat_{i}": EV.Group(f"tgchat_{i}", t, set(ms) | {owner}, len(ms) + 1, "2026-01-01", "2026-11-01")
          for i, (t, ms) in enumerate(groups)}
    mts = {f"m:{i}": EV.Meeting(f"m:{i}", t, f"2026-11-{i + 1:02d}", "10:00", f"rec{i}", set(att), set(named), [])
           for i, (t, att, named) in enumerate(meetings)}
    own = {p: [EV.Own(f"tg_{p}", "dm", 5, "2026-01-01", "2026-11-01")] for p in dms}
    return EV.Contexts(owner, own, gs, mts, {})


def _edges_ok(out):
    ids = {n["id"] for n in out["nodes"]}
    assert all(e["source"] in ids and e["target"] in ids and e["source"] != e["target"] for e in out["edges"])


# ── network: his circles are the places he is in ────────────────────────────────────────────────

def _two_groups():
    return _cx(groups=[("Climbing", ["a1", "a2", "a3", "a4"]), ("Lab", ["b1", "b2", "b3", "b4", "a1"])])


def test_network_circles_are_his_groups_named_after_them_and_never_show_the_owner_or_the_assistant():
    cx = _two_groups()
    cx.groups["tgchat_0"].members.add(BOT.id)
    out = _graphs(_with_owner(_two_cliques()), cx).handle("network", {})
    assert out["layout"] == "contexts"
    ids = {n["id"] for n in out["nodes"]}
    assert ids == {"a1", "a2", "a3", "a4", "b1", "b2", "b3", "b4"}
    assert not {OWNER.id, BOT.id} & ids
    assert sorted(g["label"] for g in out["groups"]) == ["Climbing", "Lab"]
    assert all(g["kind"] == "group" and g["evidence"][0]["strength"] == "strong" for g in out["groups"])
    colour = {n["id"]: n["group"] for n in out["nodes"]}
    assert colour["a2"] != colour["b2"] and colour["a2"] >= 0
    # lines only where two people actually share a small group (here: each group is a clique)
    assert out["edges"] and all(e["strength"] == "strong" and e["kinds"] == ["group"] for e in out["edges"])
    _edges_ok(out)
    pairs = {frozenset((e["source"], e["target"])) for e in out["edges"]}
    assert frozenset(("a2", "b2")) not in pairs and frozenset(("a2", "b1")) not in pairs


def test_someone_in_two_circles_is_a_bridge_and_says_why_they_are_in_each():
    out = _graphs(_with_owner(_two_cliques()), _two_groups()).handle("network", {})
    a1 = next(n for n in out["nodes"] if n["id"] == "a1")
    assert "bridge" in a1["flags"] and len(a1["meta"]["circles"]) == 2
    assert sorted(e["title"] for e in a1["evidence"]) == ["Climbing", "Lab"]
    assert out["bridges"][0]["id"] == "a1"


def _chat_note(vault, uid, lines, kind="private"):
    d = vault / "Telegram" / f"chat{uid}"
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(f"**2026-0{1 + i % 8}-1{i % 9} 10:00 · {who}**  \n{text}\n\n" for i, (who, text) in enumerate(lines))
    (d / f"chat{uid}.md").write_text(f"---\nchat_id: {uid}\n---\n\n# chat\n\n> Telegram · {kind} · {len(lines)} messages\n\n" + body)


def test_a_big_group_or_a_bot_is_no_circle(tmp_path, monkeypatch):
    """A bot is told by its chat (the owner talks to it in commands), a service by never being
    answered: not by words in their names ("Tennis bot", "Backup" are just names here)."""
    monkeypatch.setattr(GA, "_owner_name", lambda: "Alex Example")
    _chat_note(tmp_path, 91, [("Alex Example", "/start"), ("Tennis", "Courts free at 9"), ("Alex Example", "/book 9")])
    _chat_note(tmp_path, 92, [("Backup", f"Backup {i} done") for i in range(GA.JUNK_ONE_WAY)])
    PEOPLE["t1"], PEOPLE["t2"] = _P("t1", "Tennis", tg=["91"]), _P("t2", "Backup", tg=["92"])
    try:
        big = [f"x{i}" for i in range(30)]
        cx = _cx(groups=[("Audience", big), ("Two", ["t1", "t2"])])
        cx.groups["tgchat_0"].size = 31
        gr = GA.Graphs(_engine(NW.PersonGraph(), {}), vault_dir=str(tmp_path), contexts=lambda: cx)
        assert gr.junk_of("t1").startswith("a bot") and gr.junk_of("t2").startswith("a service")
        out = gr.handle("network", {})
        assert out["groups"] == [] and out["nodes"] == []
    finally:
        PEOPLE.pop("t1"), PEOPLE.pop("t2")


def test_what_a_chat_says_about_its_other_side():
    assert GA.chat_junk_reason({"kind": "channel", "talk": {}}) == "a channel, not a person"
    assert GA.chat_junk_reason({"kind": "private", "talk": {"owner": 4, "other": 9, "commands": 1}}).startswith("a bot")
    assert GA.chat_junk_reason({"kind": "private", "talk": {"owner": 0, "other": 25, "commands": 0}}).startswith("a service")
    # a person: the owner writes to them, in words; someone who wrote a little and got no answer yet
    assert GA.chat_junk_reason({"kind": "private", "talk": {"owner": 40, "other": 50, "commands": 0}}) is None
    assert GA.chat_junk_reason({"kind": "private", "talk": {"owner": 0, "other": 3, "commands": 0}}) is None
    assert GA.chat_junk_reason(None) is None


def test_no_app_can_ask_for_more_than_max_nodes():
    g = NW.PersonGraph()
    groups = []
    for c in range(12):                                # 12 groups of 15: 180 people
        members = [f"c{c:02d}m{i}" for i in range(15)]
        groups.append((f"g{c}", members + ([f"c{c - 1:02d}m0"] if c else [])))
        for i, x in enumerate(members):
            for y in members[i + 1:]:
                g.add(x, y, 1, NW.FACT)
    gr = _graphs(g, _cx(groups=groups))
    gr.eng.people = _AnyLink()
    for view, q in (("network", {"limit": "500"}), ("person", {"id": "c00m0", "limit": "9999"}),
                    ("path", {"to": "c00m1", "from": "c11m1", "limit": "1000"})):
        out = gr.handle(view, q)
        most = GA.MAX_CIRCLE_NODES if view == "network" else GA.MAX_NODES
        assert 2 <= len(out["nodes"]) <= most, view
        assert len(out["edges"]) <= (GA.CIRCLE_EDGES_PER_PERSON * most if view == "network" else GA.MAX_EDGES)
        _edges_ok(out)
    out = gr.handle("network", {})                      # an app that does not ask gets what it always got
    assert len(out["nodes"]) == GA.DEFAULT_NODES and len(out["edges"]) <= GA.MAX_EDGES
    assert GA.clamp("abc", 60, 10, 80) == 60 and GA.clamp("-5", 60, 10, 80) == 10


def test_people_link_to_their_person_screen():
    cx = _cx(groups=[("Lab", ["p_0123456789", "p_abcdef0123", "p_fedcba9876"])])
    out = _graphs(NW.PersonGraph(), cx).handle("network", {})
    assert {n["link"] for n in out["nodes"]} == {f"suslik://person/{p}" for p in
                                                 ("p_0123456789", "p_abcdef0123", "p_fedcba9876")}
    assert GA.person_link("tg:123") is None and GA.person_link(None) is None


# ── person and path ─────────────────────────────────────────────────────────────────────────────

def test_person_view_puts_them_in_the_middle_with_their_strongest_ties_first():
    cx = _cx(groups=[("Small", [ANNA.id, "p0"]), ("Bigger", [ANNA.id, "p0", "p1", "p2", "p3", "p4"])],
             meetings=[("Sync", [ANNA.id, "p0"], [])])
    out = _graphs(NW.PersonGraph(), cx).handle("person", {"id": "Anna", "limit": "5"})
    assert out["view"] == "person" and out["subject"]["id"] == ANNA.id
    assert out["nodes"][0]["id"] == ANNA.id and out["nodes"][0]["focus"] and out["nodes"][0]["pin"] == [0.0, 0.0]
    assert out["nodes"][1]["id"] == "p0" and len(out["nodes"]) == 5
    edge = next(e for e in out["edges"] if {e["source"], e["target"]} == {ANNA.id, "p0"})
    assert edge["strength"] == "strong" and {e["kind"] for e in edge["evidence"]} == {"group", "attended"}


def test_person_unknown_is_404_and_tied_only_to_the_owner_falls_back_to_the_path():
    g = NW.PersonGraph()
    g.add(VERA.id, OWNER.id, 3, NW.FACT, "tg_1")
    gr = _graphs(g, _cx(dms=[VERA.id]))
    with pytest.raises(GA.ApiError) as e:
        gr.handle("person", {"id": "Nobody"})
    assert e.value.status == 404
    out = gr.handle("person", {"id": "Vera"})
    assert out["view"] == "path" and out["note"]
    assert out["summary"]["direct"] and out["summary"]["directEvidence"][0]["kind"] == "dm"
    with pytest.raises(GA.ApiError) as e:
        gr.handle("person", {})
    assert e.value.status == 400


def test_path_shows_mutual_contacts_but_never_the_owner_or_the_assistant():
    g = NW.PersonGraph()
    cx = _cx(groups=[("Climbing", [ANNA.id, BORIS.id, BOT.id]), ("Chess", [VERA.id, BORIS.id, BOT.id])])
    out = _graphs(g, cx).handle("path", {"to": "Vera", "from": "Anna"})
    assert out["summary"]["mutual"] == [BORIS.id]
    ids = {n["id"] for n in out["nodes"]}
    assert BORIS.id in ids and OWNER.id not in ids and BOT.id not in ids
    assert any("group «Climbing»" in (e.get("detail") or "") for e in out["edges"])
    _edges_ok(out)


def test_path_from_the_owner_is_you_and_falls_back_to_a_chain_of_strong_ties():
    cx = _cx(groups=[("g1", [ANNA.id, BORIS.id]), ("g2", [BORIS.id, "p_carl"]), ("g3", ["p_carl", VERA.id])])
    out = _graphs(NW.PersonGraph(), cx).handle("path", {"to": VERA.id, "from": ANNA.id})
    assert out["summary"]["chain"] == [ANNA.id, BORIS.id, "p_carl", VERA.id]
    out = _graphs(NW.PersonGraph(), cx).handle("path", {"to": VERA.id})
    assert out["nodes"][0]["kind"] == "you" and out["source"]["you"]
    assert out["summary"]["direct"]                   # he is in g3 with her
    with pytest.raises(GA.ApiError) as e:
        _graphs(NW.PersonGraph(), cx).handle("path", {"to": OWNER.id})
    assert e.value.status == 400


def test_unknown_view_and_issue_kind_are_refused():
    gr = _graphs(NW.PersonGraph())
    with pytest.raises(GA.ApiError) as e:
        gr.handle("everything", {})
    assert e.value.status == 404 and "network" in e.value.extra["views"]
    with pytest.raises(GA.ApiError) as e:
        gr.issues("junk_person,nonsense")
    assert e.value.status == 400


# ── pulse ───────────────────────────────────────────────────────────────────────────────────────

def _days(start: date, n: int, step: int = 1):
    return [(start + timedelta(days=i * step)).isoformat() + "T10:00:00Z" for i in range(n)]


def test_pulse_judges_each_source_up_to_its_own_newest_data():
    """Telegram stopped importing on Oct 31 (its newest data); Anna wrote every few days until then.
    She must NOT be reported fading because Telegram went quiet; Boris, who stopped in June, must."""
    today = date(2026, 11, 19)
    eps = [{"g": "tg_1", "v": d} for d in _days(date(2026, 3, 1), 81, 3)]           # Anna until Oct 31
    eps += [{"g": "tg_2", "v": d} for d in _days(date(2026, 1, 5), 40, 4)]          # Boris until Jun 10
    eps += [{"g": "gmail_v", "v": d} for d in _days(date(2026, 10, 1), 20, 2)]      # Vera: new, by email
    owners = {"tg_1": ANNA.id, "tg_2": BORIS.id, "gmail_v": VERA.id}
    marks = {"telegram": "2026-10-31T12:00:00Z", "email": "2026-11-18T07:00:00Z"}
    names = {ANNA.id: "Anna", BORIS.id: "Boris", VERA.id: "Vera"}.get
    out = GA.pulse_from(eps, [], owners, marks, set(), names, today, 12, 10)
    assert [x["id"] for x in out["fading"]] == [BORIS.id]
    assert [x["id"] for x in out["rising"]] == [VERA.id]
    assert ANNA.id in [x["id"] for x in out["lately"]]
    assert out["months"][-1] == "2026-11" and len(out["months"]) == 12
    anna = next(x for x in out["top"] if x["id"] == ANNA.id)
    assert anna["sources"] == {"telegram": 81} and anna["last"] == "2026-10-27"


def test_pulse_leaves_out_the_owner_and_counts_meetings():
    today = date(2026, 11, 19)
    mts = [{"p": ANNA.id, "v": d} for d in _days(date(2026, 10, 1), 6, 7)] + [{"p": OWNER.id, "v": "2026-11-01"}]
    out = GA.pulse_from([], mts, {}, {"meetings": "2026-11-17"}, {OWNER.id}, lambda p: p, today, 6, 10)
    assert [x["id"] for x in out["top"]] == [ANNA.id]
    assert out["top"][0]["sources"] == {"meetings": 6}


# ── health ──────────────────────────────────────────────────────────────────────────────────────

def test_health_calls_a_source_stale_when_imports_run_but_bring_nothing_new():
    now = datetime(2026, 11, 19, 6, 0, tzinfo=timezone.utc)
    rows = [
        {"g": "tg_1", "c": 10, "newest": "2026-11-11T07:50:00Z", "written": "2026-11-19T05:13:00Z"},  # runs, nothing new
        {"g": "gmail_a", "c": 5, "newest": "2026-11-18T07:00:00Z", "written": "2026-11-18T12:00:00Z"},
        {"g": "meetings", "c": 3, "newest": "2026-11-14T19:00:00Z", "written": "2026-11-19T01:00:00Z"},
        {"g": "location", "c": 2, "newest": "2026-06-27T12:00:00Z", "written": "2026-07-11T14:00:00Z"},
        {"g": "tg_bot", "c": 4, "newest": "2026-11-01T00:00:00Z", "written": "2026-11-01T00:00:00Z"},
        {"g": "default", "c": 6, "newest": "2026-11-17T19:00:00Z", "written": "2026-11-17T19:00:00Z"},
    ]
    recent = [{"g": "gmail_a", "at": "2026-11-18T12:00:00Z"}, {"g": "meetings", "at": "2026-11-19T01:00:00Z"}]
    h = GA.health_from(rows, recent, {"tg_bot"}, now, {"facts": 1}, {"future": 2}, None, None,
                       modules={"telegram", "gmail", "meetings"})
    st = {s["id"]: s["status"] for s in h["sources"]}
    # the assistant's chat is a Telegram chat: imported daily, so it can fall behind too
    assert st == {"telegram": "stale", "email": "ok", "meetings": "ok", "assistant": "stale",
                  "location": "manual", "other": "manual"}
    tg = next(s for s in h["sources"] if s["id"] == "telegram")
    assert tg["dataAgeDays"] == pytest.approx(7.9, abs=0.1) and tg["written7d"] == 0
    w = next(w for w in h["warnings"] if w["source"] == "telegram")
    # the dates go next to the sentence, as epochs, never inside it
    assert "2026" not in w["text"] and w["newestAt"] == int(datetime(2026, 11, 11, 7, 50, tzinfo=timezone.utc).timestamp())
    issues = GA.stale_issues(h)
    assert [i["id"] for i in issues] == ["stale_source:telegram", "stale_source:assistant"]
    assert issues[0]["severity"] == "high"
    ask = next(a for a in issues[0]["actions"] if a["kind"] == "ask")["prompt"]
    assert "nothing new from Telegram chats for 7 days" in ask and "2026" not in ask
    assert issues[0]["subject"]["newestAt"] == GA.epoch("2026-11-11T07:50:00Z")
    assert h["totals"]["episodes"] == 30 and h["dates"] == {"future": 2}


OLD_SOURCE_FIELDS = {"id", "label", "namespaces", "episodes", "newest", "lastWrite", "ageDays", "dataAgeDays",
                     "expectEveryDays", "written24h", "written7d", "status"}


def _described() -> list[dict]:
    """The described sources' health entries as graph-tools reads them: written by the registry
    (extension_gen.health_catalog over the checkout's descriptions) into registry.json, then checked on the way in."""
    import os
    import sys
    import tempfile
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    import connectors_registry
    import extension_gen
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "registry.json")
        with open(path, "w") as f:
            json.dump({"v": 2, "health": extension_gen.health_catalog(connectors_registry.catalogue(connectors_registry.Roots()))}, f)
        return GA.described_health(path)


DESCRIBED = _described()


def _catalog_health(**kw):
    now = datetime(2026, 11, 19, 6, 0, tzinfo=timezone.utc)
    rows = [
        {"g": "tg_1", "c": 10, "newest": "2026-11-18T07:50:00Z", "oldest": "2015-03-01T10:00:00Z",
         "written": "2026-11-19T05:13:00Z"},
        {"g": "gmail_a", "c": 5, "newest": "2026-11-18T07:00:00Z", "written": "2026-11-18T12:00:00Z"},
    ]
    args = dict(modules={"telegram", "whatsapp", "gmail", "calendar"}, extra={"garmin"},
                exports={"calendar": {"where": "vault/Calendar", "lastWrite": "2026-11-19T05:00:00Z"}}, described=DESCRIBED)
    args.update(kw)
    return GA.health_from(rows, [], set(), now, {}, {}, None, None, **args)


def test_health_lists_every_source_and_says_plainly_whether_it_is_in_the_graph():
    h = _catalog_health()
    cat = {c["id"]: c for c in h["catalog"]}
    # the modules that are on, plus the extra sources the settings name; meetings is off here
    assert list(cat) == ["telegram", "whatsapp", "gmail", "calendar", "contacts", "garmin"]
    assert {i: c["inGraph"] for i, c in cat.items()} == {
        "telegram": True, "whatsapp": False, "gmail": True, "calendar": False, "contacts": False, "garmin": False}
    assert cat["telegram"]["note"].startswith("In memory: 10 items.")
    assert cat["telegram"]["oldestAt"] == GA.epoch(cat["telegram"]["oldest"]) and cat["telegram"]["oldest"][:10] == "2015-03-01"
    assert cat["whatsapp"]["note"].startswith("Not in memory yet.") and cat["whatsapp"]["status"] == "stale"
    assert cat["calendar"]["note"].startswith("Not kept in memory.") and cat["calendar"]["status"] == "outside"
    assert cat["calendar"]["export"] == {"where": "vault/Calendar", "lastWrite": "2026-11-19T05:00:00Z"}
    warn = [w["text"] for w in h["warnings"] if w["level"] == "warn"]
    assert any(t.startswith("WhatsApp: not in memory yet.") for t in warn)
    assert "Not kept in memory: Google Calendar, Google Contacts, Garmin. Suslik reads them directly." in warn


def test_a_source_that_belongs_in_the_graph_but_is_empty_gets_a_behind_card_and_an_issue():
    h = _catalog_health()
    wa = next(s for s in h["sources"] if s["id"] == "whatsapp")
    assert (wa["status"], wa["episodes"], wa["inGraph"]) == ("stale", 0, False)
    assert OLD_SOURCE_FIELDS <= set(wa)                    # today's apps parse it like any card
    issue = next(i for i in GA.stale_issues(h) if i["id"] == "stale_source:whatsapp")
    assert issue["title"] == "WhatsApp chats: not in memory yet"
    # a module that is off is not expected
    assert "whatsapp" not in {s["id"] for s in _catalog_health(modules={"telegram"})["sources"]}


def test_whatsapp_namespaces_are_their_own_sources_and_old_fields_stay():
    assert GA.source_of("wa_79990001122", set()) == "whatsapp"
    assert GA.source_of("wachat_111-222", set()) == "wagroups"
    assert GA.source_of("tgchat_5", set()) == "groups"
    h = _catalog_health()
    for s in h["sources"]:
        assert OLD_SOURCE_FIELDS <= set(s), s["id"]
        assert {"inGraph", "oldest", "catalog"} <= set(s)
    assert {"view", "generatedAt", "totals", "sources", "dates", "registry", "network", "warnings"} <= set(h)


def test_vault_last_write_finds_the_newest_note(tmp_path):
    import os
    (tmp_path / "Chat" / "2026").mkdir(parents=True)
    old, new, other = tmp_path / "Chat" / "a.md", tmp_path / "Chat" / "2026" / "b.md", tmp_path / "Chat" / "c.json"
    for f, t in ((old, 1_700_000_000), (new, 1_763_500_000), (other, 1_800_000_000)):
        f.write_text("x")
        os.utime(f, (t, t))
    assert GA.vault_last_write(str(tmp_path)) == "2025-11-18T21:06:40Z"
    assert GA.vault_last_write(str(tmp_path / "missing")) == ""


# ── issues: junk names, and naming things from the vault ───────────────────────────────────────

@pytest.mark.parametrize("name", ["На чай?", "someone@example.org", "04.05", "🎉"])
def test_junk_names_are_recognised_by_their_shape(name):
    assert GA.junk_reason(name)


@pytest.mark.parametrize("name", ["Kirill Vetrov", "Мария", "Botvinnik", "Talbot", "Abbott", "Петя Сосед-Пример",
                                  "Weather Bot", "fooCo support"])     # words in a name decide nothing
def test_people_are_not_junk(name):
    assert GA.junk_reason(name) is None


def test_group_titles_come_from_the_vaults_telegram_notes(tmp_path):
    one = tmp_path / "Telegram" / "Climbing"
    one.mkdir(parents=True)
    (one / "Climbing.md").write_text('---\ntags: [telegram]\naliases: ["Climbing club"]\nchat_id: 555\n---\n\n# Climbing\n')
    years = tmp_path / "Telegram" / "Old_friends"
    years.mkdir()
    (years / "Old_friends (2019).md").write_text("---\nchat_id: -100777\n---\n\n# Old friends (2019)\n")
    (years / "Old_friends (2020).md").write_text("---\nchat_id: -100777\n---\n\n# Old friends (2020)\n")
    t = GA.TelegramTitles(str(tmp_path))
    assert t.get("555") == "Climbing club" and t.get("100777") == "Old friends" and t.get("1") is None
    e = _engine(NW.PersonGraph(), {})
    assert GA.place(e, "tgchat_555", t) == {"ns": "tgchat_555", "kind": "group", "name": "Climbing club"}
    assert GA.place(e, "tgchat_9", t)["name"] is None
    assert GA.place_text(GA.place(e, "tgchat_9", t)) == "group 9"


def test_a_recorded_meeting_links_to_its_recording(tmp_path):
    d = tmp_path / "Real Meetings" / "2026-11-17"
    d.mkdir(parents=True)
    (d / "18-05 Weekly.md").write_text("---\nmeeting_id: 20261117-180231-ea35a03b\ndate: 2026-11-17\ntime: 18:05\n---\n\n# Weekly sync\n")
    (d / "16-49 Scope.md").write_text("---\nmeeting_id: 20261118-003045-ff77c26a\ndate: 2026-11-17\ntime: 16:49\n---\n\n# Scope\n")
    gr = GA.Graphs(_engine(NW.PersonGraph(), {}), vault_dir=str(tmp_path))
    assert gr.recording_id("Meeting: Weekly sync (2026-11-17 18:05)") == "20261117-180231-ea35a03b"
    assert gr.recording_id("Meeting: renamed later (2026-11-17 16:49)") == "20261118-003045-ff77c26a"
    assert gr.recording_id("Meeting: nothing (2026-11-18 09:00)") is None
    assert GA.meeting_link("20261117-180231-ea35a03b") == "suslik://meeting/20261117-180231-ea35a03b"


def test_issue_actions_say_whether_the_app_can_do_them():
    rename = GA.act_rename("p_0123456789", "Telegram")
    assert rename["available"] and rename["path"] == "/api/v1/meetings/v1/people/p_0123456789/rename"
    merge = GA.act_merge("p_a", "p_b")
    assert merge["method"] == "POST" and merge["body"] == {"other": "p_b"}
    hide = GA.act_unavailable("hide", "Not a person", "no such state")
    assert hide["available"] is False and hide["why"]
    assert len(GA.act_ask("x" * 1000)["prompt"]) <= 400


def test_a_junk_person_is_marked_not_a_person_in_one_tap_and_every_view_is_rebuilt(monkeypatch):
    q = _P("p_q", "На пиццу?")
    PEOPLE[q.id] = q
    try:
        g = NW.PersonGraph()
        for p in (ANNA.id, BORIS.id, VERA.id):
            g.add(q.id, p, 1, NW.FACT)
        eng = _engine(g, {})
        gone = set()
        eng.people.not_people = lambda: frozenset(gone)
        gr = GA.Graphs(eng)
        [junk] = gr._junk(eng._net)
        fix = next(a for a in junk["actions"] if a["kind"] == "not_person")
        assert fix["available"] and fix["method"] == "POST" and fix["body"] == {"what": "junk"}
        assert fix["path"] == "/api/v1/meetings/v1/people/p_q/not-person"
        assert all(a["kind"] != "hide" for a in junk["actions"])        # no "not possible yet" any more
        built = []
        assert gr._cached("issues", 600, lambda: built.append(1) or "old") == "old"
        assert gr._cached("issues", 600, lambda: built.append(1) or "new") == "old"
        gone.add(q.id)                                                  # the owner tapped it
        assert gr._cached("issues", 600, lambda: built.append(1) or "new") == "new" and len(built) == 2
    finally:
        PEOPLE.pop("p_q")


@pytest.mark.parametrize("why,what", [("a channel, not a person", "channel"),
                                      ("a bot: the owner writes to it in bot commands", "bot"),
                                      ("a service: only they write, the owner never answered", "bot"),
                                      ("Telegram's service account", "bot"), ("named like a question", "junk"),
                                      ("no name, only an email address", "junk")])
def test_the_one_tap_fix_marks_it_as_what_it_looks_like(why, what):
    assert GA.not_person_kind(why) == what


MAPS_ROWS = [{"g": "location", "c": 500, "newest": "2026-06-27T12:00:00Z", "oldest": "2015-01-01T12:00:00Z",
              "written": "2026-07-11T14:00:00Z"}]


def _maps_health(now, **status):
    up = {"lastUpload": {"name": "Timeline.json", "at": "2026-11-16T19:00:00Z", "first": "2026-03-01",
                         "last": "2026-11-16"}, "newestAt": "2026-11-16T18:00:00Z",
          "lastIngest": "2026-11-19T10:00:00Z", "pending": []}
    up.update(status)
    return GA.health_from(MAPS_ROWS, [], set(), now, {}, {}, None, None, modules={"telegram"},
                          exports={"location": GA.upload_export(up)})


def test_location_is_as_new_as_the_last_phone_export_and_says_when_it_reached_the_graph():
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    h = _maps_health(now)
    loc = next(s for s in h["sources"] if s["id"] == "location")
    # the newest data is the export's end, not the first day of the last trip episode
    assert (loc["status"], loc["newest"][:10], loc["lastUpload"][:10]) == ("ok", "2026-11-16", "2026-11-16")
    cat = next(c for c in h["catalog"] if c["id"] == "location")
    assert cat["note"].startswith("In memory: 500 items. Your last export is in memory. ")
    assert "Takeout export" not in cat["note"] and "until the next export" not in cat["note"]
    assert cat["export"]["where"] == "phone export" and cat["status"] == "ok"
    assert not [w for w in h["warnings"] if w["source"] == "location"]
    # months later with no new export it is still fine: no fixed age
    assert next(s for s in _maps_health(now + timedelta(days=200))["sources"] if s["id"] == "location")["status"] == "ok"


def test_location_is_behind_only_while_an_export_waits_more_than_six_hours():
    now = datetime(2026, 11, 16, 22, 0, tzinfo=timezone.utc)
    waiting = dict(pending=[{"name": "Timeline.json", "at": "2026-11-16T19:00:00Z"}], lastIngest=None)
    loc = next(s for s in _maps_health(now, **waiting)["sources"] if s["id"] == "location")
    # not in the graph yet: the card shows what the graph has, and is not behind before 6 h
    assert (loc["status"], loc["newest"][:10], loc["pendingUploads"]) == ("ok", "2026-06-27", 1)
    h = _maps_health(now + timedelta(hours=4), **waiting)
    loc = next(s for s in h["sources"] if s["id"] == "location")
    assert loc["status"] == "stale"
    assert any(w["source"] == "location" and "the last export you sent is not in memory after 6 hours" in w["text"]
               and w["exportAt"]
               for w in h["warnings"])
    cat = next(c for c in h["catalog"] if c["id"] == "location")
    assert "Your last export is waiting to go into memory." in cat["note"]
    issue = next(i for i in GA.stale_issues(h) if i["id"] == "stale_source:location")
    assert issue["title"] == "Location history: an export is waiting to go into memory"
    assert "None" not in issue["detail"]


def test_without_an_upload_status_location_stays_a_manual_source():
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    h = GA.health_from(MAPS_ROWS, [], set(), now, {}, {}, None, None, modules={"telegram"}, exports={})
    assert next(s for s in h["sources"] if s["id"] == "location")["status"] == "manual"


def test_a_source_he_has_not_turned_on_is_never_behind():
    """Telegram's old data in the graph, but its import is off: not stale, no warning, no issue (the apps' Memory badge
    counts only sources he turned on)."""
    now = datetime(2026, 11, 19, 6, 0, tzinfo=timezone.utc)
    rows = [{"g": "tg_1", "c": 10, "newest": "2026-11-01T07:50:00Z", "written": "2026-11-02T05:13:00Z"},
            {"g": "gmail_a", "c": 5, "newest": "2026-11-18T07:00:00Z", "written": "2026-11-18T12:00:00Z"}]
    h = GA.health_from(rows, [], set(), now, {}, {}, None, None, modules={"gmail"})
    st = {s["id"]: s["status"] for s in h["sources"]}
    assert st["telegram"] == "off" and st["email"] == "ok"
    assert not [w for w in h["warnings"] if w["source"] == "telegram"]
    assert not [i for i in GA.stale_issues(h) if i["id"].endswith(":telegram")]
    on = GA.health_from(rows, [], set(), now, {}, {}, None, None, modules={"gmail", "telegram"})
    warn = next(w for w in on["warnings"] if w["source"] == "telegram")
    assert warn["text"] == "Telegram chats: 17 days behind"
    assert (warn["newestAt"], warn["lastImportAt"]) == (GA.epoch("2026-11-01T07:50:00Z"), GA.epoch("2026-11-02T05:13:00Z"))


def test_stray_namespaces_are_health_s_other_and_never_a_known_source():
    rows = [{"g": g} for g in ("wa_1", "wachat_2", "tg_3", "tgchat_4", "gmail_x", "notes_d", "meetings", "location",
                               "assistant_ns", "main", "", "scratch")]
    assert [r["g"] for r in GA.strays_of(rows, {"assistant_ns"}, GA.source_table(DESCRIBED))] == ["main", "", "scratch"]


# ── the connector framework's sources ───────────────────────────────────────────────────────────

def _registry_file(tmp_path, entries):
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(entries))
    return str(p)


def test_connector_namespaces_are_their_own_source_not_strays():
    assert GA.source_of("cx_my_weather", set()) == "connectors"
    assert GA.source_of("cx_garmin", set()) == "connectors"
    assert GA.source_of("scratch_1", set()) == "other"


def test_the_registry_is_read_and_checked(tmp_path):
    path = _registry_file(tmp_path, [
        {"id": "my-weather", "title": "My weather", "namespace": "cx_my_weather"},
        {"id": "garmin", "title": "Garmin", "namespace": "cx_garmin", "source": "garmin"},
        {"id": "Bad Id", "title": "X", "namespace": "cx_x"}, {"id": "ok", "title": "", "namespace": "cx_ok"}, "junk"])
    got = GA.connector_sources(path)
    assert [c["memory_on"] for c in got] == [None, None]          # not said: an older registry
    assert [(c["id"], c["source"], c["label"], c["namespace"]) for c in got] == [
        ("my-weather", "cx-my-weather", "My weather", "cx_my_weather"), ("garmin", "garmin", "Garmin", "cx_garmin")]
    assert GA.connector_sources(str(tmp_path / "none.json")) == []


def test_the_v2_registry_is_read_by_its_connectors_list_and_a_bare_list_is_v1(tmp_path):
    entries = [{"id": "my-weather", "title": "My weather", "namespace": "cx_my_weather"}]
    v2 = GA.connector_sources(_registry_file(tmp_path, {"v": 2, "extensions": [{"id": "graph"}], "connectors": entries}))
    assert [c["id"] for c in v2] == ["my-weather"]
    assert GA.connector_sources(_registry_file(tmp_path, entries)) == v2
    assert GA.connector_sources(_registry_file(tmp_path, {"v": 2, "connectors": {"id": "x"}})) == []


def test_each_connector_is_a_catalog_source_with_its_own_episodes_and_no_warning(tmp_path):
    reg = GA.connector_sources(_registry_file(tmp_path, [
        {"id": "my-weather", "title": "My weather", "namespace": "cx_my_weather"},
        {"id": "oura", "title": "Oura", "namespace": "cx_oura"},
        {"id": "garmin", "title": "Garmin", "namespace": "cx_garmin", "source": "garmin"}]))
    rows = [{"g": "cx_oura", "c": 7, "newest": "2026-11-18T00:00:00Z", "oldest": "2026-11-01T00:00:00Z",
             "written": "2026-11-19T05:00:00Z"},
            {"g": "cx_garmin", "c": 3, "newest": "2026-11-17T00:00:00Z", "oldest": "2026-11-15T00:00:00Z",
             "written": "2026-11-19T05:00:00Z"}]
    h = GA.health_from(
        rows, [], set(), datetime(2026, 11, 19, 6, 0, tzinfo=timezone.utc), {}, {}, None, None,
        modules=set(), extra={"garmin"}, exports={}, connectors=reg, described=DESCRIBED)
    cat = {c["id"]: c for c in h["catalog"]}
    assert cat["cx-oura"]["episodes"] == 7 and cat["cx-oura"]["inGraph"] and cat["cx-oura"]["label"] == "Oura"
    assert cat["cx-oura"]["oldest"].startswith("2026-11-01") and cat["cx-oura"]["status"] == "ok"
    assert cat["cx-my-weather"]["episodes"] == 0 and cat["cx-my-weather"]["status"] == "manual"   # an older registry
    assert cat["garmin"]["episodes"] == 3 and [c["id"] for c in h["catalog"]].count("garmin") == 1
    assert not [w for w in h["warnings"] if w["source"] in ("cx-my-weather", "cx-oura", "garmin")]
    assert {s["id"] for s in h["sources"]} == {"connectors"} and h["sources"][0]["episodes"] == 10


def test_a_connector_fed_but_empty_is_waiting_not_manual(tmp_path):
    reg = GA.connector_sources(_registry_file(tmp_path, [
        {"id": "garmin", "title": "Garmin", "namespace": "cx_garmin", "source": "garmin", "memory_on": True},
        {"id": "oura", "title": "Oura", "namespace": "cx_oura", "memory_on": False}]))
    h = GA.health_from(
        [], [], set(), datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc), {}, {}, None, None,
        modules=set(), extra={"garmin"}, exports={}, connectors=reg, described=DESCRIBED)
    cat = {c["id"]: c for c in h["catalog"]}
    assert (cat["garmin"]["status"], cat["garmin"]["memoryOn"]) == ("waiting", True)
    assert cat["garmin"]["note"].startswith("Not in memory yet: feeding is on.")
    assert (cat["cx-oura"]["status"], cat["cx-oura"]["memoryOn"]) == ("off", False)


# ── the page never waits on a rebuild: stale-while-revalidate, one build per key, warm views ─────────
# Measured live 2026-12-11 (366k facts): a cold network took 20 s (who shares which chat: 14 s re-reading the chat
# notes), issues 15 s, health 4-13 s every minute. A built view is now served at once and rebuilt behind it.

class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _swr(monkeypatch, background=True):
    clock = _Clock()
    monkeypatch.setattr(GA.time, "monotonic", clock)
    gr = _graphs(NW.PersonGraph())
    gr._not_people = lambda: frozenset()
    if background:
        gr._behind = GA.queue.Queue()                  # the worker's queue, drained by hand below
    return gr, clock


def _drain(gr):
    gr._tl.behind = True
    try:
        while not gr._behind.empty():
            key, ttl, build = gr._behind.get_nowait()
            gr._queued.discard(key)
            gr._cached(key, ttl, build)
    finally:
        gr._tl.behind = False


def test_an_expired_view_is_served_at_once_and_rebuilt_behind_it(monkeypatch):
    gr, clock = _swr(monkeypatch)
    built = []
    build = lambda: built.append(1) or f"v{len(built)}"                      # noqa: E731
    assert gr._cached("health", 60, build) == "v1"                             # never built: the caller waits once
    clock.t += 61
    assert gr._cached("health", 60, build) == "v1" and built == [1]            # expired: the old one, no waiting
    assert gr._cached("health", 60, build) == "v1" and gr._behind.qsize() == 1  # queued once, not per request
    _drain(gr)
    assert built == [1, 1] and gr._cached("health", 60, build) == "v2"


def test_without_the_worker_an_expired_view_is_built_by_the_caller(monkeypatch):
    gr, clock = _swr(monkeypatch, background=False)
    n = []
    assert gr._cached("k", 60, lambda: n.append(1) or len(n)) == 1
    clock.t += 61
    assert gr._cached("k", 60, lambda: n.append(1) or len(n)) == 2


def test_concurrent_requests_for_a_cold_view_share_one_build(monkeypatch):
    import threading
    gr = _graphs(NW.PersonGraph())
    gr._not_people = lambda: frozenset()
    started, release, builds = threading.Event(), threading.Event(), []

    def build():
        builds.append(1)
        started.set()
        release.wait(5)
        return "net"
    out = []
    first = threading.Thread(target=lambda: out.append(gr._cached("network", 600, build)))
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=lambda: out.append(gr._cached("network", 600, build)))
    second.start()
    release.set()
    first.join(5)
    second.join(5)
    assert out == ["net", "net"] and builds == [1]


def test_a_failed_build_reaches_every_waiter_and_is_tried_again(monkeypatch):
    gr, _ = _swr(monkeypatch, background=False)

    def boom():
        raise RuntimeError("graph down")
    with pytest.raises(RuntimeError):
        gr._cached("k", 60, boom)
    assert gr._cached("k", 60, lambda: "ok") == "ok" and gr._flights == {}


def test_every_answer_says_when_it_was_built_not_when_it_was_served(monkeypatch):
    gr, clock = _swr(monkeypatch)
    wall = [1_800_000_000.0]
    monkeypatch.setattr(GA.time, "time", lambda: wall[0])
    gr.health = lambda: gr._cached("health", 60, lambda: {"view": "health"})
    first = gr.handle("health", {})
    assert first["builtAt"] == "2027-01-15T08:00:00Z" and "builtAt" not in gr._cache["health"][1]
    clock.t += 30
    wall[0] += 30
    assert gr.handle("health", {})["builtAt"] == "2027-01-15T08:00:00Z"   # still fresh: as old as it is
    clock.t -= 30
    wall[0] -= 30
    clock.t += 600
    wall[0] += 600
    later = gr.handle("health", {})                                           # served stale, 10 minutes old
    assert later["builtAt"] == "2027-01-15T08:00:00Z"
    _drain(gr)
    assert gr.handle("health", {})["builtAt"] == "2027-01-15T08:10:00Z"


def test_nested_values_do_not_make_a_view_look_older(monkeypatch):
    gr, clock = _swr(monkeypatch, background=False)
    gr._cached("history", 3600, lambda: 1)                                  # an hour-long count, built long ago
    clock.t += 1000
    gr._tl.built = None
    gr._cached("health", 60, lambda: gr._cached("history", 3600, lambda: 2))
    assert gr._tl.built == clock.t


def test_the_worker_keeps_the_asked_views_warm_and_rests_when_nobody_looks(monkeypatch):
    gr, clock = _swr(monkeypatch)
    seen = []
    monkeypatch.setattr(GA.Graphs, "_view", lambda self, view, q: seen.append((view, q)) or {})
    gr.handle("network", {"limit": "250"})
    gr.handle("person", {"id": "p_1"})                                       # one person's view is not kept warm
    seen.clear()
    assert gr.warm(idle=3600) == ["network"] and seen == [("network", {"limit": "250"})]
    clock.t += 3601
    seen.clear()
    assert gr.warm(idle=3600) == [] and seen == []


def test_start_background_builds_the_section_s_views_at_start(monkeypatch):
    gr = _graphs(NW.PersonGraph())
    done = __import__("threading").Event()
    seen = []

    def view(self, v, q):
        seen.append(v)
        if len(seen) == len(GA.WARM_VIEWS):
            done.set()
        return {}
    monkeypatch.setattr(GA.Graphs, "_view", view)
    gr.start_background(warm_every=3600)
    assert done.wait(5) and sorted(seen) == sorted(GA.WARM_VIEWS)


def test_health_counts_recent_writes_per_namespace_as_the_rows_did():
    now = datetime(2026, 11, 19, 6, 0, tzinfo=timezone.utc)
    rows = [{"g": "gmail_a", "c": 5, "newest": "2026-11-18T07:00:00Z", "written": "2026-11-18T12:00:00Z"}]
    each = [{"g": "gmail_a", "at": "2026-11-18T12:00:00Z"}, {"g": "gmail_a", "at": "2026-11-13T12:00:00Z"}]
    summed = [{"g": "gmail_a", "n": 2, "n24": 1}]
    a, b = (GA.health_from(rows, r, set(), now, {}, {}, None, None, modules={"gmail"}) for r in (each, summed))
    pick = lambda h: next((s["written7d"], s["written24h"]) for s in h["sources"] if s["id"] == "email")  # noqa: E731
    assert pick(a) == pick(b) == (2, 1)


# ── a read-only copy (graph-tools/sealed_copy.py): its pass id is the epoch; a pass replaces the graph ──────────────
def _copy_graphs(monkeypatch, passes):
    gr, clock = _swr(monkeypatch, background=False)
    gr.epoch = lambda: passes[0]
    return gr, clock


def test_a_value_built_while_a_pass_ran_is_not_kept(monkeypatch):
    """A build that started on the graph before a pass reads that graph: it answers its own caller, never a later one."""
    passes = ["p1"]
    gr, _ = _copy_graphs(monkeypatch, passes)

    def build():
        passes[0] = "p2"                             # the pass lands while the old graph is read,
        assert gr._cached("pulse", 600, lambda: "new") == "new"   # and another request already caches after it
        return "old graph"
    assert gr._cached("health", 600, build) == "old graph"
    assert gr._cached("health", 600, lambda: "new graph") == "new graph"
    assert gr._cache["health"][1] == "new graph" and gr._cache["_epoch"] == "p2"


def test_a_build_from_before_a_pass_is_not_joined_after_it(monkeypatch):
    import threading
    passes = ["p1"]
    gr, _ = _copy_graphs(monkeypatch, passes)
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)
        return "old graph"
    out = []
    first = threading.Thread(target=lambda: out.append(gr._cached("health", 600, slow)))
    first.start()
    assert started.wait(5)
    passes[0] = "p2"
    assert gr._cached("health", 600, lambda: "new graph") == "new graph"   # its own build, not the old one's
    release.set()
    first.join(5)
    assert out == ["old graph"] and gr._cache["health"][1] == "new graph"


def test_an_answer_names_its_pass_and_one_across_a_pass_is_refused(monkeypatch):
    passes = ["p1"]
    gr, _ = _copy_graphs(monkeypatch, passes)
    gr.health = lambda: gr._cached("health", 600, lambda: {"view": "health"})
    assert gr.handle("health", {}).get("copyPass") == "p1"

    def across():
        passes[0] = "p2"
        return {"view": "health"}
    gr.health = lambda: gr._cached("health-2", 600, across)
    with pytest.raises(GA.ApiError) as e:
        gr.handle("health", {})
    assert e.value.status == 503 and e.value.extra == {"not_ready": "copy"}
    gr.epoch = lambda: (_ for _ in ()).throw(RuntimeError("no pass"))
    with pytest.raises(GA.ApiError) as e:            # a gate that refuses is "not ready", not a failed query
        gr.handle("health", {})
    assert e.value.status == 503 and e.value.extra == {"not_ready": "copy"}


def test_the_main_instance_s_answers_name_no_pass(monkeypatch):
    gr, _ = _swr(monkeypatch, background=False)
    gr.health = lambda: gr._cached("health", 600, lambda: {"view": "health"})
    assert "copyPass" not in gr.handle("health", {})


def test_the_network_built_while_a_pass_ran_is_not_kept():
    """engine._network, the people network most views and tools read: a pass (server.py _new_pass ->
    forget_network) while it is built means it was built from the graph before; it is not kept for the next."""
    import engine as E

    class Rows(list):
        pass

    class People:
        def not_people(self):
            return frozenset()

        def owner(self):
            return None

        def owner_of_namespace(self, ns):
            return None

    eng = E.Engine.__new__(E.Engine)
    eng.people, eng._people_factory = People(), None
    reads = []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, q, **kw):
            if q == E.Engine._NET_FACTS:
                reads.append(1)
                if len(reads) == 1:
                    eng.forget_network()             # the pass lands while the first build reads
            return Rows()

    eng.driver = type("D", (), {"session": lambda _self: Session()})()
    first = eng._network()
    assert first is not None and eng.__dict__.get("_net") is None
    second = eng._network()
    assert eng._net is second and second is not first and len(reads) == 2
    eng.forget_network()
    assert eng._net is None


def test_a_bad_date_count_read_across_a_pass_is_not_kept(monkeypatch):
    """The issues view's exact count of bad dates is kept beside the cache (_totals): one read from the graph before a
    pass is not written over the new pass's."""
    passes = ["p1"]
    gr, _ = _copy_graphs(monkeypatch, passes)

    class Rows(list):
        def single(self):
            return self[0]

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, q, **kw):
            if "count(e)" in q:
                passes[0] = "p2"                     # the pass lands while the count is read,
                assert gr._cached("pulse", 600, lambda: "new") == "new"   # and a request after it reset the caches
                return Rows([{"n": 7}])
            return Rows()

    gr.eng.driver = type("D", (), {"session": lambda _self: Session()})()
    gr._cached("health", 600, lambda: "p1 view")      # the caches are on p1 when the build starts
    assert gr._dates() == []
    assert "bad_date" not in gr._totals
    passes[0] = "p2"
    gr.eng.driver = type("D", (), {"session": lambda _self: type("S", (Session,), {
        "run": lambda self, q, **kw: Rows([{"n": 3}]) if "count(e)" in q else Rows()})()})()
    gr._dates()
    assert gr._totals.get("bad_date") == 3


# ── the circle Suslik suggests for someone who asks for the first time (Graphs.contact) ─────────────────────────

TODAY = date(2027, 1, 15)
OWNS = "Alex Example"


def _dm(vault, app, cid, msgs, title="Them"):
    """A 1:1 chat note as the Telegram and WhatsApp exports write it: (day, who wrote) per message."""
    d = vault / app / f"chat{cid}"
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(f"**{day} 10:00 · {who}**  \nHi\n\n" for day, who in msgs)
    (d / f"chat{cid}.md").write_text(f'---\naliases: ["{title}"]\nchat_id: {cid}\n---\n\n# chat\n\n'
                                     f"> {app} · private · {len(msgs)} messages\n\n" + body)


def _weekly(who, weeks=4):
    return [((TODAY - timedelta(days=7 * k + 2)).isoformat(), who) for k in range(weeks)]


def _contact_graphs(tmp_path, monkeypatch, owner=OWNS):
    monkeypatch.setattr(GA, "_owner_name", lambda: owner)
    gr = GA.Graphs(_engine(NW.PersonGraph(), {}), vault_dir=str(tmp_path),
                   now=lambda: datetime(2027, 1, 15, 12, tzinfo=timezone.utc))
    gr.wa_meta_file = str(tmp_path / "wa-meta.json")
    return gr


def test_every_week_means_each_of_the_last_four_weeks_counted_back_from_today():
    def days(*ago):
        return {(TODAY - timedelta(days=a)).isoformat() for a in ago}
    assert GA.contact_reason(days(0, 7, 14, 21), TODAY) == "weekly"
    assert GA.contact_reason(days(6, 13, 20, 27), TODAY) == "weekly"            # each week's last day
    assert GA.contact_reason(days(0, 7, 21), TODAY) == "messaged"               # a week missed
    assert GA.contact_reason(days(0, 7, 14, 28), TODAY) == "messaged"           # the fourth too long ago
    assert GA.contact_reason(days(0, 1, 2, 3, 4, 5, 6), TODAY) == "messaged"    # every day of one week only
    assert GA.contact_reason({"2019-03-01"}, TODAY) == "messaged"
    assert GA.contact_reason(set(), TODAY) is None
    assert GA.contact_reason({(TODAY + timedelta(days=1)).isoformat(), "nonsense"}, TODAY) is None


def test_contact_counts_only_the_days_he_wrote_to_them(tmp_path, monkeypatch):
    _dm(tmp_path, "Telegram", 31, _weekly(OWNS) + _weekly("Nina"))
    _dm(tmp_path, "Telegram", 32, _weekly("Oleg"))                               # only they write: he never did
    _dm(tmp_path, "Telegram", 33, [("2025-05-01", OWNS), ("2025-05-02", "Ida")])
    _dm(tmp_path, "Telegram", 35, _weekly(OWNS), title=OWNS)                     # someone of his name: whose days?
    _dm(tmp_path, "Telegram", 34, _weekly(OWNS))                                 # a group with his name in it
    (tmp_path / "Telegram" / "chat34" / "chat34.md").write_text(
        (tmp_path / "Telegram" / "chat34" / "chat34.md").read_text().replace("· private ·", "· group ·"))
    people = {"p_nina": _P("p_nina", "Nina", tg=["31"]), "p_oleg": _P("p_oleg", "Oleg", tg=["32"]),
              "p_ida": _P("p_ida", "Ida", tg=["-33"]), "p_grp": _P("p_grp", "Group", tg=["34"]),
              "p_none": _P("p_none", "Nobody"), "p_twin": _P("p_twin", OWNS, tg=["35"])}
    PEOPLE.update(people)
    try:
        gr = _contact_graphs(tmp_path, monkeypatch)
        out = gr.contact(["p_nina", "p_oleg", "p_ida", "p_grp", "p_none", "p_twin", "p_unknown", OWNER.id, 5, "../x",
                          "p_nina"])
        assert out == {"people": {"p_nina": {"circle": "family_friends", "reason": "weekly"},
                                  "p_ida": {"circle": "known", "reason": "messaged"}}}
        # nobody known to sign as him: no day is his, so no reason at all
        assert _contact_graphs(tmp_path, monkeypatch, owner=None).contact(["p_nina", "p_ida"]) == {"people": {}}
        assert gr.contact([]) == {"people": {}} and gr.contact(None) == {"people": {}}
    finally:
        for k in people:
            PEOPLE.pop(k)


def test_contact_reads_whatsapp_by_the_phone_the_registry_knows_and_never_its_export_day(tmp_path, monkeypatch):
    export = (TODAY - timedelta(days=1)).isoformat()
    _dm(tmp_path, "WhatsApp", "491555000001", _weekly(OWNS) + [(export, OWNS)])
    _dm(tmp_path, "WhatsApp", "491555000002", [(export, OWNS)])                 # only the export's own line
    for i in range(3, 7):
        _dm(tmp_path, "WhatsApp", f"49155500000{i}", [("2026-01-01", "Someone"), (export, OWNS)])
    (tmp_path / "wa-meta.json").write_text(json.dumps({"phones": {"491555000001": {"person": "p_wa"},
                                                                  "491555000002": {"person": "p_wb"}}}))
    people = {"p_wa": _P("p_wa", "Wanda"), "p_wb": _P("p_wb", "Wes")}
    PEOPLE.update(people)
    try:
        out = _contact_graphs(tmp_path, monkeypatch).contact(["p_wa", "p_wb"])
        assert out == {"people": {"p_wa": {"circle": "family_friends", "reason": "weekly"}}}
    finally:
        for k in people:
            PEOPLE.pop(k)
