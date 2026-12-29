# SPDX-License-Identifier: AGPL-3.0-only
"""Flaky tests in CI (scripts/ci-quarantine.py, tests/quarantine.yml): every entry of the quarantine list has a reason,
a date and a link and is at most 14 days old; a quarantined test's failure does not fail pytest, node --test or
Playwright while any other failure still does; a test that fails and then passes on its retry is named flaky; and
nothing retries unless CI's full tier asks (SUSLIK_TEST_RETRIES)."""
import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "ci-quarantine.py")
spec = importlib.util.spec_from_file_location("ci_quarantine", SCRIPT)
cq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cq)
flakes_spec = importlib.util.spec_from_file_location("ci_flakes", os.path.join(ROOT, "scripts", "ci-flakes.py"))
cf = importlib.util.module_from_spec(flakes_spec)
flakes_spec.loader.exec_module(cf)

TODAY = dt.date(2026, 12, 14)
GOOD = {"id": "tests/test_ci_quarantine.py::test_x", "reason": "flakes under load", "since": "2026-12-10",
        "link": "https://github.com/jagajaga/suslik/issues/1"}


def entry_text(entries):
    out = ["quarantine:"]
    for e in entries:
        first = True
        for k, v in e.items():
            out.append(("  - " if first else "    ") + f"{k}: {json.dumps(v)}")
            first = False
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------------------------- the list


def test_the_list_holds_today():
    """Every entry: a reason, a date not over 14 days old, a link, a file that exists. An entry past 14 days fails
    here: fix the test and remove the entry, or renew it."""
    entries = cq.load()
    assert cq.problems(entries, dt.date.today()) == []


def test_the_list_reads_as_yaml_reads_it():
    """The list is read without PyYAML (the Playwright image has none); its reading is PyYAML's, dates as text."""
    with open(cq.LIST, encoding="utf-8") as f:
        text = f.read()
    as_yaml = (yaml.safe_load(text) or {}).get("quarantine") or []
    as_yaml = [{k: v.isoformat() if isinstance(v, dt.date) else v for k, v in e.items()} for e in as_yaml]
    assert cq.parse(text) == as_yaml


@pytest.mark.parametrize("value", ['"a: b # c \\"quoted\\""', "'it''s'", '"yes"', "2026-12-14",
                                   "https://github.com/jagajaga/suslik/actions/runs/1/job/2",
                                   '"setup/e2e/flow.spec.mjs::digitalocean: the page > its key"'])
def test_a_value_reads_as_yaml_reads_it(value):
    text = f"quarantine:\n  - id: {value}\n    reason: \"x\"\n"
    expected = yaml.safe_load(text)["quarantine"]
    expected = [{k: v.isoformat() if isinstance(v, dt.date) else v for k, v in e.items()} for e in expected]
    assert cq.parse(text) == expected


@pytest.mark.parametrize("text", [
    "quarantine:\n  - id: a: b\n", "quarantine:\n  - id: x #y\n", "quarantine:\n  - id: yes\n",
    "quarantine:\n  - reason: plain words\n", "quarantine:\n  - since: 2026-12-14 #x\n",
    "quarantine:\n  - link: http://x\n", 'quarantine:\n - id: "x"\n', 'entries:\n  - id: "x"\n',
    'quarantine:\n  - id: "x"\n    id: "y"\n', 'quarantine:\n    reason: "x"\n', 'quarantine:\n  - id: ["x"]\n',
    'quarantine: []\n  - id: "x"\n', 'quarantine:\n  - id: "x" "y"\n', "quarantine:\n  - id: 'x\n"])
def test_the_reader_refuses_what_it_would_read_otherwise_than_yaml(text):
    with pytest.raises(cq.ListError):
        cq.parse(text)


def test_an_empty_list_is_empty():
    assert cq.parse("# nothing\nquarantine:\n") == [] == cq.parse("quarantine: []\n")


def test_a_good_entry_holds():
    assert cq.problems(cq.parse(entry_text([GOOD])), TODAY) == []


