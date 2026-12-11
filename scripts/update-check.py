#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Daily check of the internet-facing software, and of Suslik itself, against upstream. Never
upgrades anything.

    update-check.py            check everything, write the status file (update-check.timer, daily)
    update-check.py --print    same, and print the result instead of only storing it

It only writes ~/.local/state/suslik/update-status.json. The health monitor
(scripts/healthcheck.py) turns that file into messages, so there is one Telegram sender:
  * a published advisory (GHSA/OSV) that affects a RUNNING version, or a new CouchDB CVE,
    becomes an `update:security:<component>` problem and alerts like any other problem
    (low-severity advisories only show in the weekly summary),
  * everything that is merely behind becomes ONE "Updates:" line in the Monday summary,
    and only when something is behind.
Suslik itself counts as behind when origin has a newer published release (a vX.Y.Z tag; a draft has
no tag) than the one this checkout is at; scripts/ship-release installs it. For the apps' Settings >
Updates it also keeps, per release from the running one to the newest, the change log people read
(scripts/changelog.py, from the tag's commits: the tags are fetched from origin when missing).
Procedures for each component: docs/UPDATES.md. Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.expanduser("~/.local/state/suslik")
STATUS_FILE = f"{STATE_DIR}/update-status.json"
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)
sys.path.insert(1, os.path.dirname(os.path.abspath(__file__)))
try:
    import pins  # noqa: E402
    # What the tree pins (stack/compose.yml, stack/gateway/Dockerfile): the version an
    # installation is meant to run, known even when its container is down.
    PINNED = pins.pinned_versions()
except Exception:  # noqa: BLE001 — a tree without those files still gets its running versions checked
    PINNED = {}
import changelog  # noqa: E402  (the change log people read: one set of rules with the release notes)
PROJECT = settings.get("COMPOSE_PROJECT_NAME", "suslik")
UA = "suslik-update-check"
DAY = 86400
MEETING_SYNC_REBUILD_DAYS = 30        # base image patches only arrive with a rebuild
OS_SECURITY_GRACE_DAYS = 3            # unattended-upgrades runs daily; longer means stuck
SEC_WORDS = re.compile(r"(?i)\bsecurity\b|CVE-\d{4}-\d{4,}|GHSA-\w{4}-\w{4}-\w{4}|vulnerab")
COUCHDB_CVE_PAGE = "https://docs.couchdb.org/en/stable/cve/index.html"
SUSLIK_REPO = "jagajaga/suslik"

def container_names(get=settings.get, get_list=settings.get_list) -> dict:
    """Which container runs each checked component on this installation; "" = not here.

    An install made from stack/compose.yml runs them all in its own project, as far as the
    modules are on. A host on the older layout keeps the auth proxy, the portal and CouchDB
    in neighbouring compose projects, named after their directories. Any name can be set
    outright: AUTH_PROXY_CONTAINER, AUTH_PORTAL_CONTAINER, CODE_SERVER_CONTAINER,
    COUCHDB_CONTAINER, MEETING_SYNC_CONTAINER."""
    project = get("COMPOSE_PROJECT_NAME", "suslik")
    modules = set(get_list("MODULES"))
    if get("STACK_LAYOUT", "legacy") == "hardened":
        names = {
            "proxy": f"{project}-edge-1" if "auth" in modules else "",
            "portal": f"{project}-authelia-1" if "auth" in modules and get("AUTH_MODE", "local") == "domain" else "",
            "code_server": "",
            "couchdb": f"{project}-couchdb-1" if "sync" in modules else "",
            "meeting_sync": f"{project}-meeting-sync-1" if "meetings" in modules else "",
        }
    else:
        auth = os.path.basename(get("AUTH_GATEWAY_DIR").rstrip("/"))
        sync = os.path.basename(get("OBSIDIAN_DIR").rstrip("/"))
        names = {
            "proxy": f"{auth}-caddy-1" if auth else "",
            "portal": f"{auth}-authelia-1" if auth else "",
            "code_server": f"{auth}-code_server-1" if auth else "",
            "couchdb": f"{sync}-couchdb-1" if sync else "",
            "meeting_sync": "meeting-sync-meeting-sync-1" if get("MEETING_SYNC_DATA") else "",
        }
    for key, setting in (("proxy", "AUTH_PROXY_CONTAINER"), ("portal", "AUTH_PORTAL_CONTAINER"),
                         ("code_server", "CODE_SERVER_CONTAINER"), ("couchdb", "COUCHDB_CONTAINER"),
                         ("meeting_sync", "MEETING_SYNC_CONTAINER")):
        names[key] = get(setting, names[key])
    names["gateway"], names["memgraph"] = f"{project}-openclaw-gateway-1", f"{project}-memgraph-1"
    return names


