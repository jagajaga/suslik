#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The versions this tree pins, read from the files that pin them.

stack/compose.yml and the Dockerfiles are the source of truth: every third-party image is
written there as `name:tag@sha256:digest`, every downloaded binary as a version plus the
checksum of its archive. Nothing here keeps a second copy. Stdlib only.

    pins.py list              every pin: where, what, version, digest or checksum
    pins.py check             exit 1 when an image is not pinned by tag AND digest
    pins.py verify            ask the registries whether each tag still resolves to its digest
                              (a moved or vanished tag fails; a registry that does not answer
                              after retries is a warning, unless none answered at all)
    pins.py images            JSON: the images this tree builds (the matrix of images.yml)
    pins.py image SERVICE     the pinned reference of one compose service

Users: scripts/stack-init.py and scripts/installer.py (which image to run a helper from),
scripts/update-check.py (what the tree pins against what runs), tests/test_pins.py, CI.
The first host's own files are outside the rule (LEGACY below, docs/DEVELOPMENT.md).
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE = "stack/compose.yml"
# The first host's layout keeps the references its containers were created from: a digest
# added there would recreate them on the next `up` (docs/PACKAGING.md §9).
LEGACY = ("docker-compose.yml", "docker-compose.stack.yml", "openclaw-browser/", "eval/",
          "whatsapp-importer/docker-compose.yml")
# Images built from this tree (or by the owner, for the meetings stub): not third-party pins.
OWN = re.compile(r"^(?:\$\{IMAGE_PREFIX:-mybot\}|mybot|meeting-sync)[/:]")
# The Suslik server's images: built by its own compose project (suslik/deploy/deploy.sh), not by
# the stack, so they are not in the build matrix; their base images are pinned like the rest.
OWN_PROJECTS = ("suslik/",)
# The examples of the owner's own modules (docs/modules/owner-modules.md): built on the owner's machine from his copy,
# never by this tree, so never in the build matrix, a release or images.lock. Their bases are pinned like the rest.
NOT_OURS = ("docs/examples/owner-modules/",)
# Built from a Dockerfile but not a compose service of the stack.
# Images built for something that is not a compose service (none at present; the WhatsApp importer
# became the `whatsapp-importer` service).
EXTRA_BUILDS: list[dict] = []

REF = re.compile(r"^(?P<name>[a-z0-9][a-z0-9._/-]*?)(?::(?P<tag>[A-Za-z0-9._-]+))?(?:@(?P<digest>sha256:[0-9a-f]{64}))?$")
DEFAULT = re.compile(r"\$\{[A-Za-z0-9_]+:-((?:[^${}]|\$\{[^{}]*\})*)\}")
VERSION = re.compile(r"\d+(?:\.\d+)+")


def split(ref: str) -> tuple[str, str, str]:
    """'caddy:2.11.7@sha256:ab…' -> ('caddy', '2.11.7', 'sha256:ab…'); missing parts are ''."""
    m = REF.match(ref.strip())
    return (m.group("name"), m.group("tag") or "", m.group("digest") or "") if m else (ref.strip(), "", "")


def version_of(ref: str) -> str:
    """The dotted number in a reference's tag: 'memgraph/memgraph:3.14.0@sha256:…' -> '3.14.0'."""
    m = VERSION.search(split(ref)[1])
    return m.group(0) if m else ""


def defaults(value: str) -> str:
    """Replace every ${VAR:-default} with its default, inside out; other ${VAR} stay."""
    for _ in range(5):
        new = DEFAULT.sub(lambda m: m.group(1), value)
        if new == value:
            break
        value = new
    return value


def _read(root: str, rel: str) -> list[str]:
    with open(os.path.join(root, rel), encoding="utf-8") as f:
        return f.read().splitlines()


