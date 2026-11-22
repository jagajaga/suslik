# SPDX-License-Identifier: AGPL-3.0-only
"""graphiti-feeder/maps_feeder.py after a new phone export: only what the graph does not have yet.

Pinned: a stay that runs on past the last ingested day becomes a trip from the next day (never a second
episode for days already in the graph); a place the 2014-2024 history never labelled still gets its
country from countries.json; a failed episode is not marked done and is retried; a dry run reads the
watermark and prices only what it would send."""
import json
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "graphiti-feeder"))
import maps_feeder as MF  # noqa: E402

PARIS = "48.8606111°, 2.337644°"
DENVER = "40.1234567°, -105.0987654°"


def seg(day, ll=PARIS, hours=(9, 18)):
    return {"startTime": f"{day}T{hours[0]:02d}:00:00.000+02:00", "endTime": f"{day}T{hours[1]:02d}:00:00.000+02:00",
            "visit": {"topCandidate": {"placeLocation": {"latLng": ll}}}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    days = [f"2026-06-{d}" for d in range(26, 31)] + ["2026-07-01"]
    timeline = {"semanticSegments": [seg(d) for d in days] + [seg("2026-07-10", DENVER)]}
    (tmp_path / "merged-timeline.json").write_text(json.dumps(timeline))
    (tmp_path / "countries.json").write_text(json.dumps({"48.9,2.3": "France", "40.1,-105.1": "United States",
                                                          "_missing": []}))
    state = tmp_path / "maps-feeder-state.json"
    state.write_text(json.dumps({"maps_done": {"location": {"2026-06-20_2026-06-28": 1}}}))
    monkeypatch.setattr(MF.M, "SEM_GLOB", str(tmp_path / "none" / "*.json"))
    monkeypatch.setattr(MF, "TIMELINE_FILE", str(tmp_path / "merged-timeline.json"))
    monkeypatch.setattr(MF, "COUNTRIES_FILE", str(tmp_path / "countries.json"))
    monkeypatch.setattr(MF, "STATE_FILE", str(state))
    monkeypatch.setattr(MF, "_self_name", lambda: "Owner")
    return tmp_path


def test_days_inside_ingested_trips_are_covered():
    assert MF.covered_days({"2026-06-27_2026-06-29": 1, "junk": 2}) == {
        MF.dt.date(2026, 6, 27), MF.dt.date(2026, 6, 28), MF.dt.date(2026, 6, 29)}


def test_a_stay_running_on_past_the_graph_becomes_a_trip_from_the_next_day(world):
    visits = MF.iter_visits()
    whole = MF.cluster_trips(visits)
    assert [(str(t["start"]), str(t["end"])) for t in whole] == [("2026-06-26", "2026-07-01"), ("2026-07-10", "2026-07-10")]
    skip = MF.covered_days({"2026-06-20_2026-06-28": 1})
    new = MF.cluster_trips(visits, skip_days=skip)
    assert [(str(t["start"]), str(t["end"])) for t in new] == [("2026-06-29", "2026-07-01"), ("2026-07-10", "2026-07-10")]
    # a day the graph has, between two it lacks, ends the trip before it
    gap = MF.cluster_trips(visits, skip_days={MF.dt.date(2026, 6, 28)})
    assert ("2026-06-26", "2026-06-27") in [(str(t["start"]), str(t["end"])) for t in gap]


def test_a_place_first_visited_after_the_takeout_gets_its_country_from_countries_json(world):
    trips = MF.cluster_trips(MF.iter_visits())
    assert trips[-1]["countries"].most_common(1)[0][0] == "United States"
    os.remove(world / "countries.json")
    assert not MF.cluster_trips(MF.iter_visits())[-1]["countries"]


def test_dry_run_reads_the_watermark_and_prices_only_the_new_trips(world, capsys):
    assert MF.main([]) == 0
    out = capsys.readouterr().out
    assert "2 new trips" in out and "skipped 0 unknown-location" in out
    assert "Location: France (2026-06-29–2026-07-01)" in out
    assert "done: 2 episode(s) (dry-run) into 'location', estimated $0.04" in out
    assert json.loads((world / "maps-feeder-state.json").read_text())["maps_done"]["location"] == {
        "2026-06-20_2026-06-28": 1}                                     # a dry run writes nothing


class Sink:
    def __init__(self, fail=()):
        self.fail, self.sent = set(fail), []

    def add(self, name, body, sd, when, gid, source_type="message"):
        if any(f in name for f in self.fail):
            raise RuntimeError("LLM 503")
        self.sent.append(name)

    def close(self):
        pass


def _fake_feeder(monkeypatch, sink):
    def save_state(path, state):
        with open(path, "w") as f:
            json.dump(state, f)
    monkeypatch.setitem(sys.modules, "feeder", types.SimpleNamespace(
        _make_sink=lambda env: sink, save_state=save_state, SELF_NAME="Owner"))


def test_a_failed_episode_is_not_marked_done_and_goes_on_the_next_run(world, monkeypatch, capsys):
    sink = Sink(fail=["2026-06-29"])
    _fake_feeder(monkeypatch, sink)
    assert MF.main(["--ingest"]) == 0
    out = capsys.readouterr().out
    assert "done: 1 episode(s) ingested into 'location', 1 failed" in out and "1 more to send" in out
    done = json.loads((world / "maps-feeder-state.json").read_text())["maps_done"]["location"]
    assert sorted(done) == ["2026-06-20_2026-06-28", "2026-07-10_2026-07-10"]
    sink2 = Sink()
    _fake_feeder(monkeypatch, sink2)
    assert MF.main(["--ingest"]) == 0
    out = capsys.readouterr().out
    assert sink2.sent == ["Location: France (2026-06-29–2026-07-01)"] and "more to send" not in out
    assert MF.main(["--ingest"]) == 0 and "done: 0 episode(s)" in capsys.readouterr().out


def test_cost_cap_and_failures_in_a_row(world, monkeypatch, capsys):
    _fake_feeder(monkeypatch, Sink())
    assert MF.main(["--ingest", "--max-cost", "0.02"]) == 0
    assert "1 more to send" in capsys.readouterr().out
    _fake_feeder(monkeypatch, Sink(fail=["Location"]))
    monkeypatch.setattr(MF, "MAX_FAILED_IN_A_ROW", 1)
    assert MF.main(["--ingest"]) == 1
    assert capsys.readouterr().out.splitlines()[-1].startswith("aborted: 1 episodes failed in a row")
