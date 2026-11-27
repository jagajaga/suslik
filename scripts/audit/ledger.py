#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The pre-publish audit ledger (the publish checklist in the maintainers' private repository §4). Standard library only.

  ledger.py check REPORT.md
      exit 0 when the report has the front matter, every checklist item C1-C13 ticked with a
      note, `findings` equal to the number of `### F<n>` headings (with or without a title
      after the number), `verdict: clean` exactly when `findings: 0`, and, for a clean report,
      nothing under `## Findings`; otherwise print each problem to stderr and exit 1. Numbers
      are ASCII digits only.
  ledger.py status DIR --digest sha256:<hex>
      print `clean-run count N/5 on <digest>`. N is the number of consecutive valid `clean`
      reports at the end of DIR/runs/*/report.md, ordered by `run`, whose freeze_digest is
      the given one; a report with findings, or any report on another digest after it,
      resets N to 0. Auditors are compared casefolded with whitespace collapsed, so one
      auditor spelled two ways is still one. Exit 0 only when N >= 5.
"""
import argparse
import glob
import os
import re
import sys

REQUIRED = 5
KEYS = ("run", "auditor", "started", "finished", "freeze_digest", "verdict", "findings")
ITEMS = [f"C{i}" for i in range(1, 14)]
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
NUMBER_RE = re.compile(r"[0-9]+")              # not str.isdigit(): that takes superscripts int() refuses
FINDING_RE = re.compile(r"^###\s*F\d+\b", re.M | re.ASCII)
FINDINGS_SECTION_RE = re.compile(r"^## Findings[ \t]*$(.*?)(?=^## |\Z)", re.M | re.S)


def is_number(value):
    return bool(NUMBER_RE.fullmatch(value or ""))


def auditor_key(name):
    return " ".join((name or "").split()).casefold()


def parse(text):
    """Return (front matter dict, body) or (None, text) when there is no front matter."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    front = {}
    for n in range(1, len(lines)):
        if lines[n].strip() == "---":
            return front, "\n".join(lines[n + 1:])
        line = lines[n].split("#", 1)[0].strip()
        if ":" in line:
            key, value = line.split(":", 1)
            front[key.strip()] = value.strip()
    return None, text


def problems(text):
    front, body = parse(text)
    if front is None:
        return ["no front matter between --- lines"], None
    out = [f"front matter: missing {k}" for k in KEYS if not front.get(k)]
    if front.get("run") and not is_number(front["run"]):
        out.append("front matter: run is not a number")
    if front.get("freeze_digest") and not DIGEST_RE.fullmatch(front["freeze_digest"]):
        out.append("front matter: freeze_digest is not sha256:<64 hex>")
    for item in ITEMS:
        m = re.search(rf"^- \[(.)\] {item}\b(.*)$", body, re.M)
        if not m:
            out.append(f"checklist: {item} is missing")
        elif m.group(1).lower() != "x":
            out.append(f"checklist: {item} is not ticked")
        elif not m.group(2).strip():
            out.append(f"checklist: {item} has no note")
    sections = len(FINDING_RE.findall(body))
    if not is_number(front.get("findings")):
        out.append("front matter: findings is not a number")
    elif int(front["findings"]) != sections:
        out.append(f"findings: says {front['findings']} but there are {sections} '### F' sections")
    if front.get("verdict") not in ("clean", "findings"):
        out.append("front matter: verdict must be clean or findings")
    elif (front.get("verdict") == "clean") != ((front.get("findings") or "") == "0"):
        out.append("verdict: clean exactly when findings is 0")
    if front.get("verdict") == "clean":
        for section in FINDINGS_SECTION_RE.findall(body):
            if section.strip():
                out.append("findings: a clean report has nothing under ## Findings (leave it empty, not"
                           " 'None.'; remarks go in a later section such as ## Notes)")
    return out, front


def cmd_check(args):
    with open(args.report, encoding="utf-8") as f:
        errs, _ = problems(f.read())
    for e in errs:
        print(f"{args.report}: {e}", file=sys.stderr)
    return 1 if errs else 0


def cmd_status(args):
    runs = []
    for path in glob.glob(os.path.join(args.dir, "runs", "*", "report.md")):
        with open(path, encoding="utf-8") as f:
            errs, front = problems(f.read())
        run = (front or {}).get("run") or ""
        if not is_number(run):
            return refuse(args, f"{path}: run is missing or not a number")
        clean = not errs and front["verdict"] == "clean" and front["freeze_digest"] == args.digest
        runs.append((int(run), path, clean, auditor_key(front.get("auditor"))))
    runs.sort()
    for (a, pa, _, _), (b, pb, _, _) in zip(runs, runs[1:]):
        if a == b:
            return refuse(args, f"run {a} appears twice: {pa} and {pb}")
    streak = []  # auditors of the counted streak, oldest first
    for run, _, counts, auditor in runs:
        if not counts:
            streak = []
        elif auditor in streak:
            # a reused auditor is not fresh: the streak restarts after their earlier run
            print(f"run {run}: auditor already counted in this streak; it restarts after their earlier run",
                  file=sys.stderr)
            streak = streak[streak.index(auditor) + 1:] + [auditor]
        else:
            streak.append(auditor)
    count = len(streak)
    print(f"clean-run count {count}/{REQUIRED} on {args.digest}")
    return 0 if count >= REQUIRED else 1


def refuse(args, why):
    print(f"ledger: {why}", file=sys.stderr)
    print(f"clean-run count 0/{REQUIRED} on {args.digest}")
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("report")
    c.set_defaults(fn=cmd_check)
    s = sub.add_parser("status")
    s.add_argument("dir")
    s.add_argument("--digest", required=True)
    s.set_defaults(fn=cmd_status)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
