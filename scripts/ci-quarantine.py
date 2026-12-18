#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Flaky tests: the quarantine list (tests/quarantine.yml), one retry in CI's full tier, and what a run says about
both, so that one flaky test cannot fail a whole run while a real failure still does.

    ci-quarantine.py check                                   the list holds (what tests/test_ci_quarantine.py runs)
    ci-quarantine.py node [--title T] -- NODE_TEST_ARGS...   node --test, judged (scripts/dev, setup.yml, test.yml)
    ci-quarantine.py playwright --report FILE --status N [--title T]
                                                             judge a Playwright run by its JSON report
                                                             (scripts/ci-browsers.sh)

pytest takes the same list and the same retry through tests/conftest.py (PytestPlugin below).

A quarantined test still runs. When it fails, its failure is reported (the log, the job's summary, a warning on the
run) and does not fail the job; when it passes, the summary says so, a hint that its entry can go. A test that fails
and then passes on its retry is a flaky test: reported the same way, never silently passed. Anything a judge cannot
account for (a run that failed with no failed test named, a Playwright error outside the tests, a report that is
missing) fails the job as it would have without this file.

Environment:

    SUSLIK_TEST_RETRIES  how many more times a failed test runs: CI's full tier sets 1; unset (laptops, the fast
                         tier) it is 0 and nothing is run twice
    SUSLIK_QUARANTINE    1: a quarantined test's failure does not fail the run; 0: it does. Unset: on in CI (CI=true,
                         which every GitHub Actions job has), off on a laptop, where a failure is a failure
    GITHUB_STEP_SUMMARY  the job's summary, where the report is added (only when there is something to report)
    GITHUB_OUTPUT        pytest only: gets flaky=true when a test passed on its retry

The list is a small, fixed subset of YAML (below), read without PyYAML: the Playwright image and the runners'
own python3 have no PyYAML. tests/test_ci_quarantine.py holds this reader to PyYAML's reading of the real file.
Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIST = os.path.join(ROOT, "tests", "quarantine.yml")
NODE_REPORTER = os.path.join(ROOT, "scripts", "node-test-results.mjs")
MAX_DAYS = 14                       # an entry older than this fails tests/test_ci_quarantine.py: fix the test or renew
REQUIRED = ("id", "reason", "since", "link")
OPTIONAL = ("project",)             # Playwright only: the one browser it flakes in (none: every project)
MAX_RETRIES = 3

# The kind of test an id names, by its file: pytest, node --test, Playwright.
KINDS = (("pytest", (".py",)), ("playwright", (".spec.mjs", ".spec.js", ".spec.ts")),
         ("node", (".test.mjs", ".test.js", ".test.cjs")))


try:                                # tryfirst: before pytest's own protocol (where pytest is; the judges need none)
    import pytest as _pytest

    _tryfirst = _pytest.hookimpl(tryfirst=True)
except ImportError:
    def _tryfirst(f):
        return f


class ListError(ValueError):
    """tests/quarantine.yml is not in the form this file reads."""


# ---------------------------------------------------------------------------------------------- the list


_KEY = re.compile(r"^(?P<indent>  - |    )(?P<key>[a-z_]+):(?: (?P<value>.*))?$")
_DATE = re.compile(r"^\d{4}-\d\d-\d\d$")
_URL = re.compile(r"^https://[^\s#]+$")


def _scalar(raw: str, where: str) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except ValueError as e:
            raise ListError(f"{where}: a double-quoted value must be one JSON string ({e})") from None
        if not isinstance(value, str):
            raise ListError(f"{where}: not a string")
        return value
    if raw.startswith("'"):
        if len(raw) < 2 or not raw.endswith("'") or "'" in raw[1:-1].replace("''", ""):
            raise ListError(f"{where}: a single-quoted value must end its line")
        return raw[1:-1].replace("''", "'")
    # Unquoted, only a date (`since`) or an https:// address (`link`): what YAML reads as that text, or as that day.
    # Anything else might be read as something else (yes, no, null, a number), so it is written in quotes.
    if not (_DATE.match(raw) or _URL.match(raw)):
        raise ListError(f"{where}: write this value in double quotes: {raw!r}")
    return raw


