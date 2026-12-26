# SPDX-License-Identifier: AGPL-3.0-only
"""The `garmin` skill (the owner's Garmin bot moved into the assistant, 2026-11-15)."""
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL = os.path.join(ROOT, "openclaw", "skills", "garmin")
sys.path.insert(0, SKILL)
import garmin_monitor as gm  # noqa: E402

# garminconnect 0.3.10 and later need Python 3.12, the scheduler image's; the 3.11 test run installs the
# scheduler lock without it (its marker), so the tests of the real library run on 3.12 alone.
REAL_LIBRARY = pytest.mark.skipif(sys.version_info < (3, 12), reason="garminconnect needs Python 3.12")


@pytest.fixture
def data(tmp_path):
    db = tmp_path / "garmin.sqlite"
    gm.init_db(str(db))
    c = sqlite3.connect(db)
    for i, (d, steps, score) in enumerate([("2026-11-09", 9000, 80), ("2026-11-10", 4000, 70), ("2026-11-11", 12000, 88)]):
        c.execute("INSERT INTO daily_summary (date, total_steps) VALUES (?, ?)", (d, steps))
        c.execute("INSERT INTO sleep_data (date, sleep_score, total_sleep_min) VALUES (?, ?, ?)", (d, score, 420 + i))
    c.commit()
    (tmp_path / "settings.json").write_text(json.dumps({"goal_text": "10 km under 50 min", "goal_days": "2,4,6", "ai_days": "3,7"}))
    return tmp_path


def run(data, *args):
    r = subprocess.run([sys.executable, os.path.join(SKILL, "garmin.py"), *args], capture_output=True, text=True,
                       env={**os.environ, "GARMIN_DATA_DIR": str(data)})
    return r.returncode, r.stdout + r.stderr


def test_no_credentials_or_senders_in_the_skill():
    for f in os.listdir(SKILL):
        if f.endswith(".py"):
            t = open(os.path.join(SKILL, f)).read()
            assert "api.telegram.org" not in t and "ANTHROPIC_API_KEY" not in t and "TELEGRAM_TOKEN" not in t, f
            assert not re.search(r"sk-ant-|\d{8,10}:AA[\w-]{30,}", t), f


def test_history_day_and_bad_columns(data):
    code, out = run(data, "history", "sleep_data.sleep_score", "--days", "4000")
    assert code == 0 and "2026-11-11  88" in out and "n=3" in out
    code, out = run(data, "history", "sleep_data.nope")
    assert code == 1 and "sleep_score" in out
    code, out = run(data, "history", "users.password")
    assert code == 1
    code, out = run(data, "day", "2026-11-10")
    assert json.loads(out)["daily_summary"]["total_steps"] == 4000


@pytest.mark.parametrize("date,ai,goal", [("2026-11-11", "YES", "no"), ("2026-11-10", "no", "YES"), ("2026-11-09", "no", "no")])
def test_the_report_says_which_ai_parts_are_due_on_his_days(data, date, ai, goal):
    code, out = run(data, "report", "--date", date)
    assert code == 0, out
    assert f"AI analysis {ai}; goal coaching {goal}" in out
    assert ("BRIEF: AI HEALTH ANALYSIS" in out) == (ai == "YES")
    assert ("10 km under 50 min" in out) == (goal == "YES")
    # The old bot's report in markdown bold, or, on a day with gaps, the raw numbers instead (never nothing).
    assert "**GARMIN DAILY HEALTH REPORT**" in out or ("could not be built" in out and "total_steps" in out)


def test_telegram_bold_becomes_markdown_bold():
    import garmin
    assert garmin.suslik_md("🏋️ *REPORT*\n🌊 *Deep sleep low* (0.6h). 2*3 x*y") == "🏋️ **REPORT**\n🌊 **Deep sleep low** (0.6h). 2*3 x*y"


def test_all_forces_both_parts(data):
    out = run(data, "report", "--date", "2026-11-09", "--all")[1]
    assert "AI analysis YES; goal coaching YES" in out


def test_settings_and_notes(data):
    assert run(data, "settings", "--time", "25:00")[0] == 1
    out = run(data, "settings", "--ai-days", "1,9,7", "--time", "09:30")[1]
    s = json.loads(out.splitlines()[-1])
    assert s["ai_days"] == "1,7" and s["message_time"] == "09:30" and s["goal_text"] == "10 km under 50 min"
    out = run(data, "notes", "add", "no", "peanuts")[1]
    assert "no peanuts" in out
    nid = out.split()[0]
    assert "no peanuts" not in run(data, "notes", "del", nid)[1]


