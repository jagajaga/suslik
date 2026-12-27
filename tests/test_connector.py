# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/connector.py: keys, module switches and sign-ins for the apps, without Docker."""
import contextlib
import importlib.util
import io
import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("connector", os.path.join(ROOT, "scripts", "connector.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)

RID = "0123456789abcdef0123"


class FakeProc:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.written = []
        self.killed = False

    def read(self, timeout):
        if not self.chunks:
            return None
        c = self.chunks[0]
        if callable(c):
            out = c(self)
            if out is not None:
                self.chunks.pop(0)
                return out
            time.sleep(0.01)
            return ""
        self.chunks.pop(0)
        return c

    def write(self, text):
        self.written.append(text)

    def kill(self):
        self.killed = True

    def wait(self, timeout=30):
        return 0


class FakeHost(C.Host):
    def __init__(self, secrets=None, settings=None):
        super().__init__("/srv/suslik")
        self._secrets = dict(secrets or {})
        self._settings = {"MODULES": "suslik", "COMPOSE_PROJECT_NAME": "bot", "DATA_DIR": "/data",
                          "TELEGRAM_BACKUP_DIR": "/data/tg", "WHATSAPP_DATA_DIR": "/data/wa", **(settings or {})}
        self.ran, self.inputs, self.fetched, self.made, self.files, self.replaced = [], [], [], [], set(), []
        self.services_now = ["openclaw-gateway", "scheduler", "suslik-gateway", "suslik-connect"]
        self.running_extra = []    # running besides services_now (what modules add is configured, not running)
        self.answers = {}          # argv[1] or argv[0] -> (rc, out)
        self.http_answers = []     # [(match, status, json)]
        self.http_calls = []
        self.probe_answers = []    # [(match in the unquoted url, (status, location))]
        self.procs = []
        self.t = 1_800_000_000.0
        self.hold = None           # an Event the settings step waits for (to see a switch running)
        self.jsons = {}            # path -> what read_json answers (else nothing there)
        self.locks, self.lock_free = [], True    # the session locks taken; whether one is free to take

    def now(self):
        return self.t

    def run(self, argv, input=None, timeout=1800):
        self.ran.append(list(argv))
        self.inputs.append(input)
        if self.hold is not None and any("stack-init.py" in a for a in argv):
            self.hold.wait(5)
        if argv[-4:] == ["ps", "--services", "--status", "running"]:
            return 0, "\n".join(self.services_now + self.running_extra)
        if argv[-2:] == ["config", "--services"]:
            mods = self._settings["MODULES"].split(",")
            extra = {"meetings": ["meeting-sync", "edge", "secrets-panel", "graph-ui"], "tailnet": ["ts-openclaw"],
                     "gmail": ["google-actions"], "calendar": ["google-actions"], "auth": []}
            return 0, "\n".join(self.services_now + [s for m in mods for s in extra.get(m, [])])
        for key in (argv[1] if len(argv) > 1 else "", argv[0]):
            for k, v in self.answers.items():
                if k in key:
                    return v
        return 0, ""

    def spawn(self, argv, use_pty=False):
        self.ran.append(list(argv))
        return self.procs.pop(0)

    def http(self, method, url, form=None, timeout=30, headers=None):
        self.http_calls.append((method, url, form))
        for match, status, body in self.http_answers:
            if match in url:
                return status(form, headers) if callable(status) else (status, body)
        return 0, {}

    def probe(self, url, timeout=20):
        self.http_calls.append(("PROBE", url, None))
        for match, answer in self.probe_answers:
            if match in urllib.parse.unquote(url):
                return answer
        return 0, ""

    def secrets(self):
        return dict(self._secrets)

    def set_secrets(self, values):
        for k, v in values.items():
            if v is None:
                self._secrets.pop(k, None)
            else:
                self._secrets[k] = v

    def settings(self):
        return dict(self._settings)

    def set_settings(self, values):
        self._settings.update(values)

    def exists(self, path):
        return path in self.files

    def makedirs(self, path):
        self.made.append(path)

    def remove(self, path):
        self.files.discard(path)

    def replace(self, src, dst):
        self.replaced.append((src, dst))
        self.files.discard(src)
        self.files.add(dst)

    def read_json(self, path):
        return self.jsons[path] if path in self.jsons else super().read_json(path)

    @contextlib.contextmanager
    def locked(self, path, wait):
        self.locks.append(path)
        yield self.lock_free

    def fetch_images(self, services):
        self.fetched.append(list(services))


def wait_for(fn, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.01)
    raise AssertionError("timed out")


@pytest.fixture
def host():
    return FakeHost()


# the owner's own Telegram application, without which the Telegram sign-in does not start
TG_APP = {"TG_API_ID": "31337", "TG_API_HASH": "".join(f"{n:x}" for n in range(16)) * 2}


@pytest.fixture
def conn(host, tmp_path):
    logs = []
    c = C.Connector(host, state_dir=str(tmp_path), log=logs.append)
    c.logs = logs
    return c


# -- keys --------------------------------------------------------------------------------------

def test_the_state_says_set_and_last_four_never_a_value(host, conn):
    host._secrets = {"SERPAPI_KEY": "serp-secret-value-1234", "TG_API_ID": "123"}
    st = conn.state()
    assert st["keys"]["SERPAPI_KEY"] == {"set": True, "last4": "1234"}
    assert st["keys"]["TG_API_ID"] == {"set": True, "last4": None}        # too short to show any of it
    assert "DEEPSEEK_API_KEY" not in st["keys"]
    assert "serp-secret-value" not in json.dumps(st)
    assert [k["key"] for k in st["catalog"]] == [name for name in C.KEY_NAMES if name != "DEEPSEEK_API_KEY"]
    google = next(k for k in st["catalog"] if k["key"] == "GOOGLE_OAUTH_CLIENT_ID")
    assert google["pattern"] and "apps.googleusercontent.com" in google["hint"]


def test_the_state_names_the_storage_the_server_is_signed_in_to_and_nothing_else(conn, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert conn.server_accounts({}) == []
    got = conn.server_accounts({"BACKUP_REMOTE": "dropbox:private/place", "TELEGRAM_MEDIA_MIRROR_REMOTE": "dropbox:other",
                                "BACKUP_MIRROR": "mine:somewhere", "DATA_DIR": str(data)})
    assert got == [{"title": "Dropbox", "usedFor": "the backup, a copy of the Telegram media"}]
    assert "place" not in json.dumps(got)
    assert conn.server_accounts({"BACKUP_REMOTE": "local:/srv/backup"}) == []
    assert conn.state()["serverAccounts"] == conn.server_accounts(conn.host.settings())


def test_retired_key_can_only_be_managed_on_existing_installs(host, conn):
    key = "DEEPSEEK_API_KEY"
    with pytest.raises(C.Refused):
        conn.set_keys(RID, {key: "x" * 24 + "1234"})
    host._secrets[key] = "x" * 24 + "1234"
    st = conn.state()
    assert st["keys"][key] == {"set": True, "last4": "1234"}
    assert key in [k["key"] for k in st["catalog"]]
    assert "x" * 24 not in json.dumps(st)
    assert conn.set_keys(RID, {key: None})["ok"]
    assert key not in conn.state()["keys"]


def test_every_setup_page_key_can_be_set_here():
    keys_js = open(os.path.join(ROOT, "setup", "src", "keys.js"), encoding="utf-8").read()
    import re
    names = set(re.findall(r"name: '([A-Z0-9_]+)'", keys_js))
    assert names and names <= set(C.KEY_NAMES)


def test_a_key_is_checked_saved_and_applied_without_its_value_in_any_log(host, conn):
    host.answers["stack-init.py"] = (0, "secrets/gateway.env\nrestart: openclaw-gateway suslik-gateway")
    out = conn.set_keys(RID, {"SERPAPI_KEY": "serp-secret-value-1234"}, by="app:Pixel")
    assert out["ok"] and out["apply"]["state"] == "applying"
    assert host._secrets["SERPAPI_KEY"] == "serp-secret-value-1234"
    wait_for(lambda: conn.apply_state(RID)["state"] == "applied")
    up = next(a for a in host.ran if "up" in a)
    assert up[-2:] == ["openclaw-gateway", "suslik-gateway"] and "--force-recreate" in up
    assert not any("serp-secret" in line for line in conn.logs)
    with pytest.raises(C.Refused) as e:
        conn.set_keys(RID, {"SERPAPI_KEY": "another-value-123456"})
    assert e.value.code == "replayed"


REFUSED = ("Error response from daemon: docker-proxy: POST /containers/create is not allowed here (bind mount outside "
           "the installation's directories: /var/lib/suslik-setup/paired.d)")


def test_a_restart_the_docker_proxy_refuses_is_reported_with_its_reason_and_logged(host, conn):
    """setup-e2e run 45757511009: the proxy refused to recreate suslik-gateway, and the owner only read "did not
    restart". The reason reaches the change's state, the output the log, and compose's half-made replacements
    (created, never started; they block every later recreate by name) are removed."""
    host.answers["stack-init.py"] = (0, "restart: openclaw-gateway graphiti-mcp suslik-gateway")
    host.services_now += ["graphiti-mcp"]
    host.answers["scripts/stack"] = (1, " Container bot-suslik-gateway-1 Recreate \n" + REFUSED + "\n")
    host.answers["docker"] = (0, "1a2b3c4d5e6f_bot-openclaw-gateway-1\n0123456789ab_bot-graphiti-mcp-1\n"
                                 "aaaaaaaaaaaa_bot-memgraph-1\nbot-suslik-gateway-1\nffffffffffff_other-suslik-gateway-1\n")
    conn.set_keys(RID, {"ANTHROPIC_API_KEY": "sk-ant-api03-" + "x" * 40}, by="app:Pixel")
    wait_for(lambda: conn.apply_state(RID)["state"] != "applying")
    st = conn.apply_state(RID)
    assert st["state"] == "failed"
    assert st["message"].startswith("Saved, but the services did not restart: docker-proxy: POST /containers/create")
    assert "/var/lib/suslik-setup/paired.d" in st["message"]
    assert any("up openclaw-gateway graphiti-mcp suslik-gateway: exit 1" in l for l in conn.logs)
    assert any("bind mount outside" in l for l in conn.logs)
    assert any("applied: Saved, but the services did not restart" in l for l in conn.logs)
    removed = [i for i, a in enumerate(host.ran) if a[:2] == ["docker", "rm"]]
    assert len(removed) == 2                                         # before the recreate and after it failed
    assert host.ran[removed[0]][2:] == ["1a2b3c4d5e6f_bot-openclaw-gateway-1", "0123456789ab_bot-graphiti-mcp-1"]
    up = next(i for i, a in enumerate(host.ran) if "up" in a)
    assert removed[0] < up < removed[1]
    assert not any("sk-ant-api03" in l for l in conn.logs)


def test_a_key_restarts_only_what_runs(host, conn):
    """meeting-sync reads the Anthropic key, but while meeting notes are off it is configured, not running: a recreate
    would start it (and the networks it needs)."""
    host._settings["MODULES"] = "suslik,auth,meetings"            # configured: meeting-sync, edge, graph-ui, ...
    host.answers["stack-init.py"] = (0, "restart: openclaw-gateway graph-ui meeting-sync suslik-gateway")
    host.running_extra = ["graph-ui"]
    conn.set_keys(RID, {"ANTHROPIC_API_KEY": "sk-ant-api03-" + "x" * 40})
    wait_for(lambda: conn.apply_state(RID)["state"] == "applied")
    up = next(a for a in host.ran if "up" in a)
    assert up[up.index("--no-deps") + 1:] == ["openclaw-gateway", "graph-ui", "suslik-gateway"]
    assert conn.apply_state(RID)["message"] == "Saved; restarted openclaw-gateway, graph-ui, suslik-gateway"


def test_a_switch_whose_images_cannot_be_had_is_undone(host, conn):
    def missing(services):
        raise C.installer.Stop("This server has no image for meeting-sync")
    host.fetch_images = missing
    host._secrets = {"ANTHROPIC_API_KEY": "sk-ant-xxxxxxxxxxxx", "ELEVENLABS_API_KEY": "el-xxxxxxxxxxxx"}
    conn.switch("meetings", True)
    wait_for(lambda: conn.busy is None)
    assert not conn.switched["meetings"]["ok"] and "no image for meeting-sync" in conn.switched["meetings"]["message"]
    assert host._settings["MODULES"] == "suslik"
    assert not any("up" in a for a in host.ran)


@pytest.mark.parametrize("out,rc,said", [
    (" Container x Recreate\n" + REFUSED + "\n", 1, REFUSED.split("daemon: ", 1)[1]),
    ("service \"meeting-sync\" refers to undefined volume x\n", 15, 'service "meeting-sync" refers to undefined volume x'),
    ("", 124, "timed out"),
    ("something\n", 2, "exit status 2"),
])
def test_compose_errors_are_one_line(out, rc, said):
    assert C.compose_error(out, rc) == said


def test_up_never_starts_everything_or_this_service(host, conn):
    assert conn.up([]) == "" and conn.up([C.SELF]) == ""
    assert not any("up" in a for a in host.ran)


class BuildHost(C.Host):
    """The real Host.fetch_images on a server that builds its images, with Docker answered here."""

    def __init__(self, have, root="/srv/suslik"):
        super().__init__(root)
        self.have, self.ran = set(have), []

    def settings(self):
        return {"IMAGE_SOURCE": "build"}

    def run(self, argv, input=None, timeout=1800):
        self.ran.append(list(argv))
        if argv[-3:] == ["config", "--format", "json"]:
            services = {
                "meeting-sync": {"image": "mybot/meeting-sync:latest", "build": {"context": "."}},
                "edge": {"image": "caddy:2.11.9@sha256:" + "0" * 64},
                "graph-ui": {"image": "mybot/graph-ui:latest", "build": {"context": "."}}}
            if ["--profile", "jobs"] == argv[1:3]:     # compose lists a service only with its profile
                services["telegram-backup"] = {"image": "mybot/telegram-backup:latest", "build": {"context": "."}}
            return 0, json.dumps({"services": services})
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "sha256:1") if argv[-1] in self.have else (1, "No such image")
        return 0, ""


def test_a_server_that_builds_its_images_never_builds_through_the_proxy():
    h = BuildHost({"mybot/meeting-sync:latest", "mybot/graph-ui:latest"})
    h.fetch_images(["meeting-sync", "edge", "graph-ui"])
    assert [a for a in h.ran if a[0].endswith("scripts/stack") and "config" not in a] == [["/srv/suslik/scripts/stack", "pull", "edge"]]
    h = BuildHost({"caddy:2.11.9@sha256:" + "0" * 64, "mybot/graph-ui:latest"})
    with pytest.raises(C.installer.Stop) as e:
        h.fetch_images(["meeting-sync", "edge", "graph-ui"])
    assert "no image for meeting-sync" in str(e.value)
    assert not any("build" in a for a in h.ran)


def test_a_missing_image_of_a_run_on_demand_service_is_said_at_the_switch():
    """telegram-backup runs on demand under the profile jobs, which no module names: `config` lists it only with that
    profile. Without it the missing image passed the switch and the sign-in failed later without saying why
    (setup-e2e run 45773963028: "Telegram did not sign in")."""
    h = BuildHost({"mybot/meeting-sync:latest"}, root=ROOT)
    with pytest.raises(C.installer.Stop) as e:
        h.fetch_images(["telegram-backup"])
    assert "no image for telegram-backup" in str(e.value)
    config = [a for a in h.ran if "config" in a]
    assert config == [[os.path.join(ROOT, "scripts", "stack"), "--profile", "jobs", "config", "--format", "json"]]
    h = BuildHost({"mybot/telegram-backup:latest"}, root=ROOT)
    h.fetch_images(["telegram-backup"])
    assert not any("build" in a or "pull" in a for a in h.ran)


@pytest.mark.parametrize("changes,code", [
    ({"PATH": "x"}, "unknown_key"),
    ({"SERPAPI_KEY": "has space"}, "bad_value"),
    ({"SERPAPI_KEY": ""}, "bad_value"),
    ({"WHATSAPP_DECRYPTION_KEY": "123"}, "bad_value"),
    ({"TG_API_HASH": "NOTHEX"}, "bad_value"),
    ({"GOOGLE_OAUTH_CLIENT_ID": "xoxp-123"}, "bad_value"),
    ({"TELEGRAM_BOT_TOKEN": "123:short"}, "bad_value"),
    ({"GOOGLE_REFRESH_TOKEN_HOME": "1//abc"}, "bad_request"),
    ({}, "bad_request"),
])
def test_a_wrong_key_or_value_is_refused_and_nothing_is_written(host, conn, changes, code):
    with pytest.raises(C.Refused) as e:
        conn.set_keys(RID, changes)
    assert e.value.code == code and host._secrets == {}
    assert "has space" not in str(e.value)


def test_a_key_can_be_cleared(host, conn):
    host._secrets = {"SERPAPI_KEY": "serp-secret-value-1234"}
    conn.set_keys(RID, {"SERPAPI_KEY": None})
    assert "SERPAPI_KEY" not in host._secrets


# -- modules -----------------------------------------------------------------------------------

def test_switching_meetings_on_adds_what_it_needs_and_starts_only_the_new_services(host, conn):
    host._secrets = {"ANTHROPIC_API_KEY": "sk-ant-xxxxxxxxxxxx", "ELEVENLABS_API_KEY": "el-xxxxxxxxxxxx"}
    host.hold = threading.Event()
    assert conn.switch("meetings", True) == {"started": True}
    assert conn.state()["busy"]["id"] == "meetings"
    with pytest.raises(C.Refused) as e:
        conn.switch("tailnet", True)
    assert e.value.code == "busy"
    host.hold.set()
    wait_for(lambda: conn.busy is None)
    assert conn.switched["meetings"]["ok"], conn.switched
    assert host._settings["MODULES"].split(",") == ["suslik", "auth", "meetings"]
    assert host._settings["SUSLIK_MEETINGS_URL"] if "SUSLIK_MEETINGS_URL" in host._settings else True
    assert len(host._secrets["UPLOAD_TOKEN"]) >= 32                 # made here, never asked for
    up = next(a for a in host.ran if "up" in a)
    assert "suslik-connect" not in up and {"meeting-sync", "suslik-gateway"} <= set(up)
    assert ["docker", "restart", "bot-scheduler-1"] in host.ran
    # the same again is nothing to do
    assert conn.switch("meetings", True) == {"started": False}


def test_the_registry_switches_an_extensions_legacy_module_through_its_connection(host, conn):
    """connectors_registry.set_ext_on writes MODULES through this (the one extension standard §5.3)."""
    host._secrets = {"ANTHROPIC_API_KEY": "sk-ant-xxxxxxxxxxxx", "ELEVENLABS_API_KEY": "el-xxxxxxxxxxxx"}
    assert conn.more.registry.switch == conn.switch_module and conn.more.registry.modules == conn.installed_modules
    answers = []
    conn.switch_module("meetings", True, answers.append)
    wait_for(lambda: conn.busy is None and answers)
    assert answers == [True] and conn.switched["meetings"]["ok"] and "meetings" in conn.installed_modules()
    conn.switch_module("meetings", True, answers.append)          # nothing to switch: answered at once
    assert answers == [True, True]
    with pytest.raises(C.Refused) as e:
        conn.switch_module("nothing", True)
    assert e.value.status == 404


def test_a_legacy_module_switch_that_fails_after_it_started_answers_false(host, conn):
    host.answers["stack"] = (0, "")
    host.answers["render-openclaw.py"] = (1, "boom")
    answers = []
    conn.switch_module("tailnet", True, answers.append)
    wait_for(lambda: conn.busy is None and answers)
    assert answers == [False] and host._settings["MODULES"] == "suslik"


@pytest.mark.parametrize("before,module,on,after", [
    ("suslik,gmail,calendar", "calendar", False, "suslik,gmail"),
    ("suslik,gmail,calendar", "gmail", False, "suslik,calendar"),
    ("suslik,gmail", "calendar", True, "suslik,gmail,calendar"),
    ("suslik", "calendar", True, "suslik,calendar"),
])
def test_switching_one_module_of_a_connection_leaves_its_other_module_alone(host, conn, before, module, on, after):
    host._settings["MODULES"] = before
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": "invented", "GOOGLE_REFRESH_TOKEN_HOME": "1//invented"}
    kept, answers = dict(host._secrets), []
    conn.switch_module(module, on, answers.append)
    wait_for(lambda: conn.busy is None and answers)
    assert answers == [True] and host._settings["MODULES"] == after
    assert host._secrets == kept, "the shared sign-in is not touched"
    assert [a for a in host.ran if "rm" in a] == [], "either module keeps the shared Google service"


def test_only_the_module_being_switched_is_switching_and_modules_reads_as_before_until_it_ends(host, conn):
    """A read of the registry during a switch must not take a MODULES that may still be undone."""
    host._settings["MODULES"] = "suslik,gmail,calendar"
    host.hold, answers = threading.Event(), []
    conn.switch_module("calendar", False, answers.append)
    wait_for(lambda: "calendar" not in host._settings["MODULES"])
    assert conn.switching("calendar") and not conn.switching("gmail")
    assert conn.installed_modules() == {"suslik", "gmail", "calendar"}
    assert set(conn.state()["busy"]) == {"id", "on", "at", "message"}, "the apps' answer is as it was"
    host.hold.set()
    wait_for(lambda: conn.busy is None and answers)
    assert conn.installed_modules() == {"suslik", "gmail"}


@pytest.mark.parametrize("before", ["suslik,gmail", "suslik,calendar"])
def test_the_older_route_off_does_nothing_while_one_module_is_on_and_on_switches_both_on(host, conn, before):
    host._settings["MODULES"] = before
    assert conn.switch("google", False) == {"started": False}
    assert conn.busy is None and host._settings["MODULES"] == before and host.ran == []
    assert conn.switch("google", True) == {"started": True}
    wait_for(lambda: conn.busy is None)
    assert conn.switched["google"]["ok"], conn.switched
    assert sorted(host._settings["MODULES"].split(",")) == ["calendar", "gmail", "suslik"]


def test_the_older_route_switches_both_modules_off_together(host, conn):
    host._settings["MODULES"] = "suslik,gmail,calendar"
    assert conn.switch("google", False) == {"started": True}
    wait_for(lambda: conn.busy is None)
    assert host._settings["MODULES"] == "suslik"
    assert [a[1:] for a in host.ran if "rm" in a] == [
        ["--profile", "gmail", "--profile", "calendar", "rm", "-sf", "google-actions"]]


def test_without_modules_in_instance_env_the_installed_modules_are_unknown(host, conn):
    host._settings.pop("MODULES", None)
    assert conn.installed_modules() is None
    host._settings["MODULES"] = ""
    assert conn.installed_modules() == set()


def test_a_switch_that_fails_is_undone_and_reported(host, conn):
    host.answers["stack"] = (0, "")
    host.answers["render-openclaw.py"] = (1, "boom")
    conn.switch("tailnet", True)
    wait_for(lambda: conn.busy is None)
    assert not conn.switched["tailnet"]["ok"] and "nothing was switched" in conn.switched["tailnet"]["message"]
    assert host._settings["MODULES"] == "suslik"


def test_a_switch_that_would_publish_a_taken_port_is_undone_and_reported(conn):
    """The settings write keeps the ports apart where it can (installer.port_settings); where it cannot, nothing
    is switched and nothing is started."""
    conn.host._settings.update({"AUTH_MODE": "domain", "EDGE_BIND": "0.0.0.0", "EDGE_HTTP_PORT": "80",
                                "EDGE_HTTPS_PORT": "443", "SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io"})
    conn.switch("telegram", True)
    wait_for(lambda: conn.busy is None)
    assert not conn.switched["telegram"]["ok"] and "would both publish port" in conn.switched["telegram"]["message"]
    assert conn.host._settings["MODULES"] == "suslik"
    assert not any("stack-init.py" in " ".join(a) or "up" in a for a in conn.host.ran)


def test_switching_off_removes_its_services_but_not_one_others_need(host, conn):
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    with pytest.raises(C.Refused):
        conn.switch("bot", False)                       # no module behind the bot
    conn.switch("telegram", False)
    wait_for(lambda: conn.busy is None)
    assert host._settings["MODULES"] == "suslik,auth,media"


# -- Google -----------------------------------------------------------------------------------

class FakeGoogle:
    def __init__(self, tokens):
        self.tokens = tokens
        self.calls = []
        real = C._load("gl", "scripts/google-link.py")
        self.consent_url, self.scopes_for, self.add_account, self.email_of = (
            real.consent_url, real.scopes_for, real.add_account, real.email_of)
        self.DRIVE_SCOPES, self.DRIVE_READ_SCOPES = real.DRIVE_SCOPES, real.DRIVE_READ_SCOPES

    def exchange(self, cid, secret, code, verifier, redirect):
        self.calls.append((cid, secret, code, verifier, redirect))
        if isinstance(self.tokens, BaseException):
            raise self.tokens
        return self.tokens


def id_token(email):
    import base64
    body = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"x.{body}.y"


def test_google_needs_its_client_and_a_loopback_address(host, conn):
    with pytest.raises(C.Refused) as e:
        conn.start_login("google", {"label": "home", "redirectUri": "http://127.0.0.1:43123/"})
    assert e.value.code == "needs_keys" and e.value.extra["needs"] == ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"]
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": "1.apps.googleusercontent.com", "GOOGLE_OAUTH_CLIENT_SECRET": "s"}
    for bad in ({"label": "Home", "redirectUri": "http://127.0.0.1:43123/"},
                {"label": "home", "redirectUri": "https://evil.example/"},
                {"label": "home", "redirectUri": "http://127.0.0.1.evil.example:43123/"},
                {"label": "home", "redirectUri": "http://127.0.0.1:80/"}):
        with pytest.raises(C.Refused):
            conn.start_login("google", bad)


def test_google_consent_then_code_links_the_account_and_switches_gmail_on(host, conn):
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": "1.apps.googleusercontent.com", "GOOGLE_OAUTH_CLIENT_SECRET": "sec"}
    fake = FakeGoogle({"refresh_token": "1//refresh", "id_token": id_token("ann@gmail.com")})
    conn._gl = fake
    login = conn.start_login("google", {"label": "home", "redirectUri": "http://127.0.0.1:43123/"})
    assert login["state"] == "open_url"
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    assert q["redirect_uri"] == ["http://127.0.0.1:43123/"] and q["code_challenge_method"] == ["S256"]
    assert "sec" not in login["url"]
    with pytest.raises(C.Refused) as e:
        conn.give("google", {"state": "not-the-state", "code": "4/abcdefghijkl"})
    assert e.value.code == "wrong_state"
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.login("google")["state"] == "done", conn.login("google")
    assert conn.login("google")["message"] == "Connected: ann@gmail.com"
    assert fake.calls[0][2:] == ("4/abcdefghijkl", fake.calls[0][3], "http://127.0.0.1:43123/")
    assert host._secrets["GOOGLE_REFRESH_TOKEN_HOME"] == "1//refresh"
    assert "gmail" in host._settings["MODULES"] and "calendar" in host._settings["MODULES"]
    assert [(a["label"], a["email"]) for a in conn.state()["google"]["accounts"]] == [("home", "ann@gmail.com")]
    with pytest.raises(C.Refused):                       # a state is used once
        conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})


