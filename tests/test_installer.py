# SPDX-License-Identifier: AGPL-3.0-only
"""The installer's decisions: name forms, sizing, settings files, modules (scripts/installer.py)."""
import importlib.util
import json
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("installer", os.path.join(ROOT, "scripts/installer.py"))
ins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ins)


# ----------------------------------------------------------------------------- names

def test_identity_from_a_latin_name():
    got = ins.derive_identity("Alex Example", ["lex"], "Алекс Пример")
    assert got["OWNER_NAME"] == "Alex Example" and got["OWNER_FIRST_NAME"] == "Alex"
    assert got["OWNER_GRAPH_FORMS"].split(",")[:4] == ["alex example", "алекс пример", "alex", "example"]
    assert set(got["OWNER_NICKNAMES"].split(",")) == {"alex", "example", "алекс", "пример", "lex"}
    assert got["OWNER_EMAIL_NAMES"].split(",")[:1] == ["alex example"] and "alex" in got["OWNER_EMAIL_NAMES"].split(",")
    assert got["OWNER_ALIASES"].split(",")[:2] == ["Alex", "Example"] and "lex" in got["OWNER_ALIASES"].split(",")
    assert got["OWNER_MENTION_WORDS"] == "Alex,Example,Алекс,Пример"
    assert all(v == v.lower() for k, v in got.items() if k in ("OWNER_GRAPH_FORMS", "OWNER_NICKNAMES", "OWNER_EMAIL_NAMES"))


def test_identity_never_guesses_the_other_alphabet():
    got = ins.derive_identity("Жанна Пример")
    assert got["OWNER_GRAPH_FORMS"] == "жанна пример,жанна,пример"
    assert got["OWNER_MENTION_WORDS"] == "Жанна,Пример"
    both = ins.derive_identity("Жанна Пример", other_name="Zhanna Primer")
    assert both["OWNER_GRAPH_FORMS"] == "жанна пример,zhanna primer,жанна,пример,zhanna,primer"
    one = ins.derive_identity("Sam")
    assert one["OWNER_GRAPH_FORMS"] == "sam" and one["OWNER_ALIASES"] == "Sam"


@pytest.mark.parametrize("bad", ["", "   ", 'Al"ex', "A$x", "a,b", "a=b", "a`b"])
def test_identity_rejects_what_the_settings_file_cannot_hold(bad):
    with pytest.raises(ins.Stop):
        ins.derive_identity(bad)


def test_derived_values_survive_the_settings_loader():
    import instance_settings as S
    text = ins.merge_env("", ins.derive_identity("Жанна Пример", ["Zhu"]))
    assert S.parse(text)["OWNER_NAME"] == "Жанна Пример"
    assert S.parse(text)["OWNER_ALIASES"].split(",")[0] == "Жанна"


# ----------------------------------------------------------------------------- machine

def test_sizing_tiers():
    assert ins.sizing(1500, 50)["errors"] and not ins.sizing(1500, 50)["settings"]
    assert "16 GB recommended" in ins.sizing(1500, 50)["errors"][0]
    small = ins.sizing(2000, 50)
    assert small["settings"]["MEMGRAPH_MEMORY_LIMIT_MB"] == "512" and small["settings"]["GATEWAY_BROWSER"] == "0"
    assert small["settings"]["BROWSER_ENABLED"] == "off" and small["warnings"] and not small["errors"]
    assert ins.sizing(4000, 50)["settings"]["MEMGRAPH_MEMORY_LIMIT_MB"] == "1024"
    assert ins.sizing(4000, 50)["settings"]["GATEWAY_BROWSER"] == "1" and not ins.sizing(4000, 50)["warnings"]
    assert ins.sizing(8000, 50)["settings"]["MEMGRAPH_MEM_LIMIT"] == "3g"
    assert ins.sizing(32000, 50)["settings"]["MEMGRAPH_MEMORY_LIMIT_MB"] == "4096"
    assert ins.sizing(8000, 5)["errors"] and ins.sizing(8000, 15)["warnings"] and not ins.sizing(8000, 15)["errors"]


def test_a_full_disk_stops_a_first_install_but_not_a_run_again():
    # a second run of the installer on a machine whose images already filled the disk changed nothing, yet was
    # refused ("8 GB free: the images alone need about 8 GB"): the e2e install test's step 9 on a fuller CI disk
    first, again = ins.sizing(8000, 8), ins.sizing(8000, 8, installed=True)
    assert first["errors"] and not again["errors"]
    assert again["warnings"] and "free at least 10 GB" in again["warnings"][0]
    assert again["settings"] == first["settings"]
    base = {"uid": 1000, "gid": 1000, "ram_mb": 8000, "disk_gb": 8.0, "docker": (27, 0, 0), "compose": (2, 29, 0)}
    assert ins.check_machine(base)[0] and not ins.check_machine({**base, "installed": True})[0]


def test_versions_and_requirements():
    assert ins.parse_version("Docker version 29.1.3, build x") == (29, 1, 3)
    assert ins.parse_version("v2.40") == (2, 40, 0) and ins.parse_version("none") == ()
    base = {"uid": 1000, "gid": 1000, "ram_mb": 8000, "disk_gb": 50.0, "docker": (27, 0, 0), "compose": (2, 29, 0)}
    assert ins.check_machine(base)[0] == []
    for change, needle in (({"docker": ()}, "Docker is not installed"), ({"docker": (20, 10, 0)}, "too old"),
                           ({"compose": ()}, "Compose v2 is missing"), ({"compose": (2, 5, 0)}, "too old"),
                           ({"uid": 1001}, "user id is 1001"), ({"ram_mb": 1000}, "at least 2 GB"),
                           ({"disk_gb": 3.0}, "free")):
        errors = ins.check_machine({**base, **change})[0]
        assert any(needle in e for e in errors), (change, errors)
    assert ins.check_machine({**base, "uid": 0})[0] == []


def test_a_small_machine_runs_without_the_graph():
    """Below ~3.8 GB the graph's embedder (voyage-4-nano, ~2 GB) does not fit: the install goes ahead with
    the graph off (graph_state) and says so once; above, there is no such warning."""
    for ram in (2000, 3000, 3799):
        size = ins.sizing(ram, 50)
        assert not size["errors"], ram
        about = [w for w in size["warnings"] if "MB of memory" in w]
        assert len(about) == 1 and "knowledge graph is off" in about[0] and "4 GB" in about[0], (ram, about)
    for ram in (3800, 4000, 8000):
        assert not any("knowledge graph" in w for w in ins.sizing(ram, 50)["warnings"]), ram
    base = {"uid": 1000, "gid": 1000, "ram_mb": 3000, "disk_gb": 50.0, "docker": (27, 0, 0), "compose": (2, 29, 0)}
    assert ins.check_machine(base)[0] == []


def test_stack_net_avoids_existing_networks():
    assert ins.pick_stack_net([]) == "10.213.7"
    assert ins.pick_stack_net(["172.17.0.0/16", "bogus"]) == "10.213.7"
    assert ins.pick_stack_net(["10.213.7.64/27"]) == "10.213.8"
    assert ins.pick_stack_net(["10.213.0.0/20"]) == "10.213.16"
    with pytest.raises(ins.Stop):
        ins.pick_stack_net(["10.0.0.0/8"])


# ----------------------------------------------------------------------------- settings files

def test_merge_env_keeps_comments_and_order():
    text = "# who\nOWNER_NAME=\"Old Name\"\n\n# where\nDOMAIN=old.example\nKEEP=1\n"
    out = ins.merge_env(text, {"OWNER_NAME": "New Name", "DOMAIN": "", "ADDED": "a,b"})
    assert out == "# who\nOWNER_NAME=\"New Name\"\n\n# where\nDOMAIN=\nKEEP=1\n\nADDED=\"a,b\"\n"
    assert ins.merge_env(out, {"OWNER_NAME": "New Name"}) == out          # idempotent
    assert ins.parse_env(out) == {"OWNER_NAME": "New Name", "DOMAIN": "", "KEEP": "1", "ADDED": "a,b"}
    with pytest.raises(ins.Stop):
        ins.merge_env("", {"X": "a$b"})


def test_answers_are_split_into_options_settings_and_secrets():
    options, settings, secrets = ins.split_answers({
        "DATA_ROOT": "/srv/x", "START": "no", "OWNER_NAME": "A B", "EDGE_HTTP_PORT": "9000",
        "TELEGRAM_BOT_TOKEN": "t", "ANTHROPIC_API_KEY": "k", "GOOGLE_OAUTH_CLIENT_SECRET": "s",
        "GOOGLE_REFRESH_TOKEN_WORK": "r", "COUCHDB_PASSWORD": "p", "GOOGLE_OAUTH_CLIENT_ID": "i"})
    assert options == {"DATA_ROOT": "/srv/x", "START": "no"}
    # the client ID's name does not end like a secret's, but every reader takes it from secrets.env
    assert settings == {"OWNER_NAME": "A B", "EDGE_HTTP_PORT": "9000"}
    assert set(secrets) == {"TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "GOOGLE_OAUTH_CLIENT_SECRET",
                            "GOOGLE_REFRESH_TOKEN_WORK", "COUCHDB_PASSWORD", "GOOGLE_OAUTH_CLIENT_ID"}


def test_a_fresh_install_starts_from_empty_accounts_and_one_data_root():
    fresh = ins.fresh_settings("/opt/bot", "/srv/bot", 1000, 1000, "998")
    example = ins.parse_env(open(os.path.join(ROOT, "config/instance.example.env"), encoding="utf-8").read())
    assert set(fresh) - set(example) == set(), "every key the installer writes is documented in the example"
    assert fresh["STACK_LAYOUT"] == "hardened" and fresh["AUTH_MODE"] == "local" and fresh["EDGE_BIND"] == "127.0.0.1"
    for key in ("OWNER_EMAILS", "GMAIL_ACCOUNTS", "DOMAIN", "OBSIDIAN_DIR", "AUTH_GATEWAY_DIR", "BACKUP_REMOTE"):
        assert fresh[key] == "", key
    for key in ("WHATSAPP_DATA_DIR", "TELEGRAM_BACKUP_DIR", "MEETING_SYNC_DATA", "MEDIA_S3_ENV"):
        assert fresh[key].startswith(fresh["DATA_DIR"] + "/"), key      # the scheduler mounts DATA_DIR only


GOOD = {"TELEGRAM_OWNER_ID": "100000001", "OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/London",
        "AUTH_MODE": "local", "EDGE_BIND": "127.0.0.1", "MODULES": "auth,media", "COMPOSE_PROJECT_NAME": "mybot",
        "PROJECT_ROOT": "/opt/bot", "VAULT_HOST_DIR": "/srv/v", "DATA_DIR": "/srv/d"}


