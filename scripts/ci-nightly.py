#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The nightly run's alarm, its revert and the hold on merges (owner, 18 Dec 2026).

The gate ("CI verdict") decides a merge; everything it leaves out runs once a night per branch (test.yml: main's
schedule, experimental's dispatch with nightly). When a branch's nightly run is red:

  * an issue, "Nightly run red: BRANCH" (label nightly-red), assigned to the repository's owner, names the failed jobs,
    the failing tests read from their logs, and the commits merged since the branch's last green nightly run (the only
    one, when there is one: then it is the cause, unless the night itself is); a red night after that comments on it;
  * a pull request (label nightly-fix) reverts those commits, newest first, on a branch nightly-revert/BRANCH-RUN, and
    a gate run is started for it (a push with the workflow's token starts no workflow). The token cannot change a
    workflow file: when the commits do, or do not revert cleanly, the issue gives the commands instead;
  * while the issue is open, the gate's verdict of a pull request into BRANCH fails, unless the pull request has the
    label nightly-fix: the revert, or a fix someone labels so.

When the branch's nightly run is green again, the issue is closed, and so are the revert pull requests still open.

  scripts/ci-nightly.py red   --branch B --run ID --sha SHA     the run's own job (GITHUB_REPOSITORY, GH_TOKEN)
  scripts/ci-nightly.py green --branch B --run ID
  scripts/ci-nightly.py hold  (--pr N | --head REF)             the gate's verdict: exit 1 while held
"""

import argparse
import json
import os
import re
import subprocess
import sys

RED, FIX = "nightly-red", "nightly-fix"
REVERT_PREFIX = "nightly-revert/"
BOT = ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
MAX_TESTS = 60          # failing tests named in the issue; the rest are counted
FAILED = ("failure", "timed_out", "cancelled")


def title(branch: str) -> str:
    return f"Nightly run red: {branch}"


def nightly_event(branch: str) -> str:
    """The event of a branch's nightly run: main's schedule, any other branch's dispatch (GitHub schedules main only)."""
    return "schedule" if branch == "main" else "workflow_dispatch"


# a log line of a job: "2026-12-18T02:31:00.1234567Z text"
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
TEST_LINES = [
    re.compile(r"^(?:FAILED|ERROR) (\S+)"),                         # pytest's short summary
    re.compile(r"^\s*not ok \d+ - (.+?)\s*$"),                      # node --test (TAP)
    re.compile(r"^\s*--- FAIL: (\S+)"),                             # go test
    re.compile(r"^test (\S+) \.\.\. FAILED$"),                      # cargo test
    re.compile(r"^\s*\d+\) (\[[^\]]+\] › .+?)\s*[─]*\s*$"),         # Playwright's list of failures
]


def failing_tests(log: str) -> list:
    """The failing tests a job's log names, each once, in order."""
    out = []
    for line in log.splitlines():
        line = STAMP.sub("", line)
        for pattern in TEST_LINES:
            m = pattern.search(line)
            if m and m.group(1) not in out:
                out.append(m.group(1))
                break
    return out


def merges_since(green: str, sha: str, cwd: str = None) -> list:
    """[(sha, parents, subject)] of the commits on the branch's first-parent line after `green` up to `sha`, newest
    first; None when `green` is not an ancestor of `sha` (a rewritten branch)."""
    if subprocess.run(["git", "merge-base", "--is-ancestor", green, sha], cwd=cwd).returncode != 0:
        return None
    out = subprocess.run(["git", "log", "--first-parent", "--format=%H%x09%P%x09%s", f"{green}..{sha}"], cwd=cwd,
                         capture_output=True, text=True, check=True).stdout
    return [(c, len(p.split()), s) for c, p, s in (line.split("\t", 2) for line in out.splitlines())]


def revert_commands(merges: list) -> list:
    """The git commands that revert `merges` (newest first): a merge commit against its first parent."""
    return [f"git revert --no-edit {'-m 1 ' if parents > 1 else ''}{sha}" for sha, parents, _ in merges]


def touches_workflows(merges: list, cwd: str = None) -> bool:
    for sha, parents, _ in merges:
        out = subprocess.run(["git", "diff", "--name-only", f"{sha}^1", sha, "--", ".github/workflows/"], cwd=cwd,
                             capture_output=True, text=True, check=True).stdout
        if out.strip():
            return True
    return False


def issue_body(branch, run_url, jobs, tests, green, merges, revert) -> str:
    """The alarm: what failed, what changed since the last green night, and what to do."""
    lines = [f"The nightly run of `{branch}` is red: {run_url}", "",
             f"Merges into `{branch}` are held until it is green again: the gate's verdict of a pull request into "
             f"`{branch}` fails unless the pull request has the label `{FIX}` (the revert below, or a fix you label "
             "so; after labelling, re-run the verdict job).", "", "### Failed jobs", ""]
    lines += [f"- [{name}]({url})" for name, url in jobs] or ["- (none failed by itself: the run was cancelled or timed out)"]
    lines += ["", "### Failing tests", ""]
    lines += [f"- `{t}`" for t in tests[:MAX_TESTS]] or ["- (no test named in the failed jobs' logs: read them above)"]
    if len(tests) > MAX_TESTS:
        lines.append(f"- and {len(tests) - MAX_TESTS} more")
    lines += ["", "### Merged since the last green nightly run", ""]
    if green is None:
        lines.append("No green nightly run of this branch to compare with: nothing to revert automatically.")
    elif merges is None:
        lines.append(f"The last green nightly run's commit `{green[:12]}` is no longer on the branch.")
    elif not merges:
        lines.append(f"Nothing since `{green[:12]}`: the same commit was green the night before, so the cause is "
                     "outside the tree (a flaky test, a moved pin, the machine).")
    else:
        lines += [f"- `{sha[:12]}` {subject}" for sha, _, subject in merges]
        if len(merges) == 1:
            lines += ["", "Only one merge since the last green night: it is the cause, unless the night itself is."]
    lines += ["", "### Revert", "", revert]
    return "\n".join(lines) + "\n"


# --- GitHub ------------------------------------------------------------------------------------------------------

def gh(*args, data=None) -> str:
    return subprocess.run(["gh", *args], input=None if data is None else json.dumps(data), capture_output=True,
                          text=True, check=True).stdout


def api(path, method="GET", data=None):
    out = gh("api", "-X", method, path, *(["--input", "-"] if data is not None else []), data=data)
    return json.loads(out) if out.strip() else None


def repo() -> str:
    return os.environ["GITHUB_REPOSITORY"]


def open_issue(branch):
    issues = api(f"repos/{repo()}/issues?labels={RED}&state=open&per_page=100")
    return next((i for i in issues if i["title"] == title(branch) and "pull_request" not in i), None)


def ensure_labels():
    for name, color, about in ((RED, "B60205", "The nightly run of a branch is red: merges into it are held"),
                               (FIX, "0E8A16", "Fixes or reverts a red nightly run: may merge while it holds")):
        try:
            api(f"repos/{repo()}/labels", "POST", {"name": name, "color": color, "description": about})
        except subprocess.CalledProcessError:
            pass                                             # it exists


def last_green(branch, run):
    """The commit of the branch's newest green nightly run but this one: a run whose "full verdict" passed (on
    experimental, a dispatch with a base runs only the gate, and one without the input nightly is no nightly run)."""
    runs = api(f"repos/{repo()}/actions/workflows/test.yml/runs?branch={branch}&event={nightly_event(branch)}"
               "&status=success&per_page=30")["workflow_runs"]
    for r in runs:
        if str(r["id"]) == str(run):
            continue
        jobs = api(f"repos/{repo()}/actions/runs/{r['id']}/jobs?per_page=100")["jobs"]
        if any(j["name"] == "full verdict" and j.get("conclusion") == "success" for j in jobs):
            return r["head_sha"]
    return None


def failed_jobs(run):
    jobs = api(f"repos/{repo()}/actions/runs/{run}/jobs?per_page=100")["jobs"]
    return [j for j in jobs if j.get("conclusion") in FAILED]


def job_log(job_id) -> str:
    try:
        return gh("api", f"repos/{repo()}/actions/jobs/{job_id}/logs")
    except subprocess.CalledProcessError:
        return ""


def open_reverts(branch):
    pulls = api(f"repos/{repo()}/pulls?state=open&base={branch}&per_page=100")
    return [p for p in pulls if p["head"]["ref"].startswith(f"{REVERT_PREFIX}{branch}-")]


def push_revert(branch, run, merges) -> str:
    """Reverts `merges` on the branch's tip, pushes it, opens the pull request and starts its gate run: the pull
    request's URL."""
    git = ["git", "-c", f"user.name={BOT[0]}", "-c", f"user.email={BOT[1]}"]
    subprocess.run(["git", "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], check=True)
    tip = subprocess.run(["git", "rev-parse", f"refs/remotes/origin/{branch}"], capture_output=True, text=True,
                         check=True).stdout.strip()
    subprocess.run(["git", "checkout", "-q", "--detach", tip], check=True)
    for sha, parents, _ in merges:
        subprocess.run(git + ["revert", "--no-edit"] + (["-m", "1"] if parents > 1 else []) + [sha], check=True,
                       capture_output=True)
    head = f"{REVERT_PREFIX}{branch}-{run}"
    import base64
    auth = base64.b64encode(f"x-access-token:{os.environ['GH_TOKEN']}".encode()).decode()
    subprocess.run(["git", "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {auth}", "push", "-q",
                    f"https://github.com/{repo()}.git", f"HEAD:refs/heads/{head}"], check=True)
    body = (f"Reverts the {len(merges)} commit(s) merged into `{branch}` since its last green nightly run, which "
            f"tonight's run found red (see the issue \"{title(branch)}\"). It has the label `{FIX}`, so the hold lets "
            "it through. Merge it to make the branch green again, or close it once a fix is in.\n\n"
            + "\n".join(f"- `{sha[:12]}` {subject}" for sha, _, subject in merges) + "\n")
    pr = api(f"repos/{repo()}/pulls", "POST", {"title": f"Revert {branch}'s merges since its last green nightly run",
                                                 "head": head, "base": branch, "body": body})
    api(f"repos/{repo()}/issues/{pr['number']}/labels", "POST", {"labels": [FIX]})
    # the gate for its head: a run planned like a pull request onto the branch's tip, whose check is "CI verdict"
    api(f"repos/{repo()}/actions/workflows/test.yml/dispatches", "POST", {"ref": head, "inputs": {"base": tip}})
    return pr["html_url"]


def rerun_verdicts(branch, conclusion) -> list:
    """Runs again the gate's verdict ("CI verdict") of each open pull request into `branch` whose newest one ended in
    `conclusion` and that has no label nightly-fix: a red night turns the green ones red (the hold reads the issue),
    a green night the ones it held green again. Branch protection reads the head's check, which a verdict computed
    before the issue opened would otherwise keep green. The pull requests' numbers."""
    out = []
    for pr in api(f"repos/{repo()}/pulls?state=open&base={branch}&per_page=100"):
        if FIX in [label["name"] for label in pr["labels"]]:
            continue
        runs = api(f"repos/{repo()}/actions/workflows/test.yml/runs?head_sha={pr['head']['sha']}&per_page=20")
        for r in runs["workflow_runs"]:
            if r["status"] != "completed":
                continue                                     # its verdict is still to come, and reads the issue then
            verdict = next((j for j in api(f"repos/{repo()}/actions/runs/{r['id']}/jobs?per_page=100")["jobs"]
                            if j["name"] == "CI verdict"), None)
            if verdict is None:
                continue                                     # a full run, or one with no verdict: an older one
            if verdict.get("conclusion") == conclusion:
                api(f"repos/{repo()}/actions/jobs/{verdict['id']}/rerun", "POST", {})
                out.append(pr["number"])
            break                                            # the head's newest verdict decides
    return out


def red(branch, run, sha) -> int:
    run_url = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo()}/actions/runs/{run}"
    ensure_labels()
    # the issue first: it is the hold. Whatever fails after it, merges are held and the owner is told
    issue = open_issue(branch)
    first = f"The nightly run of `{branch}` is red: {run_url}. Merges into `{branch}` are held; details follow."
    if issue is None:
        issue = api(f"repos/{repo()}/issues", "POST", {"title": title(branch), "body": first, "labels": [RED],
                                                       "assignees": [os.environ["GITHUB_REPOSITORY_OWNER"]]})
        fresh = True
    else:
        fresh = False
    url = issue["html_url"]
    try:
        held_now = rerun_verdicts(branch, "success")
        body = details(branch, run, sha, run_url)
        if held_now:
            body += "\nHeld now (their gate's verdict runs again): " + ", ".join(f"#{n}" for n in held_now) + "\n"
    except Exception as e:         # the issue says what failed, and the job fails
        body = f"The nightly run of `{branch}` is red: {run_url}. Its details could not be gathered: {e!r}\n"
        note(issue, fresh, body)
        raise
    note(issue, fresh, body)
    summary(f"The nightly run is red: {url}. Merges into {branch} are held until it is green.\n\n" + body)
    print(f"red: {url}")
    return 0


def note(issue, fresh, body):
    if fresh:
        api(f"repos/{repo()}/issues/{issue['number']}", "PATCH", {"body": body})
    else:
        api(f"repos/{repo()}/issues/{issue['number']}/comments", "POST", {"body": "Red again.\n\n" + body})


def details(branch, run, sha, run_url) -> str:
    """The issue's body: the failed jobs and tests, the merges since the last green night, and their revert."""
    jobs, tests = [], []
    for job in failed_jobs(run):
        jobs.append((job["name"], job["html_url"]))
        tests += [t for t in failing_tests(job_log(job["id"])) if t not in tests]
    green = last_green(branch, run)
    merges = None if green is None else merges_since(green, sha)
    commands = revert_commands(merges or [])
    if not merges:
        revert = "No revert: there is nothing to revert."
    elif open_reverts(branch):
        revert = "A revert pull request from an earlier night is still open: " + open_reverts(branch)[0]["html_url"]
    elif touches_workflows(merges):
        revert = ("Not opened automatically: these commits change a workflow file, which the workflow's token may not "
                  f"push. By hand, on `{branch}`'s tip, then a pull request with the label `{FIX}`:\n\n```\n"
                  + "\n".join(commands) + "\n```")
    else:
        try:
            revert = "Opened: " + push_revert(branch, run, merges)
        except subprocess.CalledProcessError as e:
            subprocess.run(["git", "revert", "--abort"], capture_output=True)
            revert = (f"Could not be opened automatically ({' '.join(map(str, e.cmd[:3]))} failed). By hand, on "
                      f"`{branch}`'s tip, then a pull request with the label `{FIX}`:\n\n```\n" + "\n".join(commands)
                      + "\n```")
    return issue_body(branch, run_url, jobs, tests, green, merges, revert)


def green(branch, run) -> int:
    issue = open_issue(branch)
    if issue:
        run_url = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo()}/actions/runs/{run}"
        api(f"repos/{repo()}/issues/{issue['number']}/comments", "POST",
            {"body": f"Green again: {run_url}. Merges into `{branch}` are no longer held."})
        api(f"repos/{repo()}/issues/{issue['number']}", "PATCH", {"state": "closed", "state_reason": "completed"})
        rerun_verdicts(branch, "failure")                  # the ones it held: their verdict reads the closed issue
    for pr in open_reverts(branch):
        api(f"repos/{repo()}/issues/{pr['number']}/comments", "POST",
            {"body": "The nightly run is green again without this revert: closing it."})
        api(f"repos/{repo()}/pulls/{pr['number']}", "PATCH", {"state": "closed"})
    summary(f"The nightly run of {branch} is green." + (f" Closed {issue['html_url']}." if issue else ""))
    print("green" + (f": closed {issue['html_url']}" if issue else ""))
    return 0


def held(branch, labels, issue) -> str:
    """Why a pull request into `branch` with `labels` may not merge now, or "" when it may."""
    if issue is None or FIX in labels:
        return ""
    return (f"Merges into {branch} are held: its nightly run is red ({issue['html_url']}). Only the revert or a fix "
            f"with the label {FIX} goes in until it is green. If this pull request fixes it, label it {FIX} and re-run "
            "this job.")


def hold(pr=None, head=None) -> int:
    if pr:
        pulls = [api(f"repos/{repo()}/pulls/{pr}")]
    else:                                                    # a gate run started by hand or by a workflow: its branch's
        owner = repo().split("/")[0]
        pulls = api(f"repos/{repo()}/pulls?state=open&head={owner}:{head}&per_page=10")
    for p in pulls:
        branch = p["base"]["ref"]
        why = held(branch, [label["name"] for label in p["labels"]], open_issue(branch))
        if why:
            print(why)
            summary(why)
            return 1
        print(f"not held: #{p['number']} into {branch}")
    return 0


def summary(text):
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


def main(argv) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("red")
    r.add_argument("--branch", required=True)
    r.add_argument("--run", required=True)
    r.add_argument("--sha", required=True)
    g = sub.add_parser("green")
    g.add_argument("--branch", required=True)
    g.add_argument("--run", required=True)
    h = sub.add_parser("hold")
    h.add_argument("--pr", default="")
    h.add_argument("--head", default="")
    a = ap.parse_args(argv)
    if a.cmd == "red":
        return red(a.branch, a.run, a.sha)
    if a.cmd == "green":
        return green(a.branch, a.run)
    try:
        return hold(a.pr, a.head)
    except (subprocess.CalledProcessError, KeyError, ValueError) as e:
        # unsure whether the branch is held: say so and fail, a re-run decides
        print(f"ci-nightly: cannot tell whether merges are held ({e}): re-run this job", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
