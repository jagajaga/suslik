# SPDX-License-Identifier: AGPL-3.0-only
"""One circle of ticked facts (the owner, 2026-12-23: "user can ask me anything, AI writes answer, I accept, it's sent.
circle contains only checkboxes for facts in my memgraph"). A circle signs policy.set3: the parts (topics) it ticks,
the facts of those parts he unticked (facts_off), and the private facts he ticked by themselves (facts_on). A question of
any kind, about the owner or someone else, is drafted from exactly those facts: nothing of a part not ticked, no fact he
unticked and no private fact he did not tick reaches the writer. No ticked fact may be told: a card with no draft, and
nothing goes to the model. Blocked still wins. Invented names, ids and keys only."""
import json
import os
import sqlite3
import sys

import pytest

import chains as CH
import core_fold as F
import core_routes as CR
import export as EX
import frontdesk_core_kit as K
import proto as P
import sender as SND
import core_desk as CD
import ticks as TK
import wants as WN
from test_frontdesk_drafter import ANSWER, Model, asked_card, d, w, want  # noqa: F401  (fixtures)

TENNIS = "Alex plays tennis with Rafa at the Belem club on Sundays."               # names someone else
TENNIS_MAIL = "An email from the Belem club confirms the tennis court booking for Sunday."
NORTHWIND = "The Northwind budget for the 2027 platform team is approved."
COACH = "Alex had a lesson with the tennis coach at the Belem club on Thursday."   # one he unticks
DUES = "Alex pays the club dues at Belem with the login rower-four."                # private: a login
# key -> (text, part, source, names someone else, never categories)
FACTS = {"u1": (TENNIS, "ct_tennis", "chats", 1, []), "u2": (TENNIS_MAIL, "ct_tennis", "gmail", 0, []),
         "u3": (NORTHWIND, "ct_northwind", "gmail", 0, []), "u4": (COACH, "ct_tennis", "chats", 0, []),
         "u5": (DUES, "ct_tennis", "gmail", 0, ["credentials"])}
REPLACED = set()                # facts a newer one replaced: the graph has their expired_at set
DAYS = {}                                      # uuid -> (valid_at, invalid_at), as the graph writes them
OTHER = {"asks": [{"intent": "other", "range": None, "slot": None, "topic": None}], "about": "owner", "lang": "en"}
ABOUT_RAFA = {**OTHER, "about": "someone_else"}
DAYS = {"asks": [{"intent": "availability", "range": {"from": "2027-01-20", "to": "2027-01-20"}, "slot": None,
                  "topic": None}], "about": "owner", "lang": "en"}
NO_ANSWER = "No answer in what you share. Write your own or decline."


def label(con, C, key, text, part, source="chats", others=0, never=(), at=0):
    """The labeller's row of one fact of his: sorted into `part`, its never-without-asking categories, when it is."""
    con.execute("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                "states_detail, source, episodes, at, labelled_at, tier, never) VALUES ('edge', ?, ?, ?, 'model', "
                "0.9, ?, 0, ?, 0, ?, '[]', ?, 1, 1, ?)",
                (key, C.sha256(text), json.dumps([[part, 0.9]]), json.dumps({part: 1}), others, source, at,
                 json.dumps(list(never))))


@pytest.fixture
def p(d, monkeypatch):
    """Two parts of his, each sorted from his memory and his mail: Tennis (an interest) and Northwind budgets (work)."""
    kit, proxy, model, calls = d

    class Graph(K._NoGraph):
        def run(self, q, **kw):
            if "RELATES_TO" in q:
                return K.facts_answer(q, kw, {k: f[0] for k, f in FACTS.items()}, REPLACED, DAYS)
            return []
    monkeypatch.setattr(K, "_NoGraph", Graph)
    # the registry names Rafa: the old people check would have kept the tennis fact from every circle
    names = os.path.join(kit.dir, "registry", "names.json")
    with open(names, encoding="utf-8") as f:
        reg = json.load(f)
    with open(names, "w", encoding="utf-8") as f:
        json.dump({**reg, "others": ["rafa"]}, f)
    C = EX.contours_rule()
    path = os.path.join(kit.dir, "labels", "labels.db")
    old = sqlite3.connect(path)
    events = old.execute("SELECT key, contours, conf, mentions_others, by FROM label WHERE kind='event'").fetchall()
    old.close()
    os.unlink(path)
    con = sqlite3.connect(path)
    con.executescript(C.SCHEMA)
    C.add_tier_columns(con)
    con.executemany("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                    "states_detail, source, labelled_at) VALUES ('event', ?, '', ?, ?, ?, '{}', 0, ?, 0, 'calendar', 1)",
                    [(k, cs, by, conf, mo) for k, cs, conf, mo, by in events])
    for i, (key, (text, part, source, others, never)) in enumerate(FACTS.items()):
        label(con, C, key, text, part, source, others, never, i)
    con.commit()
    con.close()
    with open(os.path.join(kit.dir, "defs", "defs.json"), "w", encoding="utf-8") as f:
        json.dump({"seq": 1, "floors": {"chats": [], "gmail": []}, "contours": [
            {"id": "ct_tennis", "name": "Tennis", "version": 1},
            {"id": "ct_northwind", "name": "Northwind budgets", "version": 1}]}, f)
    kit.owner.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False, "kind": k} for c, k in (("ct_tennis", "interests"), ("ct_northwind", "work"))]})
    return kit, proxy, model, calls