@pytest.mark.parametrize("change,needle", [
    ({"TELEGRAM_OWNER_ID": "@alex"}, "TELEGRAM_OWNER_ID"),
    ({"OWNER_NAME": ""}, "OWNER_NAME"), ({"OWNER_TZ": "London time"}, "OWNER_TZ"),
    ({"EDGE_BIND": "0.0.0.0"}, "needs AUTH_MODE=domain"), ({"AUTH_MODE": "open"}, "AUTH_MODE"),
    ({"AUTH_MODE": "domain"}, "needs DOMAIN"), ({"MODULES": "auth,teleport"}, "unknown module"),
    ({"COMPOSE_PROJECT_NAME": "My Bot"}, "COMPOSE_PROJECT_NAME"), ({"DATA_DIR": "data"}, "absolute"),
])
def test_validation_stops_unsafe_or_broken_settings(change, needle):
    assert ins.validate_settings(GOOD) == []
    assert any(needle in e for e in ins.validate_settings({**GOOD, **change}))


def test_public_bind_is_allowed_only_with_the_portal():
    assert ins.validate_settings({**GOOD, "AUTH_MODE": "domain", "DOMAIN": "bot.example.org", "EDGE_BIND": "0.0.0.0"}) == []


def test_which_keys_are_enough():
    assert ins.llm_plan({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}, {}) == {
        "errors": [], "notes": [], "settings": {"BOT_MODEL": "anthropic/claude-sonnet-5"}}
    only_a = ins.llm_plan({"ANTHROPIC_API_KEY"}, {"BOT_MODEL": "anthropic/claude-sonnet-5"})
    assert not only_a["errors"] and not only_a["settings"] and "knowledge graph" in only_a["notes"][0]
    assert ins.llm_plan({"OPENAI_API_KEY"}, {"BOT_MODEL": "anthropic/x"})["errors"]
    assert not ins.llm_plan({"OPENAI_API_KEY"}, {"BOT_MODEL": "openai/some-model"})["errors"]
    assert ins.llm_plan(set(), {})["errors"]
    own = ins.llm_plan({"BOT_LLM_API_KEY"}, {"BOT_LLM_BASE_URL": "http://x/v1", "BOT_MODEL": "local/m"})
    assert not own["errors"] and own["notes"]
    assert ins.llm_plan(set(), {"BOT_LLM_BASE_URL": "http://x/v1", "BOT_MODEL": "m"})["errors"]


# ----------------------------------------------------------------------------- modules

def test_module_requirements():
    assert ins.with_requirements(["telegram"]) == ["auth", "media", "telegram"]
    assert ins.with_requirements(["auth", "sync", "auth"]) == ["auth", "sync"]
    assert ins.with_requirements([]) == []
    with pytest.raises(ins.Stop):
        ins.with_requirements(["nope"])
    assert ins.dependents("media", ["auth", "media", "telegram"]) == ["telegram"]
    assert ins.dependents("auth", ["auth", "media", "sync"]) == ["media", "sync"]
    assert ins.missing_secrets(["auth", "gmail"], {"OPENAI_API_KEY"}) == {
        "gmail": ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"]}


def test_every_manifest_module_is_known_to_the_installer_and_documented():
    import re
    manifest = open(os.path.join(ROOT, "config/jobs.toml"), encoding="utf-8").read()
    in_manifest = set(re.findall(r'^module = "([a-z]+)"', manifest, re.M)) - {"core"}
    compose = open(os.path.join(ROOT, "stack/compose.yml"), encoding="utf-8").read()
    # embedder: the graph's, which scripts/stack adds from GRAPH_STATE, not a module
    profiles = set(re.findall(r'profiles: \["([a-z]+)"\]', compose)) - {"feeder", "jobs", "authelia", "google", "public",
                                                                       "embedder"}
    assert in_manifest | profiles <= set(ins.MODULES)
    for name, spec in ins.MODULES.items():
        assert set(spec["requires"]) <= set(ins.MODULES) and spec["what"] and spec["next"]
        assert os.path.exists(os.path.join(ROOT, "docs", "modules", f"{'google' if name in ('gmail', 'calendar') else name}.md")), name


# ----------------------------------------------------------------------------- safety

def test_the_installer_refuses_a_host_on_the_older_layout(tmp_path, monkeypatch):
    env = tmp_path / "instance.env"
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(env))
    ins.refuse_legacy()                                   # no file yet: a fresh checkout
    env.write_text("OWNER_NAME=x\n")                      # STACK_LAYOUT unset = the older layout
    with pytest.raises(ins.Stop):
        ins.refuse_legacy()
    env.write_text("STACK_LAYOUT=legacy\n")
    with pytest.raises(ins.Stop):
        ins.refuse_legacy()
    for command in (["module", "list"], ["doctor"], ["auth", "local"], ["secret", "X"], ["status"], []):
        assert ins.main(command) == 2, command
    env.write_text("STACK_LAYOUT=hardened\n")
    ins.refuse_legacy()


def test_secrets_are_written_private_and_never_quoted(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "SECRETS_TEMPLATE", str(tmp_path / "missing"))
    ins.set_secrets({"TELEGRAM_BOT_TOKEN": "1:A B$c", "EMPTY_KEY": ""})
    assert oct(os.stat(tmp_path / "secrets.env").st_mode & 0o777) == "0o600"
    assert (tmp_path / "secrets.env").read_text() == "TELEGRAM_BOT_TOKEN=1:A B$c\nEMPTY_KEY=\n"
    assert ins.secret_names() == {"TELEGRAM_BOT_TOKEN"}
    with pytest.raises(ins.Stop):
        ins.set_secrets({"X_KEY": "a\nINJECTED=1"})


def test_telegram_errors_never_show_the_token(monkeypatch):
    def boom(req, timeout=0):
        raise ins.urllib.error.URLError(f"cannot open {req.full_url}")
    monkeypatch.setattr(ins.urllib.request, "urlopen", boom)
    with pytest.raises(ins.Stop) as e:
        ins.telegram_call("123:SECRET-TOKEN", "getMe")
    assert "SECRET-TOKEN" not in str(e.value)


def test_telegram_id_discovery(monkeypatch):
    answers = iter([{"result": {"username": "bot"}},
                    {"result": [{"update_id": 5, "message": {"from": {"id": 1, "is_bot": True}}}]},
                    {"result": [{"update_id": 6, "message": {"from": {"id": 100000001, "first_name": "A"}}}]}])
    seen = []
    monkeypatch.setattr(ins, "telegram_call", lambda token, method, root="", **p: seen.append((method, p)) or next(answers))
    assert ins.discover_telegram_id("t", wait=30, announce=lambda *_: None) == "100000001"
    assert seen[2] == ("getUpdates", {"timeout": 25, "offset": 6})       # the bot's own update was skipped


# ----------------------------------------------------------------------------- google-link

gl_spec = importlib.util.spec_from_file_location("google_link", os.path.join(ROOT, "scripts/google-link.py"))
gl = importlib.util.module_from_spec(gl_spec)
gl_spec.loader.exec_module(gl)


def test_google_link_asks_for_the_least_it_needs():
    read = gl.scopes_for([], actions=False)
    assert read == ["openid", "email", gl.G + "gmail.readonly", gl.G + "calendar.readonly", gl.G + "contacts.readonly"]
    assert gl.scopes_for(["calendar"], actions=False) == ["openid", "email", gl.G + "calendar.readonly"]
    acts = gl.scopes_for(["gmail", "calendar"], actions=True)
    assert gl.G + "gmail.compose" in acts and gl.G + "calendar.events" in acts
    for scopes in (read, acts):                        # never full mail access, never sending-only tricks
        assert not any(s.endswith(("gmail.modify", "mail.google.com/", "gmail.send")) for s in scopes)
    triage = gl.scopes_for(["gmail"], actions=False, triage=True)
    assert triage[-1] == gl.G + "gmail.modify" and gl.G + "gmail.modify" not in gl.scopes_for(["calendar"], False, True)
    with pytest.raises(SystemExit):
        gl.scopes_for(["drive"], actions=False)


def test_google_link_consent_address_and_pasted_answer():
    url = gl.consent_url("client-id", ["openid"], "st4te", "chal")
    q = dict(ins.urllib.parse.parse_qsl(ins.urllib.parse.urlsplit(url).query))
    assert q["redirect_uri"] == "http://localhost:8765/" and q["access_type"] == "offline"
    assert q["code_challenge_method"] == "S256" and q["state"] == "st4te" and "client_secret" not in url
    assert gl.code_from("http://localhost:8765/?state=st4te&code=4/abc&scope=x", "st4te") == "4/abc"
    for bad in ("http://localhost:8765/?state=other&code=4/abc", "http://localhost:8765/?state=st4te",
                "http://localhost:8765/?error=access_denied&state=st4te", "4/abc"):
        with pytest.raises(SystemExit):
            gl.code_from(bad, "st4te")


def test_google_link_account_list():
    assert gl.add_account("", "personal", "a@example.com") == "personal=a@example.com"
    assert gl.add_account("personal=a@example.com,work=w@example.com", "personal", "b@example.com") == \
        "work=w@example.com,personal=b@example.com"
    payload = ins.json.dumps({"email": "a@example.com"}).encode()
    token = "h." + gl.base64.urlsafe_b64encode(payload).rstrip(b"=").decode() + ".s"
    assert gl.email_of(token) == "a@example.com" and gl.email_of("junk") == ""


def test_files_written_by_root_follow_the_directory_owner(tmp_path, monkeypatch):
    """Root installs on a machine whose files belong to uid 1000; a root-owned secrets.env
    would be unreadable to the scheduler."""
    chowned = []
    monkeypatch.setattr(ins.os, "getuid", lambda: 0)
    monkeypatch.setattr(ins.os, "chown", lambda path, uid, gid: chowned.append((path, uid, gid)))
    target = tmp_path / "secrets.env"
    ins.write_file(str(target), "X=1\n", 0o600)
    st = os.stat(tmp_path)
    assert chowned == [(str(target), st.st_uid, st.st_gid)]


def test_doctor_reads_job_results_truthfully():
    manifest = ('[jobs.a]\nmodule = "people"\nevery = "1h"\n\n[jobs.b]\nmodule = "backup"\nrunner = "host"\n\n'
                '[jobs.c]\nmodule = "people"\ncron = ["0 1 * * *"]\n')
    assert ins.module_jobs("people", manifest) == ["a", "c"]
    assert ins.module_jobs("backup", manifest) == []                  # a host job is not the scheduler's
    assert set(ins.module_jobs("proactive")) == {"proactive-brief", "proactive-nudges", "proactive-promises"}
    now = 1_000_000.0
    assert ins.job_report({}, now) == ("todo", "has not run yet")
    assert ins.job_report({"last_start": now - 120, "result": "success"}, now) == ("ok", "last run 2 min ago: success")
    assert ins.job_report({"last_start": now - 3 * 3600, "result": "failed"}, now) == ("FAIL", "last run 3 h ago: failed")
    assert ins.job_report({"last_start": now - 60, "result": "timeout"}, now)[0] == "FAIL"
    assert ins.job_report({"last_start": now - 60, "running": True, "result": "failed"}, now)[0] == "ok"