def test_save_report_feeds_the_next_context(data, tmp_path):
    f = tmp_path / "r.md"
    f.write_text("Rule-based part.\n\n**🤖 AI HEALTH ANALYSIS**\nYesterday: sleep was short.")
    assert run(data, "save-report", "--text-file", str(f), "--date", "2026-11-10")[0] == 0
    assert "Yesterday: sleep was short." in run(data, "context", "--date", "2026-11-11")[1]


# ── Garmin on the connector framework (connectors spec §7, §8): session first, the password sealed ──────────────────
# The orchestrator, the engine and the adapter run together here in one process: the "container" is the engine called
# with the argument list and mounts the create body names, with a stand-in for Garmin's library in its place.
class NapClient:
    def __init__(self, naps):
        self.naps, self.asked = naps, []

    def get_naps(self, d):
        self.asked.append(d)
        return self.naps

    def get_sleep_data(self, d):
        return None


def test_naps_come_from_their_own_call_in_local_time_even_without_a_night(data):
    con = sqlite3.connect(data / "garmin.sqlite")
    client = NapClient([{"calendarDate": "2026-03-02", "napTimeSec": 1800, "napFeedback": "GOOD",
                         "napStartTimestampGMT": "2026-03-02T13:00:00", "napEndTimestampGMT": "2026-03-02T13:30:00",
                         "startTimeOffset": 60, "endTimeOffset": 60}])
    gm.fetch_sleep(client, "2026-03-02", con)
    gm.fetch_sleep(client, "2026-03-02", con)
    assert con.execute("SELECT date, nap_start, nap_end, nap_min, feedback FROM sleep_naps").fetchall() == [
        ("2026-03-02", "2026-03-02T14:00:00", "2026-03-02T14:30:00", 30, "GOOD")]


def test_nap_times_in_milliseconds_and_an_unreadable_nap_is_counted_not_stored(data):
    con = sqlite3.connect(data / "garmin.sqlite")
    assert gm.save_naps([{"startTimestampGMT": 1772456400000, "endTimestampGMT": 1772458200000},
                         {"somethingNew": 1}], con, "2026-03-02") == 1
    assert con.execute("SELECT nap_start, nap_min FROM sleep_naps").fetchall() == [("2026-03-02T13:00:00", 30)]
    assert con.execute("SELECT naps, fields FROM naps_asked").fetchall() == [(2, "endTimestampGMT,startTimestampGMT")]


def test_the_last_30_days_are_asked_for_naps_once(data):
    con, client = sqlite3.connect(data / "garmin.sqlite"), NapClient([])
    gm.backfill_naps(client, con)
    gm.backfill_naps(client, con)
    assert len(client.asked) == len(set(client.asked)) == 30


import copy  # noqa: E402
import importlib.util  # noqa: E402
import io  # noqa: E402
import types  # noqa: E402

PASSWORD = "Zq9-Not-A-Real-Pw-71"
EMAIL = "ann@example.com"


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


orch = _load("connectors_run_garmin_t", "scripts/connectors_run.py")
dockerproxy = _load("dockerproxy_garmin_t", "stack/dockerproxy/proxy.py")
migrate_mod = _load("garmin_migrate_t", "scripts/garmin_migrate.py")
run_mod = _load("garmin_run_t", "scripts/garmin_run.py")
from connector_vault import Vault  # noqa: E402


def assert_no_bytes(root, secret: bytes):
    """Every file under root (sealed blobs, backups, temporaries, tokens, stores) must be free of the secret's bytes."""
    from extension_guards import files_holding          # G10's scan (tests/extension_guards.py)
    found = files_holding(root, secret)
    assert not found, f"the secret is on disk in {found}"


class NeedsCode(Exception):
    pass


class AuthError(Exception):
    pass


AuthError.__name__ = "GarminConnectAuthenticationError"


class ConnectionErr(Exception):
    pass


ConnectionErr.__name__ = "GarminConnectConnectionError"


