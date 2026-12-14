# SPDX-License-Identifier: AGPL-3.0-only
"""Settings > Updates always says what changed: "What's new in this build" from the `Changelog:` lines of the
commits a development build runs (scripts/changelog.py whats_new, baked by ship-release, read by
scripts/updates_view.py), and no "couldn't check" line when the releases are merely private or the host offline.
When the repository is public, the anonymous check works again: shown against a fake GitHub on localhost."""
import datetime
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import changelog  # noqa: E402
import updates_view as uv  # noqa: E402

_spec = importlib.util.spec_from_file_location("update_check_wn", os.path.join(ROOT, "scripts", "update-check.py"))
uc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(uc)

NOW = 1_800_000_000.0
# Without a release tag, whats_new covers the last two weeks counted from the real today (git log --since), so a
# commit in an untagged test repository must be dated relative to today. A fixed date falls out of the window two
# weeks later and the test breaks on every branch at once.
RECENT = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "tag.gpgSign=false", "-c", "commit.gpgSign=false"]


def repo(path, commits):
    """commits: (date, message, tag | None), oldest first."""
    subprocess.run([*GIT, "init", "-q", "-b", "main", str(path)], check=True, capture_output=True)
    for date, message, tag in commits:
        env = {**os.environ, "GIT_AUTHOR_DATE": f"{date}T12:00:00Z", "GIT_COMMITTER_DATE": f"{date}T12:00:00Z"}
        subprocess.run([*GIT, "-C", str(path), "commit", "-q", "--allow-empty", "-m", message], check=True, capture_output=True, env=env)
        if tag:
            subprocess.run([*GIT, "-C", str(path), "tag", tag], check=True, capture_output=True)
    return str(path)


BODY = "feat(chat): pin chats (#7)\n\nLong developer text.\n\n**Tests**: many.\n\n"


def test_a_changelog_line_is_its_whole_paragraph_and_none_is_left_out():
    wrapped = BODY + "Changelog: You can pin a chat\nto the top of the list.\n\nAfter it."
    assert changelog.paragraph(wrapped) == "You can pin a chat to the top of the list."
    assert changelog.paragraph(BODY + "Changelog: \n\nChangelog: Second one") == "Second one"    # a blank template line
    assert changelog.paragraph(BODY + "Changelog: Чаты открываются быстрее,\nдаже без сети.") == "Чаты открываются быстрее, даже без сети."
    assert changelog.paragraph(BODY + "Changelog: One\n- a list item") == "One"
    assert changelog.paragraph(BODY) == ""
    # the release notes use the whole paragraph too
    assert changelog.user_changes([("feat(x): y", "Changelog: You can pin\na chat")])["new"] == ["You can pin a chat"]


def test_whats_new_groups_by_day_newest_first_since_the_release_with_the_words_untouched(tmp_path):
    root = repo(tmp_path / "r", [
        ("2026-11-20", "feat(a): released\n\nChangelog: Before the release", "v1.2.0"),
        ("2026-11-28", "feat(b): one\n\nChangelog: You can pin a chat\nto the top.", None),
        ("2026-11-28", "fix(c): two\n\nChangelog: none", None),
        ("2026-11-28", "ci: three", None),                                          # no line: nobody sees it
        ("2026-11-30", "fix(d): four\n\nChangelog: Заметки открываются сразу, even offline", None),
        ("2026-11-30", "feat(e): five\n\nChangelog: lowercase start stays as written. Two sentences.", None),
        ("2026-11-30", "feat(f): again\n\nChangelog: You can pin a chat to the top.", None),   # a repeat: once, newest
    ])
    w = changelog.whats_new("HEAD", cwd=root)
    assert w["since"] == "v1.2.0" and len(w["commit"]) >= 7
    assert w["days"] == [
        {"date": "2026-11-30", "items": ["You can pin a chat to the top.", "Lowercase start stays as written. Two sentences.",
                                         "Заметки открываются сразу, even offline"]},
    ]