def compose_services(root: str = ROOT, rel: str = COMPOSE) -> dict[str, dict]:
    """service -> {image, line, profiles, build: {context, dockerfile, args}} from a compose file.

    A line reader, not a YAML parser: the helpers that need this run where PyYAML is not
    installed (the installer, the scheduler image). It understands this file's shape — two
    spaces per level, one `image:` per service, the `x-feeder` anchor — and tests/test_pins.py
    compares its result with a real YAML load."""
    out: dict[str, dict] = {}
    anchors: dict[str, dict] = {}
    top = svc = None
    section: list[str] = []
    for n, raw in enumerate(_read(root, rel), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        text = raw.strip()
        if indent == 0:
            top, svc, section = text.split(":")[0], None, []
            m = re.match(r"(x-[\w-]+):\s*&(\w+)", text)
            if m:
                svc = anchors.setdefault(m.group(2), {"build": None, "profiles": []})
            continue
        if top == "services" and indent == 2 and text.endswith(":"):
            svc = out.setdefault(text[:-1], {"build": None, "profiles": []})
            section = []
            continue
        if svc is None:
            continue
        key, _, value = text.partition(":")
        value = value.split(" #")[0].strip()
        if indent == (4 if top == "services" else 2):
            section = [key]
            if key == "<<" and value.startswith("*") and value[1:] in anchors:
                for k in ("image", "line"):
                    if k in anchors[value[1:]]:
                        svc.setdefault(k, anchors[value[1:]][k])
                svc["profiles"] = svc["profiles"] or list(anchors[value[1:]]["profiles"])
            elif key == "profiles":
                svc["profiles"] = re.findall(r"[\w.-]+", value)
            elif key == "image":
                svc["image"], svc["line"] = value, n
            elif key == "build":
                svc["build"] = {"context": ".", "dockerfile": "Dockerfile", "args": {}}
        elif section and section[0] == "build" and svc.get("build") is not None:
            depth = (indent - (4 if top == "services" else 2)) // 2
            section = section[:depth] + [key]
            if depth == 1 and key in ("context", "dockerfile"):
                svc["build"][key] = value[2:] if value.startswith("./") else value
            elif depth == 2 and section[1] == "args":
                svc["build"]["args"][key] = (value, n)
    return out


def dockerfiles(root: str = ROOT) -> list[str]:
    try:
        names = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, text=True,
                               check=True).stdout.split("\0")
    except (OSError, subprocess.CalledProcessError):
        names = []
    if not names or names == [""]:
        names = [os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs
                 if ".git" not in d.split(os.sep)]
    # a Dockerfile's own context filter (<name>.dockerignore, keyring/) is not a Dockerfile
    return sorted(n for n in names if os.path.basename(n).startswith("Dockerfile") and not n.endswith(".dockerignore")
                  and os.path.exists(os.path.join(root, n)))


def dockerfile_args(root: str, rel: str) -> dict[str, tuple[str, int]]:
    """ARG NAME=default -> {NAME: (default, line)}."""
    out = {}
    for n, line in enumerate(_read(root, rel), 1):
        m = re.match(r"\s*ARG\s+([A-Za-z0-9_]+)=(\S+)", line)
        if m:
            out[m.group(1)] = (m.group(2).strip('"'), n)
    return out


def dockerfile_arg(rel: str, name: str, root: str = ROOT) -> str:
    return dockerfile_args(root, rel)[name][0]


def dockerfile_stage(rel: str, stage: str, root: str = ROOT) -> str:
    """The image a named stage starts from: dockerfile_stage('media-proxy/Dockerfile', 'rclone')."""
    for line in _read(root, rel):
        m = re.match(r"\s*FROM\s+(?:--platform=\S+\s+)?(\S+)\s+[Aa][Ss]\s+(\S+)", line)
        if m and m.group(2) == stage:
            return m.group(1)
    raise KeyError(f"{rel}: no stage {stage}")


def dockerfile_images(root: str, rel: str) -> list[tuple[str, int]]:
    """Every image a Dockerfile starts a stage from: [(reference, line)]. `FROM ${ARG}` is
    reported at the ARG's line with its default; a stage built on an earlier stage is not."""
    args, stages, out = dockerfile_args(root, rel), set(), []
    for n, line in enumerate(_read(root, rel), 1):
        m = re.match(r"\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+[Aa][Ss]\s+(\S+))?", line)
        if not m:
            continue
        ref, at = m.group(1), n
        var = re.fullmatch(r"\$\{?([A-Za-z0-9_]+)\}?", ref)
        if var and var.group(1) in args:
            ref, at = args[var.group(1)]
        if ref not in stages and ref != "scratch":
            out.append((ref, at))
        if m.group(2):
            stages.add(m.group(2))
    return out