@pytest.mark.parametrize("field", ["reason", "since", "link", "id"])
def test_an_entry_without_a_reason_date_link_or_id_fails(field):
    e = {k: v for k, v in GOOD.items() if k != field}
    found = cq.problems(cq.parse(entry_text([e])), TODAY)
    assert any(f"no {field}" in p for p in found), found
    blank = dict(GOOD, **{field: "  "})
    assert any(f"no {field}" in p for p in cq.problems([blank], TODAY))


def test_an_entry_over_14_days_old_fails_and_14_days_holds():
    assert cq.problems([dict(GOOD, since=(TODAY - dt.timedelta(days=14)).isoformat())], TODAY) == []
    found = cq.problems([dict(GOOD, since=(TODAY - dt.timedelta(days=15)).isoformat())], TODAY)
    assert len(found) == 1 and "15 days, over 14" in found[0] and "renew" in found[0], found


@pytest.mark.parametrize("change, says", [
    ({"since": "14 Dec"}, "not a date"), ({"since": "2026-12-15"}, "after today"),
    ({"link": "http://example.org/1"}, "https://"), ({"owner": "me"}, "unknown field"),
    ({"id": "tests/test_ci_quarantine.py"}, "<file>::<test>"), ({"id": "README.md::x"}, "<file>::<test>"),
    ({"id": "tests/test_no_such_file.py::test_x"}, "no file"), ({"project": "webkit"}, "only a Playwright"),
])
def test_an_entry_that_is_wrong_says_how(change, says):
    found = cq.problems([dict(GOOD, **change)], TODAY)
    assert any(says in p for p in found), found


def test_one_test_listed_twice_fails():
    assert any("twice" in p for p in cq.problems([GOOD, dict(GOOD)], TODAY))


def test_check_exits_1_on_a_bad_list(tmp_path, monkeypatch):
    bad = tmp_path / "q.yml"
    bad.write_text(entry_text([{k: v for k, v in GOOD.items() if k != "reason"}]), encoding="utf-8")
    monkeypatch.setattr(cq, "LIST", str(bad))
    assert cq.main(["check"]) == 1
    bad.write_text(entry_text([dict(GOOD, since=dt.date.today().isoformat())]), encoding="utf-8")
    assert cq.main(["check"]) == 0


# ---------------------------------------------------------------------------------------------- when it is on


def test_quarantine_is_on_in_ci_only_and_retries_only_when_asked():
    assert cq.enabled({"CI": "true"}) and not cq.enabled({})
    assert not cq.enabled({"CI": "true", "SUSLIK_QUARANTINE": "0"})
    assert cq.enabled({"SUSLIK_QUARANTINE": "1"})
    assert cq.retries({}) == 0 and cq.retries({"SUSLIK_TEST_RETRIES": ""}) == 0
    assert cq.retries({"SUSLIK_TEST_RETRIES": "1"}) == 1
    for bad in ("-1", "x", "9"):
        with pytest.raises(cq.ListError):
            cq.retries({"SUSLIK_TEST_RETRIES": bad})
    # a laptop (no CI, no retries): pytest runs as it always did, with nothing registered
    assert cq.pytest_plugin({}) is None


# ---------------------------------------------------------------------------------------------- pytest

PYTEST_FILE = '''
import os
import pytest

STATE = os.path.join(os.path.dirname(__file__), "state")
SETUPS = []


@pytest.fixture(scope="module")
def once():
    SETUPS.append("module")


@pytest.fixture
def each():
    SETUPS.append("function")


def test_flaky(once, each):
    n = int(open(STATE).read()) if os.path.exists(STATE) else 0
    open(STATE, "w").write(str(n + 1))
    assert n >= 1, "fails the first time"


def test_quarantined():
    assert False, "always fails"


def test_setups_after_the_retry():
    assert SETUPS.count("module") == 1, SETUPS
'''


