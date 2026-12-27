#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Copy a release's images to the one public package: an upstream build's before it is published (release-draft.yml),
a selected one's before it becomes latest (promote.yml)."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.request

import images_lock

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "ghcr.io/jagajaga/suslik"
STABLE = "jagajaga/suslik-stable"


def version(tag):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError(f"invalid release tag {tag!r}")
    return tuple(map(int, tag[1:].split(".")))


def anonymous_digest(ref):
    """Fetch the manifest bytes using only a public pull token, independent of the runner's credentials."""
    with urllib.request.urlopen(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{STABLE}:pull",
                                timeout=60) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(f"https://ghcr.io/v2/{STABLE}/manifests/{ref}", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json",
    })
    with urllib.request.urlopen(request, timeout=60) as response:
        return "sha256:" + hashlib.sha256(response.read()).hexdigest()


def promote(tag, latest, assets):
    if version(tag) <= version(latest):
        raise ValueError(f"{tag} must be newer than {latest}")
    data = (assets / "images.lock").read_bytes()
    checksums = (assets / "SHA256SUMS").read_text().splitlines()
    if [line for line in checksums if line.endswith(" images.lock")] != [
            hashlib.sha256(data).hexdigest() + "  images.lock"]:
        raise ValueError("missing, ambiguous or incorrect images.lock checksum")
    lock = images_lock.check(data.decode(), str(ROOT))
    if lock.prefix != SOURCE:
        raise ValueError(f"expected images from {SOURCE}")

    for name, digest in lock.images.items():
        public_tag = f"{name}-{tag}"
        destination = f"ghcr.io/{STABLE}:{public_tag}"
        print(f"Publishing {destination} at {digest}", flush=True)
        # One source index per invocation preserves both platforms and the original index bytes.
        subprocess.run(["docker", "buildx", "imagetools", "create", "--prefer-index=false",
                        "--tag", destination, lock.ref(name)], check=True)
        for ref in (public_tag, digest):
            if anonymous_digest(ref) != digest:
                raise ValueError(f"anonymous pull of {ref} differs from {digest}")


if __name__ == "__main__":
    promote(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