def content(kit, text: str) -> str:
    """A salted content row in log/content/, as desk-core writes the rows a request sends: its hash."""
    h, raw = CH.content_row(text)
    CH.write_atomic(os.path.join(kit.dir, "log", "content", f"{h}.cbor"), raw)
    return h


def refs_row(kit, keys) -> str | None:
    """A facts_off / facts_on content row: the facts' refs, sorted, as a JSON list; None for no list."""
    return content(kit, json.dumps(sorted(f"edge:{k}" for k in keys))) if keys else None


def set3(kit, parts=(), off=(), on=(), blocked=False) -> dict:
    return {"circle": kit.circle, "parts": sorted(parts), "facts_off": refs_row(kit, off),
            "facts_on": refs_row(kit, on), **({"blocked": True} if blocked else {})}


def share(kit, parts=(), off=(), on=(), blocked=False):
    """The person's circle signed with policy.set3: these parts ticked, these facts unticked (off), these private facts
    ticked (on); then the signers' next run."""
    kit.owner.commit("release", "policy.set3", f"policy:{kit.circle}", set3(kit, parts, off, on, blocked))
    kit.clock.t += 120_000
    kit.release_run()


def drafted(kit, model, text, parse, answer=None, topic=None):
    """(the card, the system prompt the writer read or None when nothing went to the model). `topic`: the words of
    the question its reading marks as what it is about (the parse's topic span)."""
    if topic:
        at = text.index(topic)
        parse = {**parse, "asks": [{**parse["asks"][0], "topic": [[at, at + len(topic)]]}]}
    kit.parse = parse
    model.answers = [answer or {**ANSWER, "text": "From what I have: see the facts.", "used": []}]
    before = len(model.bodies)
    a = asked_card(kit, text=text)
    kit.desk.suggest_again()
    card, _ = kit.card(a)
    return card, (model.bodies[-1]["system"] if len(model.bodies) > before else None)


def test_a_tennis_circle_answers_where_he_knows_rafa_from_its_memory_and_mail_and_shows_the_quotes(p):
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Where do you know Rafa from, the tennis club?", ABOUT_RAFA,
                           {**ANSWER, "text": "We play tennis together at the Belem club on Sundays.", "used": ["p1"]},
                           topic="Rafa")
    assert system is not None and TENNIS in system and TENNIS_MAIL in system and COACH in system
    assert NORTHWIND not in system and "Northwind" not in json.dumps(calls)        # the writer's whole input
    assert DUES not in json.dumps(calls)                                          # private: not ticked by itself
    assert "] Day " not in system and "[d1]" not in system.split("Facts about the owner")[-1]   # no calendar
    assert {p["reason"] for p in card["parts"]} == {"other"}                       # no about_other refusal
    s = card["suggestion"]
    assert s["state"] == "ready" and s["signed"]["obj"]["kind"] == "answer"
    assert len(s["quotes"]) == 1 and s["quotes"][0]["text"] in (TENNIS, TENNIS_MAIL, COACH)   # what the draft tells


def test_a_tennis_circle_does_not_answer_a_northwind_budget_question(p):
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Find me the email about the Northwind budget for 2027", OTHER,
                           {**ANSWER, "kind": "holding", "text": "Let me come back to you on that.", "used": []},
                           topic="Northwind budget")
    assert system is not None and NORTHWIND not in json.dumps(calls)              # a part not ticked: never read
    assert card["suggestion"] == {"state": "failed", "why": "no_facts", "signed": None}
    assert card["parts"][0]["status"] == "no_draft"


def test_an_unticked_fact_and_an_unticked_private_fact_never_reach_the_writer(p):
    """Tennis ticked, the coach lesson unticked (facts_off), the club login (private) never ticked by itself:
    neither reaches the writer, nor the Northwind fact of a part not ticked; the rest of Tennis does."""
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"], off=["u4"])
    card, system = drafted(kit, model, "What do you do at the Belem club?", OTHER)
    assert system is not None and TENNIS in system and TENNIS_MAIL in system
    everything = json.dumps(calls) + json.dumps(model.bodies)
    for leak in (COACH, DUES, NORTHWIND):
        assert leak not in everything
    # nor are they signed for this person at all (desk-export's part rows)
    from core_release import ReleaseStore
    rows = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock()).parts(kit.person)
    assert sorted(r["obj"]["key"] for r in rows) == ["edge:u1", "edge:u2"]


