#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Release day, step 3 (docs/RELEASE_DAY.md): make the repositories public, with fork pull
requests needing approval from the same moment. Standard library and `gh` ($GH, default `gh`).

  flip.py --repos R1,R2,R3 --ledger AUDITS_DIR --digest sha256:<hex> [--pages-repo R] [--yes]

A DRY RUN unless --yes is given (and --dry-run always wins): it reads the current state, checks
the gate and prints every call it would make, and changes nothing. With --yes it refuses to run
under CI (GITHUB_ACTIONS or CI set): nothing runs this by itself.

Before any change, for every repository (read-only):
  gate        `scripts/audit/ledger.py status AUDITS_DIR --digest <hex>` reports 5 clean
              independent runs on that digest (docs/PUBLISH_CHECKLIST.md §4); otherwise REFUSE
  protection  the default branch is protected: the "CI verdict" check required, force pushes
              and deletion off; otherwise REFUSE
Then per repository, in this order, stopping at the first failure with Actions left disabled and
printing what remains:
  1. PUT  actions/permissions {"enabled": false}
  2. PATCH the repository {"visibility": "public"}
  3. PUT  actions/permissions/fork-pr-contributor-approval {"approval_policy": "all_external_contributors"}
     (only possible once public; Actions are off in between, so nothing can run in the gap)
  4. PUT  actions/permissions/workflow {"default_workflow_permissions": "read",
          "can_approve_pull_request_reviews": false}
  5. for --pages-repo only (default jagajaga/suslik): GitHub Pages from Actions
     (POST, or PUT when a site exists, pages {"build_type": "workflow"}); pages.yml deploys
     the audited page when the release is published
  6. GET all of it back and compare
  7. PUT  actions/permissions {"enabled": true, "allowed_actions": <as it was before>}
