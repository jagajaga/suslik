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


def test_the_local_embedder_needs_its_two_gigabytes():
    """EMBEDDING_PROVIDER=local runs voyage-4-nano on this machine's CPU (~2 GB): below ~3.8 GB the
    install stops and says what to do instead; above, nothing else changes."""
    for ram in (2000, 3000, 3799):
        errors = ins.sizing(ram, 50, "local")["errors"]
        assert any("local embedder" in e and "OPENAI_API_KEY" in e for e in errors), (ram, errors)
        assert not ins.sizing(ram, 50)["errors"] and not ins.sizing(ram, 50, "openai")["errors"]
    for ram in (3800, 4000, 8000, 32000):
        assert ins.sizing(ram, 50, "local") == ins.sizing(ram, 50), ram
    base = {"uid": 1000, "gid": 1000, "ram_mb": 3000, "disk_gb": 50.0, "docker": (27, 0, 0), "compose": (2, 29, 0)}
    assert ins.check_machine(base)[0] == []
    assert any("local embedder" in e for e in ins.check_machine(base, "local")[0])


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
        "gmail": ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "DEEPSEEK_API_KEY"]}


def test_every_manifest_module_is_known_to_the_installer_and_documented():
    import re
    manifest = open(os.path.join(ROOT, "config/jobs.toml"), encoding="utf-8").read()
    in_manifest = set(re.findall(r'^module = "([a-z]+)"', manifest, re.M)) - {"core"}
    compose = open(os.path.join(ROOT, "stack/compose.yml"), encoding="utf-8").read()
    profiles = set(re.findall(r'profiles: \["([a-z]+)"\]', compose)) - {"feeder", "jobs", "authelia", "google", "public"}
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


def test_graph_state_follows_the_openai_key():
    assert ins.graph_state({"ANTHROPIC_API_KEY"}) == "off-no-openai-key"
    assert ins.graph_state({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}) == "on"
    assert ins.graph_state({"OPENAI_API_KEY"}, {}) == "on"


def test_the_embedder_key_follows_the_configured_provider():
    assert ins.EMBEDDING_PROVIDERS == {"openai": "OPENAI_API_KEY", "openai-compatible": "EMBEDDING_API_KEY",
                                       "local": ""}
    assert ins.embedding_key({}) == "OPENAI_API_KEY"
    assert ins.embedding_key({"EMBEDDING_PROVIDER": ""}) == "OPENAI_API_KEY"
    assert ins.embedding_key({"EMBEDDING_PROVIDER": "openai-compatible"}) == "EMBEDDING_API_KEY"
    other = {"EMBEDDING_PROVIDER": "openai-compatible"}
    assert ins.graph_state({"OPENAI_API_KEY"}, other) == "off-no-openai-key"
    # graphiti-mcp's extraction LLM is OpenAI's: the graph needs that key too
    assert ins.graph_state({"EMBEDDING_API_KEY"}, other) == "off-no-openai-key"
    assert ins.graph_state({"EMBEDDING_API_KEY", "OPENAI_API_KEY"}, other) == "on"
    assert ins.graph_state({"OPENAI_API_KEY"}, {"EMBEDDING_PROVIDER": "openai"}) == "on"
    assert ins.graph_state({"EMBEDDING_API_KEY"}, {"EMBEDDING_PROVIDER": "openai"}) == "off-no-openai-key"
    assert ins.graph_state({"EMBEDDING_API_KEY"}) == "off-no-openai-key"          # no settings: as before


def test_the_local_embedder_needs_no_key():
    local = {"EMBEDDING_PROVIDER": "local"}
    assert ins.embedding_key(local) == ""
    assert ins.graph_keys(local) == ["OPENAI_API_KEY"]                 # extraction's: the graph server defaults to OpenAI
    assert ins.graph_state({"OPENAI_API_KEY"}, local) == "on"
    assert ins.graph_state(set(), local) == "off-no-openai-key"
    # an unknown provider is never "on", whatever keys are there
    assert ins.graph_state({"OPENAI_API_KEY", "EMBEDDING_API_KEY"}, {"EMBEDDING_PROVIDER": "voyage"}) != "on"
    assert ins.graph_notes({"OPENAI_API_KEY"}, local, copy=True) == []
    notes = ins.graph_notes(set(), local, copy=True)
    assert len(notes) == 1 and "./install secret OPENAI_API_KEY" in notes[0] and "fact extraction" in notes[0]
    assert "EMBEDDING_API_KEY" not in notes[0] and "embedder's" not in notes[0]


