# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/cloud_signin.py: Dropbox for the assistant, signed in with rclone's client or with the backup's own sign-in,
through the add-ons' API (scripts/extension_api.py); and stack/dropbox/server.py with a stand-in for rclone."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import backup_copies as bc  # noqa: E402
import cloud_signin  # noqa: E402
import connectors_registry as registry  # noqa: E402
import extension_api  # noqa: E402
from test_extension_api import assert_shape  # noqa: E402

ID = "dropbox-files"
STATE = "s" * 20
PAGE = f"https://www.dropbox.com/oauth2/authorize?client_id=x&response_type=code&state={STATE}"
TOKEN = '{"access_token":"tok-secret","refresh_token":"ref-secret"}'
BACK = f"http://localhost:53682/?state={STATE}&code=abc"


class Server:
    """The connector as cloud_signin uses it: rclone's container is `exec_backup`, OpenClaw is `_gateway_server`."""

    def __init__(self, tmp_path):
        self.values = {"DATA_DIR": str(tmp_path / "data"), "STACK_LAYOUT": "hardened", "MODULES": "backup"}
        (tmp_path / "data" / "backups" / "config").mkdir(parents=True)
        self.did, self.logs, self.page, self.token, self.why, self.starts = [], [], PAGE, TOKEN, [""], True
        self.host = SimpleNamespace(settings=lambda: dict(self.values), fetch_images=lambda names: self.did.append(("fetch", *names)))
        self.log = self.logs.append
        reg = registry.Registry(str(tmp_path / "state" / "connectors"), registry.CATALOG_DIR,
                                modules=lambda: set(self.values["MODULES"].split(",")), switch=self.switch_module)
        self.more = SimpleNamespace(base=str(tmp_path / "state"), registry=reg, _gateway_server=self.gateway,
                                    custom_dir=lambda: str(tmp_path / "state" / "mcp-custom"), _restart_proxy=lambda: self.did.append(("proxy",)))
        self.later = []
        self.cloud = cloud_signin.CloudSignin(self, sleep=lambda s: self.slept(), background=self.later.append)
        self.api = extension_api.ExtensionApi(reg, extension_api.Context(settings=self.host.settings, cloud=self.cloud))

    def slept(self):
        box = Path(self.cloud.mailbox(ID))
        if (box / "redirect").exists() and self.token:
            self.did.append(("redirect", (box / "redirect").read_text()))
            (box / "redirect").unlink()
            (box / "token").write_text(self.token)

    def exec_backup(self, argv, timeout):
        self.did.append(tuple(argv))
        (Path(self.cloud.mailbox(ID)) / "url").write_text(self.page)
        return 0, ""

    def switch_module(self, module, on, done=None):
        have = [m for m in self.values["MODULES"].split(",") if m != module]
        if self.starts:
            self.values["MODULES"] = ",".join(have + [module] * on)
        self.did.append((module, on))
        if done:
            done(self.starts)

    def up(self, names, recreate=False):
        self.did.append(("up", *names, recreate))
        return ""

    def gateway(self, name, server):
        self.did.append(("assistant", name, server and server["url"]))
        return self.why.pop(0) if len(self.why) > 1 else self.why[0]

    def work(self):
        while self.later:
            fn = self.later.pop(0)
            if "_expire" not in fn.__code__.co_names:
                fn()

    def row(self):
        return self.api.one(ID)


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_sign_in_and_it_is_connected_with_nothing_else_asked(server):
    row = server.row()
    assert (row["state"], row["actions"], row["needs"]) == ("off", ["signin"], [])
    assert row["signin"]["ways"][0]["client"] == "rclone"
    login = server.api.signin_start(ID, {"way": "oauth2"})["signin"]["login"]
    assert (login["state"], login["url"], login["input"]["name"]) == ("open_url", PAGE, "redirect")
    assert "http://localhost:53682/" in login["catch"]
    assert_shape(server.row())
    assert server.api.signin_input(ID, {"values": {"redirect": BACK}})["state"] == "connecting"
    server.work()
    row = server.row()
    assert (row["state"], row["on"], row["actions"], row["accounts"]) == ("connected", True, ["off"], [{"label": "account", "name": "Dropbox"}])
    assert ("redirect", f"state={STATE}&code=abc") in server.did
    assert server.did[-1] == ("assistant", ID, f"http://connectors-proxy:8000/x/cloud-{ID}/mcp")
    routes = Path(server.more.custom_dir())
    key = Path(server.cloud.folder(ID), "key").read_text()
    assert (routes / f"cloud-{ID}.value").read_text() == f"Bearer {key}" and len(key) > 30
    assert (routes / f"cloud-{ID}.caddy").read_text() == \
        f"import custom_server cloud-{ID} http://{ID}.modules:8000 /mcp {ID}:8000 Authorization\n"
    conf = Path(server.cloud.conf(ID))
    assert conf.stat().st_mode & 0o777 == 0o600 and conf.read_text().startswith("[files]\ntype = dropbox\n")
    assert not os.path.exists(server.cloud.mailbox(ID))
    said = json.dumps(row) + "\n".join(server.logs)
    assert "secret" not in said.replace('"secret"', "") and "abc" not in said


