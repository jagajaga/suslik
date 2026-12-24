# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/export.py, desk-export (docs/CIRCLES.md §7.4, §5.6; §16.1 "desk-export rebuilds the same slices", §16.3
"Hidden data"): quote rows only, each bound to an owner-signed hash, for the people the owner marked them for, never
naming anyone else. A stand-in for the graph's Bolt session; invented names and texts only."""
import hashlib
import io
import json
import os
import shutil
import urllib.error

import pytest

import chains as CH
import export as EX
import desk_people as PE
import proto as P
import reader as RD
import sender as S
from release_world import HOUR, NOW, World

PERSON, CIRCLE = "pe_dana", "tc_friends"
FACT = "Alex plays the cello on weekends."
UUID = "0f0e0d0c-0000-4000-8000-000000000001"


def facts_answer(q: str, kw: dict, texts: dict, expired=()) -> list:
    """What the graph answers desk-export's fact queries from `texts` (uuid -> fact), as tests/frontdesk_core_kit.py's
    does (this file is copied alone into the mutant harness): by uuid, by words (Memgraph's toLower folds Latin letters
    only), each word's count, and their total."""
    low = {k: "".join(c.lower() if c.isascii() else c for c in t) for k, t in texts.items()}
    if "UNWIND $ts" in q:
        return [{"t": x, "n": sum(1 for v in low.values() if x in v)} for x in kw["ts"]]
    if "count(e)" in q:
        return [{"n": len(texts)}]
    if "ts" in kw:
        live = "expired_at IS NULL" in q                # `expired`: facts a newer one replaced (expired_at set)
        return [{"uuid": k, "fact": texts[k]} for k in sorted(texts) if any(x in low[k] for x in kw["ts"])
                and not (live and k in expired)]
    return [{"uuid": k, "fact": texts[k], "envelope": None} for k in kw.get("keys", []) if k in texts]


class FakeDriver:
    def __init__(self, facts=None, entities=None):
        self.facts = facts or {}
        self.entities = entities or []

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **kw):
        if "RELATES_TO" in q:
            return facts_answer(q, kw, self.facts)
        return [{"name": n, "cid": cid, "pid": pid} for n, cid, pid in self.entities]


