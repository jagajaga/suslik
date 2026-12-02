# SPDX-License-Identifier: AGPL-3.0-only
"""Settings > Updates, the connector's side (scripts/updates_view.py): the running release is read live from the
checkout, the newest release and the change logs from update-check's file, and the state is honest when the check
never ran, failed or stopped running. The gateway's side: suslik/test/updates.test.js."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import updates_view as uv  # noqa: E402

NOW = 1_800_000_000.0


def rel(v, **kw):
    return {"version": v, "date": "2026-11-30", "new": [], "fixed": [], "security": [], **kw}


def checkout(tmp_path, tag):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "tag.gpgSign=false", "-c", "commit.gpgSign=false"]
    subprocess.run([*git, "init", "-q", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    subprocess.run([*git, "-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "x"], check=True, capture_output=True)
    if tag:
        subprocess.run([*git, "-C", str(tmp_path), "tag", tag], check=True, capture_output=True)
        subprocess.run([*git, "-C", str(tmp_path), "tag", tag + "-rc1"], check=True, capture_output=True)   # never counts
    return str(tmp_path)


def status(latest="1.3.0", releases=None, checked=NOW - 3600, **comp):
    return {"checked_at": checked, "components": {"suslik": {"running": "1.1.0", "latest": latest,
                                                              "releases": releases or [], **comp}}}


def test_a_server_behind_lists_what_came_after_its_release_newest_first(tmp_path):
    root = checkout(tmp_path, "v1.2.0")       # updated since the check, which still says 1.1.0
    releases = [rel("v1.2.0", new=["Two"]), rel("v1.3.0", new=["Three"], security=["Patched"]), rel("v1.1.0"), {"version": "bad"}]
    v = uv.view(root, status(releases=releases), NOW)
    assert (v["running"], v["latest"], v["newer"], v["problem"]) == ("v1.2.0", "v1.3.0", True, None)
    assert [r["version"] for r in v["changes"]] == ["v1.3.0"] and v["changes"][0]["security"] == ["Patched"]
    assert v["current"]["new"] == ["Two"]
    assert v["checkedAt"] == int(NOW - 3600) and len(v["commit"]) >= 4
    assert v["updateNow"] == {"available": False, "detail": ""}       # no placeholder text in the apps


def test_up_to_date_has_no_changes_but_says_what_the_release_brought(tmp_path):
    v = uv.view(checkout(tmp_path, "v1.3.0"), status(releases=[rel("v1.3.0", fixed=["One"])]), NOW)
    assert (v["newer"], v["changes"], v["current"]["fixed"]) == (False, [], ["One"])


def test_the_state_says_when_the_check_never_ran_failed_or_stopped(tmp_path):
    root = checkout(tmp_path, "v1.3.0")
    assert uv.view(root, {}, NOW)["problem"] == "never_checked"
    assert uv.view(root, {}, NOW)["latest"] is None and uv.view(root, {}, NOW)["newer"] is False
    assert uv.view(root, status(error="HTTPError: HTTP Error 502: Bad Gateway"), NOW)["problem"] == "check_failed"
    assert uv.view(root, status(error="URLError: down", unreachable=True), NOW)["problem"] is None   # offline: nothing to do
    assert uv.view(root, status(checked=NOW - 4 * 86400), NOW)["problem"] == "check_failed"
    assert uv.view(root, status(latest="?"), NOW)["latest"] is None


def test_a_checkout_before_any_release_is_untagged_and_behind(tmp_path):
    v = uv.view(checkout(tmp_path, None), status(releases=[rel("v1.3.0"), rel("v1.2.0")]), NOW)
    assert (v["running"], v["newer"], v["current"]) == ("untagged", True, None)
    assert [r["version"] for r in v["changes"]] == ["v1.3.0", "v1.2.0"]


def test_the_status_file_is_read_where_update_check_writes_it(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    assert uv.status_file() == str(tmp_path / "update-status.json")
    assert uv.load_status(uv.status_file()) == {}
    (tmp_path / "update-status.json").write_text('{"checked_at": 5}')
    assert uv.load_status(uv.status_file()) == {"checked_at": 5}
