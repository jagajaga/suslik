# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/contour_seal.py and sealed_store.py: moving the owner's separately kept contours out of the main graph
(docs/CIRCLES.md §11, §18 step 6), with the real keyring over its sockets. Invented data only."""
import json
import time
import os
import pathlib
import sqlite3

import pytest

import contours as C
import keyring_client as KC
import krcli
import krserver
import sealed_store as S
from contour_seal import SealError, Sealer, separate_of
from krstore import Keyring

H, M, W = "ct_health0", "ct_money00", "ct_work0000"
TEXT = {
    ("edge", "f-health"): "Owner's blood test CANARY-H1 was fine",
    ("edge", "f-work"): "Owner leads the invented planning meeting",
    ("edge", "f-from-ep"): "Owner booked a follow-up",               # a fact of a Health conversation
    ("edge", "f-unsure"): "Owner mentioned an invoice CANARY-M2",      # Money only at 0.4: unsure, still sealed
    ("episode", "ep-health"): "A chat with the clinic CANARY-H3",
    ("edge", "f-nolabel"): "Owner went somewhere",
}


def defs_json(path, separate=(H, M)):
    d = {"seq": 3, "contours": [{"id": c, "name": c, "version": 1, "created_seq": 1, "origin": "proposal",
                                 "separate_storage": c in separate} for c in (H, M, W)],
         "floors": {"tg_": []}}
    path.write_text(json.dumps(d))


def labels_db(cdir):
    os.makedirs(cdir / "labels", exist_ok=True)
    con = sqlite3.connect(cdir / "labels" / "labels.db")
    con.executescript(C.SCHEMA)
    rows = [("edge", "f-health", [[H, 0.9]], []), ("edge", "f-work", [[W, 0.9]], []),
            ("edge", "f-from-ep", [[W, 0.9]], ["ep-health"]), ("edge", "f-unsure", [[W, 0.9], [M, 0.4]], []),
            ("episode", "ep-health", [[H, 0.95]], [])]
    for kind, key, cs, eps in rows:
        con.execute("INSERT INTO label VALUES (?, ?, ?, ?, 'model', 0.9, ?, 1, 0, 0, 'tg_', ?, 0, 1)",
                    (kind, key, C.sha256(TEXT[(kind, key)]), json.dumps(cs), json.dumps({H: 1, M: 1, W: 1}), json.dumps(eps)))
    con.commit()
    con.close()


class Graph:
    def __init__(self):
        self.items = {k: {"key": k[1], "text": t, "embedding": [0.5, 0.25], "g": "tg_1"} for k, t in TEXT.items()}
        self.deleted = []

    def fetch(self, kind, keys):
        return {k: dict(self.items[(kind, k)]) for k in keys if (kind, k) in self.items}

    def delete(self, kind, keys):
        for k in keys:
            self.items.pop((kind, k), None)
            self.deleted.append((kind, k))
        return len(keys)


@pytest.fixture
def setup(tmp_path, socket_dir):
    cdir = tmp_path / "circles"
    (cdir / "defs").mkdir(parents=True)
    defs_json(cdir / "defs" / "defs.json")
    labels_db(cdir)
    kr = Keyring(str(tmp_path / "kr"), defs_path=str(cdir / "defs" / "defs.json"))
    kr.init_master()
    for c in (H, M):
        kr.set_grant("component:contour-seal", c, False)
        kr.set_grant("component:desk-export", c, True)
    svc = krserver.Service(kr)
    socks = pathlib.Path(socket_dir)
    servers = [krserver.serve_caller(svc, str(socks), c) for c in ("contour-seal", "desk-export")]
    g = Graph()
    yield {"cdir": str(cdir), "kr": kr, "graph": g, "seal": KC.Client(str(socks / "contour-seal")),
           "export": KC.Client(str(socks / "desk-export"))}
    for s in servers:
        s.shutdown()
        s.server_close()


def test_selection_is_strictest_wins(setup):
    con = C.open_snapshot(os.path.join(setup["cdir"], "labels", "labels.db"))
    rows = {(r["kind"], r["key"]): C.row_from(r) for r in con.execute("SELECT * FROM label")}
    con.close()
    got = separate_of(rows, C.load_defs(os.path.join(setup["cdir"], "defs", "defs.json")))
    assert got == {("edge", "f-health"): {H}, ("edge", "f-from-ep"): {H}, ("edge", "f-unsure"): {M},
                   ("episode", "ep-health"): {H}}


def test_a_pass_seals_checks_and_never_stores_text(setup):
    s = Sealer(setup["cdir"], setup["graph"], setup["seal"])
    stats = s.run()
    assert stats["selected"] == 4 and stats["sealed"] == 4 and stats["checked"] == 4 and stats["deleted"] == 0
    raw = open(os.path.join(setup["cdir"], "sealed", "sealed.db"), "rb").read()
    assert b"CANARY" not in raw and b"blood test" not in raw
    status = json.load(open(os.path.join(setup["cdir"], "sealed", "status.json")))
    assert status["generations"] == {H: [1], M: [1]} and status["items"] == 4
    # the sealer cannot read back what it sealed; desk-export, granted, can
    rows = S.Reader(os.path.join(setup["cdir"], "sealed")).rows()
    items = [(S.ref(*k), r["envelope"]) for k, r in rows.items()]
    assert setup["seal"].open(items) == {}
    opened = setup["export"].open(items)
    assert json.loads(opened["edge:f-health"])["text"] == TEXT[("edge", "f-health")]
    assert json.loads(opened["edge:f-health"])["embedding"] == [0.5, 0.25]
    # the graph is untouched until --delete; a second pass keeps everything
    assert setup["graph"].deleted == []
    again = s.run()
    assert again["sealed"] == 0 and again["kept"] == 4


def test_delete_removes_the_checked_items_from_the_graph_and_is_refused_on_a_read_only_copy(setup, monkeypatch):
    s = Sealer(setup["cdir"], setup["graph"], setup["seal"])
    monkeypatch.setenv("GRAPH_READ_ONLY_COPY", "1")
    with pytest.raises(SealError):
        s.run(delete=True)
    assert setup["graph"].deleted == []
    monkeypatch.delenv("GRAPH_READ_ONLY_COPY")
    stats = s.run(delete=True)
    assert stats["deleted"] == 4
    assert sorted(setup["graph"].deleted) == sorted(separate_of_keys())
    assert ("edge", "f-work") in setup["graph"].items
    # a graph restored from an old backup has them in clear again: the next --delete pass removes them again
    setup["graph"].items[("edge", "f-health")] = {"key": "f-health", "text": TEXT[("edge", "f-health")], "g": "tg_1"}
    assert s.run(delete=True)["deleted"] == 1


def separate_of_keys():
    return [("edge", "f-health"), ("edge", "f-from-ep"), ("edge", "f-unsure"), ("episode", "ep-health")]


def test_undo_before_delete_drops_the_copies(setup):
    s = Sealer(setup["cdir"], setup["graph"], setup["seal"])
    s.run()
    assert s.run(undo=True)["undone"] == 4
    assert S.Reader(os.path.join(setup["cdir"], "sealed")).rows() == {}


def test_a_check_that_fails_stops_the_pass_before_any_delete(setup):
    class Lying(KC.Client):
        def check(self, items):
            return {ref: False for ref, _, _ in items}
    lying = Lying(setup["seal"].dir)
    with pytest.raises(SealError):
        Sealer(setup["cdir"], setup["graph"], lying).run(delete=True)
    assert setup["graph"].deleted == []
    assert not os.path.exists(os.path.join(setup["cdir"], "sealed", "sealed.db"))   # nothing published


def test_rotation_then_rewrap_then_retire(setup, monkeypatch):
    s = Sealer(setup["cdir"], setup["graph"], setup["seal"])
    s.run()
    old = S.Reader(os.path.join(setup["cdir"], "sealed")).rows()
    setup["kr"].rotate(H)
    monkeypatch.setenv("KEYRING_DIR", setup["kr"].dir)
    monkeypatch.setenv("KEYRING_SEALED_STATUS", os.path.join(setup["cdir"], "sealed", "status.json"))
    monkeypatch.setenv("CIRCLES_DIR", setup["cdir"])
    assert krcli.main(["retire", H, "1"]) == 2              # the sealed store still uses generation 1
    assert s.run(rewrap=True)["rewrapped"] == 4
    status = json.load(open(os.path.join(setup["cdir"], "sealed", "status.json")))
    assert status["generations"][H] == [2]
    assert krcli.main(["retire", H, "1"]) == 0
    new = S.Reader(os.path.join(setup["cdir"], "sealed")).rows()
    opened = setup["export"].open([(S.ref(*k), r["envelope"]) for k, r in new.items()])
    assert len(opened) == 4
    # an envelope from before the rotation (an old backup of the store) no longer opens
    assert setup["export"].open([("edge:f-health", old[("edge", "f-health")]["envelope"])]) == {}


def test_after_a_relock_the_next_pass_moves_the_store_to_the_new_keys(setup, monkeypatch):
    """The keyring re-locked every key for a new recovery code: the next ordinary pass re-wraps every envelope to the
    new generations, its status then lists only those, and the keyring retires the old ones; an envelope from before
    (an old backup of the store) no longer opens."""
    s = Sealer(setup["cdir"], setup["graph"], setup["seal"])
    assert s.run()["rewrapped"] == 0
    old = S.Reader(os.path.join(setup["cdir"], "sealed")).rows()
    kr = setup["kr"]
    kr.relock("a-new-recovery-key")
    monkeypatch.setenv("KEYRING_SEALED_STATUS", os.path.join(setup["cdir"], "sealed", "status.json"))
    assert kr.retire_relocked(*krcli.sealed_status()) == []                # the status is from before the relock
    s = Sealer(setup["cdir"], setup["graph"], setup["seal"], clock=lambda: time.time() + 2)     # a later pass
    stats = s.run()
    assert stats["rewrapped"] == 4 and stats["sealed"] == 0 and stats["kept"] == 4
    status = json.load(open(os.path.join(setup["cdir"], "sealed", "status.json")))
    assert status["generations"] == {H: [2], M: [2]}
    assert sorted(kr.retire_relocked(*krcli.sealed_status())) == [[H, 1], [M, 1]]
    assert s.run()["rewrapped"] == 0                                        # nothing is left under an old key
    new = S.Reader(os.path.join(setup["cdir"], "sealed")).rows()
    assert len(setup["export"].open([(S.ref(*k), r["envelope"]) for k, r in new.items()])) == 4
    assert setup["export"].open([("edge:f-health", old[("edge", "f-health")]["envelope"])]) == {}


def test_without_separate_contours_nothing_is_selected(setup, tmp_path):
    defs_json(tmp_path / "circles" / "defs" / "defs.json", separate=())
    assert Sealer(setup["cdir"], setup["graph"], setup["seal"]).run()["selected"] == 0
