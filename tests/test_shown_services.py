# SPDX-License-Identifier: AGPL-3.0-only
"""Services shown before they move (connectors/shown, scripts/shown_services.py and their rows in
scripts/connector.py): what a file may hold, what each row says, and that a row changes nothing. The host is a fake,
everything is invented or in a temporary directory, and nothing is started: requests go to the handler directly."""
import io
import json
import os
import pathlib
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "scripts"), os.path.join(ROOT, "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

import connectors_registry as r  # noqa: E402
import shown_services as shown  # noqa: E402
from test_connector import C, FakeHost, wait_for  # noqa: E402
from test_extension_api import assert_shape  # noqa: E402

FOLDER = pathlib.Path(ROOT, "connectors", "shown")
FILES = {p.parent.name: json.loads(p.read_text()) for p in sorted(FOLDER.glob("*/service.json"))}
CAL = "calendar"
TOKEN = {"GOOGLE_REFRESH_TOKEN_OLD": "1//invented"}


@pytest.fixture
def host():
    return FakeHost(secrets=TOKEN, settings={"STACK_LAYOUT": "hardened", "MODULES": "suslik,gmail,calendar"})


@pytest.fixture
def conn(host, tmp_path):
    logs = []
    c = C.Connector(host, state_dir=str(tmp_path / "connect"), log=logs.append, more_dir=str(tmp_path / "state"))
    c.logs = logs
    return c


class Unread:
    """A request body that must not be read."""

    def read(self, *a):
        raise AssertionError("the body was read")


def ask(conn, method, path, body=Unread(), length="9"):
    """(status, answer) of the connector's own handler, without a server."""
    handler = C.make_handler(conn, lambda: "t0ken")
    h, out = object.__new__(handler), []
    h.headers = {"authorization": "Bearer t0ken", "content-length": length}
    h.path, h.rfile = path, body
    h._send = lambda status, answer: out.append((status, answer))
    h._route(method)
    (answer,) = out
    return answer


def row(conn, cid=CAL):
    return next((e for e in conn.extensions()["extensions"] if e["id"] == cid), None)


def everything(conn, host, tmp_path):
    """Every file there is, and all that the fake host and the connector hold."""
    files = {str(p): p.read_bytes() for p in sorted(tmp_path.rglob("*")) if p.is_file()}
    return (files, dict(host._settings), dict(host._secrets), list(host.ran), list(host.made), list(host.replaced),
            list(host.http_calls), conn.busy, dict(conn.switched), dict(conn.logins), dict(conn.applies))


def taken():
    cat = r.catalogue(r.Roots())
    return {d["id"] for d in cat.extensions + cat.destinations}


# ── what a file may hold ─────────────────────────────────────────────────────────────────────────
def test_every_shipped_file_is_used():
    found, problems = shown.read(str(FOLDER), taken(), set(C.installer.MODULES), C.MODULES)
    assert problems == [] and FILES and [s.id for s in found] == sorted(FILES)
    assert all(hasattr(C.Connector, f"_{s.connection}_state") for s in found)


def written(tmp_path, change):
    d = json.loads(json.dumps(FILES[CAL]))
    change(d)
    (tmp_path / CAL).mkdir()
    (tmp_path / CAL / shown.FILE).write_text(json.dumps(d))
    return shown.read(str(tmp_path), taken(), set(C.installer.MODULES), C.MODULES)


@pytest.mark.parametrize("field", sorted(FILES[CAL]))
def test_a_missing_field_leaves_the_row_out(tmp_path, field):
    found, problems = written(tmp_path, lambda d: d.pop(field))
    assert found == [] and len(problems) == 1


@pytest.mark.parametrize("change", [
    {"runs": []}, {"legacy": {"module": CAL}}, {"module": "whatsapp"}, {"module": "nothing"}, {"connection": "nothing"},
    {"id": "other"}, {"version": 2}, {"version": True}, {"order": "60"}, {"title": ""}, {"icon": {"sf": "calendar"}},
    {"icon": {"sf": "a", "material": "b", "x": "c"}}], ids=json.dumps)
def test_a_file_of_another_shape_is_left_out(tmp_path, change):
    found, problems = written(tmp_path, lambda d: d.update(change))
    assert found == [] and len(problems) == 1


@pytest.mark.parametrize("cid", ["google", "gmail", *sorted(taken())[:1]])
def test_what_is_there_already_keeps_its_id(tmp_path, cid):
    """A connection, another module and a description."""
    (tmp_path / cid).mkdir()
    (tmp_path / cid / shown.FILE).write_text(json.dumps({**FILES[CAL], "id": cid}))
    found, problems = shown.read(str(tmp_path), taken(), set(C.installer.MODULES), C.MODULES)
    assert found == [] and len(problems) == 1


def test_one_unusable_file_leaves_out_only_its_row(tmp_path):
    for name, text in (("aa-partial", '{"id": "aa-par'), ("bb-deep", "[" * 10000), ("cc-long", " " * 20000),
                       ("dd-list", "[]"), (CAL, json.dumps(FILES[CAL]))):
        (tmp_path / name).mkdir()
        (tmp_path / name / shown.FILE).write_text(text)
    (tmp_path / "ee-empty").mkdir()
    found, problems = shown.read(str(tmp_path), taken(), set(C.installer.MODULES), C.MODULES)
    assert [s.id for s in found] == [CAL] and len(problems) == 5


def test_a_file_that_cannot_be_read_leaves_out_only_its_row(tmp_path, monkeypatch):
    """Refused, a folder, and a link to itself."""
    for name in (CAL, "refused", "folder", "link"):
        (tmp_path / name).mkdir()
    (tmp_path / CAL / shown.FILE).write_text(json.dumps(FILES[CAL]))
    (tmp_path / "folder" / shown.FILE).mkdir()
    (tmp_path / "link" / shown.FILE).symlink_to(shown.FILE)
    (tmp_path / "refused" / shown.FILE).write_text(json.dumps({**FILES[CAL], "id": "refused"}))

    def opened(path, *a, **kw):
        if os.path.basename(os.path.dirname(path)) == "refused":
            raise PermissionError(13, "no")
        return open(path, *a, **kw)
    monkeypatch.setattr(shown, "open", opened, raising=False)
    found, problems = shown.read(str(tmp_path), taken(), set(C.installer.MODULES), C.MODULES)
    assert [s.id for s in found] == [CAL] and len(problems) == 3


# ── it is no description, and nothing has moved ──────────────────────────────────────────────────
def test_the_folder_is_none_of_the_descriptions_and_its_ids_are_nowhere_in_them():
    """Mutant: `shown` as one of Roots."""
    roots = r.Roots()
    for folder in (roots.catalog, roots.platform, roots.destinations):
        folder = pathlib.Path(folder)
        assert FOLDER != folder and FOLDER not in folder.parents and folder not in FOLDER.parents
    cat = r.catalogue(roots)
    assert cat.refused == [] and not set(FILES) & {d["id"] for d in cat.extensions + cat.destinations}
    with open(os.path.join(ROOT, "connectors", "catalog.json"), encoding="utf-8") as f:
        assert not set(FILES) & {e["id"] for e in json.load(f)["extensions"]}


def test_no_shipped_description_came_out_of_a_module():
    """Only the reviewed plan of the second release may change this."""
    cat = r.catalogue(r.Roots())
    assert [d["id"] for d in cat.extensions + cat.destinations if (d.get("legacy") or {}).get("module")] == []


# ── what a row says ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("modules, linked, state, on", [
    ("suslik,gmail,calendar", True, "connected", True), ("suslik,calendar", True, "connected", True),
    ("suslik,calendar", False, "needs_signin", True), ("suslik,gmail", True, "off", False),
    ("suslik", False, "off", False), ("", True, "off", False), (None, True, "unavailable", False)])
