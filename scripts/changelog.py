#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Release notes from conventional commit subjects (.github/workflows/release.yml).

    changelog.py TAG [--repo OWNER/NAME] [--previous TAG]

Prints Markdown: the commits between the previous release tag and TAG, grouped by their
`type(scope): subject` type, then where the install guide for that tag is. The previous tag
is the nearest earlier `v*` tag reachable from TAG; for the first release, every commit up to
TAG. Subjects only: bodies stay in git. Stdlib only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys

SECTIONS = [("feat", "New"), ("fix", "Fixed"), ("perf", "Faster"), ("docs", "Documentation"),
            ("refactor", "Internal"), ("test", "Internal"), ("ci", "Internal"), ("chore", "Internal")]
SUBJECT = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?: (?P<text>.+)$")
REVERT = re.compile(r'^Revert "(.+)"$')


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def previous_tag(tag: str) -> str:
    try:
        return git("describe", "--tags", "--abbrev=0", "--match", "v*", f"{tag}^")
    except subprocess.CalledProcessError:
        return ""


def group(subjects: list[str]) -> dict[str, list[str]]:
    """{heading: [line]} in the order of SECTIONS; anything unparseable goes under Other."""
    titles = dict(SECTIONS)
    out: dict[str, list[str]] = {}
    for subject in subjects:
        m = SUBJECT.match(subject)
        if REVERT.match(subject):
            heading, line = "Reverted", REVERT.match(subject).group(1)
        elif m and m.group("type") in titles:
            heading = "Breaking" if m.group("breaking") else titles[m.group("type")]
            line = (f"**{m.group('scope')}:** " if m.group("scope") else "") + m.group("text")
        else:
            heading, line = "Other", subject
        out.setdefault(heading, []).append(line)
    order = ["Breaking"] + list(dict.fromkeys(t for _, t in SECTIONS)) + ["Reverted", "Other"]
    return {h: out[h] for h in order if h in out}


def render(tag: str, previous: str, subjects: list[str], repo: str) -> str:
    lines = []
    for heading, items in group(subjects).items():
        lines += [f"### {heading}", ""] + [f"- {i}" for i in items] + [""]
    if not subjects:
        lines += ["No changes since the previous release.", ""]
    base = f"https://github.com/{repo}" if repo else ""
    lines += ["### Install", "",
              f"Follow the install guide for this release: {base}/blob/{tag}/docs/INSTALL.md" if base
              else "Follow docs/INSTALL.md of this release.", ""]
    if base and previous:
        lines += [f"Full list of changes: {base}/compare/{previous}...{tag}", ""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tag")
    ap.add_argument("--repo", default="")
    ap.add_argument("--previous", default=None)
    args = ap.parse_args(argv)
    previous = previous_tag(args.tag) if args.previous is None else args.previous
    rng = f"{previous}..{args.tag}" if previous else args.tag
    subjects = [s for s in git("log", "--no-merges", "--format=%s", rng).splitlines() if s]
    print(render(args.tag, previous, subjects, args.repo))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
