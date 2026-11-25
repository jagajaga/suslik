#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Keep the documents in step with the code. Two parts:

  generated blocks   tables that mirror the code are written by this script between
                     `<!-- generated:NAME -->` and `<!-- /generated:NAME -->`; a block that differs
                     from what the code gives is drift
  references         every relative link resolves (file and #anchor), every repository path in
                     backticks exists, every `scripts/dev CMD` and `make TARGET` is a real one

    python3 scripts/docs_check.py            check; exit 1 with the list of problems
    python3 scripts/docs_check.py --write    rewrite the generated blocks from the code

Nothing here knows any word to look for: the documents are compared with the code only. Stdlib only;
runs in about a second (tests/test_docs_check.py runs it in CI, under "CI verdict").
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = "python3 scripts/docs_check.py --write"
# Documents written to a date and kept as they were (they say so at the top).
HISTORICAL = ("docs/superpowers/",)
# Paths a runbook names before the code lands. Each must not exist yet: once it does, the check asks for
# its line here to go, so this never outlives the gap.
NOT_YET = {"scripts/audit/collect.py", "scripts/audit/scan.py", "scripts/release/flip.py",
           "scripts/release/verify_public.py", "tests/setup-e2e/bin/smoke-live.mjs"}
# Skills name files of the vault and of their own directory, not of this repository.
NOT_REPO_PATHS = ("openclaw/skills/",)

BLOCK = re.compile(r"(<!-- generated:([a-z-]+) -->\n)(.*?)(<!-- /generated:\2 -->)", re.S)


# ---------------------------------------------------------------- what the code says

def compose_services(text: str) -> list[dict]:
    """[{name, profiles, networks}] of stack/compose.yml, read line by line (two-space YAML, as
    the file is written), with `<<: *anchor` merges of the x- blocks."""
    anchors: dict[str, dict] = {}
    services: list[dict] = []
    cur = None
    section = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        top = re.match(r"^([a-z][\w-]*):(?:\s*&([\w-]+))?", line)
        if top:
            section = top.group(1)
            cur = None
            if section.startswith("x-") and top.group(2):
                cur = anchors.setdefault(top.group(2), {"profiles": [], "networks": []})
            i += 1
            continue
        if section == "services":
            m = re.match(r"^  ([a-z0-9][\w-]*):\s*$", line)
            if m:
                cur = {"name": m.group(1), "profiles": [], "networks": [], "merge": []}
                services.append(cur)
                i += 1
                continue
        if cur is not None:
            ind = "    " if section == "services" else "  "
            m = re.match(rf"^{ind}<<: \*([\w-]+)", line)
            if m and "merge" in cur:
                cur["merge"].append(m.group(1))
            m = re.match(rf"^{ind}profiles: \[(.*)\]", line)
            if m:
                cur["profiles"] = re.findall(r'"([\w-]+)"', m.group(1))
            if re.match(rf"^{ind}networks:\s*$", line):
                j = i + 1
                while j < len(lines) and (lines[j].startswith(ind + "  ") or not lines[j].strip()):
                    n = re.match(rf"^{ind}  (?:- )?([a-z][\w-]*):?\s*(#.*)?$", lines[j])
                    if n:
                        cur["networks"].append(n.group(1))
                    j += 1
                i = j
                continue
        i += 1
    for s in services:
        for a in s.pop("merge"):
            base = anchors.get(a, {})
            s["profiles"] = s["profiles"] or list(base.get("profiles", []))
            s["networks"] = s["networks"] or list(base.get("networks", []))
    return services


def workflow_summary(text: str) -> tuple[str, list[str]]:
    """(the header comment's first sentence, the trigger names) of one workflow file."""
    comment = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        body = line[1:].strip()
        if body.startswith("SPDX-License-Identifier"):
            continue
        if not body:
            if comment:
                break
            continue
        comment.append(body)
    joined = " ".join(comment)
    m = re.match(r"(.+?\.)(\s|$)", joined)
    first = (m.group(1) if m else joined).strip()
    if len(first) > 200:
        first = first[:200].rsplit(" ", 1)[0]
        if first.count("`") % 2:
            first = first[:first.rindex("`")].rstrip()      # never cut inside a code span
        first += " …"
    triggers, on = [], False
    for line in text.splitlines():
        if re.match(r"^on:\s*$", line):
            on = True
            continue
        if on:
            if line and not line.startswith(" "):
                break
            t = re.match(r"^  ([a-z_]+):", line)
            if t:
                triggers.append(t.group(1))
    return first, triggers


def dev_commands(text: str) -> set[str]:
    """The subcommands scripts/dev dispatches (its last `case "${1:-}" in`)."""
    body = text[text.rindex('case "${1:-}" in'):]
    return set(re.findall(r"^  ([a-z][\w-]*)\)", body, re.M))


def make_targets(text: str) -> set[str]:
    return set(re.findall(r"^([a-z][\w-]*):", text, re.M)) - {"PHONY"}


# ---------------------------------------------------------------- the generated blocks

def md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def gen_services(root: str) -> str:
    rows = ["| Service | Profile | Networks |", "|---|---|---|"]
    for s in compose_services(read(root, "stack/compose.yml")):
        prof = ", ".join(f"`{p}`" for p in s["profiles"]) or "core"
        nets = ", ".join(s["networks"]) or "—"
        rows.append(f"| `{s['name']}` | {prof} | {nets} |")
    return "\n".join(rows) + "\n"


def gen_workflows(root: str) -> str:
    rows = ["| Workflow | Triggers | What |", "|---|---|---|"]
    wf = os.path.join(root, ".github", "workflows")
    for name in sorted(n for n in os.listdir(wf) if n.endswith(".yml")):
        first, triggers = workflow_summary(read(root, f".github/workflows/{name}"))
        rows.append(f"| `{name}` | {', '.join(triggers) or '—'} | {md_cell(first)} |")
    return "\n".join(rows) + "\n"


GENERATORS = {"services": gen_services, "workflows": gen_workflows}


def regenerate(text: str, root: str) -> tuple[str, list[str]]:
    """The text with every generated block rewritten, and the names of unknown blocks."""
    unknown = []

    def sub(m):
        gen = GENERATORS.get(m.group(2))
        if gen is None:
            unknown.append(m.group(2))
            return m.group(0)
        return m.group(1) + gen(root) + m.group(4)
    return BLOCK.sub(sub, text), unknown


# ---------------------------------------------------------------- references

def read(root: str, rel: str) -> str:
    with open(os.path.join(root, rel), encoding="utf-8") as f:
        return f.read()


def tracked(root: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root, capture_output=True, text=True, check=True).stdout
    return [p for p in out.split("\0") if p]


def ignored(root: str, paths: list[str]) -> set[str]:
    paths = [p for p in paths if not p.startswith("..")]       # outside the checkout: git refuses them all
    if not paths:
        return set()
    r = subprocess.run(["git", "check-ignore", "--no-index", "--stdin", "-z"], cwd=root, input="\0".join(paths),
                       capture_output=True, text=True)
    return {p for p in r.stdout.split("\0") if p}


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    h = re.sub(r"`|\*\*|\[|\]\([^)]*\)", "", heading.strip().lower())
    h = re.sub(r"[^\w\- ]", "", h)
    return h.replace(" ", "-")


def anchors_of(text: str) -> set[str]:
    out, seen = set(), {}
    fence = False
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
        m = None if fence else re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if m:
            s = slug(m.group(1))
            n = seen.get(s, 0)
            seen[s] = n + 1
            out.add(s if n == 0 else f"{s}-{n}")
    out |= set(re.findall(r'<a (?:name|id)="([^"]+)"', text))
    return out


def prose_and_code(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """(prose lines, fenced code lines), numbered."""
    prose, code, fence = [], [], False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        (code if fence else prose).append((n, line))
    return prose, code


LINK = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
TICK = re.compile(r"`([^`\n]+)`")
REPO_PATH = re.compile(r"^\.{0,2}/?[\w.@-]+(?:/[\w.@-]+)+/?$")
# What a path to check ends in: source, documents, workflows, a directory. Other files a document names
# (settings, state, data) are an installation's, made at run time, and not part of the tree.
CHECKED = re.compile(r"(/|\.(py|sh|mjs|js|ts|ya?ml|toml|lean|swift|kt|kts|java|go|md|html|css|in))$|"
                     r"(^|/)(Dockerfile|Makefile|Caddyfile)$")


def check_doc(rel: str, text: str, files: set[str], dirs: set[str], under: dict[str, set[str]], dev: set[str],
              make: set[str], anchors: dict[str, set[str]]) -> tuple[list[str], list[tuple]]:
    """(problems, paths to look up in .gitignore) of one document."""
    problems, unsure = [], []
    here = os.path.dirname(rel)
    prose, code = prose_and_code(text)

    def exists(path: str) -> bool:
        return path in files or path in dirs

    for n, line in prose:
        for m in LINK.finditer(line):
            target = m.group(1)
            if re.match(r"[a-z][a-z0-9+.-]*:", target) or not re.search(r"[./#]", target):
                continue
            path, _, frag = target.partition("#")
            dest = os.path.normpath(os.path.join(here, path)) if path else rel
            if path and not exists(dest):
                problems.append(f"{rel}:{n}: link to {target}: no such file")
            elif frag and dest.endswith(".md") and dest in anchors and frag not in anchors[dest]:
                problems.append(f"{rel}:{n}: link to {target}: no heading #{frag} in {dest}")
    if not rel.startswith(NOT_REPO_PATHS):
        for n, line in prose:
            for m in TICK.finditer(line):
                tok = m.group(1).strip()
                if not REPO_PATH.match(tok) or tok.startswith("/") or "//" in tok or not CHECKED.search(tok):
                    continue
                clean = tok.rstrip("/")
                bases, d = [], here
                while True:
                    bases.append(d)
                    if not d:
                        break
                    d = os.path.dirname(d)
                slash = "/" if tok.endswith("/") else ""
                cands = [os.path.normpath(os.path.join(b, clean)) + slash for b in bases]
                if any(exists(c.rstrip("/")) for c in cands):
                    continue
                first = clean.lstrip("./").split("/")[0]
                if not any(first in under.get(b, set()) for b in bases):
                    continue        # not a path of this repository (a runtime or another repository's path)
                unsure.append((rel, n, tok, cands))
    for n, line in prose + code:
        for m in re.finditer(r"scripts/dev ([a-z][\w-]*)", line):
            if m.group(1) not in dev:
                problems.append(f"{rel}:{n}: `scripts/dev {m.group(1)}` is not a scripts/dev command")
        spans = [s.group(1) for s in TICK.finditer(line)] if (n, line) in prose else [line]
        for span in spans:
            for m in re.finditer(r"(?:^|[;&|]\s*)make ([a-z][\w-]*)", span.strip()):
                if m.group(1) not in make:
                    problems.append(f"{rel}:{n}: `make {m.group(1)}` is not a Makefile target")
    return problems, unsure


def check(root: str = ROOT, write: bool = False) -> list[str]:
    files = set(tracked(root))
    dirs = {os.path.dirname(p) for p in files}
    for d in list(dirs):
        while d:
            dirs.add(d)
            d = os.path.dirname(d)
    # the names directly under every directory of the tree ("" is the root)
    under: dict[str, set[str]] = {}
    for p in files:
        d, name = os.path.split(p)
        under.setdefault(d, set()).add(name)
    for d in dirs:
        parent, name = os.path.split(d)
        under.setdefault(parent, set()).add(name)

    dev = dev_commands(read(root, "scripts/dev"))
    make = make_targets(read(root, "Makefile"))
    docs = sorted(p for p in files if p.endswith(".md") and not p.startswith(HISTORICAL)
                  and os.path.isfile(os.path.join(root, p)))
    texts = {p: read(root, p) for p in docs}
    problems: list[str] = []
    for rel in docs:
        new, unknown = regenerate(texts[rel], root)
        problems += [f"{rel}: unknown generated block {u!r} (known: {', '.join(sorted(GENERATORS))})" for u in unknown]
        if new != texts[rel]:
            if write:
                with open(os.path.join(root, rel), "w", encoding="utf-8") as f:
                    f.write(new)
                texts[rel] = new
            else:
                problems.append(f"{rel}: a generated block differs from the code. Fix: {FIX}")
    anchors = {p: anchors_of(t) for p, t in texts.items()}
    unsure_all = []
    for rel in docs:
        p, u = check_doc(rel, texts[rel], files, dirs, under, dev, make, anchors)
        problems += p
        unsure_all += u
    ign = ignored(root, sorted({c for *_, cands in unsure_all for c in cands}))
    problems += [f"scripts/docs_check.py: {p} exists now; take it out of NOT_YET" for p in sorted(NOT_YET & files)]
    for rel, n, tok, cands in unsure_all:
        if not any(c in ign or c in NOT_YET for c in cands):
            problems.append(f"{rel}:{n}: `{tok}` names a path that is not in the repository")
    return problems


def main(argv: list[str]) -> int:
    write = "--write" in argv
    problems = check(ROOT, write=write)
    for p in problems:
        print(p, file=sys.stderr)
    if problems:
        print(f"docs_check: {len(problems)} problem(s). Generated blocks: {FIX}; anything else is fixed in the "
              "document (or the code it names)", file=sys.stderr)
        return 1
    print("docs_check: the documents match the code")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