def test_a_private_fact_he_ticked_by_itself_reaches_the_writer_and_says_it_is_private(p):
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"], on=["u5"])
    card, system = drafted(kit, model, "How much are the club dues?", OTHER)
    assert system is not None and DUES in system and NORTHWIND not in system
    from core_release import ReleaseStore
    rows = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock()).parts(kit.person)
    (dues,) = [r["obj"] for r in rows if r["obj"]["key"] == "edge:u5"]
    assert dues["private"] is True and dues["never"] == ["credentials"]
    # ticked by itself but its part not ticked: still out
    share(kit, ["ct_northwind"], on=["u5"])
    card, system = drafted(kit, model, "How much are the club dues, and is the Northwind budget approved?", OTHER)
    assert system is not None and DUES not in system and NORTHWIND in system
    rows = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock()).parts(kit.person)
    assert sorted(r["obj"]["key"] for r in rows) == ["edge:u3"]


@pytest.mark.parametrize("never, reaches", [
    (["money"], True), (["health"], True), (["beliefs"], True), (["health", "money"], True),
    (["credentials"], False), (["credentials", "money"], False), (["something_new"], False)])
def test_a_ticked_topic_brings_every_fact_but_passwords_and_logins(p, never, reaches):
    """The owner, 2026-12-23: ticking a topic ticks its private facts too, except passwords and logins (and a category
    nobody has decided about yet). One he unticks by itself stays out."""
    kit, proxy, model, calls = p
    text = "Alex paid 900 euros to have the racket restrung."
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    FACTS["u9"] = (text, "ct_tennis", "chats", 0, never)
    try:
        label(con, EX.contours_rule(), "u9", text, "ct_tennis", never=never)
        con.commit()
        con.close()
        share(kit, ["ct_tennis"])
        card, system = drafted(kit, model, "What did the racket cost, and who plays at the Belem club?", OTHER)
        assert system is not None and (text in system) is reaches
        share(kit, ["ct_tennis"], off=["u9"])
        card, system = drafted(kit, model, "What did the racket cost at the Belem club this year?", OTHER)
        assert system is not None and text not in system
    finally:
        FACTS.pop("u9")


def test_graph_tools_and_the_front_desk_agree_on_what_a_ticked_topic_brings():
    """The app's checkboxes (graph-tools) and what is signed and checked (the front desk) follow one list."""
    C = EX.contours_rule()
    assert C.WITH_TOPIC == TK.WITH_TOPIC == {"money", "health", "beliefs"}
    for never in ([], ["money"], ["credentials"], ["credentials", "money"], ["something_new"]):
        assert C.starts_unticked(never) is TK.starts_unticked(never) is bool(set(never) - C.WITH_TOPIC)


def test_someone_in_two_circles_gets_the_union_each_circle_by_its_own_lists(p):
    """Circles are equal selections of facts. Someone in a tennis circle (the coach lesson unticked, the dues ticked
    by themselves) and a Northwind circle gets what each one ticks, every fact by the lists of the circle it comes
    through: the dues through the tennis circle alone, the coach lesson through neither."""
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"], off=["u4"], on=["u5"])
    work = "tc_BBBBBBBB"
    kit.owner.commit("release", "circle.members", f"members:{work}", {"circle": work, "people": [kit.person]})
    kit.owner.commit("release", "policy.set3", f"policy:{work}", {
        "circle": work, "parts": ["ct_northwind"], "facts_off": None, "facts_on": None})
    kit.clock.t += 120_000
    card, system = drafted(kit, model, "How much are the club dues, and is the Northwind budget approved?", OTHER)
    assert system is not None and DUES in system and NORTHWIND in system and COACH not in system
    from core_release import ReleaseStore
    store = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock())
    rows = store.parts(kit.person)
    assert sorted(r["obj"]["key"] for r in rows) == ["edge:u1", "edge:u2", "edge:u3", "edge:u5"]
    rel = SND.release_state(kit.owner.state())
    pol, head = rel.policy_for(kit.person), store.export_head["obj"]
    for r in rows:                              # the proxy's own check takes each one, through its own circle
        SND.check_part_row(r, kit.person, pol, rel, head, kit.clock())


# ------------------------------------------------------------------------------------------------ picked by the question

