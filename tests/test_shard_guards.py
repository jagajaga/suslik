# SPDX-License-Identifier: AGPL-3.0-only
"""The shards' guards (tests/conftest.py): a dealing that puts more than one shard's budget in a shard fails before any
test runs; a file that measures far over its weight, or heavy and unlisted, is a warning; each shard's measured times
are uploaded, and scripts/shard-weights.py turns one run's into tests/shard-weights.json. 2026-12-14: a file weighed
430 s sat alone in a shard, took far longer, and the shard ran past the job's 20 minutes with nothing in the log."""
import importlib.util
import json
import os
import subprocess
import sys

import conftest
import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ci_changes", os.path.join(ROOT, "scripts", "ci-changes.py"))
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)
spec = importlib.util.spec_from_file_location("shard_weights", os.path.join(ROOT, "scripts", "shard-weights.py"))
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)
BUDGET = conftest.SHARD_BUDGET_S


def _errors(weights, total, collected=None):
    collected = list(weights) if collected is None else collected
    return conftest.budget_errors(conftest.shards_of(list(weights), total, weights), collected, total, weights)


# ---- the budget, before any test runs

def test_shards_inside_the_budget_pass():
    assert _errors({"tests/test_a.py": BUDGET, "tests/test_b.py": BUDGET - 1, "tests/test_c.py": 1.0}, 2) == []


def test_one_file_over_the_budget_fails_naming_it():
    errors = _errors({"tests/test_heavy.py": BUDGET + 1, "tests/test_b.py": 5.0, "tests/test_c.py": 5.0}, 3)
    assert len(errors) == 1 and errors[0].startswith("shard 1/3 holds 601 s")
    assert "tests/test_heavy.py (601 s)" in errors[0]


def test_heavy_files_dealt_together_fail_naming_the_heaviest():
    # longest first: a to 1, b to 2, c to 1 (800 s); neither file is over the budget alone
    errors = _errors({"tests/test_a.py": 400.0, "tests/test_b.py": 400.0, "tests/test_c.py": 400.0}, 2)
    assert len(errors) == 1 and errors[0].startswith("shard 1/2 holds 800 s")
    assert "tests/test_a.py (400 s), tests/test_c.py (400 s)" in errors[0]


def test_more_than_the_shards_can_hold_asks_for_more_shards():
    errors = _errors({f"tests/test_{i}.py": 100.0 for i in range(13)}, 2)    # 650 s a shard
    assert len(errors) == 1 and "more shards needed" in errors[0]


def test_only_the_files_the_run_collected_count():
    # a pull request's run of a few files in shard 1/1 (scripts/ci-changes.py) is not the whole suite in one shard
    weights = {"tests/test_a.py": 500.0, "tests/test_b.py": 500.0, "tests/test_c.py": 2.0}
    assert _errors(weights, 1, collected=["tests/test_c.py"]) == []


def test_the_suite_s_own_dealing_is_inside_the_budget():
    files = sorted(os.path.relpath(p, ROOT) for p in __import__("glob").glob(os.path.join(ROOT, "tests", "test_*.py")))
    weights = conftest.load_weights()
    assert conftest.budget_errors(conftest.shards_of(files, cc.SHARDS, weights), files, cc.SHARDS, weights) == []


def test_a_shard_over_the_budget_fails_the_run_before_any_test():
    """The real hook: the heaviest listed files, past one shard's budget, collected as shard 1/1."""
    weights = conftest.load_weights()
    files, load = [], 0.0
    for f in sorted(weights, key=lambda f: -weights[f]):
        if os.path.exists(os.path.join(ROOT, f)):
            files.append(f)
            load += weights[f]
        if load > BUDGET:
            break
    assert load > BUDGET
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "SHARD_"))}
    env.update(PYTEST_SHARD="1/1")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--collect-only", *files],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == pytest.ExitCode.USAGE_ERROR, (r.returncode, r.stdout[-2000:], r.stderr[-2000:])
    assert "more shards needed" in r.stderr, r.stderr[-2000:]


# ---- measured against the weights: warnings only

def test_a_file_far_slower_than_its_weight_is_a_warning():
    weights = {"tests/test_a.py": 100.0, "tests/test_b.py": 10.0}
    assert conftest.weight_warnings({"tests/test_a.py": 199.0, "tests/test_b.py": 39.0}, weights) == []
    got = conftest.weight_warnings({"tests/test_a.py": 201.0, "tests/test_b.py": 41.0}, weights)
    assert [f for f, _ in got] == ["tests/test_a.py", "tests/test_b.py"]
    assert "took 201 s against its weight of 100 s" in got[0][1]


def test_a_heavy_file_missing_from_the_weights_is_a_warning():
    got = conftest.weight_warnings({"tests/test_new.py": 31.0, "tests/test_small.py": 29.0}, {})
    assert got == [("tests/test_new.py", "took 31 s and is not in tests/shard-weights.json, where it counts 1 s")]


