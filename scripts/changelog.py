#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Release notes from conventional commit subjects (.github/workflows/release.yml).

    changelog.py TAG [--repo OWNER/NAME] [--previous TAG] [--user]

Prints Markdown: first "What's new", the plain-language change log people read (below), then the
commits between the previous release tag and TAG grouped by their `type(scope): subject` type, then
where the install guide for that tag is. `--user` prints the change log alone. The previous tag is
the nearest earlier `v*` tag reachable from TAG; for the first release, every commit up to TAG.

The change log people read comes from the merged pull requests: each is one squash commit whose
subject is the PR title and whose body is the PR description. feat is New, fix and perf are Fixed,
and Security is a fix whose scope is security, or any PR that names a CVE or says "security" in its
title, or has a `Changelog-Security: <line>` line. Work nobody sees is left out: the types ci, test,
chore, refactor, docs, build and style, and a PR that changes only tests, CI, docs or the landing
site. The line is the title without its type and scope, as a sentence, with the names the project's
documents capitalise capitalised; a
`Changelog: <line>` line in the PR description replaces it, and `Changelog: none` leaves the PR
out. A squash merge writes the PR description into the commit body, which is where this reads it.
A PR merged before that (its commit body holds no line) gets its line from docs/changelog-lines.txt
as the release's tag has it (`#<PR> <line>` or `#<PR> none`), which wins over the commit. A line given
for a docs PR is New; for any other type but feat it is Fixed. update-check.py uses the same rules for
the server's Settings > Updates.

    changelog.py --check-pr EVENT_JSON   CI: warn (never fail) when a pull request's description has no
                                         `Changelog:` line, or only the template's empty one
Stdlib only.
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import subprocess
import sys

SECTIONS = [("feat", "New"), ("fix", "Fixed"), ("perf", "Faster"), ("docs", "Documentation"),
            ("refactor", "Internal"), ("test", "Internal"), ("ci", "Internal"), ("chore", "Internal")]
SUBJECT = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?: (?P<text>.+)$")
REVERT = re.compile(r'^Revert "(.+)"$')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True, cwd=cwd).stdout.strip()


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


USER_SECTIONS = (("new", "New"), ("fixed", "Fixed"), ("security", "Security"))
USER_HIDDEN_TYPES = {"ci", "test", "chore", "refactor", "docs", "build", "style"}
# where only developers look: a PR that changes nothing else is left out (tests, CI, docs, the landing site)
DEVELOPER_PATHS = ("tests/", ".github/", "docs/", "site/", "suslik/test/", "setup/test/")
SECURITY_WORDS = re.compile(r"\b(security|cve-\d{4}-\d+)\b", re.I)
OVERRIDE = re.compile(r"^changelog:[ \t]*(.*)$", re.I | re.M)
SECURITY_OVERRIDE = re.compile(r"^changelog-security:[ \t]*(.+)$", re.I | re.M)
PR_REF = re.compile(r"\s*\(#\d+\)$")
PR_NUMBER = re.compile(r"\(#(\d+)\)$")
LINES_FILE = "docs/changelog-lines.txt"
LINE_ENTRY = re.compile(r"^#(\d+)[ \t]+(\S.*)$")
WORD = re.compile(r"(?<![\w`/.-])([^\W\d_][^\W_]*)(?![\w`/(-])")


def doc_names(root: str = ROOT) -> dict[str, str]:
    """{lower: Written} for the words the project's own documents write capitalised in mid-sentence more often
    than not (Gmail, WhatsApp, Tailscale): the names a lowercase PR title spells in lower case. No list of names:
    the documents are the source (docs/NO_VOCABULARIES.md)."""
    if root in _NAMES:
        return _NAMES[root]
    caps: dict[str, dict[str, int]] = {}
    lower: dict[str, int] = {}
    paths = [os.path.join(root, "README.md")] + sorted(glob.glob(os.path.join(root, "docs", "**", "*.md"), recursive=True))
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                text = re.sub(r"```.*?```|`[^`]*`|\([^)]*\)", " ", f.read(), flags=re.S)
        except OSError:
            continue
        for sentence in re.split(r"(?<=[.!?:])\s+|\n\s*\n|\n[#>*|-]", text):
            for i, m in enumerate(WORD.finditer(sentence)):
                w = m.group(1)
                if i == 0:
                    continue
                if w[0].isupper() and not w.isupper():
                    caps.setdefault(w.lower(), {}).setdefault(w, 0)
                    caps[w.lower()][w] += 1
                elif w.islower():
                    lower[w] = lower.get(w, 0) + 1
    _NAMES[root] = {k: max(v, key=v.get) for k, v in caps.items() if sum(v.values()) >= 3 and sum(v.values()) > 3 * lower.get(k, 0)}
    return _NAMES[root]


_NAMES: dict[str, dict[str, str]] = {}


def _sentence(text: str) -> str:
    names = doc_names()
    words = [names.get(w.lower(), w) if w.isalpha() and w.islower() else w for w in text.strip().rstrip(".").split(" ")]
    out = " ".join(words)
    return (out[:1].upper() + out[1:]) if out else out