def test_the_row_follows_modules_and_the_linked_accounts(conn, host, modules, linked, state, on):
    host._settings.pop("MODULES")
    if modules is not None:
        host._settings["MODULES"] = modules
    if not linked:
        host._secrets.clear()
    found = row(conn)
    assert (found["state"], found["on"], found["actions"]) == (state, on, [])
    assert found["detail"] == ("Its state can't be read right now." if modules is None else conn.SHOWN_DETAIL)
    assert_shape(found)
    assert ask(conn, "GET", f"/v1/ext/{CAL}") == (200, found)
    assert found in ask(conn, "GET", "/v1/ext")[1]["extensions"]


@pytest.mark.parametrize("parts", [[None], [["gmail"]], [["gmail"], None], [["gmail"], ["gmail", CAL]], [[]]])
def test_the_detail_is_the_same_whatever_access_is_recorded(conn, monkeypatch, parts):
    monkeypatch.setattr(conn, "_google_state", lambda: {"accounts": [{"label": "a", "parts": x} for x in parts]})
    found = row(conn)
    assert (found["state"], found["detail"]) == ("connected", conn.SHOWN_DETAIL)


CHECKED = {"at": 1, "ok": True, "accounts": [{"label": "old", "email": "", "token": {"ok": True, "message": ""},
                                              "apis": {cid: {"state": "ok", "count": 1} for cid in (CAL, "contacts")}}]}