def test_google_refusing_the_code_fails_the_sign_in(host, conn):
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": "1.apps.googleusercontent.com", "GOOGLE_OAUTH_CLIENT_SECRET": "sec"}
    conn._gl = FakeGoogle(SystemExit("google-link: Google refused the code (HTTP 400) Bad Request"))
    login = conn.start_login("google", {"label": "home", "redirectUri": "http://127.0.0.1:43123/"})
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)["state"][0]
    conn.give("google", {"state": state, "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] == "failed")
    assert "refused" in conn.login("google")["message"] and "GOOGLE_REFRESH_TOKEN_HOME" not in host._secrets


# -- the guided Google setup ----------------------------------------------------------------------

CALLBACK = "https://203-0-113-7.sslip.io/api/v1/connect/google/callback"
CID = "123456789012-abcdefghijklmnop.apps.googleusercontent.com"
G = "https://www.googleapis.com/auth/"


def auth_error(name: str) -> str:
    """Google's /signin/oauth/error?authError=…: a message whose first field is the error's name."""
    import base64
    raw = b"\x0a" + bytes([len(name)]) + name.encode() + b"\x12\x05Error"
    return "https://accounts.google.com/signin/oauth/error?authError=" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def test_google_links_through_this_server_with_the_parts_asked_for(host, conn):
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": CID, "GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-sec"}
    host._settings["MODULES"] = "suslik,gmail,calendar"
    fake = FakeGoogle({"refresh_token": "1//refresh", "id_token": id_token("bo@work.example"),
                       "scope": f"openid email {G}gmail.readonly {G}gmail.compose {G}calendar.readonly",
                       "refresh_token_expires_in": 604799})
    conn._gl = fake
    login = conn.start_login("google", {"label": "work", "redirectUri": CALLBACK, "parts": ["gmail", "calendar", "contacts"],
                                        "actions": True})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    assert q["redirect_uri"] == [CALLBACK]
    assert set(q["scope"][0].split()) == {"openid", "email", G + "gmail.readonly", G + "gmail.compose", G + "calendar.readonly",
                                          G + "calendar.events", G + "contacts.readonly"}
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    done = conn.login("google")
    assert done["state"] == "done", done
    assert "7 days" in done["message"] and "Publish app" in done["message"], "an app in Testing is said at once"
    assert fake.calls[0][4] == CALLBACK
    a = conn.state()["google"]["accounts"][0]
    # he unticked Contacts on Google's page: what was granted counts, not what was asked
    assert (a["label"], a["parts"], a["actions"], a["triage"]) == ("work", ["gmail", "calendar"], True, False)
    assert a["expiresAt"] == int(host.t) + 604799 and a["linkedAt"] == int(host.t)
    # Cancel on Google's page: only the running sign-in's state ends it
    login = conn.start_login("google", {"label": "home", "redirectUri": CALLBACK})
    st = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)["state"][0]
    with pytest.raises(C.Refused):
        conn.give("google", {"state": "x" * 32, "error": "access_denied"})
    assert conn.login("google")["state"] == "open_url"
    assert conn.give("google", {"state": st, "error": "access_denied"})["state"] == "failed"
    with pytest.raises(C.Refused):
        conn.give("google", {"state": st, "code": "4/abcdefghijkl"})
    for bad in ({"label": "w", "redirectUri": CALLBACK.replace("google/callback", "google/other")},
                {"label": "w", "redirectUri": "https://evil.example/x/api/v1/connect/google/callback?x=1"},
                {"label": "w", "redirectUri": CALLBACK, "parts": []},
                {"label": "w", "redirectUri": CALLBACK, "parts": ["drive"]}):
        with pytest.raises(C.Refused):
            conn.start_login("google", bad)


def test_an_account_linked_before_the_setup_kept_notes_has_unknown_parts(host, conn):
    host._secrets = {"GOOGLE_REFRESH_TOKEN_HOME": "1//x"}
    host._settings["GMAIL_ACCOUNTS"] = "home=ann@gmail.com"
    a = conn.state()["google"]["accounts"][0]
    assert (a["label"], a["email"], a["parts"], a["linkedAt"]) == ("home", "ann@gmail.com", None, 0)


def test_the_client_is_saved_only_when_google_knows_the_pair(host, conn):
    host.http_answers = [("oauth2.googleapis.com/token", 401, {"error": "invalid_client", "error_description": "The OAuth client was not found."})]
    with pytest.raises(C.Refused) as e:
        conn.set_client("a" * 16, {"clientId": CID, "clientSecret": "GOCSPX-sec", "callback": CALLBACK})
    assert "does not know this client ID" in str(e.value)
    host.http_answers = [("oauth2.googleapis.com/token", 401, {"error": "invalid_client", "error_description": "The provided client secret is invalid."})]
    with pytest.raises(C.Refused) as e:
        conn.set_client("b" * 16, {"clientId": CID, "clientSecret": "GOCSPX-sec", "callback": CALLBACK})
    assert "not the client's secret" in str(e.value)
    host.http_answers = []
    with pytest.raises(C.Refused) as e:
        conn.set_client("c" * 16, {"clientId": CID, "clientSecret": "GOCSPX-sec", "callback": CALLBACK})
    assert e.value.code == "google_unreachable"
    with pytest.raises(C.Refused) as e:
        conn.set_client("d" * 16, {"clientId": "1//token", "clientSecret": "GOCSPX-sec"})
    assert e.value.code == "bad_value"
    assert "GOOGLE_OAUTH_CLIENT_ID" not in host._secrets

    # the pair is right (Google only dislikes the made-up code); the callback is missing, the terminal address is there
    host.http_answers = [("oauth2.googleapis.com/token", 400, {"error": "invalid_grant", "error_description": "Malformed auth code."})]
    host.probe_answers = [(CALLBACK, (302, auth_error("redirect_uri_mismatch"))),
                          ("http://localhost:8765/", (302, "https://accounts.google.com/v3/signin/identifier?x=1"))]
    out = conn.set_client("e" * 16, {"clientId": CID, "clientSecret": "GOCSPX-sec", "callback": CALLBACK, "type": "web",
                                     "path": "personal", "by": "app:Pixel"})
    assert out["ok"] and "GOCSPX" not in json.dumps(out)
    assert host._secrets["GOOGLE_OAUTH_CLIENT_ID"] == CID and host._secrets["GOOGLE_OAUTH_CLIENT_SECRET"] == "GOCSPX-sec"
    sent = host.http_calls[-3][2]
    assert sent["grant_type"] == "authorization_code" and sent["redirect_uri"] == CALLBACK
    c = conn.state()["google"]["client"]
    assert c == {"set": True, "project": "123456789012", "type": "web", "path": "personal", "checkedAt": int(host.t),
                 "redirects": {CALLBACK: "missing", "http://localhost:8765/": "ok"}}
    assert not any("GOCSPX" in line for line in conn.logs)
    # added in the console: asked again
    host.probe_answers[0] = (CALLBACK, (302, "https://accounts.google.com/v3/signin/identifier?x=2"))
    assert conn.check_redirects(CALLBACK)["client"]["redirects"][CALLBACK] == "ok"
    host.probe_answers[0] = (CALLBACK, (302, auth_error("invalid_client")))
    assert conn.check_redirects(CALLBACK)["client"]["redirects"][CALLBACK] == "unknown", "only a mismatch means missing"
    # another client set elsewhere (Settings ▸ Secrets): these notes are not about it
    host._secrets["GOOGLE_OAUTH_CLIENT_ID"] = "999999999999-zzzzzzzzzzzzzzzz.apps.googleusercontent.com"
    assert conn.state()["google"]["client"]["redirects"] == {} and conn.state()["google"]["client"]["path"] == ""


def test_the_live_check_counts_per_account_and_says_what_to_fix(host, conn):
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": CID, "GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-sec",
                     "GOOGLE_REFRESH_TOKEN_HOME": "1//home", "GOOGLE_REFRESH_TOKEN_OLD": "1//old"}
    host._settings["GMAIL_ACCOUNTS"] = "home=ann@gmail.com,old=ann@old.example"
    conn._save_google_meta({"client": {"id": CID}, "accounts": {"home": {"parts": ["gmail", "calendar"], "linkedAt": 5}}})

    def token(form, headers):
        return (200, {"access_token": "ya29.home"}) if form["refresh_token"] == "1//home" else (400, {"error": "invalid_grant"})
    disabled = {"error": {"code": 403, "message": "Google Calendar API has not been used in project 123456789012 before or it is disabled.",
                          "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}]}}
    host.http_answers = [("oauth2.googleapis.com/token", token, None),
                         ("gmail.googleapis.com", 200, {"emailAddress": "ann@gmail.com", "messagesTotal": 12345}),
                         ("calendar/v3", 403, disabled)]
    check = conn.google_check()
    assert check["ok"] is False and check["at"] == int(host.t)
    home, old = check["accounts"]
    assert home["token"]["ok"] and home["apis"]["gmail"] == {"state": "ok", "count": 12345}
    assert home["apis"]["calendar"]["state"] == "disabled"
    assert home["apis"]["calendar"]["fixUrl"] == ("https://console.cloud.google.com/flows/enableapi?apiid=calendar-json.googleapis.com"
                                                  "&project=123456789012")
    assert home["apis"]["contacts"] == {"state": "skipped", "count": 0}, "not linked for Contacts: not asked"
    assert not any("people.googleapis.com" in c[1] for c in host.http_calls)
    assert old["token"]["ok"] is False and "link it again" in old["token"]["message"] and old["apis"] == {}
    assert conn.state()["google"]["check"] == check, "kept: the apps show it without asking Google again"
    bearer = [c for c in host.http_calls if "googleapis.com/gmail" in c[1]]
    assert bearer and "ya29" not in json.dumps(conn.state()), "the access token is never kept or answered"
    # all good
    host._secrets.pop("GOOGLE_REFRESH_TOKEN_OLD")
    host.http_answers[2] = ("calendar/v3", 200, {"items": [{"id": "a"}, {"id": "b"}]})
    check = conn.google_check()
    assert check["ok"] and check["accounts"][0]["apis"]["calendar"] == {"state": "ok", "count": 2}


# -- Telegram QR -------------------------------------------------------------------------------

def small_string(bits):
    """go-qrcode's ToSmallString(false) (what tdl prints), with its 4-module quiet zone."""
    n = len(bits) + 8
    full = [[False] * n for _ in range(n)]
    for y, row in enumerate(bits):
        for x, b in enumerate(row):
            full[y + 4][x + 4] = bool(b)
    out = []
    for y in range(0, n - 1, 2):
        line = ""
        for x in range(n):
            top, bot = full[y][x], full[y + 1][x]
            if top == bot:
                line += " " if top else "█"
            else:
                line += "▄" if top else "▀"
        out.append(line)
    if n % 2:
        out.append("".join(" " if b else "▀" for b in full[n - 1]))
    return "\n".join(out) + "\n"


def fake_qr(size=25, seed=1):
    rnd = random.Random(seed)
    m = [[rnd.random() < 0.5 for _ in range(size)] for _ in range(size)]
    for oy, ox in ((0, 0), (0, size - 7), (size - 7, 0)):
        for y in range(7):
            for x in range(7):
                m[oy + y][ox + x] = y in (0, 6) or x in (0, 6) or (2 <= y <= 4 and 2 <= x <= 4)
        for i in range(-1, 8):                     # the separators
            for y, x in ((oy - 1, ox + i), (oy + 7, ox + i), (oy + i, ox - 1), (oy + i, ox + 7)):
                if 0 <= y < size and 0 <= x < size:
                    m[y][x] = False
    return m


def as_rows(m):
    return ["".join("1" if b else "0" for b in r) for r in m]


def test_qr_codes_are_read_back_from_the_terminal_exactly():
    a, b = fake_qr(25, 1), fake_qr(29, 2)
    up = "\x1b[A" * 15
    text = "\x1b[34mScan QR code with your Telegram app...\x1b[0m\r\n" + small_string(a).replace("\n", "\r\n") + up \
        + small_string(b).replace("\n", "\r\n") + "\x1b[2K"
    frames = C.qr_frames(text)
    assert frames == [as_rows(a), as_rows(b)]
    assert C.qr_frames("no code here\n" + "█" * 40 + "\n") == []


def test_telegram_shows_each_new_code_asks_the_password_and_signs_in(host, conn):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    a, b = fake_qr(25, 3), fake_qr(25, 4)
    seen = []

    def until_password(proc):
        return "Enter 2FA Password: " if conn.login("telegram")["state"] == "qr" and len(seen) > 1 else None

    def after_password(proc):
        return "\r\nLogin successfully! ID: 42, Username: ann\r\n" if proc.written else None

    def code(text, rows):
        def f(proc):
            seen.append(rows)
            return text
        return f

    proc = FakeProc([code(small_string(a), as_rows(a)), lambda p: None if conn.login("telegram").get("qr", {}).get("rows") != as_rows(a) else small_string(b),
                     until_password, after_password])
    host.procs.append(proc)
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "qr")
    assert conn.login("telegram")["qr"]["size"] == 25
    wait_for(lambda: conn.login("telegram").get("qr", {}).get("rows") == as_rows(b) or conn.login("telegram")["state"] == "password")
    seen.append("b")
    wait_for(lambda: conn.login("telegram")["state"] == "password")
    with pytest.raises(C.Refused):
        conn.give("telegram", {"password": "a\nb"})
    conn.give("telegram", {"password": "hunter2"})
    wait_for(lambda: conn.login("telegram")["state"] == "done")
    assert proc.written == ["hunter2\r"]
    assert conn.login("telegram")["message"] == "Connected: @ann. Importing your chats now"
    assert host._settings["TELEGRAM_BACKUP_USER"] == "@ann"
    argv = next(a for a in host.ran if "bin/tdl" in a)
    assert argv[-5:] == ["login", "-T", "qr", "--storage", "type=bolt,path=/data/tg/config/session-signin"]
    assert host.replaced == [("/data/tg/config/session-signin/default", "/data/tg/config/session/default")]
    assert not any("hunter2" in line for line in conn.logs)


def test_telegram_signed_out_by_telegram_is_not_connected_and_a_new_sign_in_ends_it(host, conn):
    host._secrets.update(TG_APP)
    """The backup writes config/signed-out.json when Telegram refuses the session (2026-12-01: AUTH_KEY_UNREGISTERED
    for days while the app said Connected): the state says so, and a finished sign-in removes it, under the session's
    lock, so never while the backup is using the session."""
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    host.files.add("/data/tg/config/session/default")
    marker = "/data/tg/config/signed-out.json"
    assert conn.state()["telegram"] == {"signedIn": True, "user": "", "signedOut": None}
    host.jsons[marker] = {"reason": "AUTH_KEY_UNREGISTERED", "at": 1_800_000_000}
    host.files.add(marker)
    assert conn.state()["telegram"]["signedIn"] is False
    assert conn.state()["telegram"]["signedOut"] == {"reason": "AUTH_KEY_UNREGISTERED", "at": 1_800_000_000}
    host.jsons[marker] = {"reason": "<script>", "at": "soon"}       # only a code and a time ever pass
    assert conn.state()["telegram"]["signedOut"] == {"reason": "", "at": 0}
    host.procs.append(FakeProc(["Login successfully! ID: 42, Username: ann\r\n"]))
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "done")
    assert host.locks == ["/data/tg/config/.session.lock"]
    assert marker not in host.files and host.replaced[-1][1] == "/data/tg/config/session/default"