def run_pytest(tmp_path, env_extra, real_failure=False, entries=None):
    """A pytest run in tmp_path with this repository's tests/conftest.py hooks (what registers the plugin)."""
    (tmp_path / "test_q.py").write_text(PYTEST_FILE + ("\n\ndef test_real():\n    assert False\n"
                                                       if real_failure else ""), encoding="utf-8")
    conftest = os.path.join(ROOT, "tests", "conftest.py")
    (tmp_path / "conftest.py").write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('repo_conftest', {conftest!r})\n"
        "m = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(m)\n"
        "pytest_configure = m.pytest_configure\n", encoding="utf-8")
    listed = tmp_path / "quarantine.yml"
    listed.write_text(entry_text(entries if entries is not None else
                                 [dict(GOOD, id="test_q.py::test_quarantined", reason="always fails here")]),
                      encoding="utf-8")
    (tmp_path / "state").unlink(missing_ok=True)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "SUSLIK_", "GITHUB_")) and k != "CI"}
    env.update({"SUSLIK_QUARANTINE_LIST": str(listed), "GITHUB_STEP_SUMMARY": str(summary)}, **env_extra)
    r = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rpsxfE", "--rootdir",
                        str(tmp_path), "-c", os.devnull, "-o", "console_output_style=classic", str(tmp_path)],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    return r, summary.read_text(encoding="utf-8")


def test_pytest_a_quarantined_failure_does_not_fail_the_run_and_is_reported(tmp_path):
    r, summary = run_pytest(tmp_path, {"CI": "true", "SUSLIK_TEST_RETRIES": "1", "GITHUB_ACTIONS": "true"})
    out = r.stdout
    assert r.returncode == 0, out[-3000:]
    assert "XFAIL test_q.py::test_quarantined - quarantined: always fails here" in out
    assert "quarantined test failed: test_q.py::test_quarantined\n" in out and "always fails" in out
    assert "::warning title=Quarantined test failed::quarantined test failed: test_q.py::test_quarantined" in out
    assert "**Quarantined, failed** (1)" in summary and "`test_q.py::test_quarantined`" in summary
    # the flaky test passed on its retry, named as flaky, with its first failure; the module fixture set up once
    assert "flaky test: test_q.py::test_flaky\n" in out and "fails the first time" in out
    assert "**Flaky** (1)" in summary and "PASSED test_q.py::test_setups_after_the_retry" in out


def test_pytest_tells_the_job_that_a_test_passed_on_its_retry(tmp_path):
    """test.yml keeps no mark of such a shard, or the fast tier would pass on a second try."""
    output = tmp_path / "output"
    run_pytest(tmp_path, {"CI": "true", "SUSLIK_TEST_RETRIES": "1", "GITHUB_OUTPUT": str(output)})
    assert output.read_text(encoding="utf-8") == "flaky=true\n"
    output.unlink()
    # nothing to tell when the first failure is the result (no retry)
    run_pytest(tmp_path, {"CI": "true", "GITHUB_OUTPUT": str(output)})
    assert not output.exists()


def test_pytest_a_real_failure_still_fails_the_run(tmp_path):
    r, summary = run_pytest(tmp_path, {"CI": "true", "SUSLIK_TEST_RETRIES": "1"}, real_failure=True)
    assert r.returncode == 1, r.stdout[-3000:]
    assert "FAILED test_q.py::test_real" in r.stdout and "XFAIL test_q.py::test_quarantined" in r.stdout


def test_pytest_quarantine_off_a_quarantined_failure_fails(tmp_path):
    r, _ = run_pytest(tmp_path, {"CI": "true", "SUSLIK_QUARANTINE": "0", "SUSLIK_TEST_RETRIES": "1"})
    assert r.returncode == 1 and "FAILED test_q.py::test_quarantined" in r.stdout, r.stdout[-3000:]


def test_pytest_without_retries_a_flaky_test_fails(tmp_path):
    """The fast tier and a laptop do not retry: the first failure is the result."""
    r, summary = run_pytest(tmp_path, {"CI": "true"})
    assert r.returncode == 1 and "FAILED test_q.py::test_flaky" in r.stdout, r.stdout[-3000:]
    assert "XFAIL test_q.py::test_quarantined" in r.stdout and "Flaky" not in summary


