#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# REUSE-IgnoreStart  (this file writes about the SPDX lines it checks; the linter must not read them)
"""Copyright and licence of the public tree, the REUSE way (https://reuse.software).

REUSE.toml states once, for every file, who holds the copyright and under which licence it
is; the licence texts are in LICENSES/. On top of that each of this project's own source
files says its licence in one comment line, `SPDX-License-Identifier: AGPL-3.0-only`, so a
file copied out of the tree still says what it is. No file names a person: the copyright
line lives in REUSE.toml only.

    spdx.py check          exit 1 when a source file of the public tree lacks the line, or the
                           REUSE metadata is inconsistent (what tests/test_reuse.py runs)
    spdx.py add            add the line where it is missing (idempotent)
    spdx.py list           the files that must carry the line

`make reuse` runs the real `reuse lint` on the exported tree. Stdlib only.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LICENCE = "AGPL-3.0-only"
LINE = f"SPDX-License-Identifier: {LICENCE}"
# Where the line has to be found: in the first lines, as an ordinary comment.
HEAD_LINES = 12
SHELL_SHEBANG = re.compile(r"^#!.*[/ ](?:ba|da)?sh(?:\s|$)")
PY_SHEBANG = re.compile(r"^#!.*python")
# Not this project's text, or not a source file: these take their licence from REUSE.toml's
# own entries (upstream code, a patch over upstream code, generated files).
NOT_OURS = ("stack/sync/bridge/bridge.patch", "setup/vendor/coaurora/")  # a trailing / is a directory


def comment_for(path: str, first_line: str) -> str | None:
    """The comment prefix a file takes, or None when it is not a source file we mark."""
    name = os.path.basename(path)
    if any(path == n or (n.endswith("/") and path.startswith(n)) for n in NOT_OURS):
        return None
    if name.endswith((".py", ".sh")) or name in ("Makefile", "Dockerfile") or name.startswith("Dockerfile."):
        return "#"
    if name.endswith((".go", ".js", ".mjs", ".ts")):
        return "//"
    if "." not in name and (SHELL_SHEBANG.match(first_line) or PY_SHEBANG.match(first_line)):
        return "#"
    return None


def public_paths(root: str = ROOT) -> list[str]:
    """The tracked files that the export keeps (config/publish-exclude.txt)."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True).stdout
    rules = [l.strip() for l in open(os.path.join(root, "config", "publish-exclude.txt"), encoding="utf-8")
             if l.strip() and not l.startswith("#")]
    hit = lambda p, r: p == r or (r.endswith("/") and p.startswith(r))  # noqa: E731
    return [p for p in out.split("\0") if p and (any(hit(p, r[1:]) for r in rules if r[0] == "+")
                                                 or not any(hit(p, r[1:]) for r in rules if r[0] == "-"))]


def _read(root: str, path: str) -> str | None:
    full = os.path.join(root, path)
    if os.path.islink(full) or not os.path.isfile(full):
        return None
    try:
        with open(full, encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError:
        return None


def marked_files(root: str = ROOT, paths=None) -> list[tuple[str, str]]:
    """[(path, comment prefix)] of the files that must carry the line. Empty files need none."""
    out = []
    for path in paths if paths is not None else public_paths(root):
        text = _read(root, path)
        if not text:
            continue
        prefix = comment_for(path, text.split("\n", 1)[0])
        if prefix:
            out.append((path, prefix))
    return out


def has_line(text: str) -> bool:
    return any(LINE in l for l in text.splitlines()[:HEAD_LINES])


def with_line(text: str, prefix: str) -> str:
    """`text` with the line added after what has to stay first: a shebang, a Python coding
    line, Dockerfile parser directives."""
    lines = text.split("\n")
    i = 0
    if lines and lines[0].startswith("#!"):
        i = 1
    if prefix == "#" and i < len(lines) and re.match(r"#.*coding[:=]", lines[i]):
        i += 1
    while prefix == "#" and i < len(lines) and re.match(r"#\s*(syntax|escape|check)\s*=", lines[i], re.I):
        i += 1
    new = [f"{prefix} {LINE}"]
    if prefix == "//" and i < len(lines) and lines[i].startswith("// ") and not has_line(text):
        new.append("")         # keep a Go package comment attached to its package clause
    return "\n".join(lines[:i] + new + lines[i:])


def missing(root: str = ROOT, paths=None) -> list[str]:
    return [p for p, _ in marked_files(root, paths) if not has_line(_read(root, p) or "")]


def metadata_problems(root: str = ROOT, paths=None) -> list[str]:
    """REUSE.toml covers the tree with this licence; every licence named anywhere has its text
    in LICENSES/; nobody is named in a file (copyright lines belong in REUSE.toml)."""
    problems = []
    toml = _read(root, "REUSE.toml") or ""
    if not re.search(r'path\s*=\s*"\*\*"', toml) or f'"{LICENCE}"' not in toml:
        problems.append(f'REUSE.toml: no annotation of path "**" with {LICENCE}')
    named = set(re.findall(r'SPDX-License-Identifier\s*=\s*"([^"]+)"', toml))
    for path in paths if paths is not None else public_paths(root):
        text = _read(root, path) or ""
        if path != "REUSE.toml" and not path.startswith("LICENSES/") and path not in ("tests/test_reuse.py", "scripts/spdx.py"):
            if re.search(r"SPDX-FileCopyrightText\s*:", text):
                problems.append(f"{path}: SPDX-FileCopyrightText in a file (copyright lines belong in REUSE.toml)")
            named |= set(re.findall(r"SPDX-License-Identifier:\s*([A-Za-z0-9.+-]+)", text))
    for ident in sorted(named):
        for part in re.split(r"\s+(?:AND|OR|WITH)\s+", ident):
            if not os.path.isfile(os.path.join(root, "LICENSES", f"{part.strip('()')}.txt")):
                problems.append(f"LICENSES/{part.strip('()')}.txt is missing")
    return problems


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "list":
        print("\n".join(p for p, _ in marked_files()))
        return 0
    if cmd == "add":
        n = 0
        for path, prefix in marked_files():
            text = _read(ROOT, path) or ""
            if not has_line(text):
                full = os.path.join(ROOT, path)
                mode = os.stat(full).st_mode
                with open(full, "w", encoding="utf-8") as f:
                    f.write(with_line(text, prefix))
                os.chmod(full, mode)
                n += 1
        print(f"spdx: added the line to {n} file(s)")
        return 0
    if cmd == "check":
        bad = [f"{p}: no '{LINE}' in its first {HEAD_LINES} lines (scripts/spdx.py add)" for p in missing()]
        bad += metadata_problems()
        print("\n".join(bad) if bad else f"spdx: {len(marked_files())} source files carry the line; REUSE.toml consistent")
        return 1 if bad else 0
    print(__doc__.split("\n\n")[2])
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
# REUSE-IgnoreEnd