def test_a_sign_in_waits_for_the_backup_to_let_go_of_the_session(host, conn):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    host.lock_free = False
    host.procs.append(FakeProc(["Login successfully! ID: 42, Username: ann\r\n"]))
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "failed")
    assert "using the Telegram session" in conn.login("telegram")["message"] and host.replaced == []


def test_a_sign_in_that_did_not_finish_never_shows_telegram_connected(host, conn):
    host._secrets.update(TG_APP)
    """tdl writes its session file as soon as a sign-in starts (checked with tdl 0.20.3): it signs in to a store of
    its own, and only a finished sign-in becomes the session the state reads (setup-e2e run 45782542075: during the
    sign-in Telegram showed as connected and its history as imported)."""
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    staged = "/data/tg/config/session-signin/default"
    host.files.add(staged)                                   # what an earlier, unfinished sign-in left
    written = threading.Event()

    def tdl_starts(proc):
        host.files.add(staged)                               # tdl opens its store at once
        written.set()
        return small_string(fake_qr(25, 3))
    proc = FakeProc([tdl_starts, lambda p: None])            # then waits for a confirmation that never comes
    host.procs.append(proc)
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "qr")
    assert written.is_set() and conn.state()["telegram"]["signedIn"] is False
    conn.cancel_login("telegram")
    assert conn.state()["telegram"]["signedIn"] is False and host.replaced == []
    # a sign-in that fails keeps nothing either
    host.procs.append(FakeProc(["Error: rpc error code 400: AUTH_RESTART"]))
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "failed")
    assert conn.state()["telegram"]["signedIn"] is False and host.replaced == []


