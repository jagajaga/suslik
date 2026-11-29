# SPDX-License-Identifier: AGPL-3.0-only
"""Contacts and Calendar shown beside each other: they share a module and Google's connection, and nothing else."""
import io
import json
import pathlib
import shutil
import threading

import pytest

from test_today_jobs import BY_MODULES, GOLDEN, jobs, plain, running      # first: it sets the paths
from test_connector import wait_for
from test_extension_api import assert_shape
from test_shown_services import FOLDER, OLD, answers, ask, conn, everything, host  # noqa: F401

BOTH = ("calendar", "contacts")
JOB = "google-contacts"
ROOT = pathlib.Path(__file__).resolve().parent.parent


def rows(conn):  # noqa: F811
    return {e["id"]: e for e in conn.extensions()["extensions"] if e["id"] in BOTH}


def same(found, *names):
    return all(found["calendar"][n] == found["contacts"][n] for n in names)


def test_the_job_is_exactly_todays_and_still_calendars_modules():
    """Passes with and without the file."""
    found = jobs.load()
    assert plain(found[JOB]) == GOLDEN[JOB] and found[JOB].module == "calendar"
    for modules, names in BY_MODULES.items():
        assert (JOB in running(found, modules)) is (JOB in names) is ("calendar" in modules.split(","))


def test_the_script_still_writes_the_same_two_files():
    """Passes with and without the file. The script is read, not run."""
    text = (ROOT / "scripts" / "google-contacts.py").read_text()
    assert 'OUT = os.path.join(ROOT, "whatsapp-importer", "data", "google-contacts.json")' in text
    assert 'OUT_PEOPLE = os.path.join(ROOT, "data", "contacts.json")' in text


def test_the_whatsapp_import_also_updates_the_contacts_whatever_google_says():
    """Why the row's text mentions it. The scripts are read, not run. Passes with and without the file."""
    scripts = ROOT / "scripts"
    assert "python3 scripts/google-contacts.py ||" in (scripts / "whatsapp-import.sh").read_text()
    assert "MODULES" not in (scripts / "google-contacts.py").read_text()


def test_the_row_says_that_whatsapp_can_update_the_contacts():
    blurb = json.loads((FOLDER / "contacts" / "service.json").read_text())["blurb"]
    assert blurb.endswith("Even when this is off, they can still be updated, for example by WhatsApp imports or from Memory.")


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("modules", ["suslik,gmail,calendar", "suslik,gmail", "suslik,calendar", "suslik", "", None])
def test_both_rows_say_the_same_of_the_shared_connection(conn, host, modules, linked):  # noqa: F811
    host._settings.pop("MODULES")
    if modules is not None:
        host._settings["MODULES"] = modules
    if not linked:
        host._secrets.clear()
    found = rows(conn)
    assert set(found) == set(BOTH) and same(found, "state", "on", "detail", "actions", "signin", "accounts")
    for cid, row in found.items():
        assert_shape(row)
        assert row["actions"] == [] and ask(conn, "GET", f"/v1/ext/{cid}") == (200, row)


@pytest.mark.parametrize("parts", [
    [["calendar"]], [["contacts"]], [["gmail"]], [["calendar", "contacts"]], [["calendar"], ["contacts"]],
    [["calendar"], None], [None]])
def test_both_rows_have_the_usual_detail_whatever_the_access(conn, monkeypatch, parts):  # noqa: F811
    monkeypatch.setattr(conn, "_google_state", lambda: {"accounts": [{"label": "a", "parts": x} for x in parts]})
    found = rows(conn)
    assert set(found) == set(BOTH) and same(found, "state", "on") and found["calendar"]["state"] == "connected"
    assert {row["detail"] for row in found.values()} == {conn.SHOWN_DETAIL}


