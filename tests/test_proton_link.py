# SPDX-License-Identifier: AGPL-3.0-only
"""A browser login through both phone protocols, with a fake CLI and no Proton account."""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from test_connector import C, conn, host  # noqa: F401
from test_selfadmin import env  # noqa: F401
from selfadmin import logins, passvault, proton_link as link, store

URL = "https://account.proton.me/desktop/login?app=pass#abc123456789Example"
KEY = "pst_mock::secret"


@pytest.fixture
def api(env, host, conn, tmp_path, monkeypatch):
    folder = tmp_path / "private"
    binary = tmp_path / "pass-cli"
    binary.write_text("""#!/usr/bin/env python3
from pathlib import Path
import os, sys, time
args = sys.argv[1:]
here = Path(__file__).parent
if args == ["login"]:
    if os.getenv("PROTON_PASS_PERSONAL_ACCESS_TOKEN"):
        if (here / "reject-login").exists():
            sys.exit(1)
        sys.exit(0 if os.getenv("PROTON_PASS_PERSONAL_ACCESS_TOKEN") == "pst_mock::secret" else 1)
    print("open link")
    print("https://account.proton.me/desktop/login?app=pass#abc123456789Example", flush=True)
    while not (here / "authorized").exists():
        time.sleep(0.01)
elif args == ["vault", "list", "--output", "json"]:
    if (here / "granted").exists():
        print('{"vaults":[{"name":"Personal test vault","share_id":"-mine"}]}')
    else:
        print('{"vaults":[{"name":"Work","share_id":"work"},{"name":"Personal test vault","share_id":"-mine"}]}')
elif args[:3] == ["item", "list", "--share-id=-mine"]:
    assert (here / "granted").exists()
    print('{"items": []}')
elif args[:3] == ["item", "list", "Bot"]:
    print('{"items": []}')
elif args[:2] == ["pat", "create"] and args[-2:] == ["--expiration","3m"]:
    print("PROTON_PASS_PERSONAL_ACCESS_TOKEN=pst_mock::secret")
elif args[:3] == ["pat", "access", "grant"]:
    if (here / "primary").exists():
        assert args[-3:] == ["--share-id=-mine","--role","viewer"]
        (here / "granted").touch()
    else:
        assert args[-4:] == ["--vault-name","Bot","--role","viewer"]
    sys.exit(1 if (here / "refuse").exists() else 0)
elif args == ["logout"]:
    pass
else:
    sys.exit(2)
""")
    binary.chmod(0o700)
    for k, v in {"SUSLIK_PROTON_HOME": str(folder), "LOGINS": "on", "LOGINS_PASS_CLI": str(binary),
                 "LOGINS_PROVIDER": "protonpass", "STACK_LAYOUT": "hardened", "DOCKER_HOST": "tcp://docker-proxy:2375"}.items():
        monkeypatch.setenv(k, v)
    host._settings["PROTON_PASS_ADDON_DIR"] = str(folder)
    monkeypatch.setattr(link, "login", link.Login())
    worker = link.serve()
    http = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "test"))
    threading.Thread(target=http.serve_forever, daemon=True).start()

    def call(method, path, body=None, auth="test"):
        req = urllib.request.Request(f"http://127.0.0.1:{http.server_port}/v1/" + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": "Bearer " + auth, "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        yield call
    finally:
        link.login.cancel()
        http.shutdown()
        http.server_close()
        worker.shutdown()
        worker.server_close()


def wait_state(state):
    for _ in range(250):
        if link.call()["state"] == state:
            return
        time.sleep(0.02)
    assert link.call()["state"] == state


START = {"device": "7", "way": "oauth2"}
PATH = "ext/proton-pass"


def test_browser_to_scoped_vault_and_disconnect(api, tmp_path):
    assert api("POST", PATH + "/signin", START, auth="wrong")[0] in (401, 403)
    assert api("GET", PATH)[1]["state"] == "needs_signin"
    assert any(r["id"] == "proton-pass" for r in api("GET", "ext")[1]["extensions"])
    assert any(r["id"] == "proton-pass" for r in api("GET", "connectors")[1]["connectors"])
    status, row = api("POST", PATH + "/signin", START)
    assert status == 200 and row["signin"]["login"]["url"] == URL, row
    assert api("POST", "connectors/proton-pass/oauth", {"device": "7"})[1] == {"url": URL}
    assert api("POST", PATH + "/signin", {**START, "device": "8"})[0] == 409
    for route in [PATH, PATH + "/signin", "ext", "connectors", "state"]:
        assert URL not in str(api("GET", route))
    (tmp_path / "authorized").touch()
    wait_state("connected")
    assert api("GET", PATH)[1]["signin"]["login"] is None
    assert api("GET", PATH + "/signin")[1]["login"]["state"] == "done"
    assert api("GET", PATH)[1]["accounts"][0]["label"] == "bot"
    assert api("POST", PATH + "/signin", START)[0] == 409
    logins._gate()
    token = Path(passvault.provider().pat_path())
    assert token.read_text() == KEY
    assert api("DELETE", PATH + "/accounts/bot")[1]["state"] == "needs_signin"
    assert not token.exists()
    assert not os.path.exists(store.spath("app-staged-secrets.json"))
    for f in tmp_path.rglob("*"):
        if f.is_file() and f.name != "pass-cli":
            assert KEY.encode() not in f.read_bytes() and URL.encode() not in f.read_bytes()


def test_status_does_not_wait_for_token_verification(api, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    change = logins.change_proton

    def slow_change(*args, **kwargs):
        entered.set()
        if not release.wait(10):
            raise ValueError("Verification timed out")
        return change(*args, **kwargs)

    monkeypatch.setattr(logins, "change_proton", slow_change)
    assert api("POST", PATH + "/signin", START)[0] == 200
    (tmp_path / "authorized").touch()
    try:
        assert entered.wait(10)
        assert link.call()["state"] == "connecting"
    finally:
        release.set()
    wait_state("connected")


def test_cancel_timeout_and_rejected_grant(api, tmp_path, monkeypatch):
    assert api("POST", PATH + "/signin", START)[0] == 200
    assert api("DELETE", PATH + "/signin")[0] == 200
    wait_state("needs_signin")
    with monkeypatch.context() as m:
        m.setattr(link, "TIMEOUT", .05)
        assert api("POST", PATH + "/signin", START)[0] == 200
        wait_state("failed")
        assert "expired" in link.call()["detail"]
    (tmp_path / "refuse").touch()
    (tmp_path / "authorized").touch()
    assert api("POST", "connectors/proton-pass/oauth", START)[0] == 200
    wait_state("failed")
    assert not logins.proton_field()["set"]
    assert api("DELETE", "more/proton-pass?account=bot")[0] == 200


def test_private_client_forbids_untrusted_login_links():
    for bad in [URL.replace("https:", "http:"), URL.replace(".me/", ".me.evil.org/"),
                URL.replace("account.", "attacker@account."), URL.split("#")[0]]:
        assert not link.LOGIN_URL.fullmatch(bad.encode())


def test_main_account_scope(api, host, tmp_path, monkeypatch):
    monkeypatch.setenv("PROTON_PASS_PRIMARY", "on")
    host._settings["PROTON_PASS_PRIMARY"] = "on"
    (tmp_path / "primary").touch()
    (tmp_path / "authorized").touch()
    assert "Bot" not in str(api("GET", PATH)[1])
    assert api("POST", PATH + "/signin", START)[0] == 200
    ticket = picker_ticket(api)
    def pick(**data):
        return api("POST", "connectors/proton-pass/vault", {"ticket": ticket, **data})[1]
    assert pick(ticket="X"*43)["state"] == "expired"
    choices = pick()["vaults"]
    assert [v["name"] for v in choices] == ["Work", "Personal test vault"]
    assert "mine" not in str(choices)
    assert pick(choice="-mine")["state"] == "invalid"
    assert not (tmp_path / "granted").exists()
    assert pick(choice=choices[1]["key"])["state"] == "checking"
    assert "vaults" not in pick()
    wait_state("connected")
    # Check the final result through the same ticket the browser uses.
    for _ in range(250):
        state = pick()["state"]
        if state != "checking":
            break
        time.sleep(0.02)
    assert state == "connected"
    connected = api("GET", PATH)[1]
    assert connected["state"] == "connected" and connected["on"]
    assert connected["accounts"][0]["label"] == "primary"
    assert connected["signin"]["login"] is None
    assert api("GET", PATH + "/signin")[1]["login"]["state"] == "done"
    assert (tmp_path / "granted").exists()
    assert api("DELETE", PATH + "/accounts/bot")[0] == 404
    assert api("DELETE", PATH + "/accounts/primary")[0] == 200
    assert not logins.proton_field()["set"]


def picker_ticket(api):
    for _ in range(250):
        if link.call().get("choose"):
            break
        time.sleep(0.02)
    row = api("GET", PATH)[1]
    assert row["signin"]["ways"][0]["label"] == "Choose a vault"
    assert api("POST", PATH + "/signin", {**START, "device": "8"})[0] == 409
    body = {**START, "redirect": "https://example.org/app/api/v1/connect/oauth/callback"}
    url = api("POST", "connectors/proton-pass/oauth", body)[1]["url"]
    assert url.startswith("https://example.org/app/api/v1/connect/proton/vault#")
    assert api("POST", PATH + "/signin", body)[1]["signin"]["login"]["url"] == url
    ticket = url.split("#")[1]
    for route in [PATH, PATH + "/signin", "ext", "connectors", "state"]:
        public = str(api("GET", route))
        assert ticket not in public and "Personal test vault" not in public
    return ticket


def test_change_vault(api, host, tmp_path, monkeypatch):
    monkeypatch.setenv("PROTON_PASS_PRIMARY", "on")
    host._settings["PROTON_PASS_PRIMARY"] = "on"
    (tmp_path / "primary").touch()
    token = Path(passvault.provider().pat_path())
    previous = "pst_previous::mock"
    token.write_text(previous)
    row = api("GET", PATH)[1]
    assert row["signin"]["ways"][0]["label"] == "Change vault"
    assert row["signin"]["login"] is None
    assert api("POST", PATH + "/signin", START)[1]["signin"]["login"]["url"] == URL
    assert api("GET", PATH + "/signin")[1]["login"] is None
    (tmp_path / "authorized").touch()
    ticket = picker_ticket(api)
    assert link.call("picker", {"ticket": ticket, "choice": "cancel"})["state"] == "cancelled"
    assert token.read_text() == previous
    assert api("GET", PATH)[1]["state"] == "connected"

    # A rejected replacement must not show the old vault as a successful change.
    for failure in ("refuse", "reject-login", None):
        (tmp_path / "granted").unlink(missing_ok=True)
        if failure:
            (tmp_path / failure).touch()
        assert api("POST", PATH + "/signin", START)[0] == 200
        ticket = picker_ticket(api)
        choice = link.call("picker", {"ticket": ticket})["vaults"][1]["key"]
        assert token.read_text() == previous
        assert link.call("picker", {"ticket": ticket, "choice": choice})["state"] == "checking"
        wait_state("connected")
        result = link.call("picker", {"ticket": ticket})
        assert result["state"] == ("failed" if failure else "connected")
        assert token.read_text() == (previous if failure else KEY)
        row = api("GET", PATH)[1]
        assert ("Vault unchanged" in row["detail"]) == bool(failure)
        assert row["signin"]["ways"][0]["label"] == "Change vault"
        assert previous not in str(row) and KEY not in str(row)
        if failure:
            (tmp_path / failure).unlink()


def test_picker_cancel_and_expiry(api, host, tmp_path, monkeypatch):
    monkeypatch.setenv("PROTON_PASS_PRIMARY", "on")
    host._settings["PROTON_PASS_PRIMARY"] = "on"
    (tmp_path / "authorized").touch()
    assert api("POST", PATH + "/signin", START)[0] == 200
    ticket = picker_ticket(api)
    assert link.call("picker", {"ticket": ticket, "choice": "cancel"})["state"] == "cancelled"
    assert link.call("picker", {"ticket": ticket})["state"] == "expired"
    monkeypatch.setattr(link, "TIMEOUT", .4)
    assert api("POST", PATH + "/signin", START)[0] == 200
    wait_state("failed")
    assert "selection expired" in link.call()["detail"]
    assert not logins.proton_field()["set"]


def test_primary_scope_is_unambiguous(monkeypatch):
    from selfadmin import vaults
    provider = passvault.provider("protonpass")
    rows = []
    monkeypatch.setattr(provider, "cli", lambda *a, **kw: (0, json.dumps({"vaults": rows})))
    with pytest.raises(vaults.VaultNotFound):
        provider.vault_choices({}, scoped=False)
    rows.append({"name": "Custom", "share_id": "mine"})
    assert provider.vault_choices({}, scoped=True) == [("mine", "Custom")]
    rows.append({"name": "Other", "share_id": "other", "is_owner": False})
    assert provider.vault_choices({}, scoped=False) == [("mine", "Custom")]
    with pytest.raises(vaults.VaultNotFound):
        provider.vault_choices({}, scoped=True)


def test_item_counts_and_login_state(monkeypatch):
    from selfadmin import vaults
    monkeypatch.setenv("PROTON_PASS_PRIMARY", "on")
    provider = passvault.provider("protonpass")
    rows = [{"share_id": "mine", "id": str(n), "state": state, "item_type": kind, "title": "Private"}
            for n, (state, kind) in enumerate([("Active", "login"), ("active", "note"), ("Trashed", "login")])]

    def cli(*args, **kwargs):
        assert args[:3] == ("item", "list", "--share-id=mine") and "--show-secrets" not in args
        return 0, json.dumps({"items": rows})

    monkeypatch.setattr(provider, "vault_choices", lambda env, scoped: [("mine", "Personal")])
    monkeypatch.setattr(provider, "cli", cli)
    assert provider.item_counts() == (2, 1, 1)
    assert provider._list("selected") == [("mine", "0", "Private", "")]
    rows[-1]["share_id"] = "elsewhere"
    with pytest.raises(vaults.ProviderError):
        provider.item_counts()
    rows.clear()
    assert provider.item_counts() == (0, 0, 0)


def test_connected_counts_are_async_and_scoped(api, host, tmp_path, monkeypatch):
    monkeypatch.setenv("PROTON_PASS_PRIMARY", "on")
    host._settings["PROTON_PASS_PRIMARY"] = "on"
    provider = passvault.provider()
    token = Path(provider.pat_path())
    token.write_text(KEY)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def counts(self):
        calls.append(True)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            return 981, 958, 1
        return 1, 1, 0

    monkeypatch.setattr(type(provider), "item_counts", counts)
    try:
        assert "Counting" in api("GET", PATH)[1]["detail"]
        assert entered.wait(5)
        assert link.call()["state"] == "connected"
    finally:
        release.set()

    def wait_detail(text):
        for _ in range(150):
            if text in link.call()["detail"]:
                break
            time.sleep(.02)
        row = api("GET", PATH)[1]
        assert text in row["detail"]
        assert row["on"] and row["signin"]["login"] is None

    wait_detail("981 active items")
    assert "958 logins · 23 other · 1 in Trash" in link.call()["detail"]
    assert len(calls) == 1
    replacement = token.with_suffix(".new")
    replacement.write_text(KEY)
    replacement.replace(token)
    assert "981" not in link.call()["detail"]
    wait_detail("1 active item")
    assert len(calls) == 2
    assert api("DELETE", PATH + "/accounts/primary")[1]["state"] == "needs_signin"
    assert "active item" not in link.call()["detail"]