def test_a_finished_sign_in_the_server_cannot_keep_fails(host, conn):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"

    def refuse(src, dst):
        raise PermissionError(dst)
    host.replace = refuse
    host.procs.append(FakeProc(["Login successfully! ID: 42, Username: ann\r\n"]))
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "failed")
    assert "could not keep the session" in conn.login("telegram")["message"]
    assert "TELEGRAM_BACKUP_USER" not in host._settings and conn.state()["telegram"]["signedIn"] is False


def test_telegram_switches_its_module_on_first(host, conn):
    host._secrets.update(TG_APP)
    host.procs.append(FakeProc([]))
    login = conn.start_login("telegram", {})
    assert login["state"] == "starting" and "Switching on" in login["message"]
    wait_for(lambda: conn.login("telegram")["state"] == "failed")      # the fake tool ends at once
    assert "telegram" in host._settings["MODULES"] and "media" in host._settings["MODULES"]
    assert "/data/tg/config" in host.made


# -- the bot ----------------------------------------------------------------------------------

TOKEN = "123456789:" + "A" * 35


def test_a_bot_token_telegram_does_not_know_is_refused_and_not_saved(host, conn):
    host.http_answers.append(("getMe", 401, {"ok": False}))
    login = conn.start_login("bot", {"token": TOKEN})
    assert login["state"] == "failed" and "does not know" in login["message"]
    assert "TELEGRAM_BOT_TOKEN" not in host._secrets
    with pytest.raises(C.Refused):
        conn.start_login("bot", {"token": "not a token"})


def test_the_bot_waits_for_the_owners_message_then_saves_and_restarts(host, conn):
    host.http_answers += [("getMe", 200, {"ok": True, "result": {"username": "ann_helper_bot"}}),
                          ("getUpdates", 200, {"ok": True, "result": [
                              {"update_id": 7, "message": {"chat": {"id": -100, "type": "group"}}},
                              {"update_id": 8, "message": {"chat": {"id": 4242, "type": "private"}}}]})]
    login = conn.start_login("bot", {"token": TOKEN})
    assert login["state"] in ("waiting", "done") and login["url"] == "https://t.me/ann_helper_bot"
    wait_for(lambda: conn.login("bot")["state"] == "done")
    assert host._secrets["TELEGRAM_BOT_TOKEN"] == TOKEN and host._settings["TELEGRAM_OWNER_ID"] == "4242"
    assert any("openclaw-gateway" in a and "--force-recreate" in a for a in host.ran)
    assert TOKEN not in json.dumps(conn.state()) and not any(TOKEN in line for line in conn.logs)


# -- WhatsApp and Tailscale --------------------------------------------------------------------

def test_whatsapp_needs_its_key_then_hands_the_token_to_the_importer(host, conn):
    with pytest.raises(C.Refused) as e:
        conn.start_login("whatsapp", {"email": "ann@gmail.com", "numbers": "15550100199"})
    assert e.value.code == "needs_keys"
    host._secrets["WHATSAPP_DECRYPTION_KEY"] = "1" * 64
    with pytest.raises(C.Refused):
        conn.start_login("whatsapp", {"email": "ann", "numbers": "15550100199"})
    login = conn.start_login("whatsapp", {"email": "ann@gmail.com", "numbers": "15550100199"})
    assert login["state"] in ("starting", "open_url")           # the module is switched on first
    wait_for(lambda: conn.login("whatsapp")["state"] == "open_url")
    assert "whatsapp" in host._settings["MODULES"] and host._settings["WHATSAPP_NUMBERS"] == "15550100199"
    assert conn.login("whatsapp")["url"] == C.EMBEDDED_SETUP
    host.answers["stack"] = (0, "master token written\nverified: master token successfully refreshes")
    conn.give("whatsapp", {"token": "oauth2_4/0AbcDefGhiJklMnoPqrStu"})
    wait_for(lambda: conn.login("whatsapp")["state"] == "done")
    run = next(a for a in host.ran if "whatsapp-importer" in a)
    assert run[-1] == "ann@gmail.com" and "oauth2_4/0AbcDefGhiJklMnoPqrStu" not in run       # on stdin only
    assert "oauth2_4/0AbcDefGhiJklMnoPqrStu" in host.inputs


def test_a_phone_added_lists_its_own_key_in_the_panel_at_once(host, conn):
    """A further phone's own key is in the web panel's list (and so the apps' Settings ▸ Secrets) as soon as the phone
    is added, not at the next apply of a secret (2026-12-07: listed by its phone row only, refused by secret.set)."""
    host._secrets["WHATSAPP_DECRYPTION_KEY"] = "1" * 64
    host._settings["MODULES"] = "suslik,whatsapp"
    refreshed = []
    host.refresh_panel = lambda: refreshed.append(host._settings["WHATSAPP_NUMBERS"]) or True
    conn.start_login("whatsapp", {"email": "ann@example.com", "numbers": "15550100199"})
    assert refreshed == []                                      # one phone: no key of its own
    conn.start_login("whatsapp", {"email": "ann@example.com", "numbers": "15550100199 15550100042"})
    assert refreshed == ["15550100199 15550100042"]
    conn.start_login("whatsapp", {"email": "bob@example.com", "numbers": "15550100199 15550100042"})
    assert len(refreshed) == 1                                  # the same phones: nothing to list again


def test_the_panel_list_is_refreshed_only_where_its_files_are_this_users(tmp_path, monkeypatch):
    h = C.Host(str(tmp_path))
    ran = []
    monkeypatch.setattr(h, "run", lambda argv, **kw: ran.append(argv) or (0, ""))
    assert h.refresh_panel() is False and ran == []             # no panel set up here
    (tmp_path / "secrets-panel" / "data").mkdir(parents=True)
    (tmp_path / "secrets-panel" / "data" / "internal-api.token").write_text("t" * 43)
    assert h.refresh_panel() is True and ran[0][-1].endswith("scripts/refresh-secrets-status.py")
    monkeypatch.setattr(C.os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)
    assert h.refresh_panel() is False and len(ran) == 1         # another user's files: never written as this one


def test_numbers_must_be_digits(host, conn):
    host._secrets["WHATSAPP_DECRYPTION_KEY"] = "1" * 64
    with pytest.raises(C.Refused):
        conn.start_login("whatsapp", {"email": "ann@gmail.com", "numbers": "phone"})


def test_tailscale_shows_its_sign_in_page_then_reports_the_tailnet(host, conn):
    host._settings["MODULES"] = "suslik,tailnet"
    host.answers["docker"] = (0, json.dumps({"BackendState": "Running"}))
    host.procs.append(FakeProc(['{"AuthURL": "https://login.tailscale.com/a/abc123", "BackendState": "NeedsLogin"}\n',
                                lambda p: '{"BackendState": "Running"}\n' if conn.login("tailnet")["state"] == "open_url" else None]))
    conn.start_login("tailnet", {})
    wait_for(lambda: conn.login("tailnet")["state"] == "done")
    assert conn.state()["tailnet"]["state"] == "Running"


def test_cancel_stops_a_sign_in(host, conn):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    host.procs.append(FakeProc([lambda p: None] * 1))
    conn.start_login("telegram", {})
    assert conn.cancel_login("telegram")["state"] == "cancelled"


# -- HTTP --------------------------------------------------------------------------------------

def test_the_http_side_wants_the_bearer_and_answers_errors_as_json(host, conn):
    from http.server import ThreadingHTTPServer
    import urllib.request
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(method, path, body=None, token="t0ken"):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": f"Bearer {token}", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        assert call("GET", "/v1/state", token="wrong")[0] == 401
        status, st = call("GET", "/v1/state")
        assert status == 200 and "keys" in st
        assert call("PUT", "/v1/modules/meetings", {"on": "yes"})[0] == 400
        assert call("GET", "/v1/logins/telegram") == (404, {"error": "no sign-in ran", "code": "no_login"})
        assert call("PUT", "/v1/keys", {"id": RID, "changes": {"PATH": "x"}})[1]["code"] == "unknown_key"
        assert call("GET", "/nowhere")[0] == 404
        assert call("GET", "/v1/updates", token="wrong")[0] == 401
        status, up = call("GET", "/v1/updates")          # Settings > Updates (scripts/updates_view.py)
        assert status == 200 and {"running", "latest", "newer", "checkedAt", "changes", "updateNow"} <= set(up)
        assert up["channel"] == "stable"                  # the default when UPDATE_CHANNEL is unset
        assert call("PUT", "/v1/updates/channel", {"channel": "nightly"}) == (
            400, {"error": "channel must be stable or upstream", "code": "bad_channel"})
        assert call("PUT", "/v1/updates/channel", {"channel": "upstream"}) == (200, {"channel": "upstream"})
        assert host._settings["UPDATE_CHANNEL"] == "upstream"
        assert call("GET", "/v1/updates/channel") == (200, {"channel": "upstream"})
        assert call("GET", "/v1/updates")[1]["channel"] == "upstream"
    finally:
        srv.shutdown()


# -- a connection whose image this server cannot get ------------------------------------------

# An invented stack: two modules whose images are built from the tree, and a release lock that pins only one of them.
MINI_COMPOSE = """services:
  meeting-sync:
    build:
      context: ./meetings
    image: ${IMAGE_PREFIX:-mybot}/meeting-sync:${IMAGE_TAG:-latest}
    profiles: ["meetings"]
  google-actions:
    build:
      context: ./google
    image: ${IMAGE_PREFIX:-mybot}/google-actions:${IMAGE_TAG:-latest}
    profiles: ["google"]
  ts-openclaw:
    image: tailscale/tailscale:v9.9.9
    profiles: ["tailnet"]
"""
RELEASE = {"IMAGE_SOURCE": "pull", "IMAGE_REGISTRY": "ghcr.io", "IMAGE_NAMESPACE": "example-org/assistant", "IMAGE_TAG": ""}


class ImageHost(FakeHost):
    """A FakeHost on a real (tiny) tree: `here` are the images Docker has; every `stack config` answers both services."""

    def __init__(self, root, here=(), settings=None):
        super().__init__(settings=settings)
        self.root, self.here, self.looked = str(root), set(here), 0

    def run(self, argv, input=None, timeout=1800):
        if argv[-3:] == ["config", "--format", "json"]:
            self.looked += 1
            return 0, json.dumps({"services": {n: {"image": f"ghcr.io/example-org/assistant/{n}:v4.5.6"}
                                               for n in ("meeting-sync", "google-actions")}})
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0, "sha256:1") if argv[-1].split("/")[-1].split(":")[0] in self.here else (1, "No such image")
        return super().run(argv, input, timeout)


def mini_tree(tmp_path, lock_names=("google-actions",)):
    root = tmp_path / "tree"
    (root / "stack").mkdir(parents=True)
    (root / "stack" / "compose.yml").write_text(MINI_COMPOSE)
    (root / "VERSION").write_text("4.5.6\n")
    if lock_names is not None:
        (root / "images.lock").write_text("".join(f"{n} ghcr.io/example-org/assistant/{n}@sha256:{c * 64}\n"
                                                  for n, c in zip(lock_names, "ab")))
    return root