def downloads(root: str = ROOT) -> list[dict]:
    """Binaries fetched at build time: a NAME_VERSION with one NAME_SHA256[_ARCH] per archive,
    and the bridge's upstream commit."""
    out = []
    for rel in dockerfiles(root) + ["telegram-backup/tools/build.sh"]:
        if rel.startswith(LEGACY) or not os.path.exists(os.path.join(root, rel)):
            continue
        found: dict[str, dict] = {}
        for n, line in enumerate(_read(root, rel), 1):
            m = re.match(r"\s*(?:ARG\s+)?([A-Z0-9]+)_(VERSION|SHA256(?:_[A-Z0-9]+)?|REF)=\"?([0-9A-Za-z.]+)\"?\s*$", line)
            if not m or (m.group(2) == "VERSION" and m.group(1) == "GO"):
                continue
            item = found.setdefault(m.group(1), {"file": rel, "line": n, "name": m.group(1).lower(), "version": "", "sums": {}})
            if m.group(2) == "VERSION":
                item["version"] = m.group(3)
            elif m.group(2) == "REF":
                item["version"], item["sums"] = m.group(3), {"commit": m.group(3)}
            else:
                item["sums"][m.group(2)[7:].lower() or "amd64"] = m.group(3)
        out += [i for i in found.values() if i["sums"]]
    return out


def image_pins(root: str = ROOT) -> list[dict]:
    """Every third-party image reference in the hardened stack and the Dockerfiles."""
    out = []
    services = compose_services(root)
    seen = set()
    for name, svc in services.items():
        ref = defaults(svc.get("image", ""))
        if ref and not OWN.match(svc["image"]) and not OWN.match(ref) and (ref, svc["line"]) not in seen:
            seen.add((ref, svc["line"]))
            out.append({"file": COMPOSE, "line": svc["line"], "where": name, "ref": ref})
        for arg, (value, line) in ((svc.get("build") or {}).get("args") or {}).items():
            value = defaults(value)
            if re.search(r"(_IMAGE|_BASE)$", arg) and value and "$" not in value:
                out.append({"file": COMPOSE, "line": line, "where": f"{name} build arg {arg}", "ref": value})
    for rel in dockerfiles(root):
        if rel.startswith(LEGACY):
            continue
        for ref, line in dockerfile_images(root, rel):
            out.append({"file": rel, "line": line, "where": "FROM", "ref": ref})
    for p in out:
        p["name"], p["tag"], p["digest"] = split(p["ref"])
    return out