def parse(text: str) -> list[dict]:
    """The entries of a quarantine list. The form, and nothing else:

        quarantine:                 (or `quarantine: []`)
          - id: "<file>::<test>"
            project: "webkit"       (Playwright only, optional)
            reason: "..."
            since: 2026-12-14
            link: https://...
    """
    entries: list[dict] = []
    header = False
    for n, line in enumerate(text.splitlines(), 1):
        where = f"tests/quarantine.yml:{n}"
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not header:
            if line.rstrip() in ("quarantine:", "quarantine: []"):
                header = line.rstrip()
                continue
            raise ListError(f"{where}: the list starts with `quarantine:`")
        if header == "quarantine: []":
            raise ListError(f"{where}: `quarantine: []` is an empty list; list the entries under `quarantine:`")
        m = _KEY.match(line.rstrip())
        if not m or m["value"] is None:
            raise ListError(f"{where}: not `  - key: value` or `    key: value`: {line!r}")
        if m["indent"] == "  - ":
            entries.append({})
        elif not entries:
            raise ListError(f"{where}: an entry starts with `  - `")
        if m["key"] in entries[-1]:
            raise ListError(f"{where}: {m['key']} twice in one entry")
        entries[-1][m["key"]] = _scalar(m["value"], where)
    if not header:
        raise ListError("tests/quarantine.yml: no `quarantine:` list")
    return entries


def load(path: str | None = None) -> list[dict]:
    with open(path or LIST, encoding="utf-8") as f:
        return parse(f.read())


def kind_of(test_id: str) -> str | None:
    path = test_id.split("::", 1)[0]
    for kind, suffixes in KINDS:
        if path.endswith(suffixes):
            return kind
    return None


def problems(entries: list[dict], today: dt.date, root: str | None = ROOT) -> list[str]:
    """Why the list does not hold, one line each; empty when it does."""
    out = []
    seen = set()
    for i, e in enumerate(entries, 1):
        name = f"entry {i} ({e.get('id') or 'no id'})"
        for field in REQUIRED:
            if not str(e.get(field, "")).strip():
                out.append(f"{name}: no {field}")
        for field in e:
            if field not in REQUIRED + OPTIONAL:
                out.append(f"{name}: unknown field {field!r} (fields: {', '.join(REQUIRED + OPTIONAL)})")
        test_id = str(e.get("id", ""))
        if test_id:
            kind = kind_of(test_id)
            path, sep, test = test_id.partition("::")
            if kind is None or not sep or not test.strip():
                out.append(f"{name}: an id is `<file>::<test>`, the file a pytest, node --test or Playwright one")
            elif root is not None and not os.path.isfile(os.path.join(root, path)):
                out.append(f"{name}: no file {path}")
            if "project" in e and kind != "playwright":
                out.append(f"{name}: only a Playwright entry names a project")
            key = (test_id, e.get("project"))
            if key in seen:
                out.append(f"{name}: listed twice")
            seen.add(key)
        since = str(e.get("since", ""))
        if since:
            try:
                day = dt.date.fromisoformat(since)
            except ValueError:
                out.append(f"{name}: since is not a date (YYYY-MM-DD): {since!r}")
            else:
                if day > today:
                    out.append(f"{name}: since {since} is after today")
                elif (today - day).days > MAX_DAYS:
                    out.append(f"{name}: quarantined since {since}, {(today - day).days} days, over {MAX_DAYS}: "
                               "fix the test and remove the entry, or renew it (a new date, and why it still flakes)")
        link = str(e.get("link", ""))
        if link and not link.startswith("https://"):
            out.append(f"{name}: link is not an https:// address of an issue or of the evidence: {link!r}")
    return out


def enabled(env=os.environ) -> bool:
    flag = env.get("SUSLIK_QUARANTINE", "")
    if flag in ("0", "1"):
        return flag == "1"
    if flag:
        raise ListError(f"SUSLIK_QUARANTINE is 0 or 1, not {flag!r}")
    return env.get("CI", "") == "true"


