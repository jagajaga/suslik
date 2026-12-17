# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/export.py, desk-export (docs/CIRCLES.md §7.4, §5.6; §16.1 "desk-export rebuilds the same slices", §16.3
"Hidden data"): quote rows only, each bound to an owner-signed hash, for the people the owner marked them for, never
naming anyone else. A stand-in for the graph's Bolt session; invented names and texts only."""
import hashlib
import json
import os
import shutil

import pytest

import app_signing as A
import chains as CH
import export as EX
import desk_people as PE
import proto as P
import reader as RD
import sender as S
from release_world import HOUR, NOW, World, det

PERSON, CIRCLE = "pe_dana", "tc_friends"
FACT = "Alex plays the cello on weekends."
UUID = "0f0e0d0c-0000-4000-8000-000000000001"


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
            return [{"uuid": k, "fact": self.facts[k], "envelope": None} for k in kw["keys"] if k in self.facts]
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


def test_a_widen_naming_an_intent_and_a_contour_exports_nothing(shop):
    """desk-export reads the senders' fold: a person whose only right to quotes is a widen that names both an intent
    and a contour gets no row; the two signed apart give it."""
    shop.w.commit("release", "policy.set", f"policy:{CIRCLE}", {
        "circle": CIRCLE, "contours": [], "trip_lead_days": 3, "quotes_auto": False, "intents": {}})

    def widen(n, intent, contour):
        shop.w.commit("release", "policy.widen", f"widen:{PERSON}:{n}", {
            "person": PERSON, "intent": intent, "contour": contour, "precision": intent and "quotable",
            "from_ask": None, "once": False, "void": False})
        return shop.texts(shop.compute())

    assert widen("both", "status", "ct_open") == []
    assert widen("intent", "status", None) == []
    assert widen("contour", None, "ct_open") == [FACT, "I mostly cycle to work."]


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
        S._check_quote(row, PERSON, pol, rel)                              # the sender's own check passes
    assert not EX.dirty(shop.dir, os.path.join(shop.dir, "nope.json"), NOW + 60_000)
    r = EX.run(shop.dir, FakeDriver({UUID: "Alex played the cello once."}), NOW + 60_000, shop.state)
    assert r["rows"] == 1 and r["lapsed"] == 1 and r["questions"] == 1   # the lapsed fact goes to the digest
    d = os.path.join(shop.dir, "digest", "export")
    (name,) = (f for f in os.listdir(d) if f != "head.cbor")
    sealed = P.dcbor_decode(open(os.path.join(d, name), "rb").read())["sealed"]
    q = P.dcbor_decode(P.open_sealed(det("w:audit"), "digest", sealed))
    assert A.digest_code("desk-export", q) == "ok", q                      # what the apps refuse is never asked (§15)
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
    state = S.SenderState(rel=rel, heads={"desk-export": head_doc}, channel="link", asks={}, chains=S.GATE_CHAINS)
    head = S._head(state, "desk-export")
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