def test_backup_target_must_be_a_remote_or_a_directory_the_backup_may_write():
    assert ins.backup_target("", "/srv/d") == "BACKUP_REMOTE is not set"
    assert ins.backup_target("b2:my-bucket/bot", "/srv/d") == ""
    assert ins.backup_target("/srv/d/backups/repo", "/srv/d") == ""
    assert "must be under /srv/d/backups/" in ins.backup_target("/other/disk", "/srv/d")
    assert "must be under" in ins.backup_target("/srv/d/backups/../../etc", "/srv/d")
    assert "expected" in ins.backup_target("just-a-name", "/srv/d")


def test_doctor_backup_lines_follow_the_status_file():
    now = 2_000_000.0
    assert ins.backup_report({}, now) == [(False, "no backup has run yet", ins.backup_report({}, now)[0][2], True)]
    good = {"last_backup_ok": now - 3600, "last_backup_result": "ok", "last_restore_result": "ok",
            "last_restore_test": {"restored_counts": {"entities": 3, "nodes": 7}, "sqlite_checked": 2, "files_checksummed": 5}}
    lines = ins.backup_report(good, now)
    assert [l[0] for l in lines] == [True, True] and "3 entities, 7 nodes" in lines[1][1]
    assert ins.backup_report({**good, "last_backup_ok": now - 30 * 3600}, now)[0][0] is False        # stale
    failed = ins.backup_report({"last_backup_failed": now, "last_backup_result": "failed",
                                "last_backup_error": "restic backup failed rc=1"}, now)
    assert failed[0][0] is False and "rc=1" in failed[0][1] and "none has succeeded" in failed[0][1]
    bad_restore = ins.backup_report({**good, "last_restore_result": "failed",
                                     "last_restore_test": {"problems": ["entities: expected 3, restored 2"]}}, now)
    assert bad_restore[1][0] is False and "expected 3, restored 2" in bad_restore[1][1]
    assert ins.backup_report({**good, "last_backup_result": "partial", "graph_dump_skipped": "writers busy"}, now)[0][0] is False
    assert ins.backup_report({**good, "mirror_error": "403"}, now)[2][0] is False


def test_every_module_states_what_the_install_test_shows_and_the_docs_agree():
    assert set(ins.STATES) == set(ins.MODULES)
    readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    for name, (state, limits) in ins.STATES.items():
        assert state in ("proven", "experimental", "unavailable"), name
        assert state == "proven" or len(limits) > 20, f"{name}: say what is not shown and what to do"
    # the modules this applies to most: a page or a README row must not promise more than the state
    for name in ("telegram", "whatsapp"):
        assert ins.STATES[name][0] == "experimental"
        page = open(os.path.join(ROOT, "docs", "modules", f"{name}.md"), encoding="utf-8").read()
        assert "**State: experimental.**" in page and "Not checked" in page, name
        row = next(l for l in readme.splitlines() if l.startswith(f"| [`{name}`]"))
        assert "**experimental**" in row, name
    for name in ("backup", "people", "proactive"):
        assert ins.STATES[name][0] == "proven"
        page = open(os.path.join(ROOT, "docs", "modules", f"{name}.md"), encoding="utf-8").read()
        assert "**State: proven**" in page and "Checked by the install test" in page and "Not checked" in page, name
    assert "**State: experimental.**" in open(os.path.join(ROOT, "docs", "modules", "timeline.md"), encoding="utf-8").read()
    assert ins.STATES["meetings"][0] == "experimental"
    page = open(os.path.join(ROOT, "docs", "modules", "meetings.md"), encoding="utf-8").read()
    assert "**State: experimental.**" in page and "Not checked" in page and "no public" not in page
    # added in a terminal only: the install guide's row, the module page and `module list` say the same
    install = open(os.path.join(ROOT, "docs", "INSTALL.md"), encoding="utf-8").read()
    row = next(l for l in install.splitlines() if l.startswith("| `meetings` |"))
    assert "**Experimental**" in row and "not installable" not in row and "apps do not offer" in row
    assert "Not in a release's images yet" in page and "the apps offer it only where it was built" in ins.STATES["meetings"][1]
    assert "**experimental**" in next(l for l in readme.splitlines() if l.startswith("| [`meetings`]"))


def test_the_meetings_server_is_built_from_the_suslik_folder():
    # Suslik's meetings server lives in suslik/meetings/server; the stack builds it from the same
    # directory stack/compose.yml names, unless MEETINGS_SERVER_DIR names another.
    assert not os.path.exists(os.path.join(ROOT, "meeting-sync"))
    here = os.path.join(ROOT, "suslik", "meetings", "server")
    assert os.path.isfile(os.path.join(here, "Dockerfile"))
    assert ins.meetings_server_dir({}) == ins.meetings_server_dir({"MEETINGS_SERVER_DIR": ""}) == here
    assert ins.meetings_server_dir({"MEETINGS_SERVER_DIR": "/opt/suslik/meetings/server"}) == "/opt/suslik/meetings/server"
    compose = open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8").read()
    assert "context: ${MEETINGS_SERVER_DIR:-./suslik/meetings/server}" in compose


def test_the_proxy_is_recreated_only_when_its_config_really_changed():
    base = ":80 {\n\troute {\n\t}\n}\n"
    assert not ins.proxy_changed(base, base) and not ins.proxy_changed(base, base + "\n")
    assert ins.proxy_changed(base, base.replace("route {", "route {\n\t\thandle_path /secure/media* {\n\t\t}"))


def test_sync_says_that_its_upstream_has_no_licence():
    """docs/LICENSING.md, blocker 1: switching sync on shows the notice; interactively it must be accepted."""
    assert ins.licence_notices(["auth", "media"]) == []
    assert ins.licence_notices(["auth", "sync"]) == ["  NOTE: " + ins.LICENCE_NOTICES["sync"]]
    assert ins.LICENCE_NOTICES["sync"].startswith("sync requires upstream licence; build-from-source at your own discretion")
    src = open(os.path.join(ROOT, "scripts", "installer.py"), encoding="utf-8").read()
    add = src[src.index("    if action == \"add\":"):src.index("    if action == \"remove\":")]
    assert "licence_notices(added)" in add and "Build it anyway?" in add
    assert "licence_notices([m for m in csv(settings[\"MODULES\"])" in src