def retries(env=os.environ) -> int:
    raw = env.get("SUSLIK_TEST_RETRIES", "") or "0"
    if not raw.isdigit() or int(raw) > MAX_RETRIES:
        raise ListError(f"SUSLIK_TEST_RETRIES is 0 to {MAX_RETRIES}, not {raw!r}")
    return int(raw)


class Quarantine:
    """The entries that apply: none when quarantine is off."""

    def __init__(self, entries: list[dict], on: bool = True):
        self.on = on
        self.entries = entries if on else []

    @classmethod
    def from_env(cls, env=os.environ) -> "Quarantine":
        """SUSLIK_QUARANTINE_LIST names another list (the tests of this file do)."""
        on = enabled(env)
        return cls(load(env.get("SUSLIK_QUARANTINE_LIST") or LIST) if on else [], on)

    def find(self, test_id: str, project: str | None = None) -> dict | None:
        for e in self.entries:
            if e.get("id") == test_id and (not e.get("project") or e.get("project") == project):
                return e
        return None


# ---------------------------------------------------------------------------------------------- the report


def _annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _excerpt(text: str, lines: int = 12, head: bool = False) -> str:
    """The lines of a failure worth a glance: pytest's last (where its traceback ends), node's and Playwright's first
    (where their message is)."""
    all_lines = _ANSI.sub("", text or "").strip().splitlines()
    cut = "\n".join(all_lines[:lines] if head else all_lines[-lines:])
    return cut[:1500] if head else cut[-1500:]


class Report:
    """What one run of a suite has to say about flaky and quarantined tests."""

    def __init__(self, title: str, head: bool = True):
        self.title = title
        self.head = head                                      # a failure's message is at its head (not pytest's)
        self.flaky: list[tuple[str, str]] = []                 # (name, the first failure)
        self.quarantined_failed: list[tuple[str, dict, str]] = []
        self.quarantined_passed: list[tuple[str, dict]] = []
        self.failed: list[str] = []                           # real failures, named for the summary

    def __bool__(self):
        return bool(self.flaky or self.quarantined_failed or self.quarantined_passed)

    def lines(self) -> list[str]:
        """The log's lines. A test's first line is `flaky test: <name>`, `quarantined test failed: <name>` or
        `quarantined test passed: <name>` and nothing else (scripts/ci-flakes.py reads them); the rest is indented."""
        out = []
        for name, first in self.flaky:
            out += [f"flaky test: {name}", "    failed, then passed on its retry; its failure:"]
            out += ["      " + line for line in _excerpt(first, 6, self.head).splitlines()]
        for name, e, failure in self.quarantined_failed:
            out += [f"quarantined test failed: {name}", f"    does not fail the run: {e['reason']} ({e['link']})"]
            out += ["      " + line for line in _excerpt(failure, 6, self.head).splitlines()]
        for name, e in self.quarantined_passed:
            out += [f"quarantined test passed: {name}", f"    since {e['since']}: remove its entry once it stays green"]
        return out

    def markdown(self) -> str:
        out = [f"### {self.title}: flaky and quarantined tests", ""]
        if self.failed:
            out += [f"{len(self.failed)} test(s) failed for real; this run fails.", ""]
        if self.flaky:
            out += [f"**Flaky** ({len(self.flaky)}): failed, then passed on the retry. Candidates for "
                    "tests/quarantine.yml (`scripts/ci-flakes.py` proposes entries).", ""]
            for name, first in self.flaky:
                out += [f"- `{name}`", "", "  ```", *("  " + x for x in _excerpt(first, head=self.head).splitlines()),
                        "  ```"]
            out.append("")
        if self.quarantined_failed:
            out += [f"**Quarantined, failed** ({len(self.quarantined_failed)}): reported, not failing the job.", ""]
            for name, e, failure in self.quarantined_failed:
                out += [f"- `{name}`: {e['reason']} (since {e['since']}, {e['link']})", "", "  ```",
                        *("  " + x for x in _excerpt(failure, head=self.head).splitlines()), "  ```"]
            out.append("")
        if self.quarantined_passed:
            out += [f"**Quarantined, passed** ({len(self.quarantined_passed)}): remove the entry once it stays "
                    "green.", ""]
            out += [f"- `{name}` (since {e['since']})" for name, e in self.quarantined_passed]
            out.append("")
        return "\n".join(out) + "\n"

    def publish(self, emit=None, env=os.environ) -> None:
        """The plain lines to the log, warnings on the run and the job's summary, when there is something to say."""
        if not self:
            return
        emit = emit or (lambda line: print(line, flush=True))
        emit(f"== {self.title}: flaky and quarantined tests ==")
        for line in self.lines():
            emit(line)
        if env.get("GITHUB_ACTIONS") == "true":
            for name, _ in self.flaky:
                emit(f"::warning title=Flaky test::{_annotation('flaky test: ' + name)}")
            for name, e, _ in self.quarantined_failed:
                emit("::warning title=Quarantined test failed::"
                     + _annotation(f"quarantined test failed: {name}\n{e['reason']} ({e['link']})"))
        summary = env.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(self.markdown())


