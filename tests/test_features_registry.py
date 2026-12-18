# SPDX-License-Identifier: AGPL-3.0-only
"""suslik/scripts/features.py: the feature registry's rules for three apps (Android, Mac, iPhone). Everything is a
temporary registry and a temporary tree; the real registry, and the gateway's real routes, must hold too. Each rule has
a case that breaks it, so a check that stops failing is caught here."""
import importlib.util
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent / "suslik"
spec = importlib.util.spec_from_file_location("features", ROOT / "scripts" / "features.py")
features = importlib.util.module_from_spec(spec)
spec.loader.exec_module(features)

A = "jagajaga/suslik-android#1"
M = "jagajaga/suslik-mac#2"


def registry(tmp_path, body, internal=""):
    p = tmp_path / "features.yml"
    p.write_text("version: 2\nfeatures:\n  - id: a.b\n    title: \"A\"\n" + body
                 + ("gateway_internal:\n" + internal if internal else ""))
    fs, inner, errs = features.load(str(p))
    return errs + features.lint(fs, str(p), inner), fs, inner


def test_the_registry_holds_and_maps_every_gateway_route():
    fs, inner, errs = features.load(str(ROOT / "features.yml"))
    assert errs + features.lint(fs, "features.yml", inner) == []
    assert features.lint_routes(fs, inner, features.server_routes(str(ROOT))) == []
    assert all(f.get(p) in features.STATUSES for f in fs for p in features.PLATFORMS)


def test_route_extraction_reads_the_gateway_and_the_meetings_service():
    routes = features.server_routes(str(ROOT))
    assert ("GET", "/api/v1/chats") in routes
    assert ("POST", "/api/v1/meetings/v1/voices/:pid/samples/:source/not") in routes  # behind the proxy
    assert ("GET", "/api/v1/secrets/selfadmin/:id/:what") in routes  # a template literal


@pytest.mark.parametrize("body, ok", [
    ("    android: done\n    mac: done\n    ios: done\n", True),
    ("    android: done\n    mac: done\n    ios: missing\n", False),  # a gap without its issue
    ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"%s iPhone\"\n" % M, True),
    ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"later\"\n", False),  # no issue
    ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"%s\"\n" % A, False),  # the wrong repo
    ("    android: done\n    mac: done\n    ios: partial\n", False),  # a partial is a gap too
    ("    android: done\n    mac: done\n    ios: partial\n    ios_deferred: \"%s\"\n" % M, True),
    ("    android: missing\n    mac: done\n    ios: done\n    android_deferred: \"%s\"\n" % A, True),
    ("    android: done\n    mac: done\n    ios: done\n    ios_deferred: \"%s\"\n" % M, False),  # nothing to defer
    ("    android: done\n    mac: done\n    ios: platform_specific\n", False),  # app-specific needs its reason
    ("    android: done\n    mac: done\n    ios: platform_specific\n    platform_specific: \"a tile\"\n", True),
    ("    android: done\n    mac: done\n    ios: done\n    platform_specific: \"x\"\n", False),
    ("    android: done\n    mac: done\n    ios: n/a\n", False),  # the old status is gone
    ("    android: done\n    mac: done\n    ios: missing\n    ios_by_design: \"never\"\n", False),  # so is by_design
    ("    android: missing\n    mac: missing\n    ios: missing\n    android_deferred: \"%s\"\n    mac_deferred: \"%s\"\n"
     "    ios_deferred: \"%s\"\n" % (A, M, M), False),  # on no app
    ("    android: missing\n    mac: missing\n    ios: missing\n    android_deferred: \"%s\"\n    mac_deferred: \"%s\"\n"
     "    ios_deferred: \"%s\"\n    gateway: \"POST /x\"\n" % (A, M, M), True),  # the apps are building it on the server's route
    ("    android: missing\n    mac: missing\n    ios: missing\n    android_deferred: \"%s\"\n    mac_deferred: \"%s\"\n"
     "    gateway: \"POST /x\"\n" % (A, M), False),  # building, but one app has no issue
    ("    android: missing\n    mac: missing\n    ios: platform_specific\n    platform_specific: \"x\"\n"
     "    android_deferred: \"%s\"\n    mac_deferred: \"%s\"\n    gateway: \"POST /x\"\n" % (A, M), True),  # built on the apps it belongs to
    ("    android: platform_specific\n    mac: missing\n    ios: platform_specific\n    platform_specific: \"x\"\n"
     "    mac_deferred: \"%s\"\n    gateway: \"POST /x\"\n" % M, True),  # a Mac-only feature being built
    ("    android: platform_specific\n    mac: missing\n    ios: platform_specific\n    platform_specific: \"x\"\n"
     "    mac_deferred: \"%s\"\n" % M, False),  # no routes: on no app
    ("    android: platform_specific\n    mac: missing\n    ios: platform_specific\n    platform_specific: \"x\"\n"
     "    gateway: \"POST /x\"\n", False),  # no issue
    ("    android: platform_specific\n    mac: platform_specific\n    ios: platform_specific\n    platform_specific: \"x\"\n"
     "    gateway: \"POST /x\"\n", False),  # on no app, ever
    ("    android: done\n    mac: done\n", False),  # no ios
    ("    android: done\n    mac: done\n    ios: done\n    gateway: \"GET /x, /y\"\n", False),  # no method
])
def test_only_app_specific_features_or_open_gaps_may_differ(tmp_path, body, ok):
    errs, _, _ = registry(tmp_path, body)
    assert (errs == []) == ok, errs