@pytest.mark.parametrize("change,needle", [
    ({"EMBEDDING_PROVIDER": "local", "EMBEDDING_MODEL": "text-embedding-3-small"}, "EMBEDDING_MODEL"),
    ({"EMBEDDING_PROVIDER": "local", "EMBEDDING_DIMENSIONS": "1536"}, "EMBEDDING_DIMENSIONS"),
    ({"EMBEDDING_PROVIDER": "local", "EMBEDDING_DIMENSIONS": "768"}, "EMBEDDING_DIMENSIONS"),
    ({"EMBEDDING_PROVIDER": "local", "EMBEDDING_BASE_URL": "embedder:8000"}, "EMBEDDING_BASE_URL"),
])
def test_local_embedder_settings_are_validated(change, needle):
    assert any(needle in e for e in ins.validate_settings({**GOOD, **change}))


def test_valid_local_embedder_settings_pass():
    for ok in ({"EMBEDDING_PROVIDER": "local"},
               {"EMBEDDING_PROVIDER": "local", "EMBEDDING_MODEL": "", "EMBEDDING_DIMENSIONS": "", "EMBEDDING_BASE_URL": ""},
               {"EMBEDDING_PROVIDER": "local", "EMBEDDING_MODEL": "voyage-4-nano", "EMBEDDING_DIMENSIONS": "1024",
                "EMBEDDING_BASE_URL": "http://embedder:8000/v1"},
               {"EMBEDDING_PROVIDER": "local", "EMBEDDING_MODEL": "MongoDB/voyage-4-nano", "EMBEDDING_DIMENSIONS": "256"},
               {"EMBEDDING_PROVIDER": "local", "EMBEDDING_DIMENSIONS": "2048"}):
        assert ins.validate_settings({**GOOD, **ok}) == [], ok
    assert ins.LOCAL_EMBEDDER == {"EMBEDDING_MODEL": "voyage-4-nano", "EMBEDDING_DIMENSIONS": "1024",
                                  "EMBEDDING_BASE_URL": "http://embedder:8000/v1"}


@pytest.mark.parametrize("change,needle", [
    ({"EMBEDDING_PROVIDER": "voyage"}, "EMBEDDING_PROVIDER"),
    ({"EMBEDDING_DIMENSIONS": "12"}, "EMBEDDING_DIMENSIONS"),
    ({"EMBEDDING_DIMENSIONS": "abc"}, "EMBEDDING_DIMENSIONS"),
    ({"EMBEDDING_DIMENSIONS": "8193"}, "EMBEDDING_DIMENSIONS"),
    ({"EMBEDDING_PROVIDER": "openai-compatible"}, "EMBEDDING_BASE_URL"),
    ({"EMBEDDING_PROVIDER": "openai-compatible", "EMBEDDING_BASE_URL": "ftp://emb.example"}, "EMBEDDING_BASE_URL"),
    ({"EMBEDDING_PROVIDER": "openai-compatible", "EMBEDDING_BASE_URL": "https://emb.example/$x"}, "EMBEDDING_BASE_URL"),
])
def test_embedder_settings_are_validated(change, needle):
    assert any(needle in e for e in ins.validate_settings({**GOOD, **change}))


def test_valid_embedder_settings_pass():
    for ok in ({"EMBEDDING_PROVIDER": "", "EMBEDDING_DIMENSIONS": ""},
               {"EMBEDDING_PROVIDER": "openai", "EMBEDDING_MODEL": "text-embedding-3-large", "EMBEDDING_DIMENSIONS": "3072"},
               {"EMBEDDING_PROVIDER": "openai-compatible", "EMBEDDING_BASE_URL": "http://embedder:8080/v1",
                "EMBEDDING_MODEL": "some-embedder", "EMBEDDING_DIMENSIONS": "64"},
               {"EMBEDDING_PROVIDER": "openai-compatible", "EMBEDDING_BASE_URL": "https://emb.example/v1",
                "EMBEDDING_DIMENSIONS": "8192"}):
        assert ins.validate_settings({**GOOD, **ok}) == [], ok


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


GRAPH_COPY = "Claude does the thinking; OpenAI turns your notes into searchable form. Claude has no service for that part."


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