def components(names: dict, host_caddy: bool, hardened: bool = False) -> dict:
    """name -> how to read the running version, where upstream releases live, which advisory
    package (osv.dev ecosystem, package) covers it. Only what this installation runs.

    `pinned` names the tree's pin for a component this repository's own stack runs: all of
    them on an install made from stack/compose.yml; on the older layout only the gateway and
    Memgraph, because the proxy, the portal and CouchDB belong to neighbouring projects there."""
    out = {}
    if names["portal"]:
        out["authelia"] = {"run": ["docker", "exec", names["portal"], "authelia", "--version"],
                           "github": "authelia/authelia",
                           "advisory": ("Go", "github.com/authelia/authelia/v4")}
    if names["proxy"]:
        out["caddy (auth-gateway)"] = {"run": ["docker", "exec", names["proxy"], "caddy", "version"],
                                       "github": "caddyserver/caddy",
                                       "advisory": ("Go", "github.com/caddyserver/caddy/v2")}
    if host_caddy:
        out["caddy (host)"] = {"run": ["caddy", "version"], "github": "caddyserver/caddy",
                               "advisory": ("Go", "github.com/caddyserver/caddy/v2")}
    if names["code_server"]:
        out["code-server"] = {"run": ["docker", "exec", names["code_server"], "code-server", "--version"],
                              "github": "coder/code-server", "advisory": ("npm", "code-server")}
    out["openclaw"] = {"run": ["docker", "exec", names["gateway"], "node", "dist/index.js", "--version"],
                       "github": "openclaw/openclaw", "advisory": ("npm", "openclaw")}
    if names["couchdb"]:
        out["couchdb"] = {"env": (names["couchdb"], "COUCHDB_VERSION"), "hub": "library/couchdb",
                          "tag": r"\d+\.\d+\.\d+(?:\.\d+)?"}
    out["memgraph"] = {"image": names["memgraph"], "hub": "memgraph/memgraph", "tag": r"\d+\.\d+\.\d+"}
    own = {"openclaw": "openclaw", "memgraph": "memgraph"}
    if hardened:
        own.update({"authelia": "authelia", "caddy (auth-gateway)": "caddy", "couchdb": "couchdb"})
    for name, key in own.items():
        if name in out:
            out[name]["pinned"] = key
    if names["meeting_sync"]:
        out["meeting-sync python"] = {"run": ["docker", "exec", names["meeting_sync"], "python", "-V"],
                                      "hub": "library/python", "tag": r"\d+\.\d+\.\d+-slim",
                                      "same_line": True, "image_of": names["meeting_sync"]}
    return out


def own_release(root: str) -> dict:
    """Suslik itself: the release this checkout is at (its newest vX.Y.Z tag; local commits on top,
    such as the server's own edits, do not count) against the newest one published. Read from the
    checkout's origin with git, so a private repository needs no token here; the GitHub releases
    when git cannot reach it."""
    return {"suslik": {"git": root, "remote": "origin", "github": SUSLIK_REPO, "channel": update_channel()}}


def update_channel(get=settings.get) -> str:
    """stable (the full releases) or upstream (every build of main, GitHub pre-releases): docs/UPDATES.md "Channels"."""
    return "upstream" if get("UPDATE_CHANNEL", "stable") == "upstream" else "stable"