def test_internal_routes_say_why(tmp_path):
    body = "    android: done\n    mac: done\n    ios: done\n"
    assert registry(tmp_path, body, "  - \"GET /healthz\"  # monitors\n")[0] == []
    assert registry(tmp_path, body, "  - \"GET /healthz\"\n")[0] != []


@pytest.mark.parametrize("pattern, method, path, ok", [
    ("GET /api/v1/inbox/:id/open", "GET", "/api/v1/inbox/:id/open", True),
    ("GET /api/v1/inbox/:id/open", "GET", "/api/v1/inbox/42/open", True),
    ("GET /api/v1/inbox/:id/open", "POST", "/api/v1/inbox/:id/open", False),
    ("GET /api/v1/folders/suggestions", "GET", "/api/v1/folders/:id", False),  # a parameter is not a word
    ("GET /api/v1/folders/:id", "GET", "/api/v1/folders/suggestions", True),
    ("* /internal/*", "POST", "/internal/cards/1", True),
    ("* /internal/*", "POST", "/api/v1/internal", False),
    ("GET /api/v1/chats", "GET", "/api/v1/chats/1", False),
])
def test_route_matching(pattern, method, path, ok):
    assert features.matches(pattern, method, path) == ok


def test_every_gateway_route_is_mapped_and_every_mapped_route_exists(tmp_path):
    body = "    android: done\n    mac: done\n    ios: done\n    gateway: \"GET /api/v1/a\"\n"
    _, fs, inner = registry(tmp_path, body, "  - \"GET /healthz\"  # monitors\n")
    routes = {("GET", "/api/v1/a"): "src/a.js", ("GET", "/healthz"): "src/a.js"}
    assert features.lint_routes(fs, inner, routes) == []
    routes[("POST", "/api/v1/meetings/v1/voices/split")] = "meetings/server/app/main.py"  # new, unmapped
    errs = features.lint_routes(fs, inner, routes)
    assert len(errs) == 1 and "POST /api/v1/meetings/v1/voices/split" in errs[0]
    del routes[("GET", "/api/v1/a")]  # the feature names a route that is gone
    assert any("does not serve" in e for e in features.lint_routes(fs, inner, routes))


def tree(tmp_path, files):
    root = tmp_path / "repo"
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


TWO = ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"%s\"\n"
       "  - id: c.d\n    title: \"C\"\n    android: done\n    mac: done\n    ios: done\n" % M)
AND = "app/src/main/java/me/jagajaga/suslik/"


def test_android_markers_count_only_in_its_screens(tmp_path):
    _, fs, _ = registry(tmp_path, TWO)
    root = tree(tmp_path, {AND + "A.kt": "// feature: a.b, c.d\n"})
    assert features.check(fs, "android", str(root))[0] == []
    (root / AND / "A.kt").write_text("// feature: a.b\n")
    (root / "sus/src/main/java/me/jagajaga/suslik/core").mkdir(parents=True)
    (root / "sus/src/main/java/me/jagajaga/suslik/core/C.java").write_text("// feature: c.d\n")  # core, not a screen
    errs = features.check(fs, "android", str(root))[0]
    assert any("outside screen code" in e for e in errs) and any("c.d is done on android" in e for e in errs)
    tgx = root / "app/src/main/java/org/thunderdog/challegram/T.java"
    tgx.parent.mkdir(parents=True)
    tgx.write_text("// feature: c.d\n")  # Telegram X's code is not Suslik's screens either
    assert any("T.java" in e and "android_screen_in_fork" in e for e in features.check(fs, "android", str(root))[0])