def test_gather_graph_follows_another_embedder_and_names_its_key(tmp_path, monkeypatch):
    monkeypatch.setattr(ins.subscription_signin, "CHATGPT_STORE_SUPPORTED", True)   # the graph rules, for when it is
    other = {"AI_PROVIDER": "anthropic-key", "EMBEDDING_PROVIDER": "openai-compatible",
             "EMBEDDING_BASE_URL": "http://embedder:8080/v1"}
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {**other, "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "off-no-openai-key"
    assert any("./install secret EMBEDDING_API_KEY" in n for n in notes)
    assert not any(GRAPH_COPY in n or "OPENAI_API_KEY" in n for n in notes)
    settings, secrets, notes = _gather_in(tmp_path, monkeypatch, {**other, "EMBEDDING_API_KEY": "ek"})
    assert settings["GRAPH_STATE"] == "on" and secrets["EMBEDDING_API_KEY"] == "ek"      # Claude extracts
    assert not any("EMBEDDING_API_KEY" in n for n in notes)
    settings, secrets, notes = _gather_in(tmp_path, monkeypatch, {**other, "EMBEDDING_API_KEY": "ek",
                                                                  "AI_PROVIDER": "chatgpt-subscription"})
    assert settings["GRAPH_STATE"] == "off-no-openai-key"
    assert any("./install secret OPENAI_API_KEY" in n for n in notes)       # the extraction LLM's key
    assert not any("EMBEDDING_API_KEY" in n for n in notes)
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {**other, "EMBEDDING_API_KEY": "ek", "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "on"
    assert not any("EMBEDDING_API_KEY" in n or "OPENAI_API_KEY" in n or GRAPH_COPY in n for n in notes)
    notes = ins.llm_plan({"ANTHROPIC_API_KEY"}, other)["notes"]              # both missing: both named
    assert any("EMBEDDING_API_KEY" in n and "OPENAI_API_KEY" in n for n in notes)


def test_without_an_embedder_setting_the_notes_are_unchanged():
    for keys in (set(), {"ANTHROPIC_API_KEY"}):
        assert ins.llm_plan(keys, {})["notes"] == [ins.NO_OPENAI_NOTE]
        assert ins.ai_plan("anthropic-key", keys, {})["notes"] == [f"{ins.NO_OPENAI_NOTE}. {GRAPH_COPY}"]
    assert ins.llm_plan({"ANTHROPIC_API_KEY"}, {"EMBEDDING_PROVIDER": "openai"})["notes"] == [ins.NO_OPENAI_NOTE]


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
LOCAL_SET = {"EMBEDDING_PROVIDER": "local", "EMBEDDING_MODEL": "voyage-4-nano", "EMBEDDING_DIMENSIONS": "1024",
             "EMBEDDING_BASE_URL": "http://embedder:8000/v1"}
OPENAI_SET = {"EMBEDDING_PROVIDER": "openai", "EMBEDDING_MODEL": "text-embedding-3-large",
              "EMBEDDING_DIMENSIONS": "1536", "EMBEDDING_BASE_URL": ""}
CLAUDE_EXTRACTS = {"GRAPH_LLM_PROVIDER": "anthropic", "GRAPH_LLM_MODEL": "claude-haiku-5-5",
                   "GRAPH_LLM_BASE_URL": "https://api.anthropic.com",
                   "GRAPH_MCP_LLM_PROVIDER": "anthropic", "GRAPH_MCP_LLM_MODEL": "claude-haiku-5-5"}
OPENAI_EXTRACTS = {"GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": "gpt-4o-mini",
                   "GRAPH_LLM_BASE_URL": "https://api.openai.com/v1",
                   "GRAPH_MCP_LLM_PROVIDER": "openai", "GRAPH_MCP_LLM_MODEL": "gpt-4o-mini"}


def _has(settings, want):
    return {k: settings.get(k) for k in want} == want


def test_gather_anthropic_key_without_openai_embeds_locally_and_claude_extracts(tmp_path, monkeypatch):
    settings, secrets, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key"})
    assert _has(settings, LOCAL_SET) and _has(settings, CLAUDE_EXTRACTS)
    assert settings["GRAPH_STATE"] == "on" and not any("OPENAI" in n for n in notes)
    assert "OPENAI_API_KEY" not in secrets


def test_gather_anthropic_key_with_openai_embeds_with_openai(tmp_path, monkeypatch):
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "OPENAI_API_KEY": "sk-x"})
    assert _has(settings, OPENAI_SET) and _has(settings, CLAUDE_EXTRACTS)      # the assistant's provider extracts
    assert settings["GRAPH_STATE"] == "on" and not notes


