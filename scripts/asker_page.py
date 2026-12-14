#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The asker page's hash pins (the circles design, §9.1: a static, hash-pinned page).

stack/public/asker/index.html is written from index.html.in with each script's and the style's sha-256 as its
`integrity`, so the browser refuses a changed file. SHA256SUMS beside it lists every file the edge serves, which the
tests and an operator can check against the served copy.

  scripts/asker_page.py           write index.html and SHA256SUMS
  scripts/asker_page.py --check   exit 1 when either is out of date
"""
import base64
import hashlib
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "stack", "public", "asker")
PINNED = ("style.css", "lib.js", "words.js", "app.js")
SERVED = ("index.html", "style.css", "lib.js", "words.js", "app.js", "sw.js")


def sri(name: str) -> str:
    with open(os.path.join(PAGE, name), "rb") as f:
        return "sha256-" + base64.b64encode(hashlib.sha256(f.read()).digest()).decode()


def render() -> dict[str, bytes]:
    with open(os.path.join(PAGE, "index.html.in"), encoding="utf-8") as f:
        html = f.read()
    for name in PINNED:
        html = html.replace(f'integrity="@{name}@"', f'integrity="{sri(name)}"')
    if re.search(r"@[a-z.]+@", html):
        raise SystemExit("asker_page: a pin in index.html.in names no pinned file")
    out = {"index.html": html.encode()}
    sums = []
    for name in SERVED:
        data = out.get(name)
        if data is None:
            with open(os.path.join(PAGE, name), "rb") as f:
                data = f.read()
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
    out["SHA256SUMS"] = "".join(sums).encode()
    return out


def main(argv: list[str]) -> int:
    want = render()
    stale = []
    for name, data in want.items():
        path = os.path.join(PAGE, name)
        try:
            with open(path, "rb") as f:
                same = f.read() == data
        except FileNotFoundError:
            same = False
        if not same:
            stale.append(name)
            if "--check" not in argv:
                with open(path, "wb") as f:
                    f.write(data)
    if stale and "--check" in argv:
        print(f"asker_page: out of date: {', '.join(stale)} (run scripts/asker_page.py)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