class Shop:
    def __init__(self, tmp_path):
        self.w = w = World(str(tmp_path / "circles"))
        self.dir = w.dir
        self.state = str(tmp_path / "state")
        w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        w.commit("release", "contours.set", "contours", {"contours": [
            {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
             "deleted": False},
            {"id": "ct_vault", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": True,
             "deleted": False}]})
        w.commit("release", "policy.set", f"policy:{CIRCLE}", {
            "circle": CIRCLE, "contours": ["ct_open", "ct_vault"], "trip_lead_days": 3, "quotes_auto": False,
            "intents": {"status": "quotable", "preference": "quotable"}})
        w.commit("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]})
        self.st_sha = w.content("I mostly cycle to work.")
        w.commit("release", "statement.mark", "statement:st_1", {
            "sha": self.st_sha, "contours": ["ct_open"], "receivers": {"circles": [CIRCLE], "people": []}})
        w.commit("release", "quote.mark", f"quote:edge:{UUID}", {
            "key": f"edge:{UUID}", "sha256": hashlib.sha256(FACT.encode()).hexdigest(), "contours": ["ct_open"],
            "receivers": {"circles": [], "people": [PERSON]}})
        RD.write_json(os.path.join(self.dir, "registry", "names.json"),
                      {"v": 1, "at": NOW, "owner": ["alex"], "others": ["dana", "boris petrovich"], "merged": {}})

    def compute(self, facts=None, keyring=None, separate=frozenset(), entities=()):
        st = self.w.state()
        reg = PE.load_registry(self.dir)
        others, owner = PE.graph_person_names(FakeDriver(entities=list(entities)))
        check = PE.PersonCheck(reg, others, owner)
        return EX.compute(st, self.dir, check, {UUID: {"text": FACT, "envelope": None}} if facts is None else facts,
                          set(separate), keyring)

    def texts(self, out):
        return sorted(r["text"] for r in out["people"].get(PERSON, []))


@pytest.fixture
def shop(tmp_path):
    return Shop(tmp_path)


def test_marked_statements_and_facts_become_rows(shop):
    out = shop.compute()
    assert shop.texts(out) == [FACT, "I mostly cycle to work."]
    st_row = next(r for r in out["people"][PERSON] if r["kind"] == "statement")
    assert st_row["id"] == f"q:{PERSON}:st_1" and P.hx(P.dcbor({"salt": st_row["salt"], "text": st_row["text"]})) \
        == st_row["sha256"]


def test_a_fact_whose_text_changed_has_lapsed(shop):
    out = shop.compute(facts={UUID: {"text": "Alex played the cello once.", "envelope": None}})
    assert shop.texts(out) == ["I mostly cycle to work."] and len(out["lapsed"]) == 1
    assert len(shop.compute(facts={})["lapsed"]) == 1                  # the fact was invalidated or deleted


def test_a_text_that_names_someone_else_is_never_exported(shop):
    """The registry's folded names, and the graph's person nodes, any script."""
    shop.w.content("Дана and I cycle together.")
    sha = shop.w.content("Dana and I cycle together.")
    shop.w.commit("release", "statement.mark", "statement:st_2", {
        "sha": sha, "contours": ["ct_open"], "receivers": {"circles": [CIRCLE], "people": []}})
    assert "Dana and I cycle together." not in shop.texts(shop.compute())
    sha = shop.w.content("I play chess with Mirela on Fridays.")
    shop.w.commit("release", "statement.mark", "statement:st_3", {
        "sha": sha, "contours": ["ct_open"], "receivers": {"circles": [CIRCLE], "people": []}})
    assert "I play chess with Mirela on Fridays." in shop.texts(shop.compute())
    out = shop.compute(entities=[("Mirela", "name:mirela", None), ("Alex", "owner", None)])
    assert "I play chess with Mirela on Fridays." not in shop.texts(out)


def test_receivers_contours_and_hidden_characters(shop):
    """Only the people a mark names; only contours the policy allows; never a text outside canonical form."""
    shop.w.commit("release", "quote.mark", f"quote:edge:{UUID}", {
        "key": f"edge:{UUID}", "sha256": hashlib.sha256(FACT.encode()).hexdigest(), "contours": ["ct_open"],
        "receivers": {"circles": [], "people": ["pe_eve"]}})
    assert FACT not in shop.texts(shop.compute())
    sha = shop.w.content("I like​ tea.")
    shop.w.commit("release", "statement.mark", "statement:st_4", {
        "sha": sha, "contours": ["ct_open"], "receivers": {"circles": [CIRCLE], "people": []}})
    assert all("​" not in t for t in shop.texts(shop.compute()))
    shop.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": [], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"status": "quotable"}})
    assert shop.texts(shop.compute()) == []


def test_separate_storage_needs_the_keyring_and_a_refusal_is_skipped(shop):
    shop.w.commit("release", "quote.mark", f"quote:edge:{UUID}", {
        "key": f"edge:{UUID}", "sha256": hashlib.sha256(FACT.encode()).hexdigest(), "contours": ["ct_vault"],
        "receivers": {"circles": [], "people": [PERSON]}})
    assert FACT not in shop.texts(shop.compute())
    assert FACT in shop.texts(shop.compute(facts={}, keyring={f"edge:{UUID}": FACT}))
    assert FACT not in shop.texts(shop.compute(keyring={}))                # the keyring refused it


def test_a_run_signs_rows_the_sender_accepts(shop):
    st = shop.w.state()
    with pytest.raises(RD.NotReady):
        EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW - 2 * HOUR, shop.state)
    shop.w.commit("release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    r = EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW, shop.state)
    assert r["rows"] == 2
    rel = S.release_state(shop.w.state())
    man = json.load(open(os.path.join(shop.dir, "release", PERSON, "manifest.json")))
    ids = S._signed(man, "manifest", rel, "desk-export")["quotes"]
    pol = rel.policy_for(PERSON)
    for qid in ids:
        name = hashlib.sha256(qid.encode()).hexdigest()
        row = S._signed(json.load(open(os.path.join(shop.dir, "release", PERSON, "quotes", f"{name}.json"))),
                        "row", rel, "desk-export")
        S.any_circle(pol, lambda one, row=row: S._check_quote(row, PERSON, one, rel))   # the sender's own check
    assert not EX.dirty(shop.dir, os.path.join(shop.dir, "nope.json"), NOW + 60_000)
    r = EX.run(shop.dir, FakeDriver({UUID: "Alex played the cello once."}), NOW + 60_000, shop.state)
    assert r["rows"] == 1 and r["lapsed"] == 1 and "questions" not in r   # the lapsed fact is quoted no more,
    assert os.listdir(os.path.join(shop.dir, "digest", "export")) == ["head.cbor"]   # and nothing asks him
    assert EX.dirty(shop.dir, os.path.join(shop.dir, "nope.json"), NOW + 16 * 60_000)
    os.unlink(os.path.join(shop.dir, "registry", "names.json"))
    with pytest.raises(RD.NotReady):                                       # no snapshot: stop, never guess
        EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW + 120_000, shop.state)