def test_an_old_fact_behind_hundreds_of_newer_ones_in_its_part_still_answers_the_question(p, monkeypatch):
    """His tennis part holds the Rafa fact and, newer, more facts than a person's rows hold: the question's words pick
    it all the same (desk-export picks by the question, not the newest), and it reaches the writer."""
    kit, proxy, model, calls = p
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    for i in range(EX.PART_ROWS + 10):
        key, text = f"n{i:04d}", f"Alex had lunch number {i} at the office near the club."
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=1000 + i)
    con.commit()
    con.close()
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Where do you know Rafa from?", ABOUT_RAFA,
                           {**ANSWER, "text": "We play tennis together at the Belem club on Sundays.", "used": ["p1"]},
                           topic="Rafa")
    assert system is not None and TENNIS in system
    assert card["suggestion"]["state"] == "ready"


def test_a_question_of_helper_words_and_a_name_is_searched_by_the_name(p, monkeypatch):
    """"Where do you know Ilvana from?": many ticked facts hold "where", "know" and "from", three hold Ilvana.
    Searched by every word, the helper-word facts outrank the Ilvana ones and fill the question's rows; the language
    packs' helper words are left out of the want, so the Ilvana facts are the rows and reach the writer."""
    kit, proxy, model, calls = p
    assert WN.words_of(["Where do you know Ilvana from?"]) == ["ilvana"]
    assert WN.words_of(["Find me the email about the Vespa, I need to pick it up"]) == ["email", "vespa", "pick"]
    assert WN.words_of(["Did Will call about it?"]) == ["will", "call"]            # a capital inside: a name
    assert WN.words_of(["Where do you know them from?"]) == []                     # its meaning alone finds facts
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    ilvana = {f"z{i}": f"Alex met Ilvana at the Eastport design meetup, day {i}." for i in range(3)}
    junk = {f"j{i:03d}": f"Pim knows where the keys from the van are, note {i}." for i in range(EX.PART_ROWS_PER_ASK)}
    for i, (key, text) in enumerate({**ilvana, **junk}.items()):
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=1000 + i)
    con.commit()
    con.close()
    for i in range(2000):                      # the rest of his memory: what makes the helper words rare enough to rank
        monkeypatch.setitem(FACTS, f"f{i:04d}", (f"Alex had lunch number {i} at the office.", "ct_tennis", "chats", 0,
                                                 []))
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Where do you know Ilvana from?", ABOUT_RAFA, topic="Ilvana")
    from core_release import ReleaseStore
    store = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock())
    assert sorted(r["obj"]["key"] for r in store.parts(kit.person)) == sorted(f"edge:{k}" for k in ilvana)
    assert system is not None and all(t in system for t in ilvana.values()) and "Pim" not in system


def test_a_fact_a_newer_one_replaced_never_answers_and_its_replacement_does(p, monkeypatch):
    """His memory said the club's coach was Bruno, then a newer fact replaced it (the graph sets the old one's
    expired_at): asked who coaches there, the writer reads the newer fact and never the replaced one."""
    kit, proxy, model, calls = p
    old, new = "The Belem tennis club coach is Bruno.", "The Belem tennis club coach is Dario since March."
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    for i, (key, text) in enumerate((("r0", old), ("r1", new))):
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=1000 + i)
    con.commit()
    con.close()
    monkeypatch.setattr(sys.modules[__name__], "REPLACED", {"r0"})
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Who coaches at the Belem tennis club?", OTHER)
    assert system is not None and new in system and old not in system


def test_the_writer_is_told_since_when_a_fact_is_known_and_when_it_ended(p, monkeypatch):
    """Asked what he plays with these days, the writer must see that one racket is from 2020 and the other is over;
    a fact with no date in the graph says none."""
    kit, proxy, model, calls = p
    texts = {"d0": "Alex plays with a dark blue racket.", "d1": "Alex plays with a borrowed racket.",
             "d2": "Alex strings his racket at home."}
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    for i, (key, text) in enumerate(texts.items()):
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=1000 + i)
    con.commit()
    con.close()
    monkeypatch.setitem(DAYS, "d0", ("2020-11-05T10:55:00.000000+00:00", None))
    monkeypatch.setitem(DAYS, "d1", ("2023-08-05T12:06:00.000000+00:00", "2024-01-02T00:00:00.000000+00:00[Etc/UTC]"))
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Which racket do you play with these days?", OTHER)
    assert f'(known since 2020-11-05, over a year ago): "{texts["d0"]}"' in system
    assert f'(known since 2023-08-05, over a year ago, ended 2024-01-02): "{texts["d1"]}"' in system
    assert f'never quoted: "{texts["d2"]}"' in system