def test_pytest_an_unreadable_list_stops_the_run(tmp_path):
    run_pytest(tmp_path, {"CI": "true"})                                  # writes the test files and the conftest
    (tmp_path / "quarantine.yml").write_text("quarantine:\n  - id: a: b\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "SUSLIK_"))}
    env.update(CI="true", SUSLIK_QUARANTINE_LIST=str(tmp_path / "quarantine.yml"))
    r = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--rootdir", str(tmp_path),
                        "-c", os.devnull, str(tmp_path)], cwd=tmp_path, env=env, capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 4 and "tests/quarantine.yml" in r.stderr, (r.stdout[-2000:], r.stderr[-2000:])


# ---------------------------------------------------------------------------------------------- node --test

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node --test needs node (CI's unit job has it)")

NODE_FLAKY = '''import test from 'node:test';
import assert from 'node:assert';
import fs from 'node:fs';
const STATE = new URL('./state', import.meta.url);
test('flaky one', () => {
  const n = fs.existsSync(STATE) ? Number(fs.readFileSync(STATE, 'utf8')) : 0;
  fs.writeFileSync(STATE, String(n + 1));
  assert.ok(n >= 1, 'fails the first time');
});
'''
NODE_QUARANTINED = '''import test, { describe } from 'node:test';
import assert from 'node:assert';
describe('a group', () => { test('quarantined one', () => { assert.fail('always fails'); }); });
test('fine', () => {});
'''
NODE_REAL = "import test from 'node:test';\ntest('real one', () => { throw new Error('real'); });\n"


def run_node(tmp_path, env_extra, files=("flaky.test.mjs", "quarantined.test.mjs"), entries=None):
    (tmp_path / "flaky.test.mjs").write_text(NODE_FLAKY, encoding="utf-8")
    (tmp_path / "quarantined.test.mjs").write_text(NODE_QUARANTINED, encoding="utf-8")
    (tmp_path / "real.test.mjs").write_text(NODE_REAL, encoding="utf-8")
    (tmp_path / "state").unlink(missing_ok=True)
    rel = os.path.relpath(tmp_path / "quarantined.test.mjs", ROOT).replace(os.sep, "/")
    listed = tmp_path / "quarantine.yml"
    listed.write_text(entry_text(entries if entries is not None else
                                 [dict(GOOD, id=f"{rel}::quarantined one", reason="always fails here")]),
                      encoding="utf-8")
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SUSLIK_", "GITHUB_")) and k != "CI"}
    env.update({"SUSLIK_QUARANTINE_LIST": str(listed), "GITHUB_STEP_SUMMARY": str(summary)}, **env_extra)
    r = subprocess.run([sys.executable, SCRIPT, "node", "--", *files], cwd=tmp_path, env=env, capture_output=True,
                       text=True, timeout=120)
    return r, summary.read_text(encoding="utf-8"), rel.rsplit("/", 1)[0]


@needs_node
def test_node_a_quarantined_failure_does_not_fail_the_run_and_a_flaky_test_is_named(tmp_path):
    r, summary, d = run_node(tmp_path, {"CI": "true", "SUSLIK_TEST_RETRIES": "1"})
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    assert f"quarantined test failed: {d}/quarantined.test.mjs::quarantined one\n" in r.stdout
    assert f"flaky test: {d}/flaky.test.mjs::flaky one\n" in r.stdout and "fails the first time" in r.stdout
    # only the file with a failed test ran again
    assert "running again the 2 file(s)" in r.stdout
    assert "**Quarantined, failed** (1)" in summary and "**Flaky** (1)" in summary


@needs_node
def test_node_a_real_failure_still_fails_the_run(tmp_path):
    r, _, _ = run_node(tmp_path, {"CI": "true", "SUSLIK_TEST_RETRIES": "1"},
                       files=("flaky.test.mjs", "quarantined.test.mjs", "real.test.mjs"))
    assert r.returncode == 1, r.stdout[-3000:]


@needs_node
def test_node_quarantine_off_or_no_retry_fails(tmp_path):
    r, _, _ = run_node(tmp_path, {"SUSLIK_TEST_RETRIES": "1"})          # no CI: quarantine off
    assert r.returncode == 1, r.stdout[-3000:]
    r, summary, _ = run_node(tmp_path, {"CI": "true"})                   # no retry: the flaky test's failure stands
    assert r.returncode == 1 and "running again" not in r.stdout, r.stdout[-3000:]


@needs_node
def test_node_a_failure_with_no_test_named_fails(tmp_path):
    r, _, _ = run_node(tmp_path, {"CI": "true"}, files=("no-such.test.mjs",))
    assert r.returncode != 0, r.stdout[-3000:]


# ---------------------------------------------------------------------------------------------- Playwright


def pw_test(project, status, results):
    return {"projectName": project, "status": status,
            "results": [{"status": s, "errors": [{"message": f"Error: {s} in {project}"}] if s != "passed" else []}
                        for s in results]}


def pw_report(tmp_path, tests, errors=(), unexpected=None):
    """A report in the shape Playwright 1.65's JSON reporter writes (a file's suite, a describe in it, specs)."""
    specs = [{"title": t, "file": "flow.spec.mjs", "tests": ts} for t, ts in tests]
    n = sum(1 for _, ts in tests for x in ts if x["status"] == "unexpected")
    data = {"config": {"rootDir": os.path.join(ROOT, "setup", "e2e")},
            "suites": [{"title": "flow.spec.mjs", "file": "flow.spec.mjs", "specs": specs[:1],
                        "suites": [{"title": "a group", "file": "flow.spec.mjs", "specs": specs[1:]}]}],
            "errors": list(errors), "stats": {"expected": 1, "unexpected": n if unexpected is None else unexpected}}
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


PW_ENTRY = dict(GOOD, id="setup/e2e/flow.spec.mjs::a group > the key", project="webkit", reason="webkit under load")


def judge(path, status, entries=(PW_ENTRY,), on=True):
    return cq.judge_playwright(path, status, cq.Quarantine(list(entries), on), "Playwright", env={})


def test_playwright_a_quarantined_failure_does_not_fail_the_run(tmp_path, capsys):
    path = pw_report(tmp_path, [("passes", [pw_test("webkit", "expected", ["passed"])]),
                                ("the key", [pw_test("webkit", "unexpected", ["failed", "failed"]),
                                             pw_test("chromium", "expected", ["passed"])])])
    assert judge(path, 1) == 0
    out = capsys.readouterr().out
    assert "quarantined test failed: setup/e2e/flow.spec.mjs::a group > the key [webkit]\n" in out
    assert judge(path, 1, on=False) == 1                                   # quarantine off: it fails


def test_playwright_a_real_failure_or_another_browser_still_fails(tmp_path):
    other = pw_report(tmp_path, [("passes", [pw_test("firefox", "unexpected", ["failed"])]),
                                 ("the key", [pw_test("webkit", "unexpected", ["failed"])])])
    assert judge(other, 1) == 1
    chromium = pw_report(tmp_path, [("passes", [pw_test("webkit", "expected", ["passed"])]),
                                    ("the key", [pw_test("chromium", "unexpected", ["failed"])])])
    assert judge(chromium, 1) == 1                                         # quarantined in webkit only
    assert judge(chromium, 1, entries=[{k: v for k, v in PW_ENTRY.items() if k != "project"}]) == 0


def test_playwright_a_flaky_test_is_named_and_passes(tmp_path, capsys):
    path = pw_report(tmp_path, [("passes", [pw_test("webkit", "flaky", ["failed", "passed"])]),
                                ("the key", [pw_test("webkit", "expected", ["passed"])])])
    assert judge(path, 0) == 0
    out = capsys.readouterr().out
    assert "flaky test: setup/e2e/flow.spec.mjs::passes [webkit]\n" in out and "Error: failed in webkit" in out
    assert "quarantined test passed: setup/e2e/flow.spec.mjs::a group > the key [webkit]" in out


def test_playwright_what_the_judge_cannot_account_for_keeps_the_runs_status(tmp_path):
    passes = ("passes", [pw_test("webkit", "expected", ["passed"])])
    quarantined_only = [passes, ("the key", [pw_test("webkit", "unexpected", ["failed"])])]
    assert judge(pw_report(tmp_path, quarantined_only), 1) == 0      # each case below differs from it in one way
    assert judge(pw_report(tmp_path, quarantined_only, errors=[{"message": "webServer exited"}]), 1) == 1
    assert judge(pw_report(tmp_path, quarantined_only, unexpected=2), 1) == 1
    assert judge(pw_report(tmp_path, [passes, ("the key", [pw_test("webkit", "unexpected", ["interrupted"])])]), 1) == 1
    assert judge(pw_report(tmp_path, [passes, ("the key", [pw_test("webkit", "expected", ["passed"])])]), 1) == 1
    assert judge(str(tmp_path / "missing.json"), 1) == 1
    assert judge(str(tmp_path / "missing.json"), 130) == 130


FAKE_NPX = """#!/usr/bin/env python3
# npx playwright test, as far as scripts/ci-browsers.sh can tell: a JSON report per run, Playwright's exit status
import json, os, sys
visual = "--project=chromium-visual" in sys.argv
failing = [t for t in os.environ["FAKE_FAILING"].split(",") if t]
tests = [{"title": t, "file": "flow.spec.mjs", "tests": [{"projectName": "webkit",
          "status": "unexpected" if t in failing and not visual else "expected", "results": []}]}
         for t in ("the key", "other")]
with open(os.environ["PLAYWRIGHT_JSON_OUTPUT_FILE"], "w") as f:
    json.dump({"config": {"rootDir": os.getcwd()}, "errors": [], "stats": {"unexpected": 0 if visual else len(failing)},
               "suites": [{"title": "flow.spec.mjs", "file": "flow.spec.mjs", "specs": tests}]}, f)
sys.exit(1 if failing and not visual else 0)
"""


@pytest.mark.skipif(os.getuid() == 0, reason="as root scripts/ci-browsers.sh installs packages first")
@pytest.mark.parametrize("failing, status", [("the key", 0), ("the key,other", 1), ("", 0)])
def test_ci_browsers_judges_each_playwright_run(tmp_path, failing, status):
    """scripts/ci-browsers.sh in a tree of its own (the judge linked in, a fake npx): a quarantined failure passes
    the suite, any other failure fails it."""
    (tmp_path / "setup" / "e2e" / "test-results").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ci-quarantine.py").symlink_to(SCRIPT)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "npx").write_text(FAKE_NPX, encoding="utf-8")
    (tmp_path / "bin" / "npx").chmod(0o755)
    listed = tmp_path / "quarantine.yml"
    listed.write_text(entry_text([dict(GOOD, id="setup/e2e/flow.spec.mjs::the key", project="webkit")]),
                      encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SUSLIK_", "GITHUB_"))}
    env.update(CI="true", PATH=f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}", HOST_UID=str(os.getuid()),
               HOST_GID=str(os.getgid()), SETUP_COMMIT="0" * 40, SUSLIK_QUARANTINE_LIST=str(listed),
               FAKE_FAILING=failing)
    r = subprocess.run([os.path.join(ROOT, "scripts", "ci-browsers.sh")], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == status, r.stdout[-3000:] + r.stderr[-3000:]
    if failing:
        assert "quarantined test failed: setup/e2e/flow.spec.mjs::the key [webkit]\n" in r.stdout
    assert (tmp_path / "setup" / "e2e" / "test-results" / "report-visual.json").exists()
    assert (tmp_path / "setup" / "e2e" / "test-results" / "report-browsers.json").exists()


# ---------------------------------------------------------------------------------------------- the wiring


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def test_every_suite_is_judged():
    """Playwright's two runs in CI write JSON and are judged; scripts/dev runs node --test through the judge;
    Playwright retries only when SUSLIK_TEST_RETRIES asks."""
    browsers = _read("scripts", "ci-browsers.sh")
    assert browsers.count("\nrun ") == 2 and "--reporter=list,json" in browsers
    assert "ci-quarantine.py playwright" in browsers
    assert 'PLAYWRIGHT_JSON_OUTPUT_FILE="test-results/report-$name.json"' in browsers
    assert '--report "test-results/report-$name.json" --status "$s"' in browsers
    dev = _read("scripts", "dev")
    assert not re.search(r"^\s*(?:\S+\)\s.*;\s*)?node --test\b", dev, re.M), "scripts/dev runs node --test unjudged"
    assert "npm test" not in dev and dev.count("node_test ") >= 4 and "ci-quarantine.py\" node" in dev
    # the gateway's tests: package.json's own `npm test` arguments, run through the judge
    npm_test = json.loads(_read("suslik", "package.json"))["scripts"]["test"]
    assert npm_test.startswith("node --test ")
    assert f"node_test {npm_test[len('node --test '):]})" in dev, npm_test
    config = _read("setup", "e2e", "playwright.config.mjs")
    assert "retries: RETRIES," in config and "Number(process.env.SUSLIK_TEST_RETRIES || 0)" in config
    assert re.search(r"def pytest_configure\(config\):.*pytest_plugin\(\)", _read("tests", "conftest.py"), re.S)


# ---------------------------------------------------------------------------------------------- the finder

LOG = """﻿2026-12-14T19:18:29.6101023Z FAILED tests/test_x.py::test_y[a b] - AssertionError: x
2026-12-14T19:18:29.6101023Z ERROR tests/test_z.py
2026-12-14T19:23:44.5299590Z   1 failed
2026-12-14T19:23:44.5361585Z     [webkit] › flow.spec.mjs:1078:1 › digitalocean: the page › its key (1280px) ───────
2026-12-14T19:23:44.5299590Z   1 flaky
2026-12-14T19:23:44.5361585Z     [firefox] › flow.spec.mjs:10:1 › other
2026-12-14T19:23:44.5408676Z   20 skipped
2026-12-14T19:23:44.5408676Z     [chromium] › flow.spec.mjs:10:1 › not in a list
2026-12-14T17:45:57.4032778Z test at setup/test/a.test.mjs:104:1
2026-12-14T17:45:57.4034184Z ✖ a node test (6823.54836ms)
2026-12-14T17:45:57.4034184Z flaky test: tests/test_q.py::test_flaky
2026-12-14T17:45:57.4034184Z     failed, then passed on its retry; its failure:
2026-12-14T17:45:57.4034184Z ##[warning]quarantined test failed: setup/e2e/flow.spec.mjs::x (1280px) [webkit]
"""


def test_the_finder_reads_what_each_suite_prints():
    resolve = cf.Resolver(files=["setup/e2e/flow.spec.mjs", "setup/test/a.test.mjs"])
    assert cf.parse_log(LOG, resolve) == [
        ("tests/test_x.py::test_y[a b]", None, "fail"),
        ("tests/test_z.py", None, "fail"),
        ("setup/e2e/flow.spec.mjs::digitalocean: the page > its key (1280px)", "webkit", "fail"),
        ("setup/e2e/flow.spec.mjs::other", "firefox", "flaky"),
        ("setup/test/a.test.mjs::a node test", None, "fail"),
        ("tests/test_q.py::test_flaky", None, "flaky"),
        ("setup/e2e/flow.spec.mjs::x (1280px)", "webkit", "quarantined"),
    ]


def _job(i, sha, conclusion, name="unit tests (shard 1/8)", branch="b"):
    return {"id": i, "name": name, "conclusion": conclusion, "url": f"https://example.org/job/{i}", "run": i,
            "attempt": 1, "sha": sha, "branch": branch, "event": "pull_request", "when": f"2026-12-14T00:00:{i:02d}Z"}


def test_the_finder_ranks_its_evidence_and_proposes_only_a_failure_then_a_pass_on_one_commit():
    jobs = [_job(1, "aaa", "failure"), _job(2, "aaa", "success"),          # another run on the same sha passed
            _job(3, "bbb", "failure"), _job(4, "ccc", "failure", branch="c"),  # two branches, never green on its sha
            _job(5, "ddd", "failure"), _job(6, "eee", "success"),
            dict(_job(7, "fff", "failure"), run=70), dict(_job(8, "fff", "success"), run=70, attempt=2),
            _job(9, "ggg", "success")]
    named = {1: [("tests/test_a.py::test_other_run", None, "fail")],
             3: [("tests/test_a.py::test_sometimes", None, "fail")],
             4: [("tests/test_a.py::test_sometimes", None, "fail")],
             5: [("tests/test_a.py::test_one_branch", None, "fail")],   # one commit of one branch: broken there
             7: [("tests/test_a.py::test_rerun", None, "fail")],
             9: [("setup/e2e/flow.spec.mjs::x", "webkit", "flaky")]}
    cands = cf.analyse(jobs, named, set())
    assert [(c["id"], c["evidence"]) for c in cands] == [
        ("setup/e2e/flow.spec.mjs::x", "retry"), ("tests/test_a.py::test_rerun", "re-run"),
        ("tests/test_a.py::test_other_run", "same commit"), ("tests/test_a.py::test_sometimes", "some runs")]
    assert cands[1]["rerun_passed"] == ["fff"] and cands[2]["other_run_passed"] == ["aaa"]
    text = cf.render(cands, "header", TODAY)
    proposed = text.split("Proposed entries for tests/quarantine.yml")[1]
    entries = cq.parse("quarantine:\n" + "\n".join(line for line in proposed.splitlines()[1:]
                                                   if line.startswith("  ")))
    # what it proposes is an entry the list takes (a person still reads it and writes the why)
    assert [(e["id"], e.get("project")) for e in entries] == [
        ("setup/e2e/flow.spec.mjs::x", "webkit"), ("tests/test_a.py::test_rerun", None),
        ("tests/test_a.py::test_other_run", None)]
    assert all(set(e) - {"project"} == set(cq.REQUIRED) and e["since"] == "2026-12-14" for e in entries)


def test_the_finder_marks_what_is_already_quarantined_and_proposes_it_not_again():
    jobs = [_job(1, "aaa", "failure"), _job(2, "aaa", "success")]
    cands = cf.analyse(jobs, {1: [("setup/e2e/flow.spec.mjs::x", "webkit", "fail")]},
                       {("setup/e2e/flow.spec.mjs::x", None)})
    assert len(cands) == 1 and cands[0]["quarantined"]
    assert "Proposed entries" not in cf.render(cands, "header", TODAY)


# A mutant harness copies tests/conftest.py into a tree without scripts/ci-quarantine.py or tests/quarantine.yml: the
# copy's pytest still runs in CI (CI=true, SUSLIK_TEST_RETRIES set), with neither retries nor quarantine.
@pytest.mark.parametrize("script", [True, False])
def test_a_copy_of_the_tree_without_the_quarantine_still_runs(tmp_path, script):
    (tmp_path / "tests").mkdir()
    shutil.copy(os.path.join(ROOT, "tests", "conftest.py"), tmp_path / "tests" / "conftest.py")
    if script:
        (tmp_path / "scripts").mkdir()
        shutil.copy(os.path.join(ROOT, "scripts", "ci-quarantine.py"), tmp_path / "scripts" / "ci-quarantine.py")
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "SUSLIK_"))}
    env.update(CI="true", SUSLIK_TEST_RETRIES="1")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_x.py"],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "1 passed" in r.stdout, r.stdout + r.stderr