def user_entry(subject: str, body: str = "", files: list[str] | None = None) -> tuple[str, str] | None:
    """One merged PR -> ("new" | "fixed" | "security", line), or None when people do not see it."""
    subject = PR_REF.sub("", subject.strip())
    developer_only = bool(files) and all(f.startswith(DEVELOPER_PATHS) for f in files)
    if REVERT.match(subject):
        return None
    m = SUBJECT.match(subject)
    sec = SECURITY_OVERRIDE.search(body or "")
    if sec:
        return "security", _sentence(sec.group(1))
    over = next((o for o in OVERRIDE.finditer(body or "") if o.group(1).strip()), None)   # a blank one is the template's
    if over and over.group(1).strip().strip("`").lower() in ("none", "skip", "-"):
        return None
    kind, scope, text = (m.group("type"), (m.group("scope") or "").lower(), m.group("text")) if m else ("", "", subject)
    security = scope == "security" or bool(SECURITY_WORDS.search(subject))
    if over:
        text = over.group(1).strip().strip("`")
    elif not security and (kind in USER_HIDDEN_TYPES or developer_only or not m):
        return None
    if security:
        section = "security"
    elif kind == "feat":
        section = "new"
    elif kind in ("fix", "perf"):
        section = "fixed"
    elif over:
        section = "new" if kind == "docs" else "fixed"
    else:
        return None
    return section, _sentence(text)


def parse_lines(text: str) -> dict[str, str]:
    """docs/changelog-lines.txt -> {"<PR>": line}; `#` lines without a number and blank lines are comments."""
    out = {}
    for raw in text.splitlines():
        m = LINE_ENTRY.match(raw.strip())
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def lines_at(ref: str, cwd: str | None = None) -> dict[str, str]:
    """The change-log lines as `ref` has them ({} when it has no such file)."""
    r = subprocess.run(["git", "show", f"{ref}:{LINES_FILE}"], cwd=cwd, capture_output=True, text=True)
    return parse_lines(r.stdout) if r.returncode == 0 else {}


def user_changes(commits: list[tuple], lines: dict[str, str] | None = None) -> dict[str, list[str]]:
    """[(subject, body[, files])] -> {"new": [...], "fixed": [...], "security": [...]}, oldest first, no repeats.
    `lines` ({"<PR>": line}, docs/changelog-lines.txt) wins over the commit body's own line."""
    out: dict[str, list[str]] = {k: [] for k, _ in USER_SECTIONS}
    for subject, body, *files in commits:
        m = PR_NUMBER.search(subject.strip())
        if lines and m and m.group(1) in lines:
            body = f"Changelog: {lines[m.group(1)]}\n{body}"
        e = user_entry(subject, body, files[0] if files else None)
        if e and e[1] not in out[e[0]]:
            out[e[0]].append(e[1])
    return out


def commits_between(previous: str, tag: str, cwd: str | None = None) -> list[tuple[str, str, list[str]]]:
    """[(subject, body, files)] of the commits in previous..tag (every commit up to tag when previous is empty),
    oldest first."""
    rng = f"{previous}..{tag}" if previous else tag
    raw = git("log", "--no-merges", "--reverse", "--name-only", "--format=%x1e%s%x1f%b%x1f", rng, cwd=cwd)
    out = []
    for rec in raw.split("\x1e"):
        if rec.strip():
            subject, body, files = (rec.split("\x1f") + ["", ""])[:3]
            out.append((subject.strip(), body.strip(), [f for f in files.split("\n") if f.strip()]))
    return out


def render_user(changes: dict[str, list[str]]) -> str:
    lines = ["## What's new", ""]
    for key, heading in USER_SECTIONS:
        if changes.get(key):
            lines += [f"**{heading}**", ""] + [f"- {i}" for i in changes[key]] + [""]
    if len(lines) == 2:
        lines += ["Nothing you will notice: this release is maintenance.", ""]
    return "\n".join(lines)


def check_pr(event_path: str) -> str:
    """A warning when the pull request of this GitHub event has no `Changelog:` line, else ""."""
    import json
    with open(event_path, encoding="utf-8") as f:
        pr = json.load(f).get("pull_request") or {}
    body = pr.get("body") or ""
    if any(o.group(1).strip() for o in OVERRIDE.finditer(body)) or SECURITY_OVERRIDE.search(body):
        return ""
    return ("The description has no `Changelog:` line. Add one plain sentence a user understands, in the second "
            "person (\"You can ...\"), or `Changelog: none` for work nobody sees: the release notes and the apps' "
            "Updates screen use it (scripts/changelog.py).")


def main(argv: list[str]) -> int:
    if argv[:1] == ["--check-pr"] and len(argv) == 2:
        warning = check_pr(argv[1])
        if warning:
            print(f"::warning title=Changelog line::{warning}")
        else:
            print("changelog line: ok")
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("tag")
    ap.add_argument("--repo", default="")
    ap.add_argument("--previous", default=None)
    ap.add_argument("--user", action="store_true", help="print only the change log people read")
    args = ap.parse_args(argv)
    previous = previous_tag(args.tag) if args.previous is None else args.previous
    commits = commits_between(previous, args.tag)
    user = render_user(user_changes(commits, lines_at(args.tag)))
    if args.user:
        print(user)
        return 0
    subjects = [c[0] for c in reversed(commits) if c[0]]
    print(user + "\n## All changes\n\n" + render(args.tag, previous, subjects, args.repo))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