def test_a_release_without_a_modules_image_marks_that_connection_unavailable_and_refuses_it(tmp_path):
    host = ImageHost(mini_tree(tmp_path), settings=RELEASE)
    conn = C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append)
    st = conn.state()
    assert set(st["unavailable"]) == {"meetings"}        # google-actions is in the lock; tailnet builds nothing
    assert "meeting-sync" in st["unavailable"]["meetings"] and "can't build" in st["unavailable"]["meetings"]
    looked = host.looked
    conn.state()
    assert host.looked == looked                         # looked at once, not on every poll of the apps

    from http.server import ThreadingHTTPServer
    import urllib.request
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def put(on):
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/v1/modules/meetings", method="PUT",
                                     data=json.dumps({"on": on}).encode(),
                                     headers={"authorization": "Bearer t0ken", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        status, body = put(True)
        assert status == 409 and body["code"] == "unavailable" and "meeting-sync" in body["error"]
        assert "meetings" not in host.settings()["MODULES"] and conn.busy is None
        assert put(False) == (200, {"started": False})    # off is never refused
    finally:
        srv.shutdown()


@pytest.mark.parametrize("why, here, settings, lock_names", [
    ("its image was built here (a pre-release, or ./install module add)", {"meeting-sync"}, RELEASE, ("google-actions",)),
    ("the lock pins it", set(), RELEASE, ("google-actions", "meeting-sync")),
    ("the images come by tag from a registry, no lock", set(), RELEASE, None),
])
def test_a_connection_whose_image_is_here_or_can_be_pulled_is_offered(tmp_path, why, here, settings, lock_names):
    host = ImageHost(mini_tree(tmp_path, lock_names), here=here, settings=settings)
    assert C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append).unavailable() == {}, why


def test_a_server_that_builds_its_images_offers_only_what_it_built(tmp_path):
    host = ImageHost(mini_tree(tmp_path), here={"google-actions"}, settings={"IMAGE_SOURCE": "build"})
    assert set(C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append).unavailable()) == {"meetings"}


def test_a_connection_that_is_on_is_never_unavailable_so_it_can_be_switched_off(tmp_path):
    host = ImageHost(mini_tree(tmp_path), settings={**RELEASE, "MODULES": "suslik,auth,meetings"})
    assert C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append).unavailable() == {}
    # one of its two modules on (Gmail without Calendar), the image of the other missing: still offered
    host = ImageHost(mini_tree(tmp_path / "b", ("meeting-sync",)), settings={**RELEASE, "MODULES": "suslik,gmail"})
    assert C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append).unavailable() == {}
    host = ImageHost(mini_tree(tmp_path / "c", ("meeting-sync",)), settings={**RELEASE, "MODULES": "suslik"})
    assert set(C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append).unavailable()) == {"google"}


def test_what_cannot_be_read_hides_nothing(tmp_path):
    host = ImageHost(tmp_path / "no-tree", settings=RELEASE)             # no compose file
    assert C.Connector(host, state_dir=str(tmp_path / "s1"), log=[].append).unavailable() == {}
    root = mini_tree(tmp_path)
    (root / "images.lock").write_text("not a lock\n")                  # a broken lock
    assert C.Connector(ImageHost(root, settings=RELEASE), state_dir=str(tmp_path / "s2"), log=[].append).unavailable() == {}


def test_a_switch_looks_again(tmp_path):
    host = ImageHost(mini_tree(tmp_path), settings={"IMAGE_SOURCE": "build"})
    conn = C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append)
    assert "meetings" in conn.unavailable()
    host.here.add("meeting-sync")                        # e.g. ./install module add meetings, then remove
    assert "meetings" in conn.unavailable()              # still the earlier look
    conn._switch("tailnet", True, None)
    assert "meetings" not in conn.unavailable()
    host.t += C.Connector.UNAVAILABLE_S + 1
    host.here.clear()
    assert "meetings" in conn.unavailable()


# -- Telegram's login link --------------------------------------------------------------------

QR_CASES = json.load(open(os.path.join(ROOT, "tests", "fixtures", "qr-login-links.json"), encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", QR_CASES, ids=lambda c: f"{c['level']}{len(c['rows'])}")
def test_a_clean_qr_code_is_read_back_to_its_text(case):
    version = (len(case["rows"]) - 17) // 4
    assert C.qr_text(case["rows"]) == (case["text"] if version <= 10 else "")


def test_a_qr_code_with_one_module_wrong_is_not_read():
    rows = list(QR_CASES[0]["rows"])
    y = 20
    rows[y] = rows[y][:30] + ("0" if rows[y][30] == "1" else "1") + rows[y][31:]
    assert C.qr_text(rows) == ""
    assert C.qr_text(["0" * 21] * 21) == ""


def test_telegram_gives_the_app_the_login_link_and_asks_for_the_cloud_password(host, conn):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    case = QR_CASES[0]
    m = [[b == "1" for b in r] for r in case["rows"]]
    seen = threading.Event()
    proc = FakeProc([small_string(m),
                     lambda p: "\r\n? Enter 2FA Password: \x1b[6n" if seen.is_set() else None,
                     lambda p: "\r\nLogin successfully! ID: 7, Username: ann\r\n" if len(p.written) == 2 else None])
    host.procs.append(proc)
    conn.start_login("telegram", {"method": "phone", "phone": "+447700900123"})    # nothing but the QR sign-in
    assert next(a for a in host.ran if "bin/tdl" in a)[-4:-2] == ["-T", "qr"]
    wait_for(lambda: conn.login("telegram")["state"] == "qr")
    assert conn.login("telegram")["link"] == case["text"]
    assert "Open the link in Telegram" in conn.login("telegram")["message"]
    seen.set()                                           # he confirmed in Telegram; it asks for the password
    wait_for(lambda: conn.login("telegram")["state"] == "password")
    assert conn.login("telegram")["message"] == "Your Telegram account has a cloud password. Enter it here to finish signing in."
    with pytest.raises(C.Refused):
        conn.give("telegram", {"code": "12345"})                                   # no code is ever taken
    conn.give("telegram", {"password": "hunter2"})
    wait_for(lambda: conn.login("telegram")["state"] == "done")
    assert proc.written == ["\x1b[1;1R", "hunter2\r"]                            # the cursor answer, then the password
    assert not any("hunter2" in line or "token=" in line for line in conn.logs)


@pytest.mark.parametrize("output,said", [
    ("Error: 2fa auth: rpc error code 400: PASSWORD_HASH_INVALID", "That cloud password is not right"),
    ("Error: qr auth: rpc error code 420: FLOOD_WAIT (300)", "wait 5 minutes"),
    ("Error: rpc error code 420: FLOOD_WAIT (45)", "wait 45 seconds"),
    ("Error: rpc error code 400: SOMETHING_NEW_HERE", "(something new here)"),
    ("Error: context canceled", "Telegram did not sign in"),
])
def test_telegrams_own_error_is_said_plainly(host, conn, output, said):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    host.procs.append(FakeProc([output]))
    conn.start_login("telegram", {})
    wait_for(lambda: conn.login("telegram")["state"] == "failed")
    assert said in conn.login("telegram")["message"]


# -- the owner reads key labels, never variable names --------------------------------------------

UPPER_SNAKE = __import__("re").compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")


def test_no_message_for_the_owner_names_a_variable():
    """Every sentence the apps show as is (a refusal, a sign-in message, a format problem, Telegram's reason) says
    what a key is called in the apps, not its name in secrets.env."""
    import ast
    tree = ast.parse(open(os.path.join(ROOT, "scripts", "connector.py"), encoding="utf-8").read())
    texts = []

    def text_of(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value for v in node.values if isinstance(v, ast.Constant))
        if isinstance(node, ast.IfExp):
            return text_of(node.body) + " " + text_of(node.orelse)
        if isinstance(node, ast.BinOp):
            return text_of(node.left) + text_of(node.right)
        return ""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name == "Refused" and len(node.args) >= 3:
                texts.append(text_of(node.args[2]))
            texts += [text_of(k.value) for k in node.keywords if k.arg == "message"]
    texts += list(C.TELEGRAM_ERRORS.values()) + [k["label"] + " " + k["description"] + " " + k["hint"] for k in C.catalog()]
    for key in C.KEY_NAMES:
        texts.append(C.problem(key, "has space"))
        texts.append(C.problem(key, "1.apps.googleusercontent.com"))
        texts.append(C.telegram_failure("rpc error code 400: SOME_NEW_ERROR", False))
    assert len(texts) > 60
    bad = [t for t in texts if UPPER_SNAKE.search(t)]
    assert bad == []


@pytest.mark.parametrize("provider,required", [
    ("anthropic-key", ["ANTHROPIC_API_KEY"]), ("openai-key", ["OPENAI_API_KEY"]), ("claude-subscription", []),
])
def test_the_catalog_requires_the_providers_key_only(host, conn, provider, required):
    host._settings["AI_PROVIDER"] = provider
    cat = conn.state()["catalog"]
    assert [k["key"] for k in cat if k["required"]] == required
    assert not next(k for k in cat if k["key"] == "TELEGRAM_BOT_TOKEN")["required"]


# -- history imports: only when he says yes, then at once ---------------------------------------

def test_a_sign_in_starts_the_first_import_at_once(host, conn):
    host._secrets.update(TG_APP)
    host._settings["MODULES"] = "suslik,auth,media,telegram"
    host.procs.append(FakeProc(["\r\nLogin successfully! ID: 7, Username: ann\r\n"]))
    conn.start_login("telegram", {})
    wait_for(lambda: conn.state()["imports"].get("telegram", {}).get("state") == "done")
    assert ["docker", "exec", "bot-scheduler-1", "python3", "stack/scheduler/scheduler.py", "--once", "telegram-backup"] in host.ran
    assert conn.login("telegram")["message"] == "Connected: @ann. Importing your chats now"

    outcome = conn.state()["imports"]["telegram"]["outcome"]
    # done means backed up on the server, and says so: one backup made (memory takes it on its own schedule)
    assert outcome["state"] == "done" and outcome["result"] == {"count": 1, "unit": "backup made"}


def _scheduler_log(conn, job, text):
    logs = os.path.join(conn.more.base, "scheduler", "logs")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, f"{job}.log"), "w") as f:
        f.write(text)


def test_a_first_import_that_skipped_itself_is_not_done(host, conn, tmp_path):
    """ui-truth 2.8: the backup job ends 0 when it skips itself ("skipped: …"); that is not a backup."""
    conn.more.base = str(tmp_path)
    _scheduler_log(conn, "telegram-backup", "[x] START telegram-backup\nskipped: telegram is off\n")
    conn.start_import("telegram")
    wait_for(lambda: conn.state()["imports"]["telegram"]["state"] != "importing")
    imp = conn.state()["imports"]["telegram"]
    assert imp["state"] == "failed" and imp["outcome"]["reason"] == conn.IMPORT_SKIPPED and "telegram" not in imp["outcome"]["reason"]


def test_a_run_asked_for_now_is_followed_to_its_real_outcome(host, conn, tmp_path):
    """ui-truth 2.5: "Run now" answered {ok} at the thread's start and only logged the exit code. Now queued, then
    done with what the run printed as RESULT (else what memory gained), or failed with a plain reason."""
    conn.more.base = str(tmp_path)
    _scheduler_log(conn, "demo-copy", "[x] START demo-copy\nRESULT 3 old\n[y] START demo-copy\nfetched\nRESULT 12 messages\n")
    first = conn.run_job("demo-copy")
    assert first["state"] in ("queued", "running", "done") and first["since"] == 1_800_000_000
    wait_for(lambda: conn.job_run("demo-copy")["state"] == "done")
    assert conn.job_run("demo-copy")["result"] == {"count": 12, "unit": "messages"}
    _scheduler_log(conn, "demo-copy", "")
    counts = iter([5, 9])
    conn.run_job("demo-copy", count=lambda: next(counts))
    wait_for(lambda: conn.job_run("demo-copy")["state"] == "done")
    assert conn.job_run("demo-copy")["result"] == {"count": 4, "unit": "item"}
    for counts in (iter([9, 9]), None):     # memory did not grow, or cannot be read: unknown, not "nothing new"
        conn.run_job("demo-copy", count=(lambda c=counts: next(c)) if counts else None)
        wait_for(lambda: conn.job_run("demo-copy")["state"] == "done")
        assert conn.job_run("demo-copy")["result"] == {"count": None, "unit": "item"}
    for rc, word in ((2, "unknown"), (126, "unreachable"), (1, "failed")):
        host.answers["exec"] = (rc, "boom: Traceback")
        conn.run_job("demo-copy")
        wait_for(lambda: conn.job_run("demo-copy")["state"] == "failed")
        assert conn.job_run("demo-copy")["reason"] == conn.RUN_REASONS[word]
    host.answers["exec"] = (1, "")
    os.makedirs(os.path.join(conn.more.base, "scheduler"), exist_ok=True)
    with open(os.path.join(conn.more.base, "scheduler", "demo-copy.json"), "w") as f:
        json.dump({"last_start": 1_800_000_000, "result": "timeout"}, f)
    conn.run_job("demo-copy")
    wait_for(lambda: conn.job_run("demo-copy")["state"] == "failed")
    assert conn.job_run("demo-copy")["reason"] == conn.RUN_REASONS["timeout"]
    with open(os.path.join(conn.more.base, "scheduler", "demo-copy.json"), "w") as f:
        json.dump({"last_start": 1_700_000_000, "running": True}, f)
    conn.run_job("demo-copy")
    wait_for(lambda: conn.job_run("demo-copy")["state"] == "failed")
    assert conn.job_run("demo-copy")["reason"] == conn.RUN_REASONS["busy"]


def test_the_whatsapp_key_is_taken_as_whatsapp_shows_it(host, conn):
    shown = "1234 5678 9012 3456\n7890 1234 5678 9012\n3456-7890-1234-5678 9012 3456 7890 1234"
    conn.set_keys(RID, {"WHATSAPP_DECRYPTION_KEY": shown})
    assert host._secrets["WHATSAPP_DECRYPTION_KEY"] == "1234567890123456789012345678901234567890123456789012345678901234"


# -- each further WhatsApp phone's own key, set from the apps ----------------------------------

PHONES = "15550100199 15550100143 15550100144"