def test_selfadmin_is_the_package_whichever_test_file_runs_first():
    """In a fresh interpreter with nothing but conftest's paths and the root pytest adds, as for a file run alone."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (f"import sys, importlib.util as u; sys.path.append({root!r}); s = u.spec_from_file_location('conftest', "
            f"{os.path.join(root, 'tests', 'conftest.py')!r}); s.loader.exec_module(u.module_from_spec(s)); "
            "import selfadmin.vaults; print(selfadmin.__file__)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd="/")
    assert r.stdout.strip() == os.path.join(root, "selfadmin", "__init__.py"), r.stderr


def test_the_logins_module_asks_for_a_password_manager_and_shows_its_steps(tmp_path, monkeypatch, capsys):
    env = tmp_path / "instance.env"
    env.write_text("STACK_LAYOUT=hardened\n")
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(env))
    ins.logins_questions(ins.Asker({}), {})
    s = ins.settings_now()
    assert (s["LOGINS_PROVIDER"], s["LOGINS_VAULT"]) == ("protonpass", "Bot")
    out = capsys.readouterr().out
    assert "Proton" in out and "scripts/logins install-cli" in out
    for bad in ({"LOGINS_PROVIDER": "fake"}, {"LOGINS_PROVIDER": "keepass-not-yet"}):
        with pytest.raises(ins.Stop):
            ins.logins_questions(ins.Asker(bad), {})
    with pytest.raises(ins.Stop, match="Bitwarden was removed.*add-on"):      # an answers file from before
        ins.logins_questions(ins.Asker({"LOGINS_PROVIDER": "bitwarden"}), {})
    assert ins.MODULES["logins"]["requires"] == ["selfadmin"] and ins.STATES["logins"][0] == "experimental"


# -- setup page answers: optional Telegram, AI provider, spend limit, setup code -------------------

def test_setup_code_is_an_option_never_a_setting_or_secret():
    options, settings, secrets = ins.split_answers({"SETUP_CODE": "A" * 52, "OWNER_NAME": "A B"})
    assert options == {"SETUP_CODE": "A" * 52} and "SETUP_CODE" not in settings and "SETUP_CODE" not in secrets


def test_setup_modules_are_real_module_names():
    assert ins.validate_settings({**GOOD, "MODULES": "suslik,proactive"}) == []
    assert any("core" in e for e in ins.validate_settings({**GOOD, "MODULES": "core,suslik"}))


@pytest.mark.parametrize("provider,keys,model", [
    ("anthropic-key", {"ANTHROPIC_API_KEY"}, ins.CLAUDE_BOT_MODEL),
    ("openai-key", {"OPENAI_API_KEY"}, ins.OPENAI_BOT_MODEL),
    ("claude-subscription", set(), ins.CLAUDE_BOT_MODEL),
    ("chatgpt-subscription", set(), ins.CHATGPT_BOT_MODEL),
])
def test_each_ai_provider_picks_its_model_and_needs_only_its_own_key(provider, keys, model):
    plan = ins.ai_plan(provider, keys, {})
    assert plan["errors"] == [] and plan["settings"]["BOT_MODEL"] == model
    assert model.startswith({"anthropic-key": "anthropic/", "claude-subscription": "anthropic/",
                             "openai-key": "openai/", "chatgpt-subscription": "openai-codex/"}[provider])


def test_a_key_provider_without_its_key_stops():
    assert ins.ai_plan("anthropic-key", {"OPENAI_API_KEY"}, {})["errors"]
    assert ins.ai_plan("openai-key", set(), {})["errors"]
    assert ins.ai_plan("bedrock", set(), {})["errors"]


def test_no_provider_is_exactly_the_old_plan():
    for keys in (set(), {"ANTHROPIC_API_KEY"}, {"OPENAI_API_KEY"}, {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}):
        assert ins.ai_plan("", keys, {}) == ins.llm_plan(keys, {})


def test_graph_state_follows_the_extraction_key():
    assert ins.graph_state({"ANTHROPIC_API_KEY"}) == "off-no-openai-key"       # the server extracts with OpenAI unless told
    assert ins.graph_state({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}) == "on"
    assert ins.graph_state({"OPENAI_API_KEY"}, {}) == "on"
    assert ins.graph_keys({}) == ["OPENAI_API_KEY"] and ins.GRAPH_SECRETS == ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def test_the_graph_needs_no_key_when_the_server_extracts_on_the_claude_subscription():
    sub = {"GRAPH_MCP_LLM_PROVIDER": "claude-subscription"}
    assert ins.extraction_provider(sub) == "claude-subscription" and ins.graph_keys(sub) == []
    assert ins.graph_state(set(), sub) == "on" and ins.graph_notes(set(), sub, copy=True) == []
    assert ins.graph_state(set(), sub, 2000) == "off-small-machine"            # the embedder still needs the memory


def test_an_older_subscription_install_moves_its_chat_saves_to_the_subscription():
    old = {"GRAPH_LLM_PROVIDER": "claude-subscription", "GRAPH_MCP_LLM_PROVIDER": "openai"}
    assert ins.graph_server_upgrade(set(), old) == SUBSCRIPTION_SERVER                # they waited for a key
    assert ins.graph_server_upgrade({"OPENAI_API_KEY"}, old) == {}                     # it has one: kept
    assert ins.graph_server_upgrade(set(), {"GRAPH_LLM_PROVIDER": "openai"}) == {}     # not a subscription import
    assert ins.graph_server_upgrade(set(), {**old, **SUBSCRIPTION_SERVER}) == {}       # already there
    assert ins.graph_server_upgrade({"ANTHROPIC_API_KEY"}, {**old, "GRAPH_MCP_LLM_PROVIDER": "anthropic"}) == {}


def test_the_doctor_says_memory_runs_on_the_subscription_and_when_its_cap_holds(tmp_path):
    sub = {"GRAPH_LLM_PROVIDER": "claude-subscription", **SUBSCRIPTION_SERVER}
    state = tmp_path / "state.json"
    ok, text, _ = ins.subscription_memory_report(sub, str(state), now=1_000)
    assert ok and "no API key needed" in text and "what the assistant saves while you chat" in text
    state.write_text(json.dumps({"window": 2_000, "total": 0.5, "share": 0.21, "status": "allowed"}))
    ok, text, fix = ins.subscription_memory_report(sub, str(state), now=1_000)
    assert not ok and "paused until" in text and "kept" in fix
    ok, text, _ = ins.subscription_memory_report(sub, str(state), now=2_001)            # the week has reset
    assert ok
    ok, text, _ = ins.subscription_memory_report({"GRAPH_LLM_PROVIDER": "claude-subscription"}, str(tmp_path / "x"))
    assert ok and "while you chat" not in text and "the import of your chats" in text


def test_the_graph_runs_on_an_anthropic_key_alone_when_claude_extracts():
    claude = {"GRAPH_MCP_LLM_PROVIDER": "anthropic"}
    assert ins.graph_keys(claude) == ["ANTHROPIC_API_KEY"]
    assert ins.graph_state({"ANTHROPIC_API_KEY"}, claude) == "on"
    assert ins.graph_state({"ANTHROPIC_API_KEY"}, claude, 8000) == "on"
    assert ins.graph_state({"OPENAI_API_KEY"}, claude) == "off-no-openai-key"      # the extraction key is Claude's
    notes = ins.graph_notes({"OPENAI_API_KEY"}, claude, copy=True)
    assert len(notes) == 1 and "./install secret ANTHROPIC_API_KEY" in notes[0] and "OPENAI_API_KEY" not in notes[0]


def test_the_graph_is_off_on_a_small_machine_whatever_the_keys():
    both = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
    for ram in (1900, 3000, 3799):
        assert ins.graph_state(both, {}, ram) == "off-small-machine", ram
        assert ins.graph_state(set(), {}, ram) == "off-small-machine", ram       # it wins over the key check
    for ram in (3800, 16000, None):
        assert ins.graph_state(both, {}, ram) == "on", ram


@pytest.mark.parametrize("key,value", [
    ("EMBEDDING_PROVIDER", "openai"), ("EMBEDDING_PROVIDER", "openai-compatible"),
    ("EMBEDDING_MODEL", "text-embedding-3-large"), ("EMBEDDING_DIMENSIONS", "1536"),
    ("EMBEDDING_DIMENSIONS", "512"),
    ("EMBEDDING_BASE_URL", "https://emb.example/v1"),
])
def test_a_leftover_embedding_setting_is_refused(key, value):
    errors = [e for e in ins.validate_settings({**GOOD, key: value}) if key in e]
    assert len(errors) == 1, errors
    for needle in ("voyage-4-nano", "config/instance.env", "scripts/graph_reembed.py"):
        assert needle in errors[0], needle


def test_empty_embedding_settings_of_an_old_example_pass():
    assert ins.validate_settings({**GOOD, **{k: "" for k in ins.EMBEDDING_SETTINGS}}) == []


def test_an_install_already_on_the_local_embedder_passes():
    """Its vectors are voyage-4-nano's already: the old settings that say so need no re-embed."""
    old_local = {"EMBEDDING_PROVIDER": "local", "EMBEDDING_MODEL": "voyage-4-nano", "EMBEDDING_DIMENSIONS": "1024",
                 "EMBEDDING_BASE_URL": "http://embedder:8000/v1"}
    assert ins.validate_settings({**GOOD, **old_local}) == []


@pytest.mark.parametrize("change,needle", [
    ({"TELEGRAM_OWNER_ID": "@alex"}, "TELEGRAM_OWNER_ID"),
    ({"AI_PROVIDER": "bedrock"}, "AI_PROVIDER"),
    ({"AI_MONTHLY_LIMIT_USD": "ten"}, "AI_MONTHLY_LIMIT_USD"), ({"AI_MONTHLY_LIMIT_USD": "0"}, "AI_MONTHLY_LIMIT_USD"),
    ({"SUSLIK_PUBLIC_NAME": "not a host"}, "SUSLIK_PUBLIC_NAME"),
    ({"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io", "MODULES": "auth"}, "needs the suslik module"),
    ({"SETUP_PAGE_ORIGIN": "https://x.example/path"}, "SETUP_PAGE_ORIGIN"),
    ({"SUSLIK_TLS": "self"}, "SUSLIK_TLS"), ({"SUSLIK_TLS": "external", "SUSLIK_HTTP_PORT": ""}, "SUSLIK_HTTP_PORT"),
])
def test_new_settings_are_validated(change, needle):
    assert any(needle in e for e in ins.validate_settings({**GOOD, **change}))


def test_valid_new_settings_pass():
    ok = {**GOOD, "MODULES": "auth,suslik", "SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io", "AI_PROVIDER": "openai-key",
          "AI_MONTHLY_LIMIT_USD": "50", "SETUP_PAGE_ORIGIN": "https://setup.example:8443", "SUSLIK_TLS": "external",
          "SUSLIK_HTTP_PORT": "8081"}
    assert ins.validate_settings(ok) == []


def test_no_telegram_is_a_valid_install():
    assert ins.validate_settings({**GOOD, "TELEGRAM_OWNER_ID": ""}) == []


GRAPH_COPY = ("The graph's search runs on this machine; reading facts out of your notes needs an API key, "
              "which a Claude or ChatGPT subscription does not give.")


def _gather_in(tmp_path, monkeypatch, answers):
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    monkeypatch.setattr(ins, "port_free", lambda port: True)
    base = {"DATA_ROOT": str(tmp_path / "data"), "OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/London",
            "ANTHROPIC_API_KEY": "sk-ant-x"}
    facts = {"uid": 1000, "gid": 1000, "docker_gid": "999", "subnets": [], "ram_mb": 16000}
    return ins.gather(ins.Asker({**base, **answers}), facts, {})


def test_gather_without_telegram_is_fine(tmp_path, monkeypatch):
    settings, secrets, _ = _gather_in(tmp_path, monkeypatch, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_OWNER_ID": ""})
    assert settings["TELEGRAM_OWNER_ID"] == "" and "TELEGRAM_BOT_TOKEN" not in secrets
    assert not settings.get("TELEGRAM_EXPORT_SELF_ID")


def test_gather_telegram_halves_must_come_together(tmp_path, monkeypatch):
    with pytest.raises(ins.Stop) as e:
        _gather_in(tmp_path, monkeypatch, {"TELEGRAM_BOT_TOKEN": "123:abc"})
    assert "TELEGRAM_OWNER_ID is needed when TELEGRAM_BOT_TOKEN is set" in str(e.value)
    with pytest.raises(ins.Stop) as e:
        _gather_in(tmp_path, monkeypatch, {"TELEGRAM_OWNER_ID": "100000001"})
    assert "TELEGRAM_BOT_TOKEN" in str(e.value)


def test_gather_with_telegram_sets_the_export_id(tmp_path, monkeypatch):
    settings, secrets, _ = _gather_in(tmp_path, monkeypatch,
                                      {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_OWNER_ID": "100000001"})
    assert settings["TELEGRAM_EXPORT_SELF_ID"] == "100000001" and secrets["TELEGRAM_BOT_TOKEN"] == "123:abc"


def test_gather_graph_off_without_openai_key_says_why(tmp_path, monkeypatch):
    monkeypatch.setattr(ins.subscription_signin, "CHATGPT_STORE_SUPPORTED", True)   # the graph rules, for when it is
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "chatgpt-subscription"})
    assert settings["GRAPH_STATE"] == "off-no-openai-key"
    assert any(GRAPH_COPY in n for n in notes)
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "chatgpt-subscription", "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "on" and not any(GRAPH_COPY in n for n in notes)


def test_the_graph_notes_name_the_extraction_key():
    for keys in (set(), {"ANTHROPIC_API_KEY"}):
        assert ins.llm_plan(keys, {})["notes"] == [ins.NO_OPENAI_NOTE]
        assert ins.ai_plan("anthropic-key", keys, {})["notes"] == [f"{ins.NO_OPENAI_NOTE}. {GRAPH_COPY}"]
    assert "embed" not in ins.NO_OPENAI_NOTE and "read facts" in ins.NO_OPENAI_NOTE


def test_gather_takes_the_suslik_module_and_never_writes_the_setup_code(tmp_path, monkeypatch):
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"MODULES": "suslik", "SETUP_CODE": "A" * 52,
                                                        "AI_MONTHLY_LIMIT_USD": "20"})
    assert settings["MODULES"] == "suslik" and settings["AI_MONTHLY_LIMIT_USD"] == "20"
    assert "SETUP_CODE" not in settings
    ins.set_settings(settings)
    assert "SETUP_CODE" not in (tmp_path / "instance.env").read_text()


def test_the_suslik_module_is_listed_and_documented():
    m = ins.MODULES["suslik"]
    assert m["secrets"] == [] and m["requires"] == [] and "pairing" in m["what"]
    assert ins.STATES["suslik"][0] == "experimental" and len(ins.STATES["suslik"][1]) > 20
    assert os.path.exists(os.path.join(ROOT, "docs", "modules", "suslik.md"))


def test_wait_seconds_zero_returns_right_after_start(tmp_path, monkeypatch, capsys):
    ans = tmp_path / "a.env"
    ans.write_text("WAIT_SECONDS=0\n")
    monkeypatch.setattr(ins, "refuse_legacy", lambda: None)
    monkeypatch.setattr(ins, "machine_facts", lambda: {"docker": (27,), "compose": (2,), "ram_mb": 1, "disk_gb": 1})
    monkeypatch.setattr(ins, "check_machine", lambda f, *a: ([], [], {}))
    monkeypatch.setattr(ins, "gather", lambda *a: ({}, {}, []))
    monkeypatch.setattr(ins, "set_settings", lambda s: None)
    monkeypatch.setattr(ins, "set_secrets", lambda s: None)
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "s.env"))
    monkeypatch.setattr(ins, "apply", lambda s: None)
    monkeypatch.setattr(ins, "wait_healthy", lambda *a, **k: pytest.fail("must not wait"))
    assert ins.cmd_install(["--answers", str(ans)]) == 0
    assert "Started; not waiting (WAIT_SECONDS=0)." in capsys.readouterr().out