def test_ios_markers_count_in_its_app_and_the_suslikui_views_it_opens(tmp_path):
    _, fs, _ = registry(tmp_path, TWO)
    root = tree(tmp_path, {
        "iOS/App/Root.swift": "struct Root: View { var body: some View { Shown() } }\n",
        "Sources/SuslikUI/Shown.swift": "// feature: c.d\nstruct Shown: View { var body: some View { Deeper() } }\n",
        "Sources/SuslikUI/Deeper.swift": "struct Deeper: View {}\n",
        "Sources/SuslikUI/MacOnly.swift": "// feature: a.b\nstruct MacOnly: View {}\n",  # the Mac's: fine in shared code
    })
    assert features.check(fs, "ios", str(root))[0] == []
    (root / "Sources/SuslikUI/Shown.swift").write_text("struct Shown: View { var body: some View { Deeper() } }\n")
    (root / "Sources/SuslikUI/Deeper.swift").write_text("// feature: c.d\nstruct Deeper: View {}\n")
    assert features.check(fs, "ios", str(root))[0] == []  # reached through Shown
    (root / "Sources/SuslikUI/Deeper.swift").write_text("struct Deeper: View {}\n")
    (root / "Sources/SuslikUI/MacOnly.swift").write_text("// feature: a.b, c.d\nstruct MacOnly: View {}\n")
    errs = features.check(fs, "ios", str(root))[0]  # only a view the iPhone never opens marks c.d
    assert len(errs) == 1 and "c.d is done on ios" in errs[0]
    (root / "Sources/SuslikKit").mkdir(parents=True)
    (root / "Sources/SuslikKit/Client.swift").write_text("// feature: c.d\n")
    assert any("outside screen code" in e for e in features.check(fs, "ios", str(root))[0])
    (root / "iOS/App/Root.swift").write_text("// feature: a.b, c.d\nstruct Root: View {}\n")  # claims what it lacks
    errs = features.check(fs, "ios", str(root))[0]
    assert any("iOS/App/Root.swift" in e and "'a.b'" in e for e in errs)


CALLS = ("    android: done\n    mac: done\n    ios: missing\n    ios_deferred: \"%s\"\n    gateway: \"GET /api/v1/a\"\n"
         "  - id: c.d\n    title: \"C\"\n    android: done\n    mac: done\n    ios: done\n    gateway: \"GET /api/v1/c/:id\"\n" % M)


def test_an_app_calls_only_what_it_has_and_calls_what_it_has(tmp_path):
    _, fs, inner = registry(tmp_path, CALLS, "  - \"GET /healthz\"  # monitors\n")
    calls = tmp_path / "calls.txt"
    calls.write_text("GET /api/v1/c/:id  # Screen.swift:1\nGET /healthz\n")
    assert features.check_calls(fs, inner, "ios", str(calls)) == []
    calls.write_text("GET /api/v1/c/:id\nGET /api/v1/a\n")  # calls a route of a feature it lacks
    errs = features.check_calls(fs, inner, "ios", str(calls))
    assert len(errs) == 1 and "a.b is missing" in errs[0]
    calls.write_text("GET /healthz\n")  # a feature done here, none of its routes called
    errs = features.check_calls(fs, inner, "ios", str(calls))
    assert len(errs) == 1 and "c.d is done on ios" in errs[0]
    calls.write_text("GET /api/v1/c/:id\nGET /api/v1/nope\n")  # not a route
    assert any("not a gateway route" in e for e in features.check_calls(fs, inner, "ios", str(calls)))


