# SPDX-License-Identifier: AGPL-3.0-only
"""The measured shard weights (scripts/ci-weights.py, tests/conftest.py, .github/workflows/test.yml)."""

import importlib.util
import json
import os
import pathlib
import types

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


weights = _module("ci_weights", ROOT / "scripts" / "ci-weights.py")
changes = _module("ci_changes_for_weights", ROOT / "scripts" / "ci-changes.py")


def _conftest():
    return _module("ci_conftest_for_weights", ROOT / "tests" / "conftest.py")


# One slow night moves no file: the median of three; a file timed one night only keeps the json's weight; fewer
# than three nights give no snapshot at all.
def test_the_snapshot_is_the_median_of_three_complete_nights():
    nights = [{"tests/test_a.py": 10.0, "tests/test_b.py": 4.0},
              {"tests/test_a.py": 90.0, "tests/test_b.py": 4.2},          # a slow night
              {"tests/test_a.py": 11.0, "tests/test_new.py": 30.0}]
    assert weights.median(nights) == {"tests/test_a.py": 11.0, "tests/test_b.py": 4.1}
    assert weights.median(nights[:2]) == {}


def test_a_night_merges_its_shards_and_averages_its_pythons(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps({"tests/test_a.py": 10.0}))
    (tmp_path / "b.json").write_text(json.dumps({"tests/test_a.py": 12.0, "tests/test_b.py": 3.0}))
    assert weights.merge([str(tmp_path / "a.json"), str(tmp_path / "b.json")]) == {"tests/test_a.py": 11.0,
                                                                                   "tests/test_b.py": 3.0}


# The plan never fails for want of measured times: the json, and a line that says so.
def test_the_plan_falls_back_to_the_json_and_says_which_it_uses(tmp_path):
    measured, line = weights.snapshot(str(tmp_path / "none.json"))
    assert measured == {} and "tests/shard-weights.json" in line and "no nightly snapshot" in line
    (tmp_path / "bad.json").write_text("[1, 2]")
    measured, line = weights.snapshot(str(tmp_path / "bad.json"))
    assert measured == {} and "unreadable" in line
    (tmp_path / "empty.json").write_text("{}")
    assert weights.snapshot(str(tmp_path / "empty.json"))[0] == {}
    (tmp_path / "good.json").write_text(json.dumps({"tests/test_a.py": 11.0}))
    measured, line = weights.snapshot(str(tmp_path / "good.json"))
    assert measured == {"tests/test_a.py": 11.0} and line.startswith("shard weights: measured, the median of the last 3")


# The json still deals forks and laptops: the nightly summary lists what to refresh in it by hand.
def test_the_drift_report_lists_files_over_30_percent_off_and_files_the_json_lacks():
    listed = {"tests/test_a.py": 165.0, "tests/test_b.py": 10.0, "tests/test_c.py": 1.0}
    measured = {"tests/test_a.py": 48.0, "tests/test_b.py": 12.0, "tests/test_c.py": 1.2, "tests/test_new.py": 30.0,
                "tests/test_tiny.py": 0.4}
    lines = weights.drift(measured, listed)
    assert lines == ["- `tests/test_a.py`: 48 s measured, 165 s in tests/shard-weights.json",
                     "- `tests/test_new.py`: 30 s measured, not in tests/shard-weights.json"]


# A run deals by one snapshot: the planner (the fast tier's size and mutant budget) and every shard's conftest read
# the same weights from the same file, the snapshot over the json.
def test_the_planner_and_the_shards_read_the_same_weights(tmp_path, monkeypatch):
    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps({"tests/test_ci_weights.py": 123.0}))
    monkeypatch.setenv("SHARD_WEIGHTS", str(snap))
    dealt = _conftest().weights()
    assert dealt == changes._weights(str(ROOT)) and dealt["tests/test_ci_weights.py"] == 123.0
    monkeypatch.delenv("SHARD_WEIGHTS")
    listed = json.loads((ROOT / "tests" / "shard-weights.json").read_text())
    assert _conftest().weights() == changes._weights(str(ROOT)) == listed