def test_next_steps_without_telegram_points_at_pairing(capsys):
    ins.next_steps({"MODULES": "", "TELEGRAM_OWNER_ID": ""}, [])
    out = capsys.readouterr().out
    assert "./install module login suslik" in out and "Send your bot a message" not in out
    ins.next_steps({"MODULES": "", "TELEGRAM_OWNER_ID": "100000001"}, [])
    assert "Send your bot a message" in capsys.readouterr().out


# ----------------------------------------------------------------------------- the graph without an OpenAI key

NO_ANTHROPIC = {"ANTHROPIC_API_KEY": ""}
CLAUDE_EXTRACTS = {"GRAPH_LLM_PROVIDER": "anthropic", "GRAPH_LLM_MODEL": "claude-haiku-5-5",
                   "GRAPH_LLM_BASE_URL": "https://api.anthropic.com",
                   "GRAPH_MCP_LLM_PROVIDER": "anthropic", "GRAPH_MCP_LLM_MODEL": "claude-haiku-5-5"}
SUBSCRIPTION_IMPORTS = {"GRAPH_LLM_PROVIDER": "claude-subscription", "GRAPH_LLM_MODEL": "claude-haiku-5-5"}
SUBSCRIPTION_SERVER = {"GRAPH_MCP_LLM_PROVIDER": "claude-subscription", "GRAPH_MCP_LLM_MODEL": "claude-haiku-5-5"}
OPENAI_EXTRACTS = {"GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": "gpt-4o-mini",
                   "GRAPH_LLM_BASE_URL": "https://api.openai.com/v1",
                   "GRAPH_MCP_LLM_PROVIDER": "openai", "GRAPH_MCP_LLM_MODEL": "gpt-4o-mini"}


def _has(settings, want):
    return {k: settings.get(k) for k in want} == want


def _no_embedding(settings):
    return not any(k.startswith("EMBEDDING_") for k in settings)


def test_gather_anthropic_key_alone_turns_the_graph_on_with_claude_extracting(tmp_path, monkeypatch):
    settings, secrets, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key"})
    assert _has(settings, CLAUDE_EXTRACTS) and _no_embedding(settings)
    assert settings["GRAPH_STATE"] == "on" and not any("OPENAI" in n for n in notes)
    assert "OPENAI_API_KEY" not in secrets
    ins.set_settings(settings)
    written = ins.settings_now()
    assert written["GRAPH_STATE"] == "on" and _no_embedding(written)


def test_gather_anthropic_key_with_openai_still_has_claude_extract(tmp_path, monkeypatch):
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "OPENAI_API_KEY": "sk-x"})
    assert _has(settings, CLAUDE_EXTRACTS) and _no_embedding(settings)      # the assistant's provider extracts
    assert settings["GRAPH_STATE"] == "on" and not notes


def test_gather_openai_key_extracts_with_openai(tmp_path, monkeypatch):
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "openai-key", "OPENAI_API_KEY": "sk-x",
                                                        **NO_ANTHROPIC, "BOT_MODEL": "openai/gpt-5.6"})
    assert _has(settings, OPENAI_EXTRACTS) and _no_embedding(settings) and settings["GRAPH_STATE"] == "on"


def test_gather_no_provider_follows_the_keys(tmp_path, monkeypatch):
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {})
    assert _has(settings, CLAUDE_EXTRACTS) and settings["GRAPH_STATE"] == "on"
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"OPENAI_API_KEY": "sk-x"})
    assert _has(settings, OPENAI_EXTRACTS) and settings["GRAPH_STATE"] == "on"


def test_gather_chatgpt_subscription_without_an_openai_key_turns_the_graph_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ins.subscription_signin, "CHATGPT_STORE_SUPPORTED", True)   # the graph rules, for when it is
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "chatgpt-subscription"})
    assert settings["GRAPH_STATE"] == "off-no-openai-key"
    assert any(GRAPH_COPY in n and "./install secret OPENAI_API_KEY" in n for n in notes)
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "chatgpt-subscription",
                                                            "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, OPENAI_EXTRACTS)


def test_gather_claude_subscription_runs_all_memory_on_the_subscription(tmp_path, monkeypatch):
    # the feeders and graphiti-mcp (what the assistant saves while chatting) extract on the subscription under its
    # weekly share (subscription_llm.py, graphiti_memgraph/subscription.py): no key is asked for, no note sent
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription", **NO_ANTHROPIC})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, {**SUBSCRIPTION_IMPORTS, **SUBSCRIPTION_SERVER})
    assert not notes and ins.graph_keys(settings) == []
    # the optional OpenAI key: the chat saves use it (nothing taken from the week), the import stays on the subscription
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription", **NO_ANTHROPIC,
                                                            "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, SUBSCRIPTION_IMPORTS) and not notes
    assert (settings["GRAPH_MCP_LLM_PROVIDER"], settings["GRAPH_MCP_LLM_MODEL"]) == ("openai", "gpt-4o-mini")
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription"})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, CLAUDE_EXTRACTS)       # with an API key it extracts


def test_the_import_cap_is_dollars_on_a_key_and_a_share_on_a_subscription(tmp_path, monkeypatch):
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "MEMORY_IMPORT_CAP": "40/month"})
    assert settings["MEMORY_IMPORT_CAP"] == "40/month" and "SUBSCRIPTION_FEEDER_SHARE_7D" not in settings
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription", **NO_ANTHROPIC,
                                                        "MEMORY_IMPORT_CAP": "35%"})
    assert settings["SUBSCRIPTION_FEEDER_SHARE_7D"] == "0.35"
    for provider, cap in (("anthropic-key", "20%"), ("claude-subscription", "5/day"), ("openai-key", "5/week"),
                          ("anthropic-key", "0/day"), ("anthropic-key", "5.5/day")):
        assert ins.import_cap_errors(cap, provider), (provider, cap)
        assert ins.validate_settings({"OWNER_NAME": "A", "OWNER_TZ": "UTC", "PROJECT_ROOT": "/a", "VAULT_HOST_DIR": "/b",
                                      "DATA_DIR": "/c", "AI_PROVIDER": provider, "MEMORY_IMPORT_CAP": cap})
    assert not ins.import_cap_errors("", "anthropic-key") and not ins.import_cap_errors("5/day", "openai-key")


def test_a_new_install_feeds_telegram_in_day_key_mode():
    assert ins.fresh_settings("/opt/bot", "/srv/bot", 1000, 1000, "998")["FEEDER_WATERMARK_MODE"] == "daykey"


def test_gather_keeps_the_extraction_of_an_existing_install(tmp_path, monkeypatch):
    (tmp_path / "instance.env").write_text("OWNER_NAME=Alex Example\n")
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "OPENAI_API_KEY": "sk-x"})
    assert not any(k.startswith(("GRAPH_LLM", "GRAPH_MCP")) for k in settings)
    # the server's extraction is OpenAI's here (nothing says otherwise), and OpenAI's key is there: the graph stays on
    # (the default, so nothing is written for it)
    assert settings.get("GRAPH_STATE", "on") == "on"
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key"})
    assert settings["GRAPH_STATE"] == "off-no-openai-key" and any("OPENAI_API_KEY" in n for n in notes)


def test_gather_stops_on_an_install_that_still_names_another_embedder(tmp_path, monkeypatch):
    (tmp_path / "instance.env").write_text("EMBEDDING_MODEL=text-embedding-3-small\nOWNER_NAME=Alex Example\n")
    with pytest.raises(ins.Stop) as e:
        _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "OPENAI_API_KEY": "sk-x"})
    assert "EMBEDDING_MODEL" in str(e.value) and "scripts/graph_reembed.py" in str(e.value)


def test_gather_explicit_settings_win(tmp_path, monkeypatch):
    mine = {"GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": "deepseek-v4-flash",
            "GRAPH_LLM_BASE_URL": "https://api.deepseek.com"}
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", **mine})
    assert _has(settings, mine)
    with pytest.raises(ins.Stop) as e:
        _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "EMBEDDING_PROVIDER": "openai",
                                           "OPENAI_API_KEY": "sk-x"})
    assert "EMBEDDING_PROVIDER" in str(e.value) and "scripts/graph_reembed.py" in str(e.value)


def test_gather_on_a_small_machine_turns_the_graph_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    monkeypatch.setattr(ins, "port_free", lambda port: True)
    facts = {"uid": 1000, "gid": 1000, "docker_gid": "999", "subnets": [], "ram_mb": 2000}
    answers = {"DATA_ROOT": str(tmp_path / "d"), "OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/London",
               "ANTHROPIC_API_KEY": "sk-ant-x", "AI_PROVIDER": "anthropic-key", "OPENAI_API_KEY": "sk-x"}
    settings, _, _ = ins.gather(ins.Asker(answers), facts, {})
    assert settings["GRAPH_STATE"] == "off-small-machine"      # scripts/stack leaves the embedder out
    assert _has(settings, CLAUDE_EXTRACTS) and _no_embedding(settings)     # ready for a bigger machine


def test_graph_mcp_llm_provider_is_validated():
    assert any("GRAPH_MCP_LLM_PROVIDER" in e for e in ins.validate_settings({**GOOD, "GRAPH_MCP_LLM_PROVIDER": "gemini"}))
    for ok in ("", "openai", "anthropic", "claude-subscription"):
        assert not any("GRAPH_MCP_LLM" in e for e in ins.validate_settings({**GOOD, "GRAPH_MCP_LLM_PROVIDER": ok}))


def test_the_example_has_no_embedding_settings():
    example = ins.parse_env(open(os.path.join(ROOT, "config/instance.example.env"), encoding="utf-8").read())
    assert not [k for k in example if k.startswith("EMBEDDING_")]


