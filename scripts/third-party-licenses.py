#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""THIRD_PARTY_LICENSES.md: every third-party component this tree pins, with its licence.

The dependency set is read from the files that pin it — never kept twice:

    Python packages   the hashed lock files (*requirements*.txt) and `pip install NAME`
                      lines in the Dockerfiles
    Go modules        telegram-backup/tools/*/go.mod (the build list of the two helpers)
    images, programs  scripts/pins.py (images by tag and digest, downloads by checksum)
    Debian packages   `apt-get install` lines in the Dockerfiles

What is NOT derived is the licence of each name: that is the table below, checked by hand
against each upstream (PyPI metadata, the module's LICENSE file, the image's source). A new
dependency therefore fails the check until somebody looks its licence up and adds a row.

    third-party-licenses.py            write THIRD_PARTY_LICENSES.md
    third-party-licenses.py --check    exit 1 when a dependency has no row, or the file is stale
                                       (tests/test_third_party_licenses.py runs this)

Stdlib only.
"""
from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import pins  # noqa: E402

OUT = "THIRD_PARTY_LICENSES.md"
GO_TOOLS = ("telegram-backup/tools/getmedia", "telegram-backup/tools/getcontacts")
DEV_LOCKS = ("requirements-dev.txt", "requirements-reuse.txt")

# ── licences, looked up by hand (SPDX identifiers) ───────────────────────────────────────
PYPI = {
    "annotated-doc": "MIT", "annotated-types": "MIT", "anthropic": "MIT", "anyascii": "ISC", "anyio": "MIT", "attrs": "MIT",
    "babel": "BSD-3-Clause",
    "bleach": "Apache-2.0", "boolean-py": "BSD-2-Clause", "blessed": "MIT", "certifi": "MPL-2.0", "cffi": "MIT-0",
    "charset-normalizer": "MIT", "click": "BSD-3-Clause", "curl-cffi": "MIT", "cryptography": "Apache-2.0 OR BSD-3-Clause",
    "editor": "MIT", "fastapi": "MIT", "garminconnect": "MIT", "gpsoauth": "MIT", "h11": "MIT", "httpcore": "BSD-3-Clause",
    "httptools": "MIT", "httpx": "BSD-3-Clause", "httpx-sse": "MIT", "idna": "BSD-3-Clause",
    "iniconfig": "MIT", "inquirer": "MIT", "javaobj-py3": "Apache-2.0", "jinja2": "BSD-3-Clause",
    "jinxed": "MPL-2.0", "kernels": "Apache-2.0", "license-expression": "Apache-2.0", "jsonschema": "MIT", "jsonschema-specifications": "MIT",
    "markdown-it-py": "MIT", "markupsafe": "BSD-3-Clause", "mcp": "MIT", "mdurl": "MIT",
    "neo4j": "Apache-2.0 AND Python-2.0", "numpy": "BSD-3-Clause", "onnxruntime": "MIT", "opentelemetry-api": "Apache-2.0", "packaging": "Apache-2.0 OR BSD-2-Clause", "pexpect": "ISC",
    "pluggy": "MIT", "protobuf": "BSD-3-Clause", "ptyprocess": "ISC", "pycparser": "BSD-3-Clause",
    "pycryptodome": "BSD-2-Clause AND Unlicense", "pycryptodomex": "BSD-2-Clause AND Unlicense",
    "pydantic": "MIT", "pydantic-core": "MIT", "pydantic-settings": "MIT", "pygments": "BSD-2-Clause",
    "pyjwt": "MIT", "pytest": "MIT", "python-debian": "GPL-2.0-or-later", "python-dotenv": "BSD-3-Clause",
    "python-magic": "MIT", "python-multipart": "Apache-2.0",
    "pytz": "MIT", "pyyaml": "MIT", "readchar": "MIT", "referencing": "MIT", "requests": "Apache-2.0",
    "reuse": "Apache-2.0 AND CC0-1.0 AND CC-BY-SA-4.0 AND GPL-3.0-or-later", "rich": "MIT", "rpds-py": "MIT", "ruff": "MIT", "tree-sitter": "MIT", "tree-sitter-javascript": "MIT", "runs": "MIT", "sherpa-onnx": "Apache-2.0", "sse-starlette": "BSD-3-Clause",
    "starlette": "BSD-3-Clause", "timezonefinder": "MIT", "tomlkit": "MIT", "tqdm": "MPL-2.0 AND MIT", "typing-extensions": "PSF-2.0",
    "typing-inspection": "MIT", "ua-generator": "Apache-2.0", "urllib3": "MIT", "uvicorn": "BSD-3-Clause", "uvloop": "MIT OR Apache-2.0",
    "wa-crypt-tools": "GPL-3.0-or-later", "wabdd": "Apache-2.0", "watchfiles": "MIT", "wcwidth": "MIT",
    "weasyprint": "BSD-3-Clause",
    "webencodings": "BSD-3-Clause", "websockets": "BSD-3-Clause", "whatsapp-chat-exporter": "MIT",
    "xmod": "MIT",
    "pycolmap": "BSD-3-Clause",
    # documents and images in the gateway
    "defusedxml": "PSF-2.0", "et-xmlfile": "MIT", "flatbuffers": "Apache-2.0", "lxml": "BSD-3-Clause",
    "openpyxl": "MIT", "pillow": "MIT-CMU", "python-docx": "MIT", "reportlab": "BSD-3-Clause",
    # the Camoucat example module's captcha solver, which the owner builds on their own machine
    "av": "BSD-3-Clause", "captchakraken": "LGPL-3.0-only", "cursory": "LGPL-3.0-or-later",
    "myuri": "LGPL-3.0-or-later", "pysocks": "BSD-3-Clause",
    # the local embedder (embedder/requirements.txt)
    "cloudpickle": "BSD-3-Clause", "filelock": "MIT", "fsspec": "BSD-3-Clause", "hf-xet": "Apache-2.0",
    "httpcore2": "BSD-3-Clause", "httpx2": "BSD-3-Clause", "huggingface-hub": "Apache-2.0",
    "joblib": "BSD-3-Clause", "mpmath": "BSD-3-Clause", "narwhals": "MIT", "networkx": "BSD-3-Clause",
    "regex": "Apache-2.0 AND CNRI-Python", "safetensors": "Apache-2.0", "scikit-learn": "BSD-3-Clause",
    "scipy": "BSD-3-Clause", "sentence-transformers": "Apache-2.0", "setuptools": "MIT",
    "shellingham": "ISC", "sympy": "BSD-3-Clause", "threadpoolctl": "BSD-3-Clause",
    "tokenizers": "Apache-2.0",
    "torch": "BSD-3-Clause AND Apache-2.0 AND MIT AND BSD-2-Clause AND BSL-1.0 AND ISC AND Zlib",
    "transformers": "Apache-2.0", "truststore": "MIT", "typer": "MIT",
}
GO = {
    "github.com/andybalholm/brotli": "MIT", "github.com/cenkalti/backoff/v4": "MIT", "github.com/cespare/xxhash/v2": "MIT",
    "github.com/coder/websocket": "ISC", "github.com/dlclark/regexp2": "MIT", "github.com/fatih/color": "MIT",
    "github.com/ghodss/yaml": "MIT AND BSD-3-Clause", "github.com/go-faster/errors": "BSD-3-Clause",
    "github.com/go-faster/jx": "MIT", "github.com/go-faster/xor": "BSD-3-Clause",
    "github.com/go-faster/yaml": "Apache-2.0 AND MIT", "github.com/google/uuid": "BSD-3-Clause",
    "github.com/gotd/ige": "MIT", "github.com/gotd/log": "Apache-2.0", "github.com/gotd/neo": "BSD-3-Clause", "github.com/gotd/td": "MIT",
    "github.com/klauspost/compress": "Apache-2.0 AND BSD-3-Clause AND MIT", "github.com/kr/pretty": "MIT",
    "github.com/mattn/go-colorable": "MIT", "github.com/mattn/go-isatty": "MIT",
    "github.com/ogen-go/ogen": "Apache-2.0", "github.com/refraction-networking/utls": "BSD-3-Clause",
    "github.com/segmentio/asm": "MIT",
    "github.com/shopspring/decimal": "MIT", "github.com/yuin/goldmark": "MIT", "go.etcd.io/bbolt": "MIT",
    "go.opentelemetry.io/otel": "Apache-2.0", "go.opentelemetry.io/otel/metric": "Apache-2.0",
    "go.opentelemetry.io/otel/trace": "Apache-2.0", "go.uber.org/atomic": "MIT",
    "go.uber.org/multierr": "MIT", "go.uber.org/zap": "MIT", "golang.org/x/crypto": "BSD-3-Clause",
    "golang.org/x/exp": "BSD-3-Clause", "golang.org/x/mod": "BSD-3-Clause", "golang.org/x/net": "BSD-3-Clause",
    "golang.org/x/sync": "BSD-3-Clause", "golang.org/x/sys": "BSD-3-Clause", "golang.org/x/text": "BSD-3-Clause",
    "golang.org/x/tools": "BSD-3-Clause", "gopkg.in/check.v1": "BSD-2-Clause",
    "gopkg.in/yaml.v2": "Apache-2.0 AND MIT", "rsc.io/qr": "BSD-3-Clause",
}
# Images and downloaded programs: licence, source, how this tree uses it.
PROGRAMS = {
    "ghcr.io/openclaw/openclaw": ("MIT", "https://github.com/openclaw/openclaw", "base of the gateway image"),
    "memgraph/memgraph": ("BUSL-1.1", "https://github.com/memgraph/memgraph",
                          "graph database service (Community), over Bolt; see docs/LICENSING.md"),
    "zepai/knowledge-graph-mcp": ("Apache-2.0", "https://github.com/getzep/graphiti",
                                  "base of the graph service and feeder image (graphiti/memgraph)"),
    "caddy": ("Apache-2.0", "https://github.com/caddyserver/caddy", "web front and internal proxies"),
    "authelia/authelia": ("Apache-2.0", "https://github.com/authelia/authelia", "sign-in service"),
    "coaurora": ("MIT", "https://github.com/jagajaga/coaurora",
                 "the setup page's aurora background, vendored unmodified in `setup/vendor/coaurora/` "
                 "and inlined into the page"),
    "couchdb": ("Apache-2.0", "https://github.com/apache/couchdb", "database of the sync module"),
    "tailscale/tailscale": ("BSD-3-Clause", "https://github.com/tailscale/tailscale", "service; its CLI is copied into the gateway image"),
    "rclone/rclone": ("MIT", "https://github.com/rclone/rclone", "binary copied into images"),
    "restic/restic": ("BSD-2-Clause", "https://github.com/restic/restic", "binary copied into the backup image"),
    "python": ("PSF-2.0", "https://github.com/docker-library/python", "base image (Debian underneath)"),
    "public.ecr.aws/docker/library/python": ("PSF-2.0", "https://github.com/docker-library/python",
                                             "base of the Suslik meetings image (Docker's python image, via AWS ECR Public)"),
    "node": ("MIT", "https://github.com/nodejs/docker-node", "base of the Suslik gateway image (Alpine underneath)"),
    "golang": ("BSD-3-Clause", "https://github.com/golang/go", "build stage only; not in a final image"),
    "docker": ("Apache-2.0", "https://github.com/docker/cli", "CLI and Compose plugin copied into the scheduler image"),
    "denoland/deno": ("MIT", "https://github.com/denoland/deno", "base of the LiveSync bridge image"),
    "rclone": ("MIT", "https://github.com/rclone/rclone", "binary in the telegram-backup image"),
    "tdl": ("AGPL-3.0-only", "https://github.com/iyear/tdl", "separate program run by the telegram backup, built "
            "from its Go module with telegram-backup/tools/tdl/main.go (AGPL-3.0, its own Telegram application); "
            "not linked into the rest of this project's code"),
    "voyage": ("Apache-2.0", "https://huggingface.co/MongoDB/voyage-4-nano",
               "model weights (MongoDB/voyage-4-nano) fetched at a pinned revision into the local embedder image"),
    "bridge": ("none declared", "https://github.com/vrtmrz/livesync-bridge",
               "cloned and patched when the sync module's image is built; see docs/modules/sync.md"),
}
# Programs the OWNER installs on the host for an optional module (scripts/logins install-cli
# downloads them from their publisher and checks the published SHA-256). Nothing here pins,
# ships or links them; this project runs them as separate programs.
OWNER_INSTALLED = {
    "pass-cli": ("GPL-3.0", "https://github.com/protonpass/pass-cli",
                 "Proton Pass CLI, run by the host for module logins (LOGINS_PROVIDER=protonpass)"),
}
DEBIAN = {
    "7zip": "LGPL-2.1-or-later AND BSD-3-Clause (unRAR restriction)", "bash": "GPL-3.0-or-later",
    "ca-certificates": "MPL-2.0 AND GPL-2.0-or-later", "chromium": "BSD-3-Clause and others",
    "curl": "curl", "ffmpeg": "GPL-2.0-or-later AND LGPL-2.1-or-later", "file": "BSD-2-Clause",
    "fonts-dejavu-core": "Bitstream-Vera (DejaVu changes: public domain)", "fonts-liberation": "OFL-1.1",
    "fonts-noto-core": "OFL-1.1", "git": "GPL-2.0-only", "libharfbuzz-subset0": "MIT",
    "libpango-1.0-0": "LGPL-2.0-or-later", "libpangoft2-1.0-0": "LGPL-2.0-or-later",
    "jq": "MIT", "perl": "GPL-1.0-or-later OR Artistic-1.0-Perl", "python3": "PSF-2.0", "python3-pip": "MIT",
    "python3-venv": "PSF-2.0",
    "publicsuffix": "MPL-2.0",
    "rsync": "GPL-3.0-or-later", "tzdata": "public domain", "unzip": "Info-ZIP",
    "util-linux": "GPL-2.0-or-later and others", "zstd": "BSD-3-Clause OR GPL-2.0-only",
}


# ── the dependency set ───────────────────────────────────────────────────────────────────
def _read(root: str, rel: str) -> str:
    with open(os.path.join(root, rel), encoding="utf-8") as f:
        return f.read()


def _tracked(root: str) -> list[str]:
    """The files of the public tree (what scripts/publish-export.sh keeps)."""
    import spdx
    return spdx.public_paths(root)


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def python_packages(root: str) -> dict[str, dict]:
    """name -> {versions: {...}, where: {...}} from the lock files and the Dockerfiles."""
    out: dict[str, dict] = {}
    for rel in _tracked(root):
        base = os.path.basename(rel)
        if re.fullmatch(r"requirements[\w.-]*\.txt", base):
            for m in re.finditer(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", _read(root, rel), re.M):
                e = out.setdefault(norm(m.group(1)), {"versions": set(), "where": set()})
                e["versions"].add(m.group(2))
                e["where"].add("development" if rel in DEV_LOCKS else os.path.dirname(rel) or ".")
        elif base.startswith("Dockerfile"):
            for m in re.finditer(r"pip install\s+((?:\\\n|[^\n\\&])*)", _read(root, rel)):
                for arg in m.group(1).split():
                    arg = arg.strip("'\"")
                    if arg.startswith("-") or not re.match(r"[A-Za-z]", arg) or arg.endswith(".txt"):
                        continue
                    name = re.split(r"[<>=!~\[]", arg, 1)[0]
                    e = out.setdefault(norm(name), {"versions": set(), "where": set()})
                    e["versions"].add(arg[len(name):] or "unpinned")
                    e["where"].add(os.path.dirname(rel) or ".")
    return out


def go_modules(root: str) -> dict[str, set]:
    out: dict[str, set] = {}
    for tool in GO_TOOLS:
        text = _read(root, f"{tool}/go.mod")
        for m in re.finditer(r"^\s*(?:require\s+)?([a-z0-9.-]+\.[a-z]+/\S+) (v\S+)", text, re.M):
            out.setdefault(m.group(1), set()).add(m.group(2))
    return out


def programs(root: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in pins.image_pins(root):
        if p["file"].startswith(pins.NOT_OURS):     # an owner module's example: his to build, never shipped by us
            continue
        e = out.setdefault(p["name"], {"versions": set(), "kind": "image"})
        e["versions"].add(p["tag"])
    for d in pins.downloads(root):
        e = out.setdefault(d["name"], {"versions": set(), "kind": "download"})
        e["versions"].add(d["version"][:12] if "commit" in d["sums"] else d["version"])
    # tdl, built from its Go module at the version telegram-backup/tools/tdl/go.mod requires
    m = re.search(r"^\s*github\.com/iyear/tdl (v\S+)", _read(root, "telegram-backup/tools/tdl/go.mod"), re.M)
    if m:
        out.setdefault("tdl", {"versions": set(), "kind": "download"})["versions"].add(m.group(1).lstrip("v"))
    # Code vendored into the tree: setup/vendor/<name>/VERSION is "<version> <commit>" then file sums.
    vendor = os.path.join(root, "setup", "vendor")
    for name in sorted(os.listdir(vendor)) if os.path.isdir(vendor) else []:
        head = _read(root, f"setup/vendor/{name}/VERSION").split("\n", 1)[0].split()
        e = out.setdefault(name, {"versions": set(), "kind": "vendored"})
        e["versions"].add(f"{head[0]} ({head[1][:12]})")
    return out


def debian_packages(root: str) -> dict[str, set]:
    out: dict[str, set] = {}
    for rel in _tracked(root):
        if not os.path.basename(rel).startswith("Dockerfile"):
            continue
        for m in re.finditer(r"apt-get install((?:\\\n|[^\n&\\])*)", _read(root, rel)):
            for word in m.group(1).replace("\\\n", " ").split():
                if not word.startswith("-") and re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", word):
                    out.setdefault(word, set()).add(os.path.dirname(rel))
    return out


def unknown(root: str = ROOT) -> list[str]:
    """Dependencies that have no licence row yet."""
    miss = [f"python package {n}" for n in python_packages(root) if n not in PYPI]
    miss += [f"go module {n}" for n in go_modules(root) if n not in GO]
    miss += [f"image or program {n}" for n in programs(root) if n not in PROGRAMS]
    miss += [f"debian package {n}" for n in debian_packages(root) if n not in DEBIAN]
    return sorted(miss)


# ── the document ─────────────────────────────────────────────────────────────────────────
COPYLEFT = re.compile(r"\bA?GPL|LGPL|MPL|BUSL|none declared")


def _v(versions) -> str:
    return ", ".join(sorted(versions))


def render(root: str = ROOT) -> str:
    py, go, prog, deb = python_packages(root), go_modules(root), programs(root), debian_packages(root)
    lines = [
        "# Third-party software",
        "",
        "<!-- Generated by scripts/third-party-licenses.py from the lock files, go.mod, scripts/pins.py",
        "     and the Dockerfiles. Do not edit by hand: change the table in that script and run it. -->",
        "",
        "This repository contains this project's own code (AGPL-3.0-only, [LICENSE](LICENSE); a",
        "commercial licence is available, [COMMERCIAL.md](COMMERCIAL.md)). The installer and the",
        "image builds download the components below; none of them is copied into this repository.",
        "Each keeps its own licence, and no licence from this project's copyright holder covers it.",
        "Licences are given as SPDX identifiers as each upstream declares them; the full texts and",
        "copyright notices are part of each component (the package's metadata, the module's",
        "`LICENSE`, the image's source) and travel with it into every image that contains it.",
        "",
        "## Required notices",
        "",
        "- **MIT, BSD, ISC, PSF, MIT-0, Unlicense**: keep the copyright and licence notice. The",
        "  packages, modules and binaries carry their own; an image built from this tree keeps them.",
        "- **Apache-2.0**: keep the `LICENSE` and any `NOTICE` file, and state changes. Two packages",
        "  are changed when the WhatsApp importer's image is built: `wabdd` (Apache-2.0, by",
        "  `whatsapp-importer/patch_wabdd.py`: the GCM tag of `.mcrypt1` files is verified instead of",
        "  decrypted as data) and `whatsapp-chat-exporter` (MIT, by `patch_vcard.py`: contact cards).",
        "- **MPL-2.0** (`certifi`, `jinxed`, `tqdm`, `ca-certificates`): used unmodified; their",
        "  source is where the version below is published.",
        "- **GPL, AGPL** (`tdl`, `wa-crypt-tools`, Debian programs): whoever distributes them",
        "  — an image that contains them, for instance — must offer their source. This project",
        "  only downloads them from their publishers; the sources are at the URLs below. `tdl` is",
        "  built from its published Go module with a small `main` of this project (AGPL-3.0,",
        "  `telegram-backup/tools/tdl`), and run as a separate program. `wa-crypt-tools`",
        "  is a dependency of `wabdd`, which the WhatsApp importer imports: in the importer's",
        "  container they run as one program, which the GPL allows under this project's AGPL.",
        "- **Programs you install yourself** (`pass-cli`, GPL-3.0, for module `logins`): not",
        "  shipped, pinned or linked; the host runs them as separate programs. Listed below.",
        "- **Business Source License 1.1** (Memgraph Community, the graph database): source-available,",
        "  not open source. Its grant allows production use for your own internal purposes only, not",
        "  distributing it or offering it to third parties as a service; each version becomes",
        "  Apache-2.0 four years after release. Pulled from its publisher, never modified; see",
        "  docs/LICENSING.md.",
        "- **No licence** (`livesync-bridge`): see docs/modules/sync.md before enabling `sync`.",
        "",
        "## Images and programs",
        "",
        "| Component | Version | Licence | Use | Source |",
        "|---|---|---|---|---|",
    ]
    for name in sorted(prog):
        lic, src, use = PROGRAMS.get(name, ("?", "", ""))
        lines.append(f"| `{name}` | {_v(prog[name]['versions'])} | {lic} | {use} | {src} |")
    lines += ["", "## Programs the owner installs", "",
              "Downloaded on the owner's request (`scripts/logins install-cli`) from their publisher, checked",
              "against the publisher's SHA-256, and run by the host as separate programs.", "",
              "| Program | Licence | Use | Source |", "|---|---|---|---|"]
    for name in sorted(OWNER_INSTALLED):
        lic, src, use = OWNER_INSTALLED[name]
        lines.append(f"| `{name}` | {lic} | {use} | {src} |")
    lines += ["", "## Debian packages added by the Dockerfiles", "",
              "Installed from the base image's Debian release, unmodified; each image's",
              "`/usr/share/doc/<package>/copyright` holds the full terms.", "",
              "| Package | Licence (main) | Images |", "|---|---|---|"]
    for name in sorted(deb):
        lines.append(f"| `{name}` | {DEBIAN.get(name, '?')} | {', '.join(sorted(deb[name]))} |")
    lines += ["", "## Python packages", "",
              "From the hashed lock files; `development` is the test and lint tooling, which no image contains.", "",
              "| Package | Version | Licence | Where |", "|---|---|---|---|"]
    for name in sorted(py):
        lines.append(f"| `{name}` | {_v(py[name]['versions'])} | {PYPI.get(name, '?')} | {', '.join(sorted(py[name]['where']))} |")
    lines += ["", "## Go modules", "",
              "The build list of the Telegram backup's helpers (`telegram-backup/tools`), both of which",
              "use the same modules. Not every module of the list is linked into a binary; all are listed.", "",
              "| Module | Version | Licence |", "|---|---|---|"]
    for name in sorted(go):
        lines.append(f"| `{name}` | {_v(go[name])} | {GO.get(name, '?')} |")
    copyleft = sorted({f"`{n}`" for n, (lic, _, _) in PROGRAMS.items() if n in prog and COPYLEFT.search(lic)}
                      | {f"`{n}`" for n in py if COPYLEFT.search(PYPI.get(n, "")) and "GPL" in PYPI.get(n, "")})
    lines += ["", f"Copyleft, source-available or unlicensed, in summary: {', '.join(copyleft)}.", ""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    miss = unknown()
    if miss:
        print("third-party-licenses: no licence row for:\n  " + "\n  ".join(miss)
              + "\nLook each up upstream and add it to the table in scripts/third-party-licenses.py.")
        return 1
    text = render()
    path = os.path.join(ROOT, OUT)
    if "--check" in argv:
        current = open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
        if current != text:
            print(f"third-party-licenses: {OUT} is out of date: run scripts/third-party-licenses.py")
            return 1
        print(f"third-party-licenses: {OUT} is up to date")
        return 0
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"third-party-licenses: wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