def test_the_backups_own_sign_in_is_used_with_one_tap(server):
    data = server.values["DATA_DIR"]
    Path(bc.config_dir(data), "rclone.conf").write_text(f"[other]\ntype = s3\n\n[mine]\ntype = dropbox\ntoken = {TOKEN}\n")
    assert server.row()["actions"] == ["signin"], "a sign-in nothing uses is not his to be offered"
    server.values["BACKUP_REMOTE"] = "mine:backup"
    row = server.row()
    assert row["actions"] == ["on", "signin"] and "signed in to Dropbox already" in row["detail"]
    server.api.put(ID, {"on": True})
    server.work()
    assert server.row()["state"] == "connected"
    assert Path(server.cloud.conf(ID)).read_text() == f"[files]\ntype = dropbox\ntoken = {TOKEN}\n"
    assert not any(d[0] == "cloud-signin" for d in server.did)


def test_a_copys_sign_in_counts_too_but_not_one_that_was_never_turned_on(server):
    data = server.values["DATA_DIR"]
    rec = {"id": "my-copy-dropbox", "kind": "dropbox", "backend": "dropbox", "folder": "x", "title": "Dropbox", "state": "new"}
    bc.write_conf(data, rec["id"], f"[my-copy-dropbox]\ntype = dropbox\ntoken = {TOKEN}\n")
    bc.save(data, {**bc.load(data), "copies": [rec]})
    assert server.cloud.existing("dropbox") is None
    bc.save(data, {**bc.load(data), "copies": [{**rec, "state": "on"}]})
    assert server.cloud.existing("dropbox").startswith("[files]\n")


def test_turning_on_without_any_sign_in_is_refused(server):
    with pytest.raises(registry.Refused) as e:
        server.api.put(ID, {"on": True})
    assert e.value.code == "needs_signin"


@pytest.mark.parametrize("back", ["http://localhost:53682/?state=" + "t" * 20 + "&code=abc", "https://evil.example/?state=" + STATE + "&code=abc", ""])
def test_only_this_sign_ins_own_answer_is_taken(server, back):
    server.api.signin_start(ID, {"way": "oauth2"})
    with pytest.raises(registry.Refused):
        server.api.signin_input(ID, {"values": {"redirect": back}})
    assert server.cloud.waiting(ID), "he can still finish it"


def test_a_page_that_is_not_dropboxs_is_never_opened(server):
    server.page = PAGE.replace("www.dropbox.com", "evil.example")
    with pytest.raises(registry.Refused):
        server.api.signin_start(ID, {"way": "oauth2"})
    assert server.row()["state"] == "failed"


def test_what_fails_is_said_and_can_be_tried_again(server):
    server.token = None
    server.api.signin_start(ID, {"way": "oauth2"})
    server.api.signin_input(ID, {"values": {"redirect": BACK}})
    server.work()
    row = server.row()
    assert row["state"] == "failed" and "didn't finish" in row["detail"] and "signin" in row["actions"]
    server.token, server.why = TOKEN, ["not there yet", ""]
    server.api.signin_start(ID, {"way": "oauth2"})
    server.api.signin_input(ID, {"values": {"redirect": BACK}})
    server.work()
    assert server.row()["state"] == "connected", "the service gets a moment to start"


def test_a_service_that_does_not_start_leaves_it_off_with_the_sign_in_kept(server):
    server.starts = False
    server.api.signin_start(ID, {"way": "oauth2"})
    server.api.signin_input(ID, {"values": {"redirect": BACK}})
    server.work()
    row = server.row()
    assert (row["state"], row["on"], row["actions"]) == ("failed", False, ["on"])


def test_off_keeps_the_sign_in_and_disconnect_deletes_it(server):
    test_sign_in_and_it_is_connected_with_nothing_else_asked(server)
    server.api.put(ID, {"on": False})
    assert not list(Path(server.more.custom_dir()).iterdir()) and server.values["MODULES"] == "backup"
    assert server.row()["actions"] == ["on"] and ("assistant", ID, None) in server.did
    server.api.remove_account(ID, "account")
    assert not os.path.exists(server.cloud.conf(ID)) and server.row()["actions"] == ["signin"]


def test_cancel_goes_back_to_where_it_was(server):
    server.api.signin_start(ID, {"way": "oauth2"})
    assert server.api.signin_cancel(ID)["login"] is None
    assert Path(server.cloud.mailbox(ID), "cancel").exists() and server.row()["state"] == "off"


@pytest.fixture
def mcp(monkeypatch):
    spec = importlib.util.spec_from_file_location("dropbox_server", ROOT / "stack" / "dropbox" / "server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.ran = []

    def run(argv, **kw):
        m.ran.append(argv)
        out = {"lsf": b"Work/\nWork/Plan.txt\n", "cat": b"hello"}[next(a for a in argv if a in ("lsf", "cat"))]
        return subprocess.CompletedProcess(argv, 0, out, b"")
    monkeypatch.setattr(m.subprocess, "run", run)
    return m


def call(m, tool, **args):
    r = m.answer({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
    return r["content"][0]["text"], r.get("isError", False)


def test_the_service_reads_and_has_no_tool_that_writes(mcp):
    tools = mcp.answer({"id": 1, "method": "tools/list"})["result"]["tools"]
    assert all(t["annotations"] == {"readOnlyHint": True, "destructiveHint": False} for t in tools)
    assert call(mcp, "list_folder") == ("Work/\nWork/Plan.txt", False)
    assert call(mcp, "find", text="plan") == ("Work/Plan.txt", False)
    assert call(mcp, "read_text", path="Work/Plan.txt") == ("hello", False)
    assert call(mcp, "read_text", path="../x")[1] and call(mcp, "delete", path="Work")[1]
    assert {a for argv in mcp.ran for a in argv} & {"lsf", "cat", "copy", "sync", "delete", "move", "purge"} == {"lsf", "cat"}
