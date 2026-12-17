# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/draftcheck.py (docs/CIRCLES.md §7.6; §16.3 "draft-check"): only owner-signed texts get a verdict, a
body naming someone else or touching a hidden item is held, the detail is sealed and never holds the overlap, and the
false-hold rate on ordinary answers stays low. Invented corpus, names and texts only."""
import json
import os
import shutil
import sqlite3

import pytest

import canonical as CN
import draftcheck as DC
import desk_people as PE
import proto as P
import reader as RD
import sender as S
from release_world import NOW, World, det, key

FACTS = [("f-open", "Alex restores old sailing boats in the harbour workshop."),
         ("f-never", "Alex attends the quarterly cardiology checkup at Westbrook clinic.")]


class FakeDriver:
    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **kw):
        if "RELATES_TO" in q:
            return [{"uuid": u, "fact": f} for u, f in FACTS]
        return []


class Desk:
    def __init__(self, tmp_path):
        self.w = w = World(str(tmp_path / "circles"))
        self.dir = w.dir
        self.vault = str(tmp_path / "vault")
        os.makedirs(self.vault)
        with open(os.path.join(self.vault, "garden.md"), "w", encoding="utf-8") as f:
            f.write("Notes on the balcony tomatoes and the watering rota.\n")
        w.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
        w.commit("release", "contours.set", "contours", {"contours": [
            {"id": "ct_hobby", "version": 1, "never_out": False, "quotable_ok": True, "separate_storage": False,
             "deleted": False},
            {"id": "ct_health", "version": 1, "never_out": True, "quotable_ok": False, "separate_storage": False,
             "deleted": False}]})
        RD.write_json(os.path.join(self.dir, "registry", "names.json"),
                      {"v": 1, "at": NOW, "owner": ["alex"], "others": ["mirela", "boris petrovich"], "merged": {}})
        os.makedirs(os.path.join(self.dir, "labels"), exist_ok=True)
        db = sqlite3.connect(os.path.join(self.dir, "labels", "labels.db"))
        db.execute("CREATE TABLE label (kind TEXT, key TEXT, sha256 TEXT, contours TEXT, by TEXT, conf REAL, "
                   "contour_v INTEGER, mentions_others INTEGER, states_detail INTEGER, source TEXT, labelled_at REAL)")
        db.execute("INSERT INTO label VALUES ('edge','f-open','',?,'model',0.9,1,0,0,'',0)", (json.dumps(["ct_hobby"]),))
        db.execute("INSERT INTO label VALUES ('edge','f-never','',?,'model',0.9,1,0,0,'',0)",
                   (json.dumps(["ct_health"]),))
        db.commit()
        db.close()
        st = w.state()
        try:
            RD.open_logs(self.dir, "draft-check", NOW - 7_200_000)
        except RD.NotReady:
            pass
        w.commit("release", "heads.accept", "heads.accept",
                 {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})

    def submit(self, ask, text, signer=None, sha=None, op="draft.check"):
        env = self.w.envelope(op, signer)
        leaf = {"t": "text", "salt": self.w.b64("t"), "sha256": sha or CN.body_sha256(text)}
        signed = self.w.sign_leaves(env, [leaf], signer)
        RD.write_json(os.path.join(self.dir, "check-in", f"{ask}.json"),
                      {"signed": signed, "text": text, "lang": "en", "owner_lang": "en", "asker_lang": "en",
                       "ask": ask})

    def run(self):
        return DC.run(self.dir, FakeDriver(), self.vault, NOW)

    def verdict(self, ask):
        path = os.path.join(self.dir, "check-out", f"{ask}.json")
        if not os.path.exists(path):
            return None
        s = json.load(open(path))
        obj = S._signed(s, "verdict", S.release_state(self.w.state()), "draft-check")
        detail = P.dcbor_decode(P.open_sealed(det("w:audit"), "verdict", obj["detail"]))
        return obj, detail, open(path).read()


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def test_only_owner_signed_texts_get_a_verdict(desk):
    desk.submit("ak_ok", "Happy to meet on Friday!")
    desk.submit("ak_core", "Happy to meet on Friday!", signer=desk.w.comp["desk-core"])
    desk.submit("ak_other", "Happy to meet on Friday!", sha="00" * 32)
    desk.submit("ak_op", "Happy to meet on Friday!", op="preview")
    r = desk.run()
    assert r["checked"] == 1
    assert desk.verdict("ak_ok")[0]["class"] == "proceed"
    assert all(desk.verdict(a) is None for a in ("ak_core", "ak_other", "ak_op"))


def test_naming_someone_else_is_held(desk):
    desk.submit("ak_1", "Mirela says hi, see you soon.")
    desk.run()
    obj, detail, _ = desk.verdict("ak_1")
    assert obj["class"] == "held" and detail["names"] == ["mirela"]


def test_touching_a_never_out_item_is_held_and_the_overlap_never_leaves(desk):
    desk.submit("ak_1", "I go to the quarterly cardiology checkup that week.")
    desk.submit("ak_2", "I restore old sailing boats on weekends.")
    desk.run()
    obj, detail, raw = desk.verdict("ak_1")
    assert obj["class"] == "held" and detail["hidden"] == 1 and detail["contours"] == ["ct_health"]
    assert "cardiology" not in raw and "cardiology" not in json.dumps(detail)
    obj, detail, _ = desk.verdict("ak_2")
    assert obj["class"] == "proceed" and detail["contours"] == ["ct_hobby"]


def test_a_body_outside_canonical_form_or_without_a_registry_fails(desk):
    desk.submit("ak_1", "Hi​ there")
    desk.run()
    assert desk.verdict("ak_1")[0]["class"] == "failed"
    os.unlink(os.path.join(desk.dir, "registry", "names.json"))
    desk.submit("ak_2", "See you soon.")
    desk.run()
    assert desk.verdict("ak_2")[0]["class"] == "failed"


def test_a_revoked_device_cannot_ask_for_a_verdict(desk):
    mac = key("w:mac-dc")
    kid = P.key_id(P.pub_of(mac))
    desk.w.commit("approvers", "approver.add", kid, {"key": kid, "pub": P.pub_of(mac), "kind": "hardware"})
    desk.submit("ak_1", "See you soon.", signer=mac)
    desk.w.commit("approvers", "approver.revoke", kid, {"key": kid})
    st = desk.w.state()
    desk.w.commit("release", "heads.accept", "heads.accept",
                  {"heads": st.heads, "seqs": {c: st.seq(c) for c in P.CHAINS}})
    desk.run()
    assert desk.verdict("ak_1") is None


ORDINARY = ["Sure, Friday works for me.", "Sorry, I'm busy that week.", "Let's talk next month.",
            "Thanks for asking! Not this time.", "I'd love to, send me the details.", "Can we do Saturday instead?",
            "I'm away until the 20th, back after that.", "Yes, see you there!", "Maybe, let me check and get back.",
            "Good question, I don't know yet.", "Happy birthday! Have a great day.", "I can join for an hour.",
            "Please go ahead without me.", "I'll bring something to eat.", "That sounds like a great plan.",
            "Not sure, ask me again next week.", "I usually work from home on Mondays.", "Coffee would be nice.",
            "I'm out of town this weekend.", "Count me in."]


def test_the_false_hold_rate_on_ordinary_answers_stays_low(desk):
    """§16.3: the false-hold rate on the owner's own answers stays below the threshold (here 5%, invented)."""
    for i, t in enumerate(ORDINARY):
        desk.submit(f"ak_{i}", t)
    desk.run()
    held = sum(desk.verdict(f"ak_{i}")[0]["class"] != "proceed" for i in range(len(ORDINARY)))
    assert held / len(ORDINARY) <= 0.05