def test_the_head_is_published_where_desk_gate_reads_it(shop):
    """desk-gate reads desk-export's head from `release-head/` alone (any file there signed by desk-export): it must
    be there, and a sender that verifies only the gate's chains must take the rows against it."""
    st = shop.w.state()
    with pytest.raises(RD.NotReady):
        EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW - 2 * HOUR, shop.state)
    shop.w.commit("release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW, shop.state)
    assert os.listdir(os.path.join(shop.dir, "release-head")) == ["head.json"]
    rel = S.release_state(CH.verify(shop.dir, chains=S.GATE_CHAINS))
    head_doc = json.load(open(os.path.join(shop.dir, "release-head", "head.json")))
    head = S._signed(head_doc, "head", rel, "desk-export")
    man = S._signed(json.load(open(os.path.join(shop.dir, "release", PERSON, "manifest.json"))), "manifest", rel,
                    "desk-export")
    S._fresh(man, rel, head, NOW, chains=S.GATE_CHAINS)
    assert head["export_seq"] == man["export_seq"]


def test_the_same_logs_make_the_same_rows(shop):
    """§16.1: desk-export rebuilds the same slices from the logs, whatever desk-core wrote elsewhere."""
    a = shop.compute()
    CH.write_atomic(os.path.join(shop.dir, "release", PERSON, "quotes", "planted.json"), b'{"obj": {}}')
    assert shop.compute() == a


class DownDriver(FakeDriver):
    def run(self, q, **kw):
        raise OSError("the graph is down")


def test_without_the_graph_nothing_is_exported_or_lapsed(shop):
    st = shop.w.state()
    try:
        EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW - 2 * HOUR, shop.state)
    except RD.NotReady:
        pass
    shop.w.commit("release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    for driver in (None, DownDriver()):
        with pytest.raises(RD.NotReady):
            EX.run(shop.dir, driver, NOW, shop.state)
        assert not os.path.exists(os.path.join(shop.dir, "digest", "export"))     # no fact marked lapsed
    assert EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW, shop.state)["lapsed"] == 0


def test_a_contour_change_drops_marked_quotes_from_the_export(shop):
    assert shop.texts(shop.compute()) == [FACT, "I mostly cycle to work."]
    shop.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 2, "never_out": False, "quotable_ok": True, "separate_storage": False,
         "deleted": False},
        {"id": "ct_vault", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": True,
         "deleted": False}]})
    assert shop.texts(shop.compute()) == []


def test_a_fact_needs_a_contour_that_allows_quoting_facts(shop):
    shop.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": "ct_open", "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False},
        {"id": "ct_vault", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": True,
         "deleted": False}]})
    assert shop.texts(shop.compute()) == ["I mostly cycle to work."]          # the statement stays, the fact goes


def test_a_statement_whose_content_file_was_changed_is_not_exported(shop):
    path = os.path.join(shop.dir, "log", "content", f"{shop.st_sha}.cbor")
    raw = P.dcbor_decode(open(path, "rb").read())
    CH.write_atomic(path, P.dcbor({"salt": raw["salt"], "text": "I mostly drive to work."}))
    assert shop.texts(shop.compute()) == [FACT]