"""
import argparse
import json
import os
import re
import subprocess
import sys

GH = os.environ.get("GH", "gh")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LEDGER = os.path.join(ROOT, "scripts", "audit", "ledger.py")
REQUIRED_CHECK = "CI verdict"
APPROVAL = "all_external_contributors"
WORKFLOW_PERMS = {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}


class GhError(Exception):
    def __init__(self, method, path, status, message):
        super().__init__(f"{method} {path}: HTTP {status or '?'} {message}".strip())
        self.status = status


def gh(method, path, body=None):
    cmd = [GH, "api", "-X", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    r = subprocess.run(cmd, input=json.dumps(body) if body is not None else None, capture_output=True, text=True)
    if r.returncode != 0:
        m = re.search(r"HTTP (\d{3})", r.stderr)
        raise GhError(method, path, int(m.group(1)) if m else None, r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def get(path, missing=False):
    try:
        return gh("GET", path)
    except GhError as e:
        if missing and e.status == 404:
            return None
        raise


# ---------------------------------------------------------------- the gate, read-only

def gate(ledger_dir, digest):
    """(ok, the ledger's own line)."""
    r = subprocess.run([sys.executable, LEDGER, "status", ledger_dir, "--digest", digest], capture_output=True, text=True)
    line = (r.stdout.strip().splitlines() or [r.stderr.strip() or "ledger printed nothing"])[-1]
    return r.returncode == 0 and re.match(r"clean-run count \d+/5 on ", line) is not None, \
        line + (f" ({r.stderr.strip()})" if r.stderr.strip() else "")


def protection_problems(repo, branch):
    p = get(f"repos/{repo}/branches/{branch}/protection", missing=True)
    if p is None:
        return [f"{branch} is not protected"]
    out = []
    checks = (p.get("required_status_checks") or {})
    names = set(checks.get("contexts") or []) | {c.get("context") for c in checks.get("checks") or []}
    if REQUIRED_CHECK not in names:
        out.append(f"{branch} does not require the {REQUIRED_CHECK!r} check")
    if (p.get("allow_force_pushes") or {}).get("enabled"):
        out.append(f"{branch} allows force pushes")
    if (p.get("allow_deletions") or {}).get("enabled"):
        out.append(f"{branch} can be deleted")
    return out


def preflight(repos, pages_repo):
    """The current state of every repository and whatever stops the flip."""
    state, problems = {}, []
    for r in repos:
        info = get(f"repos/{r}")
        actions = get(f"repos/{r}/actions/permissions")
        s = {"visibility": info.get("visibility"), "default_branch": info.get("default_branch"),
             "actions": actions, "workflow": get(f"repos/{r}/actions/permissions/workflow")}
        if r == pages_repo:
            s["pages"] = get(f"repos/{r}/pages", missing=True)
        problems += [f"{r}: {p}" for p in protection_problems(r, s["default_branch"])]
        state[r] = s
    return state, problems


# ---------------------------------------------------------------- the flip

def steps_for(repo, s, pages_repo):
    allowed = (s["actions"] or {}).get("allowed_actions") or "all"
    steps = [
        ("actions off", "PUT", f"repos/{repo}/actions/permissions", {"enabled": False}),
        ("public", "PATCH", f"repos/{repo}", {"visibility": "public"}),
        ("fork pull requests need approval", "PUT", f"repos/{repo}/actions/permissions/fork-pr-contributor-approval",
         {"approval_policy": APPROVAL}),
        ("workflow token read-only", "PUT", f"repos/{repo}/actions/permissions/workflow", dict(WORKFLOW_PERMS)),
    ]
    if repo == pages_repo:
        steps.append(("pages from actions", "PUT" if s.get("pages") else "POST", f"repos/{repo}/pages",
                      {"build_type": "workflow"}))
    steps.append(("read back", "CHECK", repo, None))
    steps.append(("actions on", "PUT", f"repos/{repo}/actions/permissions", {"enabled": True, "allowed_actions": allowed}))
    return steps


def read_back(repo, pages_repo):
    bad = []
    if get(f"repos/{repo}").get("visibility") != "public":
        bad.append("visibility is not public")
    policy = get(f"repos/{repo}/actions/permissions/fork-pr-contributor-approval").get("approval_policy")
    if policy != APPROVAL:
        bad.append(f"approval policy is {policy!r}")
    wf = get(f"repos/{repo}/actions/permissions/workflow")
    if {k: wf.get(k) for k in WORKFLOW_PERMS} != WORKFLOW_PERMS:
        bad.append(f"workflow permissions are {wf}")
    if repo == pages_repo and (get(f"repos/{repo}/pages", missing=True) or {}).get("build_type") != "workflow":
        bad.append("pages is not built by actions")
    return bad


def show(step):
    name, method, path, body = step
    return f"{name}: read back and compare" if method == "CHECK" else f"{name}: {method} {path} {json.dumps(body)}"


def flip(repos, state, pages_repo):
    plan = [(r, step) for r in repos for step in steps_for(r, state[r], pages_repo)]
    for i, (repo, step) in enumerate(plan):
        name, method, path, body = step
        try:
            if method == "CHECK":
                bad = read_back(repo, pages_repo)
                if bad:
                    raise RuntimeError("; ".join(bad))
            else:
                gh(method, path, body)
        except (GhError, RuntimeError) as e:
            print(f"FAILED {repo}: {show(step)}: {e}", file=sys.stderr)
            print("Actions stay disabled where step 1 ran. Not done:", file=sys.stderr)
            for r, st in plan[i:]:
                print(f"  {r}: {show(st)}", file=sys.stderr)
            return 1
        print(f"{repo}: {name} ok")
        if name == "actions on":
            print(f"{repo}: public, {APPROVAL}, read-only, actions on")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", required=True)
    ap.add_argument("--ledger", required=True, help="a checkout of the audits repository (runs/*/report.md)")
    ap.add_argument("--digest", required=True, help="the freeze digest the five audits ran on")
    ap.add_argument("--pages-repo", default="jagajaga/suslik", help="the repository whose Pages serve the setup page ('' for none)")
    ap.add_argument("--yes", action="store_true", help="really change the repositories")
    ap.add_argument("--dry-run", action="store_true", help="print only (the default; wins over --yes)")
    args = ap.parse_args(argv)
    repos = [r.strip() for r in args.repos.split(",") if r.strip()]
    if not repos or any(not re.fullmatch(r"[\w.-]+/[\w.-]+", r) for r in repos):
        ap.error("--repos takes owner/name,owner/name")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.digest):
        ap.error("--digest takes sha256:<64 hex>")
    dry = args.dry_run or not args.yes
    if not dry and (os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI")):
        print("flip: REFUSED: never run by CI; run it by hand on release day", file=sys.stderr)
        return 2

    print(f"flip: {'DRY RUN, nothing is changed' if dry else 'LIVE'}: {', '.join(repos)}")
    ok, line = gate(args.ledger, args.digest)
    print(f"gate: {line}")
    state, problems = preflight(repos, args.pages_repo)
    for r in repos:
        s = state[r]
        print(f"{r}: now {s['visibility']}, default branch {s['default_branch']}, actions "
              f"{'on' if (s['actions'] or {}).get('enabled') else 'off'}"
              + (f", pages {'none' if not s.get('pages') else s['pages'].get('build_type')}" if r == args.pages_repo else ""))
    print("protection: " + ("; ".join(problems) if problems else f"every default branch requires {REQUIRED_CHECK!r}, no force push, no deletion"))
    print("would run:" if dry else "will run:")
    for r in repos:
        for step in steps_for(r, state[r], args.pages_repo):
            print(f"  {r}: {show(step)}")
    refusals = ([] if ok else ["the ledger does not show 5 clean independent audit runs on this digest"]) + problems
    if refusals:
        for why in refusals:
            print(f"flip: REFUSED: {why}", file=sys.stderr)
        return 1
    if dry:
        print("flip: dry run only; read the above, then run again with --yes")
        return 0
    return flip(repos, state, args.pages_repo)


if __name__ == "__main__":
    sys.exit(main())