class FakeGarmin:
    """Garmin's library as the adapter uses it: a saved session signs in without a password; a password signs in and
    saves one; the emailed code, when Garmin wants one, is asked for through prompt_mfa."""
    built, wants_code = [], False

    def __init__(self, email=None, password=None, prompt_mfa=None):
        self.email, self.password, self.prompt_mfa = email, password, prompt_mfa
        FakeGarmin.built.append({"email": email is not None, "password": password is not None})

    def login(self, tokenstore):
        session = os.path.join(tokenstore, "garmin_tokens.json")
        if self.password is None:
            if not os.path.exists(session) or "expired" in open(session).read():
                raise AuthError(f"Username and password are required ({self.email})")
            return None, None
        if FakeGarmin.wants_code:
            try:
                self.prompt_mfa()
            except Exception as e:                 # the real library wraps what prompt_mfa raises, as a connection error
                raise ConnectionErr(f"Login failed: {e}") from e
        if self.password != PASSWORD:
            raise AuthError("bad password")
        os.makedirs(tokenstore, exist_ok=True)
        with open(session, "w") as f:
            f.write('{"di_token": "fresh-session"}')
        return None, None

    def get_user_summary(self, d):
        return {"totalSteps": 8000, "restingHeartRate": 52}

    def get_sleep_data(self, d):
        return {"dailySleepDTO": {"sleepTimeSeconds": 27000, "deepSleepSeconds": 5400, "remSleepSeconds": 6000,
                                  "sleepScores": {"overall": {"value": 81}}}}

    def get_hrv_data(self, d):
        return {"hrvSummary": {"lastNightAvg": 47, "status": "BALANCED"}}

    def __getattr__(self, name):
        if name.startswith("get_"):
            return lambda *a, **k: None
        raise AttributeError(name)


class SpyVault(Vault):
    def __init__(self, *a):
        super().__init__(*a)
        self.opened = []

    def open(self, cid, name):
        self.opened.append((cid, name))
        return super().open(cid, name)


class Control:
    def grant(self, token, domains, ttl):
        self.domains = list(domains)

    def revoke(self, token):
        pass

    def log(self, token):
        return []


class Sandbox:
    """The docker daemon's stand-in: `run_to_end` runs the engine with the body's own arguments and mounts."""

    def __init__(self, on_start=None):
        self.created, self.lines, self.on_start = [], [], on_start

    def leftovers(self):
        return []

    def create(self, name, body):
        self.created.append(copy.deepcopy(body))
        return f"c{len(self.created)}"

    def inspect_state(self, cid):
        return {}

    def remove(self, cid):
        pass

    def run_to_end(self, cid, line, deadline):
        from connectors.engine import run as engine
        body = self.created[-1]
        mounts = dict(reversed(b.split(":")[:2]) for b in body["HostConfig"]["Binds"])      # target -> source
        argv = [mounts.get(a, a) for a in body["Cmd"][3:]]
        self.lines.append(line)
        if self.on_start:
            self.on_start(len(self.lines))
        mp = pytest.MonkeyPatch()
        try:
            for k in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
                mp.delenv(k, raising=False)
            mp.setenv("HTTPS_PROXY", "http://cx-egress:3128")
            mp.setenv("https_proxy", "http://cx-egress:3128")
            mp.setenv("CX_PROXY_TOKEN", "x" * 40)
            mp.setattr(sys, "stdin", io.StringIO(line.decode()))
            code = engine.main(argv)
        finally:
            mp.undo()
        return False, code


@pytest.fixture
def stack(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "garminconnect", types.SimpleNamespace(Garmin=FakeGarmin))
    FakeGarmin.built, FakeGarmin.wants_code = [], False
    root = tmp_path / "state" / "connectors"
    root.mkdir(parents=True)
    key = tmp_path / "state" / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    paths = orch.Paths(root=str(root), engine=os.path.join(ROOT, "connectors/engine"),
                       schema=os.path.join(ROOT, "connectors/schema.json"),
                       catalog=os.path.join(ROOT, "connectors/catalog"), image="bot/scheduler:t", project="bot",
                       proxy_url="http://cx-egress:3128", control="/nonexistent", key=str(key),
                       secrets_env=str(tmp_path / "secrets.env"), docker_host="tcp://127.0.0.1:1",
                       setting_dirs={"GARMIN_DATA_DIR": str(tmp_path / "openclaw" / "garmin")})
    vault = SpyVault(str(key), str(root))
    box = Sandbox()
    env = orch.Env(paths, docker=box, control=Control(), vault=vault)
    return types.SimpleNamespace(paths=paths, vault=vault, box=box, env=env, tmp=tmp_path,
                                 state=root / "garmin" / "state", skill=tmp_path / "openclaw" / "garmin")


def seal_login(st):
    st.vault.seal("garmin", "email", EMAIL.encode())
    st.vault.seal("garmin", "password", PASSWORD.encode())


def save_session(st, text='{"di_token": "saved-session"}'):
    (st.state / "tokens").mkdir(parents=True, exist_ok=True)
    (st.state / "tokens" / "garmin_tokens.json").write_text(text)


def test_a_working_session_signs_in_without_the_password_and_the_vault_stays_closed(stack):
    seal_login(stack)
    save_session(stack)
    stack.vault.opened.clear()
    result = orch.run("garmin", reason="test", env=stack.env)
    assert result.state == "ok" and result.episodes > 0
    assert stack.vault.opened == []                                    # the sealed password was never opened
    assert stack.box.lines == [b"\n"]                                  # nothing on the sandbox's stdin
    assert FakeGarmin.built == [{"email": False, "password": False}]   # Garmin() with no credentials
    status = json.load(open(stack.skill / "sync-status.json"))
    assert status["result"] == "ok" and status["last_ok"] == status["at"]
    day = sqlite3.connect(stack.skill / "garmin.sqlite").execute(
        "SELECT total_steps, resting_hr FROM daily_summary ORDER BY date DESC").fetchone()
    assert day == (8000, 52)                                           # the skill's store, published