def test_without_the_definitions_or_a_chain_nothing_is_signed(shop):
    """defs/defs.json is the gateway's, written at its own start, and stack-init makes every chain's folder: what cannot
    be read is never taken as empty, or a contour kept in separate storage would pass for an open one."""
    defs = os.path.join(shop.dir, "defs", "defs.json")
    good = open(defs, "rb").read()
    driver, st = FakeDriver({UUID: FACT}), shop.w.state()
    with pytest.raises(RD.NotReady, match="a mark is missing"):                                  # its first look
        EX.run(shop.dir, driver, NOW - 2 * HOUR, shop.state)
    shop.w.commit("release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    for broken in (None, b"", b"[]", b'{"contours":[1]}'):
        os.unlink(defs) if broken is None else CH.write_atomic(defs, broken)
        with pytest.raises(RD.NotReady, match="the definitions"):
            EX.run(shop.dir, driver, NOW, shop.state)
    CH.write_atomic(defs, good)
    shutil.move(os.path.join(shop.dir, "log", "changes"), os.path.join(shop.dir, "elsewhere"))
    with pytest.raises(RD.NotReady, match="log/changes cannot be read"):
        EX.run(shop.dir, driver, NOW, shop.state)
    assert not os.path.exists(os.path.join(shop.dir, "release-head"))
    shutil.move(os.path.join(shop.dir, "elsewhere"), os.path.join(shop.dir, "log", "changes"))
    EX.run(shop.dir, driver, NOW, shop.state)
    assert os.path.exists(os.path.join(shop.dir, "release-head", "head.json"))


# ------------------------------------------------------------------------------------------------ part rows
WORK = "Alex works as a nurse."


def _set3(shop, parts, circle=CIRCLE):
    """His parts, and his circle signed with policy.set3 ticking `parts` (no fact unticked, no private one ticked)."""
    shop.w.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": c == "ct_vault",
         "deleted": False, "kind": k} for c, k in (("ct_open", "work"), ("ct_vault", "work"),
                                                   ("ct_hobby", "interests"))]})
    shop.w.commit("release", "policy.set3", f"policy:{circle}", {
        "circle": circle, "parts": sorted(parts), "facts_off": None, "facts_on": None})


def _want(words=("alex",), person=None, ask="ak_AAAAAAAAAAAAAAAA", at=1, text="Alex?"):
    """desk-core's want for one open question of the person (frontdesk/wants.py): its words pick his facts."""
    return [{"v": 2, "ask": ask, "person": person or PERSON, "words": list(words), "text": text, "at": at}]


def _labels(C, items):
    """The labeller's snapshot as export.part_labels reads it: the owner's definitions and one row per fact."""
    defs = C.defs_from({"seq": 1, "floors": {"chats": []}, "contours": [
        {"id": c, "name": c, "version": 1} for c in ("ct_open", "ct_vault", "ct_hobby")]})
    rows, at = {}, {}
    for i, (uuid, text, contours, tier, never, mo) in enumerate(items):
        rows[("edge", uuid)] = C.Row("edge", uuid, C.sha256(text), [[c, 0.9] for c in contours],
                                     {c: 1 for c in contours}, 0, "chats", mentions_others=mo, tier=tier, never=never)
        at[uuid] = i
    return defs, rows, at


def test_a_ticked_automatic_part_shares_with_no_floor_step_and_his_own_floors_still_hold(shop):
    """The owner, 2026-12-21: "no-one will label anything, do that automatically". A fact of an automatic part (a
    label row by "auto", graph-tools/contour_parts.py) whose source has no confirmed floor is read as having none:
    once his circle ticks the part (signed name and kind), it goes, with no Memory ▸ Where things come from step. A
    model label of such a source stays unsorted; a floor he set still adds its part (a never-shared one keeps the fact
    in); a password or a login still stays out."""
    import dataclasses
    C = EX.contours_rule()
    items = [("u-auto", WORK, ["ct_open"], 1, [], False),
             ("u-model", "Alex leads the night shift.", ["ct_open"], 1, [], False),
             ("u-money", "Alex earns more since the spring.", ["ct_open"], 1, ["credentials"], False),
             ("u-held", "Alex works in the east wing.", ["ct_open"], 1, [], False)]
    defs, rows, at = _labels(C, items)
    defs = dataclasses.replace(defs, floors={"ward": ["ct_vault"]})          # "chats" never confirmed; "ward" is
    defs.contours["ct_vault"] = dataclasses.replace(defs.contours["ct_vault"], never_out=True)
    src = {"u-auto": "chats", "u-model": "chats", "u-money": "chats", "u-held": "ward"}
    rows = {k: dataclasses.replace(r, source=src[k[1]], by="" if k[1] == "u-model" else "auto")
            for k, r in rows.items()}
    facts = {u: {"text": t, "envelope": None} for u, t, *_ in items}
    check = PE.PersonCheck(PE.load_registry(shop.dir), *PE.graph_person_names(FakeDriver()))
    _set3(shop, ["ct_open"])
    rel = S.release_state(shop.w.state())
    got = [r["text"] for r in EX.compute_parts(rel, C, (defs, rows, at), facts, check, set(), _want())[0].get(PERSON, [])]
    assert got == [WORK]