def google_notes(tmp_path, text):
    """The connector's own file about Google, as `text`."""
    (tmp_path / "connect").mkdir(exist_ok=True)
    (tmp_path / "connect" / "google.json").write_text(text)


@pytest.mark.parametrize("labels, notes", [
    pytest.param(["old"], {"accounts": {"old": {"parts": ["gmail"]}}}, id="stale"),
    pytest.param(["old"], {"accounts": {"old": {"parts": ["gmail"]}}, "check": CHECKED}, id="an old check said ok"),
    pytest.param(["old"], {"accounts": {"old": {"linkedAt": 1}}}, id="no list in the note"),
    pytest.param(["old"], {"accounts": {"old": {"parts": []}}}, id="an empty list"),
    pytest.param(["old"], {"accounts": {"old": {"parts": "calendar contacts"}}}, id="text, not a list"),
    pytest.param(["old"], {"accounts": {"old": {"parts": ["auth/calendar", "auth/contacts", 7]}}}, id="unknown names"),
    pytest.param(["old", "home"], {"accounts": {"old": {"parts": ["gmail"]}, "home": {"parts": []}}},
                 id="several without"),
    pytest.param(["old", "home"], {"accounts": {"old": {"parts": ["gmail"]}, "home": {"parts": [CAL, "contacts"]}}},
                 id="several, one with"),
    pytest.param(["old", "home"], {"accounts": {"old": {"parts": ["gmail"]}}}, id="several, one with no note"),
    pytest.param(["old"], {"accounts": {"old": {"parts": [CAL, "contacts"]}}}, id="with"),
    pytest.param(["old"], {"accounts": {"old": "damaged"}}, id="a damaged note"),
    pytest.param(["old"], "{", id="a damaged file"),
    pytest.param([], {"accounts": {"old": {"parts": ["gmail"]}}, "check": CHECKED}, id="no accounts")])
def test_the_rows_say_nothing_of_access_whatever_the_saved_notes_hold(conn, host, tmp_path, labels, notes):
    """The notes can be old, damaged or another account's, so they show no access. They are read as they are."""
    host._secrets = {f"GOOGLE_REFRESH_TOKEN_{label.upper()}": "1//invented" for label in labels}
    google_notes(tmp_path, notes if isinstance(notes, str) else json.dumps(notes))
    found = {cid: row(conn, cid) for cid in FILES}
    before = everything(conn, host, tmp_path)
    for cid, shown_row in found.items():
        assert (shown_row["state"], shown_row["on"]) == ("connected" if labels else "needs_signin", True)
        assert shown_row["detail"] == conn.SHOWN_DETAIL
        assert "1//invented" not in json.dumps(shown_row)
        assert ask(conn, "GET", f"/v1/ext/{cid}") == (200, shown_row)
    assert everything(conn, host, tmp_path) == before and host.http_calls == [], "no change, and Google is not asked"


def test_a_label_used_again_for_another_account_says_nothing_of_access(conn, host, tmp_path):
    """Unlinking leaves the note, so the next account with that label gets the first one's list."""
    google_notes(tmp_path, json.dumps({"accounts": {"old": {"parts": ["gmail"], "linkedAt": 1}}, "check": CHECKED}))
    for token, address, state in (("1//first", "first@example.com", "connected"), (None, "", "needs_signin"),
                                  ("1//second", "second@example.com", "connected")):
        host.set_secrets({"GOOGLE_REFRESH_TOKEN_OLD": token})
        host._settings["GMAIL_ACCOUNTS"] = f"old={address}" if address else ""
        for cid in FILES:
            found = row(conn, cid)
            assert (found["state"], found["detail"]) == (state, conn.SHOWN_DETAIL)
            assert "1//" not in json.dumps(found) and "@example.com" not in json.dumps(found)


