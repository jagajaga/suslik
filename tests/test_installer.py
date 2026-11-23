# SPDX-License-Identifier: AGPL-3.0-only
"""The installer's decisions: name forms, sizing, settings files, modules (scripts/installer.py)."""
import importlib.util
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("installer", os.path.join(ROOT, "scripts/installer.py"))
ins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ins)


# ----------------------------------------------------------------------------- names

def test_transliteration_both_ways():
    assert ins.transliterate("Юлия") == "Yuliya" and ins.transliterate("щука") == "shchuka"
    assert ins.transliterate("Alex") == "Алекс" and ins.transliterate("Zhanna") == "Жанна"
    assert ins.transliterate("123") == "" and ins.transliterate("") == ""


def test_identity_from_a_latin_name():
    got = ins.derive_identity("Alex Example", ["lex"])
    assert got["OWNER_NAME"] == "Alex Example" and got["OWNER_FIRST_NAME"] == "Alex"
    assert got["OWNER_GRAPH_FORMS"].split(",")[:4] == ["alex example", "алекс ексампле", "alex", "example"]
    assert set(got["OWNER_NICKNAMES"].split(",")) == {"alex", "example", "алекс", "ексампле", "lex", "лекс"}
    assert got["OWNER_EMAIL_NAMES"].split(",")[:1] == ["alex example"] and "alex" in got["OWNER_EMAIL_NAMES"].split(",")
    assert got["OWNER_ALIASES"].split(",")[:2] == ["Alex", "Example"] and "lex" in got["OWNER_ALIASES"].split(",")
    assert got["OWNER_MENTION_WORDS"] == "Alex,Example,Алекс,Ексампле"
    assert all(v == v.lower() for k, v in got.items() if k in ("OWNER_GRAPH_FORMS", "OWNER_NICKNAMES", "OWNER_EMAIL_NAMES"))


def test_identity_from_a_cyrillic_name_and_a_single_word():
    got = ins.derive_identity("Жанна Пример")
    assert got["OWNER_GRAPH_FORMS"] == "жанна пример,zhanna primer,жанна,пример,zhanna,primer"
    assert got["OWNER_MENTION_WORDS"] == "Жанна,Пример,Zhanna,Primer"
    one = ins.derive_identity("Sam", with_other_script=False)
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
    small = ins.sizing(2000, 50)
    assert small["settings"]["MEMGRAPH_MEMORY_LIMIT_MB"] == "512" and small["settings"]["GATEWAY_BROWSER"] == "0"
    assert small["settings"]["BROWSER_ENABLED"] == "off" and small["warnings"] and not small["errors"]
    assert ins.sizing(4000, 50)["settings"]["MEMGRAPH_MEMORY_LIMIT_MB"] == "1024"
    assert ins.sizing(4000, 50)["settings"]["GATEWAY_BROWSER"] == "1" and not ins.sizing(4000, 50)["warnings"]
    assert ins.sizing(8000, 50)["settings"]["MEMGRAPH_MEM_LIMIT"] == "3g"
    assert ins.sizing(32000, 50)["settings"]["MEMGRAPH_MEMORY_LIMIT_MB"] == "4096"
    assert ins.sizing(8000, 5)["errors"] and ins.sizing(8000, 15)["warnings"] and not ins.sizing(8000, 15)["errors"]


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
    assert settings == {"OWNER_NAME": "A B", "EDGE_HTTP_PORT": "9000", "GOOGLE_OAUTH_CLIENT_ID": "i"}
    assert set(secrets) == {"TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "GOOGLE_OAUTH_CLIENT_SECRET",
                            "GOOGLE_REFRESH_TOKEN_WORK", "COUCHDB_PASSWORD"}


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
    ({"TELEGRAM_OWNER_ID": ""}, "TELEGRAM_OWNER_ID"), ({"TELEGRAM_OWNER_ID": "@alex"}, "TELEGRAM_OWNER_ID"),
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
        "gmail": ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "DEEPSEEK_API_KEY"]}


def test_every_manifest_module_is_known_to_the_installer_and_documented():
    import re
    manifest = open(os.path.join(ROOT, "config/jobs.toml"), encoding="utf-8").read()
    in_manifest = set(re.findall(r'^module = "([a-z]+)"', manifest, re.M)) - {"core"}
    compose = open(os.path.join(ROOT, "stack/compose.yml"), encoding="utf-8").read()
    profiles = set(re.findall(r'profiles: \["([a-z]+)"\]', compose)) - {"feeder", "jobs", "authelia", "google"}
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


def test_the_logins_module_asks_for_a_password_manager_and_shows_its_steps(tmp_path, monkeypatch, capsys):
    env = tmp_path / "instance.env"
    env.write_text("STACK_LAYOUT=hardened\n")
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(env))
    ins.logins_questions(ins.Asker({"LOGINS_PROVIDER": "bitwarden", "LOGINS_BW_SERVER": "https://vault.example.org"}),
                         ins.settings_now())
    s = ins.settings_now()
    assert (s["LOGINS_PROVIDER"], s["LOGINS_BW_SERVER"], s["LOGINS_BW_RESTRICT"], s["LOGINS_VAULT"]) == (
        "bitwarden", "https://vault.example.org", "collection", "Bot")
    out = capsys.readouterr().out
    assert "Bitwarden" in out and "scripts/logins install-cli" in out and "collection" in out
    ins.logins_questions(ins.Asker({}), {})
    assert ins.settings_now()["LOGINS_PROVIDER"] == "protonpass" and "Proton" in capsys.readouterr().out
    for bad in ({"LOGINS_PROVIDER": "fake"}, {"LOGINS_PROVIDER": "bitwarden", "LOGINS_BW_RESTRICT": "all"}):
        with pytest.raises(ins.Stop):
            ins.logins_questions(ins.Asker(bad), {})
    assert ins.MODULES["logins"]["requires"] == ["selfadmin"] and ins.STATES["logins"][0] == "experimental"
