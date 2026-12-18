#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Suslik feature registry: lint, the gateway's route map, per-app checks, parity report.

The registry is suslik/features.yml in jagajaga/suslik (the one source of truth). The Android and Mac repos carry a
vendored copy of features.yml and of this script (scripts/sync-features.sh refreshes both, and their CI fails when
the copy differs from jagajaga/suslik's main). The Mac repository also holds the iPhone app (iOS/App).

  features.py lint    [--registry features.yml] [--server DIR]   registry rules; with --server, every gateway route
                                                                 is mapped to a feature or listed as internal
  features.py routes  --server DIR                               the gateway's routes, read from its source
  features.py check   --platform android|mac|ios [--root .] [--calls FILE] [--strict-tests]
  features.py vendored --upstream main.yml --platform P… [--pull-request]   the copy against main (FEATURES.md)
  features.py issues  [--platform P]…                            every deferral's issue is open (needs the network)
  features.py report  [--platform P]                             each platform's gaps
  features.py table   --platform P [--platform Q]                the README table: every gap id, then app-specific ones
  features.py ids

Rules (docs/FEATURES.md: "every app has every feature, or the registry says why not"):
  1. every feature has a unique id, a title, and a status per platform (android, mac, ios):
     done | partial | missing | platform_specific; at least one platform has it (done or partial).
  2. only app-specific features may differ on purpose: `platform_specific` on a platform needs the feature's
     `platform_specific: <reason>` (why it belongs to the other apps only: a Mac menu bar item, an Android tile).
  3. every other gap (missing or partial) needs `<platform>_deferred: "jagajaga/<app repo>#N ..."`: an open issue in
     that platform's app repository (Android: suslik-android; Mac and iPhone: suslik-mac). `issues` checks they are open.
  4. (lint --server) every route the gateway serves, the meetings service behind its proxy included, is named in some
     feature's `gateway:` or in `gateway_internal:`; every route named there exists.
  5. (check) markers `// feature: <id>` count only in screen code (MARKER_PATHS): every feature done/partial on the
     platform has one, every marker names a known id done/partial there (shared SuslikUI: on either Apple app), and
     no marker sits in non-screen code. The iPhone counts iOS/App and the SuslikUI files its screens open. Android
     counts the Telegram X fork's files only where a feature's `android_screen_in_fork:` names them.
  6. (check --calls) the app's list of gateway calls: each is a gateway route; none belongs only to features that are
     missing or platform_specific here; every feature done here that has routes has at least one of them called.
  7. (check) every feature done on the platform has a test tagged `// feature: <id>` in that platform's tests
     (TEST_PATHS); a warning, an error with --strict-tests.

Python 3.9 standard library only (the Mac runner has 3.9). The registry is a small YAML subset: `version:`, a
`features:` list of flat maps with scalar values (plain, 'single' or "double" quoted), and a `gateway_internal:` list
of quoted scalars, each with a `# reason` comment. Comments with #.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request

PLATFORMS = ("android", "mac", "ios")
STATUSES = ("done", "partial", "missing", "platform_specific")
HAS = ("done", "partial")
GAP = ("missing", "partial")
ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
KEYS = ({"id", "title", "notes", "gateway", "direct", "platform_specific", "android_screen_in_fork"} | set(PLATFORMS)
        | {"%s_%s" % (p, k) for p in PLATFORMS for k in ("notes", "deferred")})
REPO = {"android": "jagajaga/suslik-android", "mac": "jagajaga/suslik-mac", "ios": "jagajaga/suslik-mac"}
ISSUE_RE = re.compile(r"\b(jagajaga/suslik(?:-android|-mac)?)#(\d+)\b")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "*")
# The apps' calls that do not go through the gateway (the circles design §14.1): the narrowing path straight to desk-gate
# on the asker host, and to federation on its public name. `direct: "METHOD origin:/path, ..."`, origin one of these.
DIRECT_ORIGINS = ("asker", "federation")
DIRECT_RE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE) (asker|federation):(/[A-Za-z0-9_./:-]*)$")
# A marker is a comment line: `// feature: a.b`, `// feature: a.b, c.d`, also inside /* */ or # comments.
MARKER_RE = re.compile(r"^\s*(?://+|/\*+|\*|#)\s*feature:\s*([^\n*]+?)\s*(?:\*/)?\s*$")
CODE_EXT = (".kt", ".java", ".swift")
TEST_EXT = CODE_EXT + (".py", ".sh")
# Where markers are looked for, and where they count (screen code only). A marker in SCAN but outside SCREEN is an
# error: move it to the screen that shows the feature.
SCAN = {
    "android": ["app/src/main", "sus/src/main"],
    "mac": ["Sources/Suslik", "Sources/SuslikUI", "Sources/SuslikKit"],
    "ios": ["iOS/App", "Sources/SuslikUI", "Sources/SuslikKit"],
}
SCREEN = {
    "android": ("app/src/main/java/me/jagajaga/suslik/",),
    "mac": ("Sources/Suslik/", "Sources/SuslikUI/"),
    "ios": ("iOS/App/",),  # plus the SuslikUI files reachable from iOS/App (ios_screens)
}
SHARED_UI = "Sources/SuslikUI/"
# The Telegram X fork the Android app is built on: its screens are Telegram X's, so a Suslik feature drawn there has no
# screen of its own under SCREEN. A marker in the fork counts only for a feature whose `android_screen_in_fork:` names
# that file (paths under FORK, comma separated), on the code Suslik added or changed there.
FORK = {"android": "app/src/main/java/org/thunderdog/challegram/"}
TEST_PATHS = {
    "android": ["app/src/test", "app/src/androidTest", "sus/src/test", "tests"],
    "mac": ["Tests"],
    "ios": ["iOS/Tests", "iOS/Flows"],
}
CALLS = {"android": "gateway-calls.txt", "mac": "gateway-calls-mac.txt", "ios": "gateway-calls-ios.txt"}