def test_a_list_that_cannot_be_read_still_leaves_out_the_rows(conn, tmp_path):
    """As before: reading the accounts itself fails, whatever the rows say."""
    google_notes(tmp_path, json.dumps({"accounts": {"old": {"parts": None}}}))
    assert [row(conn, cid) for cid in FILES] == [None] * len(FILES)
    for cid in FILES:
        status, answer = ask(conn, "GET", f"/v1/ext/{cid}")
        assert (status, answer["code"]) == (501, "not_enabled")


@pytest.mark.parametrize("before", [{"suslik"}, {"suslik", CAL}, None])
def test_during_its_modules_switch_the_row_is_connecting_and_then_follows_modules(conn, host, before):
    conn.busy = {"id": "google", "on": True, "at": 1, "modules": ("gmail", CAL), "before": before, "message": "Switching…"}
    found = row(conn)
    assert (found["state"], found["detail"], found["on"]) == ("connecting", "Switching…", CAL in (before or ()))
    assert_shape(found)
    conn.busy = {**conn.busy, "modules": ("whatsapp",)}
    assert row(conn)["state"] == "connected"
    conn.busy, host._settings["MODULES"] = None, "suslik"             # undone
    assert row(conn)["state"] == "off"


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("on", [True, False])
def test_the_row_during_and_after_a_real_google_switch(conn, host, on, ok):
    conn.settle_s = 0
    host._settings["MODULES"] = "suslik" if on else "suslik,gmail,calendar"
    was = row(conn)
    if not ok:
        host.answers["render-openclaw.py"] = (1, "boom")
    host.hold = threading.Event()
    try:
        assert conn.switch("google", on) == {"started": True}
        wait_for(lambda: (CAL in host._settings["MODULES"].split(",")) is on)
        found = row(conn)
        assert (found["state"], found["on"]) == ("connecting", not on), "MODULES may still be undone"
        assert found["detail"] == conn.state()["busy"]["message"]
    finally:
        host.hold.set()
    wait_for(lambda: conn.busy is None)
    assert conn.switched["google"]["ok"] is ok
    assert row(conn) == was if not ok else (row(conn)["state"], row(conn)["on"]) == (("connected", True) if on else ("off", False))


def test_a_switch_that_starts_or_ends_while_the_settings_are_read_is_connecting(conn, host, monkeypatch):
    busy = {"id": "google", "on": True, "at": 1, "modules": (CAL,), "before": set(), "message": "Switching…"}
    for switches in ([None, busy], [busy, None]):
        left = list(switches)
        with monkeypatch.context() as m:
            m.setattr(conn, "_switch_now", lambda: left.pop(0))
            assert row(conn)["state"] == "connecting"


def test_off_is_shown_with_what_it_does_not_stop(conn, host):
    """Memory's "run now" does not look at MODULES, and the assistant's Google service follows either Google module."""
    for modules in ("suslik", "suslik,gmail"):
        host._settings["MODULES"] = modules
        for cid in (cid for cid, d in FILES.items() if d["module"] not in modules.split(",")):
            found = row(conn, cid)
            assert (found["state"], found["on"]) == ("off", False)
            assert found["detail"] == (
                "Connected means an account is linked. Off means its own schedule is turned off, but runs may still start, "
                "for example from Memory, and other features may still use its data or a linked account. "
                "Sign-in and the shared switch are under Connections.")
            assert len(found["detail"]) <= 300, "the gateway cuts longer texts"


