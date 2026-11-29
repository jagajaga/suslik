# SPDX-License-Identifier: AGPL-3.0-only
"""The Gmail import's row, beside Calendar's: they share Google's connection, but each follows its own module. It needs
Calendar's reader and its tests' helpers. The host is a fake, everything is invented or in a temporary directory, and
nothing is started."""
import io
import json
import shutil
import threading

import pytest

from test_connector import wait_for
from test_extension_api import assert_shape
from test_shown_services import C, FOLDER, FakeHost, OLD, TOKEN, answers, ask, conn, everything, host, row  # noqa: F401

GMAIL, CAL = "gmail", "calendar"
UNREADABLE = "Its state can't be read right now."


def both(conn):  # noqa: F811
    return {e["id"]: e for e in conn.extensions()["extensions"] if e["id"] in (GMAIL, CAL)}


def linked_as(conn, monkeypatch, *parts):  # noqa: F811
    monkeypatch.setattr(conn, "_google_state", lambda: {"accounts": [{"label": "a", "parts": x} for x in parts]})


# ── the file ─────────────────────────────────────────────────────────────────────────────────────
def test_the_file_is_only_the_import():
    """Mutants: the title "Gmail"; "new mail"; the sentence about off left out; its module calendar."""
    assert json.loads((FOLDER / GMAIL / "service.json").read_text()) == {
        "id": "gmail", "version": 1, "title": "Gmail import",
        "blurb": "Only the import: mail its filter keeps can become notes and be added to memory. Even when this is off, "
                 "an import can still start, for example from Memory. This doesn't show whether the assistant or other "
                 "features can use Gmail.",
        "icon": {"sf": "envelope", "material": "mail"}, "order": 80, "module": "gmail", "connection": "google"}


# ── what the row says ────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("modules", ["suslik,gmail,calendar", "suslik,gmail", "suslik,calendar", "suslik", "", None])
def test_each_row_follows_its_own_module(conn, host, modules, linked):  # noqa: F811
    """Mutant: Gmail's module is calendar."""
    host._settings.pop("MODULES")
    if modules is not None:
        host._settings["MODULES"] = modules
    if not linked:
        host._secrets.clear()
    found = both(conn)
    assert set(found) == {GMAIL, CAL}
    for cid, e in found.items():
        on = modules is not None and cid in modules.split(",")
        state = "unavailable" if modules is None else "off" if not on else "connected" if linked else "needs_signin"
        assert (e["state"], e["on"], e["actions"]) == (state, on, [])
        assert e["detail"] == (UNREADABLE if modules is None else conn.SHOWN_DETAIL)


def test_the_row_is_read_only_and_the_same_everywhere_it_is_given(conn):  # noqa: F811
    e = row(conn, GMAIL)
    assert_shape(e)
    assert (e["actions"], e["accounts"], e["runs"], e["stores"], e["settings"], e["needs"]) == ([], [], [], [], [], [])
    assert (e["signin"], e["memory"], e["backup"], e["account"]) == ({"ways": [], "login": None}, None, None, None)
    assert ask(conn, "GET", f"/v1/ext/{GMAIL}") == (200, e)
    assert e in ask(conn, "GET", "/v1/ext")[1]["extensions"] and e in conn.state()["extensions"]
    assert all(GMAIL not in (a.get("extensions") or []) for a in conn.extensions()["accounts"]), "no account lists it"


@pytest.mark.parametrize("parts", [[["gmail"]], [["calendar"]], [["contacts"], ["calendar"]], [["calendar"], ["gmail"]],
                                   [["calendar"], None], [None], [[]]])
def test_the_row_says_nothing_of_access_whatever_is_recorded(conn, monkeypatch, parts):  # noqa: F811
    """What was recorded can be old, and drafts-only access is recorded as gmail too: the row makes no claim either
    way. Mutant: put back a line about access."""
    linked_as(conn, monkeypatch, *parts)
    e = row(conn, GMAIL)
    assert (e["state"], e["on"], e["detail"]) == ("connected", True, conn.SHOWN_DETAIL)
    assert "access" not in e["detail"] + e["blurb"]