def _expand(value, env):
    """graphiti-mcp's config loader (src/config/schema.py): ${VAR} and ${VAR:default}; an empty result is None."""
    import re
    if isinstance(value, dict):
        return {k: _expand(v, env) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    pat = r"\$\{([^:}]+)(:([^}]*))?\}"

    def sub(m):
        return env.get(m.group(1), m.group(3) if m.group(3) is not None else "")
    m = re.fullmatch(pat, value)
    if m:
        return sub(m) or None
    return re.sub(pat, sub, value)


def test_graphiti_config_llm_block_follows_the_environment():
    """claude-subscription passes through as the provider: graphiti-mcp's factory does not know it and hands graphiti
    no client, which the image's patch then builds on the subscription (graphiti_memgraph/clients.py)."""
    import yaml
    with open(os.path.join(ROOT, "graphiti", "config.yaml"), encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    llm = _expand(raw["llm"], {})
    assert (llm["provider"], llm["model"]) == ("openai", "gpt-4o-mini")         # an install without the new settings
    llm = _expand(raw["llm"], {"GRAPH_MCP_LLM_PROVIDER": "anthropic", "GRAPH_MCP_LLM_MODEL": "claude-haiku-5-5",
                               "ANTHROPIC_API_KEY": "sk-ant-x"})
    assert (llm["provider"], llm["model"]) == ("anthropic", "claude-haiku-5-5")
    assert llm["providers"]["anthropic"]["api_key"] == "sk-ant-x"
    assert llm["providers"]["openai"]["api_key"] is None                           # unset: not an error until used
    llm = _expand(raw["llm"], {"GRAPH_MCP_LLM_PROVIDER": "claude-subscription", "GRAPH_MCP_LLM_MODEL": "claude-haiku-5-5"})
    assert (llm["provider"], llm["model"]) == ("claude-subscription", "claude-haiku-5-5")


def test_compose_hands_the_extraction_settings_to_graphiti_mcp():
    import yaml
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        env = yaml.safe_load(f)["services"]["graphiti-mcp"]["environment"]
    assert env["GRAPH_MCP_LLM_PROVIDER"] == "${GRAPH_MCP_LLM_PROVIDER:-openai}"
    assert env["GRAPH_MCP_LLM_MODEL"] == "${GRAPH_MCP_LLM_MODEL:-gpt-4o-mini}"


def test_compose_gives_graphiti_mcp_what_extraction_on_the_subscription_needs():
    """The feeders' modules, OpenClaw's token (read-only), the shared cap state and its settings, the spool volume.
    The same mounts as a feeder's, so the server and the feeders count toward one share."""
    import yaml
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        stack = yaml.safe_load(f)
    mcp, feeder = stack["services"]["graphiti-mcp"], stack["services"]["graphiti-feeder"]
    shared = {"./graphiti-feeder:/feeder:ro", "./suslik/meetings/server/app/claude_subscription.py:/feeder-lib/claude_subscription.py:ro",
              "${OPENCLAW_CONFIG_DIR:-./openclaw}/state:/oc-state:ro", "./data/graph-subcap:/subcap"}
    assert shared <= set(mcp["volumes"]) and shared <= set(feeder["volumes"])
    assert "graphiti_mcp_pending:/pending" in mcp["volumes"] and "graphiti_mcp_pending" in stack["volumes"]
    env = mcp["environment"]
    assert env["GRAPH_MCP_PENDING_DIR"] == "/pending"
    for k in ("SUBSCRIPTION_FEEDER_SHARE_7D", "SUBSCRIPTION_HARD_STOP", "SUBSCRIPTION_CAP_STATE", "OPENCLAW_DB"):
        assert env[k] == feeder["environment"][k], k
    # never an empty ANTHROPIC_BASE_URL: the SDK would take "" for the address
    assert env["ANTHROPIC_BASE_URL"] == "${ANTHROPIC_BASE_URL:-https://api.anthropic.com}"


def test_the_graph_image_has_the_anthropic_sdk_pinned():
    import re
    text = open(os.path.join(ROOT, "graphiti", "memgraph", "Dockerfile"), encoding="utf-8").read()
    assert re.search(r'uv pip install .*"anthropic==\d+\.\d+\.\d+"', text)


def test_suslik_module_login_prints_the_app_link(monkeypatch, capsys):
    calls = []

    def fake_stack(*args, **kw):
        calls.append(args)
        return type("R", (), {"returncode": 0, "stdout": '{"pair_code":"ABCDEFGH","pair_expires":1795000900}\n'})()

    monkeypatch.setattr(ins, "stack", fake_stack)
    assert ins.module_login("suslik", {"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io"}) == 0
    assert calls == [("exec", "-T", "suslik-gateway", "suslik-admin", "pair-code")]
    out = capsys.readouterr().out
    assert "https://203-0-113-7.sslip.io/pair?code=ABCDEFGH" in out
    assert "suslik://pair?server=https%3A%2F%2F203-0-113-7.sslip.io&code=ABCDEFGH" in out
    assert "2026" in out or "minutes" in out                                   # the expiry is shown
    # with its time zone: a bare 21:29 on a UTC server read as the owner's own time (fresh install, 30 Nov)
    assert re.search(r"valid until \d\d:\d\d \S+;", out), out
    # the code appears only inside the two links: no app has a field to type a bare code into
    assert out.count("ABCDEFGH") == 2
    assert "paste the app link" in out


def test_suslik_login_without_a_public_name_says_so(monkeypatch):
    monkeypatch.setattr(ins, "stack", lambda *a, **k: pytest.fail("must not ask the gateway"))
    with pytest.raises(ins.Stop, match="SUSLIK_PUBLIC_NAME"):
        ins.module_login("suslik", {})


def test_the_meetings_module_tells_the_gateway_where_it_is(tmp_path, monkeypatch):
    env = tmp_path / "instance.env"
    env.write_text("STACK_LAYOUT=hardened\n")
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(env))
    ins.set_settings({"MODULES": "suslik,meetings"})
    assert ins.settings_now()["SUSLIK_MEETINGS_URL"] == "http://meeting-sync:8000"
    ins.set_settings({"MODULES": "suslik"})
    assert ins.settings_now()["SUSLIK_MEETINGS_URL"] == ""


def test_fallback_name():
    assert ins.fallback_name("203-0-113-7.sslip.io") == "203-0-113-7.nip.io"
    assert ins.fallback_name("bot.example.org") == ""
    # the twin goes both ways: when only nip.io got a certificate it is the public name (R18)
    assert ins.fallback_name("203-0-113-7.nip.io") == "203-0-113-7.sslip.io"
    assert ins.public_settings({"SUSLIK_PUBLIC_NAME": "203-0-113-7.nip.io"})["SUSLIK_FALLBACK_NAME"] == \
        "203-0-113-7.sslip.io"
    assert ins.fallback_name("") == ""
    # the install's name prefix (setup_boot.sslip_name) stays in the twin
    assert ins.fallback_name("k7m2qx-203-0-113-7.sslip.io") == "k7m2qx-203-0-113-7.nip.io"
    assert ins.fallback_name("k7m2qx-203-0-113-7.nip.io") == "k7m2qx-203-0-113-7.sslip.io"
    for other in ("k7m-203-0-113-7.sslip.io", "a.k7m2qx-203-0-113-7.sslip.io", "k7m2qx-203-0-113.sslip.io",
                  "K7M2QX-203-0-113-7.sslip.io", "k7m2qx-203-0-113-7.sslip.io.evil.example"):
        assert ins.fallback_name(other) == "", other


def test_public_settings_follow_the_name_and_tls_mode():
    assert ins.public_settings({"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io"}) == {"SUSLIK_FALLBACK_NAME": "203-0-113-7.nip.io"}
    assert ins.public_settings({}) == {"SUSLIK_FALLBACK_NAME": ""}
    assert ins.public_settings({"SUSLIK_PUBLIC_NAME": "m.tail1.ts.net", "SUSLIK_TLS": "external", "SUSLIK_HTTP_PORT": "8081"}) == {
        "SUSLIK_FALLBACK_NAME": "", "PUBLIC_HTTP_BIND": "127.0.0.1:8081", "PUBLIC_HTTPS_BIND": "127.0.0.1:"}


def test_root_hand_over_keeps_the_public_edge_certificates_root_owned(tmp_path, monkeypatch):
    """public-edge runs as root with every capability dropped: without CAP_DAC_OVERRIDE it
    cannot read a uid-1000 0700 certificate tree, so the hand-over must leave it to root."""
    data, vault, root = tmp_path / "data", tmp_path / "vault", tmp_path / "repo"
    files = [data / "public-edge" / "caddy" / "certificates" / "x.key", data / "neo4j" / "db",
             vault / "note.md", root / "README"]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    owner = {str(p): 0 for p in [data, vault, root, *files] + [d for f in files for d in f.parents
                                                             if str(d).startswith(str(tmp_path) + os.sep)]}

    def fake_run(cmd, **kw):
        if cmd[0] == "chown":
            recursive = "-R" in cmd
            uid = int(cmd[-2].split(":")[0])
            target = cmd[-1]
            for path in owner:
                if path == target or (recursive and path.startswith(target + os.sep)):
                    owner[path] = uid
        return ins.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(ins.os, "getuid", lambda: 0)
    monkeypatch.setattr(ins.subprocess, "run", fake_run)
    monkeypatch.setattr(ins, "ROOT", str(root))
    ins.take_ownership({"VAULT_HOST_DIR": str(vault), "DATA_DIR": str(data)})
    edge = [p for p in owner if p.startswith(str(data / "public-edge"))]
    assert edge and all(owner[p] == 0 for p in edge)
    assert owner[str(data / "neo4j" / "db")] == 1000 and owner[str(data)] == 1000
    assert owner[str(vault / "note.md")] == 1000 and owner[str(root / "README")] == 1000
    # DATA_DIR inside the checkout (chowned as part of it) is put right too
    monkeypatch.setattr(ins, "ROOT", str(tmp_path))
    ins.take_ownership({"VAULT_HOST_DIR": str(vault), "DATA_DIR": str(data)})
    assert all(owner[p] == 0 for p in edge) and owner[str(data / "neo4j" / "db")] == 1000



def test_root_hand_over_keeps_the_circles_ownership_map(tmp_path, monkeypatch):
    """The circles design §13: circles/ and federation/ carry stack-init's ownership map (desk-llm's bearer belongs to
    group PGID, fed-signer's key to a UID of its own). The hand-over never sweeps them, and when DATA_DIR sits inside
    the checkout, whose sweep reaches them, it puts back each owner and group it found."""
    data, vault, root = tmp_path / "data", tmp_path / "vault", tmp_path / "repo"
    bearer = data / "circles" / "keys" / "desk-llm-desk-llm-proxy" / "bearer"
    fed = data / "federation" / "signer" / "root.key"
    for f in (bearer, fed, data / "neo4j" / "db", vault / "note.md", root / "README"):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    real_lstat = os.lstat
    owner = {str(p): (0, 0) for p in tmp_path.rglob("*")}  # path -> (uid, gid), as this fake root sees them
    for top, ids in ((data / "circles", (1000, 1500)), (data / "federation", (2001, 1500))):
        for p in [top, *top.rglob("*")]:
            owner[str(p)] = ids

    def fake_lstat(p, *a, **kw):
        st = real_lstat(p, *a, **kw)
        if str(p) not in owner:
            return st
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, *owner[str(p)], *tuple(st)[6:10]))

    swept = []

    def fake_run(cmd, **kw):
        if cmd[0] == "chown":
            swept.append(cmd[-1])
            uid, gid = (int(x) for x in cmd[-2].split(":"))
            for path in list(owner) + [cmd[-1]]:
                if path == cmd[-1] or ("-R" in cmd and path.startswith(cmd[-1] + os.sep)):
                    owner[path] = (uid, gid)
        return ins.subprocess.CompletedProcess(cmd, 0)

    def fake_chown(p, uid, gid, follow_symlinks=True):
        assert follow_symlinks is False
        owner[str(p)] = (uid, gid)

    monkeypatch.setattr(ins.os, "getuid", lambda: 0)
    monkeypatch.setattr(ins.os, "lstat", fake_lstat)
    monkeypatch.setattr(ins.os, "chown", fake_chown)
    monkeypatch.setattr(ins.subprocess, "run", fake_run)
    for checkout in (root, tmp_path):                       # beside the checkout, then inside it
        monkeypatch.setattr(ins, "ROOT", str(checkout))
        ins.take_ownership({"VAULT_HOST_DIR": str(vault), "DATA_DIR": str(data)})
        assert owner[str(bearer)] == owner[str(bearer.parent)] == (1000, 1500), checkout
        assert owner[str(fed)] == (2001, 1500), checkout
        assert owner[str(data / "neo4j" / "db")] == (1000, 1000) and owner[str(data)] == (1000, 1000)
    assert ins.OWN_MAP_DATA == ("circles", "federation")
    assert not {str(data / "circles"), str(data / "federation")} & set(swept)     # never swept on their own