def test_a_rejected_session_opens_the_password_once_and_signs_in_with_it(stack):
    seal_login(stack)
    save_session(stack, '{"expired": true}')
    stack.vault.opened.clear()
    result = orch.run("garmin", reason="test", env=stack.env)
    assert result.state == "ok"
    assert stack.vault.opened == [("garmin", "email"), ("garmin", "password")]      # one open of each, once
    first, second = stack.box.lines
    assert first == b"\n" and json.loads(second) == {"email": EMAIL, "password": PASSWORD}
    assert FakeGarmin.built == [{"email": False, "password": False}, {"email": True, "password": True}]
    assert "fresh-session" in (stack.state / "tokens" / "garmin_tokens.json").read_text()   # the new session is kept
    assert_no_bytes(stack.tmp / "state", PASSWORD.encode())
    assert_no_bytes(stack.skill, PASSWORD.encode())
    # the next run is session first again
    stack.vault.opened.clear()
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok" and stack.vault.opened == []


def test_a_code_asked_in_a_background_run_ends_in_needs_signin_not_a_hang(stack):
    seal_login(stack)
    FakeGarmin.wants_code = True                                       # no saved session: the password path asks for it
    result = orch.run("garmin", reason="test", env=stack.env)
    assert result.state == "needs_signin"
    status = json.load(open(stack.state.parent / "out" / "status.json"))
    assert status["result"] == "needs_signin: Sign in to Garmin again"
    assert json.load(open(stack.skill / "sync-status.json"))["result"].startswith("needs_signin")
    assert not (stack.skill / "garmin.sqlite").exists()                # nothing published from a run that did not sync
    assert_no_bytes(stack.tmp / "state", PASSWORD.encode())


def test_a_code_request_stops_password_sign_ins_until_the_apps_sign_in_again(stack):
    seal_login(stack)
    FakeGarmin.wants_code = True
    assert orch.run("garmin", reason="test", env=stack.env).state == "needs_signin"
    assert len(stack.box.lines) == 2 and (stack.state.parent / "needs-signin").exists()
    stack.vault.opened.clear()
    assert orch.run("garmin", reason="test", env=stack.env).state == "needs_signin"
    assert len(stack.box.lines) == 3 and stack.box.lines[2] == b"\n"           # no second password attempt
    assert stack.vault.opened == []                                           # and the sealed password stays closed
    save_session(stack)                                                       # a session from the apps still works
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok"
    (stack.state.parent / "needs-signin").unlink()                            # what an app sign-in does
    FakeGarmin.wants_code = False
    (stack.state / "tokens" / "garmin_tokens.json").write_text('{"expired": true}')
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok"


@REAL_LIBRARY
def test_the_real_library_wraps_a_code_request_and_the_adapter_still_sees_it(tmp_path, monkeypatch):
    """garminconnect's Garmin.login turns whatever prompt_mfa raises into GarminConnectConnectionError; pin that,
    and that the adapter reads the request from what it saw, not from the exception."""
    import garminconnect
    import garminconnect.client as gc_client
    monkeypatch.undo()
    monkeypatch.setattr(gc_client.Client, "login", lambda self, email, password, prompt_mfa=None, return_on_mfa=False: prompt_mfa())
    adapter = _load("garmin_adapter_t", "connectors/catalog/garmin/adapter.py")

    class Ctx:
        state = tmp_path

        def secret(self):
            return {"email": EMAIL, "password": PASSWORD}

        def needs_signin(self, sentence):
            raise StopIteration(sentence)

        def fail(self, sentence):
            raise RuntimeError(sentence)
    with pytest.raises(garminconnect.GarminConnectConnectionError):             # what the library does by itself
        garminconnect.Garmin(email=EMAIL, password=PASSWORD, prompt_mfa=lambda: (_ for _ in ()).throw(KeyError())).login(str(tmp_path))
    with pytest.raises(StopIteration) as e:
        adapter._client(Ctx(), garminconnect.Garmin)
    assert str(e.value) == "Sign in to Garmin again"


def test_no_saved_session_and_no_sealed_login_is_needs_signin_after_one_run(stack):
    result = orch.run("garmin", reason="test", env=stack.env)
    assert result.state == "needs_signin" and len(stack.box.lines) == 1