@pytest.mark.parametrize("modules", ["suslik", "suslik,calendar"])
def test_off_is_shown_with_what_it_does_not_stop(conn, host, modules):  # noqa: F811
    """Memory's run now and the assistant's Google service don't follow Gmail's module alone."""
    host._settings["MODULES"] = modules
    e = row(conn, GMAIL)
    assert (e["state"], e["on"], e["detail"]) == ("off", False, conn.SHOWN_DETAIL)
    for words in ("its own schedule is turned off, but runs may still start", "other features may still use"):
        assert words in e["detail"]
    assert "Even when this is off, an import can still start" in e["blurb"]
    assert len(e["detail"]) <= 300 and len(e["blurb"]) <= 300, "the gateway cuts longer texts"


# ── the shared read, and settings that can't be read ─────────────────────────────────────────────
@pytest.mark.parametrize("first, then, state", [([], OLD, "needs_signin"), (OLD, [], "connected")])
def test_both_rows_of_one_reply_use_one_read(conn, monkeypatch, first, then, state):  # noqa: F811
    reads = answers(conn, monkeypatch, first, then)
    assert {e["state"] for e in both(conn).values()} == {state} and len(reads) == 1


@pytest.mark.parametrize("modules, left", [("suslik,calendar", {GMAIL: "off"}), ("suslik,gmail", {CAL: "off"}),
                                           ("suslik,gmail,calendar", {}), ("suslik", {GMAIL: "off", CAL: "off"})])
def test_a_failed_read_leaves_out_only_the_rows_that_need_it(conn, host, monkeypatch, modules, left):  # noqa: F811
    """Mutant: a row that can't be read becomes off."""
    host._settings["MODULES"] = modules
    answers(conn, monkeypatch, OSError("no"))
    assert {cid: e["state"] for cid, e in both(conn).items()} == left


def test_unread_settings_never_look_like_off(conn, host):  # noqa: F811
    kept = dict(host._settings)
    host._settings = {}
    assert both(conn) == {} and ask(conn, "GET", f"/v1/ext/{GMAIL}")[0] == 501, "the layout was never known"
    host._settings = kept
    assert row(conn, GMAIL)["state"] == "connected"
    host._settings = {}
    e = row(conn, GMAIL)
    assert (e["state"], e["detail"]) == ("unavailable", UNREADABLE)


@pytest.mark.parametrize("layout", ["legacy", None])
def test_there_is_no_row_on_another_layout(conn, host, layout):  # noqa: F811
    host._settings.pop("STACK_LAYOUT")
    if layout:
        host._settings["STACK_LAYOUT"] = layout
    assert both(conn) == {} and ask(conn, "GET", f"/v1/ext/{GMAIL}")[0] == 501


# ── today's Google switch ────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("before", ["suslik", "suslik,calendar", "suslik,gmail", "suslik,gmail,calendar"])
def test_both_rows_go_through_todays_google_switch(conn, host, before, ok):  # noqa: F811
    """A switch on that fails puts MODULES back, but the scheduler could have seen `gmail` in between. So `off` is
    still shown with "runs may still start"."""
    on = before != "suslik,gmail,calendar"
    conn.settle_s, host._settings["MODULES"] = 0, before
    was = both(conn)
    if not ok:
        host.answers["render-openclaw.py"] = (1, "boom")
    host.hold = threading.Event()
    try:
        assert conn.switch("google", on) == {"started": True}
        wait_for(lambda: ({GMAIL, CAL} <= set(host._settings["MODULES"].split(","))) is on)
        for cid, e in both(conn).items():
            assert (e["state"], e["on"]) == ("connecting", cid in before.split(","))
            assert e["detail"] == conn.state()["busy"]["message"]
    finally:
        host.hold.set()
    wait_for(lambda: conn.busy is None)
    found = both(conn)
    assert conn.switched["google"]["ok"] is ok
    if ok:
        assert {(e["state"], e["on"]) for e in found.values()} == {("connected", True) if on else ("off", False)}
    else:
        assert found == was
    assert all(e["detail"] == conn.SHOWN_DETAIL for e in found.values())


@pytest.mark.parametrize("modules, mine", [("suslik,gmail", "connected"), ("suslik,calendar", "off")])
def test_todays_google_off_still_does_nothing_with_only_one_module_on(conn, host, modules, mine):  # noqa: F811
    """As today. Mutant: the row offers a switch of its own."""
    host._settings["MODULES"] = modules
    assert conn.switch("google", False) == {"started": False} and conn.busy is None
    assert (host._settings["MODULES"], list(host.ran)) == (modules, [])
    assert row(conn, GMAIL)["state"] == mine


