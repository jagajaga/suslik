#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Release day, steps 4 and 6 (the maintainers' private release-day runbook): check what a stranger sees after the flip,
against the frozen state the five audits read. Standard library, `git`, `gh` ($GH) for the two
settings only the owner can read, gitleaks (scripts/audit/scan.py finds it).

  verify_public.py --repos R1,R2,R3 --state STATE.json [--release vX] [--page-repo R] [--page-url URL]

Everything a stranger could see is fetched WITHOUT a token (plain HTTPS, a clean git config).
Per repository:
  public       the API answers anonymously and says public
  approval     fork pull requests need approval from every external contributor; the workflow
               token is read-only and cannot approve pull requests (gh, as the owner)
  forks        every fork is one the freeze already knew
  clone        an anonymous `git clone --mirror` works, and every ref it shows points at an object
               the freeze had (a ref whose commit is new is something nobody audited; GitHub's
               own refs/pull/*/merge are left out, it rebuilds them)
  workflows    scripts/check_workflows.py passes on the default branch: no self-hosted job runs for
               a fork's pull request
  secrets      gitleaks finds nothing at the default branch's head (the repository's own config)
  releases     every release a stranger sees was frozen
With --release vX: the --page-repo release vX and every other repository's latest release
download anonymously, asset for asset equal (sha256) to the frozen ones, and --page-url
(default https://jagajaga.me/suslik/setup, the official setup page) serves exactly the frozen
suslik-setup.html of vX.
Exit 0 only when every check passes; each prints PASS or FAIL with what it saw.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

GH = os.environ.get("GH", "gh")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# The official setup page: the owner's server serves the release's own suslik-setup.html there.
PAGE_URL = "https://jagajaga.me/suslik/setup"
CHECK_WORKFLOWS = os.path.join(ROOT, "scripts", "check_workflows.py")
APPROVAL = "all_external_contributors"


def load_scan():
    spec = importlib.util.spec_from_file_location("audit_scan", os.path.join(ROOT, "scripts", "audit", "scan.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Report:
    def __init__(self):
        self.failed = 0

    def check(self, repo, name, ok, detail=""):
        print(f"{'PASS' if ok else 'FAIL'} {repo} {name}{': ' + detail if detail else ''}")
        self.failed += not ok
        return ok


# ---------------------------------------------------------------- what a stranger gets

def anon_get(url, accept="application/vnd.github+json"):
    """(status, bytes), with no credentials of any kind."""
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "suslik-verify-public"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        return None, str(e.reason).encode()


def anon_json(api, path):
    """("HTTP 200", the data), or (what came instead, None): "HTTP 404", or "no answer (<why>)" when the request itself
    failed, which says nothing about what a stranger may see."""
    status, body = anon_get(f"{api}/{path}")
    if status != 200:
        return f"HTTP {status}" if status else f"no answer ({body.decode(errors='replace')})", None
    return "HTTP 200", json.loads(body)


def anon_list(api, path):
    """(what came, the whole list), or (what came instead, None)."""
    out, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        status, data = anon_json(api, f"{path}{sep}per_page=100&page={page}")
        if data is None:
            return status, None
        out.extend(data)
        if len(data) < 100:
            return status, out
        page += 1


def clean_git_env(home):
    return {"PATH": os.environ.get("PATH", ""), "HOME": home, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
            "SSH_ASKPASS": "/bin/false"}


def gh_json(path):
    r = subprocess.run([GH, "api", path], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return json.loads(r.stdout or "null")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- checks

def check_repo(rep, repo, frozen, args, tmp):
    got, info = anon_json(args.api_url, f"repos/{repo}")
    rep.check(repo, "public", bool(info) and info.get("private") is False and info.get("visibility") == "public",
              "anonymous API: " + (f"visibility {info.get('visibility')}" if info else f"not visible: {got}"))
    policy = (gh_json(f"repos/{repo}/actions/permissions/fork-pr-contributor-approval") or {}).get("approval_policy")
    rep.check(repo, "approval", policy == APPROVAL, f"fork pull requests: {policy}")
    wf = gh_json(f"repos/{repo}/actions/permissions/workflow") or {}
    rep.check(repo, "workflow token", wf.get("default_workflow_permissions") == "read"
              and wf.get("can_approve_pull_request_reviews") is False, json.dumps(wf, sort_keys=True))
    got, forks = anon_list(args.api_url, f"repos/{repo}/forks")
    unknown = sorted(set(f["full_name"] for f in forks or []) - set(frozen.get("forks") or []))
    rep.check(repo, "forks", forks is not None and not unknown,
              f"could not list: {got}" if forks is None else (f"unknown: {', '.join(unknown)}" if unknown else f"{len(forks)} known"))

    mirror = os.path.join(tmp, repo.replace("/", "__") + ".git")
    env = clean_git_env(tmp)
    r = subprocess.run(["git", "clone", "--quiet", "--mirror", args.git_url.format(repo=repo), mirror],
                       capture_output=True, text=True, env=env)
    if not rep.check(repo, "anonymous clone", r.returncode == 0, r.stderr.strip()[-200:]):
        return
    known = set((frozen.get("refs") or {}).values())
    refs = subprocess.run(["git", "for-each-ref", "--format=%(refname) %(objectname) %(*objectname)"], cwd=mirror,
                          capture_output=True, text=True, env=env, check=True).stdout.split("\n")
    new = []
    for line in filter(None, refs):
        name, obj, peeled = (line.split(" ") + [""])[:3]
        if re.fullmatch(r"refs/pull/\d+/merge", name):
            continue
        if obj not in known and peeled not in known:
            new.append(name)
    rep.check(repo, "refs", not new, f"not frozen: {', '.join(new[:10])}" if new else f"{len(refs) - 1} refs, all frozen")

    branch = (info or {}).get("default_branch") or "main"
    tree = os.path.join(tmp, repo.replace("/", "__") + "-tree")
    os.makedirs(tree)
    archive = subprocess.run(["git", "archive", f"refs/heads/{branch}"], cwd=mirror, capture_output=True, env=env)
    if not rep.check(repo, "default branch", archive.returncode == 0, branch):
        return
    subprocess.run(["tar", "-x", "-C", tree], input=archive.stdout, check=True)
    wf_dir = os.path.join(tree, ".github", "workflows")
    if os.path.isdir(wf_dir):
        r = subprocess.run([sys.executable, CHECK_WORKFLOWS, wf_dir], capture_output=True, text=True)
        rep.check(repo, "workflows", r.returncode == 0, (r.stdout + r.stderr).strip()[-300:] or "check_workflows.py clean")
    else:
        rep.check(repo, "workflows", True, "no workflows")
    scan = load_scan()
    gl = scan.gitleaks_bin()
    if rep.check(repo, "gitleaks present", bool(gl), gl or "none: put gitleaks on PATH or set GITLEAKS"):
        cfg = os.path.join(tree, ".gitleaks.toml")
        try:
            hits = scan.run_gitleaks(gl, "dir", tree, cfg if os.path.isfile(cfg) else None)
            rep.check(repo, "secrets", not hits, "; ".join(f"{h['rule']} {os.path.relpath(h['file'], tree)}:{h['line']}"
                                                           for h in hits) or "gitleaks clean")
        except (RuntimeError, OSError) as e:
            rep.check(repo, "secrets", False, str(e)[-200:])

    got, rels = anon_list(args.api_url, f"repos/{repo}/releases")
    unknown = sorted(str(x["id"]) for x in rels or [] if str(x["id"]) not in (frozen.get("releases") or {}))
    rep.check(repo, "releases", rels is not None and not unknown,
              f"could not list: {got}" if rels is None else (f"not frozen: {', '.join(unknown)}" if unknown else f"{len(rels)} frozen"))


def check_release(rep, repo, frozen, answer, what):
    got, rel = answer
    if not rep.check(repo, f"release {what}", rel is not None, "visible anonymously" if rel else f"not visible anonymously: {got}"):
        return None
    want = (frozen.get("releases") or {}).get(str(rel["id"]))
    if not rep.check(repo, f"release {what} frozen", want is not None, f"id {rel['id']}"):
        return None
    got = {}
    for a in rel.get("assets", []):
        status, data = anon_get(a["browser_download_url"], accept="application/octet-stream")
        got[a["name"]] = sha256(data) if status == 200 else f"HTTP {status}"
    differ = sorted(n for n in set(got) | set(want["assets"]) if got.get(n) != want["assets"].get(n))
    rep.check(repo, f"release {what} assets", not differ,
              f"differ from the freeze: {', '.join(differ)}" if differ else f"{len(got)} assets equal, downloaded without a token")
    return want


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", required=True)
    ap.add_argument("--state", required=True, help="STATE.json of the freeze (scripts/audit/collect.py)")
    ap.add_argument("--release", help="the published tag, e.g. v1.0.0")
    ap.add_argument("--page-repo", "--pages-repo", dest="page_repo", default="jagajaga/suslik",
                    help="the repository whose release carries the setup page")
    ap.add_argument("--page-url", default=PAGE_URL, help="where the setup page is served")
    ap.add_argument("--api-url", default="https://api.github.com")
    ap.add_argument("--git-url", default="https://github.com/{repo}.git")
    args = ap.parse_args(argv)
    repos = [r.strip() for r in args.repos.split(",") if r.strip()]
    with open(args.state, encoding="utf-8") as f:
        state = json.load(f)
    rep = Report()
    with tempfile.TemporaryDirectory(prefix="verify-public-") as tmp:
        for repo in repos:
            frozen = (state.get("repos") or {}).get(repo)
            if not rep.check(repo, "in the freeze", frozen is not None, args.state):
                continue
            check_repo(rep, repo, frozen, args, tmp)
            if not args.release:
                continue
            if repo == args.page_repo:
                answer = anon_json(args.api_url, f"repos/{repo}/releases/tags/{args.release}")
                want = check_release(rep, repo, frozen, answer, args.release)
                page = (want or {}).get("assets", {}).get("suslik-setup.html")
                status, body = anon_get(args.page_url, accept="text/html")
                rep.check(repo, "page", page is not None and status == 200 and sha256(body) == page,
                          f"{args.page_url}: HTTP {status}, " + ("equal to the frozen suslik-setup.html" if page and status == 200
                                                                 and sha256(body) == page else "differs from the frozen page"))
            else:
                check_release(rep, repo, frozen, anon_json(args.api_url, f"repos/{repo}/releases/latest"), "latest")
    print(f"verify_public: {'all checks pass' if not rep.failed else f'{rep.failed} checks FAILED'}")
    return 0 if not rep.failed else 1


if __name__ == "__main__":
    sys.exit(main())