def test_a_wrong_sealed_password_is_needs_signin_too(stack):
    stack.vault.seal("garmin", "email", EMAIL.encode())
    stack.vault.seal("garmin", "password", b"changed-elsewhere")
    assert orch.run("garmin", reason="test", env=stack.env).state == "needs_signin"


def test_the_sandbox_is_shown_the_adapter_and_the_skills_fetchers_and_no_other_file(stack):
    defn = orch.load_definition("garmin", stack.paths)
    body = orch.spec("garmin", defn, 1, stack.paths, token="t" * 40)
    base = os.path.join(stack.paths.root, "garmin")
    assert body["Cmd"][-2:] == ["--adapter", "/def/adapter.py"]
    binds = body["HostConfig"]["Binds"]
    assert f"{base}/adapter.py:/def/adapter.py:ro" in binds and f"{base}/garmin_monitor.py:/def/garmin_monitor.py:ro" in binds
    assert sorted(b.split(":")[1] for b in binds) == sorted([
        "/app/connectors/engine", "/app/connectors/schema.json", "/def/connector.json", "/def/adapter.py",
        "/def/garmin_monitor.py", "/state", "/out"])
    # copies beside the definition, never the checkout's files
    assert not os.path.islink(f"{base}/garmin_monitor.py") and "def fetch_hrv" in open(f"{base}/garmin_monitor.py").read()
    policy = dockerproxy.Policy("bot", [stack.paths.root, ROOT], realpath=lambda p: p, connectors_root=stack.paths.root,
                                engine_paths=[stack.paths.engine, stack.paths.schema])
    assert policy.decide("POST", "/containers/create", {}, body, lambda kind, i: None) == ""


@REAL_LIBRARY
def test_the_definition_lists_the_exact_hosts_the_library_reaches():
    defn = json.load(open(os.path.join(ROOT, "connectors", "catalog", "garmin", "connector.json")))
    assert defn["adapter"] == "adapter" and defn["auth"][0]["kind"] == "form"
    assert all(not d.startswith("*") for d in defn["domains"])
    spec = importlib.util.find_spec("garminconnect")
    assert spec is not None and spec.origin, "garminconnect must be installed to pin the hosts"
    lib = pathlib.Path(spec.origin).parent                                     # 0.3.21 split client.py into a package
    found = {h for f in lib.rglob("*.py") for h in re.findall(r"https://([a-z.]+\.garmin\.com)", f.read_text())}
    assert found and found <= set(defn["domains"]), found - set(defn["domains"])
    fields = {f["name"]: f.get("secret", False) for f in defn["auth"][0]["fields"]}
    assert fields == {"email": False, "password": True}


def test_the_state_the_trusted_side_wrote_is_opened_to_the_sandbox_user(stack):
    save_session(stack)
    os.chmod(stack.state / "tokens", 0o700)
    os.chmod(stack.state / "tokens" / "garmin_tokens.json", 0o600)
    orch.prepare("garmin", stack.paths)
    assert oct(os.stat(stack.state / "tokens").st_mode & 0o777) == "0o777"
    assert oct(os.stat(stack.state / "tokens" / "garmin_tokens.json").st_mode & 0o777) == "0o666"
    assert oct(os.stat(stack.state.parent).st_mode & 0o777) == "0o700"          # the parent still shields them


def test_a_store_a_host_mode_run_left_is_opened_to_the_sandbox_user(stack):
    """The host timer (uid 1000, umask 002) leaves out/store.sqlite 664; the sandbox's user (65534) then opened it
    read-only and the adapter stopped on an OperationalError."""
    store = stack.state.parent / "out" / "store.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_bytes(b"")
    os.chmod(store, 0o664)
    orch.prepare("garmin", stack.paths)
    assert oct(os.stat(store).st_mode & 0o777) == "0o666"
    orch.prepare("garmin", stack.paths, sandbox=False)                         # host mode leaves it as it is
    assert oct(os.stat(store).st_mode & 0o777) == "0o666"


def test_the_skills_notes_survive_the_published_copy(stack):
    seal_login(stack)
    save_session(stack)
    stack.skill.mkdir(parents=True)
    gm.init_db(str(stack.skill / "garmin.sqlite"))
    c = sqlite3.connect(stack.skill / "garmin.sqlite")
    c.execute("INSERT INTO user_notes (note, added_at) VALUES ('no peanuts', '2026-11-01')")
    c.execute("INSERT INTO daily_summary (date, total_steps) VALUES ('2026-10-01', 1)")      # history carries over
    c.commit()
    c.close()
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok"
    c = sqlite3.connect(stack.skill / "garmin.sqlite")
    assert c.execute("SELECT note FROM user_notes").fetchall() == [("no peanuts",)]
    assert c.execute("SELECT total_steps FROM daily_summary WHERE date = '2026-10-01'").fetchone() == (1,)