def test_part_rows_are_his_sorted_facts_in_a_part_his_circle_ticks_and_never_a_private_one_unticked(shop):
    """For a circle signed with policy.set3, desk-export signs each fact the labeller sorted into a part that circle
    ticks, whatever its tier, no password or login (ticks.starts_unticked) unless ticked by itself, and not in separate
    storage; the newest first. A fact that names someone else is one too: "Where do you know Dana from?" is answered
    from the parts his circles share (the owner, 2026-12-21), and every draft from it waits for his approval. A circle
    signed with policy.set gets none; a fact labelled before the labeller asked its tier gets none either."""
    C = EX.contours_rule()
    items = [("u-general", WORK, ["ct_open"], 1, [], False),
             ("u-specific", "Alex leads the night shift this month.", ["ct_open"], 2, [], False),
             ("u-money", "Alex earns more since the spring.", ["ct_open"], 1, ["credentials"], False),
             ("u-others", "Alex works with a friend.", ["ct_open"], 1, [], True),
             ("u-vault", "Alex keeps the ward keys.", ["ct_vault"], 1, [], False),
             ("u-named", "Alex works with Dana.", ["ct_open"], 1, [], False),
             ("u-hobby", "Alex rows on the river.", ["ct_open", "ct_hobby"], 1, [], False),
             ("u-old", "Alex works nights.", ["ct_open"], None, None, False),
             ("u-moved", "Alex works days.", ["ct_open"], 1, [], False)]
    labels = _labels(C, items)
    facts = {u: {"text": t, "envelope": None} for u, t, *_ in items}
    facts["u-general"]["since"] = "2020-11-05"                 # told to the drafter with the fact
    facts["u-moved"] = {"text": "Alex works days and nights.", "envelope": None}     # changed since it was labelled
    reg = PE.load_registry(shop.dir)
    check = PE.PersonCheck(reg, *PE.graph_person_names(FakeDriver()))

    def texts():
        rel = S.release_state(shop.w.state())
        out, _ = EX.compute_parts(rel, C, labels, facts, check, set(), _want())
        return sorted(r["text"] for r in out.get(PERSON, []))

    assert texts() == []                                           # policy.set: no part rows
    _set3(shop, ["ct_hobby"])
    assert texts() == ["Alex rows on the river."]                  # one of its parts ticked is enough
    _set3(shop, ["ct_open"])
    assert texts() == sorted(["Alex rows on the river.", "Alex works with Dana.", "Alex works with a friend.",
                              "Alex leads the night shift this month.", WORK])
    rel = S.release_state(shop.w.state())
    [row] = [r for r in EX.compute_parts(rel, C, labels, facts, check, set(), _want())[0][PERSON]
             if r["text"] == WORK]
    assert row == {"v": 1, "k": "part", "id": f"p:{PERSON}:edge:u-general", "person": PERSON, "key": "edge:u-general",
                   "contours": ["ct_open"], "tier": 1, "never": [], "private": False, "text": WORK,
                   "sha256": C.sha256(WORK), "since": "2020-11-05", "ended": None}


def test_no_part_row_comes_from_a_part_never_shared_deleted_or_in_separate_storage(shop):
    """desk-export signs no part row of a part in separate storage, one the owner's definitions mark never shared,
    or one the newest contours.set marks never shared or deleted: the policy the senders read leaves it out, and
    desk-export checks the part again whatever policy names it."""
    C = EX.contours_rule()
    items = [("u-open", WORK, ["ct_open"], 1, [], False),
             ("u-vault", "Alex keeps the ward keys.", ["ct_vault"], 1, [], False)]
    labels = _labels(C, items)
    facts = {u: {"text": t, "envelope": None} for u, t, *_ in items}
    check = PE.PersonCheck(PE.load_registry(shop.dir), *PE.graph_person_names(FakeDriver()))
    _set3(shop, ["ct_open", "ct_vault"])

    def texts(rel=None, labels=labels, separate=frozenset()):
        rel = rel or S.release_state(shop.w.state())
        return sorted(r["text"] for r in EX.compute_parts(rel, C, labels, facts, check, set(separate), _want())[0]
                      .get(PERSON, []))

    assert texts() == sorted([WORK, "Alex keeps the ward keys."])
    assert texts(separate={"ct_vault"}) == [WORK]                  # separate storage: the keyring's, never a part row
    defs, rows, at = labels
    never = C.defs_from({"seq": 1, "floors": {"chats": []}, "contours": [
        {"id": c, "name": c, "version": 1, "never_out": c == "ct_open"} for c in ("ct_open", "ct_vault", "ct_hobby")]})
    assert texts(labels=(never, rows, at)) == ["Alex keeps the ward keys."]       # his definitions: never shared
    for flag in ("never_out", "deleted"):
        rel = S.release_state(shop.w.state())
        signed = rel.policy_for(PERSON)
        rel.contours["ct_open"] = {**rel.contours["ct_open"], flag: True}
        assert "ct_open" not in rel.policy_for(PERSON)["parts"], flag
        rel.policy_for = lambda person, ask=None: signed           # a policy that names it all the same
        assert texts(rel) == ["Alex keeps the ward keys."], flag