def stable_latest(repo: str) -> tuple[int, ...] | None:
    """The newest full release: where github.com/<repo>/releases/latest leads (never a pre-release or a draft;
    no API rate limit). Upstream builds share the vX.Y.Z tags, so a tag alone does not say which channel it is in."""
    req = urllib.request.Request(f"{GITHUB_WEB}/{repo}/releases/latest", method="HEAD", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return parse_version(r.geturl().rstrip("/").rsplit("/", 1)[-1])


# The host's own Caddy exists only where one is installed (the first host's front door).
COMPONENTS = {**components(container_names(), host_caddy=bool(shutil.which("caddy")),
                           hardened=settings.get("STACK_LAYOUT", "legacy") == "hardened"),
              **own_release(ROOT)}


# ----------------------------------------------------------------------------- pure logic

VERSION = re.compile(r"\d+(?:\.\d+)+")


def parse_version(text: str) -> tuple[int, ...] | None:
    """First dotted number in text: 'authelia version v4.39.28' -> (4, 39, 28)."""
    m = VERSION.search(text or "")
    return tuple(int(x) for x in m.group(0).split(".")) if m else None


def vstr(v: tuple[int, ...] | None) -> str:
    return ".".join(map(str, v)) if v else "?"


def cmp_key(v: tuple[int, ...]) -> tuple[int, ...]:
    return v + (0,) * (6 - len(v))


def newest(versions, line: tuple[int, ...] | None = None) -> tuple[int, ...] | None:
    """Highest version; with `line` (e.g. (5, 26)) only versions on that major.minor."""
    vs = [v for v in versions if v and (line is None or v[:len(line)] == line)]
    return max(vs, key=cmp_key) if vs else None


def is_behind(running, latest) -> bool:
    return bool(running and latest and cmp_key(running) < cmp_key(latest))


def with_pin(running, pinned) -> tuple[tuple[int, ...] | None, dict]:
    """(the version to check, status fields) for a component the tree pins.

    The pin is the source of truth for what should run: with no readable running version
    (container down, not created yet) the pinned one is checked against upstream and the
    advisories instead of giving up; a running version that differs from the pin is `drift`
    (the tree moved and the container was not recreated, or the other way round)."""
    if not pinned:
        return running, {}
    if not running:
        return pinned, {"pinned": vstr(pinned), "running_from": "pin"}
    return running, {"pinned": vstr(pinned), "drift": cmp_key(running) != cmp_key(pinned)}


def stable_release_versions(releases: list[dict]) -> list[tuple[int, ...]]:
    return [parse_version(r.get("tag_name", "")) for r in releases
            if not r.get("prerelease") and not r.get("draft")]


def security_notes(releases: list[dict], running) -> list[str]:
    """Tags of stable releases newer than `running` whose notes mention security fixes."""
    out = []
    for r in releases:
        v = parse_version(r.get("tag_name", ""))
        if r.get("prerelease") or not is_behind(running, v):
            continue
        if SEC_WORDS.search((r.get("name") or "") + "\n" + (r.get("body") or "")):
            out.append(vstr(v))
    return out


STABLE_TAG = re.compile(r"^v?\d+(?:\.\d+)+$")
RELEASE_TAG = re.compile(r"^v\d+\.\d+\.\d+$")


def release_tags(ls_remote: str) -> list[dict]:
    """`git ls-remote --tags --refs` output -> [{tag_name}] of the full releases (vX.Y.Z): the
    setup pre-releases (v0.9.0-setup.N) and every other tag are left out."""
    out = []
    for line in ls_remote.splitlines():
        ref = line.split("\t", 1)[-1].strip()
        tag = ref.removeprefix("refs/tags/")
        if ref.startswith("refs/tags/") and RELEASE_TAG.match(tag):
            out.append({"tag_name": tag})
    return out


def osv_items(vulns: list[dict]) -> list[dict]:
    """OSV query result -> one item per advisory (GO-/GHSA-/CVE- aliases of one bug collapse)."""
    out, seen = [], set()
    for v in sorted(vulns, key=lambda v: not v.get("id", "").startswith("GHSA-")):
        ids = {v.get("id")} | set(v.get("aliases") or [])
        if v.get("withdrawn") or ids & seen:
            continue
        seen |= ids
        sev = ((v.get("database_specific") or {}).get("severity") or "unknown").lower()
        out.append({"id": v.get("id"), "severity": sev, "summary": (v.get("summary") or "")[:120]})
    return out


def atom_entries(xml_text: str) -> list[dict]:
    """GitHub releases.atom -> [{tag_name, body, prerelease}]; non-version tags count as pre."""
    import xml.etree.ElementTree as ET
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(xml_text).findall("a:entry", ns):
        link = e.find("a:link", ns)
        tag = (link.get("href") if link is not None else "").rsplit("/", 1)[-1]
        out.append({"tag_name": tag, "name": e.findtext("a:title", "", ns),
                    "body": e.findtext("a:content", "", ns),
                    "prerelease": not STABLE_TAG.match(tag)})
    return out


ALERTING_SEVERITIES = {"medium", "moderate", "high", "critical"}
SEVERITY_RANK = {"low": 1, "medium": 2, "moderate": 2, "high": 3, "critical": 4}


def security_problems(status: dict) -> list[dict]:
    """[{key, msg, alert}] for healthcheck: advisories hitting running versions, OS issues."""
    out = []
    for name, c in status.get("components", {}).items():
        adv = c.get("advisories") or []
        if adv:
            worst = max(adv, key=lambda a: SEVERITY_RANK.get(a["severity"], 0))
            ids = ", ".join(f"{a['id']} ({a['severity']})" for a in adv[:4])
            target = c.get("latest") or "a fixed release"
            out.append({"key": f"update:security:{slug(name)}",
                        "msg": f"🔒 {name} {c.get('running')} has published advisories: {ids}"
                               f" — update to {target} (docs/UPDATES.md)",
                        "alert": worst["severity"] in ALERTING_SEVERITIES})
        if c.get("new_cves"):
            out.append({"key": f"update:security:{slug(name)}-cve",
                        "msg": f"🔒 new {name} CVE(s) published: {', '.join(c['new_cves'])} — check "
                               f"whether {c.get('running')} is affected ({COUCHDB_CVE_PAGE})",
                        "alert": True})
    os_ = status.get("os", {})
    if os_.get("auto_security_updates") is False:
        out.append({"key": "update:security:os-auto",
                    "msg": "🔒 automatic OS security updates are OFF (unattended-upgrades)",
                    "alert": True})
    since = os_.get("security_pending_since")
    if os_.get("security_pending") and since and status.get("checked_at", 0) - since \
            > OS_SECURITY_GRACE_DAYS * DAY:
        out.append({"key": "update:security:os-pending",
                    "msg": f"🔒 {os_['security_pending']} OS security update(s) pending for "
                           f"{(status['checked_at'] - since) / DAY:.0f} days — unattended-upgrades "
                           "is not applying them (apt list --upgradable)",
                    "alert": True})
    return out


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def weekly_line(status: dict) -> str | None:
    """One line for the Monday summary, or None when nothing is behind."""
    parts = []
    for name, c in status.get("components", {}).items():
        bits = []
        if c.get("behind"):
            sec = " security" if c.get("security_releases") or c.get("advisories") else ""
            bits.append(f"{c['running']}→{c['latest']}{sec}")
        if c.get("rebuild_due"):
            bits.append(f"image {c['image_age_days']}d old, rebuild")
        if c.get("drift"):
            bits.append(f"runs {c['running']} but the tree pins {c['pinned']}, recreate it")
        if bits:
            parts.append(f"{name} {', '.join(bits)}")
    os_ = status.get("os", {})
    if os_.get("security_pending"):
        parts.append(f"OS {os_['security_pending']} security pkg(s) pending")
    if os_.get("reboot_required_days") is not None:
        parts.append(f"reboot pending {os_['reboot_required_days']}d "
                     f"({', '.join(os_.get('reboot_pkgs', [])[:3]) or 'see /var/run/reboot-required.pkgs'})")
    errors = [n for n, c in status.get("components", {}).items() if c.get("error")]
    if not parts and not errors:
        return None
    line = "⬆️ Updates: " + ("; ".join(parts) if parts else "nothing behind")
    if errors:
        line += f" (check failed: {', '.join(errors)})"
    return line + " — docs/UPDATES.md"


def track_cves(prev: dict, cves: set[str], now: float) -> dict:
    """CouchDB publishes CVEs on its docs site, not in the GitHub database. The first run only
    records the baseline; afterwards a new id stays flagged for 14 days (or until silenced)."""
    seen = prev.get("cves_seen") or []
    fresh = {k: v for k, v in (prev.get("cves_new") or {}).items() if now - v < 14 * DAY}
    if seen:
        fresh.update({x: now for x in sorted(cves) if x not in seen and x not in fresh})
    return {"cves_seen": sorted(set(seen) | cves), "cves_new": fresh, "new_cves": sorted(fresh)}


def reboot_pkg_summary(pkgs: list[str]) -> list[str]:
    """Collapse 'linux-image-6.8.0-146-generic' & co into 'kernel'; keep the rest."""
    out = []
    for p in pkgs:
        name = "kernel" if p.startswith(("linux-", "linux")) else p
        if name not in out:
            out.append(name)
    return out


def count_security_upgrades(simulate_output: str) -> int:
    return sum(1 for l in simulate_output.splitlines()
               if l.startswith("Inst ") and "-security" in l)


# ----------------------------------------------------------------------------- I/O

def sh(cmd: list[str], timeout: int = 60) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.stdout + r.stderr if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


_CACHE: dict = {}
RATE_LIMIT_MAX_WAIT_S = 20 * 60


def get_json(url: str, timeout: int = 30):
    """GET JSON, cached per run. Anonymous GitHub API calls share 60/h per IP with everything
    else on this host; on a rate limit that resets soon, wait for the reset once."""
    if url in _CACHE:
        return _CACHE[url]
    headers = {"User-Agent": UA, "Accept": "application/json"}
    tok = os.environ.get("GITHUB_TOKEN")
    if tok and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {tok}"
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=timeout) as r:
                _CACHE[url] = json.load(r)
                return _CACHE[url]
        except urllib.error.HTTPError as e:
            reset = e.headers.get("X-RateLimit-Reset") if e.code in (403, 429) else None
            wait = int(reset) - time.time() + 5 if reset else None
            if attempt == 2 or wait is None or wait > RATE_LIMIT_MAX_WAIT_S:
                raise
            time.sleep(max(wait, 1))
    raise RuntimeError("unreachable")


