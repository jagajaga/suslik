#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Which OpenClaw an image holds, which the state was written by, and the rule between them.

The assistant's state (its sqlite databases, openclaw.json) is migrated forward by each OpenClaw that
opens it, and an older OpenClaw refuses it ("state database uses newer schema version"). So no build
may put an older OpenClaw under the gateway's image name than the state was written by, and no image
may carry a version in its tag that it does not contain. The version an image holds is read from the
image (upstream's `org.opencontainers.image.version` label, which a derived image inherits), never
from its tag or from a setting; and that label must name the OpenClaw the image really holds (its
/app/package.json), or the image is refused: a label that is missing or names something else (CI's
metadata once stamped `main` over it) would leave the downgrade guard nothing true to compare.

What the state was written by, the highest of:
  - openclaw.json `meta.lastTouchedVersion` in the assistant's home (OpenClaw writes it itself);
  - `openclaw-version.json` in the assistant's home, which the OpenClaw update records when it switches;
  - the self-administration update's status: the version it ran from, and the one it went to when it
    finished `updated`;
  - the image the gateway container runs now.

    openclaw_version.py snapshot            compose config JSON on stdin -> "IMAGE OLD_ID" of the gateway
    openclaw_version.py verify IMAGE OLD_ID after a build: refuse a downgrade, a wrong tag or a rebuilt
                                            hand-named image; puts OLD_ID back under IMAGE and exits 1
    openclaw_version.py check IMAGE         exit 1 when IMAGE may not run on this state (nothing changed)
    openclaw_version.py inside IMAGE        print the OpenClaw IMAGE holds (its /app/package.json); exit 1 without
    openclaw_version.py label IMAGE         exit 1 unless IMAGE's version label names the OpenClaw inside it
    openclaw_version.py label-pushed REF VERSION  exit 1 unless every platform of a pushed image is labelled VERSION
    openclaw_version.py doctor              the running gateway against the state; exit 1 when lower
    openclaw_version.py record VERSION IMAGE  write openclaw-version.json (the OpenClaw update calls it)

Users: scripts/stack (around every build), scripts/installer.py (doctor), selfadmin/selfupdate.py,
scripts/updates/openclaw.sh, .github/workflows/images.yml (labels every OpenClaw image it builds). Stdlib only.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICE = "openclaw-gateway"
LABEL = "org.opencontainers.image.version"
RECORD = "openclaw-version.json"
VERSION = re.compile(r"\d+(?:\.\d+)+")


def _settings():
    spec = importlib.util.spec_from_file_location("instance_settings", os.path.join(ROOT, "config", "instance_settings.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse(version: str) -> tuple[int, ...] | None:
    m = VERSION.fullmatch((version or "").strip().lstrip("v"))
    return tuple(int(p) for p in m.group(0).split(".")) if m else None


def tag_version(image: str) -> str:
    """'mybot/openclaw-browser:2026.11.4' -> '2026.11.4'; '' when the tag carries no version ('latest')."""
    tag = image.rsplit("/", 1)[-1].partition("@")[0]
    tag = tag.partition(":")[2]
    m = VERSION.match(tag)
    return m.group(0) if m else ""


def _docker(argv: list[str], timeout: int = 60) -> str:
    try:
        r = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def image_id(image: str, docker=_docker) -> str:
    return docker(["image", "inspect", "-f", "{{.Id}}", image]) if image else ""


def raw_label(image: str, docker=_docker) -> str:
    """An image's version label as it is, whatever it says."""
    return docker(["image", "inspect", "-f", '{{index .Config.Labels "' + LABEL + '"}}', image]) if image else ""


def image_version(image: str, docker=_docker) -> str:
    """The OpenClaw version inside an image (by name or ID), from its label; '' when unknown."""
    out = raw_label(image, docker)
    return out if parse(out) else ""


def inside_version(image: str, docker=_docker) -> str:
    """The OpenClaw an image really holds, read from its own package.json by running it (no network); '' when
    that cannot be read."""
    out = docker(["run", "--rm", "--network", "none", "--entrypoint", "node", image, "-p",
                  "require('/app/package.json').version"], timeout=180) if image else ""
    return out if parse(out) else ""


def label_problems(image: str, label: str, inside: str) -> list[str]:
    """Why IMAGE's version label (LABEL) cannot be trusted: missing, or not the OpenClaw inside it (INSIDE)."""
    if not inside:
        return [f"{image}: the OpenClaw inside it cannot be read (/app/package.json)"]
    if not parse(label):
        return [f"{image} carries no OpenClaw version label ({LABEL}{': ' + repr(label) if label else ''}); "
                f"it holds {inside}"]
    if parse(label) != parse(inside):
        return [f"{image} is labelled OpenClaw {label} but holds {inside}"]
    return []


def _docker_loud(argv: list[str], timeout: int = 60) -> str:
    """_docker, but a failure says why on stderr (a registry read in CI must not fail silently)."""
    try:
        r = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"openclaw: docker {' '.join(argv[:3])}: {e}", file=sys.stderr)
        return ""
    if r.returncode != 0:
        print(f"openclaw: docker {' '.join(argv[:3])}: {r.stderr.strip()[-500:]}", file=sys.stderr)
        return ""
    return r.stdout.strip()


def _imagetools(ref: str) -> str:
    return _docker_loud(["buildx", "imagetools", "inspect", ref, "--format", "{{json .Image}}"], timeout=180)


def registry_images(ref: str, user: str, token: str) -> str:
    """`docker buildx imagetools inspect REF --format '{{json .Image}}'`, read straight from the registry's HTTP API with
    USER and TOKEN (CI's own token: a docker login made by another step is not always the one docker reads here).
    Attestation manifests (platform unknown/unknown) are left out, as imagetools leaves them out."""
    import base64
    import urllib.error
    import urllib.parse
    import urllib.request
    host, _, rest = ref.partition("/")
    name, _, digest = rest.partition("@")
    try:
        auth = base64.b64encode(f"{user}:{token}".encode()).decode()
        q = urllib.parse.urlencode({"scope": f"repository:{name}:pull", "service": host})
        req = urllib.request.Request(f"https://{host}/token?{q}", headers={"Authorization": f"Basic {auth}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            bearer = json.load(r)["token"]

        def get(kind: str, ref_: str, accept: str) -> dict:
            req = urllib.request.Request(f"https://{host}/v2/{name}/{kind}/{ref_}",
                                         headers={"Authorization": f"Bearer {bearer}", "Accept": accept})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)

        lists = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
                 "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")
        top = get("manifests", digest, lists)
        out = {}
        for m in top.get("manifests") or [{"digest": digest, "platform": None}]:
            plat = m.get("platform") or {}
            key = f"{plat.get('os')}/{plat.get('architecture')}" if plat else ""
            if key == "unknown/unknown":
                continue
            man = top if m.get("platform") is None else get("manifests", m["digest"], lists)
            out[key] = get("blobs", man["config"]["digest"], "application/octet-stream")
        return json.dumps(out[""] if list(out) == [""] else out)
    except (OSError, ValueError, KeyError, urllib.error.URLError) as e:
        print(f"openclaw: reading {ref} from the registry: {e}", file=sys.stderr)
        return ""


def pushed_labels(ref: str, read=_imagetools, tries: int = 5, wait: float = 15) -> dict[str, str]:
    """platform -> version label of every platform of a pushed image (REF by digest), from the registry. Tried a few
    times: right after a push by digest the registry may not serve the manifest yet."""
    out = ""
    for i in range(tries):
        out = read(ref)
        if out:
            break
        if i < tries - 1:
            time.sleep(wait)
    try:
        data = json.loads(out) if out else {}
    except ValueError:
        return {}
    if isinstance(data, dict) and "config" in data:      # a single-platform image
        data = {"": data}
    return {p: str(((c or {}).get("config") or {}).get("Labels", {}).get(LABEL, "")) for p, c in data.items()
            if isinstance(c, dict)}


def running_image(project: str, docker=_docker) -> str:
    """The image ID the gateway container was created from; '' without one."""
    return docker(["container", "inspect", "-f", "{{.Image}}", f"{project}-{SERVICE}-1"]) if project else ""


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def selfadmin_dirs(settings: dict[str, str]) -> list[str]:
    """Where the self-administration service keeps its state, on either side of the container wall."""
    bases = [os.environ.get("MYBOT_STATE_DIR", ""), os.path.expanduser("~/.local/state/suslik")]
    if settings.get("DATA_DIR"):
        bases.append(os.path.join(settings["DATA_DIR"], "home", ".local", "state", "suslik"))
    seen, out = set(), []
    for b in bases:
        if b and os.path.realpath(b) not in seen:
            seen.add(os.path.realpath(b))
            out.append(os.path.join(b, "selfadmin"))
    return out


def state_versions(home: str, selfadmin: list[str]) -> dict[str, str]:
    """source -> version, for every record of the version the state was written by that exists."""
    out: dict[str, str] = {}
    meta = _load(os.path.join(home, "openclaw.json")).get("meta") or {}
    if isinstance(meta, dict) and parse(str(meta.get("lastTouchedVersion", ""))):
        out["openclaw.json lastTouchedVersion"] = str(meta["lastTouchedVersion"])
    rec = _load(os.path.join(home, RECORD))
    if parse(str(rec.get("version", ""))):
        out[RECORD] = str(rec["version"])
    for d in selfadmin:
        st = _load(os.path.join(d, "openclaw-update", "status.json"))
        if parse(str(st.get("from", ""))):
            out["openclaw-update ran from"] = str(st["from"])
        if st.get("outcome") == "updated" and parse(str(st.get("to", ""))):
            out["openclaw-update went to"] = str(st["to"])
    return out


def highest(versions: dict[str, str]) -> tuple[str, str]:
    """(version, where it was read) of the highest; ('', '') when there is none."""
    best = ("", "")
    for source, v in versions.items():
        if not best[0] or parse(v) > parse(best[0]):
            best = (v, source)
    return best


def problems(image: str, built: str, floor: tuple[str, str]) -> list[str]:
    """Why IMAGE, holding OpenClaw BUILT, may not be the gateway's image on a state written by FLOOR."""
    if not built:
        return [f"{image} carries no OpenClaw version ({LABEL}), so it cannot be checked against the state"]
    out = []
    tagged = tag_version(image)
    if tagged and parse(tagged) != parse(built):
        out.append(f"{image} would hold OpenClaw {built}, not the {tagged} its tag names")
    if floor[0] and parse(built) < parse(floor[0]):
        out.append(f"{image} would hold OpenClaw {built}, older than the {floor[0]} the state was written by "
                   f"({floor[1]}); that OpenClaw refuses the state")
    return out


class Context:
    """This installation's paths and the docker calls, gathered once (tests replace the pieces)."""

    def __init__(self, docker=_docker, settings: dict[str, str] | None = None, root: str = ROOT):
        self.docker = docker
        if settings is None:
            mod = _settings()
            settings = dict(mod.load())
            settings["_home"] = mod.openclaw_home(root)
        self.settings = settings
        self.home = settings.get("_home") or _settings().openclaw_home(root)
        self.project = os.environ.get("COMPOSE_PROJECT_NAME") or settings.get("COMPOSE_PROJECT_NAME", "")

    def state(self) -> dict[str, str]:
        return state_versions(self.home, selfadmin_dirs(self.settings))

    def floor(self, with_running: bool = True) -> tuple[str, str]:
        versions = self.state()
        if with_running:
            running = image_version(running_image(self.project, self.docker), self.docker)
            if running:
                versions["the running gateway"] = running
        return highest(versions)


def own_image() -> str:
    """The gateway's image name when nothing names another (stack/compose.yml's default)."""
    return f"{os.environ.get('IMAGE_PREFIX') or 'mybot'}/openclaw:{os.environ.get('IMAGE_TAG') or 'latest'}"


def verify(ctx: Context, image: str, old_id: str) -> list[str]:
    """After a build: what is wrong with the image now under IMAGE (nothing when it did not change). When something
    is, the old image goes back under the name (or the name is removed, when there was none) before returning."""
    new_id = image_id(image, ctx.docker)
    if not new_id or new_id == old_id:
        return []
    found = []
    if old_id and image != own_image():
        found.append(f"{image} is named by OPENCLAW_IMAGE, so it is built by the OpenClaw update (docs/UPDATES.md), "
                     "never by a stack build")
    raw = raw_label(new_id, ctx.docker)
    found += label_problems(image, raw, inside_version(new_id, ctx.docker))
    found += problems(image, raw if parse(raw) else "", ctx.floor())
    if found:
        if old_id:
            ctx.docker(["tag", old_id, image])
        else:
            ctx.docker(["image", "rm", image])
    return found


def record(home: str, version: str, image: str, by: str) -> None:
    if not parse(version):
        raise ValueError(f"not a version: {version!r}")
    path = os.path.join(home, RECORD)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": version, "image": image, "by": by, "at": int(time.time())}, f, indent=1)
    os.replace(tmp, path)


def doctor(ctx: Context) -> tuple[bool, str, str]:
    """(ok, line, what to do) for `./install doctor`: the running gateway's OpenClaw against the state's."""
    image = running_image(ctx.project, ctx.docker)
    running = image_version(image, ctx.docker)
    floor = ctx.floor(with_running=False)
    if not image:
        return True, "OpenClaw version: the gateway is not running", ""
    if not running:
        # a running gateway said "not running, or ..." on every fresh install: its image has no version label
        return True, "OpenClaw version: the gateway's image does not say which it is", ""
    if floor[0] and parse(running) < parse(floor[0]):
        return (False, f"OpenClaw version: the gateway runs {running}, older than the {floor[0]} the state was written "
                       f"by ({floor[1]})",
                "put the newer image back under the gateway's name (docker image ls | grep openclaw), then "
                "scripts/stack up -d openclaw-gateway")
    return True, f"OpenClaw version: {running}" + (f" (state written by {floor[0]})" if floor[0] else ""), ""


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "snapshot":
        try:
            svc = (json.load(sys.stdin).get("services") or {}).get(SERVICE) or {}
        except ValueError:
            return 0
        if svc.get("build") and svc.get("image"):
            print(svc["image"], image_id(svc["image"]) or "-")
        return 0
    if cmd == "verify" and len(argv) == 3:
        found = verify(Context(), argv[1], "" if argv[2] == "-" else argv[2])
        for line in found:
            print(f"openclaw: refused: {line}", file=sys.stderr)
        if found:
            print("openclaw: the gateway keeps the image it had", file=sys.stderr)
        return 1 if found else 0
    if cmd == "check" and len(argv) == 2:
        ctx = Context()
        found = problems(argv[1], image_version(argv[1]), ctx.floor())
        for line in found:
            print(f"openclaw: refused: {line}", file=sys.stderr)
        return 1 if found else 0
    if cmd == "inside" and len(argv) == 2:
        version = inside_version(argv[1])
        if not version:
            print(f"openclaw: {argv[1]}: the OpenClaw inside it cannot be read (/app/package.json)", file=sys.stderr)
            return 1
        print(version)
        return 0
    if cmd == "label" and len(argv) == 2:
        raw = raw_label(argv[1])
        found = label_problems(argv[1], raw, inside_version(argv[1]))
        for line in found:
            print(f"openclaw: refused: {line}", file=sys.stderr)
        if not found:
            print(f"{argv[1]}: {LABEL}={raw}")
        return 1 if found else 0
    if cmd == "label-pushed" and len(argv) == 3:
        token, user = os.environ.get("REGISTRY_TOKEN", ""), os.environ.get("REGISTRY_USER", "")
        labels = pushed_labels(argv[1], (lambda ref: registry_images(ref, user, token)) if token else _imagetools)
        found = [] if labels else [f"{argv[1]}: no image config could be read from the registry"]
        for platform, raw in sorted(labels.items()):
            found += label_problems(f"{argv[1]} {platform}".strip(), raw, argv[2])
        for line in found:
            print(f"openclaw: refused: {line}", file=sys.stderr)
        if not found:
            print(f"{argv[1]}: {LABEL}={argv[2]} on {', '.join(sorted(labels))}")
        return 1 if found else 0
    if cmd == "doctor":
        ok, line, fix = doctor(Context())
        print(line + (f"\n  -> {fix}" if fix else ""))
        return 0 if ok else 1
    if cmd == "record" and len(argv) == 3:
        ctx = Context()
        record(ctx.home, argv[1], argv[2], "openclaw-update")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