def test_without_a_release_whats_new_is_the_last_two_weeks(tmp_path):
    from datetime import date, timedelta
    old, new = (date.today() - timedelta(days=40)).isoformat(), date.today().isoformat()
    root = repo(tmp_path / "r", [(old, "feat: old\n\nChangelog: Long ago", None),
                                 (new, "feat: new\n\nChangelog: Today's change", "v0.9.0-setup.1")])   # pre-releases do not count
    w = changelog.whats_new("HEAD", cwd=root)
    assert w["since"] is None and w["days"] == [{"date": new, "items": ["Today's change"]}]


def test_the_cli_writes_the_file_ship_release_bakes(tmp_path):
    root = repo(tmp_path / "r", [(RECENT, "feat: x\n\nChangelog: You can do x", None)])
    out = tmp_path / "w.json"
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "changelog.py"), "--whats-new", "HEAD", "--out", str(out)],
                   cwd=root, check=True, capture_output=True)
    assert json.loads(out.read_text())["days"][0]["items"] == ["You can do x"]


def status(error=None, latest="?", checked=NOW - 9 * 3600, unreachable=False):
    comp = {"running": "untagged", "latest": latest, "releases": []}
    if error:
        comp.update(error=error, unreachable=unreachable)
    return {"checked_at": checked, "components": {"suslik": comp}}


@pytest.fixture(autouse=True)
def fresh_cache():
    uv._WHATS_NEW.clear()


def test_a_development_build_says_what_it_brought_and_no_couldnt_check_for_a_private_repo(tmp_path):
    root = repo(tmp_path / "r", [(RECENT, "feat: x\n\nChangelog: You can pin a chat", None)])
    v = uv.view(root, status(error="HTTPError: HTTP Error 404: Not Found", unreachable=True), NOW)   # the live server today
    assert v["running"] == "untagged" and v["problem"] is None
    assert v["whatsNew"] == {"since": None, "days": [{"date": RECENT, "items": ["You can pin a chat"]}]}
    # a real failure, one recorded before update-check said which, or a check that stopped running, is still said
    assert uv.view(root, status(error="JSONDecodeError: Expecting value"), NOW)["problem"] == "check_failed"
    assert uv.view(root, status(error="HTTPError: HTTP Error 404: Not Found"), NOW)["problem"] == "check_failed"
    assert uv.view(root, status(error="x", unreachable=True, checked=NOW - 4 * 86400), NOW)["problem"] == "check_failed"


def test_update_check_tells_an_unreachable_repository_from_a_failure():
    err = uc.urllib.error
    assert uc.unreachable(err.HTTPError("u", 404, "Not Found", {}, None))
    assert uc.unreachable(err.URLError("Temporary failure in name resolution"))
    assert uc.unreachable(TimeoutError()) and uc.unreachable(ConnectionRefusedError())
    assert not uc.unreachable(err.HTTPError("u", 502, "Bad Gateway", {}, None))
    assert not uc.unreachable(ValueError("Expecting value"))


def test_the_baked_copy_wins_when_it_is_for_the_running_commit(tmp_path):
    root = repo(tmp_path / "r", [(RECENT, "feat: x\n\nChangelog: From git", None)])
    head = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    baked = tmp_path / "r" / ".git" / uv.BAKED
    baked.write_text(json.dumps({"commit": "0000000", "since": None, "days": [{"date": RECENT, "items": ["Stale"]}]}))
    assert uv.view(root, status(), NOW)["whatsNew"]["days"][0]["items"] == ["From git"]
    uv._WHATS_NEW.clear()
    baked.write_text(json.dumps({"commit": head, "since": "v1.0.0", "days": [{"date": RECENT, "items": ["Baked", ""]},
                                                                              {"date": "bad", "items": ["x"]}]}))
    assert uv.view(root, status(), NOW)["whatsNew"] == {"since": "v1.0.0", "days": [{"date": RECENT, "items": ["Baked"]}]}