def test_gather_openai_key_uses_openai_for_both_jobs(tmp_path, monkeypatch):
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "openai-key", "OPENAI_API_KEY": "sk-x",
                                                        **NO_ANTHROPIC, "BOT_MODEL": "openai/gpt-5.6"})
    assert _has(settings, OPENAI_SET) and _has(settings, OPENAI_EXTRACTS) and settings["GRAPH_STATE"] == "on"


def test_gather_no_provider_follows_the_keys(tmp_path, monkeypatch):
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {})
    assert _has(settings, CLAUDE_EXTRACTS) and _has(settings, LOCAL_SET)
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"OPENAI_API_KEY": "sk-x"})
    assert _has(settings, OPENAI_EXTRACTS) and _has(settings, OPENAI_SET) and settings["GRAPH_STATE"] == "on"


def test_gather_chatgpt_subscription_without_an_openai_key_turns_the_graph_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ins.subscription_signin, "CHATGPT_STORE_SUPPORTED", True)   # the graph rules, for when it is
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "chatgpt-subscription"})
    assert settings["GRAPH_STATE"] == "off-no-openai-key" and _has(settings, LOCAL_SET)
    assert any(GRAPH_COPY in n and "./install secret OPENAI_API_KEY" in n for n in notes)
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "chatgpt-subscription",
                                                            "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, OPENAI_EXTRACTS) and _has(settings, OPENAI_SET)


def test_gather_claude_subscription_alone_cannot_extract(tmp_path, monkeypatch):
    # graphiti's Anthropic client sends no OAuth beta header or Claude Code system block: no subscription-token path
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription", **NO_ANTHROPIC})
    assert settings["GRAPH_STATE"] == "off-no-openai-key"
    assert any(GRAPH_COPY in n and "OPENAI_API_KEY" in n for n in notes)
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription"})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, CLAUDE_EXTRACTS)       # with an API key it extracts
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "claude-subscription", **NO_ANTHROPIC,
                                                        "OPENAI_API_KEY": "sk-x"})
    assert settings["GRAPH_STATE"] == "on" and _has(settings, OPENAI_EXTRACTS)


def test_gather_keeps_the_embedder_of_an_existing_install(tmp_path, monkeypatch):
    (tmp_path / "instance.env").write_text("EMBEDDING_MODEL=text-embedding-3-small\nOWNER_NAME=Alex Example\n")
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "OPENAI_API_KEY": "sk-x"})
    assert not any(k.startswith(("EMBEDDING_", "GRAPH_LLM", "GRAPH_MCP")) for k in settings)
    # the server's extraction is OpenAI's here (nothing says otherwise), and OpenAI's key is there
    assert settings["GRAPH_STATE"] == "on"
    # no OpenAI key: the stored embedder is still OpenAI's, so the graph is off rather than silently re-embedded
    settings, _, notes = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key"})
    assert not any(k.startswith("EMBEDDING_") for k in settings)
    assert settings["GRAPH_STATE"] == "off-no-openai-key" and any("OPENAI_API_KEY" in n for n in notes)


def test_gather_explicit_settings_win(tmp_path, monkeypatch):
    mine = {"GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": "deepseek-v4-flash",
            "GRAPH_LLM_BASE_URL": "https://api.deepseek.com"}
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", **mine})
    assert _has(settings, mine)
    settings, _, _ = _gather_in(tmp_path, monkeypatch, {"AI_PROVIDER": "anthropic-key", "EMBEDDING_PROVIDER": "openai",
                                                        "EMBEDDING_MODEL": "text-embedding-3-small",
                                                        "EMBEDDING_DIMENSIONS": "1536", "OPENAI_API_KEY": "sk-x"})
    assert settings["EMBEDDING_MODEL"] == "text-embedding-3-small" and settings["EMBEDDING_DIMENSIONS"] == "1536"


def test_gather_on_a_small_machine_does_not_default_to_the_local_embedder(tmp_path, monkeypatch):
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    monkeypatch.setattr(ins, "port_free", lambda port: True)
    facts = {"uid": 1000, "gid": 1000, "docker_gid": "999", "subnets": [], "ram_mb": 2000}
    answers = {"DATA_ROOT": str(tmp_path / "d"), "OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/London",
               "ANTHROPIC_API_KEY": "sk-ant-x", "AI_PROVIDER": "anthropic-key"}
    settings, _, notes = ins.gather(ins.Asker(answers), facts, {})
    assert settings["EMBEDDING_PROVIDER"] == "openai" and settings["GRAPH_STATE"] == "off-no-openai-key"
    assert any("4 GB" in n and "OPENAI_API_KEY" in n for n in notes)