# ---------------------------------------------------------------------------------------------- pytest


class PytestPlugin:
    """Registered by tests/conftest.py. A failed test runs again SUSLIK_TEST_RETRIES times (its fixtures set up
    afresh); only its last run is reported to pytest, and a test that passed on a retry is reported as flaky. A
    quarantined test's failure is reported to pytest as an xfail (`x`, with the entry's reason), and in full in
    this plugin's section of the log and in the job's summary."""

    def __init__(self, quarantine: Quarantine, retries: int, title: str = "pytest"):
        self.quarantine = quarantine
        self.retries = retries
        self.report = Report(title, head=False)

    @_tryfirst
    def pytest_runtest_protocol(self, item, nextitem):
        from _pytest.runner import runtestprotocol

        test_id = item.nodeid                 # relative to the rootdir: the repository's, by pytest.ini
        entry = self.quarantine.find(test_id)
        if not self.retries and entry is None:
            return None                       # pytest's own protocol: nothing here touches the test
        item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
        first_failure = None
        for attempt in range(self.retries + 1):
            # Torn down as pytest would before nextitem; a retry sets up again whatever that removed.
            reports = runtestprotocol(item, nextitem=nextitem, log=False)
            failed = [r for r in reports if r.failed]
            if not failed:
                break
            if first_failure is None:
                first_failure = failed[0].longreprtext
            if item.session.shouldfail or item.session.shouldstop:
                break
        last_failed = [r for r in reports if r.failed]
        if first_failure is not None and not last_failed:
            # JUnit XML takes a test's properties from its teardown report
            reports[-1].user_properties.append(("flaky", "failed, then passed on its retry"))
            self.report.flaky.append((test_id, first_failure))
        if entry is not None:
            if last_failed:
                self.report.quarantined_failed.append((test_id, entry, last_failed[0].longreprtext))
                for r in last_failed:
                    # as pytest reports an xfail: no failure, the reason in -rx and in JUnit's <skipped>
                    r.outcome = "skipped"
                    r.wasxfail = f"quarantined: {entry['reason']} ({entry['link']})"
            else:
                self.report.quarantined_passed.append((test_id, entry))
        for r in reports:
            item.ihook.pytest_runtest_logreport(report=r)
        item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
        return True

    def pytest_terminal_summary(self, terminalreporter):
        if self.report:
            terminalreporter.section("flaky and quarantined tests")
            self.report.publish(terminalreporter.write_line)
        # A shard that passed on a retry leaves no mark (test.yml, "Remember that it passed"): the fast tier, which
        # gives no second try, would take the mark for a first-time pass.
        output = os.environ.get("GITHUB_OUTPUT")
        if self.report.flaky and output:
            with open(output, "a", encoding="utf-8") as f:
                f.write("flaky=true\n")