def scalar(v):
    v = v.strip()
    if v[:1] in ("'", '"'):
        q, i, out = v[0], 1, []
        while i < len(v):
            c = v[i]
            if q == '"' and c == "\\" and i + 1 < len(v):
                out.append(v[i + 1] if v[i + 1] == '"' else c + v[i + 1])
                i += 2
                continue
            if c == q:
                if q == "'" and v[i + 1:i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out)  # what follows is a comment
            out.append(c)
            i += 1
        return v
    # strip a trailing comment from a plain scalar
    m = re.match(r"^(.*?)\s+#.*$", v)
    return m.group(1) if m else v


def parse(path, internal=None):
    """Returns (features, errors). Each feature is a dict with '_line'. `internal`, a list, gets the
    gateway_internal entries as (text, line, reason)."""
    features, errors = [], []
    cur = None
    section = None
    with open(path, encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            line = raw.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):
                section = line.split(":", 1)[0].strip()
                if section not in ("features", "version", "gateway_internal"):
                    errors.append("%s:%d: unknown top-level key %r" % (path, n, section))
                continue
            if section == "gateway_internal":
                m = re.match(r"^  - (\"[^\"]*\"|'[^']*')\s*(?:#\s*(.*))?$", line)
                if not m:
                    errors.append("%s:%d: gateway_internal entries are `  - \"METHOD /path\"  # why`: %r" % (path, n, line))
                    continue
                if not (m.group(2) or "").strip():
                    errors.append("%s:%d: %s: say why it is internal (a # comment)" % (path, n, m.group(1)))
                if internal is not None:
                    internal.append((scalar(m.group(1)), n, (m.group(2) or "").strip()))
                continue
            if section != "features":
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


def load(path):
    internal = []
    features, errors = parse(path, internal)
    return features, internal, errors


def lint(features, path, internal=()):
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
        errors += reasons(ft, where, fid)
        for e in gateway_entries(ft):
            if not entry_ok(e):
                errors.append("%s: %s: gateway entry %r is not `METHOD /path`" % (where, fid, e))
        for e in direct_entries(ft):
            if not DIRECT_RE.match(e):
                errors.append("%s: %s: direct entry %r is not `METHOD origin:/path` (origin: %s)"
                              % (where, fid, e, " | ".join(DIRECT_ORIGINS)))
    for text, n, _ in internal:
        if not entry_ok(text):
            errors.append("%s:%d: gateway_internal entry %r is not `METHOD /path`" % (path, n, text))
    return errors