def get_text(url: str, timeout: int = 30) -> str:
    if url not in _CACHE:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}),
                                    timeout=timeout) as r:
            _CACHE[url] = r.read().decode("utf-8", "replace")
    return _CACHE[url]


GITHUB_WEB, GITHUB_API = "https://github.com", "https://api.github.com"   # anonymous: a private repository is a 404


def unreachable(e: BaseException) -> bool:
    """The releases could not be read at all: a private or unpublished repository answers anonymous reads 404, and
    an offline host cannot connect. Nothing is known to be newer and there is nothing to do (Settings > Updates
    shows no "couldn't check" line); any other failure is one."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 404
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError))


def github_releases(repo: str) -> list[dict]:
    """The releases Atom feed (not rate-limited like the API) has the newest 10; fall back to the
    API when none of those is a stable release (e.g. a burst of betas)."""
    rel = atom_entries(get_text(f"{GITHUB_WEB}/{repo}/releases.atom"))
    if not stable_release_versions(rel):
        rel = get_json(f"{GITHUB_API}/repos/{repo}/releases?per_page=40")
    return rel


def checkout_release(root: str) -> tuple[int, ...] | None:
    """The newest vX.Y.Z tag HEAD contains; None when it contains none (no release yet)."""
    return parse_version(sh(["git", "-C", root, "describe", "--tags", "--abbrev=0",
                             "--match", "v[0-9]*.[0-9]*.[0-9]*", "--exclude", "*-*"]))


def own_releases(spec: dict) -> list[dict]:
    """The published releases of Suslik: origin's release tags, or the GitHub releases when git
    cannot reach origin (never prompting for a password)."""
    try:
        r = subprocess.run(["git", "-C", spec["git"], "ls-remote", "--tags", "--refs", spec["remote"]],
                           capture_output=True, text=True, timeout=60, check=False,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if r.returncode == 0:
            return release_tags(r.stdout)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return github_releases(spec["github"])


RELEASES_KEPT = 10                    # the change logs a server keeps: the running release and what is newer


def release_ref(root: str, tag: str) -> bool:
    """True when the tag is here, fetching it (and only it) from origin when it is not."""
    if sh(["git", "-C", root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"]):
        return True
    sh(["git", "-C", root, "-c", "credential.interactive=never", "fetch", "-q", "--no-tags", "origin",
        f"+refs/tags/{tag}:refs/tags/{tag}"], timeout=120)
    return bool(sh(["git", "-C", root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"]))


def release_notes(root: str, running, versions: list[tuple[int, ...]]) -> list[dict]:
    """[{version, date, new, fixed, security}] for the running release and every newer one, newest first.
    Each release's range starts at the release before it; one whose tag cannot be had is left out."""
    ordered = sorted({v for v in versions if v}, key=cmp_key)
    wanted = [v for v in ordered if not running or cmp_key(v) >= cmp_key(running)][-RELEASES_KEPT:]
    out = []
    # the change-log lines as the newest of these releases has them: lines written after a release (a PR
    # merged before squash merges carried its description) still reach that release's notes
    newest = next((f"v{vstr(v)}" for v in reversed(wanted) if release_ref(root, f"v{vstr(v)}")), "")
    later = changelog.lines_at(newest, cwd=root) if newest else {}
    for v in reversed(wanted):
        tag = f"v{vstr(v)}"
        earlier = [p for p in ordered if cmp_key(p) < cmp_key(v)]
        previous = f"v{vstr(earlier[-1])}" if earlier else ""
        if not release_ref(root, tag) or (previous and not release_ref(root, previous)):
            continue
        try:
            changes = changelog.user_changes(changelog.commits_between(previous, tag, cwd=root),
                                             {**changelog.lines_at(tag, cwd=root), **later})
            date = changelog.git("log", "-1", "--format=%cs", tag, cwd=root) or None
        except (OSError, subprocess.CalledProcessError):
            continue
        out.append({"version": tag, "date": date, **changes})
    return out