def test_done_features_need_a_tagged_test_warning_then_strict(tmp_path):
    _, fs, _ = registry(tmp_path, TWO)
    root = tree(tmp_path, {AND + "A.kt": "// feature: a.b, c.d\n", "app/src/test/AT.kt": "// feature: a.b\n"})
    errs, warns, _ = features.check(fs, "android", str(root))
    assert errs == [] and len(warns) == 1 and "c.d" in warns[0] and "a.b" not in warns[0].split(": ", 1)[1]
    errs, _, _ = features.check(fs, "android", str(root), strict_tests=True)
    assert len(errs) == 1 and "c.d" in errs[0]
    (root / "sus/src/test").mkdir(parents=True)
    (root / "sus/src/test/CT.java").write_text("// feature: c.d\n")
    assert features.check(fs, "android", str(root), strict_tests=True)[0] == []


def test_every_deferral_names_an_open_issue(tmp_path):
    _, fs, _ = registry(tmp_path, TWO)
    assert features.check_issues(fs, fetch=lambda repo: {2}) == []
    errs = features.check_issues(fs, fetch=lambda repo: {3})  # closed or never made
    assert len(errs) == 1 and "jagajaga/suslik-mac#2" in errs[0] and "a.b (ios)" in errs[0]


def test_the_readme_table_lists_every_gap_by_id(tmp_path):
    body = TWO + ("  - id: e.f\n    title: \"E\"\n    android: done\n    mac: platform_specific\n    ios: platform_specific\n"
                  "    platform_specific: \"a tile\"\n")
    _, fs, _ = registry(tmp_path, body)
    text = features.table(fs, ["mac", "ios"])
    assert "**Mac: no gaps.**" in text
    assert "- `a.b` missing (jagajaga/suslik-mac#2)" in text
    assert "- `e.f` (not on Mac or iPhone): A tile" in text


def test_a_route_the_reader_cannot_see_fails(tmp_path):
    srv = tmp_path / "srv"
    (srv / "src").mkdir(parents=True)
    (srv / "meetings/server/app").mkdir(parents=True)
    (srv / "src/a.js").write_text("api.get('/api/v1/a', h);\nconst p = '/api/v1/b';\napi.post(p, h);\n")
    (srv / "src/t.js").write_text("const T = [\n  ['post', '/api/v1/t/:id', f],\n];\nfor (const [method, p, f] of T) api[method](p, f);\n")
    (srv / "src/u.js").write_text("api[verb]('/api/v1/u', f);\n")  # bracket access without a table
    (srv / "meetings/server/app/main.py").write_text('@app.head("/v1/u/{sha}")\n@router.get("/v1/r")\n')
    computed = []
    routes = features.server_routes(str(srv), computed)
    assert ("GET", "/api/v1/a") in routes and ("HEAD", "/api/v1/meetings/v1/u/:sha") in routes
    assert ("POST", "/api/v1/t/:id") in routes  # a table registered in a loop
    assert [c.split(":")[0] for c in computed] == ["src/a.js", "src/u.js", "meetings/server/app/main.py"]
    assert len(features.lint_routes([], [], {}, computed)) == 3


def test_a_feature_drawn_by_telegram_x_is_marked_in_the_file_the_registry_names(tmp_path):
    body = TWO.replace("ios: done\n", "ios: done\n    android_screen_in_fork: \"ui/ChatsController.java\"\n", 1)
    errs, fs, _ = registry(tmp_path, body)
    assert errs == []
    tgx = "app/src/main/java/org/thunderdog/challegram/"
    root = tree(tmp_path, {AND + "A.kt": "// feature: a.b\n", tgx + "ui/ChatsController.java": "// feature: c.d\n"})
    assert features.check(fs, "android", str(root))[0] == []
    (root / tgx / "ui/Other.java").write_text("// feature: a.b\n")  # a fork file the registry does not name
    errs = features.check(fs, "android", str(root))[0]
    assert len(errs) == 1 and "ui/Other.java" in errs[0] and "android_screen_in_fork" in errs[0]
    (root / tgx / "ui/Other.java").write_text("\n")
    (root / tgx / "ui/ChatsController.java").write_text("\n")  # named, but not marked there
    assert any("names ui/ChatsController.java" in e for e in features.check(fs, "android", str(root))[0])
    errs, _, _ = registry(tmp_path, body.replace("android: done", "android: missing\n    android_deferred: \"%s\"" % A, 2))
    assert any("android_screen_in_fork" in e for e in errs)  # a fork screen for a feature Android lacks


