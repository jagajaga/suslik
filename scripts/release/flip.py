#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Release day, step 3 (the release-day runbook in the maintainers' private repository): make the repositories public, with fork pull
requests needing approval from the same moment. Standard library and `gh` ($GH, default `gh`).

  flip.py --repos R1,R2,R3 --ledger AUDITS_DIR --digest sha256:<hex> [--pages-repo R]
          [--release vX.Y.Z [--images-repo R] [--images-only]] [--yes]

A DRY RUN unless --yes is given (and --dry-run always wins): it reads the current state, checks
the gate and prints every call it would make, and changes nothing. With --yes it refuses to run
under CI (GITHUB_ACTIONS or CI set): nothing runs this by itself.

Before any change, for every repository (read-only):
  gate        `scripts/audit/ledger.py status AUDITS_DIR --digest <hex>` reports 5 clean
              independent runs on that digest (the publish checklist in the maintainers' private repository §4); otherwise REFUSE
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

With --release vX.Y.Z, the images of that full release become what servers pull (--images-repo,
default jagajaga/suslik; release-draft.yml pushed them by digest into private ghcr packages and
put the digests in the release's images.lock). Read first: the draft's images.lock and the
visibility of each package. After every repository above, in this order:
  8. CHECK every package of images.lock is public. GitHub has no API that changes a package's
     visibility: a private one stops the run here with the page to change it on (Package settings
     > Change visibility); then run again with --images-only, which skips steps 1-7
  9. PULL  each digest of images.lock anonymously, as a server would: a token from the
     registry's /token with no credentials, then HEAD /v2/<image>/manifests/<digest> -> 200
 10. PATCH (or POST) the repository variable PUBLISH_IMAGES = "true": the release tag's images.yml
     run then names the locked digests vX.Y.Z and latest
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

GH = os.environ.get("GH", "gh")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LEDGER = os.path.join(ROOT, "scripts", "audit", "ledger.py")
# The registry the images are pulled from; a test points it at a stand-in.
REGISTRY_URL = os.environ.get("FLIP_REGISTRY_URL", "https://ghcr.io")
PUBLISH_VAR = "PUBLISH_IMAGES"
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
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


def gh_bytes(path, accept):
    r = subprocess.run([GH, "api", "-H", f"Accept: {accept}", path], capture_output=True)
    if r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()
        m = re.search(r"HTTP (\d{3})", err)
        raise GhError("GET", path, int(m.group(1)) if m else None, err.splitlines()[-1] if err else "")
    return r.stdout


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


# ---------------------------------------------------------------- the images, read-only

def load_images_lock():
    spec = importlib.util.spec_from_file_location("images_lock", os.path.join(ROOT, "scripts", "images_lock.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def package_path(owner_kind, owner, package):
    return f"{owner_kind}/{owner}/packages/container/{urllib.parse.quote(package, safe='')}"


def images_preflight(repo, release):
    """(images state, problems): the release's images.lock (a draft too: as the owner), the packages it
    names and whether each is public, and the variable as it is now."""
    problems = []
    info = get(f"repos/{repo}")
    owner = (info.get("owner") or {}).get("login") or repo.split("/")[0]
    kind = "orgs" if (info.get("owner") or {}).get("type") == "Organization" else "users"
    rel = next((r for r in get(f"repos/{repo}/releases?per_page=100") or [] if r.get("tag_name") == release), None)
    asset = next((a for a in (rel or {}).get("assets", []) if a.get("name") == "images.lock"), None)
    if rel is None:
        return None, [f"{repo}: no release {release} (a draft counts)"]
    if asset is None:
        return None, [f"{repo}: release {release} has no images.lock (release-draft.yml writes it for a full release)"]
    try:
        lock = load_images_lock().parse(gh_bytes(f"repos/{repo}/releases/assets/{asset['id']}", "application/octet-stream").decode())
    except (GhError, ValueError, UnicodeDecodeError) as e:
        return None, [f"{repo}: images.lock of {release}: {e}"]
    if lock.registry != "ghcr.io" or lock.namespace != repo.lower():
        problems.append(f"{repo}: images.lock names {lock.prefix}, not ghcr.io/{repo.lower()}")
    packages = {n: f"{repo.split('/')[1].lower()}/{n}" for n in lock.images}
    visibility = {}
    for name, pkg in packages.items():
        p = get(package_path(kind, owner, pkg), missing=True)
        visibility[name] = (p or {}).get("visibility") or "missing"
        if p is None:
            problems.append(f"{repo}: the package {pkg} does not exist (was the release's images job green?)")
    var = get(f"repos/{repo}/actions/variables/{PUBLISH_VAR}", missing=True)
    return {"repo": repo, "owner": owner, "kind": kind, "lock": lock, "packages": packages,
            "visibility": visibility, "variable": None if var is None else var.get("value")}, problems


def anonymous_pull(lock, name, base=None):
    """None when a stranger can fetch the manifest of the locked digest, else why not. No credentials:
    a token from the registry's /token endpoint, as `docker pull` gets one."""
    base = base or REGISTRY_URL
    repo = f"{lock.namespace}/{name}"
    def call(url, method="GET", headers=None):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": "suslik-flip", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), b""
        except urllib.error.URLError as e:
            return None, {}, str(e.reason).encode()
    status, _, body = call(f"{base}/token?scope={urllib.parse.quote(f'repository:{repo}:pull')}&service={lock.registry}")
    if status != 200:
        return f"no anonymous token (HTTP {status})"
    try:
        token = json.loads(body).get("token") or json.loads(body).get("access_token")
    except ValueError:
        token = None
    if not token:
        return "the token endpoint gave no token"
    digest = lock.images[name]
    status, headers, _ = call(f"{base}/v2/{repo}/manifests/{digest}", "HEAD",
                              {"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES})
    if status != 200:
        return f"manifest {digest[:19]}: HTTP {status}"
    got = {k.lower(): v for k, v in headers.items()}.get("docker-content-digest")
    if got and got != digest:
        return f"the registry serves {got[:19]} for {digest[:19]}"
    return None


def image_steps(img):
    if img is None:
        return []
    repo = img["repo"]
    var = (("images published", "PATCH", f"repos/{repo}/actions/variables/{PUBLISH_VAR}", {"name": PUBLISH_VAR, "value": "true"})
           if img["variable"] is not None else
           ("images published", "POST", f"repos/{repo}/actions/variables", {"name": PUBLISH_VAR, "value": "true"}))
    return [("images public", "PACKAGES", repo, None), ("anonymous pull", "PULL", repo, None), var]


def packages_not_public(img):
    bad = []
    for name, pkg in img["packages"].items():
        p = get(package_path(img["kind"], img["owner"], pkg), missing=True)
        if (p or {}).get("visibility") != "public":
            bad.append(f"{pkg} is {(p or {}).get('visibility') or 'missing'}: make it public at "
                       f"https://github.com/{img['kind']}/{img['owner']}/packages/container/{urllib.parse.quote(pkg, safe='')}/settings")
    return bad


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
    if method == "CHECK":
        return f"{name}: read back and compare"
    if method == "PACKAGES":
        return f"{name}: every package of images.lock is public (by hand: GitHub has no API for it)"
    if method == "PULL":
        return f"{name}: each digest of images.lock, with no credentials, from {REGISTRY_URL}"
    return f"{name}: {method} {path} {json.dumps(body)}"


def plan_for(repos, state, pages_repo, img, images_only):
    plan = [] if images_only else [(r, step) for r in repos for step in steps_for(r, state[r], pages_repo)]
    return plan + [(img["repo"], step) for step in image_steps(img)]


def flip(repos, state, pages_repo, img=None, images_only=False):
    plan = plan_for(repos, state, pages_repo, img, images_only)
    for i, (repo, step) in enumerate(plan):
        name, method, path, body = step
        try:
            if method == "CHECK":
                bad = read_back(repo, pages_repo)
                if bad:
                    raise RuntimeError("; ".join(bad))
            elif method == "PACKAGES":
                bad = packages_not_public(img)
                if bad:
                    raise RuntimeError("not public yet; then run again with --images-only:\n    " + "\n    ".join(bad))
            elif method == "PULL":
                bad = [f"{n}: {why}" for n in sorted(img["lock"].images) if (why := anonymous_pull(img["lock"], n))]
                if bad:
                    raise RuntimeError("an anonymous pull fails: " + "; ".join(bad))
                print(f"{repo}: {len(img['lock'].images)} images pull anonymously by digest")
            else:
                gh(method, path, body)
        except (GhError, RuntimeError) as e:
            print(f"FAILED {repo}: {show(step)}: {e}", file=sys.stderr)
            if method not in ("PACKAGES", "PULL") and name != "images published":
                print("Actions stay disabled where step 1 ran.", file=sys.stderr)
            print("Not done:", file=sys.stderr)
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
    ap.add_argument("--release", default="", help="the full release (vX.Y.Z) whose images servers will pull")
    ap.add_argument("--images-repo", default="jagajaga/suslik", help="the repository whose release pins the images")
    ap.add_argument("--images-only", action="store_true", help="only the image steps (8-10), after the flip")
    ap.add_argument("--yes", action="store_true", help="really change the repositories")
    ap.add_argument("--dry-run", action="store_true", help="print only (the default; wins over --yes)")
    args = ap.parse_args(argv)
    repos = [r.strip() for r in args.repos.split(",") if r.strip()]
    if not repos or any(not re.fullmatch(r"[\w.-]+/[\w.-]+", r) for r in repos):
        ap.error("--repos takes owner/name,owner/name")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.digest):
        ap.error("--digest takes sha256:<64 hex>")
    if args.release and not re.fullmatch(r"v\d+\.\d+\.\d+", args.release):
        ap.error("--release takes a full release, vX.Y.Z")
    if args.images_only and not args.release:
        ap.error("--images-only needs --release")
    if args.release and args.images_repo not in repos:
        ap.error("--images-repo must be one of --repos")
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
    img = None
    if args.release:
        img, image_problems = images_preflight(args.images_repo, args.release)
        problems += image_problems
        if img:
            print(f"images: {args.release} pins {len(img['lock'].images)} in {img['lock'].prefix}; packages "
                  + ", ".join(f"{n} {v}" for n, v in sorted(img["visibility"].items()))
                  + f"; {PUBLISH_VAR} {img['variable'] if img['variable'] is not None else 'unset'}")
    else:
        print(f"images: not part of this run (no --release): servers keep building the images, {PUBLISH_VAR} stays as it is")
    print("would run:" if dry else "will run:")
    for r, step in plan_for(repos, state, args.pages_repo, img, args.images_only):
        print(f"  {r}: {show(step)}")
    refusals = ([] if ok else ["the ledger does not show 5 clean independent audit runs on this digest"]) + problems
    if refusals:
        for why in refusals:
            print(f"flip: REFUSED: {why}", file=sys.stderr)
        return 1
    if dry:
        print("flip: dry run only; read the above, then run again with --yes")
        return 0
    return flip(repos, state, args.pages_repo, img, args.images_only)


if __name__ == "__main__":
    sys.exit(main())