def unpinned(root: str = ROOT) -> list[str]:
    """What breaks the rule: an image without a version tag or without a digest, a moving tag,
    a build argument in compose that disagrees with its Dockerfile's default."""
    problems = []
    for p in image_pins(root):
        at = f"{p['file']}:{p['line']}: {p['ref']}"
        if not p["digest"]:
            problems.append(f"{at} — no @sha256 digest")
        if not p["tag"] or not re.search(r"\d", p["tag"]) or p["tag"] in ("latest", "stable"):
            problems.append(f"{at} — no version tag")
    for name, svc in compose_services(root).items():
        build = svc.get("build") or {}
        path = os.path.join(build.get("context", "."), build.get("dockerfile", "Dockerfile"))
        if not build or not os.path.exists(os.path.join(root, path)):
            continue
        args = dockerfile_args(root, path)
        for arg, (value, line) in build["args"].items():
            value = defaults(value)
            if "$" not in value and arg in args and args[arg][0] != value:
                problems.append(f"{COMPOSE}:{line}: {arg} default differs from {path}:{args[arg][1]}")
    for d in downloads(root):
        bad = [k for k, v in d["sums"].items() if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", v)]
        if bad or not d["version"]:
            problems.append(f"{d['file']}:{d['line']}: {d['name']} — version or checksum missing ({', '.join(bad)})")
    return problems


def compose_image(service: str, root: str = ROOT) -> str:
    """The pinned reference a service runs, defaults applied: compose_image('edge')."""
    return defaults(compose_services(root)[service]["image"])


def pinned_versions(root: str = ROOT) -> dict[str, str]:
    """Component -> the version the tree pins, for scripts/update-check.py."""
    services = compose_services(root)
    out = {}
    for component, service in (("memgraph", "memgraph"), ("caddy", "edge"), ("authelia", "authelia"),
                               ("couchdb", "couchdb"), ("graphiti", "graphiti-mcp"), ("tailscale", "ts-openclaw")):
        svc = services.get(service) or {}
        build = svc.get("build")
        if build and in_tree(build["context"]):          # built here: the version of the image it starts from
            stages = dockerfile_images(root, os.path.join(build["context"], build["dockerfile"]))
            out[component] = version_of(stages[-1][0]) if stages else ""
        elif svc.get("image"):
            out[component] = version_of(defaults(svc["image"]))
    try:
        out["openclaw"] = version_of(dockerfile_arg("stack/gateway/Dockerfile", "OPENCLAW_BASE", root))
    except (OSError, KeyError):
        pass
    return {k: v for k, v in out.items() if v}


def in_tree(context: str) -> bool:
    """Whether a build context is a directory of this tree (not a variable or a path outside it)."""
    return "$" not in context and not os.path.isabs(context) and not os.path.normpath(context).startswith("..")


def build_matrix(root: str = ROOT) -> list[dict]:
    """The images this tree builds: [{name, context, dockerfile, args}] — one per distinct
    image of a compose service with a `build:` inside this tree, plus EXTRA_BUILDS."""
    out, seen = [], set()
    for svc in compose_services(root).values():
        if not svc.get("build") or not svc.get("image"):
            continue
        if not in_tree(svc["build"]["context"]):   # built from another repository (meetings: suslik-gateway)
            continue
        name = split(defaults(svc["image"]))[0].rsplit("/", 1)[-1]
        if name in seen:
            continue
        seen.add(name)
        args = {k: defaults(v) for k, (v, _) in svc["build"]["args"].items()}
        out.append({"name": name, "context": svc["build"]["context"], "dockerfile": svc["build"]["dockerfile"],
                    "args": {k: v for k, v in args.items() if "$" not in v}})
    out += [dict(e) for e in EXTRA_BUILDS if os.path.isdir(os.path.join(root, e["context"]))]
    for item in out:
        # what the workflow needs as plain strings: build arguments one per line, and the image
        # the last stage starts from (its layers are the ones a scan reports as "base")
        item["build_args"] = "\n".join(f"{k}={v}" for k, v in sorted(item["args"].items()))
        path = os.path.join(item["context"], item["dockerfile"])
        stages = dockerfile_images(root, path) if os.path.exists(os.path.join(root, path)) else []
        item["base"] = stages[-1][0] if stages else ""
    return out


# ── asking a registry what a tag points at (Docker Registry HTTP API v2, stdlib only) ──────────

# The digest a registry reports for a tag is the one of what it serves under the tag: the
# multi-platform index when there is one. These are the forms a pin can name.
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
ATTEMPTS = 5                 # per image; anonymous pulls are rate limited (ECR Public: 429 at ~1/s)
BACKOFF_S = 2.0              # 2, 4, 8, 16 s between attempts (plus jitter), or what Retry-After asks
MAX_WAIT_S = 60.0


class Unanswered(Exception):
    """The registry did not give an answer (network error, rate limit, server error, refusal)."""


class TagGone(Exception):
    """The registry answered: this tag does not exist (any more)."""


def registry_of(name: str) -> tuple[str, str]:
    """'caddy' -> ('registry-1.docker.io', 'library/caddy'); 'public.ecr.aws/docker/library/python'
    -> ('public.ecr.aws', 'docker/library/python'); 'ghcr.io/openclaw/openclaw' -> ('ghcr.io', ...)."""
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        host, repo = first, rest
    else:
        host, repo = "docker.io", name
    if host in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        host = "registry-1.docker.io"
        repo = repo if "/" in repo else f"library/{repo}"
    return host, repo


def _bearer_challenge(header: str) -> dict[str, str]:
    """`Bearer realm="…",service="…",scope="…"` -> {realm, service, scope}."""
    if not header.lower().startswith("bearer "):
        return {}
    return dict(re.findall(r'(\w+)="([^"]*)"', header))


def _http(req: urllib.request.Request, opener) -> tuple[int, dict, bytes]:
    try:
        with opener(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, b""
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise Unanswered(f"{type(e).__name__}: {getattr(e, 'reason', e)}") from e


def _ask(ref: str, opener) -> str:
    """One attempt: the digest the registry serves for name:tag now."""
    name, tag, _ = split(ref)
    host, repo = registry_of(name)
    url = f"https://{host}/v2/{repo}/manifests/{urllib.parse.quote(tag)}"
    headers = {"Accept": MANIFEST_TYPES}
    for method in ("HEAD", "GET"):          # a HEAD that names no digest is asked again with GET
        status, h, body = _http(urllib.request.Request(url, headers=headers, method=method), opener)
        if status == 401 and "authorization" not in headers:
            ch = _bearer_challenge(h.get("www-authenticate", ""))
            if not ch.get("realm"):
                raise Unanswered("401 without a token endpoint")
            q = {k: v for k, v in (("service", ch.get("service")),
                                   ("scope", ch.get("scope") or f"repository:{repo}:pull")) if v}
            ts, _, tb = _http(urllib.request.Request(f"{ch['realm']}?{urllib.parse.urlencode(q)}"), opener)
            if ts != 200:
                raise Unanswered(f"token endpoint answered {ts}")
            tok = json.loads(tb or b"{}")
            headers["Authorization"] = f"Bearer {tok.get('token') or tok.get('access_token') or ''}"
            status, h, body = _http(urllib.request.Request(url, headers=headers, method=method), opener)
        if status == 404:
            raise TagGone(f"{name}:{tag} is not there")
        if status == 429 or status >= 500 or status in (401, 403):
            raise Unanswered(f"HTTP {status}" + (f", Retry-After {h['retry-after']}" if h.get("retry-after") else ""),
                             h.get("retry-after"))
        if status != 200:
            raise Unanswered(f"HTTP {status}")
        digest = h.get("docker-content-digest", "")
        if re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return digest
        if method == "GET" and body:
            return "sha256:" + hashlib.sha256(body).hexdigest()
    raise Unanswered("no digest in the answer")


def resolve(ref: str, opener=urllib.request.urlopen, sleep=time.sleep, attempts: int = ATTEMPTS) -> str:
    """The digest a registry serves for name:tag right now. Retries an unanswered request with
    exponential backoff (honouring Retry-After); raises Unanswered after the last attempt and
    TagGone at once (a registry that says "no such tag" has answered)."""
    for n in range(attempts):
        try:
            return _ask(ref, opener)
        except Unanswered as e:
            if n == attempts - 1:
                raise
            wait = BACKOFF_S * 2 ** n
            after = e.args[1] if len(e.args) > 1 else None
            if after and str(after).isdigit():
                wait = max(wait, float(after))
            sleep(min(MAX_WAIT_S, wait) + random.uniform(0, 1))
    raise AssertionError("unreachable")


def verify(refs, resolver=resolve, out=print) -> int:
    """Each pinned tag against what its registry serves now. A moved tag (upstream rebuilt it) and
    a vanished tag fail. A registry that does not answer after retries is a warning: it says
    nothing about the pin. Only when no registry answered at all is that a failure too, since
    then nothing was checked."""
    moved = gone = unknown = same = 0
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    for ref in sorted(set(refs)):
        shown = ref.split("@")[0]
        try:
            now = resolver(ref)
        except TagGone as e:
            gone += 1
            out(f"GONE    {shown}: {e}")
            continue
        except Unanswered as e:
            unknown += 1
            msg = f"{shown}: the registry did not answer after {ATTEMPTS} attempts ({e.args[0] if e.args else e})"
            out(f"::warning title=pin not verified::{msg}" if annotate else f"WARNING {msg}")
            continue
        if now != split(ref)[2]:
            moved += 1
            out(f"MOVED   {shown}: pinned {split(ref)[2][:19]}, registry now serves {now[:19]}")
        else:
            same += 1
    out(f"pins: {same} unchanged, {moved} moved, {gone} gone, {unknown} not answered")
    return 1 if moved or gone or (unknown and not same) else 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        for p in image_pins():
            print(f"{p['file']}:{p['line']:<4} {p['name']:34} {p['tag']:26} {p['digest'][:19] or 'NO DIGEST'}")
        for d in downloads():
            sums = ", ".join(f"{k} {v[:12]}" for k, v in sorted(d["sums"].items()))
            print(f"{d['file']}:{d['line']:<4} {d['name']:34} {d['version'][:26]:26} {sums}")
        return 0
    if cmd == "check":
        problems = unpinned()
        print("\n".join(problems) if problems else
              f"pins: {len(image_pins())} image references pinned by tag and digest, {len(downloads())} downloads by checksum")
        return 1 if problems else 0
    if cmd == "verify":
        return verify(p["ref"] for p in image_pins())
    if cmd == "images":
        print(json.dumps(build_matrix()))
        return 0
    if cmd == "image" and len(argv) == 2:
        print(compose_image(argv[1]))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