def test_the_writer_reads_the_facts_that_hold_most_of_the_question_first(p, monkeypatch):
    """"Find me the email about the Vespa, I need to pick it up for you": more facts hold the Vespa than a writer reads,
    and those that also hold "me", "to", "it" are no nearer: the ones about the email and the pick-up are among
    those it reads. desk-llm-proxy lets as many through as desk-core picks."""
    import llmproxy
    kit, proxy, model, calls = p
    assert CD.CONTEXT_ROWS == llmproxy.MAX_FACTS["part"] <= EX.PART_ROWS_PER_ASK <= llmproxy.MAX_ROWS_IN
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    texts = [(f"a{i:03d}", f"The Vespa in photo {i} is for you and me to find, I need it up.") for i in range(140)]
    texts += [("z1", "The Eastport garage sent an email: the Vespa is ready to pick up on Friday."),
              ("z2", "Alex will pick up the Vespa in Eastport.")]
    for at, (key, text) in enumerate(texts):
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=at)
    con.commit()
    con.close()
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Find me the email about the Vespa, I need to pick it up for you", OTHER)
    assert system is not None and texts[-2][1] in system and texts[-1][1] in system
    assert sum(t in system for t in [TENNIS_MAIL] + [t for _, t in texts]) == CD.CONTEXT_ROWS     # his other email too


def scored(con, key, n):
    """The fact's importance as contour-label publishes it (label.importance: graph-tools/fact_importance.py)."""
    if "importance" not in {r[1] for r in con.execute("PRAGMA table_info(label)")}:
        con.execute("ALTER TABLE label ADD COLUMN importance INTEGER")
    con.execute("UPDATE label SET importance = ? WHERE kind = 'edge' AND key = ?", (n, key))


def test_a_fact_scored_noise_or_trivial_stays_out_unless_he_ticked_it_by_itself(p, monkeypatch):
    """Three facts of his tennis part hold the question's words: one scored 1 (noise), one 4, one not scored yet. The
    noise never reaches the writer (contours.important) until he ticks that fact by itself; the others do."""
    kit, proxy, model, calls = p
    texts = {"i1": "Alex called the Belem tennis club at 10:02.", "i2": "Alex books the Belem tennis court for Sundays.",
             "i3": "Alex asked the Belem tennis club about lessons."}
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    for i, (key, text) in enumerate(texts.items()):
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=1000 + i)
    scored(con, "i1", 1)
    scored(con, "i2", 4)
    con.commit()
    con.close()
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "When does Alex play at the Belem tennis club?", OTHER)
    assert system is not None and texts["i2"] in system and texts["i3"] in system and texts["i1"] not in system
    share(kit, ["ct_tennis"], on=["i1"])
    card, system = drafted(kit, model, "When does Alex play at the Belem tennis club?", OTHER)
    assert system is not None and texts["i1"] in system


def test_a_more_important_fact_is_lifted_among_equal_matches(p, monkeypatch):
    """A question's rows are its best matches; among facts that match it as well, a higher score comes first, so a key
    fact older than its equals is not cut off behind them."""
    kit, proxy, model, calls = p
    monkeypatch.setattr(EX, "PART_ROWS_PER_ASK", 3)
    C = EX.contours_rule()
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    texts = {f"e{i}": f"Alex keeps a Belem tennis racket number {i}." for i in range(4)}
    for i, (key, text) in enumerate(texts.items()):
        monkeypatch.setitem(FACTS, key, (text, "ct_tennis", "chats", 0, []))
        label(con, C, key, text, "ct_tennis", at=1000 + i)        # e0 the oldest: last among equals by date
        scored(con, key, 5 if key == "e0" else 3)
    con.commit()
    con.close()
    share(kit, ["ct_tennis"])
    drafted(kit, model, "Which racket does Alex keep at Belem?", OTHER)
    from core_release import ReleaseStore
    store = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock())
    keys = {r["obj"]["key"] for r in store.parts(kit.person)}
    assert "edge:e0" in keys and len(keys & {f"edge:{k}" for k in texts}) == 3


def test_two_peoples_questions_never_see_each_others_facts(p):
    """Two people, each in a circle ticking both parts, ask at once, one about tennis and one about Northwind: each
    one's rows are the facts their own question picks, never the other's, though one desk-export run picked both."""
    kit, proxy, model, calls = p
    share(kit, ["ct_northwind", "ct_tennis"])
    kit.parse = OTHER
    first = kit.person
    a = asked_card(kit, picked=False, text="Who coaches tennis at the Belem club?")
    second = kit.setup_person(person="pe_BBBBBBBB", circle="tc_BBBBBBBB", asker="as_BBBBBBBB")
    kit.owner.commit("release", "policy.set3", "policy:tc_BBBBBBBB", {
        "circle": "tc_BBBBBBBB", "parts": ["ct_northwind", "ct_tennis"], "facts_off": None, "facts_on": None})
    b = asked_card(kit, picked=False, text="Is the Northwind budget approved?")
    want(kit, a)
    want(kit, b)
    from core_release import ReleaseStore
    store = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock())
    keys = {who: sorted(r["obj"]["key"] for r in store.parts(who)) for who in (first, second)}
    assert keys[first] and "edge:u3" not in keys[first] and set(keys[first]) <= {"edge:u1", "edge:u2", "edge:u4",
                                                                                 "edge:u5"}
    assert keys[second] == ["edge:u3"]
    model.answers = [{**ANSWER, "text": "From what I have: see the facts.", "used": []}] * 2
    kit.desk.suggest_again()
    kit.desk.suggest_again()
    (_, _, rows_a, _, _), (_, _, rows_b, _, _) = sorted(calls, key=lambda c: c[2][0]["obj"]["person"])
    assert {r["obj"]["person"] for r in rows_a} == {first} and NORTHWIND not in json.dumps(rows_a)
    assert {r["obj"]["person"] for r in rows_b} == {second} and TENNIS not in json.dumps(rows_b)