@pytest.mark.parametrize("first, then, state", [([], OLD, "needs_signin"), (OLD, [], "connected")])
def test_both_rows_of_one_reply_agree_when_the_accounts_change(conn, monkeypatch, first, then, state):  # noqa: F811
    reads = answers(conn, monkeypatch, first, then)
    assert {cid: row["state"] for cid, row in rows(conn).items()} == dict.fromkeys(BOTH, state) and len(reads) == 1


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("on", [True, False])
def test_both_rows_go_through_todays_google_switch_together(conn, host, on, ok):  # noqa: F811
    conn.settle_s = 0
    host._settings["MODULES"] = "suslik" if on else "suslik,gmail,calendar"
    was = rows(conn)
    if not ok:
        host.answers["render-openclaw.py"] = (1, "boom")
    host.hold = threading.Event()
    try:
        assert conn.switch("google", on) == {"started": True}
        wait_for(lambda: ("calendar" in host._settings["MODULES"].split(",")) is on)
        found = rows(conn)
        assert same(found, "state", "on", "detail") and found["contacts"]["state"] == "connecting"
        assert found["contacts"]["on"] is not on, "as before the switch"
    finally:
        host.hold.set()
    wait_for(lambda: conn.busy is None)
    found = rows(conn)
    assert conn.switched["google"]["ok"] is ok and same(found, "state", "on", "detail")
    if ok:
        assert found["contacts"]["state"] == ("connected" if on else "off")
    else:
        assert found == was


@pytest.mark.parametrize("layout", ["legacy", None])
def test_neither_row_is_on_another_layout(conn, host, layout):  # noqa: F811
    host._settings.pop("STACK_LAYOUT")
    if layout:
        host._settings["STACK_LAYOUT"] = layout
    assert rows(conn) == {}
    assert [ask(conn, "GET", f"/v1/ext/{cid}")[0] for cid in BOTH] == [501, 501]


@pytest.mark.parametrize("how", ["missing", "half written", "another shape", "a folder"])
@pytest.mark.parametrize("bad", BOTH)
def test_one_that_cannot_be_used_leaves_the_other_as_it_was(conn, host, tmp_path, bad, how):  # noqa: F811
    other, = set(BOTH) - {bad}
    want = rows(conn)[other]
    folder = tmp_path / "shown"
    shutil.copytree(FOLDER, folder)
    conn.SHOWN_DIR, path = str(folder), folder / bad / "service.json"
    text = path.read_text()
    if how == "missing":
        shutil.rmtree(folder / bad)
    else:
        path.unlink()
        if how == "a folder":
            path.mkdir()
        else:
            path.write_text(text[:30] if how == "half written" else json.dumps({**json.loads(text), "runs": []}))
    before = everything(conn, host, tmp_path)
    assert rows(conn) == {other: want} and ask(conn, "GET", f"/v1/ext/{other}") == (200, want)
    body = b'{"on": true}'
    assert ask(conn, "PUT", f"/v1/ext/{bad}", io.BytesIO(body), str(len(body)))[0] == 404
    assert ask(conn, "PUT", f"/v1/ext/{other}")[0] == 501, "its body is not read"
    assert everything(conn, host, tmp_path) == before


@pytest.mark.parametrize("there", [True, False], ids=["file there", "no file"])
@pytest.mark.parametrize("method, path, body", [
    ("PUT", "/v1/modules/{}", b'{"on": true}'), ("PUT", "/v1/modules/{}", b'{"on": false}'),
    ("GET", "/v1/logins/{}", b""), ("POST", "/v1/logins/{}", b"{}"), ("DELETE", "/v1/logins/{}", b""),
    ("POST", "/v1/logins/{}/input", b"{}"), ("POST", "/v1/connectors/{}/approve", b'{"digest": "x"}'),
    ("POST", "/v1/connectors/{}/oauth", b'{"device": "1", "redirect": "https://example.invalid/cb"}'),
    ("POST", "/v1/connectors/{}/token", b'{"token": "invented"}'), ("GET", "/v1/connectors/proposals/{}", b""),
    ("DELETE", "/v1/connectors/proposals/{}", b""), ("DELETE", "/v1/custom/{}", b""), ("GET", "/v1/keys/{}", b""),
    ("POST", "/v1/google/{}", b"{}")])
def test_no_other_route_knows_the_row(conn, host, tmp_path, method, path, body, there):  # noqa: F811
    """As any id they do not know, with and without the file. A custom server may have this name; none does here."""
    folder = tmp_path / "shown"
    shutil.copytree(FOLDER, folder)
    if not there:
        shutil.rmtree(folder / "contacts")
    conn.SHOWN_DIR = str(folder)
    assert ("contacts" in rows(conn)) is there
    before = everything(conn, host, tmp_path)
    got = []
    for cid in ("contacts", "nothing-here"):
        status, answer = ask(conn, method, path.format(cid), io.BytesIO(body), str(len(body)))
        got.append((status, answer["code"]))
        assert everything(conn, host, tmp_path) == before
    assert got[0] == got[1] and 400 <= got[0][0] < 500