# ── the layout ───────────────────────────────────────────────────────────────────────────────────
def test_rows_are_only_on_the_standard_layout_as_last_read(conn, host, monkeypatch):
    def unreadable():
        raise OSError("no")
    kept = dict(host._settings)
    host._settings = {}
    assert row(conn) is None and ask(conn, "GET", f"/v1/ext/{CAL}")[0] == 501, "never known"
    host._settings = dict(kept)
    assert row(conn)["state"] == "connected"
    host._settings = {}
    assert row(conn)["state"] == "unavailable", "an empty read changes nothing"
    with monkeypatch.context() as m:
        m.setattr(host, "settings", unreadable)
        assert conn._shown_rows(conn._shown().values())[0]["state"] == "unavailable"
    for layout in ("legacy", None):
        host._settings = {k: v for k, v in {**kept, "STACK_LAYOUT": layout}.items() if v is not None}
        assert row(conn) is None and ask(conn, "GET", f"/v1/ext/{CAL}")[0] == 501
        host._settings = {}
        assert row(conn) is None


# ── nothing changes ──────────────────────────────────────────────────────────────────────────────
PATHS = ("", "/signin", "/signin/input", "/signin/setup/redirects", "/accounts/old", "/run/export", "/upload", "/x/y/z")


@pytest.mark.parametrize("layout", ["hardened", "legacy", None])
@pytest.mark.parametrize("cid", sorted(FILES))
def test_every_change_is_refused_before_its_body_is_read_and_changes_nothing(conn, host, tmp_path, monkeypatch, cid, layout):
    """Mutants: PUT on goes to set_ext_on; the body is read before the check."""
    host._settings["STACK_LAYOUT"] = layout or ""
    if layout is None:
        host._settings = {}

    def never(*a, **kw):
        raise AssertionError("a change was started")
    for where, name in ((conn.more.registry, "set_ext_on"), (conn.more.registry, "set_on"), (conn, "switch"),
                        (conn, "switch_module"), (conn, "run_job"), (conn, "start_login")):
        monkeypatch.setattr(where, name, never)

    before = everything(conn, host, tmp_path)
    for method in ("GET", "PUT", "POST", "DELETE"):
        for path in PATHS:
            status, answer = ask(conn, method, f"/v1/ext/{cid}{path}")
            if (method, path, layout) == ("GET", "", "hardened"):
                assert status == 200 and answer["actions"] == []
            else:
                assert (status, answer["code"]) == (501, "not_enabled"), (method, path)
    assert everything(conn, host, tmp_path) == before


@pytest.mark.parametrize("body", [b'{"on": true}', b'{"memory": {"on": false}}', b"", b"not json", b"[]"])
def test_no_body_of_a_refused_request_is_read(conn, body):
    for method in ("PUT", "POST", "DELETE"):
        given = io.BytesIO(body)
        assert ask(conn, method, f"/v1/ext/{CAL}", given, str(len(body)))[0] == 501
        assert given.tell() == 0


@pytest.mark.parametrize("cid", sorted(FILES))
@pytest.mark.parametrize("method, path, body", [
    ("PUT", "/v1/connectors/{}", b'{"on": true}'), ("PUT", "/v1/connectors/{}", b'{"memory": true}'),
    ("DELETE", "/v1/connectors/{}", b""), ("POST", "/v1/more/{}", b'{"values": {}}'), ("DELETE", "/v1/more/{}", b"")])
def test_the_older_routes_refuse_it_as_any_id_they_do_not_know(conn, host, tmp_path, cid, method, path, body):
    before = everything(conn, host, tmp_path)
    got = [ask(conn, method, path.format(x), io.BytesIO(body), str(len(body))) for x in (cid, "nothing-here")]
    assert got[0] == got[1] and 400 <= got[0][0] < 500
    assert everything(conn, host, tmp_path) == before


@pytest.mark.parametrize("on", [True, False])
def test_the_connections_own_switch_does_the_same_with_and_without_the_rows(tmp_path, on):
    """/v1/modules/google, as on main."""
    seen = []
    for name, folder in (("with", str(FOLDER)), ("without", str(tmp_path / "nowhere"))):
        host = FakeHost(secrets=TOKEN, settings={"STACK_LAYOUT": "hardened",
                                                "MODULES": "suslik" if on else "suslik,gmail,calendar"})
        conn = C.Connector(host, state_dir=str(tmp_path / name / "connect"), log=lambda text: None,
                           more_dir=str(tmp_path / name / "state"))
        conn.SHOWN_DIR = folder
        assert (row(conn) is not None) is (name == "with")
        body = json.dumps({"on": on}).encode()
        answer = ask(conn, "PUT", "/v1/modules/google", io.BytesIO(body), str(len(body)))
        wait_for(lambda: conn.busy is None)
        seen.append((answer, host._settings, host._secrets, host.ran, conn.switched))
    assert seen[0] == seen[1] and seen[0][0] == (200, {"started": True}) and seen[0][4]["google"]["ok"]