def rows(tmp_path, name, ios, extra=""):
    p = tmp_path / name
    p.write_text("version: 2\nfeatures:\n  - id: a.b\n    title: \"A\"\n    android: done\n    mac: done\n    ios: %s\n%s"
                 % (ios, ("    ios_deferred: \"%s iPhone\"\n" % M) if ios != "done" else "") + extra)
    fs, _, errs = features.load(str(p))
    assert errs == []
    return fs


@pytest.mark.parametrize("mine, main, extra_mine, pr, n_err, n_warn", [
    ("missing", "missing", "", True, 0, 0),
    ("done", "missing", "", True, 0, 0),        # this pull request lands it: allowed, `check` holds it to its markers
    ("done", "missing", "", False, 0, 1),       # merged on the app's main: sync jagajaga/suslik's main
    ("missing", "done", "", True, 0, 1),        # main has it from another pull request: pending
    ("missing", "done", "", False, 1, 0),       # on the app's main branch: the copy must have it
    ("partial", "done", "", True, 0, 1),
])
def test_the_vendored_copy_may_differ_only_in_this_apps_status(tmp_path, mine, main, extra_mine, pr, n_err, n_warn):
    a, b = rows(tmp_path, "mine.yml", mine, extra_mine), rows(tmp_path, "main.yml", main)
    errs, warns = features.compare_vendored(a, b, ["mac", "ios"], pr)
    assert (len(errs), len(warns)) == (n_err, n_warn), (errs, warns)


def test_the_vendored_copy_may_not_touch_other_platforms_or_rows(tmp_path):
    main = rows(tmp_path, "main.yml", "missing")
    # another platform's status
    a = [dict(main[0], android="partial", android_deferred=A + " x")]
    assert features.compare_vendored(a, main, ["mac", "ios"], True)[0]
    # the same row's title
    assert features.compare_vendored([dict(main[0], title="B")], main, ["ios"], True)[0]
    # only the notes of this app, status unchanged: the pull request's progress, a warning to sync main
    assert features.compare_vendored([dict(main[0], ios_notes="x")], main, ["ios"], True) == ([], [
        "a.b's ios notes or issue here differ from jagajaga/suslik's main: sync main's registry once this lands"])
    # another app's notes
    assert features.compare_vendored([dict(main[0], mac_notes="x")], main, ["ios"], True)[0]
    # a row added or missing
    assert features.compare_vendored(main + [dict(main[0], id="a.c")], main, ["ios"], True)[0]
    assert features.compare_vendored([], main, ["ios"], True)[0]
    # platform_specific does not move with a pull request
    assert features.compare_vendored([dict(main[0], ios="platform_specific")], main, ["ios"], True)[0]


def test_vendored_command_exits_nonzero_on_the_main_branch_only(tmp_path):
    rows(tmp_path, "mine.yml", "missing")
    rows(tmp_path, "main.yml", "done")
    cmd = ["python3", str(ROOT / "scripts" / "features.py"), "vendored", "--registry", str(tmp_path / "mine.yml"),
           "--upstream", str(tmp_path / "main.yml"), "--platform", "ios"]
    assert subprocess.run(cmd + ["--pull-request"], capture_output=True).returncode == 0
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode != 0 and "pending" in r.stdout + r.stderr


def test_direct_calls_bypass_the_gateway_and_are_named_by_a_feature(tmp_path):
    """The circles narrowing path (`direct:`): `METHOD origin:/path`, origin asker or federation; an app may list a
    direct call only when some feature names it, and calling it counts for that feature."""
    body = ("    android: done\n    mac: done\n    ios: done\n    gateway: \"GET /api/v1/c/:id\"\n"
            "    direct: \"POST asker:/v1/narrow\"\n")
    errs, fs, inner = registry(tmp_path, body)
    assert errs == []
    calls = tmp_path / "calls.txt"
    calls.write_text("POST asker:/v1/narrow  # Narrow.kt:1\nGET /api/v1/c/:id\n")
    assert features.check_calls(fs, inner, "android", str(calls)) == []
    calls.write_text("POST federation:/v1/narrow\nGET /api/v1/c/:id\n")
    assert any("direct call no feature names" in e for e in features.check_calls(fs, inner, "android", str(calls)))
    for bad in ("POST /v1/narrow", "POST elsewhere:/v1/narrow", "POST asker:v1"):
        errs, _, _ = registry(tmp_path, body.replace("POST asker:/v1/narrow", bad))
        assert any("direct entry" in e for e in errs), bad
