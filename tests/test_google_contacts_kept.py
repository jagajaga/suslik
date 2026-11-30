# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/google-contacts.py after a failed account: a temporary error keeps that account's last good contacts,
but only for the same link and for at most KEEP_DAYS; anything else drops them at once."""
import errno
import importlib.util
import io
import json
import pathlib
import socket
import urllib.error

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "google-contacts.py"
DAY = 86400


@pytest.fixture
def gc(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("google_contacts_kept", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "SECRETS", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(mod, "OUT", str(tmp_path / "wa" / "google-contacts.json"))
    monkeypatch.setattr(mod, "OUT_PEOPLE", str(tmp_path / "data" / "contacts.json"))
    mod.clock = [1_800_000_000.0]
    monkeypatch.setattr(mod.time, "time", lambda: mod.clock[0])
    mod.fail = {}                                   # label -> exception its fetch raises
    mod.book = {"home": [("Alice", "+1 555 010 0001", "a@example.org")],
                "work": [("Bob", "+1 555 010 0002", "b@example.org"), ("Short", "1234567", None)]}

    def access_token(sec, refresh):
        label = refresh.split("-")[0]
        if label in mod.fail:
            raise mod.fail[label]
        return label

    def fetch_contacts(label):
        return [{"resourceName": f"people/{i}", "names": [{"displayName": n}],
                 "phoneNumbers": [{"value": ph}], "emailAddresses": [{"value": em}] if em else []}
                for i, (n, ph, em) in enumerate(mod.book[label])]
    monkeypatch.setattr(mod, "access_token", access_token)
    monkeypatch.setattr(mod, "fetch_contacts", fetch_contacts)
    mod.link = lambda **tokens: (tmp_path / "secrets.env").write_text(
        "GOOGLE_OAUTH_CLIENT_ID=x\n" + "".join(f"GOOGLE_REFRESH_TOKEN_{k.upper()}={v}\n" for k, v in tokens.items()))
    return mod


def files(gc):
    return (json.loads(pathlib.Path(gc.OUT).read_text()), json.loads(pathlib.Path(gc.OUT_PEOPLE).read_text()))


def names(gc):
    p, people = files(gc)
    return sorted(set(p["by_digits"].values())), sorted(r["name"] for r in people["people"])


TEMPORARY = [urllib.error.URLError(socket.gaierror(-3, "dns")), urllib.error.URLError(TimeoutError()),
             TimeoutError(), ConnectionResetError(), OSError(errno.ENETUNREACH, "down"),
             urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO()),
             urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO())]
FINAL = [urllib.error.HTTPError("u", 400, "invalid_grant", {}, io.BytesIO()),
         urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO()),
         urllib.error.HTTPError("u", 403, "x", {}, io.BytesIO()), KeyError("access_token"),
         urllib.error.URLError("refused by a proxy")]


def test_a_good_run_writes_everything_and_exits_0(gc):
    gc.link(home="home-1", work="work-1")
    assert gc.main() == 0
    assert names(gc) == (["Alice", "Bob", "Short"], ["Alice", "Bob", "Short"])
    p, people = files(gc)
    assert p["kept"] == [] and people["kept"] == []
    assert set(people["sources"]) == {"home", "work"}
    assert "work-1" not in pathlib.Path(gc.OUT_PEOPLE).read_text()      # only a hash of the token


@pytest.mark.parametrize("err", TEMPORARY, ids=repr)
def test_a_temporary_error_keeps_that_accounts_last_good_contacts_and_says_so(gc, err):
    gc.link(home="home-1", work="work-1")
    gc.main()
    gc.clock[0] += DAY
    gc.fail["work"] = err
    assert gc.main() == gc.EXIT_KEPT                 # the scheduler tells the owner
    # Bob is kept by his 10+ digit number; the 7-digit one is only in a fresh list
    assert names(gc) == (["Alice", "Bob"], ["Alice", "Bob", "Short"])
    p, people = files(gc)
    assert p["kept"] == people["kept"] == [{"account": "work", "fetched_at": "2027-01-15T08:00:00Z"}]
    assert people["by_email"] == {"a@example.org": "Alice", "b@example.org": "Bob"}


def test_kept_contacts_stay_tied_to_their_first_fetch_and_expire(gc):
    gc.link(home="home-1", work="work-1")
    gc.main()
    gc.fail["work"] = TimeoutError()
    for _ in range(gc.KEEP_DAYS):
        gc.clock[0] += DAY
        assert gc.main() == gc.EXIT_KEPT and "Bob" in names(gc)[1]
    gc.clock[0] += 1
    assert gc.main() == gc.EXIT_KEPT                 # still a failure the owner hears of
    assert names(gc)[1] == ["Alice"]
    assert files(gc)[1]["kept"] == []


@pytest.mark.parametrize("err", FINAL, ids=repr)
def test_any_other_error_drops_that_accounts_contacts_at_once(gc, err):
    gc.link(home="home-1", work="work-1")
    gc.main()
    gc.fail["work"] = err
    assert gc.main() == 0
    assert names(gc) == (["Alice"], ["Alice"])
    gc.fail["work"] = TimeoutError()                 # and they don't come back from an older file
    gc.main()
    assert names(gc)[1] == ["Alice"]


def test_a_relinked_account_never_gets_the_old_links_contacts(gc):
    gc.link(home="home-1", work="work-1")
    gc.main()
    gc.link(home="home-1", work="work-2")            # same label, maybe another Google account
    gc.fail["work"] = TimeoutError()
    assert gc.main() == gc.EXIT_KEPT
    assert names(gc) == (["Alice"], ["Alice"])
    assert files(gc)[1]["kept"] == []


def test_an_unlinked_account_is_gone_and_stays_gone(gc):
    gc.link(home="home-1", work="work-1")
    gc.main()
    gc.link(home="home-1")
    assert gc.main() == 0
    assert names(gc) == (["Alice"], ["Alice"])
    gc.link(home="home-1", work="work-1")            # even the same token linked again, while it fails
    gc.fail["work"] = TimeoutError()
    gc.main()
    assert names(gc)[1] == ["Alice"]


def test_unlinking_the_last_account_empties_both_files(gc):
    gc.link(home="home-1")
    gc.main()
    gc.link()
    with pytest.raises(SystemExit):
        gc.main()
    assert names(gc) == ([], [])
    gc.link(home="home-1")
    gc.fail["home"] = TimeoutError()
    gc.main()
    assert names(gc) == ([], [])


def test_a_temporary_error_without_a_good_list_keeps_nothing(gc):
    gc.link(home="home-1", work="work-1")
    gc.fail["work"] = TimeoutError()
    assert gc.main() == gc.EXIT_KEPT
    assert names(gc) == (["Alice"], ["Alice"])


@pytest.mark.parametrize("old", ["{", "[]", '{"people": [], "sources": {"work": 1}}',
                                 '{"people": [{"account": "work", "name": 5}], "sources": {}}'])
def test_a_broken_old_file_keeps_nothing_and_does_not_crash(gc, old):
    gc.link(home="home-1", work="work-1")
    pathlib.Path(gc.OUT_PEOPLE).parent.mkdir(parents=True)
    pathlib.Path(gc.OUT_PEOPLE).write_text(old)
    gc.fail["work"] = TimeoutError()
    assert gc.main() == gc.EXIT_KEPT
    assert names(gc)[1] == ["Alice"]


def test_is_temporary_sorts_by_type_never_by_text(gc):
    assert all(gc.is_temporary(e) for e in TEMPORARY)
    assert not any(gc.is_temporary(e) for e in FINAL)
    assert not gc.is_temporary(urllib.error.URLError("timed out"))