def test_chatgpt_subscription_is_refused_while_the_assistant_cannot_store_it():
    base = {"OWNER_NAME": "Sam", "OWNER_TZ": "Europe/Berlin", "COMPOSE_PROJECT_NAME": "bot",
            "PROJECT_ROOT": "/a", "VAULT_HOST_DIR": "/b", "DATA_DIR": "/c"}
    errs = ins.validate_settings({**base, "AI_PROVIDER": "chatgpt-subscription"})
    assert any(e.startswith("bad value for AI_PROVIDER: ") and "ChatGPT" in e for e in errs), errs
    assert not ins.validate_settings({**base, "AI_PROVIDER": "claude-subscription"})
    assert "chatgpt-subscription" not in ins.offered_providers()


def _secret_in(tmp_path, monkeypatch, instance, key, value, *flags, ram_mb=16000):
    import io
    monkeypatch.setattr(ins, "machine_facts", lambda: {"ram_mb": ram_mb})
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "SECRETS_TEMPLATE", str(tmp_path / "missing"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    (tmp_path / "instance.env").write_text("STACK_LAYOUT=hardened\nMODULES=suslik\nAI_PROVIDER=anthropic-key\n" + instance)
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=sk-ant-x\n")
    ran = []
    monkeypatch.setattr(ins, "run", lambda cmd, **kw: ran.append(cmd) or ins.subprocess.CompletedProcess(cmd, 0, ""))
    monkeypatch.setattr(ins.sys, "stdin", io.StringIO(value + "\n"))
    assert ins.cmd_secret([key, *flags]) == 0
    return ins.settings_now(), ran


def _gateway_restarted(ran):
    return any(c[0].endswith("scripts/stack") and "suslik-gateway" in c and "up" in c for c in ran)


def test_a_graph_key_added_later_turns_the_graph_on_in_the_app(tmp_path, monkeypatch):
    """The notice says `./install secret OPENAI_API_KEY`: following it must flip GRAPH_STATE and restart the
    gateway, or the app keeps hiding the graph (graphs answers enabled:false while it is off)."""
    settings, ran = _secret_in(tmp_path, monkeypatch, "GRAPH_STATE=off-no-openai-key\n", "OPENAI_API_KEY", "sk-x")
    assert settings["GRAPH_STATE"] == "on" and _gateway_restarted(ran)
    settings, ran = _secret_in(tmp_path, monkeypatch, "GRAPH_STATE=off-no-openai-key\n", "OPENAI_API_KEY", "sk-x",
                               "--no-start")
    assert settings["GRAPH_STATE"] == "on" and not _gateway_restarted(ran)


def test_a_key_that_does_not_change_the_graph_leaves_the_gateway_alone(tmp_path, monkeypatch):
    settings, ran = _secret_in(tmp_path, monkeypatch, "GRAPH_STATE=off-no-openai-key\n", "ELEVENLABS_API_KEY", "el")
    assert settings["GRAPH_STATE"] == "off-no-openai-key" and not _gateway_restarted(ran)
    # an install from before GRAPH_STATE existed keeps compose's default (on): nothing is written
    settings, ran = _secret_in(tmp_path, monkeypatch, "", "ELEVENLABS_API_KEY", "el")
    assert "GRAPH_STATE" not in settings and not _gateway_restarted(ran)


def test_a_graph_key_on_a_small_machine_leaves_the_graph_off(tmp_path, monkeypatch):
    settings, ran = _secret_in(tmp_path, monkeypatch, "GRAPH_STATE=off-small-machine\n", "OPENAI_API_KEY", "sk-x",
                               ram_mb=3000)
    assert settings["GRAPH_STATE"] == "off-small-machine" and not _gateway_restarted(ran)
    settings, ran = _secret_in(tmp_path, monkeypatch, "GRAPH_STATE=off-no-openai-key\n", "OPENAI_API_KEY", "sk-x",
                               ram_mb=3000)
    assert settings["GRAPH_STATE"] == "off-small-machine" and _gateway_restarted(ran)


@pytest.mark.parametrize("settings,required", [
    # what the setup page makes: the provider's own key is the one required key; the Telegram bot never is
    ({"AI_PROVIDER": "anthropic-key", "MODULES": "suslik,proactive"}, {"ANTHROPIC_API_KEY"}),
    ({"AI_PROVIDER": "openai-key", "MODULES": "suslik"}, {"OPENAI_API_KEY"}),
    ({"AI_PROVIDER": "claude-subscription", "MODULES": "suslik"}, set()),
    # a module switched on brings its own needs (an upload token is made, extraction keys are alternatives)
    ({"AI_PROVIDER": "claude-subscription", "MODULES": "suslik,auth,meetings"}, {"ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY"}),
    ({"AI_PROVIDER": "openai-key", "MODULES": "suslik,gmail,whatsapp,media,auth"},
     {"OPENAI_API_KEY", "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "WHATSAPP_DECRYPTION_KEY"}),
    # an installation from before AI_PROVIDER: its model says which
    ({"BOT_MODEL": "openai/gpt-x"}, {"OPENAI_API_KEY"}),
    ({}, {"ANTHROPIC_API_KEY"}),
])
def test_required_secrets_follow_the_installation(settings, required):
    got = ins.required_secrets(settings)
    assert set(got) == required
    assert "TELEGRAM_BOT_TOKEN" not in got and "UPLOAD_TOKEN" not in got


def test_whatsapp_login_takes_a_number_and_its_own_google_account():
    s = {"WHATSAPP_BACKUP_EMAIL": "a@example.org", "WHATSAPP_BACKUP_EMAIL_15550100143": "b@example.org"}
    assert ins.whatsapp_login_number([]) == "" and ins.whatsapp_login_number(["--number", "15550100143"]) == "15550100143"
    for bad in (["--number"], ["--number", "+1555"], ["15550100143"]):
        with pytest.raises(ins.Stop):
            ins.whatsapp_login_number(bad)
    assert ins.whatsapp_email(s) == "a@example.org"                       # the default: unchanged
    assert ins.whatsapp_email(s, "15550100143") == "b@example.org"
    assert ins.whatsapp_email(s, "15550100199") == "a@example.org"        # no own account: the default


def test_doctor_treats_the_telegram_bot_as_optional():
    # an install from the setup page: no bot, no id -> not a fault
    ok, text, _ = ins.telegram_bot_report({"ANTHROPIC_API_KEY"}, {"OWNER_NAME": "Alex Example"})
    assert ok and "optional" in text
    assert ins.telegram_bot_report({"TELEGRAM_BOT_TOKEN"}, {"TELEGRAM_OWNER_ID": "424242"})[0]
    # half a bot is what ./install itself refuses: still a fault, with the fix
    half_token = ins.telegram_bot_report({"TELEGRAM_BOT_TOKEN"}, {"TELEGRAM_OWNER_ID": ""})
    assert not half_token[0] and "telegram-id" in half_token[2]
    half_id = ins.telegram_bot_report(set(), {"TELEGRAM_OWNER_ID": "424242"})
    assert not half_id[0] and "TELEGRAM_BOT_TOKEN" in half_id[2]


def test_doctor_core_passes_without_telegram(monkeypatch):
    lines = []
    monkeypatch.setattr(ins, "say", lines.append)
    monkeypatch.setattr(ins, "secret_names", lambda: {"ANTHROPIC_API_KEY", "OPENAI_API_KEY"})
    monkeypatch.setattr(ins, "read_file", lambda path: "")
    monkeypatch.setattr(ins, "validate_settings", lambda s: [])
    monkeypatch.setattr(ins, "run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "job-a  ok\n"})())
    states = {svc: ("running", "healthy") for svc in ("openclaw-gateway", "memgraph", "graphiti-mcp", "graphiti-proxy",
                                                       "graph-tools", "graph-tools-proxy", "scheduler", "docker-proxy")}
    assert ins.doctor_core({"OWNER_NAME": "Alex Example", "AI_PROVIDER": "anthropic-key"}, states), "\n".join(lines)
    assert not any("[FAIL]" in l for l in lines), "\n".join(lines)


# ----------------------------------------------------------------------------- module federation: the installer, stack-init, up

def _on_a_server(tmp_path, monkeypatch, modules: str):
    """The installer over a server's settings, with what it runs recorded: stack-init's federation part is the real one,
    and each `scripts/stack up` notes whether federation's two bearers were there."""
    spec = importlib.util.spec_from_file_location("stack_init_installer", os.path.join(ROOT, "scripts", "stack-init.py"))
    init = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(init)
    data, ran = tmp_path / "data", []
    init.make_desk_dirs(str(data), os.getuid(), os.getgid())                 # circles already runs here
    env = tmp_path / "instance.env"
    env.write_text(f"STACK_LAYOUT=hardened\nMODULES={modules}\nDATA_DIR={data}\nSTATE_DIR={tmp_path}\n")
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(env))

    def run(cmd, **kw):
        name, on = os.path.basename(cmd[1] if cmd[0] == sys.executable else cmd[0]), ins.settings_now()["MODULES"].split(",")
        if name == "stack-init.py" and "federation" in on:
            init.make_federation_dirs(str(data), os.getuid(), os.getgid())
        keys = data / "circles" / "keys"
        held = all((keys / b / "bearer").is_file() and (keys / b / "bearer").stat().st_size >= 32
                   for b in init.FEDERATION_BEARERS)
        ran.append((name, [a for a in cmd[1:] if not a.startswith("/")], held, "federation" in on))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(ins, "run", run)
    for quiet in ("take_ownership", "fetch_images", "module_setup", "module_questions"):
        monkeypatch.setattr(ins, quiet, lambda *a, **k: None)
    monkeypatch.setattr(ins, "wait_healthy", lambda *a, **k: [])
    monkeypatch.setattr(ins, "secret_names", lambda *a, **k: set())
    return ran


def test_module_add_writes_federation_s_bearers_before_up_where_circles_already_runs(tmp_path, monkeypatch):
    ran = _on_a_server(tmp_path, monkeypatch, "suslik,circles")
    assert ins.cmd_module(["add", "federation"]) == 0
    ups = [i for i, (name, args, _, _) in enumerate(ran) if name == "stack" and args[:1] == ["up"]]
    inits = [i for i, r in enumerate(ran) if r[0] == "stack-init.py"]
    assert ups and inits and inits[0] < ups[0]
    assert all(ran[i][2] and ran[i][3] for i in ups), ran                    # both bearers, and the module on
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert '\n    if "federation" in modules:\n        make_federation_dirs(' in src[src.index("def main("):]


def test_module_add_stops_before_up_when_stack_init_fails(tmp_path, monkeypatch):
    ran = _on_a_server(tmp_path, monkeypatch, "suslik,circles")
    real = ins.run

    def run(cmd, **kw):
        if any(a.endswith("stack-init.py") for a in cmd):
            raise ins.Stop("stack-init failed")
        return real(cmd, **kw)
    monkeypatch.setattr(ins, "run", run)
    with pytest.raises(ins.Stop):
        ins.cmd_module(["add", "federation"])
    assert not [r for r in ran if r[0] == "stack" and r[1][:1] == ["up"]]


def test_module_remove_recreates_the_two_services_that_held_federation_s_part(tmp_path, monkeypatch):
    ran = _on_a_server(tmp_path, monkeypatch, "suslik,circles,federation")
    assert ins.cmd_module(["remove", "federation"]) == 0
    (up,) = [r for r in ran if r[0] == "stack" and r[1][:1] == ["up"]]
    assert up[1][-2:] == ["desk-core", "desk-egress"] and up[3] is False     # with the module already off


def test_circles_is_never_removed_from_under_federation(tmp_path, monkeypatch):
    ran = _on_a_server(tmp_path, monkeypatch, "suslik,circles,federation")
    with pytest.raises(ins.Stop, match="needed by: federation"):
        ins.cmd_module(["remove", "circles"])
    assert ran == []


@pytest.mark.parametrize("before, after", [("", "app"), ("CIRCLES_ENROL=terminal\n", "terminal"), ("CIRCLES_ENROL=app\n", "app")])
def test_adding_circles_turns_on_the_one_tap_set_up_unless_the_owner_chose_the_terminal(tmp_path, monkeypatch, before, after):
    """CIRCLES_ENROL is written here, on the host, and only when it is empty (frontdesk/genesis.py app_path)."""
    _on_a_server(tmp_path, monkeypatch, "suslik")
    env = tmp_path / "instance.env"
    env.write_text(env.read_text() + before)
    assert ins.cmd_module(["add", "circles"]) == 0
    got = ins.settings_now()
    assert (got["MODULES"], got["CIRCLES_ENROL"]) == ("suslik,circles", after)
    about = lambda v: [p for p in ins.validate_settings({**got, "CIRCLES_ENROL": v}) if "CIRCLES_ENROL" in p]  # noqa: E731
    assert about("yes") and about("APP") and not about(after) and not about("")


def test_adding_another_module_leaves_circles_enrol_alone(tmp_path, monkeypatch):
    _on_a_server(tmp_path, monkeypatch, "suslik")
    assert ins.cmd_module(["add", "backup", "--no-start"]) == 0
    assert "CIRCLES_ENROL" not in (tmp_path / "instance.env").read_text()


@pytest.mark.parametrize("experimental", [False, True])
def test_module_status_circles_reads_the_set_up_number_where_the_login_runs(tmp_path, monkeypatch, experimental):
    ran = _on_a_server(tmp_path, monkeypatch, "suslik,circles")
    env = tmp_path / "instance.env"
    env.write_text(env.read_text() + "CIRCLES_ENROL=app\n" + ("EXPERIMENTAL_OF_DATA_DIR=/srv/main\n" if experimental else ""))
    assert ins.cmd_module(["status", "circles"]) == 0
    ((name, args, _, _),) = ran
    data = ins.settings_now()["DATA_DIR"]
    assert name == "stack" and args[:2] == ["run", "--rm"] and "up" not in args
    assert args[args.index("-e") + 1:][:3] == ["SETUP_ORIGIN=linux", "-e", "CIRCLES_ENROL=app"]
    if experimental:
        assert args[-3:] == ["circles-login", "genesis.py", "status"] and args[args.index("--pull") + 1] == "never"
    else:
        assert args[-4:] == ["suslik-connect", "python3", "frontdesk/genesis.py", "status"]
        assert args.count("-e") == 3 and f"CIRCLES_DIR={os.path.join(data, 'circles')}" in args
    # off: nothing run
    ran.clear()
    env.write_text(env.read_text().replace("MODULES=suslik,circles", "MODULES=suslik").replace("EXPERIMENTAL_OF_DATA_DIR=/srv/main\n", ""))
    assert ins.cmd_module(["status", "circles"]) == 2 and ran == []


def _a_login(tmp_path, monkeypatch, capsys, enrol: str, login_rc: int, *flags: str):
    """`./install module login circles` on a main installation (suslik-connect runs the login): what the setting said
    when the login started, and what the terminal said."""
    ran = _on_a_server(tmp_path, monkeypatch, "suslik,circles")
    env = tmp_path / "instance.env"
    env.write_text(env.read_text() + (f"CIRCLES_ENROL={enrol}\n" if enrol else ""))
    seen, real = [], ins.run

    def run(cmd, **kw):
        if "genesis.py" in " ".join(cmd):
            seen.append(ins.settings_now().get("CIRCLES_ENROL"))
            return subprocess.CompletedProcess(cmd, login_rc, "", "")
        return real(cmd, **kw)
    monkeypatch.setattr(ins, "run", run)
    capsys.readouterr()
    assert ins.cmd_module(["login", "circles", *flags]) == login_rc
    assert seen and ran is not None
    return seen[0], capsys.readouterr().out


@pytest.mark.parametrize("enrol", ["app", "", "terminal"])
@pytest.mark.parametrize("login_rc", [0, 1])
def test_a_reset_closes_the_app_path_before_the_login_and_for_good(tmp_path, monkeypatch, capsys, enrol, login_rc):
    """A lost phone may still be signed in: --reset-approvers writes CIRCLES_ENROL=terminal on the host before the login
    starts (frontdesk/genesis.py app_path: on every server), says so and what to do, and an expired or interrupted login
    does not open it again; only `./install set CIRCLES_ENROL=app` does."""
    during, said = _a_login(tmp_path, monkeypatch, capsys, enrol, login_rc, "--reset-approvers")
    assert during == "terminal" == ins.settings_now()["CIRCLES_ENROL"]
    assert "unpair the lost\nphone first" in said and "./install set CIRCLES_ENROL=app" in said
    assert ins.APP_PATH_OPEN not in said


@pytest.mark.parametrize("enrol, login_rc, open_again", [("app", 1, True), ("app", 0, False), ("", 1, False),
                                                          ("terminal", 1, False)])
def test_a_login_that_ends_unfinished_says_the_app_path_is_open_again(tmp_path, monkeypatch, capsys, enrol, login_rc,
                                                                     open_again):
    """On a main installation suslik-connect answers the app path again as soon as the login's session is over; the
    terminal says so (docs/modules/circles.md). A plain login leaves the setting alone."""
    during, said = _a_login(tmp_path, monkeypatch, capsys, enrol, login_rc)
    assert (during or "") == enrol == (ins.settings_now().get("CIRCLES_ENROL") or "")
    assert (ins.APP_PATH_OPEN in said) is open_again and "unpair" not in said


def _experimental_secret(tmp_path, monkeypatch, profiles, *flags, front_desk_rc=0):
    """`./install secret DESK_LLM_API_KEY` on an experimental instance (docs/CHANNELS.md): no assistant there, so no
    model key of its own in secrets.env, and graph.env set by hand."""
    import io
    state = tmp_path / "state"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / "graph.env").write_text("ANTHROPIC_API_KEY=invented-by-hand\n")
    (state / "secrets" / "desk-llm.env").write_text("DESK_LLM_API_KEY=invented-old\nOTHER=kept\n")
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    (tmp_path / "instance.env").write_text(
        f"STACK_LAYOUT=hardened\nMODULES=suslik\nSTATE_DIR={state}\nEXPERIMENTAL_OF_DATA_DIR=/srv/main/data\n{profiles}")
    ran = []
    monkeypatch.setattr(ins, "run", lambda cmd, **kw: ran.append(cmd) or ins.subprocess.CompletedProcess(cmd, front_desk_rc, ""))
    monkeypatch.setattr(ins.sys, "stdin", io.StringIO("sk-ant-invented-new\n"))
    return ins.cmd_secret(["DESK_LLM_API_KEY", *flags]), state / "secrets", ran


@pytest.mark.parametrize("rc", [0, 1])
def test_on_an_experimental_instance_the_desk_key_reaches_its_own_file_and_the_front_desk_takes_it(tmp_path, monkeypatch, rc):
    got, secrets, ran = _experimental_secret(tmp_path, monkeypatch, "COMPOSE_PROFILES=experimental-circles\n",
                                             front_desk_rc=rc)
    assert (secrets / "desk-llm.env").read_text() == "DESK_LLM_API_KEY=sk-ant-invented-new\nOTHER=kept\n"
    assert oct((secrets / "desk-llm.env").stat().st_mode & 0o777) == "0o600"
    # nothing else written: no secrets.env, the hand-set graph.env as it was, no stack-init, no sync-secrets
    assert not (tmp_path / "secrets.env").exists()
    assert (secrets / "graph.env").read_text() == "ANTHROPIC_API_KEY=invented-by-hand\n"
    assert ran == [[ins.sys.executable, os.path.join(ins.ROOT, "scripts", "experimental.py"), "front-desk"]]
    assert got == rc                    # the front desk's own verdict is the command's


def test_on_an_experimental_instance_the_desk_key_starts_nothing_when_told_or_while_the_front_desk_is_off(tmp_path, monkeypatch):
    for profiles, flags in (("COMPOSE_PROFILES=experimental-circles\n", ("--no-start",)), ("", ())):
        got, secrets, ran = _experimental_secret(tmp_path / str(len(flags)), monkeypatch, profiles, *flags)
        assert got == 0 and ran == [] and "sk-ant-invented-new" in (secrets / "desk-llm.env").read_text()


def test_the_front_desk_keys_are_the_scopes_stack_init_gives_them():
    init = ins.stack_init()
    for key, scope in ins.FRONT_DESK_SECRETS.items():
        assert init.SCOPES[scope] == [key] and init.SCOPE_SERVICES[scope] == ["desk-llm-proxy"]