def test_a_release_keeps_its_release_notes_and_has_nothing_new_on_top(tmp_path):
    root = repo(tmp_path / "r", [("2026-11-20", "feat: x\n\nChangelog: In the release", "v1.3.0")])
    rel = {"version": "v1.3.0", "date": "2026-11-20", "new": ["In the release"], "fixed": [], "security": []}
    s = {"checked_at": NOW - 3600, "components": {"suslik": {"latest": "1.3.0", "releases": [rel]}}}
    v = uv.view(root, s, NOW)
    assert (v["running"], v["problem"], v["current"]["new"]) == ("v1.3.0", None, ["In the release"])
    assert v["whatsNew"] == {"since": "v1.3.0", "days": []}


ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
 <entry><title>v1.4.0</title>
  <link rel="alternate" type="text/html" href="https://github.com/jagajaga/suslik/releases/tag/v1.4.0"/>
  <content type="html">What's new</content></entry>
</feed>"""


@pytest.fixture
def fake_github():
    """A GitHub on localhost: the repository answers 404 to anonymous reads until it is public."""
    state = {"public": False, "auth": []}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state["auth"].append(self.headers.get("Authorization"))
            if state["public"] and self.path == "/jagajaga/suslik/releases.atom":
                body = ATOM.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", state
    srv.shutdown()


def test_private_releases_say_nothing_and_public_ones_are_read_anonymously(monkeypatch, fake_github, tmp_path):
    base, state = fake_github
    monkeypatch.setattr(uc, "GITHUB_WEB", base)
    monkeypatch.setattr(uc, "GITHUB_API", base)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    uc._CACHE.clear()
    with pytest.raises(uc.urllib.error.HTTPError) as e:
        uc.github_releases("jagajaga/suslik")
    error = f"{type(e.value).__name__}: {e.value}"
    assert error == "HTTPError: HTTP Error 404: Not Found" and uc.unreachable(e.value)   # what the live server's file holds
    root = repo(tmp_path / "r", [(RECENT, "feat: x\n\nChangelog: You can pin a chat", None)])
    assert uv.view(root, status(error=error, unreachable=uc.unreachable(e.value)), NOW)["problem"] is None
    state["public"] = True
    uc._CACHE.clear()
    assert [r["tag_name"] for r in uc.github_releases("jagajaga/suslik")] == ["v1.4.0"]
    assert set(state["auth"]) == {None}                                     # never a token


def test_no_coming_soon_text_ships_in_the_updates_screen(tmp_path):
    """The owner banned placeholder text: the server's own parts of Settings > Updates never say "coming soon",
    and the update-now note is empty until updating from the app exists."""
    for rel in ("scripts/updates_view.py", "suslik/src/updates.js", "scripts/changelog.py"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            assert "coming soon" not in f.read().lower(), rel
    root = repo(tmp_path / "r", [(RECENT, "feat: x\n\nChangelog: You can pin a chat", None)])
    assert uv.view(root, status(), NOW)["updateNow"] == {"available": False, "detail": ""}


def test_untagged_test_repositories_are_dated_relative_to_today():
    """Guard for the two-week window: every repo() call in this file whose commits carry no release tag dates them
    relative to today, never with a fixed ISO date (a fixed date silently expires two weeks after it was written)."""
    import ast
    with open(os.path.abspath(__file__), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and getattr(call.func, "id", "") == "repo" and len(call.args) == 2
                and isinstance(call.args[1], ast.List)):
            continue
        rows = [r for r in call.args[1].elts if isinstance(r, ast.Tuple) and len(r.elts) == 3]
        tagged = any(isinstance(r.elts[2], ast.Constant) and isinstance(r.elts[2].value, str)
                     and r.elts[2].value[:1] == "v" and "-" not in r.elts[2].value for r in rows)
        fixed = [r.elts[0].value for r in rows if isinstance(r.elts[0], ast.Constant)]
        assert tagged or not fixed, f"line {call.lineno}: an untagged test repository uses fixed dates {fixed}"