def test_each_further_whatsapp_phone_has_its_own_key_in_the_catalog(host, conn):
    host._settings.update(WHATSAPP_NUMBERS=PHONES, MODULES="suslik,auth,media,whatsapp")
    host._secrets = {"WHATSAPP_DECRYPTION_KEY_15550100143": "2" * 64}
    st = conn.state()
    cat = [k for k in st["catalog"] if k["key"].startswith("WHATSAPP_DECRYPTION_KEY")]
    assert [k["key"] for k in cat] == ["WHATSAPP_DECRYPTION_KEY", "WHATSAPP_DECRYPTION_KEY_15550100143",
                                       "WHATSAPP_DECRYPTION_KEY_15550100144"]
    assert [k["label"] for k in cat] == ["WhatsApp backup key", "WhatsApp backup key (+0143)", "WhatsApp backup key (+0144)"]
    assert all(k["pattern"] == cat[0]["pattern"] and k["hint"] == "64 characters, 0-9 and a-f" and k["required"] for k in cat)
    assert "15550100143" not in cat[1]["label"] + cat[1]["description"]          # only the last four digits
    assert st["keys"]["WHATSAPP_DECRYPTION_KEY_15550100143"] == {"set": True, "last4": "2222"}
    assert st["keys"]["WHATSAPP_DECRYPTION_KEY_15550100144"] == {"set": False, "last4": None}
    assert "2" * 64 not in json.dumps(st)
    assert "WHATSAPP_DECRYPTION_KEY_15550100199" not in st["keys"]                # the first phone uses the shared key


def test_the_app_pattern_takes_the_key_as_whatsapp_shows_it_and_the_server_keeps_64_digits():
    import re as _re
    pattern = next(k["pattern"] for k in C.catalog({"WHATSAPP_NUMBERS": PHONES}) if k["key"].endswith("_15550100143"))
    assert _re.match(pattern, "1" * 64) and _re.match(pattern, " ".join(["1234"] * 16))
    assert not _re.match(pattern, "1" * 63) and not _re.match(pattern, "1" * 65) and not _re.match(pattern, "g" * 64)
    assert _re.match(pattern, " ".join(["FAB7", "06ee"] * 8))              # WhatsApp's key is hex (2026-12-07)


def test_a_further_phones_key_is_saved_under_its_own_name(host, conn):
    host._settings["WHATSAPP_NUMBERS"] = PHONES
    conn.set_keys(RID, {"WHATSAPP_DECRYPTION_KEY_15550100144": " ".join(["9876"] * 16)})
    assert host._secrets == {"WHATSAPP_DECRYPTION_KEY_15550100144": "9876" * 16}
    conn.set_keys("c" * 16, {"WHATSAPP_DECRYPTION_KEY_15550100144": " ".join(["FAB7", "06ee"] * 8) + "\n"})
    assert host._secrets == {"WHATSAPP_DECRYPTION_KEY_15550100144": "fab706ee" * 8}  # hex letters kept, lower case
    with pytest.raises(C.Refused) as e:
        conn.set_keys("b" * 16, {"WHATSAPP_DECRYPTION_KEY_15550100143": "123"})
    assert e.value.code == "bad_value" and "WhatsApp backup key" in e.value.args[0] and "1555" not in e.value.args[0]


@pytest.mark.parametrize("key", ["WHATSAPP_DECRYPTION_KEY_15550100199",     # the first phone: the shared key
                                 "WHATSAPP_DECRYPTION_KEY_15550100777",     # not one of his phones
                                 "WHATSAPP_DECRYPTION_KEY_X"])
def test_only_his_further_phones_keys_can_be_set(host, conn, key):
    host._settings["WHATSAPP_NUMBERS"] = PHONES
    with pytest.raises(C.Refused) as e:
        conn.set_keys(RID, {key: "1" * 64})
    assert e.value.code == "unknown_key" and host._secrets == {}


def test_a_further_phones_key_reaches_the_importer_only():
    """stack-init hands every WHATSAPP_DECRYPTION_KEY_<number> to the importer's own secrets file, so the next
    import (whatsapp-importer/import.sh) reads it by the same name."""
    init = C._load("stack_init", "scripts/stack-init.py")
    assert all(init.WHATSAPP_KEYS.match(k) for k in C.wa_number_keys({"WHATSAPP_NUMBERS": PHONES}))
    sh = open(os.path.join(ROOT, "whatsapp-importer", "import.sh"), encoding="utf-8").read()
    assert 'KEYVAR="WHATSAPP_DECRYPTION_KEY_$N"' in sh


def test_messages_name_a_further_phones_key_by_its_label():
    assert C.human("Set WHATSAPP_DECRYPTION_KEY_15550100143 first") == "Set the WhatsApp backup key (+0143) first"


def test_no_history_is_imported_before_he_opts_in():
    """A set-up server runs neither import (their modules are off); the feeders, the memory import and the
    scheduler's jobs follow the modules; only a sign-in the owner starts switches one on."""
    import re as _re
    boot = C._load("boot", "scripts/setup_boot.py")
    for provider in ("anthropic-key", "openai-key", "claude-subscription"):
        mods = boot.merge_answers({"AI_PROVIDER": provider}, "x.sslip.io", "https://p")["MODULES"].split(",")
        assert not {"telegram", "whatsapp", "media"} & set(mods), provider
    mi = C._load("mi", "scripts/memory_import.py")
    assert mi.sources_on({"MODULES": "suslik,proactive"}) == []
    assert set(mi.sources_on({"MODULES": "suslik,telegram,whatsapp"})) >= {"telegram", "whatsapp"}
    jobs = open(os.path.join(ROOT, "config", "jobs.toml"), encoding="utf-8").read()
    for block in _re.split(r"(?m)^(?=\[jobs\.)", jobs):
        head = _re.match(r"\[jobs\.([a-z0-9-]+)\]", block)
        if head and _re.search(r"telegram|whatsapp", head.group(1)):
            assert _re.search(r'(?m)^module = "(telegram|whatsapp)"$', block), head.group(1)
    assert set(C.Connector.IMPORT_JOBS.values()) <= set(_re.findall(r"(?m)^\[jobs\.([a-z0-9-]+)\]", jobs))


def test_the_whole_google_setup_over_http_against_a_fake_google(host, conn, monkeypatch):
    """The wizard's server half end to end: the connector's HTTP side with its real Google calls (token endpoint,
    consent-page probe, the three APIs) sent to a fake Google on localhost."""
    import http.server
    seen = []

    class FakeGoogleHttp(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            seen.append(("GET", u.path, self.headers.get("authorization")))
            if u.path == "/auth":
                self.send_response(302)
                ok = q["redirect_uri"][0] in (CALLBACK, "http://localhost:8765/")
                self.send_header("location", "https://accounts.google.com/v3/signin/identifier?x=1" if ok
                                 else auth_error("redirect_uri_mismatch"))
                self.end_headers()
            elif self.headers.get("authorization") != "Bearer ya29.fresh":
                self._json(401, {"error": {"code": 401}})
            elif u.path == "/gmail":
                self._json(200, {"messagesTotal": 1234})
            elif u.path == "/calendar":
                self._json(200, {"items": [{}, {}, {}]})
            else:
                self._json(200, {"totalPeople": 77})

        def do_POST(self):
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["content-length"])).decode())
            seen.append(("POST", self.path, form.get("grant_type", [""])[0]))
            if form["client_secret"][0] != "GOCSPX-fake":
                return self._json(401, {"error": "invalid_client", "error_description": "The provided client secret is invalid."})
            grant = form["grant_type"][0]
            if grant == "authorization_code" and form["code"][0] == "4/real-code-from-google":
                return self._json(200, {"refresh_token": "1//linked", "id_token": id_token("ann@gmail.com"), "access_token": "ya29.x",
                                        "scope": f"openid email {G}gmail.readonly {G}calendar.readonly {G}contacts.readonly"})
            if grant == "refresh_token" and form["refresh_token"][0] == "1//linked":
                return self._json(200, {"access_token": "ya29.fresh"})
            return self._json(400, {"error": "invalid_grant", "error_description": "Malformed auth code."})

    google = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGoogleHttp)
    threading.Thread(target=google.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{google.server_address[1]}"
    monkeypatch.setattr(C, "GOOGLE_TOKEN", base + "/token")
    monkeypatch.setattr(C, "GOOGLE_AUTH", base + "/auth")
    monkeypatch.setattr(C, "GOOGLE_APIS", (("gmail", "gmail.googleapis.com", base + "/gmail"),
                                           ("calendar", "calendar-json.googleapis.com", base + "/calendar"),
                                           ("contacts", "people.googleapis.com", base + "/people")))
    gl = conn.google_link()
    monkeypatch.setattr(gl, "TOKEN", base + "/token")
    host.http = lambda *a, **k: C.Host.http(host, *a, **k)
    host.probe = lambda *a, **k: C.Host.probe(host, *a, **k)
    host._settings["MODULES"] = "suslik,gmail,calendar"
    server = C.ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: TOKEN_FOR_E2E))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"

    def call(method, path, body=None):
        req = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": f"Bearer {TOKEN_FOR_E2E}", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    try:
        status, out = call("POST", "/v1/google/client", {"id": "f" * 16, "clientId": CID, "clientSecret": "GOCSPX-wrong", "callback": CALLBACK})
        assert status == 400 and "not the client's secret" in out["error"]
        status, out = call("POST", "/v1/google/client", {"id": "e" * 16, "clientId": CID, "clientSecret": "GOCSPX-fake",
                                                         "callback": CALLBACK, "type": "web", "path": "personal"})
        assert status == 200 and out["ok"], out
        st = call("GET", "/v1/state")[1]["google"]
        assert st["client"]["redirects"] == {CALLBACK: "ok", "http://localhost:8765/": "ok"} and st["client"]["path"] == "personal"
        status, login = call("POST", "/v1/logins/google", {"label": "personal", "redirectUri": CALLBACK})
        assert login["state"] == "open_url"
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)["state"][0]
        # what the gateway's public callback does with Google's answer
        status, _ = call("POST", "/v1/logins/google/input", {"state": state, "code": "4/real-code-from-google"})
        assert status == 200
        wait_for(lambda: call("GET", "/v1/logins/google")[1]["state"] in ("done", "failed"), 10)
        assert call("GET", "/v1/logins/google")[1] == {"id": "google", "state": "done", "message": "Connected: ann@gmail.com",
                                                      "at": int(host.t)}
        status, check = call("POST", "/v1/google/check", {})
        assert status == 200 and check["ok"], check
        assert {p: v["count"] for p, v in check["accounts"][0]["apis"].items()} == {"gmail": 1234, "calendar": 3, "contacts": 77}
        assert host._secrets["GOOGLE_REFRESH_TOKEN_PERSONAL"] == "1//linked"
        state_text = json.dumps(call("GET", "/v1/state")[1])
        assert "GOCSPX" not in state_text and "1//linked" not in state_text and "ya29" not in state_text
    finally:
        server.shutdown()
        google.shutdown()


TOKEN_FOR_E2E = "t" * 40


# -- Drive and Sheets, read-only, from the apps (DRIVE_ID) ----------------------------------------------------------

OAUTH_CALLBACK = CALLBACK.replace("/google/callback", "/oauth/callback")       # what the gateway sends for oauth2 ways


def drive_google(scope_extra, email="ann@gmail.com"):
    fake = FakeGoogle({"refresh_token": "1//wider", "id_token": id_token(email),
                       "scope": f"openid email {G}gmail.readonly {G}calendar.readonly {G}contacts.readonly {scope_extra}"})
    real = C._load("gl2", "scripts/google-link.py")
    fake.DRIVE_SCOPES, fake.DRIVE_READ_SCOPES = real.DRIVE_SCOPES, real.DRIVE_READ_SCOPES
    return fake


def linked(host):
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": CID, "GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-sec", "GOOGLE_REFRESH_TOKEN_HOME": "1//old"}
    host._settings.update({"MODULES": "suslik,gmail,calendar", "GMAIL_ACCOUNTS": "home=ann@gmail.com"})


def test_drive_is_a_row_in_both_lists_the_installed_apps_draw(host, conn):
    linked(host)
    st = conn.state()
    ext = next(e for e in st["extensions"] if e["id"] == "google-drive")
    more = next(c for c in st["more"]["connectors"] if c["id"] == "google-drive")
    assert ext["signin"]["ways"][0]["kind"] == "oauth2" and ext["actions"] == ["signin"] and ext["state"] == "off"
    assert more["auth"][0]["kind"] == "oauth2" and more["multiple"] is True and more["state"] == "off"
    assert more["kind"] == "form" and more["source"] == "catalog"              # the gateway's shapeConnector keeps it
    assert "drive.googleapis.com,docs.googleapis.com,sheets.googleapis.com,slides.googleapis.com&project=123456789012" in ext["link"]["url"]
    assert "full access to your Drive" in ext["blurb"] and conn.drive_ext() == ext
    with_shown = conn.with_shown({"extensions": [], "accounts": [], "destinations": []})
    assert [e["id"] for e in with_shown["extensions"]][:1] == ["google-drive"]


