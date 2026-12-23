# SPDX-License-Identifier: AGPL-3.0-only
"""The automatic parts (graph-tools/contour_parts.py) end to end with PR A's front desk: a circle sharing the clustered
Tennis part answers a tennis question from it, and a login in a ticked part never reaches a draft; and
the image and the tests install the numpy it needs at one version. Invented people, places and companies only."""
import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

# graph-tools runs on Python 3.12, the only one numpy 2.5 is built for: the 3.11 run has no numpy and skips this file
np = pytest.importorskip("numpy")

import export as EX
import frontdesk_core_kit as K
from test_circles_parts_drafting import OTHER, drafted
from test_contour_parts import corpus, gateway_adds, job
from test_frontdesk_drafter import ANSWER, d, w  # noqa: F401  (fixtures)


def test_the_image_and_the_tests_install_numpy_at_one_version():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pins = []
    for f in ("graph-tools/requirements.txt", "requirements-dev.txt"):
        pins += re.findall(r"^numpy==(\S+?)(?: ;[^\\\n]*)? \\$", open(os.path.join(root, f), encoding="utf-8").read(), re.M)
    assert len(pins) == 2 and pins[0] == pins[1] == np.__version__
    df = open(os.path.join(root, "graph-tools", "Dockerfile"), encoding="utf-8").read()
    assert " contour_parts.py " in df


# ── end to end: a circle sharing the clustered Tennis part answers a tennis question (PR A's flow) ────────────────

@pytest.fixture
def auto(d, monkeypatch, tmp_path):
    kit, proxy, model, calls = d
    facts = corpus()
    texts = {f["key"]: f["text"] for f in facts}

    class Graph(K._NoGraph):
        def run(self, q, **kw):
            if "RELATES_TO" in q:
                return K.facts_answer(q, kw, texts)
            return []
    monkeypatch.setattr(K, "_NoGraph", Graph)
    circles = Path(kit.dir)
    path = circles / "labels" / "labels.db"
    old = sqlite3.connect(str(path))
    events = old.execute("SELECT key, contours, conf, mentions_others, by FROM label WHERE kind='event'").fetchall()
    old.close()
    job(tmp_path, facts, circles=circles).run()
    ids = gateway_adds(circles)
    con = sqlite3.connect(str(path))          # the calendar's labels of the kit, which this job does not make
    con.executemany("INSERT INTO label (kind, key, sha256, contours, by, conf, contour_v, known_seq, mentions_others, "
                    "states_detail, source, labelled_at) VALUES ('event', ?, '', ?, ?, ?, '{}', 0, ?, 0, 'calendar', 1)",
                    [(k, cs, by, conf, mo) for k, cs, conf, mo, by in events])
    con.commit()
    con.close()
    kinds = {ids["Tennis"]: "interests", ids["Company budgets"]: "work"}
    kit.owner.commit("release", "contours.set", "contours", {"contours": [
        {"id": c, "version": 1, "never_out": False, "quotable_ok": False, "separate_storage": False,
         "deleted": False, "kind": k} for c, k in kinds.items()]})
    return kit, proxy, model, calls, ids, kinds


def test_a_circle_sharing_the_clustered_tennis_part_answers_a_tennis_question(auto):
    kit, proxy, model, calls, ids, kinds = auto
    kit.owner.commit("release", "policy.set3", f"policy:{kit.circle}", {
        "circle": kit.circle, "parts": [ids["Tennis"]], "facts_off": None, "facts_on": None})
    kit.clock.t += 120_000
    kit.release_run()
    card, system = drafted(kit, model, "Who do you play tennis with at the club?", OTHER,
                           {**ANSWER, "text": "At the Belmont club, most weeks.", "used": ["p1"]}, topic="tennis")
    assert system is not None and "Belmont club" in system
    assert "Northwind" not in system and "Northwind" not in json.dumps(calls)
    assert card["suggestion"]["state"] == "ready"
    # the budgets part, not shared here, answers nothing
    card, system = drafted(kit, model, "Find me the email about the Northwind budget", OTHER,
                           {**ANSWER, "kind": "holding", "text": "Let me come back to you on that.", "used": []},
                           topic="Northwind budget")
    # its part not ticked, and no ticked fact holds the question's words: the writer is not even asked
    assert system is None and "was approved by the board" not in json.dumps(calls)
    assert card["suggestion"]["why"] == "no_facts"
    assert EX.PART_ROWS >= 30


def test_a_ticked_clustered_part_brings_its_money_facts_and_never_its_logins(auto):
    """The owner, 2026-12-23: a ticked topic brings its facts about money, health and beliefs with it; a password or a
    login stays out until he ticks it by itself."""
    kit, proxy, model, calls, ids, kinds = auto
    con = sqlite3.connect(os.path.join(kit.dir, "labels", "labels.db"))
    (login, never), (_, other) = con.execute("SELECT key, never FROM label WHERE kind='edge' AND never <> '[]' AND "
                                             "contours LIKE ? ORDER BY key", (f"%{ids['Company budgets']}%",)).fetchmany(2)
    assert json.loads(never) == json.loads(other) == ["money"]
    con.execute("UPDATE label SET never = '[\"credentials\"]' WHERE key = ?", (login,))
    con.commit()
    con.close()
    kit.owner.commit("release", "policy.set3", f"policy:{kit.circle}", {
        "circle": kit.circle, "parts": [ids["Company budgets"]], "facts_off": None, "facts_on": None})
    kit.clock.t += 120_000
    kit.release_run()
    card, system = drafted(kit, model, "Find me the email about the Northwind budget and the salary", OTHER,
                           {**ANSWER, "text": "The review was approved.", "used": ["p1"]}, topic="Northwind budget")
    secret = next(f["text"] for f in corpus() if f["key"] == login)
    assert system is not None and "was approved by the board" in system and "salary is part of" in system
    assert secret not in system and secret not in json.dumps(calls) and "tennis" not in system
