#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Collect everything that becomes public with the repositories: the audit corpus
(the publish checklist in the maintainers' private repository, C1-C13) and its freeze digest. Standard library, `git` and `gh`.

  collect.py --repos jagajaga/suslik,jagajaga/suslik-mac,jagajaga/suslik-android \\
             [--page-release vX | --page FILE] --out DIR

DIR must not exist. The `gh` binary is $GH (default `gh`); the clone URL is
--git-url (default https://github.com/{repo}.git, cloned with `gh auth git-credential`).
Per repository, DIR/<owner>__<repo>/:

  git/                 `git clone --mirror` (every ref, refs/pull/* too), plus every commit the
                       activity and events APIs name as a force push's or a deleted branch's
                       `before`, fetched into refs/audit/extra/<sha>
  extra-commits.txt    those SHAs (sha, where it was named); a SHA that could not be fetched has
                       commits/<sha>.json from the API instead, or is listed in unfetched.txt
  tree/                the files of the default branch's head: what a visitor sees first
  releases/<id>/       release.json and assets/ of every release, drafts and pre-releases too
  runs/<id>/           run.json, logs/attempt-<n>/ (unzipped) and artifacts/<name>/ (unzipped)
                       of every workflow run; a log or artifact GitHub no longer has is noted
                       in run.json, never dropped silently
  issues.json, issue-comments.json, pulls.json, reviews.json, review-comments.json,
  commit-comments.json, discussions.json ({"disabled": true} when off), wiki/ (when there is one)
  meta.json            the repository, topics, environments, Pages, secret and variable names
                       (never values), forks, packages

DIR/page/: the setup page (`suslik-setup.html` of --page-release, a release of the first repository,
or --page FILE) and downloads/ with every URL in it that points into one of the repositories,
fetched with the owner's token; page/urls.txt lists every absolute URL in the page.

DIR/STATE.json holds normalised facts only (refs, extra SHAs, release assets' sha256, runs'
conclusions and the sha256 of their unzipped logs, artifact digests, issue and comment
`updated_at`, forks, page sha256s) and "digest": sha256 of the canonical JSON of the rest. The last line
on stdout is `freeze-digest sha256:<hex>`. Two collects of an unchanged state give the same digest.
Nothing here knows a word to look for: it gathers, the auditors read.
"""
import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile

GH = os.environ.get("GH", "gh")
ZERO = "0" * 40
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
URL_RE = re.compile(r"https?://[^\s\"'<>()`\\]+")
PARALLEL = 8


class GhError(Exception):
    def __init__(self, path, status, message):
        super().__init__(f"gh api {path}: {status or 'error'} {message}".strip())
        self.status = status


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- gh

def gh_raw(path, accept=None, paginate=False):
    """The bytes `gh api` returns for one path; GhError with the HTTP status on failure."""
    cmd = [GH, "api"]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    if paginate:
        cmd += ["--paginate", "--slurp"]
    cmd.append(path)
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace")
        m = re.search(r"HTTP (\d{3})", err)
        raise GhError(path, int(m.group(1)) if m else None, err.strip().splitlines()[-1] if err.strip() else "")
    return r.stdout


def gh_json(path, missing=(404,)):
    """Parsed JSON, or None when GitHub answers one of `missing` (the thing does not exist)."""
    try:
        return json.loads(gh_raw(path) or b"null")
    except GhError as e:
        if e.status in missing:
            return None
        raise


def gh_list(path, key=None, missing=(404,)):
    """Every item of a paginated list endpoint (`key` names the list inside an object page)."""
    sep = "&" if "?" in path else "?"
    try:
        pages = json.loads(gh_raw(f"{path}{sep}per_page=100", paginate=True) or b"[]")
    except GhError as e:
        if e.status in missing:
            return None
        raise
    out = []
    for page in pages:
        out.extend(page.get(key, []) if key else page)
    return out


def gh_download(path, dest, accept="application/octet-stream"):
    data = gh_raw(path, accept=accept)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    return data


# ---------------------------------------------------------------- helpers

def git(*args, cwd=None, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def tree_digest(root):
    """sha256 over the sorted (relative path, sha256 of content) of every file under root."""
    h = hashlib.sha256()
    for path in sorted(walk_files(root)):
        h.update(f"{os.path.relpath(path, root)}\0{sha256_file(path)}\n".encode())
    return h.hexdigest()


def walk_files(root):
    for d, _, files in os.walk(root):
        for f in files:
            yield os.path.join(d, f)


def safe_name(name):
    name = re.sub(r"[^\w.+-]", "_", str(name)).lstrip(".")
    return name or "_"


def unzip(data, dest):
    """Unpack zip bytes into dest, refusing paths that leave it."""
    os.makedirs(dest, exist_ok=True)
    base = os.path.realpath(dest)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            target = os.path.realpath(os.path.join(dest, info.filename))
            if not target.startswith(base + os.sep):
                raise RuntimeError(f"zip entry leaves its directory: {info.filename!r}")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


# ---------------------------------------------------------------- one repository

def clone_mirror(url, dest):
    cred = []
    if url.startswith("https://"):
        cred = ["-c", "credential.helper=", "-c", f"credential.helper=!{GH} auth git-credential"]
    git(*cred, "clone", "--quiet", "--mirror", url, dest)
    # a mirror's refspec is +refs/*:refs/*, which already brings refs/pull/*; say it anyway
    git(*cred, "fetch", "--quiet", "origin", "+refs/pull/*:refs/pull/*", cwd=dest, check=False)
    return cred


def extra_commits(repo, mirror, cred, out):
    """Commits that are on no ref but become reachable by SHA once the repository is public."""
    named = {}
    for a in gh_list(f"repos/{repo}/activity") or []:
        if a.get("activity_type") in ("force_push", "branch_deletion"):
            named.setdefault(a.get("before") or "", set()).add(f"activity:{a['activity_type']}")
    for e in gh_list(f"repos/{repo}/events") or []:
        if e.get("type") == "PushEvent":
            named.setdefault((e.get("payload") or {}).get("before") or "", set()).add("events:PushEvent")
    named = {s: w for s, w in named.items() if SHA_RE.match(s) and s != ZERO}
    lines, unfetched = [], []
    for sha in sorted(named):
        lines.append(f"{sha} {','.join(sorted(named[sha]))}")
        if git("cat-file", "-e", f"{sha}^{{commit}}", cwd=mirror, check=False).returncode == 0:
            git("update-ref", f"refs/audit/extra/{sha}", sha, cwd=mirror)
            continue
        if git(*cred, "fetch", "--quiet", "origin", f"{sha}:refs/audit/extra/{sha}", cwd=mirror,
               check=False).returncode == 0:
            continue
        data = gh_json(f"repos/{repo}/commits/{sha}", missing=(404, 422))
        if data is not None:
            write_json(os.path.join(out, "commits", f"{sha}.json"), data)
        else:
            unfetched.append(sha)
    with open(os.path.join(out, "extra-commits.txt"), "w", encoding="utf-8") as f:
        f.write("".join(line + "\n" for line in lines))
    with open(os.path.join(out, "unfetched.txt"), "w", encoding="utf-8") as f:
        f.write("".join(s + "\n" for s in unfetched))
    return sorted(named), unfetched


def export_tree(mirror, branch, dest):
    os.makedirs(dest)
    if not branch or git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=mirror, check=False).returncode:
        return
    data = subprocess.run(["git", "archive", f"refs/heads/{branch}"], cwd=mirror, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t.getmembers():
            if m.issym() or m.islnk():        # keep the link's target as text, never follow it
                p = os.path.join(dest, m.name)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p + ".symlink", "w", encoding="utf-8") as f:
                    f.write(m.linkname + "\n")
                continue
            if hasattr(tarfile, "data_filter"):
                t.extract(m, dest, filter="data")
            else:
                t.extract(m, dest)


def refs_of(mirror):
    out = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=mirror).stdout
    return dict(line.split(" ", 1) for line in out.splitlines() if line)


def collect_releases(repo, out):
    state = {}
    for rel in gh_list(f"repos/{repo}/releases") or []:
        d = os.path.join(out, "releases", str(rel["id"]))
        write_json(os.path.join(d, "release.json"), rel)
        assets = {}
        for a in rel.get("assets", []):
            data = gh_download(f"repos/{repo}/releases/assets/{a['id']}", os.path.join(d, "assets", safe_name(a["name"])))
            assets[a["name"]] = sha256_bytes(data)
        state[str(rel["id"])] = {"tag": rel.get("tag_name"), "draft": rel.get("draft"),
                                 "prerelease": rel.get("prerelease"), "name": rel.get("name"),
                                 "body": sha256_bytes((rel.get("body") or "").encode()), "assets": assets}
    return state


def collect_run(repo, run, out):
    d = os.path.join(out, "runs", str(run["id"]))
    notes = {}
    logs = {}
    for attempt in range(1, int(run.get("run_attempt") or 1) + 1):
        dest = os.path.join(d, "logs", f"attempt-{attempt}")
        try:
            unzip(gh_raw(f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/logs", accept="application/vnd.github+json"), dest)
            logs[str(attempt)] = tree_digest(dest)
        except GhError as e:
            if e.status not in (404, 410):
                raise
            logs[str(attempt)] = f"gone:{e.status}"
            notes[f"logs attempt {attempt}"] = f"GitHub answered {e.status}: the log is no longer kept"
    artifacts = {}
    for a in gh_list(f"repos/{repo}/actions/runs/{run['id']}/artifacts", key="artifacts") or []:
        if a.get("expired"):
            artifacts[str(a["id"])] = "expired"
            notes[f"artifact {a['name']}"] = "expired"
            continue
        data = gh_raw(f"repos/{repo}/actions/artifacts/{a['id']}/zip", accept="application/vnd.github+json")
        dest = os.path.join(d, "artifacts", safe_name(a["name"]))
        if zipfile.is_zipfile(io.BytesIO(data)):
            unzip(data, dest)
        else:
            # an artifact uploaded unarchived (a .dockerbuild record is a gzipped tar): GitHub
            # serves the file itself, kept under its own name for scan.py to unpack
            os.makedirs(dest, exist_ok=True)
            with open(os.path.join(dest, safe_name(a["name"])), "wb") as fh:
                fh.write(data)
            notes[f"artifact {a['name']}"] = "not a zip: kept as the file itself"
        artifacts[str(a["id"])] = a.get("digest") or "sha256:" + tree_digest(dest)
    write_json(os.path.join(d, "run.json"), {**run, "audit_notes": notes})
    return str(run["id"]), {"conclusion": run.get("conclusion"), "attempts": int(run.get("run_attempt") or 1),
                            "title": sha256_bytes((run.get("display_title") or "").encode()),
                            "logs": logs, "artifacts": artifacts}


def collect_runs(repo, out):
    runs = gh_list(f"repos/{repo}/actions/runs", key="workflow_runs") or []
    state = {}
    with concurrent.futures.ThreadPoolExecutor(PARALLEL) as pool:
        for rid, facts in pool.map(lambda r: collect_run(repo, r, out), runs):
            state[rid] = facts
    return state


def updated(items, stamp="updated_at"):
    return {str(i["id"]): i.get(stamp) or sha256_bytes(canonical(i)) for i in items}


DISCUSSIONS_QUERY = """
query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    discussions(first: 50, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id number title body updatedAt author { login }
              comments(first: 100) { totalCount nodes { id body updatedAt author { login }
                replies(first: 100) { totalCount nodes { id body updatedAt author { login } } } } } }
    }
  }
}"""


def collect_discussions(repo, meta_repo):
    if not meta_repo.get("has_discussions"):
        return {"disabled": True}
    owner, name = repo.split("/")
    r = subprocess.run([GH, "api", "graphql", "--paginate", "--slurp", "-f", f"query={DISCUSSIONS_QUERY}",
                        "-F", f"owner={owner}", "-F", f"name={name}"], capture_output=True, text=True)
    if r.returncode != 0:
        raise GhError("graphql discussions", None, r.stderr.strip())
    nodes = [n for page in json.loads(r.stdout) for n in page["data"]["repository"]["discussions"]["nodes"]]
    for n in nodes:   # fail closed: a thread longer than one page is not silently cut
        comments = n["comments"]
        if comments["totalCount"] > len(comments["nodes"]) or any(
                c["replies"]["totalCount"] > len(c["replies"]["nodes"]) for c in comments["nodes"]):
            raise RuntimeError(f"{repo}: discussion #{n['number']} has more comments than one page; collect it by hand")
    return {"discussions": nodes}


SECRET_REPO_FIELDS = ("temp_clone_token",)


def collect_meta(repo, repo_json):
    def names(path, key):
        items = gh_list(path, key=key, missing=(404, 403))
        return None if items is None else sorted(i["name"] for i in items)

    environments = gh_list(f"repos/{repo}/environments", key="environments", missing=(404,)) or []
    owner = repo.split("/")[0]
    packages = gh_list(f"users/{owner}/packages?package_type=container", missing=(404, 403))
    meta = {
        # temp_clone_token is a live credential GitHub adds for a private repository: never written down.
        "repo": {k: v for k, v in repo_json.items() if k not in SECRET_REPO_FIELDS},
        "topics": (gh_json(f"repos/{repo}/topics") or {}).get("names", []),
        "environments": [
            {"name": e["name"], "protection_rules": e.get("protection_rules"),
             "deployment_branch_policy": e.get("deployment_branch_policy"),
             "secret_names": names(f"repos/{repo}/environments/{e['name']}/secrets", "secrets"),
             "variable_names": names(f"repos/{repo}/environments/{e['name']}/variables", "variables")}
            for e in environments],
        "pages": gh_json(f"repos/{repo}/pages"),
        "secret_names": names(f"repos/{repo}/actions/secrets", "secrets"),
        "variable_names": names(f"repos/{repo}/actions/variables", "variables"),
        "forks": sorted(f["full_name"] for f in gh_list(f"repos/{repo}/forks") or []),
        "packages": None if packages is None else sorted(
            p["name"] for p in packages if (p.get("repository") or {}).get("full_name") == repo),
    }
    stable = {k: v for k, v in meta.items() if k != "repo"}
    stable["repo"] = {k: repo_json.get(k) for k in (
        "full_name", "description", "homepage", "visibility", "default_branch", "has_issues", "has_wiki",
        "has_discussions", "has_pages", "has_projects", "allow_forking", "archived", "license")}
    return meta, sha256_bytes(canonical(stable))


def collect_repo(repo, out, url_template):
    log(f"collect: {repo}")
    os.makedirs(out)
    repo_json = gh_json(f"repos/{repo}", missing=())
    mirror = os.path.join(out, "git")
    cred = clone_mirror(url_template.format(repo=repo), mirror)
    extra, unfetched = extra_commits(repo, mirror, cred, out)
    export_tree(mirror, repo_json.get("default_branch"), os.path.join(out, "tree"))
    if repo_json.get("has_wiki"):
        wiki = os.path.join(out, "wiki")
        if git(*cred, "clone", "--quiet", "--mirror", url_template.format(repo=repo + ".wiki"), wiki, check=False).returncode != 0:
            shutil.rmtree(wiki, ignore_errors=True)    # wiki on but never written: GitHub has no repository
    state = {"refs": refs_of(mirror), "extra_commits": extra, "unfetched": unfetched}
    state["releases"] = collect_releases(repo, out)
    state["runs"] = collect_runs(repo, out)
    conv = {}
    for name, path, stamp in (
            ("issues", f"repos/{repo}/issues?state=all", "updated_at"),
            ("issue-comments", f"repos/{repo}/issues/comments", "updated_at"),
            ("pulls", f"repos/{repo}/pulls?state=all", "updated_at"),
            ("review-comments", f"repos/{repo}/pulls/comments", "updated_at"),
            ("commit-comments", f"repos/{repo}/comments", "updated_at")):
        items = gh_list(path) or []
        write_json(os.path.join(out, f"{name}.json"), items)
        conv[name] = updated(items, stamp)
    reviews = []
    with open(os.path.join(out, "pulls.json"), encoding="utf-8") as f:
        pulls = json.load(f)
    for pr in pulls:
        for rv in gh_list(f"repos/{repo}/pulls/{pr['number']}/reviews") or []:
            reviews.append({**rv, "pull_number": pr["number"]})
    write_json(os.path.join(out, "reviews.json"), reviews)
    conv["reviews"] = {str(r["id"]): sha256_bytes(canonical([r.get("body"), r.get("state"), r.get("submitted_at")]))
                       for r in reviews}
    discussions = collect_discussions(repo, repo_json)
    write_json(os.path.join(out, "discussions.json"), discussions)
    conv["discussions"] = sha256_bytes(canonical(discussions))
    state["conversation"] = conv
    state["wiki"] = tree_digest(os.path.join(out, "wiki")) if os.path.isdir(os.path.join(out, "wiki")) else None
    meta, meta_digest = collect_meta(repo, repo_json)
    write_json(os.path.join(out, "meta.json"), meta)
    state["meta"] = meta_digest
    state["forks"] = meta["forks"]                # release day checks the forks against these
    return state


# ---------------------------------------------------------------- the page

def page_downloads(html, repos, out):
    """Fetch every URL of the page that points into one of the repositories; list the rest."""
    urls = sorted(set(u.rstrip(".,;") for u in URL_RE.findall(html)))
    with open(os.path.join(out, "urls.txt"), "w", encoding="utf-8") as f:
        f.write("".join(u + "\n" for u in urls))
    got, unfetched = {}, []
    for url in urls:
        m = (re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/releases/(latest/download|download/([^/]+))/([^/?#]+)$", url)
             or re.match(r"https://api\.github\.com/repos/([\w.-]+/[\w.-]+)/releases/assets/(\d+)$", url))
        if not m or m.group(1) not in repos:
            continue
        repo = m.group(1)
        try:
            if url.startswith("https://api.github.com/"):
                asset_id, name = m.group(2), f"asset-{m.group(2)}"
            else:
                tag, name = m.group(3), m.group(4)
                rel = gh_json(f"repos/{repo}/releases/latest" if tag is None else f"repos/{repo}/releases/tags/{tag}")
                if rel is None and tag:   # a draft has no tag yet: find it in the list
                    rel = next((r for r in gh_list(f"repos/{repo}/releases") or [] if r.get("tag_name") == tag), None)
                asset = next((a for a in (rel or {}).get("assets", []) if a["name"] == name), None)
                if asset is None:
                    raise GhError(url, 404, "no such asset")
                asset_id = asset["id"]
            dest = os.path.join(out, "downloads", safe_name(repo.replace("/", "__")), safe_name(name))
            got[url] = sha256_bytes(gh_download(f"repos/{repo}/releases/assets/{asset_id}", dest))
        except GhError as e:
            unfetched.append(f"{url} {e.status}")
    with open(os.path.join(out, "unfetched.txt"), "w", encoding="utf-8") as f:
        f.write("".join(u + "\n" for u in unfetched))
    return got, unfetched


def collect_page(args, repos, out, release_states):
    os.makedirs(out)
    src = args.page
    if args.page_release:
        first = repos[0]
        rel = next((r for r in release_states[first].values() if r["tag"] == args.page_release), None)
        rid = next((k for k, r in release_states[first].items() if r["tag"] == args.page_release), None)
        if rel is None or "suslik-setup.html" not in rel["assets"]:
            raise RuntimeError(f"{first} has no release {args.page_release} with suslik-setup.html")
        src = os.path.join(args.out, first.replace("/", "__"), "releases", rid, "assets", "suslik-setup.html")
    shutil.copyfile(src, os.path.join(out, "suslik-setup.html"))
    with open(src, encoding="utf-8", errors="replace") as f:
        html = f.read()
    got, unfetched = page_downloads(html, repos, out)
    return {"source": args.page_release or "file", "sha256": sha256_file(src), "downloads": got, "unfetched": unfetched}


# ---------------------------------------------------------------- main

def digest_of(state):
    body = {k: v for k, v in state.items() if k != "digest"}
    return "sha256:" + sha256_bytes(canonical(body))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repos", required=True, help="owner/name,owner/name,...")
    ap.add_argument("--out", required=True, help="a directory that does not exist yet")
    ap.add_argument("--git-url", default="https://github.com/{repo}.git", help="clone URL template")
    page = ap.add_mutually_exclusive_group()
    page.add_argument("--page-release", help="tag of a release of the first repository carrying suslik-setup.html")
    page.add_argument("--page", help="the setup page as a local file")
    args = ap.parse_args(argv)
    repos = [r.strip() for r in args.repos.split(",") if r.strip()]
    if not repos or any(not re.fullmatch(r"[\w.-]+/[\w.-]+", r) for r in repos):
        ap.error("--repos takes owner/name,owner/name")
    if os.path.exists(args.out):
        ap.error(f"{args.out} exists; collect writes a fresh corpus only")
    os.makedirs(args.out)
    state = {"repos": {}}
    for repo in repos:
        state["repos"][repo] = collect_repo(repo, os.path.join(args.out, repo.replace("/", "__")), args.git_url)
    if args.page or args.page_release:
        state["page"] = collect_page(args, repos, os.path.join(args.out, "page"),
                                     {r: s["releases"] for r, s in state["repos"].items()})
    else:
        state["page"] = None
        log("collect: no --page-release or --page: the corpus has no setup page (C9 needs it)")
    state["digest"] = digest_of(state)
    write_json(os.path.join(args.out, "STATE.json"), state)
    print(f"freeze-digest {state['digest']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