def test_a_run_signs_part_rows_the_drafters_check_accepts(shop, tmp_path):
    """export.run reads labels/labels.db and defs/defs.json, signs each part row into release/<person>/parts/ and
    lists it in the manifest; sender.check_part_row (the proxy's and desk-core's check) takes every one."""
    C = EX.contours_rule()
    _set3(shop, ["ct_open"])
    st = shop.w.state()
    with pytest.raises(RD.NotReady):
        EX.run(shop.dir, FakeDriver({UUID: FACT}), NOW - 2 * HOUR, shop.state)
    shop.w.commit("release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    os.makedirs(os.path.join(shop.dir, "labels"), exist_ok=True)
    con = __import__("sqlite3").connect(os.path.join(shop.dir, "labels", "labels.db"))
    con.executescript(C.SCHEMA)
    C.add_tier_columns(con)
    con.execute("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                "states_detail, source, episodes, at, labelled_at, tier, never) "
                "VALUES ('edge', 'u-general', ?, '[[\"ct_open\", 0.9]]', 'model', 0.9, '{\"ct_open\": 1}', 0, 0, 0, "
                "'chats', '[]', 1, 1, 1, '[]')", (C.sha256(WORK),))
    con.commit()
    con.close()
    RD.write_json(os.path.join(shop.dir, "defs", "defs.json"), {"seq": 1, "floors": {"chats": []}, "contours": [
        {"id": "ct_open", "name": "Work", "version": 1}]})
    r = EX.run(shop.dir, FakeDriver({UUID: FACT, "u-general": WORK}), NOW, shop.state)
    assert r["parts"] == 0                                         # no open question: no part row
    import wants as WN
    WN.write(shop.dir, "ak_AAAAAAAAAAAAAAAA", PERSON, ["what", "nurse"], NOW - 5)
    r = EX.run(shop.dir, FakeDriver({UUID: FACT, "u-general": WORK}), NOW, shop.state)
    assert r["parts"] == 1
    rel = S.release_state(shop.w.state())
    man = S._signed(json.load(open(os.path.join(shop.dir, "release", PERSON, "manifest.json"))), "manifest", rel,
                    "desk-export")
    assert man["asked"] == {"ak_AAAAAAAAAAAAAAAA": NOW - 5}       # what desk-core waits for before it drafts
    head = S._signed(json.load(open(os.path.join(shop.dir, "release-head", "head.json"))), "head", rel, "desk-export")
    assert man["parts"] == [f"p:{PERSON}:edge:u-general"]
    name = hashlib.sha256(man["parts"][0].encode()).hexdigest()
    doc = json.load(open(os.path.join(shop.dir, "release", PERSON, "parts", f"{name}.json")))
    obj = S.check_draft_row(doc, PERSON, rel.policy_for(PERSON), rel, None, head, NOW)
    assert obj["text"] == WORK and obj["tier"] == 1