def test_a_file_over_the_budget_on_its_own_is_a_warning():
    got = conftest.weight_warnings({"tests/test_a.py": BUDGET + 1}, {"tests/test_a.py": BUDGET})
    assert len(got) == 1 and "over one shard's budget" in got[0][1]


def test_in_ci_a_warning_is_an_annotation_on_the_file():
    lines = conftest.warning_lines([("tests/test_a.py", "took 9 s")], github=True)
    assert lines == ["::warning file=tests/test_a.py,title=shard weight::tests/test_a.py took 9 s; refresh the weights"
                     " (scripts/shard-weights.py --run RUN_ID)"]
    assert conftest.warning_lines([("tests/test_a.py", "took 9 s")], github=False)[0].startswith("shard weight: ")


def test_a_shard_writes_what_each_of_its_files_took(tmp_path):
    out = tmp_path / "shard-durations.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "SHARD_"))}
    env.update(PYTEST_SHARD="1/1", SHARD_DURATIONS=str(out))
    target = "tests/test_experimental.py"
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", target],
                       cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:]
    times = json.loads(out.read_text(encoding="utf-8"))
    assert list(times) == [target] and times[target] > 0


def test_the_unit_job_uploads_each_shard_s_times_for_a_week():
    with open(os.path.join(ROOT, ".github", "workflows", "test.yml"), encoding="utf-8") as f:
        steps = yaml.safe_load(f)["jobs"]["unit"]["steps"]
    run = next(s for s in steps if s.get("name") == "make test")
    path = run["env"]["SHARD_DURATIONS"]
    assert path == "${{ runner.temp }}/shard-durations.json"
    tag = next(s for s in steps if s.get("name") == "The name of this shard's measured times")
    assert steps.index(tag) < steps.index(run)
    assert tag["run"] == 'echo "SHARD_TAG=${PYTEST_SHARD/\\//-of-}" >> "$GITHUB_ENV"'
    assert subprocess.run(["bash", "-c", tag["run"].replace('"$GITHUB_ENV"', "/dev/stdout")], env={"PYTEST_SHARD": "3/8"},
                          capture_output=True, text=True, check=True).stdout == "SHARD_TAG=3-of-8\n"
    up = [s for s in steps if "actions/upload-artifact@" in s.get("uses", "")]
    assert len(up) == 1 and steps.index(up[0]) > steps.index(run) and up[0]["if"] == "always()"
    assert up[0]["with"] == {"name": "shard-durations-py${{ matrix.python }}-${{ env.SHARD_TAG }}", "path": path,
                             "if-no-files-found": "ignore", "retention-days": 7}
    assert sw.NAME.match("shard-durations-py3.12-3-of-8")


# ---- scripts/shard-weights.py

def test_only_a_finished_push_or_nightly_run_refreshes_the_weights():
    sw.check_run({"event": "push", "status": "completed"})
    sw.check_run({"event": "schedule", "status": "completed"})
    for run in ({"event": "pull_request", "status": "completed"}, {"event": "push", "status": "in_progress"}):
        with pytest.raises(sw.Refused):
            sw.check_run(run)


def test_each_file_takes_its_longest_time_over_the_pythons():
    got = sw.merge({"shard-durations-py3.12-1-of-2": {"tests/test_a.py": 10.0},
                    "shard-durations-py3.12-2-of-2": {"tests/test_b.py": 3.0},
                    "shard-durations-py3.11-1-of-2": {"tests/test_a.py": 12.5},
                    "shard-durations-py3.11-2-of-2": {"tests/test_b.py": 2.0}})
    assert got == {"tests/test_a.py": 12.5, "tests/test_b.py": 3.0}


def test_a_run_missing_a_shard_s_times_is_refused():
    with pytest.raises(sw.Refused, match="shard\\(s\\) 2/2"):
        sw.merge({"shard-durations-py3.12-1-of-2": {"tests/test_a.py": 10.0}})
    with pytest.raises(sw.Refused):
        sw.merge({})


def test_the_weights_keep_what_was_not_measured_and_drop_what_is_gone():
    old = {"tests/test_a.py": 5.0, "tests/test_b.py": 7.5, "tests/test_gone.py": 9.0}
    text = sw.render(old, {"tests/test_a.py": 40.04, "tests/test_c.py": 0.4, "tests/test_d.py": 2.0},
                     ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_d.py"])
    assert json.loads(text) == {"tests/test_a.py": 40.0, "tests/test_b.py": 7.5, "tests/test_d.py": 2.0}


def test_rendering_the_weights_unchanged_writes_the_same_file():
    with open(conftest._WEIGHTS, encoding="utf-8") as f:
        text = f.read()
    files = [f for f in json.loads(text) if os.path.exists(os.path.join(ROOT, f))]
    assert sw.render(json.loads(text), {}, files) == text