# #158's marks: a shard that passed for this tree is not run again. Another snapshot deals the shards other files,
# so a mark must never be read for a shard whose files are not the ones that passed.
def test_a_changed_plan_never_skips_a_file_that_has_not_passed_for_this_tree(tmp_path, monkeypatch):
    files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.py"))
    listed = json.loads((ROOT / "tests" / "shard-weights.json").read_text())
    plans = {"a": {}, "b": {f: listed.get(f, 1.0) * (3.0 if i % 3 == 0 else 0.5) for i, f in enumerate(files)}}
    deals = {}
    for name, w in plans.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(w))
        monkeypatch.setenv("SHARD_WEIGHTS", str(tmp_path / f"{name}.json"))
        deal = _conftest().shards_of(files, 8)
        deals[name] = {i: sorted(f for f in files if deal[f] == i) for i in range(1, 9)}
    assert deals["a"] != deals["b"], "the two plans deal the shards differently"
    # every shard passed under plan a, and left its mark
    marks = {weights.passed_key("tree", "3.12", f"{i}/8", "", json.dumps(plans["a"])): deals["a"][i] for i in range(1, 9)}
    for i in range(1, 9):
        key = weights.passed_key("tree", "3.12", f"{i}/8", "", json.dumps(plans["b"]))
        if key in marks:                                     # skipped: only ever the very files that passed
            assert marks[key] == deals["b"][i], f"shard {i}/8 would skip {sorted(set(deals['b'][i]) - set(marks[key]))}"
    # and the same plan again does find its marks
    assert weights.passed_key("tree", "3.12", "1/8", "", json.dumps(plans["a"])) in marks


def test_the_nightly_run_records_each_files_seconds(tmp_path, monkeypatch):
    out = tmp_path / "times.json"
    monkeypatch.setenv("PYTEST_FILE_TIMES", str(out))
    conftest = _conftest()
    for nodeid, d in (("tests/test_a.py::one", 1.25), ("tests/test_a.py::one", 0.5), ("tests/test_b.py::two", 3.0)):
        conftest.pytest_runtest_logreport(types.SimpleNamespace(nodeid=nodeid, duration=d))
    conftest.pytest_sessionfinish(None, 0)
    assert json.loads(out.read_text()) == {"tests/test_a.py": 1.8, "tests/test_b.py": 3.0}


# test.yml: the plan job reads the snapshot once (before the planner, which reads it too) and hands it to every shard,
# which writes it to its SHARD_WEIGHTS before anything deals; the nightly run times every shard and keeps the times.
def test_every_shard_of_a_run_deals_by_the_plans_snapshot():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "test.yml").read_text())["jobs"]
    changes_job = jobs["changes"]
    names = [s.get("name") or s.get("id") or s.get("uses") for s in changes_job["steps"]]
    snap = changes_job["steps"][names.index("weights")]
    assert changes_job["outputs"]["weights"] == "${{ steps.weights.outputs.weights }}"
    assert "scripts/ci-weights.py snapshot .ci-weights/measured.json" in snap["run"]
    assert 'echo "SHARD_WEIGHTS=$RUNNER_TEMP/shard-weights.json" >> "$GITHUB_ENV"' in snap["run"]
    assert names.index("weights") < names.index("plan")
    restore = changes_job["steps"][names.index("The measured shard weights")]
    # this branch's nights first (experimental's are its own), then any branch's
    assert restore["with"]["restore-keys"].splitlines() == ["shard-weights-measured-${{ github.base_ref || github.ref_name }}-",
                                                       "shard-weights-measured-"] and restore["uses"].startswith("actions/cache/restore@")
    unit = jobs["unit"]["steps"]
    unames = [s.get("name") or s.get("uses") for s in unit]
    first = unit[unames.index("The plan's shard weights")]
    assert first["env"] == {"WEIGHTS": "${{ needs.changes.outputs.weights }}"}
    assert 'echo "SHARD_WEIGHTS=$RUNNER_TEMP/shard-weights.json" >> "$GITHUB_ENV"' in first["run"]
    # before anything that deals the files: the mark's key, the scratch graph's shard, the tests
    for later in ("What this shard checks", "Does this shard hold the tests that need the scratch graph", "make test"):
        assert unames.index("The plan's shard weights") < unames.index(later), later
    assert all("SHARD_WEIGHTS" not in json.dumps(s.get("env", {})) for s in unit), "no step points it elsewhere"
    test = unit[unames.index("make test")]
    # every nightly run times its files: main's (scheduled) and experimental's (dispatched with nightly)
    assert test["env"]["PYTEST_FILE_TIMES"] == ("${{ (github.event_name == 'schedule' || inputs.nightly == true) && "
                                                "format('{0}/unit-times.json', runner.temp) || '' }}")
    keep = jobs["file-times"]
    assert keep["needs"] == ["changes", "unit"] and "github.event_name == 'schedule'" in keep["if"]
    saves = [s for s in keep["steps"] if str(s.get("uses", "")).startswith("actions/cache/save@")]
    assert [s["with"]["key"] for s in saves] == ["shard-weights-measured-${{ github.ref_name }}-${{ github.run_id }}"]
    assert "steps.times.outputs.snapshot == 'true'" in saves[0]["if"]