@pytest.mark.parametrize("text", [None, "{", "[]"])
def test_an_id_whose_file_cannot_be_used_is_one_that_is_not_known_and_changes_nothing(conn, host, tmp_path, text):
    """Every route looks the id up before it does anything; only then could a body that was read matter."""
    conn.SHOWN_DIR = str(tmp_path / "shown")
    (tmp_path / "shown" / CAL).mkdir(parents=True)
    if text is not None:
        (tmp_path / "shown" / CAL / shown.FILE).write_text(text)
    body = b'{"on": true, "way": "oauth2", "values": {}}'
    conn.extensions()
    before = everything(conn, host, tmp_path)
    for method in ("GET", "PUT", "POST", "DELETE"):
        for path in PATHS:
            got = [ask(conn, method, f"/v1/ext/{x}{path}", io.BytesIO(body), str(len(body))) for x in (CAL, "nothing-here")]
            assert got[0] == got[1] and got[0][0] == 404, (method, path)
    assert everything(conn, host, tmp_path) == before


# ── when something cannot be read ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", [None, "def read(", "x = 1\n", "def read(*a):\n    raise RuntimeError\n"])
def test_a_reader_that_cannot_be_used_leaves_everything_else_and_is_tried_again(conn, tmp_path, monkeypatch, text):
    real, path = C._load, tmp_path / "reader.py"
    if text is not None:
        path.write_text(text)
    with monkeypatch.context() as m:
        m.setattr(C, "_load", lambda name, rel: real(name, str(path) if rel.endswith("shown_services.py") else rel))
        for _ in range(2):
            assert conn.extensions() == conn.ext.overview()
        assert len([x for x in conn.logs if x.startswith("shown services:")]) == 1
    assert row(conn)["state"] == "connected"