# ── nothing changes through it ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("modules", ["suslik,gmail,calendar", "suslik,calendar"])
@pytest.mark.parametrize("body", [b'{"on": true}', b'{"on": false}', b'{"memory": {"on": false}}', b"", b"not json", b"[]"])
def test_every_change_is_refused_and_no_body_is_read(conn, host, tmp_path, modules, body):  # noqa: F811
    """Mutant: the row answers PUT."""
    host._settings["MODULES"] = modules
    row(conn, GMAIL)
    before = everything(conn, host, tmp_path)
    for method in ("PUT", "POST", "DELETE"):
        for path in ("", "/signin", "/accounts/old", "/run/gmail-incremental", "/upload"):
            given = io.BytesIO(body)
            status, answer = ask(conn, method, f"/v1/ext/{GMAIL}{path}", given, str(len(body)))
            assert (status, answer["code"], given.tell()) == (501, "not_enabled", 0), (method, path)
    assert everything(conn, host, tmp_path) == before


@pytest.mark.parametrize("there", [True, False], ids=["file there", "no file"])
@pytest.mark.parametrize("method, path, body", [
    ("PUT", "/v1/modules/{}", b'{"on": true}'), ("PUT", "/v1/modules/{}", b'{"on": false}'),
    ("GET", "/v1/logins/{}", b""), ("POST", "/v1/logins/{}", b"{}"), ("DELETE", "/v1/logins/{}", b""),
    ("POST", "/v1/logins/{}/input", b"{}"), ("POST", "/v1/connectors/{}/approve", b'{"digest": "x"}'),
    ("POST", "/v1/connectors/{}/oauth", b'{"device": "1", "redirect": "https://example.invalid/cb"}'),
    ("POST", "/v1/connectors/{}/token", b'{"token": "invented"}'), ("DELETE", "/v1/custom/{}", b""),
    ("GET", "/v1/keys/{}", b""), ("POST", "/v1/google/{}", b"{}")])
def test_no_other_route_knows_the_row(conn, host, tmp_path, method, path, body, there):  # noqa: F811
    """As any id they do not know, although a module is also called gmail. A custom server may have this name; none
    does here. Memory's own routes are the gateway's and don't use the row."""
    folder = tmp_path / "shown"
    shutil.copytree(FOLDER, folder)
    if not there:
        shutil.rmtree(folder / GMAIL)
    conn.SHOWN_DIR = str(folder)
    assert (row(conn, GMAIL) is not None) is there
    before, got = everything(conn, host, tmp_path), []
    for cid in (GMAIL, "nothing-here"):
        status, answer = ask(conn, method, path.format(cid), io.BytesIO(body), str(len(body)))
        got.append((status, answer["code"]))
        assert everything(conn, host, tmp_path) == before
    assert got[0] == got[1] and 400 <= got[0][0] < 500


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("on", [True, False])
def test_todays_google_switch_does_the_same_with_and_without_the_file(tmp_path, on, ok):
    seen = []
    for name in ("without", "with"):
        host = FakeHost(secrets=TOKEN, settings={"STACK_LAYOUT": "hardened",  # noqa: F811
                                                "MODULES": "suslik" if on else "suslik,gmail,calendar"})
        conn = C.Connector(host, state_dir=str(tmp_path / name / "connect"), log=lambda text: None,  # noqa: F811
                           more_dir=str(tmp_path / name / "state"))
        folder = tmp_path / name / "shown"
        shutil.copytree(FOLDER, folder)
        if name == "without":
            shutil.rmtree(folder / GMAIL)
        conn.SHOWN_DIR, conn.settle_s = str(folder), 0
        if not ok:
            host.answers["render-openclaw.py"] = (1, "boom")
        assert conn.switch("google", on) == {"started": True}
        wait_for(lambda: conn.busy is None)
        assert (row(conn, GMAIL) is not None) is (name == "with")
        seen.append((host._settings, host._secrets, host.ran, host.made, host.fetched, conn.switched, row(conn)))
    assert seen[0] == seen[1] and seen[0][5]["google"]["ok"] is ok