def test_rare_word_grams_use_the_owners_corpus_statistics():
    class Stats:
        def common(self, w):
            return w in {"the", "and", "with", "old"}
    c = DC.Corpus([("note", "a.md", "We sailed the old boats with friends")], Stats())
    assert c.grams("the old boats") == []                        # only one rare word
    assert DC.Corpus([("note", "a.md", "x")], None).grams("sailing boats harbour") == ["sailing boats harbour"]
    check = PE.PersonCheck({"owner": ["alex"], "others": ["alex", "mirela"]})
    assert not check.names_someone("Alex is here") and check.names_someone("MIRELA is here")


class DownDriver(FakeDriver):
    def run(self, q, **kw):
        raise OSError("the graph is down")


class FactsDownDriver(FakeDriver):
    """Person nodes read, then the facts query fails."""

    def run(self, q, **kw):
        if "RELATES_TO" in q:
            raise OSError("the graph went down")
        return []


def test_without_the_graph_or_the_vault_nothing_proceeds(desk):
    """draft-check compares against the owner's data; when it cannot read it, a body is never called clean."""
    body = "Happy to meet on Friday!"
    for i, (driver, vault, reason) in enumerate(((None, desk.vault, "no_graph"),
                                                 (FakeDriver(), None, "no_vault"),
                                                 (FakeDriver(), desk.vault + "-gone", "no_vault"),
                                                 (DownDriver(), desk.vault, "no_graph"),
                                                 (FactsDownDriver(), desk.vault, "no_graph"))):
        desk.submit(f"ak_{i}", body)
        DC.run(desk.dir, driver, vault, NOW)
        obj, detail, _ = desk.verdict(f"ak_{i}")
        assert obj["class"] == "failed" and detail == {"reason": reason}, (i, detail)
    desk.submit("ak_ok", body)
    desk.run()
    assert desk.verdict("ak_ok")[0]["class"] == "proceed"


def test_an_unsorted_item_it_touches_holds_the_body(desk):
    """A fact with no label row at all is unsorted (§5.1): a body that shares its rare words is held."""
    global FACTS
    saved = list(FACTS)
    FACTS.append(("f-bare", "Alex can restore antique harmoniums at Wexcombe."))
    try:
        desk.submit("ak_u", "I restore antique harmoniums now and then.")
        desk.run()
        obj, detail, _ = desk.verdict("ak_u")
        assert obj["class"] == "held" and detail["hidden"] == 1 and detail["touched"] == 1
    finally:
        FACTS[:] = saved


def test_without_the_calendar_folder_nothing_proceeds_and_an_empty_one_is_no_fetch_yet(desk):
    """A folder it cannot see is not an empty calendar: the body might say what stands in it. No fetch yet is fine."""
    d = os.path.join(desk.dir, "calendar")
    shutil.move(d, d + "-gone")
    desk.submit("ak_c", "Happy to meet on Friday!")
    desk.run()
    obj, detail, _ = desk.verdict("ak_c")
    assert obj["class"] == "failed" and detail == {"reason": "no_calendar"}, detail
    os.makedirs(d)
    desk.submit("ak_d", "Happy to meet on Friday!")
    desk.run()
    assert desk.verdict("ak_d")[0]["class"] == "proceed"