# The nightly job keeps a night only when every shard passed and kept its times; with the two complete nights before
# it, a new snapshot; without them (the API failed), the night is kept and the snapshot stays as it was.
def test_the_nightly_job_keeps_only_complete_nights(tmp_path, monkeypatch):
    src = tmp_path / "times"
    for i, t in enumerate((5.0, 7.0)):
        (src / f"unit-times-3.12-{i}").mkdir(parents=True)
        (src / f"unit-times-3.12-{i}" / "unit-times.json").write_text(json.dumps({f"tests/test_{i}.py": t}))
    summary = (tmp_path / "summary.md").open("w")
    assert weights.night(str(src), 3, str(tmp_path / "out1"), "o/r", "9", {}, summary) is False
    assert not (tmp_path / "out1").exists()
    before = [{"tests/test_0.py": 6.0, "tests/test_1.py": 8.0}, {"tests/test_0.py": 50.0, "tests/test_1.py": 7.5}]
    monkeypatch.setattr(weights, "previous_nights", lambda repo, exclude, count, branch="main": before[:count])
    assert weights.night(str(src), 2, str(tmp_path / "out2"), "o/r", "9", {}, summary) is True
    assert json.loads((tmp_path / "out2" / "night.json").read_text()) == {"tests/test_0.py": 5.0, "tests/test_1.py": 7.0}
    assert json.loads((tmp_path / "out2" / "measured.json").read_text()) == {"tests/test_0.py": 6.0, "tests/test_1.py": 7.5}

    def down(repo, exclude, count, branch="main"):
        raise OSError("the API is down")
    monkeypatch.setattr(weights, "previous_nights", down)
    assert weights.night(str(src), 2, str(tmp_path / "out3"), "o/r", "9", {}, summary) is True
    assert (tmp_path / "out3" / "night.json").exists() and not (tmp_path / "out3" / "measured.json").exists()


# A branch's nights are its own: main's scheduled runs, experimental's dispatched ones (a gate's dispatch keeps no times).
def test_the_nights_before_are_this_branch_s(monkeypatch):
    asked = []

    def gh(args):
        asked.append(args[0])
        if "/runs?" in args[0]:
            return json.dumps({"workflow_runs": [{"id": 1 if "schedule" in args[0] else 2,
                                                  "created_at": "2026-12-1%sT00:00:00Z" % (7 if "schedule" in args[0] else 8)}]}).encode()
        return json.dumps({"artifacts": []}).encode()
    monkeypatch.setattr(weights, "_gh", gh)
    assert weights.previous_nights("o/r", "9", 2, "experimental") == []
    runs = [a for a in asked if "/runs?" in a]
    assert all("branch=experimental" in a for a in runs) and {"event=schedule", "event=workflow_dispatch"} <= {
        p for a in runs for p in a.split("?")[1].split("&")}
    assert [a.split("/runs/")[1].split("/")[0] for a in asked if "/artifacts?" in a] == ["2", "1"]   # newest first
