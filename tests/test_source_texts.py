# SPDX-License-Identifier: AGPL-3.0-only
"""The sentences the server gives the apps about a source (its descriptions' blurb, steps, memory notes, how it gets
into memory) are whole sentences: the apps wrap them to the screen. A newline inside one shows as a line broken in
the middle on every screen wider or narrower than the one it was typed for."""
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "graph-tools"))


def _strings(o, path=""):
    if isinstance(o, str):
        yield path, o
    elif isinstance(o, dict):
        for k, v in o.items():
            yield from _strings(v, f"{path}/{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _strings(v, f"{path}[{i}]")


def test_no_description_or_source_view_breaks_a_sentence_with_a_newline():
    # an add-on's samples/ are invented input data (chat messages, notes), not sentences the apps show
    files = sorted(f for f in glob.glob(os.path.join(ROOT, "connectors", "**", "*.json"), recursive=True)
                   if f"{os.sep}samples{os.sep}" not in f)
    files.append(os.path.join(ROOT, "suslik", "connectors", "source-views.json"))
    assert len(files) > 5
    bad = [f"{os.path.relpath(f, ROOT)}{p}" for f in files for p, s in _strings(json.load(open(f, encoding="utf-8")))
           if "\n" in s or "\r" in s]
    assert not bad, bad


def test_the_graphs_how_lines_are_whole_sentences():
    import graphs_api as GA
    assert "\n" not in GA.CONNECTOR_HOW
    for c in GA.catalog_table():
        assert "\n" not in c["how"], c["id"]


def test_the_guard_fails_on_a_newline():
    assert [p for p, s in _strings({"memory": {"notes": ["one\nline"]}}) if "\n" in s] == ["/memory/notes[0]"]
