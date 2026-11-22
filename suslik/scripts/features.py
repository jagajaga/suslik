#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Suslik feature registry: lint, per-app marker check, parity report.

The registry is suslik/features.yml in jagajaga/suslik (the one source of truth). The Android and Mac repos carry a
vendored copy of features.yml and of this script (scripts/sync-features.sh refreshes both), so their CI works offline.

  features.py lint    [--registry features.yml]
  features.py check   --platform android|mac [--registry features.yml] [--root .] [--paths a b ...]
  features.py report  [--registry features.yml] [--platform android|mac]
  features.py ids     [--registry features.yml]

Rules (docs: "a feature lands on both, or the registry says why not"):
  1. every feature has a unique id, a title, and a status per platform: done | partial | missing | n/a
  2. a feature that is done/partial on one platform and missing on the other needs `deferred: <reason>`
     (deferred may also explain a done/partial difference; it is refused when both statuses are equal)
  3. (check) every feature done/partial on this platform has a `feature: <id>` comment in this platform's code
  4. (check) every `feature: <id>` comment names a known id whose status on this platform is done/partial

Python 3.9 standard library only (the owner's Mac runner has 3.9). The registry is a small YAML subset: a top-level
`features:` list of flat maps with scalar values (plain, 'single' or "double" quoted). Comments with #.
"""
import argparse
import os
import re
import subprocess
import sys

PLATFORMS = ("android", "mac")
STATUSES = ("done", "partial", "missing", "n/a")
HAS = ("done", "partial")
ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
KEYS = {"id", "title", "android", "mac", "notes", "android_notes", "mac_notes", "deferred", "gateway"}
# A marker is a comment line: `// feature: a.b`, `// feature: a.b, c.d`, also inside /* */ or # comments.
MARKER_RE = re.compile(r"^\s*(?://+|/\*+|\*|#)\s*feature:\s*([^\n*]+?)\s*(?:\*/)?\s*$")
CODE_EXT = (".kt", ".java", ".swift")
DEFAULT_PATHS = {
    "android": ["app/src/main", "sus/src/main"],
    "mac": ["Sources"],
}


def scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        q = v[0]
        v = v[1:-1]
        return v.replace("''", "'") if q == "'" else v.replace('\\"', '"')
    # strip a trailing comment from a plain scalar
    m = re.match(r"^(.*?)\s+#.*$", v)
    return m.group(1) if m else v


def parse(path):
    """Returns (features, errors). Each feature is a dict with '_line'."""
    features, errors = [], []
    cur = None
    in_list = False
    with open(path, encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            line = raw.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):
                key = line.split(":", 1)[0].strip()
                in_list = key == "features"
                if key not in ("features", "version"):
                    errors.append("%s:%d: unknown top-level key %r" % (path, n, key))
                continue
            if not in_list:
                continue
            m = re.match(r"^  - (\w+):\s*(.*)$", line)
            if m:
                cur = {"_line": n}
                features.append(cur)
                k, v = m.group(1), m.group(2)
            else:
                m = re.match(r"^    (\w+):\s*(.*)$", line)
                if not m or cur is None:
                    errors.append("%s:%d: not in the registry's format (see the header): %r" % (path, n, line))
                    continue
                k, v = m.group(1), m.group(2)
            if k not in KEYS:
                errors.append("%s:%d: unknown key %r (known: %s)" % (path, n, k, ", ".join(sorted(KEYS))))
            if k in cur:
                errors.append("%s:%d: %r given twice" % (path, n, k))
            cur[k] = scalar(v)
    return features, errors


def lint(features, path):
    errors = []
    seen = {}
    for ft in features:
        where = "%s:%d" % (path, ft["_line"])
        fid = ft.get("id", "")
        if not ID_RE.match(fid):
            errors.append("%s: bad id %r (lowercase dotted words, e.g. chat.comments.selection)" % (where, fid))
        if fid in seen:
            errors.append("%s: duplicate id %r (first at line %d)" % (where, fid, seen[fid]))
        seen[fid] = ft["_line"]
        if not ft.get("title"):
            errors.append("%s: %s has no title" % (where, fid))
        for p in PLATFORMS:
            s = ft.get(p)
            if s not in STATUSES:
                errors.append("%s: %s: %s is %r, must be one of %s" % (where, fid, p, s, " | ".join(STATUSES)))
        a, m = ft.get("android"), ft.get("mac")
        one_sided = (a in HAS and m == "missing") or (m in HAS and a == "missing")
        if one_sided and not ft.get("deferred"):
            have, lack = ("android", "mac") if a in HAS else ("mac", "android")
            errors.append("%s: %s is %s on %s but missing on %s: land it on both, or add `deferred: <reason>`"
                          % (where, fid, ft[have], have, lack))
        if ft.get("deferred") and a == m:
            errors.append("%s: %s has `deferred:` but both platforms are %s: remove it" % (where, fid, a))
    return errors


def code_files(root, paths):
    try:
        out = subprocess.run(["git", "-C", root, "ls-files", "-z", "--"] + paths,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
        files = [f for f in out.decode().split("\0") if f.endswith(CODE_EXT)]
        # include new, not yet added files too
        out = subprocess.run(["git", "-C", root, "ls-files", "-z", "--others", "--exclude-standard", "--"] + paths,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
        files += [f for f in out.decode().split("\0") if f.endswith(CODE_EXT)]
        return files
    except (OSError, subprocess.CalledProcessError):
        files = []
        for p in paths:
            for d, _, names in os.walk(os.path.join(root, p)):
                files += [os.path.relpath(os.path.join(d, n), root) for n in names if n.endswith(CODE_EXT)]
        return files


def markers(root, paths):
    """{id: [file:line, ...]}"""
    found = {}
    for rel in code_files(root, paths):
        try:
            with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
                for n, line in enumerate(f, 1):
                    if "feature:" not in line:
                        continue
                    m = MARKER_RE.match(line)
                    if not m:
                        continue
                    for fid in re.split(r"[,\s]+", m.group(1).strip()):
                        if fid:
                            found.setdefault(fid, []).append("%s:%d" % (rel, n))
        except OSError:
            pass
    return found


def check(features, platform, root, paths):
    errors = []
    by_id = {ft.get("id"): ft for ft in features}
    found = markers(root, paths)
    for fid, places in sorted(found.items()):
        ft = by_id.get(fid)
        if ft is None:
            errors.append("%s: marker names unknown feature %r: add it to the registry (jagajaga/suslik suslik/features.yml, "
                          "then scripts/sync-features.sh) or fix the id" % (places[0], fid))
        elif ft.get(platform) not in HAS:
            errors.append("%s: marker for %r but the registry says %s is %s: update the registry"
                          % (places[0], fid, platform, ft.get(platform)))
    for ft in features:
        fid = ft.get("id")
        if ft.get(platform) in HAS and fid not in found:
            errors.append("registry: %s is %s on %s but no `// feature: %s` comment marks it in %s"
                          % (fid, ft[platform], platform, fid, " ".join(paths)))
    return errors, found


def report(features, only=None):
    other = {"android": "mac", "mac": "android"}
    out = []
    for p in PLATFORMS:
        if only and p != only:
            continue
        o = other[p]
        lacking = [ft for ft in features if ft.get(o) in HAS and ft.get(p) in ("missing", "partial")
                   and not (ft.get(p) == "partial" and ft.get(o) == "partial")]
        out.append("== %s: %d gap(s) against %s ==" % (p, len(lacking), o))
        for ft in sorted(lacking, key=lambda f: (f.get(p) != "missing", f["id"])):
            note = ft.get("%s_notes" % p) or ft.get("notes") or ""
            line = "  %-34s %-8s (%s: %s)  %s" % (ft["id"], ft[p], o, ft[o], ft.get("title", ""))
            out.append(line)
            if note:
                out.append("      note: %s" % note)
            if ft.get("deferred"):
                out.append("      deferred: %s" % ft["deferred"])
        only_here = [ft["id"] for ft in features if ft.get(p) in HAS and ft.get(o) == "n/a"]
        if only_here:
            out.append("  %s-only (n/a on %s): %s" % (p, o, ", ".join(only_here)))
        out.append("")
    counts = {p: {s: 0 for s in STATUSES} for p in PLATFORMS}
    for ft in features:
        for p in PLATFORMS:
            if ft.get(p) in STATUSES:
                counts[p][ft[p]] += 1
    for p in PLATFORMS:
        if only and p != only:
            continue
        out.append("%s: %s" % (p, ", ".join("%s %d" % (s, counts[p][s]) for s in STATUSES)))
    return "\n".join(out)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["lint", "check", "report", "ids"])
    ap.add_argument("--registry", default="features.yml")
    ap.add_argument("--platform", choices=PLATFORMS)
    ap.add_argument("--root", default=".")
    ap.add_argument("--paths", nargs="*")
    a = ap.parse_args(argv)
    features, errors = parse(a.registry)
    errors += lint(features, a.registry)
    if a.cmd == "ids":
        for ft in features:
            print("%s\t%s\t%s\t%s" % (ft.get("id"), ft.get("android"), ft.get("mac"), ft.get("title")))
        return 0
    if a.cmd == "report":
        print(report(features, a.platform))
        for e in errors:
            print("::warning::" + e)
        return 0
    if a.cmd == "check":
        if not a.platform:
            ap.error("check needs --platform")
        errs, found = check(features, a.platform, a.root, a.paths or DEFAULT_PATHS[a.platform])
        errors += errs
        if not errors:
            n = sum(1 for ft in features if ft.get(a.platform) in HAS)
            print("features: %d features, %d done/partial on %s, all marked (%d markers); registry rules hold"
                  % (len(features), n, a.platform, sum(len(v) for v in found.values())))
    elif not errors:
        print("features: %d features, registry rules hold" % len(features))
    for e in errors:
        print("::error::" + e)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