def reasons(ft, where, fid):
    errors = []
    st = {p: ft.get(p) for p in PLATFORMS}
    # A feature on no app is allowed only while the apps build it against routes the server already serves: missing
    # on every app it belongs to (the others platform_specific: a Mac-only feature), each with its open issue (below),
    # and its routes named (FEATURES.md, Shipping a feature, step 1).
    building = any(st[p] == "missing" for p in PLATFORMS) and gateway_entries(ft)
    if not any(st[p] in HAS for p in PLATFORMS) and not building:
        errors.append("%s: %s is on no app: a feature in the registry is done or partial somewhere, or missing "
                      "on every app it belongs to with the gateway routes the apps are building it on" % (where, fid))
    specific = [p for p in PLATFORMS if st[p] == "platform_specific"]
    if specific and not ft.get("platform_specific"):
        errors.append("%s: %s is platform_specific on %s: say why it belongs to the other apps only "
                      "(`platform_specific: <reason>`), or it is a gap: missing with `%s_deferred: <issue>`"
                      % (where, fid, ", ".join(specific), specific[0]))
    if ft.get("platform_specific") and not specific:
        errors.append("%s: %s has `platform_specific:` but no platform is platform_specific: remove it" % (where, fid))
    if ft.get("android_screen_in_fork") and st["android"] not in HAS:
        errors.append("%s: %s has `android_screen_in_fork:` but android is %s: remove it" % (where, fid, st["android"]))
    for p in PLATFORMS:
        d = ft.get(p + "_deferred")
        if st[p] in GAP:
            if not d:
                errors.append("%s: %s is %s on %s: land it there, or add `%s_deferred: \"%s#N <what>\"` with an open "
                              "issue (or platform_specific, with a reason, when it never belongs there)"
                              % (where, fid, st[p], p, p, REPO[p]))
            elif not any(m.group(1) == REPO[p] for m in ISSUE_RE.finditer(d)):
                errors.append("%s: %s: %s_deferred must name an issue in %s (`%s#N`): %r" % (where, fid, p, REPO[p], REPO[p], d))
        elif d:
            errors.append("%s: %s has `%s_deferred:` but %s is %s: remove it" % (where, fid, p, p, st[p]))
    return errors


# ---- gateway routes -------------------------------------------------------------------------------------------------

def gateway_entries(ft):
    return [e.strip() for e in (ft.get("gateway") or "").split(",") if e.strip()]


def direct_entries(ft):
    """The feature's calls that bypass the gateway (`direct:`), as `METHOD origin:/path`."""
    return [e.strip() for e in (ft.get("direct") or "").split(",") if e.strip()]


def entry_ok(e):
    parts = e.split()
    return len(parts) == 2 and parts[0] in METHODS and parts[1].startswith("/")


def split_entry(e):
    method, path = e.split()
    return method, path


def segs(path):
    return [s for s in path.split("?")[0].split("/") if s != ""]


def matches(pattern, method, path):
    """Does the route `pattern` ("METHOD /a/:x/b", "* /prefix/*") cover the call or route (method, path)?
    In the pattern, `:name` matches any one segment and a final `*` any rest. In the path, `:name` (a parameter the
    caller fills in) matches only a parameter of the pattern."""
    pm, pp = split_entry(pattern)
    if pm != "*" and pm != method:
        return False
    a, b = segs(pp), segs(path)
    for i, s in enumerate(a):
        if s == "*" and i == len(a) - 1:
            return len(b) >= i
        if i >= len(b):
            return False
        if s.startswith(":"):
            continue
        if b[i].startswith(":") or s != b[i]:
            return False
    return len(a) == len(b)


GW_RE = re.compile(r"\b(?:api|app|scope)\.(get|post|put|delete|patch|head)\(\s*(['`])(/[^'`]*)\2")
# A table of routes registered in a loop: ['get', '/api/v1/…', handler] (extensions.js EXTENSION_ROUTES).
TABLE_RE = re.compile(r"\[\s*'(get|post|put|delete|patch|head)'\s*,\s*'(/[^']*)'")
# A registration whose path this reader cannot see: a variable, fastify's route({...}), or api[method](…) (allowed
# only for a TABLE_RE table in the same file).
COMPUTED_RE = re.compile(r"\b(?:api|app|scope|fastify|instance|server)(?:\.(?:get|post|put|delete|patch|head|all|route)\(\s*[^'`\s]|\[)")
PY_RE = re.compile(r"@app\.(get|post|put|delete|patch|head)\(\s*\"(/[^\"]*)\"")
PY_ANY_RE = re.compile(r"@\w+\.(?:get|post|put|delete|patch|head|api_route|route|websocket)\(")
MEETINGS_PREFIX = "/api/v1/meetings"
# The computed registrations the registry knows about, by file:line text; anything else is an error (lint --server).
COMPUTED_OK = (
    ("src/mac-tools.js", "app.post(path"), ("src/mac-tools.js", "app.get(path"), ("src/mac-tools.js", "app.delete(path"),
    # the Mac tools' MCP endpoint on the bot listener: server.js MAC_MCP_PATH, /internal/mcp/mac
    ("src/meetings-proxy.js", "url: '/api/v1/meetings/*'"),  # the proxy: the meetings service's own routes count
)


