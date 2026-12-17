# SPDX-License-Identifier: AGPL-3.0-only
"""The words the Python services and connector descriptions send to the apps are plain (ui-truth).

The apps show server text as it is. Three guards over it, by the rules in tests/fixtures/ui-words.json (which
suslik/test/ui-words.test.js applies to the gateway): no jargon (namespace, episode, "the graph", file and container
names, status codes, JSON, raw exception text), no line break inside a sentence, and no clock time or date formatted
into a sentence (dates go next to it as epoch fields, for each app to show in its own zone). What is allowed is
listed in that file with its reason; an allowance nothing needs any more fails too."""
import json
import os
import re

import pytest

import ui_text as U

TEXTS = U.scanned()


def _say(found) -> str:
    return "\n".join(f"{t.file}:{t.line} [{rule}] {t.text[:160]!r}" for t, rule in found)


def test_ui_text_has_no_jargon():
    found = U.findings(TEXTS, "terms")
    assert not found, ("Plain words in what the apps show (tests/fixtures/ui-words.json says why for each):\n"
                       + _say(found))


def test_ui_text_breaks_no_sentence_across_lines():
    found = U.broken_lines(TEXTS)
    assert not found, "A line break inside a sentence:\n" + _say([(t, "newline") for t in found])


def test_ui_text_carries_no_clock_time_or_date():
    found = U.findings(TEXTS, "time")
    assert not found, ("A time or date formatted into text the apps show: send an epoch field next to a time-free "
                       "sentence instead.\n" + _say(found))


def test_every_allowance_and_skip_is_still_needed():
    mine = [a for a in U.RULES["allow"] if not a["file"].startswith("suslik/src/")]
    used = {(t.file, rule) for t, rule in U.findings(TEXTS, "terms") + U.findings(TEXTS, "time")}
    raw = {(t.file, r["id"], t.text) for t in TEXTS for r in U.RULES["terms"] + U.RULES["time"]
           if __import__("re").search(r["pattern"], t.text, __import__("re").I if r.get("anyCase") else 0)}
    stale = [a for a in mine if not any(f == a["file"] and r == a["rule"] and a["text"] in x for f, r, x in raw)]
    assert not used and not stale, f"allowed but nothing needs it any more: drop it from ui-words.json: {stale}"
    for a in U.RULES["allow"]:
        assert a["why"] and (U.ROOT / a["file"]).is_file(), a


def test_no_file_is_skipped_whole():
    """An exemption is one allowlist line with its file, its text and its reason, never a whole file left out."""
    assert U.RULES["skip"] == [], "skip nothing: allow the one text in `allow`, with why"


# The scanner itself: each shape it must see, and each it must leave alone.
@pytest.mark.parametrize("src, rule", [
    ('def f(x):\n    return {"text": f"In the graph: {x} episodes"}', "the-graph"),
    ('def f(n):\n    return {"text": f"{n} episodes in the namespace"}', "namespace"),
    ('def f(e):\n    raise Refused(400, "bad", f"Google answered: {str(e)}")', "raw-error"),
    ('def f(e):\n    return {"why": f"it failed ({e.__class__.__name__}) today"}', "raw-error"),
    ('def f(s):\n    return {"text": f"nothing newer than {s[\'newest\'][:10]} here"}', "formatted-date"),
    ('def f(t):\n    return {"text": f"Expires at {t:%H:%M} today, sign in"}', "formatted-date"),
    ('X = {"text": "Runs daily at 12:00 on the server"}', "clock"),
    ('X = {"text": "memory is {\\"on\\": true} or false"}', "json"),
    ('X = {"text": "Its container x is unhealthy now"}', "container"),
    ('X = {"text": "its MCP check failed: HTTP 503 again"}', "http"),
])
def test_the_scanner_finds(tmp_path, monkeypatch, src, rule):
    monkeypatch.setattr(U, "ROOT", tmp_path)
    (tmp_path / "m.py").write_text(src)
    assert rule in {r for _, r in U.findings(U.python_texts("m.py"), "terms") + U.findings(U.python_texts("m.py"), "time")}


@pytest.mark.parametrize("src", [
    'def f(e):\n    """The graph has episodes in a namespace: a docstring."""\n    return 1',
    'def f(e):\n    log(f"the graph answered HTTP 503: {e}")',
    'def f(e):\n    print(f"the graph failed at 12:00: {str(e)}", file=sys.stderr)',
    'def f(s):\n    s.run("MATCH (e:Episodic) WHERE the graph namespace RETURN e")',
    'X = "namespace"',
])
def test_the_scanner_leaves_alone(tmp_path, monkeypatch, src):
    monkeypatch.setattr(U, "ROOT", tmp_path)
    (tmp_path / "m.py").write_text(src)
    assert not U.findings(U.python_texts("m.py"), "terms") + U.findings(U.python_texts("m.py"), "time")


def test_a_broken_sentence_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "ROOT", tmp_path)
    (tmp_path / "m.py").write_text('X = {"text": "Notes go into memory when you\\nstart an import"}\n'
                                   'Y = {"text": "Two parts.\\n\\nNot one sentence here."}')
    assert [t.line for t in U.broken_lines(U.python_texts("m.py"))] == [1]


def test_connector_descriptions_are_read_by_their_user_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "ROOT", tmp_path)
    (tmp_path / "c.json").write_text(json.dumps({"id": "x", "memory": {"how": "Fed into the graph by hand daily",
                                                                      "state": ["the graph by hand file"]}}))
    got = U.connector_texts("c.json")
    assert [t.text for t in got] == ["Fed into the graph by hand daily"]


def test_the_rules_file_parses_and_every_rule_says_why():
    for r in U.RULES["terms"] + U.RULES["time"]:
        assert r["why"] and r["id"]


def test_locked_away_says_in_both_languages_that_notes_are_not_covered():
    """The words of the switch (suslik/src/contours.js offers it with the same English help): the keyring covers facts and
    conversations, the vault's notes stay readable, and the keyring's master key lies on the server's own disk."""
    import core_routes as R
    src = open(os.path.join(os.path.dirname(__file__), "..", "suslik", "src", "contours.js"), encoding="utf-8").read()
    en, ru = R.words("en"), R.words("ru")
    assert f"separate_storage: '{en['contour.lockedAway']}'" in src
    assert f"separate_storage: '{en['contour.lockedAwayHelp']}'" in src
    assert "Your notes are not covered" in en["contour.lockedAwayHelp"]
    assert "Заметки сюда не входят" in ru["contour.lockedAwayHelp"]
    assert "a copy of its disk" in en["contour.lockedAwayHelp"] and "копия его диска" in ru["contour.lockedAwayHelp"]