def pytest_plugin(env=os.environ) -> PytestPlugin | None:
    """The plugin tests/conftest.py registers, or None when it has nothing to do (no retries, quarantine off)."""
    quarantine = Quarantine.from_env(env=env)
    n = retries(env)
    if not n and not quarantine.entries:
        return None
    return PytestPlugin(quarantine, n)


# ---------------------------------------------------------------------------------------------- node --test


def _node_results(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def node_id(result: dict) -> str:
    """`<file from the repository's root>::<test>`: the test's own name, as node's "failing tests" list prints it."""
    return os.path.relpath(result["file"], ROOT).replace(os.sep, "/") + "::" + result["name"]


# A failure that only repeats another one: a parent whose subtests failed, a test its parent's hook cancelled.
_ECHOES = ("subtestsFailed", "cancelledByParent")


def _node_run(args: list[str], results: str, node: str) -> int:
    cmd = [node, "--test", "--test-reporter=spec", "--test-reporter-destination=stdout",
           f"--test-reporter={NODE_REPORTER}", f"--test-reporter-destination={results}", *args]
    sys.stdout.flush()
    return subprocess.run(cmd).returncode


def run_node(args: list[str], quarantine: Quarantine, n_retries: int, title: str, node: str = "node",
             env=os.environ) -> int:
    """node --test ARGS; failed test files run again, n_retries times; the exit status after quarantine."""
    report = Report(title)
    # a quoted glob (node expands it itself) expanded here, so that a retry can name only the files that failed
    args = [x for a in args for x in (sorted(glob.glob(a)) or [a] if not a.startswith("-") and glob.has_magic(a)
                                      else [a])]
    with tempfile.TemporaryDirectory(prefix="node-test-results-") as tmp:
        attempts = []                                       # per run: {id: (outcome, error, file)}
        run_args = list(args)
        for attempt in range(n_retries + 1):
            path = os.path.join(tmp, f"results-{attempt}.jsonl")
            status = _node_run(run_args, path, node)
            outcomes = {}
            for r in _node_results(path):
                if r.get("file") is None or r.get("skip") or r.get("todo"):
                    continue
                if r["outcome"] == "fail" and r.get("failureType") in _ECHOES:
                    continue
                prev = outcomes.get(node_id(r))
                if prev and prev[0] == "fail":
                    continue                                # two tests of one name: a failure of either stands
                outcomes[node_id(r)] = (r["outcome"], r.get("error") or "", r["file"])
            attempts.append(outcomes)
            failed_files = sorted({f for o, _, f in outcomes.values() if o == "fail"})
            if status != 0 and not failed_files:
                print(f"{title}: node --test exited {status} with no failed test named: the run fails", flush=True)
                return status or 1
            if not failed_files or attempt == n_retries:
                break
            # the files with a failed test, run again with the same options (the arguments that are not files)
            failed_real = {os.path.realpath(f) for f in failed_files}
            run_args = [a for a in args if not os.path.isfile(a)] + \
                       [a for a in args if os.path.isfile(a) and os.path.realpath(a) in failed_real]
            print(f"\n{title}: running again the {len(failed_files)} file(s) with a failed test "
                  f"(retry {attempt + 1} of {n_retries})", flush=True)
    names = set().union(*attempts)
    for name in sorted(names):
        seen = [a[name] for a in attempts if name in a]
        failures = [err for o, err, _ in seen if o == "fail"]
        passed = any(o == "pass" for o, _, _ in seen)
        if not failures:
            if (e := quarantine.find(name)) is not None:
                report.quarantined_passed.append((name, e))
            continue
        if passed:
            report.flaky.append((name, failures[0]))
            continue
        e = quarantine.find(name)
        if e is not None:
            report.quarantined_failed.append((name, e, failures[-1]))
        else:
            report.failed.append(name)
    report.publish(env=env)
    return 1 if report.failed else 0


# ---------------------------------------------------------------------------------------------- Playwright


def _playwright_tests(suite: dict, titles: list[str], prefix: str):
    here = titles + ([suite["title"]] if suite.get("title") and not suite.get("file") == suite.get("title") else [])
    for spec in suite.get("specs", []):
        name = prefix + spec["file"] + "::" + " > ".join(here + [spec["title"]])
        for test in spec.get("tests", []):
            yield name, test
    for child in suite.get("suites", []):
        yield from _playwright_tests(child, here, prefix)


def _playwright_error(result: dict) -> str:
    errors = result.get("errors") or ([result["error"]] if result.get("error") else [])
    return "\n".join(str(e.get("stack") or e.get("message") or e) for e in errors)


def judge_playwright(report_path: str, status: int, quarantine: Quarantine, title: str, env=os.environ) -> int:
    """The exit status of a Playwright run that exited `status`, by its JSON report: 0 when every failed test is
    quarantined; the run's own status when anything else went wrong."""
    report = Report(title)
    try:
        with open(report_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"{title}: no Playwright report to judge ({e}): the run's status {status} stands", flush=True)
        return status
    root_dir = data.get("config", {}).get("rootDir", "")
    rel = os.path.relpath(root_dir, ROOT).replace(os.sep, "/") if root_dir else "."
    if not root_dir or rel.startswith(".."):
        print(f"{title}: the report's rootDir {root_dir!r} is not in {ROOT}: the run's status {status} stands",
              flush=True)
        return status
    prefix = "" if rel == "." else rel + "/"
    unexpected = 0
    for suite in data.get("suites", []):
        for name, test in _playwright_tests(suite, [], prefix):
            project = test.get("projectName") or None
            label = f"{name} [{project}]" if project else name
            results = test.get("results", [])
            outcome = test.get("status")
            e = quarantine.find(name, project)
            if outcome == "flaky":
                first = next((r for r in results if r.get("status") not in ("passed", "skipped")), {})
                report.flaky.append((label, _playwright_error(first)))
            elif outcome == "unexpected":
                unexpected += 1
                if any(r.get("status") == "interrupted" for r in results):
                    report.failed.append(label)             # stopped, not failed: nothing to quarantine
                elif e is not None:
                    report.quarantined_failed.append((label, e, _playwright_error(results[-1] if results else {})))
                else:
                    report.failed.append(label)
            elif outcome == "expected" and e is not None:
                report.quarantined_passed.append((label, e))
    stats = data.get("stats", {})
    errors = data.get("errors") or []
    trouble = []
    if errors:
        trouble.append(f"{len(errors)} error(s) outside the tests: "
                       + "; ".join(str(x.get("message", x))[:300] for x in errors))
    if stats.get("unexpected", unexpected) != unexpected:
        trouble.append(f"the report counts {stats.get('unexpected')} unexpected test(s), its tests {unexpected}")
    if status != 0 and not unexpected and not trouble:
        trouble.append(f"Playwright exited {status} with no failed test")
    report.publish(env=env)
    for t in trouble:
        print(f"{title}: {t}: the run's status {status or 1} stands", flush=True)
    if trouble or report.failed:
        return status or 1
    return 0


# ---------------------------------------------------------------------------------------------- CLI


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="the list holds: every entry has a reason, a date not over 14 days old, a link")
    p_node = sub.add_parser("node", help="node --test ARGS, with retries and quarantine")
    p_node.add_argument("--title", default="node --test")
    p_node.add_argument("--node", default="node")
    p_node.add_argument("args", nargs=argparse.REMAINDER)
    p_pw = sub.add_parser("playwright", help="judge a Playwright run by its JSON report")
    p_pw.add_argument("--report", required=True)
    p_pw.add_argument("--status", type=int, required=True)
    p_pw.add_argument("--title", default="Playwright")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "check":
            found = problems(load(), dt.date.today())
            for p in found:
                print(f"tests/quarantine.yml: {p}", file=sys.stderr)
            return 1 if found else 0
        quarantine = Quarantine.from_env()
        if a.cmd == "node":
            args = a.args[1:] if a.args[:1] == ["--"] else a.args
            if not args:
                ap.error("node: no arguments for node --test")
            return run_node(args, quarantine, retries(), a.title, node=a.node)
        return judge_playwright(a.report, a.status, quarantine, a.title)
    except ListError as e:
        print(f"ci-quarantine: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