def osv_advisories(ecosystem: str, package: str, version: str) -> list[dict]:
    """Known vulnerabilities of exactly this version (osv.dev mirrors the GitHub advisory DB)."""
    if ("osv", ecosystem, package, version) not in _CACHE:
        body = json.dumps({"package": {"name": package, "ecosystem": ecosystem},
                           "version": version}).encode()
        req = urllib.request.Request("https://api.osv.dev/v1/query", data=body,
                                     headers={"User-Agent": UA, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            _CACHE[("osv", ecosystem, package, version)] = osv_items(json.load(r).get("vulns", []))
    return _CACHE[("osv", ecosystem, package, version)]


def container_env(container: str, var: str) -> str:
    out = sh(["docker", "inspect", container, "--format",
              "{{range .Config.Env}}{{println .}}{{end}}"])
    return next((l.split("=", 1)[1] for l in out.splitlines() if l.startswith(var + "=")), "")


def hub_versions(repo: str, pattern: str, name_filter: str = "") -> list[tuple[int, ...]]:
    url = (f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100"
           + (f"&name={urllib.parse.quote(name_filter)}" if name_filter else ""))
    rx = re.compile(rf"^{pattern}$")
    return [parse_version(t["name"]) for t in get_json(url).get("results", [])
            if rx.match(t["name"])]


def image_age_days(container: str, now: float) -> int | None:
    img = sh(["docker", "inspect", container, "--format", "{{.Image}}"]).strip()
    created = sh(["docker", "inspect", img, "--format", "{{.Created}}"]).strip() if img else ""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", created)
    if not m:
        return None
    t = time.mktime(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) - time.timezone
    return int((now - t) // DAY)


def check_component(name: str, spec: dict, prev: dict, now: float) -> dict:
    c: dict = {}
    if "git" in spec:              # Suslik itself; a checkout before the first release is "untagged"
        running = checkout_release(spec["git"])
        releases = own_releases(spec)
        if spec.get("channel", "stable") == "stable":   # only up to the newest full release: never an upstream build
            top = stable_latest(spec["github"])
            releases = [r for r in releases if top and (v := parse_version(r.get("tag_name", ""))) and cmp_key(v) <= cmp_key(top)]
        latest = newest(stable_release_versions(releases))
        c["running"] = vstr(running) if running else "untagged"
        c["latest"] = vstr(latest)
        c["behind"] = bool(latest) and (not running or is_behind(running, latest))
        c["security_releases"] = security_notes(releases, running or (0,))
        c["commit"] = sh(["git", "-C", spec["git"], "rev-parse", "--short", "HEAD"]).strip() or None
        c["releases"] = release_notes(spec["git"], running, stable_release_versions(releases))
        return c
    if "run" in spec:
        running = parse_version(sh(spec["run"]))
    elif "image" in spec:           # pinned tag, e.g. memgraph/memgraph:3.14.0
        running = parse_version(sh(["docker", "inspect", spec["image"], "--format",   # name:tag[@sha256:…]
                                    "{{.Config.Image}}"]).split("@")[0].split(":")[-1])
    else:
        running = parse_version(container_env(*spec["env"]))
    running, pin_fields = with_pin(running, parse_version(PINNED.get(spec.get("pinned", ""), "")))
    c.update(pin_fields)
    c["running"] = vstr(running)
    if not running:
        c["error"] = "running version unknown (container down?)"
        return c
    releases: list[dict] = []
    if "github" in spec:
        releases = github_releases(spec["github"])
        latest = newest(stable_release_versions(releases))
    else:
        line = running[:2] if spec.get("same_line") else None
        flt = f"{running[0]}.{running[1]}." if line else ""
        latest = newest(hub_versions(spec["hub"], spec["tag"], flt), line)
    c["latest"] = vstr(latest)
    c["behind"] = is_behind(running, latest)
    c["security_releases"] = security_notes(releases, running)
    if "advisory" in spec:
        eco, pkg = spec["advisory"]
        c["advisories"] = osv_advisories(eco, pkg, vstr(running))
    if spec.get("image_of"):
        age = image_age_days(spec["image_of"], now)
        c["image_age_days"] = age
        c["rebuild_due"] = age is not None and age > MEETING_SYNC_REBUILD_DAYS
    if name == "couchdb":
        cves = set(re.findall(r"CVE-\d{4}-\d{4,}", get_text(COUCHDB_CVE_PAGE)))
        c.update(track_cves(prev, cves, now))
    return c


def on_host() -> bool:
    """Whether this runs on the host itself. In a stack container (the scheduler on the hardened layout) apt and
    systemd are the container's own, so their answers say nothing about the host: no "updates are OFF" alarm then."""
    return shutil.which("systemctl") is not None and not os.path.exists("/.dockerenv")


def check_os(prev: dict, now: float) -> dict:
    if not on_host():
        return {"host_unseen": True, "kernel": os.uname().release}
    o: dict = {}
    sim = sh(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"], timeout=120)
    o["security_pending"] = count_security_upgrades(sim)
    since = prev.get("security_pending_since")
    o["security_pending_since"] = (since or now) if o["security_pending"] else None
    periodic = sh(["apt-config", "dump", "APT::Periodic::Unattended-Upgrade"])
    timer = sh(["systemctl", "is-enabled", "apt-daily-upgrade.timer"]).strip()
    o["auto_security_updates"] = '"1"' in periodic and timer == "enabled"
    try:
        o["reboot_required_days"] = int((now - os.path.getmtime("/var/run/reboot-required")) // DAY)
        with open("/var/run/reboot-required.pkgs", encoding="utf-8") as f:
            o["reboot_pkgs"] = reboot_pkg_summary(sorted(set(f.read().split())))
    except OSError:
        o["reboot_required_days"] = None
    o["kernel"] = os.uname().release
    return o


def run(now: float) -> dict:
    prev = {}
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        pass
    status = {"checked_at": now, "components": {}}
    for name, spec in COMPONENTS.items():
        try:
            status["components"][name] = check_component(
                name, spec, prev.get("components", {}).get(name, {}), now)
        except Exception as e:  # noqa: BLE001 — one dead source must not hide the others
            old = prev.get("components", {}).get(name, {})
            status["components"][name] = {**old, "error": f"{type(e).__name__}: {e}"[:200],
                                           "unreachable": unreachable(e)}
    try:
        status["os"] = check_os(prev.get("os", {}), now)
    except Exception as e:  # noqa: BLE001
        status["os"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    status["security"] = security_problems(status)
    status["weekly_line"] = weekly_line(status)
    return status


def save(status: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATUS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=1, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, STATUS_FILE)


def main(argv: list[str]) -> int:
    status = run(time.time())
    save(status)
    if "--print" in argv:
        for name, c in status["components"].items():
            print(f"{name:22} {c.get('running', '?'):>12} -> {c.get('latest', '?'):<12}"
                  f"{' BEHIND' if c.get('behind') else ''}"
                  f"{' pinned=' + c['pinned'] if c.get('pinned') else ''}"
                  f"{' DRIFT' if c.get('drift') else ''}{' (not running: the pin was checked)' if c.get('running_from') else ''}"
                  f"{' advisories=' + ','.join(a['id'] for a in c['advisories']) if c.get('advisories') else ''}"
                  f"{' security-notes=' + ','.join(c['security_releases']) if c.get('security_releases') else ''}"
                  f"{' ERROR ' + c['error'] if c.get('error') else ''}")
        print("os:", json.dumps(status["os"], ensure_ascii=False))
        for p in status["security"]:
            print(("ALERT " if p["alert"] else "info  ") + p["msg"])
        print(status["weekly_line"] or "(nothing behind — no weekly line)")
    errors = [n for n, c in status["components"].items() if c.get("error")]
    return 1 if len(errors) == len(COMPONENTS) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