def server_routes(server, computed=None):
    """{(METHOD, path): file} the gateway (server/src/*.js) and the meetings service behind its proxy
    (server/meetings/server/app/*.py, as /api/v1/meetings/<its path>) serve. `${name}` and `{name}` become `:name`.
    `computed`, a list, gets the registrations whose path cannot be read ("file:line: text") and are not COMPUTED_OK."""
    routes = {}
    src = os.path.join(server, "src")
    for n in sorted(os.listdir(src)):
        if n.endswith(".js"):
            text = read(src, n)
            for m in GW_RE.finditer(text):
                path = re.sub(r"\$\{\s*(\w+)[^}]*\}", r":\1", m.group(3))
                routes.setdefault((m.group(1).upper(), path), "src/" + n)
            table = [(m.group(1).upper(), m.group(2)) for m in TABLE_RE.finditer(text)]
            for r in table:
                routes.setdefault(r, "src/" + n)
            for i, line in enumerate(text.split("\n"), 1):
                if COMPUTED_RE.search(line) and computed is not None and not (table and "[method](" in line) \
                        and not any(f == "src/" + n and t in line for f, t in COMPUTED_OK):
                    computed.append("src/%s:%d: %s" % (n, i, line.strip()))
    app = os.path.join(server, "meetings", "server", "app")
    for n in sorted(os.listdir(app)):
        if n.endswith(".py"):
            text = read(app, n)
            for m in PY_RE.finditer(text):
                path = MEETINGS_PREFIX + re.sub(r"\{(\w+)\}", r":\1", m.group(2))
                routes.setdefault((m.group(1).upper(), path), "meetings/server/app/" + n)
            for i, line in enumerate(text.split("\n"), 1):
                if PY_ANY_RE.search(line) and not PY_RE.search(line) and computed is not None:
                    computed.append("meetings/server/app/%s:%d: %s" % (n, i, line.strip()))
    return routes


def route_map(features, internal):
    """[(entry, feature id or None for internal)]"""
    out = [(e, ft.get("id")) for ft in features for e in gateway_entries(ft)]
    out += [(text, None) for text, _, _ in internal if entry_ok(text)]
    return out


def lint_routes(features, internal, routes, computed=()):
    errors = ["%s: a route whose path the registry cannot read: write the path as a literal (`api.get('/api/v1/…'`, "
              "`@app.get(\"/v1/…\")`) or add it to features.py COMPUTED_OK with where it is mapped" % c for c in computed]
    mapped = route_map(features, internal)
    for (method, path), where in sorted(routes.items(), key=lambda r: (r[0][1], r[0][0])):
        if not any(matches(e, method, path) for e, _ in mapped):
            errors.append("%s: the gateway serves %s %s but no feature names it: add it to the feature's `gateway:` "
                          "in features.yml, or to gateway_internal with why no app shows it" % (where, method, path))
    for e, fid in mapped:
        if not entry_ok(e):
            continue
        m, p = split_entry(e)
        if not any(matches(e, rm, rp) for rm, rp in routes):
            errors.append("features.yml: %s names %s, which the gateway does not serve: fix or remove it"
                          % (fid or "gateway_internal", e))
        elif fid and m == "*":
            errors.append("features.yml: %s: a feature's route names its method, not `*`: %s" % (fid, e))
    return errors


# ---- app checks -----------------------------------------------------------------------------------------------------