def test_a_card_waits_for_its_facts_and_never_says_no_answer_before_they_were_looked_for(p):
    """desk-core writes what the question wants and drafts nothing until desk-export has looked: the card says it is
    being written, then, after WANT_WAIT_MS, that its facts are late, never "no answer"; once desk-export has run, a
    question no ticked fact answers gets "No answer in what you share"."""
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    kit.parse = OTHER
    a = asked_card(kit, picked=False, text="Is the Northwind budget approved?")
    kit.desk.suggest_again()
    assert {"northwind", "budget", "approved"} <= set(WN.read(kit.dir, a)["words"])
    assert kit.card(a)[0]["suggestion"] == {"state": "drafting", "why": None, "signed": None} and calls == []
    kit.clock.t += CD.WANT_WAIT_MS
    kit.desk.suggest_again()
    assert kit.card(a)[0]["suggestion"] == {"state": "failed", "why": "facts_late", "signed": None} and calls == []
    kit.release_run()
    kit.clock.t += CD.WANT_LOOK_MS
    kit.desk.suggest_again()
    assert kit.card(a)[0]["suggestion"] == {"state": "failed", "why": "no_facts", "signed": None} and calls == []
    assert CR.words("en")["suggestion.failed.facts_late"] and CR.words("ru")["suggestion.failed.facts_late"]


def look(kit, ms=CD.SUGGEST_LOOK_MS + CD.WANT_LOOK_MS):
    kit.clock.t += ms
    kit.desk.suggest_again()


def ticks(kit, *parts):
    """He saves other ticks: desk-core hears of it; desk-export has not run since."""
    kit.owner.commit("release", "policy.set3", f"policy:{kit.circle}", set3(kit, parts))
    kit.desk.on_applied([r for r in kit.owner.state().records["release"] if r.op == "policy.set3"][-1:])


def test_a_question_from_before_the_first_tick_is_drafted_once_he_ticks(p):
    """The owner's test, 2026-12-23: questions that came while his circle ticked nothing had their "no answer" card,
    and stayed so after he ticked topics and saved: nothing asked desk-export to look for their facts."""
    kit, proxy, model, calls = p
    kit.parse = ABOUT_RAFA
    model.answers = [{**ANSWER, "text": "We play tennis together.", "used": ["p1"]}]
    a = asked_card(kit, text="Where do you know Rafa from, the tennis club?")
    kit.desk.suggest_again()
    assert kit.card(a)[0]["suggestion"]["why"] == "no_facts" and WN.read(kit.dir, a) is None
    ticks(kit, "ct_tennis")
    look(kit)
    assert WN.read(kit.dir, a) is not None and calls == []             # looked for, and no draft before that is done
    kit.release_run()
    look(kit)
    assert TENNIS in model.bodies[-1]["system"] and kit.card(a)[0]["suggestion"]["state"] == "ready"


@pytest.mark.parametrize("how", ["send", "decline"])
def test_the_want_goes_when_the_ask_is_sent_or_declined(p, how):
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    kit.parse = ABOUT_RAFA
    model.answers = [{**ANSWER, "text": "We play tennis together at the Belem club on Sundays.", "used": ["p1"]}]
    a = asked_card(kit, text="Where do you know Rafa from?")
    kit.desk.suggest_again()
    assert WN.read(kit.dir, a) is not None
    if how == "send":
        text = kit.card(a)[0]["suggestion"]["signed"]["obj"]["text"]
        (s, out), _ = kit.decide(kit.decision_leaves(a, kind="owner", body_text=text, preview_text=text,
                                                     extra={"body": {"text": text}}))
    else:
        rb = kit.desk.refusal_body(kit.desk.db.one("SELECT * FROM asks WHERE id=?", a))
        (s, out), _ = kit.decide(kit.decision_leaves(a, kind="refusal", body_text=rb["text"], preview_text=rb["preview"]))
    assert s == 200, out
    assert not os.path.exists(WN.path(kit.dir, a))