def test_allow_with_google_adds_drive_and_sheets_to_the_linked_account(host, conn):
    linked(host)
    fake = drive_google(f"{G}drive")
    conn._gl = fake
    row = conn.drive_route("POST", "ext", ["signin"], {"way": "oauth2", "redirect": OAUTH_CALLBACK}, {})
    url = row["signin"]["login"]["url"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert q["redirect_uri"] == [CALLBACK], "Google answers to the address the owner's client already has"
    assert set(q["scope"][0].split()) == {"openid", "email", G + "drive"}, "full Drive, added to what it allows"
    assert q["include_granted_scopes"] == ["true"] and q["access_type"] == ["offline"] and q["login_hint"] == ["ann@gmail.com"]
    assert conn.drive_ext()["state"] == "connecting" and conn.drive_ext()["signin"]["login"]["state"] == "open_url"
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.login("google")["state"] == "done", conn.login("google")
    assert host._secrets["GOOGLE_REFRESH_TOKEN_HOME"] == "1//wider" and host._secrets["GOOGLE_DRIVE_READ_HOME"] == "on"
    assert any("stack-init.py" in " ".join(a) for a in host.ran), "google-actions gets the new token and the gate"
    ext = conn.drive_ext()
    assert ext["state"] == "connected" and ext["accounts"] == [{"label": "home", "name": "ann@gmail.com · full access"}]
    a = conn.state()["google"]["accounts"][0]
    assert a["parts"] == ["gmail", "calendar", "contacts"], "what the account allowed before is kept, and the apps' parts stay three"
    assert conn.drive_more()["accounts"] == ext["accounts"] and conn.drive_more()["state"] == "connected"


def test_removing_drive_clears_the_gate_and_keeps_the_link(host, conn):
    linked(host)
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    assert conn.drive_ext()["state"] == "connected"
    out = conn.drive_route("DELETE", "ext", ["accounts", "home"], {}, {})
    assert "GOOGLE_DRIVE_READ_HOME" not in host._secrets and host._secrets["GOOGLE_REFRESH_TOKEN_HOME"] == "1//old"
    assert out["state"] == "off" and out["accounts"] == []
    with pytest.raises(C.Refused):
        conn.drive_route("DELETE", "ext", ["accounts", "home"], {}, {})
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"                     # the Mac's Disconnect (more, ?account=)
    assert conn.drive_route("DELETE", "more", [], {}, {"account": "home"})["state"] == "off"
    assert "GOOGLE_DRIVE_READ_HOME" not in host._secrets


def test_drive_unticked_or_cancelled_changes_nothing(host, conn):
    linked(host)
    conn._gl = drive_google("")
    url = conn.drive_route("POST", "oauth", [], {"redirect": OAUTH_CALLBACK}, {})["url"]
    st = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
    conn.give("google", {"state": st, "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.login("google")["state"] == "failed" and "unticked" in conn.login("google")["message"]
    assert host._secrets["GOOGLE_REFRESH_TOKEN_HOME"] == "1//old" and "GOOGLE_DRIVE_READ_HOME" not in host._secrets
    assert conn.drive_ext()["state"] == "failed"
    url = conn.drive_route("POST", "oauth", [], {"redirect": OAUTH_CALLBACK}, {})["url"]
    st = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
    assert conn.give("google", {"state": st, "error": "access_denied"})["state"] == "failed"
    assert "nothing changed" in conn.drive_ext()["detail"]


def test_drive_for_an_account_not_linked_yet_links_it(host, conn):
    linked(host)
    conn._gl = drive_google(f"{G}drive", email="bo.k@work.example")
    url = conn.drive_route("POST", "oauth", [], {"redirect": OAUTH_CALLBACK}, {})["url"]
    st = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
    conn.give("google", {"state": st, "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.login("google")["message"] == "Full Drive access for bo.k@work.example"
    assert host._secrets["GOOGLE_REFRESH_TOKEN_BO_K"] == "1//wider" and host._secrets["GOOGLE_DRIVE_READ_BO_K"] == "on"
    assert "bo_k=bo.k@work.example" in host._settings["GMAIL_ACCOUNTS"]
    assert [a["name"] for a in conn.drive_ext()["accounts"]] == ["bo.k@work.example · full access"]


def test_drive_needs_the_google_setup_and_this_servers_callback(host, conn):
    st = conn.state()
    assert not any(e["id"] == "google-drive" for e in st["extensions"] + st["more"]["connectors"]), "listed once Google is set up"
    with pytest.raises(C.Refused) as e:
        conn.drive_start(OAUTH_CALLBACK)
    assert e.value.code == "needs_keys" and "Settings ▸ Connections ▸ Google" in str(e.value)
    assert conn.drive_ext()["state"] == "off" and "Set up Google first" in conn.drive_ext()["detail"]
    linked(host)
    for bad in ("", "https://evil.example/x", "http://203-0-113-7.sslip.io/api/v1/connect/oauth/callback",
                OAUTH_CALLBACK + "?x=1"):
        with pytest.raises(C.Refused):
            conn.drive_start(bad)


def test_drive_says_where_to_add_a_missing_redirect_address(host, conn):
    linked(host)
    host.probe_answers = [(CALLBACK, (302, auth_error("redirect_uri_mismatch")))]
    with pytest.raises(C.Refused) as e:
        conn.drive_start(OAUTH_CALLBACK)
    assert e.value.code == "redirect_missing" and "Settings ▸ Connections ▸ Google" in str(e.value)
    assert conn.state()["google"]["client"]["redirects"][CALLBACK] == "missing", "the Google page shows what to add"
    assert "google" not in conn.logins


def test_drive_routes_over_http(host, conn):
    from http.server import ThreadingHTTPServer
    linked(host)
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    conn._gl = drive_google(f"{G}drive.readonly")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": "Bearer t0ken", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        assert call("GET", "/v1/ext/google-drive")[1]["state"] == "connected"
        assert any(e["id"] == "google-drive" for e in call("GET", "/v1/ext")[1]["extensions"])
        assert any(c["id"] == "google-drive" for c in call("GET", "/v1/connectors")[1]["connectors"])
        status, out = call("POST", "/v1/connectors/google-drive/oauth", {"device": "d1", "redirect": OAUTH_CALLBACK})
        assert status == 200 and out["url"].startswith("https://accounts.google.com/")
        status, out = call("POST", "/v1/ext/google-drive/signin", {"way": "oauth2", "device": "d1", "redirect": OAUTH_CALLBACK})
        assert status == 200 and out["signin"]["login"]["state"] == "open_url"
        assert call("DELETE", "/v1/ext/google-drive/signin")[0] == 200
        status, out = call("DELETE", "/v1/more/google-drive?account=home")
        assert status == 200 and out["state"] == "off" and "GOOGLE_DRIVE_READ_HOME" not in host._secrets
        assert call("POST", "/v1/more/google-drive", {"values": {}})[0] == 400
    finally:
        srv.shutdown()


# -- a client set up through the secrets panel: Google answers the panel, which hands it on ----------------------------

PANEL_CB = "https://203-0-113-7.sslip.io/secure/secrets/oauth/google/callback"


def panel_only(host, conn, tmp_path):
    """The owner's client allows only the panel's callback (as on a server set up through the panel)."""
    linked(host)
    host.probe_answers = [(CALLBACK, (302, auth_error("redirect_uri_mismatch"))),
                          (PANEL_CB, (302, "https://accounts.google.com/v3/signin/identifier?x=1"))]
    conn.handoff_file = str(tmp_path / "secrets-panel-data" / "google-handoff.json")


def test_drive_consent_answers_the_panel_and_the_panel_hands_it_on(host, conn, tmp_path):
    panel_only(host, conn, tmp_path)
    conn._gl = drive_google(f"{G}drive")
    url = conn.drive_route("POST", "oauth", [], {"redirect": OAUTH_CALLBACK}, {})["url"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert q["redirect_uri"] == [PANEL_CB], "no edit of his Google client needed"
    state = q["state"][0]
    handoff = json.load(open(conn.handoff_file))
    assert handoff[state]["to"] == "/api/v1/connect/google/callback"
    # the panel sends Google's answer on to the server's callback, which gives it to the connector
    conn.give("google", {"state": state, "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.login("google")["state"] == "done", conn.login("google")
    assert conn._gl.calls[0][4] == PANEL_CB, "the code is exchanged with the address Google was given"
    assert host._secrets["GOOGLE_DRIVE_READ_HOME"] == "on"


def test_link_account_from_the_apps_also_answers_the_panel(host, conn, tmp_path):
    panel_only(host, conn, tmp_path)
    login = conn.start_login("google", {"label": "work", "redirectUri": CALLBACK})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    assert q["redirect_uri"] == [PANEL_CB] and q["state"][0] in json.load(open(conn.handoff_file))


def test_neither_callback_known_still_says_where_to_add_it(host, conn, tmp_path):
    panel_only(host, conn, tmp_path)
    host.probe_answers = [(CALLBACK, (302, auth_error("redirect_uri_mismatch"))),
                          (PANEL_CB, (302, auth_error("redirect_uri_mismatch")))]
    with pytest.raises(C.Refused) as e:
        conn.drive_start(OAUTH_CALLBACK)
    assert e.value.code == "redirect_missing"
    assert not os.path.exists(conn.handoff_file)


def test_a_read_only_grant_is_shown_with_its_upgrade_and_upgrades_to_full_access(host, conn):
    """Accounts allowed before full access was asked keep working read-only; the row says so, and Allow with Google
    again asks for full Drive (incremental) and records it."""
    linked(host)
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    meta = conn._google_meta()
    meta["accounts"]["home"] = {"parts": ["gmail"], "drive": ["drive", "sheets"]}
    conn._save_google_meta(meta)
    ext = conn.drive_ext()
    assert ext["accounts"] == [{"label": "home", "name": "ann@gmail.com · read-only: Allow with Google again for full access"}]
    assert "Allow with Google again" in ext["detail"] and "signin" in ext["actions"]
    conn._gl = drive_google(f"{G}drive.readonly {G}spreadsheets.readonly {G}drive")
    url = conn.drive_route("POST", "oauth", [], {"redirect": OAUTH_CALLBACK}, {})["url"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert G + "drive" in q["scope"][0].split() and q["include_granted_scopes"] == ["true"]
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.drive_ext()["accounts"][0]["name"] == "ann@gmail.com · full access"
    assert "full access" in conn.drive_ext()["detail"] and "Full Drive access" in conn.login("google")["message"]


def test_full_access_unticked_keeps_read_only(host, conn):
    linked(host)
    conn._gl = drive_google(f"{G}drive.readonly")
    url = conn.drive_route("POST", "oauth", [], {"redirect": OAUTH_CALLBACK}, {})["url"]
    st = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
    conn.give("google", {"state": st, "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert "Read-only Drive access" in conn.login("google")["message"]
    assert conn.drive_ext()["accounts"][0]["name"].endswith("read-only: Allow with Google again for full access")


# -- the Google page's accesses: what each account allows, and changing them by linking again ------------------------

def test_each_account_says_its_drive_access(host, conn):
    linked(host)
    assert conn.state()["google"]["accounts"][0]["drive"] is None
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    assert conn.state()["google"]["accounts"][0]["drive"] == "read"
    meta = conn._google_meta()
    meta["accounts"]["home"] = {"parts": ["gmail"], "drive": ["full"]}
    conn._save_google_meta(meta)
    assert conn.state()["google"]["accounts"][0]["drive"] == "full"


def test_linking_again_with_fewer_parts_keeps_drive_unless_asked(host, conn):
    linked(host)
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    meta = conn._google_meta()
    meta["accounts"]["home"] = {"parts": ["gmail", "calendar"], "actions": True, "drive": ["full"]}
    conn._save_google_meta(meta)
    conn._gl = FakeGoogle({"refresh_token": "1//new", "id_token": id_token("ann@gmail.com"),
                           "scope": f"openid email {G}calendar.readonly {G}drive"})
    login = conn.start_login("google", {"label": "home", "redirectUri": "http://127.0.0.1:43123/", "parts": ["calendar"]})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    scopes = set(q["scope"][0].split())
    assert G + "drive" in scopes and G + "gmail.readonly" not in scopes and "include_granted_scopes" not in q
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    a = conn.state()["google"]["accounts"][0]
    assert a["parts"] == ["calendar"] and a["actions"] is False and a["drive"] == "full"
    # Drive dropped on purpose (drive: false): the new token has none, and the gate goes with it
    conn._gl.tokens = {"refresh_token": "1//new2", "id_token": id_token("ann@gmail.com"), "scope": f"openid email {G}calendar.readonly"}
    login = conn.start_login("google", {"label": "home", "redirectUri": "http://127.0.0.1:43123/", "parts": ["calendar"],
                                        "drive": False})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    assert G + "drive" not in q["scope"][0].split()
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] in ("done", "failed"), 10)
    assert conn.state()["google"]["accounts"][0]["drive"] is None and "GOOGLE_DRIVE_READ_HOME" not in host._secrets


# -- Gmail and Calendar for the assistant: switches the apps draw (ASSISTANT_ID) -------------------------------------

def test_assistant_switches_are_a_row_in_both_lists_with_the_stack_defaults(host, conn):
    linked(host)
    st = conn.state()
    ext = next(e for e in st["extensions"] if e["id"] == "google-assistant")
    more = next(c for c in st["more"]["connectors"] if c["id"] == "google-assistant")
    want = [("GOOGLE_MAIL_TOOL", "true"), ("GOOGLE_ACTIONS_SEND", "false"), ("GOOGLE_ACTIONS_INVITES", "false")]
    assert [(s["key"], s["value"]) for s in ext["settings"]] == want, "compose.yml's defaults when instance.env is silent"
    assert all(s["type"] == "switch" for s in ext["settings"]) and more["settings"] == ext["settings"]
    assert ext["state"] == "connected" and "reading and sorting mail" in ext["detail"]


def test_a_switch_writes_instance_env_and_recreates_only_google_actions(host, conn):
    linked(host)
    host.running_extra = ["google-actions"]
    out = conn.assistant_route("PUT", [], {"settings": {"GOOGLE_ACTIONS_SEND": "true", "GOOGLE_MAIL_TOOL": "true"}})
    assert host._settings["GOOGLE_ACTIONS_SEND"] == "on" and "GOOGLE_MAIL_TOOL" not in host._settings, "only what changed"
    ups = [a for a in host.ran if "up" in a and "--force-recreate" in a]
    assert len(ups) == 1 and ups[0][-1] == "google-actions" and "--no-deps" in ups[0]
    assert dict((s["key"], s["value"]) for s in out["settings"])["GOOGLE_ACTIONS_SEND"] == "true"
    host.ran.clear()
    conn.assistant_route("PUT", [], {"settings": {"GOOGLE_ACTIONS_SEND": "true"}})
    assert not [a for a in host.ran if "--force-recreate" in a], "no change, no restart"


def test_a_switch_refuses_unknown_keys_and_values(host, conn):
    linked(host)
    for body in ({"settings": {"GOOGLE_CLIENT_SECRET": "true"}}, {"settings": {"GOOGLE_ACTIONS_SEND": "on"}},
                 {"settings": {}}, {}):
        with pytest.raises(C.Refused):
            conn.assistant_route("PUT", [], body)
    assert "GOOGLE_CLIENT_SECRET" not in host._settings


def test_a_drive_gate_change_recreates_google_actions_and_the_gateway_that_hold_it(host, conn):
    """Live bug: the gate reached google.env and gateway.env but no container (a restart keeps the old
    environment), so the skill still refused Drive. Both are recreated even when stack-init names nothing."""
    linked(host)
    host._settings["GATEWAY_GOOGLE_ACTIONS"] = "on"
    host.running_extra = ["google-actions"]
    host.answers["stack-init.py"] = (0, "secrets/google: 3 key(s)\nrestart:")
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    conn.drive_route("DELETE", "ext", ["accounts", "home"], {}, {})
    ups = [a for a in host.ran if "up" in a and "--force-recreate" in a]
    assert len(ups) == 1 and ups[0][-2:] == ["google-actions", "openclaw-gateway"] and "--no-deps" in ups[0]
    assert not [a for a in host.ran if "restart" in a and "docker" in a[:1]], "recreate, never restart"
    assert any("system" in a and "event" in a and any("removed Google Drive" in x for x in a) for a in host.ran)
    host.ran.clear()
    host._settings["GATEWAY_GOOGLE_ACTIONS"] = "off"
    host._secrets["GOOGLE_DRIVE_READ_HOME"] = "on"
    conn.drive_route("DELETE", "ext", ["accounts", "home"], {}, {})
    ups = [a for a in host.ran if "up" in a and "--force-recreate" in a]
    assert len(ups) == 1 and ups[0][-1] == "google-actions" and "openclaw-gateway" not in ups[0]


# -- Restart (Settings ▸ Connections), scripts/liveness.py ---------------------------------------

def test_restart_restarts_the_containers_of_one_module_only_and_forgets_its_failures(host, conn, tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    import urllib.request
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    rows = [["bot-demo-mcp-1", "running", "Up 2 days", "demo-mcp", "", "demo", "False"],
            ["bot-demo-mcp-run-1", "running", "Up 1 minute", "demo-mcp", "", "demo", "True"],
            ["bot-scheduler-1", "running", "Up 2 days", "scheduler", "", "", "False"]]
    host.answers["ps"] = (0, "".join("\t".join(r) + "\n" for r in rows))
    (tmp_path / "liveness.json").write_text(json.dumps({"services": {"demo-mcp": {"broken": True, "fails": 3}}}))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(path):
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", method="POST", data=b"{}",
                                     headers={"authorization": "Bearer t0ken", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        assert call("/v1/connectors/demo/restart") == (200, {
            "ok": True, "restarted": ["demo-mcp"], "state": "done", "since": 1_800_000_000, "at": 1_800_000_000,
            "result": {"count": 1, "unit": "service"}, "reason": None})
        assert ["docker", "exec", "bot-scheduler-1", "python3", "scripts/liveness.py", "probe", "demo-mcp"] in host.ran
        assert [a for a in host.ran if a[:2] == ["docker", "restart"]] == [["docker", "restart", "-t", "20", "bot-demo-mcp-1"]]
        assert any("label=com.docker.compose.project=bot" in a for a in host.ran[0])
        assert json.loads((tmp_path / "liveness.json").read_text())["services"]["demo-mcp"]["broken"] is False
        assert call("/v1/connectors/scheduler/restart")[0] == 404      # the stack's own services are not his modules
        assert call("/v1/connectors/Bad!/restart")[0] == 404
    finally:
        srv.shutdown()


def test_a_restart_is_done_only_once_the_module_answers_else_it_fails_with_a_plain_reason(host, conn, tmp_path, monkeypatch):
    """Live bug (ui-truth 2.6): the apps said "restarted, back within a minute" when the POST returned, never checking
    it came back. Done now waits for its liveness probe; one that does not answer in time is a failure he can read."""
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    host.answers["ps"] = (0, "\t".join(["bot-demo-mcp-1", "running", "Up 2 days", "demo-mcp", "", "demo", "False"]) + "\n")
    conn.restart_wait_s, conn.restart_every_s = 2, 0
    host.answers["exec"] = (3, "still starting")                    # never judged: it never answers
    with pytest.raises(C.Refused) as e:
        conn.restart_module("demo")
    assert e.value.status == 502 and e.value.code == "not_answering"
    assert "does not answer" in str(e.value) and "demo-mcp" not in str(e.value)
    host.answers["exec"] = (1, "its MCP check failed: HTTP 503")      # answers wrongly: the same, the details in the log
    with pytest.raises(C.Refused) as e:
        conn.restart_module("demo")
    assert "HTTP" not in str(e.value) and any("HTTP 503" in line for line in conn.logs)


def test_liveness_lists_only_the_services_the_job_gave_up_on(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    assert conn.liveness() == {"broken": []}                       # no record yet
    (tmp_path / "liveness.json").write_text(json.dumps({"services": {
        "demo-mcp": {"broken": True, "broken_at": 1_800_000_000.5, "why": "no answer", "title": "Demo", "fails": 4},
        "ok-mcp": {"broken": False, "fails": 1, "title": "Fine"}}, "history": []}))
    assert conn.liveness() == {"broken": [{"service": "demo-mcp", "title": "Demo", "at": 1_800_000_000, "why": "no answer"}]}


# -- each further WhatsApp phone's Google account and Business switch, from the apps -----------

def test_the_apps_see_each_whatsapp_phone_with_its_account_and_app(host, conn):
    host._settings.update(WHATSAPP_NUMBERS=PHONES, WHATSAPP_BACKUP_EMAIL="ann@gmail.com", WHATSAPP_DATA_DIR="/wa",
                          WHATSAPP_BACKUP_EMAIL_15550100144="work@example.org", WHATSAPP_APP_15550100144="business",
                          MODULES="suslik,auth,media,whatsapp")
    host._secrets = {"WHATSAPP_DECRYPTION_KEY": "1" * 64, "WHATSAPP_DECRYPTION_KEY_15550100144": "4" * 64}
    host.files.add("/wa/tokens/ann@gmail.com_master.txt")
    phones = conn.state()["whatsapp"]["phones"]
    assert [(p["last4"], p["first"], p["email"], p["ownEmail"], p["signedIn"], p["business"], p["key"], p["ownKey"])
            for p in phones] == [
        ("0199", True, "ann@gmail.com", False, True, False, "WHATSAPP_DECRYPTION_KEY", True),
        ("0143", False, "ann@gmail.com", False, True, False, "WHATSAPP_DECRYPTION_KEY_15550100143", False),
        ("0144", False, "work@example.org", True, False, True, "WHATSAPP_DECRYPTION_KEY_15550100144", True)]
    assert "4" * 64 not in json.dumps(phones)


def test_a_phone_gets_its_own_google_account_and_business_switch_from_the_apps(host, conn):
    host._settings.update(WHATSAPP_NUMBERS=PHONES, WHATSAPP_BACKUP_EMAIL="ann@gmail.com")
    out = conn.set_whatsapp_phone({"number": "+15550100143", "email": "other@example.org", "business": True})
    assert host._settings["WHATSAPP_BACKUP_EMAIL_15550100143"] == "other@example.org"
    assert host._settings["WHATSAPP_APP_15550100143"] == "business"
    assert out["phones"][1]["email"] == "other@example.org" and out["phones"][1]["business"]
    conn.set_whatsapp_phone({"number": "15550100143", "email": "ann@gmail.com", "business": False})   # back to the first's
    assert host._settings["WHATSAPP_BACKUP_EMAIL_15550100143"] == "" and host._settings["WHATSAPP_APP_15550100143"] == ""
    for bad, code in (({"number": "15550100100", "business": True}, "no_phone"), ({"number": "15550100143", "email": "x"}, "bad_request"),
                      ({"number": "15550100143", "business": "yes"}, "bad_request"), ({"number": "15550100199", "email": ""}, "bad_request")):
        with pytest.raises(C.Refused) as e:
            conn.set_whatsapp_phone(bad)
        assert e.value.code == code, bad
    assert not any("15550100143" in line for line in conn.logs)                     # last four digits only


def test_another_phones_google_sign_in_from_the_apps_mints_that_accounts_token(host, conn):
    host._settings.update(WHATSAPP_NUMBERS=PHONES, WHATSAPP_BACKUP_EMAIL="ann@gmail.com", MODULES="suslik,auth,media,whatsapp")
    host._secrets = {}
    with pytest.raises(C.Refused) as e:
        conn.start_login("whatsapp", {"number": "15550100143", "email": "other@example.org"})
    assert e.value.code == "needs_keys" and e.value.extra["needs"] == ["WHATSAPP_DECRYPTION_KEY_15550100143"]
    host._secrets = {"WHATSAPP_DECRYPTION_KEY_15550100143": "3" * 64}
    login = conn.start_login("whatsapp", {"number": "15550100143", "email": "other@example.org"})
    assert login["state"] == "open_url" and login["url"] == C.EMBEDDED_SETUP and login["phone"] == "0143"
    assert "other@example.org" in login["message"] and "15550100143" not in login["message"]
    assert host._settings["WHATSAPP_BACKUP_EMAIL_15550100143"] == "other@example.org"
    assert host._settings["WHATSAPP_NUMBERS"] == PHONES                             # the phone list is untouched
    host.answers["stack"] = (0, "verified: master token successfully refreshes")
    conn.give("whatsapp", {"token": "oauth2_4/0AbcDefGhiJklMnoPqrStu"})
    wait_for(lambda: conn.login("whatsapp")["state"] == "done")
    run = next(a for a in host.ran if "whatsapp-importer" in a)
    assert run[-1] == "other@example.org"                                            # that phone's account, not the first's
    with pytest.raises(C.Refused) as e:
        conn.start_login("whatsapp", {"number": "15550100100"})
    assert e.value.code == "no_phone"


# ── Change where backups go: after the place passed its check (scripts/backup_page.py), in the background ─────────

def place_world(tmp_path, modules="suslik"):
    host = FakeHost(settings={"DATA_DIR": str(tmp_path / "data"), "MODULES": modules})
    conn = C.Connector(host, state_dir=str(tmp_path / "state"), log=[].append)
    os.makedirs(conn.more.base, exist_ok=True)
    return conn, host


def test_a_new_place_switches_backups_on_makes_the_repository_and_runs_the_first_backup(tmp_path):
    conn, host = place_world(tmp_path)
    conn.backup_destination("suslik-s3:b-1")
    assert host.settings()["BACKUP_REMOTE"] == "suslik-s3:b-1"
    wait_for(lambda: conn.manual_running() is None)
    assert "backup" in host.settings()["MODULES"].split(",") and ["backup"] in host.fetched
    execs = [a for a in host.ran if a[:3] == ["docker", "exec", "bot-scheduler-1"]]
    tail = [a[a.index("sh") + 4:] for a in execs if "sh" in a]
    assert tail == [["python3", "scripts/backup.py", "init"],
                    ["python3", "stack/scheduler/scheduler.py", "--once", "bot-backup"]]
    restart = next(i for i, a in enumerate(host.ran) if a[:2] == ["docker", "restart"])
    assert restart < host.ran.index(execs[0])        # the scheduler knows the module before its job runs


def test_a_new_place_on_a_server_with_backups_on_only_makes_the_repository_and_runs(tmp_path):
    conn, host = place_world(tmp_path, "suslik,backup")
    conn.backup_destination("suslik-s3:b-2")
    wait_for(lambda: conn.manual_running() is None)
    assert not host.fetched and not any(a[:2] == ["docker", "restart"] for a in host.ran)


def test_a_repository_that_cannot_be_made_is_recorded_as_a_failed_backup(tmp_path):
    conn, host = place_world(tmp_path, "suslik,backup")
    host.answers["exec"] = (1, "")
    conn.backup_destination("suslik-s3:b-3")
    wait_for(lambda: conn.manual_running() is None)
    st = json.load(open(os.path.join(conn.more.base, "backup-status.json")))
    assert st["last_backup_result"] == "failed" and "could not create the repository" in st["last_backup_error"]
    assert not any("--once" in a for a in host.ran)


@pytest.mark.parametrize("allowed", [True, False])
def test_google_add_all_then_limit(host, conn, allowed):
    linked(host)
    conn._gl = drive_google(G + "drive" if allowed else "", email="new@example.org")
    login = conn.start_login("google", {"label": "new", "redirectUri": CALLBACK})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    assert {G + s for s in ("drive", "contacts.readonly", "gmail.readonly", "calendar.readonly",
                            "calendar.events", "gmail.modify", "gmail.compose")} <= set(q["scope"][0].split())
    conn.give("google", {"state": q["state"][0], "code": "4/abcdefghijkl"})
    wait_for(lambda: conn.login("google")["state"] == "done", 10)
    assert (host._secrets.get(C.DRIVE_GATE + "NEW") == "on") == allowed
    login = conn.start_login("google", {"label": "new", "redirectUri": CALLBACK, "parts": ["gmail"], "drive": False})
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(login["url"]).query)
    assert set(q["scope"][0].split()) == {"openid", "email", G + "gmail.readonly"}


@pytest.mark.parametrize("existing,endpoint,changes,recreate", [
    (False, True, "", ["google-actions"]),
    (False, True, "openclaw-gateway", ["openclaw-gateway", "google-actions"]),
    (False, False, "", ["google-actions", "openclaw-gateway"]),
    (True, True, "", ["google-actions", "openclaw-gateway"]),
])
def test_new_google_account_uses_running_sidecar_without_stopping_bot(host, conn, existing, endpoint, changes, recreate):
    host._settings.update(MODULES="suslik,gmail,calendar", GATEWAY_GOOGLE_ACTIONS="on")
    host._secrets = {"GOOGLE_OAUTH_CLIENT_ID": CID, "GOOGLE_OAUTH_CLIENT_SECRET": "client"}
    if existing:
        host._secrets["GOOGLE_REFRESH_TOKEN_WORK"] = "old"
    host.running_extra = ["google-actions"]
    host.answers["stack-init.py"] = (0, "restart: " + changes)
    host.answers["inspect"] = (0, "configured" if endpoint else "")
    conn._gl = FakeGoogle({"refresh_token": "fixture", "id_token": id_token("ann@example.com")})
    conn._google_finish({"label": "work", "redirect": CALLBACK, "verifier": "sample"}, "fake")
    assert conn.login("google")["state"] == "done"
    init = next(a for a in host.ran if "--secrets" in a)
    assert ("--google-add=work" in init) == (not existing and endpoint)
    up = next(a for a in host.ran if "--force-recreate" in a)
    assert up[up.index("--no-deps") + 1:] == recreate
