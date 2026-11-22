#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The versions this tree pins, read from the files that pin them.

stack/compose.yml and the Dockerfiles are the source of truth: every third-party image is
written there as `name:tag@sha256:digest`, every downloaded binary as a version plus the
checksum of its archive. Nothing here keeps a second copy. Stdlib only.

    pins.py list              every pin: where, what, version, digest or checksum
    pins.py check             exit 1 when an image is not pinned by tag AND digest
    pins.py verify            ask the registries whether each tag still resolves to its digest
                              (needs `docker buildx`; a moved tag means upstream rebuilt it)
    pins.py images            JSON: the images this tree builds (the matrix of images.yml)
    pins.py image SERVICE     the pinned reference of one compose service

Users: scripts/stack-init.py and scripts/installer.py (which image to run a helper from),
scripts/update-check.py (what the tree pins against what runs), tests/test_pins.py, CI.
The first host's own files are outside the rule (LEGACY below, docs/DEVELOPMENT.md).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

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
    """The dotted number in a reference's tag: 'neo4j:5.26.0@sha256:…' -> '5.26.0'."""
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
    """service -> {image, line, build: {context, dockerfile, args}} from a compose file.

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
                svc = anchors.setdefault(m.group(2), {"build": None})
            continue
        if top == "services" and indent == 2 and text.endswith(":"):
            svc = out.setdefault(text[:-1], {"build": None})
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
    return sorted(n for n in names if os.path.basename(n).startswith("Dockerfile")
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
    for component, service in (("neo4j", "neo4j"), ("caddy", "edge"), ("authelia", "authelia"),
                               ("couchdb", "couchdb"), ("graphiti", "graphiti-mcp"), ("tailscale", "ts-openclaw")):
        if service in services and services[service].get("image"):
            out[component] = version_of(defaults(services[service]["image"]))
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


def resolve(ref: str) -> str:
    """The digest a registry serves for name:tag right now ('' when it cannot be asked)."""
    name, tag, _ = split(ref)
    r = subprocess.run(["docker", "buildx", "imagetools", "inspect", f"{name}:{tag}", "--format", "{{.Manifest.Digest}}"],
                       capture_output=True, text=True, timeout=120, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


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
        moved = failed = 0
        for ref in sorted({p["ref"] for p in image_pins()}):
            now = resolve(ref)
            if not now:
                failed += 1
                print(f"UNKNOWN {ref.split('@')[0]} (registry did not answer)")
            elif now != split(ref)[2]:
                moved += 1
                print(f"MOVED   {ref.split('@')[0]}: pinned {split(ref)[2][:19]}, registry now serves {now[:19]}")
        print(f"pins: {moved} tag(s) moved, {failed} unknown")
        return 1 if moved or failed else 0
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