def test_the_proxy_drops_a_part_row_his_circle_no_longer_ticks(p):
    """desk-export signed the row while the fact was ticked; he unticks it: the proxy's own check (the senders')
    drops it before the writer reads it, whatever desk-core hands it."""
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    drafted(kit, model, "What do you do at the Belem club?", OTHER)
    from core_release import ReleaseStore
    rows = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock()).parts(kit.person)
    assert "edge:u4" in {r["obj"]["key"] for r in rows}
    kit.owner.commit("release", "policy.set3", f"policy:{kit.circle}", set3(kit, ["ct_tennis"], off=["u4"]))
    rel = SND.release_state(kit.owner.state())
    pol = rel.policy_for(kit.person)
    head = ReleaseStore(kit.dir, kit.owner.state().components, kit.clock()).export_head["obj"]
    kept = []
    for r in rows:
        try:
            kept.append(SND.check_part_row(r, kit.person, pol, rel, head, kit.clock())["key"])
        except SND.Refusal as e:
            assert e.code == "policy_part"
    assert sorted(kept) == ["edge:u1", "edge:u2"]


def test_no_ticked_fact_gives_the_no_draft_card_and_nothing_reaches_a_model(p):
    kit, proxy, model, calls = p
    share(kit, [])
    for text, parse in (("Where do you know Rafa from?", ABOUT_RAFA),
                        ("Find me the email about the Northwind budget for 2027", OTHER),
                        ("Free on Wednesday?", DAYS)):
        card, system = drafted(kit, model, text, parse)
        assert system is None and card["suggestion"] == {"state": "failed", "why": "no_facts", "signed": None}
        assert card["body"] is None                                   # no calendar answer either
    assert calls == []
    for lang, words in (("en", NO_ANSWER), ("ru", "В том, чем вы делитесь, ответа нет. Напишите сами или откажите.")):
        assert CR.words(lang)["suggestion.failed.no_facts"] == words


def test_an_old_policy_shares_no_fact(p):
    """A circle whose newest policy is an old policy.set2 with the part on: no part row, no draft."""
    kit, proxy, model, calls = p
    kit.owner.commit("release", "policy.set2", f"policy:{kit.circle}", {
        "circle": kit.circle, "kinds": {}, "parts": {"ct_tennis": 1}, "registry": 3})
    kit.clock.t += 120_000
    kit.release_run()
    card, system = drafted(kit, model, "Where do you know Rafa from?", ABOUT_RAFA)
    assert system is None and card["suggestion"]["why"] == "no_facts"


# ------------------------------------------------------------------------------------------------ policy.set3 fold

def test_set3_folds_for_every_reader_as_signed(p):
    kit, proxy, model, calls = p
    body = set3(kit, ["ct_northwind", "ct_tennis"], off=["u4"], on=["u5"])
    kit.owner.commit("release", "policy.set3", f"policy:{kit.circle}", body)
    st = kit.owner.state()
    one = SND.release_state(st).policies[kit.circle]
    assert one["parts"] == {"ct_northwind": 1, "ct_tennis": 1} and not one["blocks"]
    assert one["facts_off"] == {"edge:u4"} and one["facts_on"] == {"edge:u5"}
    assert one["intents"] == {} and not one["contours"]                     # no calendar, no quotes
    v = F.fold(st)
    assert v.circles[kit.circle]["policy"] == body and v.circles[kit.circle]["set3"]
    assert v.allowed(kit.person, "availability") == "none"
    # the trust-circles answer: the body as signed
    s, out = kit.call("GET", "/v1/trust-circles")
    (c,) = [x for x in out["circles"] if x["id"] == kit.circle]
    assert s == 200 and c["policy"] == body and c["blocks"] is False


@pytest.mark.parametrize("why, body", [
    ("parts not sorted", {"parts": ["ct_tennis", "ct_northwind"]}),
    ("a part twice", {"parts": ["ct_tennis", "ct_tennis"]}),
    ("not a part", {"parts": ["tennis"]}),
    ("a list that is not a hash", {"facts_off": "edge:u4"}),
    ("a key it does not have", {"intents": {}}),
    ("blocked with a part ticked", {"blocked": True}),
    ("blocked false", {"blocked": False, "parts": []}),
])
def test_a_set3_not_of_its_shape_releases_nothing_and_is_refused(p, why, body):
    kit, proxy, model, calls = p
    bad = {**set3(kit, ["ct_tennis"]), **body}
    assert not TK.set3_ok(bad), why
    got = TK.set3_read(bad, lambda h: None)
    assert got["parts"] == frozenset(), why
    s, out = kit.call("PATCH", f"/v1/trust-circles/{kit.circle}", kit.signed([
        ("release", "policy.set3", f"policy:{kit.circle}", bad)]))
    # a list named by something that is no hash names no text sent: refused before the shape is read
    assert (s, out["code"]) in ((422, "bad_policy"), (400, "bad_content")), (why, out)