def test_a_fact_is_found_by_the_questions_meaning_and_this_years_comes_before_an_old_one(shop):
    """"Which car do you drive?": no fact holds "car", and one says "Porsche". The nearest facts by meaning come in with
    those found by words, a recent one before an old one of the same place; an unticked, an unimportant and a private
    one stay out as ever; and each question gets its own rows, never another's."""
    C = EX.contours_rule()
    items = [("u-old", "Alex drives a blue Passat.", ["ct_open"], 1, [], False),
             ("u-new", "Alex bought a Porsche.", ["ct_open"], 1, [], False),
             ("u-hobby", "Alex rows a boat.", ["ct_hobby"], 1, [], False),
             ("u-code", "Alex opens the garage with 0000.", ["ct_open"], 1, ["credentials"], False),
             ("u-tea", "Alex likes green tea.", ["ct_open"], 1, [], False)]
    labels = _labels(C, items)
    facts = {u: {"text": t, "envelope": None, "since": d} for (u, t, *_), d in
             zip(items, ("2015-05-01", "2026-10-02", None, None, None))}
    _set3(shop, ["ct_open"])
    rel = S.release_state(shop.w.state())
    check = PE.PersonCheck(PE.load_registry(shop.dir), *PE.graph_person_names(FakeDriver()))
    car, tea = "ak_AAAAAAAAAAAAAAAA", "ak_BBBBBBBBBBBBBBBB"
    wants = _want(("drive",), ask=car) + _want(("green",), ask=tea)
    near = {car: {"u-hobby": 0, "u-code": 1, "u-new": 2, "u-old": 3}}
    now = 1798000000000                                          # December 2026
    rows, picked = EX.compute_parts(rel, C, labels, facts, check, set(), wants, near=near, now=now)
    ids = {k: [i.rsplit(":", 1)[1] for i in v] for k, v in picked[PERSON].items()}
    assert ids == {car: ["u-old", "u-new"], tea: ["u-tea"]}      # both by words and meaning: before the one by meaning
    assert sorted(r["key"] for r in rows[PERSON]) == ["edge:u-new", "edge:u-old", "edge:u-tea"]
    _, picked = EX.compute_parts(rel, C, labels, facts, check, set(), _want(("vehicle",), ask=car), near=near, now=now)
    assert [i.rsplit(":", 1)[1] for i in picked[PERSON][car]] == ["u-new", "u-old"]
    swapped = {car: {"u-old": 0, "u-new": 1}}                    # nearly the same place: the recent one first
    _, picked = EX.compute_parts(rel, C, labels, facts, check, set(), _want(("vehicle",), ask=car), near=swapped, now=now)
    assert [i.rsplit(":", 1)[1] for i in picked[PERSON][car]] == ["u-new", "u-old"]
    _, picked = EX.compute_parts(rel, C, labels, facts, check, set(), _want(("vehicle",), ask=car), now=now)
    assert picked[PERSON][car] == []                             # no search by meaning: by words alone


def test_facts_that_still_hold_come_before_one_that_is_over_and_a_repeat_is_picked_once(shop, monkeypatch):
    """A draft called a car he sold his own. One that is over is read after those that still hold, so with few places
    it gives way, and the same words said again take no second place."""
    C = EX.contours_rule()
    texts = {"u-sold": "Alex drives a Passat.", "u-now": "Alex drives a Porsche.", "u-again": "Alex drives a  porsche",
             "u-boat": "Alex rows a boat."}
    labels = _labels(C, [(u, t, ["ct_open"], 1, [], False) for u, t in texts.items()])
    facts = {u: {"text": t, "since": "2026-01-02", "ended": "2026-10-02" if u == "u-sold" else None}
             for u, t in texts.items()}
    _set3(shop, ["ct_open"])
    check = PE.PersonCheck(PE.load_registry(shop.dir), *PE.graph_person_names(FakeDriver()))
    ask = "ak_AAAAAAAAAAAAAAAA"

    def picked():
        _, got = EX.compute_parts(S.release_state(shop.w.state()), C, labels, facts, check, set(), _want((), ask=ask),
                                  near={ask: {u: i for i, u in enumerate(texts)}}, now=1798000000000)
        return [i.rsplit(":", 1)[1] for i in got[PERSON][ask]]
    assert picked() == ["u-now", "u-boat", "u-sold"]             # still there for "what did you drive before?"
    monkeypatch.setattr(EX, "PART_ROWS_PER_ASK", 2)
    assert picked() == ["u-now", "u-boat"]


def test_a_fact_in_another_language_than_his_front_desks_is_picked_too(shop):
    """His front desk speaks English and most of his facts are not in it ("Купил Порше"): the drafter reads them all."""
    C = EX.contours_rule()
    texts = {"u-ru": "Алекс купил Порше.", "u-mix": "Alex drives a Порше.", "u-en": "Alex bought a Porsche.",
             "u-link": "Алекс продаёт Порше на https://x.example", "u-hidden": "Алекс купил\u202e Порше."}
    labels = _labels(C, [(u, t, ["ct_open"], 1, [], False) for u, t in texts.items()])
    _set3(shop, ["ct_open"])
    check = PE.PersonCheck(PE.load_registry(shop.dir), *PE.graph_person_names(FakeDriver()))
    ask = "ak_AAAAAAAAAAAAAAAA"
    rows, _ = EX.compute_parts(S.release_state(shop.w.state()), C, labels, {u: {"text": t} for u, t in texts.items()}, check,
                               set(), _want((), ask=ask), near={ask: {u: i for i, u in enumerate(texts)}})
    assert sorted(r["key"] for r in rows[PERSON]) == ["edge:u-en", "edge:u-mix", "edge:u-ru"]