def test_a_missing_folder_or_a_failing_row_leaves_everything_else(conn, tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(conn, "SHOWN_DIR", str(tmp_path / "nowhere"))
        assert conn.extensions() == conn.ext.overview()
    with monkeypatch.context() as m:
        m.setattr(conn, "_shown_row", lambda *a: 1 / 0)
        assert conn.extensions() == conn.ext.overview()
        assert ask(conn, "GET", f"/v1/ext/{CAL}")[0] == 501
    with monkeypatch.context() as m:
        m.setattr(conn, "_shown_rows", lambda *a: 1 / 0)
        assert conn.extensions() == conn.ext.overview()
    rows = conn.extensions()["extensions"]
    assert rows[:-len(FILES)] == conn.ext.overview()["extensions"], "its own rows come first, unchanged"


# ── one read of the accounts for all the rows of a reply ─────────────────────────────────────────
OLD = [{"label": "a", "parts": None}]


def only(conn, tmp_path, *ids):
    """Only these services, all made from Calendar's file."""
    folder = tmp_path / "some"
    for cid in ids:
        (folder / cid).mkdir(parents=True)
        (folder / cid / shown.FILE).write_text(json.dumps({**FILES[CAL], "id": cid}))
    conn.SHOWN_DIR = str(folder)


def answers(conn, monkeypatch, *each):
    """What each read of the accounts gives (the last one again after that); returns the reads so far."""
    reads = []

    def state():
        reads.append(each[min(len(reads), len(each) - 1)])
        if isinstance(reads[-1], Exception):
            raise reads[-1]
        return {"accounts": reads[-1]}
    monkeypatch.setattr(conn, "_google_state", state)
    return reads


def two(conn):
    return {e["id"]: e for e in conn.extensions()["extensions"] if e["id"] in (CAL, "invented")}


@pytest.mark.parametrize("first, then, state", [([], OLD, "needs_signin"), (OLD, [], "connected")])
def test_rows_of_one_reply_agree_when_the_accounts_change(conn, tmp_path, monkeypatch, first, then, state):
    only(conn, tmp_path, CAL, "invented")
    reads = answers(conn, monkeypatch, first, then)
    assert {cid: e["state"] for cid, e in two(conn).items()} == {CAL: state, "invented": state}
    assert len(reads) == 1
    now = "connected" if then else "needs_signin"
    assert {e["state"] for e in two(conn).values()} == {now} and len(reads) == 2, "the next reply reads again"


@pytest.mark.parametrize("parts", [[CAL], ["invented"], [], None])
def test_rows_of_one_reply_use_the_same_read_whatever_access_it_has(conn, tmp_path, monkeypatch, parts):
    """A second read would find no account, and say so."""
    only(conn, tmp_path, CAL, "invented")
    reads = answers(conn, monkeypatch, [{"label": "a", "parts": parts}], [])
    assert {cid: (e["state"], e["detail"]) for cid, e in two(conn).items()} == {
        cid: ("connected", conn.SHOWN_DETAIL) for cid in (CAL, "invented")}
    assert len(reads) == 1


@pytest.mark.parametrize("each, shown_first", [((OSError("no"), OLD), False), ((OLD, OSError("no")), True)])
def test_a_failed_read_never_leaves_out_only_one_row(conn, tmp_path, monkeypatch, each, shown_first):
    only(conn, tmp_path, CAL, "invented")
    reads = answers(conn, monkeypatch, *each)
    assert set(two(conn)) == ({CAL, "invented"} if shown_first else set()) and len(reads) == 1
    if not shown_first:
        assert [x for x in conn.logs if "has no row" in x] == [
            "shown services: calendar has no row (OSError)", "shown services: invented has no row (LookupError)"]
    assert set(two(conn)) == (set() if shown_first else {CAL, "invented"}) and len(reads) == 2


@pytest.mark.parametrize("modules, busy, state", [
    ("suslik", None, "off"), (None, None, "unavailable"), ("suslik,gmail,calendar", "Switching…", "connecting")])
def test_the_accounts_are_not_read_when_no_row_needs_them(conn, host, tmp_path, monkeypatch, modules, busy, state):
    only(conn, tmp_path, CAL, "invented")
    host._settings.pop("MODULES")
    if modules is not None:
        host._settings["MODULES"] = modules
    if busy:
        conn.busy = {"id": "google", "on": True, "at": 1, "modules": ("gmail", CAL), "before": set(), "message": busy}
    reads = answers(conn, monkeypatch, OLD)
    assert {cid: e["state"] for cid, e in two(conn).items()} == {CAL: state, "invented": state} and reads == []


@pytest.mark.parametrize("accounts, state", [
    ([], "needs_signin"), (OLD, "connected"), ([{"label": "a", "parts": [CAL]}], "connected"),
    ([{"label": "a", "parts": []}], "connected")])
def test_calendar_alone_says_what_it_did_before(conn, tmp_path, monkeypatch, accounts, state):
    """Must also pass on the code before the single read, except for the empty list: its row had another detail."""
    only(conn, tmp_path, CAL)
    reads = answers(conn, monkeypatch, accounts)
    d = FILES[CAL]
    want = {"id": CAL, "title": d["title"], "blurb": d["blurb"], "icon": d["icon"], "source": "builtin", "account": None,
            "order": d["order"], "facets": [], "state": state, "detail": conn.SHOWN_DETAIL,
            "on": True, "needs": [], "signin": {"ways": [], "login": None}, "accounts": [], "stores": [], "runs": [],
            "memory": None, "backup": None, "settings": [], "actions": []}
    assert row(conn) == want and len(reads) == 1
    assert ask(conn, "GET", f"/v1/ext/{CAL}") == (200, want) and len(reads) == 2


@pytest.mark.parametrize("error", [OSError("no"), KeyError("accounts"), ValueError("no")])
def test_calendar_alone_fails_as_it_did_before(conn, tmp_path, monkeypatch, error):
    """Must also pass on the code before the single read."""
    only(conn, tmp_path, CAL)
    reads = answers(conn, monkeypatch, error)
    assert conn.extensions() == conn.ext.overview() and len(reads) == 1
    status, answer = ask(conn, "GET", f"/v1/ext/{CAL}")
    assert status == 501 and answer["code"] == "not_enabled" and len(reads) == 2
    assert [x for x in conn.logs if "has no row" in x] == [f"shown services: calendar has no row ({type(error).__name__})"]
