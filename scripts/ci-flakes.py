#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Find flaky tests in CI's recent runs and propose entries for tests/quarantine.yml. It proposes; it never edits
the list: a person reads the evidence and adds what holds (scripts/ci-quarantine.py, tests/test_ci_quarantine.py).

    ci-flakes.py [--days 3] [--repo OWNER/NAME] [--workflow test.yml ...] [--json] [--cache DIR]

Reads, through `gh api` (gh logged in, with read access to the repository's Actions):

  - every run of the workflows in the window, every attempt, and their jobs;
  - the log of each failed job: the tests it names as failed (pytest's `FAILED`/`ERROR` lines, Playwright's
    "N failed" and "N flaky" lists, node --test's "failing tests" list), and the `flaky test:` and
    `quarantined test failed:` lines scripts/ci-quarantine.py prints;
  - the warnings ("Flaky test", "Quarantined test failed") on the jobs that passed: with retries a flaky test no
    longer fails its job, so its job's log is not read, and the warning is what is left of it.

A test is a candidate when it failed and then passed on the same commit (it passed on its own retry; a re-run of
the failed run passed; another run on the same head sha passed), or when it failed on some runs only: on commits of
two or more branches, while its job passed on others. Each candidate says which (EVIDENCE below); entries are
proposed for all but the last, which a test broken on main for a while also matches.

Job logs are kept in --cache (they do not change once a job has ended), so a second run reads only new jobs.
Stdlib only.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime as dt
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "jagajaga/suslik"
WORKFLOWS = ("test.yml",)
LOG_PREFIX = re.compile(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
PYTEST = re.compile(r"^(?:FAILED|ERROR) ([\w./-]+\.py(?:::[^\s\[]+(?:\[[^\]]*\])?)?)(?: - .*)?$")
# scripts/ci-quarantine.py's lines and warnings: the test's name is all that follows (its details are indented)
MARK = re.compile(r"^(?:##\[warning\])?(flaky test|quarantined test failed): (.+)$")
PW_BLOCK = re.compile(r"^\s+\d+ (failed|flaky)$")
PW_TEST = re.compile(r"^\s+\[([\w.-]+)\] › (\S+?):\d+:\d+ › (.+?)[\s─]*$")
NODE_AT = re.compile(r"^test at (\S+?):\d+:\d+$")
NODE_FAIL = re.compile(r"^✖ (.+?) \([\d.]+m?s\)$")
LABEL = re.compile(r"^(.*) \[([\w.-]+)\]$")


# ---------------------------------------------------------------------------------------------- GitHub


def gh(path: str, raw: bool = False):
    cmd = ["gh", "api", "-H", "Accept: application/vnd.github+json", path]
    if raw:
        cmd.insert(2, "--allow-escape-sequences")
    out = subprocess.run(cmd, capture_output=True, text=not raw, check=False)
    if out.returncode != 0:
        err = out.stderr if isinstance(out.stderr, str) else out.stderr.decode(errors="replace")
        raise RuntimeError(f"gh api {path}: {err.strip()[:300]}")
    if raw:
        return out.stdout.decode("utf-8", errors="replace")
    return json.loads(out.stdout)


def _pages(path: str, key: str):
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        data = gh(f"{path}{sep}per_page=100&page={page}")
        items = data.get(key, [])
        yield from items
        if len(items) < 100:
            return
        page += 1


def runs(repo: str, workflow: str, since: dt.date, until: dt.date):
    """Every run of the workflow created in [since, until], a day at a time (a listing stops at 1000 runs)."""
    day = since
    while day <= until:
        yield from _pages(f"repos/{repo}/actions/workflows/{workflow}/runs?created={day.isoformat()}", "workflow_runs")
        day += dt.timedelta(days=1)


def jobs_of(repo: str, run: dict) -> list[dict]:
    out = []
    for attempt in range(1, (run.get("run_attempt") or 1) + 1):
        for job in _pages(f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs"):
            out.append({"id": job["id"], "name": job["name"], "conclusion": job.get("conclusion"),
                        "url": job.get("html_url"), "run": run["id"], "attempt": attempt,
                        "sha": run["head_sha"], "branch": run.get("head_branch") or "", "event": run.get("event"),
                        "when": job.get("completed_at") or run.get("created_at")})
    return out


def annotated(repo: str, run: dict) -> set[int]:
    """The check runs (job ids) of a run that carry annotations."""
    return {c["id"] for c in _pages(f"repos/{repo}/check-suites/{run['check_suite_id']}/check-runs", "check_runs")
            if (c.get("output") or {}).get("annotations_count")}


def log_of(repo: str, job_id: int, cache: str | None) -> str:
    path = os.path.join(cache, f"{job_id}.log") if cache else None
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read()
    text = gh(f"repos/{repo}/actions/jobs/{job_id}/logs", raw=True)
    if path:
        os.makedirs(cache, exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
    return text


def warnings_of(repo: str, job_id: int) -> list[str]:
    return [a.get("message", "") for a in gh(f"repos/{repo}/check-runs/{job_id}/annotations?per_page=100")
            if a.get("title") in ("Flaky test", "Quarantined test failed")]


# ---------------------------------------------------------------------------------------------- what a log names


class Resolver:
    """A path as a log prints it (relative to wherever the suite ran) to the file's path in the repository."""

    def __init__(self, root: str = ROOT, files: list[str] | None = None):
        if files is None:
            files = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True,
                                   check=False).stdout.split("\n")
        self.files = set(f for f in files if f)

    def __call__(self, path: str) -> str:
        path = path.lstrip("./") if path.startswith("./") else path
        if path in self.files:
            return path
        found = sorted(f for f in self.files if f.endswith("/" + path))
        return found[0] if len(found) == 1 else path


def parse_log(text: str, resolve) -> list[tuple[str, str | None, str]]:
    """(test id, Playwright project or None, "fail" | "flaky" | "quarantined") for every test the log names."""
    out = []
    block = None
    node_file = None
    for raw in text.splitlines():
        line = ANSI.sub("", LOG_PREFIX.sub("", raw)).rstrip()
        if m := MARK.match(line):
            label = m[2]
            project = None
            if lm := LABEL.match(label):
                label, project = lm[1], lm[2]
            out.append((label, project, "flaky" if m[1] == "flaky test" else "quarantined"))
            continue
        if m := PYTEST.match(line):
            out.append((m[1], None, "fail"))
            continue
        if m := PW_BLOCK.match(line):
            block = "fail" if m[1] == "failed" else "flaky"
            continue
        if block:
            if m := PW_TEST.match(line):
                titles = " > ".join(t.strip() for t in m[3].split(" › "))
                out.append((f"{resolve(m[2])}::{titles}", m[1], block))
                continue
            block = None
        if m := NODE_AT.match(line):
            node_file = m[1]
            continue
        if node_file and (m := NODE_FAIL.match(line)):
            out.append((f"{resolve(node_file)}::{m[1]}", None, "fail"))
        node_file = None
    seen, unique = set(), []
    for item in out:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


# ---------------------------------------------------------------------------------------------- the analysis


# How sure a candidate is, surest first: it passed on its own retry; a later attempt of the same run (the same
# commit, the same merge with its base) passed; another run on the same head sha passed (a pull request's run tests
# its merge with the base of that moment, which may have moved); it failed on some runs only.
EVIDENCE = ("retry", "re-run", "same commit", "some runs")


def analyse(jobs: list[dict], named: dict[int, list[tuple[str, str | None, str]]], quarantined: set) -> list[dict]:
    """Candidates, surest first. `named`: job id -> what its log or warnings name."""
    passed = collections.defaultdict(list)          # (sha, job name) -> jobs that passed
    ran = collections.Counter()                     # job name -> jobs that ended (passed or failed)
    for j in jobs:
        if j["conclusion"] == "success":
            passed[(j["sha"], j["name"])].append(j)
        if j["conclusion"] in ("success", "failure"):
            ran[j["name"]] += 1
    by_id = {j["id"]: j for j in jobs}
    tests = collections.defaultdict(list)
    for job_id, items in named.items():
        for test_id, project, outcome in items:
            tests[(test_id, project)].append((outcome, by_id[job_id]))
    out = []
    for (test_id, project), seen in tests.items():
        fails = [j for o, j in seen if o == "fail"]
        flaky = [j for o, j in seen if o == "flaky"]
        rerun, other = set(), set()
        for j in fails:
            for p in passed.get((j["sha"], j["name"]), []):
                (rerun if p["run"] == j["run"] and p["attempt"] > j["attempt"] else other).add(j["sha"][:8])
        other -= rerun
        shas = {j["sha"] for j in fails}
        branches = sorted({j["branch"] for j in fails})
        job_names = sorted({j["name"] for j in fails + flaky})
        runs_of_jobs = sum(ran[n] for n in job_names)
        some_runs = len(shas) >= 2 and len(branches) >= 2 and len({j["run"] for j in fails}) < runs_of_jobs
        evidence = ("retry" if flaky else "re-run" if rerun else "same commit" if other
                    else "some runs" if some_runs else None)
        if evidence is None:
            continue
        last = max(fails + flaky, key=lambda j: j["when"] or "")
        out.append({
            "id": test_id, "project": project, "evidence": evidence,
            "passed_on_retry": len(flaky), "rerun_passed": sorted(rerun), "other_run_passed": sorted(other),
            "failures": len(fails), "failed_shas": len(shas), "branches": branches, "jobs": job_names,
            "job_runs": runs_of_jobs, "last": last["url"], "last_when": last["when"],
            "quarantined": (test_id, project) in quarantined or (test_id, None) in quarantined,
        })
    out.sort(key=lambda c: (EVIDENCE.index(c["evidence"]),
                            -(c["passed_on_retry"] + len(c["rerun_passed"]) + len(c["other_run_passed"])),
                            -c["failures"], c["id"]))
    return out


def _quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def render(cands: list[dict], header: str, today: dt.date) -> str:
    out = [header, ""]
    if not cands:
        return "\n".join(out + ["No flaky candidates.", ""])
    for c in cands:
        label = c["id"] + (f" [{c['project']}]" if c["project"] else "")
        out.append(f"[{c['evidence']}] {label}" + ("  (already quarantined)" if c["quarantined"] else ""))
        if c["passed_on_retry"]:
            out.append(f"    passed on its retry {c['passed_on_retry']} time(s)")
        if c["rerun_passed"]:
            out.append(f"    failed, then a re-run of the same run passed: {', '.join(c['rerun_passed'])}")
        if c["other_run_passed"]:
            out.append(f"    failed, then another run on the same head sha passed: {', '.join(c['other_run_passed'])}")
        out += [f"    failed {c['failures']} time(s) on {c['failed_shas']} commit(s) of {len(c['branches'])} "
                f"branch(es); its job(s) ended {c['job_runs']} time(s) in the window",
                f"    jobs: {', '.join(c['jobs'])}", f"    last: {c['last']} ({c['last_when']})", ""]
    new = [c for c in cands if not c["quarantined"] and c["evidence"] != "some runs"]
    if new:
        out += ["Proposed entries for tests/quarantine.yml (read the evidence first; nothing is added for you; a test",
                "that failed on some runs only is listed above, not proposed):", ""]
        for c in new:
            fact = {"retry": f"passed on its retry {c['passed_on_retry']} time(s)",
                    "re-run": f"failed, then passed on a re-run of the same run ({len(c['rerun_passed'])} commit(s))",
                    "same commit": "failed, then passed in another run on the same head sha "
                                   f"({len(c['other_run_passed'])} commit(s))"}[c["evidence"]]
            out.append(f"  - id: {_quote(c['id'])}")
            if c["project"]:
                out.append(f"    project: {_quote(c['project'])}")
            out += [f"    reason: {_quote(fact + ' in CI up to ' + (c['last_when'] or '')[:10] + '; TODO: why')}",
                    f"    since: {today.isoformat()}", f"    link: {_quote(c['last'])}", ""]
    out.append("[retry] passed on its own retry; [re-run] a re-run of the failed run passed; [same commit] another "
               "run on the same head sha passed (a pull request's base may have moved between them); [some runs] "
               "failed on commits of two or more branches, passed on others (weakest: a test broken on main for a "
               "while looks the same)")
    return "\n".join(out) + "\n"


def _quarantined() -> set:
    import importlib.util
    spec = importlib.util.spec_from_file_location("ci_quarantine", os.path.join(ROOT, "scripts", "ci-quarantine.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {(e["id"], e.get("project")) for e in module.load()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--workflow", action="append", help=f"workflow file (default: {', '.join(WORKFLOWS)})")
    ap.add_argument("--json", action="store_true", help="the candidates as JSON")
    ap.add_argument("--cache", default=os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                                                    "suslik-ci-flakes"))
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    since = now - dt.timedelta(days=a.days)
    pool = concurrent.futures.ThreadPoolExecutor(a.workers)
    all_runs = [r for wf in (a.workflow or WORKFLOWS) for r in runs(a.repo, wf, since.date(), today)
                if r["created_at"] >= since.strftime("%Y-%m-%dT%H:%M:%SZ")]
    print(f"{len(all_runs)} run(s) since {since:%Y-%m-%d %H:%M} UTC; reading their jobs", file=sys.stderr)
    jobs = [j for js in pool.map(lambda r: jobs_of(a.repo, r), all_runs) for j in js]
    failed = [j for j in jobs if j["conclusion"] == "failure"]
    with_warnings = set().union(*pool.map(lambda r: annotated(a.repo, r), all_runs)) if all_runs else set()
    passed_warned = [j for j in jobs if j["conclusion"] == "success" and j["id"] in with_warnings]
    print(f"{len(jobs)} job(s); reading {len(failed)} failed job log(s) and the warnings of {len(passed_warned)}",
          file=sys.stderr)
    resolve = Resolver()
    named = {}

    def from_log(j):
        try:
            return j["id"], parse_log(log_of(a.repo, j["id"], a.cache), resolve)
        except RuntimeError as e:                    # a log GitHub no longer has
            print(f"skipped job {j['id']}: {e}", file=sys.stderr)
            return j["id"], []

    def from_warnings(j):
        return j["id"], parse_log("\n".join(warnings_of(a.repo, j["id"])), resolve)

    for job_id, items in list(pool.map(from_log, failed)) + list(pool.map(from_warnings, passed_warned)):
        if items:
            named[job_id] = items
    cands = analyse(jobs, named, _quarantined())
    if a.json:
        json.dump(cands, sys.stdout, indent=2)
        print()
    else:
        sys.stdout.write(render(cands, f"Flaky candidates: {', '.join(a.workflow or WORKFLOWS)} of {a.repo}, "
                                f"{len(all_runs)} runs since {since:%Y-%m-%d %H:%M} UTC ({len(failed)} failed jobs "
                                "read)", today))
    return 0


if __name__ == "__main__":
    sys.exit(main())