def git_files(root, paths, ext):
    try:
        files = []
        for extra in ([], ["--others", "--exclude-standard"]):
            out = subprocess.run(["git", "-C", root, "ls-files", "-z"] + extra + ["--"] + paths,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
            files += [f for f in out.decode().split("\0") if f.endswith(ext)]
        return files
    except (OSError, subprocess.CalledProcessError):
        files = []
        for p in paths:
            for d, _, names in os.walk(os.path.join(root, p)):
                files += [os.path.relpath(os.path.join(d, n), root) for n in names if n.endswith(ext)]
        return files


def read(root, rel):
    try:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def markers_in(root, files):
    """{id: [file:line, ...]}"""
    found = {}
    for rel in files:
        for n, line in enumerate(read(root, rel).split("\n"), 1):
            if "feature:" not in line:
                continue
            m = MARKER_RE.match(line)
            if not m:
                continue
            for fid in re.split(r"[,\s]+", m.group(1).strip()):
                if fid:
                    found.setdefault(fid, []).append("%s:%d" % (rel, n))
    return found


TYPE_RE = re.compile(r"\b(?:struct|class|enum|actor|protocol|extension|typealias)\s+([A-Z]\w*)")
WORD_RE = re.compile(r"\b[A-Z]\w*\b")


def ios_screens(root):
    """The SuslikUI files the iPhone app shows: those declaring (or extending) a type that iOS/App names, then the ones
    those name, and so on."""
    ui = {rel: read(root, rel) for rel in git_files(root, [SHARED_UI], (".swift",))}
    declares = {}
    for rel, text in ui.items():
        for t in TYPE_RE.findall(text):
            declares.setdefault(t, set()).add(rel)
    words = set()
    for rel in git_files(root, ["iOS/App"], (".swift",)):
        words |= set(WORD_RE.findall(read(root, rel)))
    reached, todo = set(), list(words)
    seen = set(words)
    while todo:
        w = todo.pop()
        for rel in declares.get(w, ()):
            if rel not in reached:
                reached.add(rel)
                for x in set(WORD_RE.findall(ui[rel])) - seen:
                    seen.add(x)
                    todo.append(x)
    return reached


def counts(platform, rel, ios_ui):
    if rel.startswith(SCREEN[platform]):
        return True
    return platform == "ios" and rel in ios_ui


def check(features, platform, root, internal=(), calls=None, strict_tests=False):
    """(errors, warnings, markers that count)"""
    errors, warnings = [], []
    by_id = {ft.get("id"): ft for ft in features}
    ios_ui = ios_screens(root) if platform == "ios" else set()
    found = markers_in(root, git_files(root, SCAN[platform], CODE_EXT))
    counted = {}
    for fid, places in sorted(found.items()):
        ft = by_id.get(fid)
        if ft is None:
            errors.append("%s: marker names unknown feature %r: add it to the registry (jagajaga/suslik suslik/features.yml, "
                          "then scripts/sync-features.sh) or fix the id" % (places[0], fid))
            continue
        for w in places:
            rel = w.rsplit(":", 1)[0]
            fork = FORK.get(platform)
            if fork and rel.startswith(fork):
                named = [f.strip() for f in (ft.get(platform + "_screen_in_fork") or "").split(",") if f.strip()]
                if rel[len(fork):] not in named:
                    errors.append("%s: marker for %r in Telegram X's code: it counts there only when the feature's "
                                  "`%s_screen_in_fork:` names this file (its screen is Telegram X's, changed by Suslik); "
                                  "otherwise put it on the screen under %s" % (w, fid, platform, " ".join(SCREEN[platform])))
                    continue
                if ft.get(platform) in HAS:
                    counted.setdefault(fid, []).append(w)
                else:
                    errors.append("%s: marker for %r but the registry says %s is %s: update the registry"
                                  % (w, fid, platform, ft.get(platform)))
                continue
            if not any(rel.startswith(s) for p in PLATFORMS for s in SCREEN[p]):
                errors.append("%s: marker for %r outside screen code: markers count only in %s; put it on the screen "
                              "that shows the feature" % (w, fid, " ".join(sorted({s for p in PLATFORMS for s in SCREEN[p]}))))
                continue
            shared = rel.startswith(SHARED_UI)
            here = ft.get(platform) in HAS
            sibling = next((o for o in PLATFORMS if o != platform and platform in REPO and REPO[o] == REPO[platform]), None)
            if not here and not (shared and ft.get(sibling) in HAS):
                errors.append("%s: marker for %r but the registry says %s is %s: update the registry"
                              % (w, fid, platform, ft.get(platform)))
            elif here and counts(platform, rel, ios_ui):
                counted.setdefault(fid, []).append(w)
    for ft in features:
        named = [f.strip() for f in (ft.get(platform + "_screen_in_fork") or "").split(",") if f.strip()]
        missing_files = [f for f in named if not any(w.startswith(FORK[platform] + f + ":") for w in counted.get(ft["id"], []))]
        if missing_files:
            errors.append("registry: %s names %s in `%s_screen_in_fork:` but no `// feature: %s` marks it there"
                          % (ft["id"], ", ".join(missing_files), platform, ft["id"]))
    where = " ".join(SCREEN[platform]) + (" and the SuslikUI views it opens" if platform == "ios" else "")
    for ft in features:
        fid = ft.get("id")
        if ft.get(platform) in HAS and fid not in counted:
            errors.append("registry: %s is %s on %s but no `// feature: %s` comment marks its screen in %s"
                          % (fid, ft[platform], platform, fid, where))
    if calls is not None:
        errors += check_calls(features, internal, platform, calls)
    tests = markers_in(root, git_files(root, TEST_PATHS[platform], TEST_EXT))
    for fid in sorted(tests):
        if fid not in by_id:
            errors.append("%s: test tagged with unknown feature %r" % (tests[fid][0], fid))
    untested = [ft["id"] for ft in features if ft.get(platform) == "done" and ft["id"] not in tests]
    if untested:
        msg = ("%s: %d feature(s) done here have no test tagged `// feature: <id>` in %s: %s"
               % (platform, len(untested), " ".join(TEST_PATHS[platform]), ", ".join(untested)))
        (errors if strict_tests else warnings).append(msg)
    return errors, warnings, counted


def read_calls(path):
    """[(entry, line)] from an app's gateway-calls file: `METHOD /path  # where`."""
    out = []
    with open(path, encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].strip()
            if line:
                out.append((line, n))
    return out


def check_calls(features, internal, platform, path):
    errors = []
    try:
        calls = read_calls(path)
    except OSError as e:
        return ["%s: cannot read the app's gateway calls: %s" % (path, e)]
    mapped = route_map(features, internal)
    by_id = {ft.get("id"): ft for ft in features}
    called = set()
    directs = {e: ft.get("id") for ft in features for e in direct_entries(ft)}
    for e, n in calls:
        where = "%s:%d" % (path, n)
        if DIRECT_RE.match(e):
            if e not in directs:
                errors.append("%s: %s is a direct call no feature names in `direct:`" % (where, e))
            else:
                called.add(directs[e])
            continue
        if not entry_ok(e) or split_entry(e)[0] == "*":
            errors.append("%s: %r is not `METHOD /path`" % (where, e))
            continue
        m, p = split_entry(e)
        owners = [fid for pat, fid in mapped if matches(pat, m, p)]
        if not owners:
            errors.append("%s: %s is not a gateway route in features.yml (a typo, or a route the gateway no longer serves)" % (where, e))
            continue
        feats = [fid for fid in owners if fid]
        called.update(feats)
        if feats and None not in owners and not any(by_id[f].get(platform) in HAS for f in feats):
            errors.append("%s: the %s app calls %s, which serves %s, %s here: update the registry (and its issue)"
                          % (where, platform, e, ", ".join(sorted(set(feats))),
                             ", ".join("%s is %s" % (f, by_id[f].get(platform)) for f in sorted(set(feats)))))
    for ft in features:
        if ft.get(platform) == "done" and gateway_entries(ft) and ft.get("id") not in called:
            errors.append("%s: %s is done on %s but the app calls none of its routes (%s): the registry or %s is wrong"
                          % (path, ft["id"], platform, ", ".join(gateway_entries(ft)), os.path.basename(path)))
    return errors


# ---- issues ---------------------------------------------------------------------------------------------------------

def deferrals(features, platforms=None):
    """{(repo, number): [(feature id, platform)]} for the given platforms (all when None)."""
    out = {}
    for ft in features:
        for p in PLATFORMS:
            if platforms and p not in platforms:
                continue
            for m in ISSUE_RE.finditer(ft.get(p + "_deferred") or ""):
                out.setdefault((m.group(1), int(m.group(2))), []).append((ft.get("id"), p))
    return out


def open_issues(repo):
    """{number} of the repo's open issues (not pull requests), through the GitHub API."""
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    nums, page = set(), 1
    while True:
        req = urllib.request.Request("https://api.github.com/repos/%s/issues?state=open&per_page=100&page=%d" % (repo, page),
                                     headers={"Accept": "application/vnd.github+json", "User-Agent": "suslik-features"})
        if tok:
            req.add_header("Authorization", "Bearer " + tok)
        with urllib.request.urlopen(req, timeout=20) as r:
            items = json.load(r)
        nums |= {i["number"] for i in items if "pull_request" not in i}
        if len(items) < 100:
            return nums
        page += 1


def check_issues(features, platforms=None, fetch=open_issues):
    errors = []
    refs = deferrals(features, platforms)
    for repo in sorted({r for r, _ in refs}):
        have = fetch(repo)
        for (r, num), who in sorted(refs.items()):
            if r == repo and num not in have:
                errors.append("%s#%d is not an open issue, but %s defer to it: reopen it, or land the feature and update "
                              "the registry" % (repo, num, ", ".join("%s (%s)" % w for w in who)))
    return errors


# ---- the vendored copy ----------------------------------------------------------------------------------------------

RANK = {"missing": 0, "partial": 1, "done": 2}
# What an app's pull request may change in its own platform's columns of a row (everything else must be main's).
OWN = ("", "_deferred", "_notes", "_screen_in_fork")


def compare_vendored(vendored, upstream, platforms, pull_request):
    """(errors, warnings): the app's vendored registry against jagajaga/suslik's main.

    Main is the truth for what has merged. An app's pull request lands a feature by flipping that feature's status in
    its own copy (missing or partial to done or partial, dropping its _deferred) in the same pull request as the code;
    `check` then holds the flipped rows to their markers, routes and tests. jagajaga/suslik's main takes the flip right
    after the merge (sync the registry there). So a row may differ from main only in this app's platforms' columns, and:
      - ahead of main (this copy says more is done): allowed on a pull request; on the app's main branch a warning
        until jagajaga/suslik's main has synced it;
      - behind main (main already says done, this branch's code doesn't have it yet, e.g. another pull request's
        feature): a warning on a pull request ("pending"), an error on the app's main branch.
    Any other difference (another platform, a title, routes, a row added or removed) is an error: sync."""
    errors, warnings = [], []
    up = {ft.get("id"): ft for ft in upstream}
    mine = {ft.get("id"): ft for ft in vendored}
    for fid in sorted(set(up) | set(mine)):
        a, b = mine.get(fid), up.get(fid)
        if a is None or b is None:
            errors.append("vendored features.yml %s %s, which jagajaga/suslik's main %s: run scripts/sync-features.sh"
                          % ("lacks" if a is None else "has", fid, "has" if a is None else "lacks"))
            continue
        own = {p + k for p in platforms for k in OWN}
        keys = (set(a) | set(b)) - own - {"_line"}
        other = sorted(k for k in keys if a.get(k) != b.get(k))
        if other:
            errors.append("vendored features.yml differs from jagajaga/suslik's main in %s (%s): run scripts/sync-features.sh"
                          % (fid, ", ".join(other)))
            continue
        for p in platforms:
            sa, sb = a.get(p), b.get(p)
            same = all(a.get(p + k) == b.get(p + k) for k in OWN)
            if same:
                continue
            if sa == sb:
                # the pull request's own progress on the row (its notes or its issue), not a status: sync main after it
                warnings.append("%s's %s notes or issue here differ from jagajaga/suslik's main: sync main's registry "
                                "once this lands" % (fid, p))
            elif sa not in RANK or sb not in RANK:
                errors.append("vendored features.yml makes %s %s on %s, main says %s: only missing, partial and done move "
                              "with an app's pull request" % (fid, sa, p, sb))
            elif RANK[sa] > RANK[sb]:
                if not pull_request:
                    warnings.append("%s is %s on %s here but %s on jagajaga/suslik's main: sync main's registry now "
                                    "(the flip landed with this app's code)" % (fid, sa, p, sb))
            else:
                msg = ("%s is %s on %s on jagajaga/suslik's main but %s in this branch's copy: pending, its code is not in "
                       "this branch" % (fid, sb, p, sa))
                (warnings if pull_request else errors).append(msg + ("" if pull_request else
                    "; on the main branch the copy must have it (merge its code, then sync)"))
    return errors, warnings


# ---- reports --------------------------------------------------------------------------------------------------------

def report(features, only=None):
    out = []
    for p in PLATFORMS:
        if only and p != only:
            continue
        gaps = [ft for ft in features if ft.get(p) in GAP]
        out.append("== %s: %d missing, %d partial ==" % (p, sum(ft[p] == "missing" for ft in gaps), sum(ft[p] == "partial" for ft in gaps)))
        for ft in sorted(gaps, key=lambda f: (f.get(p) != "missing", f["id"])):
            have = ", ".join("%s: %s" % (o, ft.get(o)) for o in PLATFORMS if o != p)
            out.append("  %-38s %-8s (%s)  %s" % (ft["id"], ft[p], have, ft.get("title", "")))
            note = ft.get("%s_notes" % p)
            if note:
                out.append("      note: %s" % note)
            out.append("      deferred: %s" % ft.get(p + "_deferred", ""))
        only_here = [ft["id"] for ft in features if ft.get(p) in HAS and any(ft.get(o) == "platform_specific" for o in PLATFORMS)]
        if only_here:
            out.append("  app-specific features it has: %s" % ", ".join(only_here))
        out.append("")
    for p in PLATFORMS:
        if not only or p == only:
            out.append("%s: %s" % (p, ", ".join("%s %d" % (s, sum(ft.get(p) == s for ft in features)) for s in STATUSES)))
    return "\n".join(out)


APP = {"android": "Android", "mac": "Mac", "ios": "iPhone"}


def table(features, platforms):
    """Markdown for an app's README: the counts, then every gap by id with its issue, then the app-specific features."""
    out = ["| App | done | partial | missing | not here on purpose |", "|---|---|---|---|---|"]
    for p in platforms:
        out.append("| %s | %s |" % (APP[p], " | ".join(str(sum(ft.get(p) == s for ft in features)) for s in STATUSES)))
    for p in platforms:
        out.append("")
        gaps = sorted((ft for ft in features if ft.get(p) in GAP), key=lambda f: (f[p] != "missing", f["id"]))
        if not gaps:
            out.append("**%s: no gaps.** Every feature another app has is here, or is app-specific." % APP[p])
            continue
        out.append("**%s: %d gap%s**, each with its issue:" % (APP[p], len(gaps), "" if len(gaps) == 1 else "s"))
        out.append("")
        for ft in gaps:
            refs = ", ".join("%s#%s" % m.groups() for m in ISSUE_RE.finditer(ft.get(p + "_deferred", "")))
            out.append("- `%s` %s (%s)" % (ft["id"], ft[p], refs))
    specific_ones = [ft for ft in features if any(ft.get(p) == "platform_specific" for p in PLATFORMS)]
    if specific_ones:
        out += ["", "App-specific on purpose (not gaps):", ""]
    for ft in specific_ones:
        specific = [p for p in PLATFORMS if ft.get(p) == "platform_specific"]
        if specific:
            why = ft.get("platform_specific", "")
            out.append("- `%s` (not on %s): %s" % (ft["id"], " or ".join(APP[p] for p in specific), why[:1].upper() + why[1:]))
    return "\n".join(out) + "\n"


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["lint", "routes", "check", "issues", "vendored", "report", "table", "ids"])
    ap.add_argument("--registry", default="features.yml")
    ap.add_argument("--platform", choices=PLATFORMS, action="append")
    ap.add_argument("--root", default=".")
    ap.add_argument("--server", help="a jagajaga/suslik checkout's suslik/ directory (lint, routes)")
    ap.add_argument("--calls", help="the app's list of gateway calls (check)")
    ap.add_argument("--strict-tests", action="store_true", help="a done feature without a tagged test is an error")
    ap.add_argument("--upstream", help="jagajaga/suslik main's features.yml (vendored)")
    ap.add_argument("--pull-request", action="store_true", help="vendored: checking a pull request, not the main branch")
    a = ap.parse_args(argv)
    plat = (a.platform or [None])[0]
    if a.cmd == "routes":
        if not a.server:
            ap.error("routes needs --server")
        for (m, p), where in sorted(server_routes(a.server).items(), key=lambda r: (r[0][1], r[0][0])):
            print("%-6s %-64s %s" % (m, p, where))
        return 0
    features, internal, errors = load(a.registry)
    errors += lint(features, a.registry, internal)
    warnings = []
    if a.cmd == "ids":
        for ft in features:
            print("\t".join([ft.get("id", "")] + [ft.get(p) or "" for p in PLATFORMS] + [ft.get("title", "")]))
        return 0
    if a.cmd == "report":
        print(report(features, plat))
        for e in errors:
            print("::warning::" + e)
        return 0
    if a.cmd == "table":
        sys.stdout.write(table(features, a.platform or list(PLATFORMS)))
        return 1 if errors else 0
    if a.cmd == "lint" and a.server:
        computed = []
        routes = server_routes(a.server, computed)
        errors += lint_routes(features, internal, routes, computed)
    if a.cmd == "issues":
        try:
            errors += check_issues(features, a.platform)
        except OSError as e:
            errors.append("cannot read the app repositories' issues from GitHub: %s" % e)
    if a.cmd == "vendored":
        if not (a.upstream and a.platform):
            ap.error("vendored needs --upstream and --platform")
        upstream, _, up_errors = load(a.upstream)
        errs, warnings = compare_vendored(features, upstream, a.platform, a.pull_request)
        errors += up_errors + errs
        if not errors:
            print("features: the vendored copy agrees with jagajaga/suslik's main%s"
                  % (" (%d row(s) differ in this app's columns)" % len(warnings) if warnings else ""))
    if a.cmd == "check":
        if not plat:
            ap.error("check needs --platform")
        errs, warnings, found = check(features, plat, a.root, internal, a.calls, a.strict_tests)
        errors += errs
        if not errors:
            n = sum(1 for ft in features if ft.get(plat) in HAS)
            print("features: %d features, %d done/partial on %s, all marked on its screens (%d markers)%s; registry rules hold"
                  % (len(features), n, plat, sum(len(v) for v in found.values()), ", gateway calls agree" if a.calls else ""))
    elif not errors:
        print("features: %d features, registry rules hold%s" % (len(features), {
            "lint": ", every gateway route mapped" if a.server else "", "issues": ", every deferral's issue is open"}.get(a.cmd, "")))
    for w in warnings:
        print("::warning::" + w)
    for e in errors:
        print("::error::" + e)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
