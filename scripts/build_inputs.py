# SPDX-License-Identifier: AGPL-3.0-only
"""What a locally built image is built from, as one hash: its Dockerfile, its build args and target, and the
files its COPY/ADD lines take from the build context. The installer builds an image only when that hash
differs from the one recorded when the image on this machine was built (STATE_DIR/image-sources.json), so a
re-run, or `./install module add`, keeps every image ID and `up -d` recreates nothing.

Files a Dockerfile does not copy (a service's runtime data directory inside its context, __pycache__) do not
count. When a COPY source cannot be read from the Dockerfile alone (a variable, a URL, a pattern that matches
nothing), the whole context counts instead, so a change is never missed; it can only cost a build."""
import glob
import hashlib
import json
import os
import re

SKIP_NAMES = {"__pycache__", ".git", "node_modules"}
SKIP_SUFFIXES = (".pyc",)


def _logical_lines(text: str) -> list[str]:
    out, cur = [], ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if not cur and line.lstrip().startswith("#"):
            continue
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        out.append(cur + line)
        cur = ""
    if cur:
        out.append(cur)
    return out


def copy_sources(dockerfile_text: str) -> list[str] | None:
    """The context paths the Dockerfile's COPY/ADD lines read (patterns as written); None when one cannot be
    known without building (a variable, a URL, a heredoc)."""
    sources: list[str] = []
    for line in _logical_lines(dockerfile_text):
        m = re.match(r"\s*(COPY|ADD)\s+(.*)$", line, re.I)
        if not m:
            continue
        rest = m.group(2).strip()
        if rest.startswith("["):
            try:
                words = json.loads(rest)
            except ValueError:
                return None
        else:
            words = rest.split()
        flags = [w for w in words if w.startswith("--")]
        if any(f.startswith("--from") for f in flags):
            continue                                    # from another stage or image, not the context
        args = [w for w in words if not w.startswith("--")]
        if len(args) < 2:
            return None
        for src in args[:-1]:
            if "$" in src or "://" in src or src.startswith("<<"):
                return None
            sources.append(src)
    return sources


def _walk(path: str):
    if os.path.isfile(path) or os.path.islink(path):
        yield path
        return
    for d, dirs, files in os.walk(path):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_NAMES)
        for f in sorted(files):
            if not f.endswith(SKIP_SUFFIXES):
                yield os.path.join(d, f)


def _hash_file(h, context: str, path: str) -> None:
    rel = os.path.relpath(path, context)
    h.update(b"F\0" + rel.encode() + b"\0")
    if os.path.islink(path):
        h.update(b"L" + os.readlink(path).encode())
        return
    h.update(oct(os.stat(path).st_mode & 0o777).encode())
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)


def source_hash(context: str, dockerfile: str = "Dockerfile", args: dict | None = None, target: str = "") -> str:
    """sha256 over what the image is built from (see the module's docstring)."""
    df_path = dockerfile if os.path.isabs(dockerfile) else os.path.join(context, dockerfile)
    with open(df_path, encoding="utf-8") as f:
        text = f.read()
    h = hashlib.sha256()
    h.update(b"D\0" + text.encode() + b"\0")
    h.update(b"A\0" + json.dumps(args or {}, sort_keys=True).encode() + b"\0")
    h.update(b"T\0" + (target or "").encode() + b"\0")
    sources = copy_sources(text)
    files: set[str] = set()
    if sources is not None:
        for src in sources:
            matched = glob.glob(os.path.join(context, src.lstrip("/")))
            if not matched:
                sources = None
                break
            for p in matched:
                files.update(_walk(p))
    if sources is None:
        files = set(_walk(context))
    for path in sorted(files):
        _hash_file(h, context, path)
    return h.hexdigest()


def built_services(config: dict, only: tuple[str, ...] = ()) -> dict[str, dict]:
    """{service: {image, context, dockerfile, args, target}} for the services of `docker compose config
    --format json` that have a build section (all of them, or those in `only`)."""
    out = {}
    for name, svc in (config.get("services") or {}).items():
        build = svc.get("build")
        if not build or (only and name not in only) or not svc.get("image"):
            continue
        out[name] = {"image": svc["image"], "context": build.get("context", "."),
                     "dockerfile": build.get("dockerfile") or "Dockerfile",
                     "args": {k: ("" if v is None else str(v)) for k, v in (build.get("args") or {}).items()},
                     "target": build.get("target") or ""}
    return out