def test_the_embedder_is_asked_for_the_questions_and_a_missing_one_stops_nothing(capsys):
    sent = []

    def answers(req, timeout):
        sent.append((req.full_url, json.loads(req.data), timeout))
        return io.BytesIO(json.dumps({"data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]}).encode())
    wants = _want(ask="ak_AAAAAAAAAAAAAAAA", text="Which car?") + _want(ask="ak_BBBBBBBBBBBBBBBB", text="Which tea?")
    assert EX.question_vectors(wants, "http://embedder:8000/v1/embeddings", answers) == {
        "ak_AAAAAAAAAAAAAAAA": [1.0, 0.0], "ak_BBBBBBBBBBBBBBBB": [0.0, 1.0]}          # by index, not by place
    assert sent == [("http://embedder:8000/v1/embeddings", {"model": "voyage-4-nano", "input": ["Which car?", "Which tea?"]},
                     EX.EMBED_TIMEOUT_S)]

    def down(req, timeout):
        raise urllib.error.URLError("no such host")
    for bad in (down, lambda req, timeout: io.BytesIO(b"busy"), lambda req, timeout: io.BytesIO(b'{"data": [{}]}')):
        assert EX.question_vectors(wants, None, bad) == {}
    assert capsys.readouterr().out.count("picked by words alone") == 3
    assert EX.question_vectors(_want(text=""), None, down) == {}                       # nothing to ask


class NearDriver(FakeDriver):
    def run(self, q, **kw):
        if "vector_search" in q:
            assert "edge.expired_at IS NULL" in q and kw == {"k": EX.NEAR, "v": [1.0, 0.0]}
            return [{"uuid": "u-b", "fact": "Alex bought a Porsche.", "since": "2026-10-02T00:00:00+00:00", "ended": None},
                    {"uuid": "u-a", "fact": "Alex drives a Passat.", "since": None, "ended": None}]
        raise AssertionError(q)


def test_the_nearest_facts_keep_their_order_and_no_index_is_no_error():
    got = EX.graph_nearest(NearDriver(), [1.0, 0.0])
    assert {k: (v["near"], v["since"]) for k, v in got.items()} == {"u-b": (0, "2026-10-02"), "u-a": (1, None)}
    assert EX.graph_nearest(DownDriver(), [1.0, 0.0]) == {}


def test_rows_for_someone_in_two_circles_go_through_each_circle_that_ticks_them(shop):
    """Circles are independent sets. A quote marked for one circle goes to its members only where that circle itself
    has its part on; another circle of theirs with the part on does not carry it. A fact goes through any one of his
    circles that ticks one of its parts: he gets the union."""
    w = shop.w
    w.commit("release", "policy.set", "policy:tc_rowing", {
        "circle": "tc_rowing", "contours": ["ct_open"], "trip_lead_days": 3, "quotes_auto": False,
        "intents": {"status": "quotable"}})
    w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": [], "trip_lead_days": 3, "quotes_auto": False, "intents": {"status": "quotable"}})
    w.commit("release", "circle.members", "members:tc_rowing", {"circle": "tc_rowing", "people": [PERSON]})
    # st_1 is marked for CIRCLE, which has ct_open off; the fact names the person, so tc_rowing carries it
    assert shop.texts(shop.compute()) == [FACT]
    w.commit("release", "statement.mark", "statement:st_1", {
        "sha": shop.st_sha, "contours": ["ct_open"], "receivers": {"circles": ["tc_rowing"], "people": []}})
    assert shop.texts(shop.compute()) == [FACT, "I mostly cycle to work."]
    C = EX.contours_rule()
    items = [("u-work", WORK, ["ct_open"], 1, [], False),
             ("u-hobby", "Alex rows on the river.", ["ct_hobby"], 1, [], False),
             ("u-both", "Alex rows with the night shift.", ["ct_open", "ct_hobby"], 1, [], False)]
    labels = _labels(C, items)
    facts = {u: {"text": t, "envelope": None} for u, t, *_ in items}
    _set3(shop, ["ct_open"])
    _set3(shop, ["ct_hobby"], circle="tc_rowing")
    check = PE.PersonCheck(PE.load_registry(shop.dir), *PE.graph_person_names(FakeDriver()))
    rel = S.release_state(w.state())
    got = sorted(r["text"] for r in EX.compute_parts(rel, C, labels, facts, check, set(), _want())[0][PERSON])
    assert got == ["Alex rows on the river.", "Alex rows with the night shift.", WORK]