def test_graph_needs_the_credential_of_the_extraction_it_uses():
    claude = {"EMBEDDING_PROVIDER": "local", "GRAPH_MCP_LLM_PROVIDER": "anthropic"}
    assert ins.graph_keys(claude) == ["ANTHROPIC_API_KEY"]
    assert ins.graph_state({"ANTHROPIC_API_KEY"}, claude) == "on"
    assert ins.graph_state({"OPENAI_API_KEY"}, claude) == "off-no-openai-key"      # the extraction key is Claude's
    mixed = {"EMBEDDING_PROVIDER": "openai", "GRAPH_MCP_LLM_PROVIDER": "anthropic"}
    assert ins.graph_keys(mixed) == ["OPENAI_API_KEY", "ANTHROPIC_API_KEY"]
    assert ins.graph_state({"ANTHROPIC_API_KEY"}, mixed) == "off-no-openai-key"
    assert ins.graph_state({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"}, mixed) == "on"
    notes = ins.graph_notes({"OPENAI_API_KEY"}, mixed, copy=True)
    assert len(notes) == 1 and "ANTHROPIC_API_KEY" in notes[0] and "OPENAI_API_KEY" not in notes[0]
    assert ins.graph_state(set(), {"EMBEDDING_PROVIDER": "local"}) == "off-no-openai-key"     # server default: OpenAI


def test_graph_mcp_llm_provider_is_validated():
    assert any("GRAPH_MCP_LLM_PROVIDER" in e for e in ins.validate_settings({**GOOD, "GRAPH_MCP_LLM_PROVIDER": "gemini"}))
    for ok in ("", "openai", "anthropic"):
        assert not any("GRAPH_MCP_LLM" in e for e in ins.validate_settings({**GOOD, "GRAPH_MCP_LLM_PROVIDER": ok}))


def test_the_example_does_not_force_an_embedder_on_new_installs():
    example = ins.parse_env(open(os.path.join(ROOT, "config/instance.example.env"), encoding="utf-8").read())
    for key in ("EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS", "EMBEDDING_BASE_URL"):
        assert example[key] == "", key
    local = {**GOOD, **{k: example[k] for k in example if k.startswith("EMBEDDING_")}, "EMBEDDING_PROVIDER": "local"}
    assert not any("EMBEDDING" in e for e in ins.validate_settings(local))
    # explicit mismatches stay errors
    assert any("EMBEDDING_DIMENSIONS" in e for e in ins.validate_settings({**local, "EMBEDDING_DIMENSIONS": "1536"}))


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


def test_compose_hands_the_extraction_settings_to_graphiti_mcp():
    import yaml
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        env = yaml.safe_load(f)["services"]["graphiti-mcp"]["environment"]
    assert env["GRAPH_MCP_LLM_PROVIDER"] == "${GRAPH_MCP_LLM_PROVIDER:-openai}"
    assert env["GRAPH_MCP_LLM_MODEL"] == "${GRAPH_MCP_LLM_MODEL:-gpt-4o-mini}"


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


def test_public_settings_follow_the_name_and_tls_mode():
    assert ins.public_settings({"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io"}) == {"SUSLIK_FALLBACK_NAME": "203-0-113-7.nip.io"}
    assert ins.public_settings({}) == {"SUSLIK_FALLBACK_NAME": ""}
    assert ins.public_settings({"SUSLIK_PUBLIC_NAME": "m.tail1.ts.net", "SUSLIK_TLS": "external", "SUSLIK_HTTP_PORT": "8081"}) == {
        "SUSLIK_FALLBACK_NAME": "", "PUBLIC_HTTP_BIND": "127.0.0.1:8081", "PUBLIC_HTTPS_BIND": "127.0.0.1:8443"}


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


def test_chatgpt_subscription_is_refused_while_the_assistant_cannot_store_it():
    base = {"OWNER_NAME": "Sam", "OWNER_TZ": "Europe/Berlin", "COMPOSE_PROJECT_NAME": "bot",
            "PROJECT_ROOT": "/a", "VAULT_HOST_DIR": "/b", "DATA_DIR": "/c"}
    errs = ins.validate_settings({**base, "AI_PROVIDER": "chatgpt-subscription"})
    assert any(e.startswith("bad value for AI_PROVIDER: ") and "ChatGPT" in e for e in errs), errs
    assert not ins.validate_settings({**base, "AI_PROVIDER": "claude-subscription"})
    assert "chatgpt-subscription" not in ins.offered_providers()


def _secret_in(tmp_path, monkeypatch, instance, key, value, *flags):
    import io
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