def test_a_write_by_the_skill_during_a_run_is_not_overwritten(stack):
    seal_login(stack)
    save_session(stack)
    stack.skill.mkdir(parents=True)
    gm.init_db(str(stack.skill / "garmin.sqlite"))

    def skill_writes(n):
        c = sqlite3.connect(stack.skill / "garmin.sqlite")
        c.execute("INSERT INTO user_notes (note, added_at) VALUES ('written meanwhile', '2026-11-02')")
        c.commit()
        c.close()
    stack.box.on_start = skill_writes
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok"
    c = sqlite3.connect(stack.skill / "garmin.sqlite")
    assert c.execute("SELECT note FROM user_notes").fetchall() == [("written meanwhile",)]
    stack.box.on_start = None
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok"       # the next run takes it up and publishes
    assert sqlite3.connect(stack.skill / "garmin.sqlite").execute("SELECT note FROM user_notes").fetchall() == [("written meanwhile",)]
    assert sqlite3.connect(stack.skill / "garmin.sqlite").execute("SELECT count(*) FROM daily_summary").fetchone()[0] > 0


def test_a_write_within_one_tick_of_the_clock_is_still_seen(stack):
    """A write by the skill of the same size, within one tick of the file system's clock (same inode, size and
    time: put back here, as a fast disk leaves it), is still a write: the run's store is not published over it."""
    seal_login(stack)
    save_session(stack)
    orch.run("garmin", reason="test", env=stack.env)
    db = stack.skill / "garmin.sqlite"
    base = str(stack.state.parent)
    seen = orch.hand_in_store(stack.paths, base)
    before = os.stat(db)
    c = sqlite3.connect(db)
    c.execute("INSERT INTO user_notes (note, added_at) VALUES ('written meanwhile', '2026-11-02')")
    c.commit()
    c.close()
    os.utime(db, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.stat(db).st_size == before.st_size, "the case: a write that leaves the size as it was"
    orch.publish_store(stack.paths, base, "ok", {"result": "ok"}, seen)
    assert sqlite3.connect(db).execute("SELECT note FROM user_notes").fetchall() == [("written meanwhile",)]


def test_a_store_that_is_a_link_or_too_big_is_not_published(stack, monkeypatch):
    seal_login(stack)
    save_session(stack)
    orch.run("garmin", reason="test", env=stack.env)
    published = (stack.skill / "garmin.sqlite").read_bytes()
    out = stack.state.parent / "out"
    (out / "store.sqlite").unlink()
    (out / "store.sqlite").symlink_to(stack.tmp / "elsewhere")
    (stack.tmp / "elsewhere").write_bytes(b"not ours")
    orch.publish_store(stack.paths, str(stack.state.parent), "ok", {"result": "ok"}, orch.hand_in_store(stack.paths, str(stack.state.parent)))
    assert (stack.skill / "garmin.sqlite").read_bytes() == published
    (out / "store.sqlite").unlink()
    (out / "store.sqlite").write_bytes(b"x" * 100)
    monkeypatch.setattr(orch, "STORE_MAX", 10)
    orch.publish_store(stack.paths, str(stack.state.parent), "ok", {"result": "ok"}, orch.hand_in_store(stack.paths, str(stack.state.parent)))
    assert (stack.skill / "garmin.sqlite").read_bytes() == published


def test_the_episodes_and_weekly_facts_are_made_from_the_days(stack):
    seal_login(stack)
    save_session(stack)
    assert orch.run("garmin", reason="test", env=stack.env).state == "ok"
    lines = [json.loads(x) for f in sorted((stack.state.parent / "out" / "episodes").glob("*.jsonl")) for x in open(f)]
    names = [e["name"] for e in lines]
    assert any(n.startswith("Garmin · 20") for n in names)
    assert any(n.startswith("Garmin · steps · week of") for n in names)
    day = next(e for e in lines if e["name"].startswith("Garmin · 20"))
    assert "8000 steps" in day["body"] and "resting heart rate 52" in day["body"] and "sleep 7 h 30 min" in day["body"]
    assert "(score 81;" in day["body"] and "HRV 47 (BALANCED)" in day["body"]
    assert PASSWORD not in json.dumps(lines)


# ── the old layout's plain login: moved in place, and after that no password is on disk anywhere ───────────────────
def old_layout(st):
    old = st.tmp / "state" / "garmin"
    (old / "tokens").mkdir(parents=True)
    (old / "tokens" / "garmin_tokens.json").write_text('{"di_token": "old-session"}')
    (old / "credentials.json").write_text(json.dumps({"email": EMAIL, "password": PASSWORD}))
    os.chmod(old / "credentials.json", 0o600)
    return old


def test_the_live_login_is_migrated_in_place_and_no_password_is_left_on_disk(stack, monkeypatch):
    old = old_layout(stack)
    stack.skill.mkdir(parents=True)
    gm.init_db(str(stack.skill / "garmin.sqlite"))
    monkeypatch.setenv("GARMIN_DATA_DIR", str(stack.skill))
    seen = {}

    def during(n):
        # the backup the owner asked for exists, mode 600, while the first run from the vault happens
        seen.setdefault("backup", oct(os.stat(old / "credentials.json.pre-vault").st_mode & 0o777)
                        if (old / "credentials.json.pre-vault").exists() else "gone")

    stack.box.on_start = during
    assert run_mod.main(env=stack.env, state_dir=str(old)) == 0
    assert seen["backup"] == "0o600"
    assert not (old / "credentials.json").exists() and not (old / "credentials.json.pre-vault").exists()
    assert not (old / "tokens").exists()
    assert (stack.state / "tokens" / "garmin_tokens.json").exists()
    assert stack.vault.open("garmin", "password") == PASSWORD.encode()
    assert os.path.exists(stack.state.parent / "on")
    assert_no_bytes(stack.tmp, PASSWORD.encode())                      # the whole state, the vault's directory, the skill's
    # a second run finds nothing to migrate and runs from the session
    stack.vault.opened.clear()
    assert run_mod.main(env=stack.env, state_dir=str(old)) == 0 and stack.vault.opened == []
    assert_no_bytes(stack.tmp, PASSWORD.encode())


def test_a_failed_migration_leaves_the_old_login_working(stack, monkeypatch):
    old = old_layout(stack)
    stack.box.on_start = lambda n: (_ for _ in ()).throw(OSError("docker is down"))
    assert run_mod.main(env=stack.env, state_dir=str(old)) == 1
    assert json.load(open(old / "credentials.json")) == {"email": EMAIL, "password": PASSWORD}
    assert (old / "tokens" / "garmin_tokens.json").exists()
    assert stack.vault.open("garmin", "password") is None             # nothing half-sealed stays


def test_the_old_entry_points_are_the_same_entry():
    sh = open(os.path.join(ROOT, "scripts", "garmin-sync.sh")).read()
    shim = open(os.path.join(ROOT, "garmin-sync", "sync.py")).read()
    assert "scripts/garmin_run.py" in sh and "garmin_run.main()" in shim
    unit = open(os.path.join(ROOT, "garmin-sync", "garmin-sync.service")).read()
    assert "scripts/garmin-sync.sh" in unit
    for f in ("garmin-sync/login.py", "garmin-sync/sync.py", "scripts/garmin-sync.sh", "scripts/garmin_run.py"):
        text = open(os.path.join(ROOT, f)).read()
        assert '"password": password}))' not in text and "write_private" not in text, f


def test_the_scheduler_is_the_tick_alone_and_it_moves_the_old_login_first(stack, monkeypatch):
    old = old_layout(stack)
    assert "[jobs.garmin-sync]" not in open(os.path.join(ROOT, "config", "jobs.toml")).read()    # one scheduler
    results = orch.tick(stack.env)
    assert [c for c, r in results] == ["garmin"] and results[0][1].state == "ok"
    assert not (old / "credentials.json").exists() and (stack.state.parent / "on").exists()
    assert stack.vault.open("garmin", "password") == PASSWORD.encode()
    assert_no_bytes(stack.tmp, PASSWORD.encode())


def test_the_tick_honours_the_apps_pause_for_every_connector(stack):
    seal_login(stack)
    save_session(stack)
    open(stack.state.parent / "on", "w").close()
    asked = []
    stack.env.paused = lambda source: asked.append(source) or True
    assert orch.tick(stack.env) == [] and asked == ["garmin"] and stack.box.lines == []
    other = stack.paths.root + "/oura"
    os.makedirs(other)
    open(other + "/on", "w").close()
    orch.tick(stack.env)
    assert "cx-oura" in asked


def test_the_connector_is_on_before_the_plain_login_is_deleted(stack):
    old = old_layout(stack)
    seen = {}

    real_unlink = os.unlink

    def spy(path, *a, **k):
        if str(path).endswith("credentials.json"):
            seen["on"] = (stack.state.parent / "on").exists()
        return real_unlink(path, *a, **k)
    mp = pytest.MonkeyPatch()
    mp.setattr(os, "unlink", spy)
    try:
        assert run_mod.main(env=stack.env, state_dir=str(old)) == 0
    finally:
        mp.undo()
    assert seen == {"on": True}


# ── a stackless installation: no sandbox, the same adapter in this process, the same rules ───────────────────────────────────
@pytest.fixture
def host_only(stack, monkeypatch):
    stack.env.docker = stack.env.control = None
    stack.paths.control = ""
    monkeypatch.setenv(run_mod.HOST_MODE, "1")
    return stack


def test_without_a_stack_the_adapter_runs_in_process_session_first(host_only, monkeypatch):
    st = host_only
    seal_login(st)
    save_session(st)
    open(st.state.parent / "on", "w").close()
    st.vault.opened.clear()
    assert not run_mod.in_stack(st.env)
    assert run_mod.main(env=st.env, state_dir=str(st.tmp / "state" / "garmin")) == 0
    assert st.vault.opened == [] and FakeGarmin.built == [{"email": False, "password": False}]
    assert sqlite3.connect(st.skill / "garmin.sqlite").execute("SELECT total_steps FROM daily_summary").fetchone() == (8000,)
    assert json.load(open(st.skill / "sync-status.json"))["result"] == "ok"


def test_in_process_a_rejected_session_opens_the_password_once_and_no_file_holds_it(host_only):
    st = host_only
    seal_login(st)
    save_session(st, '{"expired": true}')
    st.vault.opened.clear()
    assert run_mod.main(env=st.env, state_dir=str(st.tmp / "state" / "garmin")) == 0
    assert st.vault.opened == [("garmin", "email"), ("garmin", "password")]
    assert FakeGarmin.built == [{"email": False, "password": False}, {"email": True, "password": True}]
    assert_no_bytes(st.tmp, PASSWORD.encode())


def test_in_process_a_code_request_is_needs_signin_and_blocks_further_password_tries(host_only):
    st = host_only
    seal_login(st)
    FakeGarmin.wants_code = True
    d = str(st.tmp / "state" / "garmin")
    assert run_mod.main(env=st.env, state_dir=d) == 1
    assert (st.state.parent / "needs-signin").exists()
    assert json.load(open(st.state.parent / "out" / "status.json"))["result"] == "needs_signin: Sign in to Garmin again"
    built = len(FakeGarmin.built)
    assert run_mod.main(env=st.env, state_dir=d) == 1
    assert len(FakeGarmin.built) == built + 1                                  # session-only: no password construction


def test_the_first_hosts_script_prefers_its_venv():
    sh = open(os.path.join(ROOT, "scripts", "garmin-sync.sh")).read()
    assert "garmin-sync/.venv/bin/python" in sh


def test_a_missing_sandbox_on_the_stack_is_an_error_not_an_unsandboxed_run(stack, monkeypatch, capsys):
    seal_login(stack)
    save_session(stack)
    stack.env.docker = stack.env.control = None
    stack.paths.control = str(stack.tmp / "no-such.sock")
    monkeypatch.delenv(run_mod.HOST_MODE, raising=False)
    assert run_mod.main(env=stack.env, state_dir=str(stack.tmp / "state" / "garmin")) == 1
    assert "the sandbox is not available" in capsys.readouterr().err
    assert FakeGarmin.built == [] and not (stack.skill / "garmin.sqlite").exists()
    monkeypatch.setenv(run_mod.HOST_MODE, "1")                                  # only the timer's flag allows it
    assert run_mod.main(env=stack.env, state_dir=str(stack.tmp / "state" / "garmin")) == 0
    assert "SUSLIK_GARMIN_HOST_MODE=1" in open(os.path.join(ROOT, "garmin-sync", "garmin-sync.service")).read()


def test_the_in_process_run_leaves_the_session_directory_private(host_only):
    seal_login(host_only)
    save_session(host_only, '{"expired": true}')
    os.chmod(host_only.state / "tokens", 0o700)
    assert run_mod.main(env=host_only.env, state_dir=str(host_only.tmp / "state" / "garmin")) == 0
    assert oct(os.stat(host_only.state / "tokens").st_mode & 0o777) == "0o700"   # only the sandbox widens it


def test_a_busy_sandbox_is_an_exit_with_a_sentence(stack, monkeypatch, capsys):
    monkeypatch.setattr(run_mod, "run_once", lambda *a, **k: (_ for _ in ()).throw(orch.Busy("x")))
    monkeypatch.setattr(run_mod.cr, "Busy", orch.Busy)
    assert run_mod.main(env=stack.env) == 1 and "in progress" in capsys.readouterr().err


def test_a_paused_sync_says_so_once(stack, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "sources", types.SimpleNamespace(
        allowed=lambda kind, source: (False, f"{source}: paused in the app")))
    assert stack.env.is_paused("garmin") and stack.env.is_paused("garmin")
    assert capsys.readouterr().out.count("paused in the app") == 1