def test_a_list_of_facts_that_cannot_be_read_releases_nothing(p):
    """facts_off gone or not a sorted list of refs: the circle shares nothing (it cannot tell what he unticked);
    facts_on unreadable: no private fact."""
    kit, proxy, model, calls = p
    for text in ('["edge:u4", "edge:u1"]', "edge:u4", '[1]'):
        h = content(kit, text)
        got = TK.set3_read({**set3(kit, ["ct_tennis"]), "facts_off": h}, lambda x: CH.load_content(kit.dir, x))
        assert got["parts"] == frozenset(), text
    gone = "ab" * 32
    assert TK.set3_read({**set3(kit, ["ct_tennis"]), "facts_off": gone}, lambda x: None)["parts"] == frozenset()
    got = TK.set3_read({**set3(kit, ["ct_tennis"]), "facts_on": gone}, lambda x: None)
    assert got["parts"] == {"ct_tennis"} and got["on"] == frozenset()


def test_a_save_signs_set3_with_its_lists_and_the_parts_names_in_one_envelope(p):
    kit, proxy, model, calls = p
    off = json.dumps(["edge:u4"])
    h_off, row_off = CH.content_row(off)
    h_name, row_name = CH.content_row("Tennis")
    body = {"circle": kit.circle, "parts": ["ct_tennis"], "facts_off": h_off, "facts_on": None}
    s, out = kit.call("PATCH", f"/v1/trust-circles/{kit.circle}", kit.signed([
        ("release", "policy.set3", f"policy:{kit.circle}", body),
        ("changes", "contour.name", "contour:ct_tennis", {"contour": "ct_tennis", "name_sha": h_name})],
        content={h_off: P.dcbor_decode(row_off), h_name: P.dcbor_decode(row_name)}))
    assert s == 200, out
    st = kit.owner.state()
    assert SND.release_state(st).policies[kit.circle]["facts_off"] == {"edge:u4"}
    assert F.fold(st).contour_names["ct_tennis"] == h_name
    # a list of facts that is no sorted list of refs is refused
    h_bad, row_bad = CH.content_row('["edge:u4", "edge:u1"]')
    s, out = kit.call("PATCH", f"/v1/trust-circles/{kit.circle}", kit.signed([
        ("release", "policy.set3", f"policy:{kit.circle}", {**body, "facts_off": h_bad})],
        content={h_bad: P.dcbor_decode(row_bad)}))
    assert s == 422 and out["code"] == "bad_policy"


def test_a_blocked_set3_blocks_and_an_old_blocked_record_still_does(p):
    kit, proxy, model, calls = p
    share(kit, blocked=True)
    assert SND.release_state(kit.owner.state()).blocked_by(kit.person) == [kit.circle]
    share(kit, ["ct_tennis"])
    assert SND.release_state(kit.owner.state()).blocked_by(kit.person) == []
    kit.owner.commit("release", "policy.set2", f"policy:{kit.circle}", {
        "circle": kit.circle, "kinds": {}, "parts": {}, "registry": 3, "blocked": True})
    assert SND.release_state(kit.owner.state()).blocked_by(kit.person) == [kit.circle]


def test_a_question_the_shared_facts_do_not_answer_gets_no_holding_draft(p):
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    card, system = drafted(kit, model, "Which tennis racket brand do you use?", OTHER,
                           {**ANSWER, "kind": "holding", "text": "Let me come back to you on that.", "used": []},
                           topic="tennis racket")
    assert system is not None                                     # tennis facts are ticked, so the writer looked
    assert card["suggestion"] == {"state": "failed", "why": "no_facts", "signed": None}


def test_a_blocked_person_gets_only_the_polite_no_and_nothing_reaches_a_model(p):
    kit, proxy, model, calls = p
    share(kit, blocked=True)
    n = len(kit.llm_calls)
    card, system = drafted(kit, model, "Where do you know Rafa from?", ABOUT_RAFA)
    assert system is None and calls == [] and len(kit.llm_calls) == n
    assert card["ready_reason"] == "blocked" and card["suggestion"]["why"] == "blocked"


def test_no_daily_or_first_week_question_limit_holds_a_question_back(p):
    """A new person asking more than the old first-week limit (5 a day) in a day: each is read and drafted."""
    kit, proxy, model, calls = p
    share(kit, ["ct_tennis"])
    kit.parse = OTHER
    n = len(kit.llm_calls)
    reasons = []
    for i in range(8):
        kit.clock.t += 20 * 60_000                                # spread out: no burst for the abuse probe
        a = asked_card(kit, text=f"Who do you play tennis with, question {i}?")
        card, _ = kit.card(a)
        reasons.append(card["ready_reason"])
    assert len(kit.llm_calls) == n + 8
    assert "over_budget" not in reasons and "hold" not in reasons, reasons
